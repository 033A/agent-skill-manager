"""Curated skill/plugin/MCP catalog and install-on-demand (disabled by default)."""

from __future__ import annotations

import fnmatch
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from .adapters.base import AgentAdapter
from .config import (
    AppPaths,
    atomic_write_json,
    copytree_safe,
    find_bin,
    is_windows,
    move_dir_safe,
    read_json_safe,
    rmtree_safe,
    subprocess_env,
)
from .freefall import install_freefall, run_freefall_preflight

TIER_ORDER = ("extra-high", "high", "medium", "low")

DEFAULT_PLUGIN_CODEX_MAP: dict[str, dict[str, list[str]]] = {
    "context-mode": {"skills": ["context-mode", "ctx-*"], "mcps": ["context-mode"]},
    "caveman": {"skills": ["caveman", "caveman-*", "cavecrew", "megacave", "ultracave"], "mcps": []},
    "superpowers": {
        "skills": [
            "superpowers",
            "superpowers-*",
            "using-superpowers",
            "diagnosing-superpowers",
            "brainstorming",
            "dispatching-parallel-agents",
            "executing-plans",
            "finishing-a-development-branch",
            "receiving-code-review",
            "requesting-code-review",
            "subagent-driven-development",
            "systematic-debugging",
            "test-driven-development",
            "using-git-worktrees",
            "verification-before-completion",
            "writing-plans",
            "writing-skills",
        ],
        "mcps": [],
    },
    "plannotator": {"skills": ["plannotator", "plannotator-*"], "mcps": []},
    "figma": {"skills": ["figma", "figma-*"], "mcps": ["figma"]},
    "instagram-agent": {"skills": ["instagram-agent", "instagram-*", "ig-*"], "mcps": []},
    "youtube-agent-skill": {"skills": ["youtube-agent-skill", "youtube-*", "yt-*"], "mcps": []},
}


def resolve_plugin_equivalents(
    target: str,
    skills: list[dict[str, Any]],
    mcps: list[dict[str, Any]],
    lookup: dict[str, dict[str, Any]] | None = None,
) -> tuple[set[str], set[str]]:
    """Resolve a plugin name to installed standalone skill IDs and MCP server names."""
    cat = lookup_catalog_entry(lookup, "plugin", target) if lookup is not None else None
    codex_map = (
        cat.get("codex_map")
        if isinstance(cat, dict) and isinstance(cat.get("codex_map"), dict)
        else {}
    )
    fallback = DEFAULT_PLUGIN_CODEX_MAP.get(target, {})

    skill_patterns: list[str] = []
    for src in (codex_map.get("skills"), fallback.get("skills"), [target, f"{target}-*"]):
        if isinstance(src, list):
            for pat in src:
                s = str(pat).strip()
                if s and s not in skill_patterns:
                    skill_patterns.append(s)

    mcp_candidates: list[str] = []
    for src in (codex_map.get("mcps"), fallback.get("mcps"), [target]):
        if isinstance(src, list):
            for name in src:
                s = str(name).strip()
                if s and s not in mcp_candidates:
                    mcp_candidates.append(s)

    installed_skill_ids = [str(s["id"]) for s in skills]
    installed_mcp_names = {str(m["name"]) for m in mcps}

    matched_skills: set[str] = set()
    for pat in skill_patterns:
        if "*" in pat or "?" in pat:
            for sid in installed_skill_ids:
                if fnmatch.fnmatch(sid, pat):
                    matched_skills.add(sid)
        elif pat in installed_skill_ids:
            matched_skills.add(pat)

    matched_mcps: set[str] = {name for name in mcp_candidates if name in installed_mcp_names}
    return matched_skills, matched_mcps


def load_catalog(paths: AppPaths) -> list[dict[str, Any]]:
    data = read_json_safe(paths.catalog_file, [])
    if not isinstance(data, list):
        return []
    return [entry for entry in data if isinstance(entry, dict) and entry.get("id")]


def build_catalog_lookup(catalog: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map (kind, item_id) and bare item_id keys to catalog entries."""
    lookup: dict[str, dict[str, Any]] = {}
    for entry in catalog:
        eid = str(entry["id"])
        kind = str(entry.get("kind", ""))
        lookup.setdefault(eid, entry)
        if kind:
            lookup.setdefault(f"{kind}:{eid}", entry)
        for prov in entry.get("provides") or []:
            pid = str(prov)
            if kind == "mcp":
                lookup.setdefault(f"mcp:{pid}", entry)
            elif kind == "plugin":
                lookup.setdefault(f"plugin:{pid}", entry)
            elif kind == "tool":
                lookup.setdefault(f"tool:{pid}", entry)
            else:
                lookup.setdefault(f"skill:{pid}", entry)
            lookup.setdefault(pid, entry)
    return lookup


def lookup_catalog_entry(
    lookup: dict[str, dict[str, Any]],
    kind: str,
    item_id: str,
) -> dict[str, Any] | None:
    """Resolve an item ID + kind ('plugin'|'skill'|'mcp'|'tool') to its catalog entry."""
    norm_kind = "skill" if kind == "skill-pack" else kind
    return lookup.get(f"{norm_kind}:{item_id}") or lookup.get(item_id)


def _installed_tool(name: str, home: Path) -> bool:
    return find_bin(name, home) is not None


def enrich_catalog_for_agent(
    catalog: list[dict[str, Any]],
    adapter: AgentAdapter,
    plugins: list[dict[str, Any]],
    skills: list[dict[str, Any]],
    mcps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    plugin_by_name: dict[str, dict[str, Any]] = {}
    for p in plugins:
        plugin_by_name[p["name"]] = p
        short = p.get("short_name")
        if short and short not in plugin_by_name:
            plugin_by_name[short] = p
    skill_by_id = {s["id"]: s for s in skills}
    mcp_by_name = {m["name"]: m for m in mcps}
    lookup = build_catalog_lookup(catalog)

    enriched: list[dict[str, Any]] = []
    for entry in catalog:
        kind = str(entry.get("kind", "skill"))
        provides = [str(x) for x in (entry.get("provides") or [entry["id"]])]
        installed_list: list[str] = []
        missing_list: list[str] = []
        any_enabled = False

        for pid in provides:
            found = False
            enabled = False
            if kind == "plugin":
                if pid in plugin_by_name:
                    found = True
                    enabled = bool(plugin_by_name[pid].get("enabled"))
                elif not adapter.supports_plugins:
                    eq_skills, eq_mcps = resolve_plugin_equivalents(pid, skills, mcps, lookup)
                    if eq_skills or eq_mcps:
                        found = True
                        enabled = any(bool(skill_by_id[s].get("enabled")) for s in eq_skills) or any(
                            bool(mcp_by_name[m].get("enabled")) for m in eq_mcps
                        )
            elif kind == "mcp":
                if pid in mcp_by_name:
                    found = True
                    enabled = bool(mcp_by_name[pid].get("enabled"))
            elif kind == "tool":
                if _installed_tool(pid, adapter.paths.home):
                    found = True
                    enabled = True
            else:
                if pid in skill_by_id:
                    found = True
                    enabled = bool(skill_by_id[pid].get("enabled"))

            if found:
                installed_list.append(pid)
                if enabled:
                    any_enabled = True
            else:
                missing_list.append(pid)

        item_payload: dict[str, Any] = {
            **entry,
            "installed": len(provides) > 0 and len(missing_list) == 0,
            "partially_installed": len(installed_list) > 0 and len(missing_list) > 0,
            "enabled": any_enabled,
            "installed_provides": installed_list,
            "missing_provides": missing_list,
            "installable": entry.get("install_method") != "manual",
        }
        if entry.get("install_method") == "freefall-release":
            item_payload["preflight"] = run_freefall_preflight(home=adapter.paths.home)
        enriched.append(item_payload)
    return enriched


def _stream_cmd(
    args: list[str],
    log_fn: Callable[[str, str], None],
    home: Path,
    cwd: str | None = None,
    timeout: int = 300,
) -> int:
    log_fn("cmd", "$ " + " ".join(args))
    proc = subprocess.Popen(
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        cwd=cwd,
        env=subprocess_env(home),
    )
    start = time.monotonic()
    assert proc.stdout is not None
    for line in proc.stdout:
        text = line.rstrip("\r\n")
        if text:
            log_fn("out", text)
        if time.monotonic() - start > timeout:
            proc.kill()
            log_fn("error", f"Command timed out after {timeout}s")
            return 124
    return proc.wait()


def _clone_shallow(repo: str, dest: Path, log_fn: Callable[[str, str], None], home: Path) -> str:
    git_bin = find_bin("git", home) or shutil.which("git") or "git"
    code = _stream_cmd(
        [git_bin, "clone", "--depth", "1", "--single-branch", repo, str(dest)],
        log_fn,
        home=home,
        timeout=180,
    )
    if code != 0:
        raise RuntimeError(f"git clone failed (exit {code})")
    sha_proc = subprocess.run(
        [git_bin, "-C", str(dest), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        timeout=10,
        env=subprocess_env(home),
    )
    return (sha_proc.stdout or "").strip()


def _find_skill_source_dir(clone_dir: Path, subpath: str, skill_name: str) -> Path:
    if subpath and subpath != ".":
        candidate = clone_dir / subpath
        if candidate.is_dir():
            return candidate
        raise RuntimeError(f"Skill subpath {subpath!r} missing in repository")
    # Try standard layouts: skills/<name>, <name>, or repo root if it has SKILL.md
    for candidate in (
        clone_dir / "skills" / skill_name,
        clone_dir / skill_name,
        clone_dir,
    ):
        if (candidate / "SKILL.md").is_file():
            return candidate
    skills_dir = clone_dir / "skills"
    if skills_dir.is_dir():
        subdirs = [d for d in skills_dir.iterdir() if d.is_dir() and (d / "SKILL.md").is_file()]
        if len(subdirs) == 1:
            return subdirs[0]
    return clone_dir


def _copy_skill_to_adapter(
    src_dir: Path,
    adapter: AgentAdapter,
    skill_name: str,
    enable: bool,
    log_fn: Callable[[str, str], None],
) -> Path:
    enabled_dir, disabled_dir = adapter.primary_skill_dirs()
    target_parent = enabled_dir if enable else disabled_dir
    target_parent.mkdir(parents=True, exist_ok=True)
    # Also ensure sibling dir exists
    (disabled_dir if enable else enabled_dir).mkdir(parents=True, exist_ok=True)

    dst = target_parent / skill_name
    existing_path, _is_enabled = adapter.find_skill_location(skill_name)
    if existing_path is not None:
        dst = existing_path
    tmp = dst.parent / f".{skill_name}.asm-tmp"
    if tmp.exists():
        rmtree_safe(tmp, ignore_errors=True)
    copytree_safe(src_dir, tmp, ignore=shutil.ignore_patterns(".git"))
    if dst.exists() or dst.is_symlink():
        if dst.is_symlink():
            dst.unlink()
        else:
            rmtree_safe(dst)
    move_dir_safe(tmp, dst)
    state_lbl = "enabled" if (dst.parent == enabled_dir) else "disabled"
    log_fn("ok", f"Installed skill {skill_name} ({state_lbl}) at {dst}")
    return dst


def _install_plugin_for_adapter(
    entry: dict[str, Any],
    clone_dir: Path,
    adapter: AgentAdapter,
    enable: bool,
    log_fn: Callable[[str, str], None],
) -> None:
    plugin_name = str(entry.get("plugin") or entry["id"])
    subpath = str(entry.get("subpath") or ".")
    target = clone_dir if subpath == "." else clone_dir / subpath
    if not target.is_dir():
        raise RuntimeError(f"Plugin subpath {subpath!r} missing in repository")

    if adapter.id == "antigravity":
        agy_bin = find_bin("agy", adapter.paths.home)
        if not agy_bin:
            raise RuntimeError("`agy` CLI is not available")
        code = _stream_cmd([agy_bin, "plugin", "install", str(target)], log_fn, home=adapter.paths.home, timeout=120)
        if code != 0:
            raise RuntimeError(f"agy plugin install failed (exit {code})")
        if not enable:
            try:
                adapter.toggle_plugin(plugin_name, False)
                log_fn("info", f"Disabled plugin {plugin_name} by default")
            except Exception as exc:
                log_fn("warn", f"Could not disable {plugin_name} after install: {exc}")
        return

    if adapter.id == "claude":
        plugins_dir = adapter.plugin_dir()
        assert plugins_dir is not None
        plugins_dir.mkdir(parents=True, exist_ok=True)
        dst = plugins_dir / plugin_name
        if dst.exists():
            rmtree_safe(dst)
        copytree_safe(target, dst, ignore=shutil.ignore_patterns(".git"))
        settings = read_json_safe(adapter.paths.claude_settings_file, {})
        if not isinstance(settings, dict):
            settings = {}
        ep = settings.get("enabledPlugins")
        if not isinstance(ep, dict):
            ep = {}
            settings["enabledPlugins"] = ep
        ep[plugin_name] = bool(enable)
        atomic_write_json(adapter.paths.claude_settings_file, settings, mode=0o600)
        log_fn("ok", f"Installed Claude plugin {plugin_name} ({'enabled' if enable else 'disabled'})")
        return

    # Codex has no plugin registry: configure mapped MCP (if defined) and extract pure skills
    configured_mcp = False
    codex_map = entry.get("codex_map") if isinstance(entry.get("codex_map"), dict) else {}
    mcp_cfg = codex_map.get("mcp_config")
    mcp_names = codex_map.get("mcps") or []
    if isinstance(mcp_cfg, dict) and mcp_names and adapter.supports_mcps:
        for mcp_name in mcp_names:
            res = adapter.add_mcp_disabled(str(mcp_name), dict(mcp_cfg))
            if enable and res.get("added"):
                adapter.toggle_mcp(str(mcp_name), True)
            log_fn(
                "ok",
                f"Configured Codex MCP server {mcp_name} ({'enabled' if enable else 'disabled'})",
            )
            configured_mcp = True

    skills_src = target / "skills"
    if skills_src.is_dir():
        copied = 0
        for child in sorted(skills_src.iterdir()):
            if child.is_dir() and not child.name.startswith(".") and (child / "SKILL.md").is_file():
                _copy_skill_to_adapter(child, adapter, child.name, enable, log_fn)
                copied += 1
        if copied or configured_mcp:
            return
    if configured_mcp:
        return
    if (target / "SKILL.md").is_file():
        _copy_skill_to_adapter(target, adapter, plugin_name, enable, log_fn)
        return
    _copy_skill_to_adapter(target, adapter, plugin_name, enable, log_fn)


def install_catalog_entry(
    entry: dict[str, Any],
    adapter: AgentAdapter,
    log_fn: Callable[[str, str], None],
    enable: bool = False,
) -> dict[str, Any]:
    """Install a single catalog entry for `adapter` (disabled by default)."""
    cid = str(entry["id"])
    method = str(entry.get("install_method", "manual"))
    repo = str(entry.get("repo", ""))
    home = adapter.paths.home
    log_fn("info", f"=== Installing {entry.get('label', cid)} for {adapter.label} ({method}) ===")

    if method == "manual":
        msg = str(entry.get("instructions") or f"Manual install required: {repo}")
        log_fn("warn", msg)
        return {"id": cid, "status": "manual", "message": msg}

    if method == "freefall-release":
        return install_freefall(adapter, log_fn, enable=enable)

    if method in ("mcp-stdio", "mcp-http"):
        mcp_name = str(entry.get("mcp_name") or cid)
        mcp_cfg = dict(entry.get("mcp_config") or {})
        res = adapter.add_mcp_disabled(mcp_name, mcp_cfg)
        if enable and res.get("added"):
            adapter.toggle_mcp(mcp_name, True)
        log_fn("ok", f"Configured MCP server {mcp_name} ({'enabled' if enable else 'disabled'})")
        return {"id": cid, "status": "installed", "result": res}

    if method == "uv-tool":
        pkg = str(entry.get("package") or cid)
        uv_bin = find_bin("uv", home)
        if not uv_bin:
            raise RuntimeError("`uv` is not installed. Install uv from https://docs.astral.sh/uv/")
        code = _stream_cmd([uv_bin, "tool", "install", pkg], log_fn, home=home, timeout=300)
        if code != 0:
            raise RuntimeError(f"uv tool install {pkg} failed (exit {code})")
        return {"id": cid, "status": "installed"}

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"asm-inst-{cid}-"))
    try:
        clone_dir = tmp_dir / "repo"
        if method == "npm-and-git-skill":
            npm_bin = find_bin("npm", home)
            if not npm_bin:
                raise RuntimeError("`npm` is not installed")
            if is_windows():
                appdata = os.environ.get("APPDATA", "").strip()
                prefix = str(Path(appdata) / "npm" if appdata else home / "AppData" / "Roaming" / "npm")
            else:
                prefix = str(home / ".local")
            pkg = str(entry["npm_package"])
            code = _stream_cmd(
                [npm_bin, "install", "--prefix", prefix, "-g", pkg],
                log_fn,
                home=home,
                timeout=180,
            )
            if code != 0:
                raise RuntimeError(f"npm install {pkg} failed (exit {code})")
            sha = _clone_shallow(repo, clone_dir, log_fn, home)
            skill_name = str(entry.get("skill_name") or cid)
            src_dir = _find_skill_source_dir(clone_dir, str(entry.get("skill_subpath") or "."), skill_name)
            _copy_skill_to_adapter(src_dir, adapter, skill_name, enable, log_fn)
            return {"id": cid, "status": "installed", "sha": sha}

        if method == "git-skill":
            sha = _clone_shallow(repo, clone_dir, log_fn, home)
            skill_name = str(entry.get("skill_name") or cid)
            src_dir = _find_skill_source_dir(clone_dir, str(entry.get("skill_subpath") or "."), skill_name)
            _copy_skill_to_adapter(src_dir, adapter, skill_name, enable, log_fn)
            return {"id": cid, "status": "installed", "sha": sha}

        if method == "git-multi-skill":
            sha = _clone_shallow(repo, clone_dir, log_fn, home)
            mappings: dict[str, str] = entry.get("mappings") or {}
            for rel_subpath, skill_name in mappings.items():
                src_dir = clone_dir / rel_subpath
                if not src_dir.is_dir():
                    raise RuntimeError(f"Missing subpath {rel_subpath!r} in repo")
                _copy_skill_to_adapter(src_dir, adapter, skill_name, enable, log_fn)
            return {"id": cid, "status": "installed", "sha": sha}

        if method == "git-plugin":
            sha = _clone_shallow(repo, clone_dir, log_fn, home)
            _install_plugin_for_adapter(entry, clone_dir, adapter, enable, log_fn)
            return {"id": cid, "status": "installed", "sha": sha}

        if method == "git-caveman":
            sha = _clone_shallow(repo, clone_dir, log_fn, home)
            node_bin = find_bin("node", home)
            installer = clone_dir / "installer" / "install.js"
            if adapter.id == "antigravity" and node_bin and installer.is_file():
                code = _stream_cmd(
                    [node_bin, str(installer), "--only", "antigravity-cli", "--non-interactive"],
                    log_fn,
                    home=home,
                    timeout=120,
                )
                if code != 0:
                    raise RuntimeError(f"caveman installer failed (exit {code})")
                if not enable:
                    try:
                        adapter.toggle_plugin("caveman", False)
                    except Exception:
                        pass
            else:
                _install_plugin_for_adapter(entry, clone_dir, adapter, enable, log_fn)
            return {"id": cid, "status": "installed", "sha": sha}

        raise RuntimeError(f"Unsupported install method: {method}")
    finally:
        rmtree_safe(tmp_dir, ignore_errors=True)
