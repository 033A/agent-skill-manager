"""Source tracking, update checking, and unified SSE JobManager for updates & catalog installs."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .adapters.base import AgentAdapter
from .catalog import install_catalog_entry, load_catalog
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
from .freefall import fetch_latest_freefall_release, find_freefall_binary, install_freefall
from .skills import read_plugin_version

VERSION_RE = re.compile(r"\bv?(\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?)\b")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _short_sha(sha: str | None) -> str:
    return (sha or "")[:7]


def load_sources(paths: AppPaths) -> list[dict[str, Any]]:
    data = read_json_safe(paths.sources_file, [])
    return data if isinstance(data, list) else []


def load_state(paths: AppPaths) -> dict[str, Any]:
    data = read_json_safe(paths.updater_state_file, None)
    if not isinstance(data, dict):
        return {"last_checked": None, "commits": {}, "results": {}}
    data.setdefault("commits", {})
    data.setdefault("results", {})
    return data


def save_state(state: dict[str, Any], paths: AppPaths) -> None:
    atomic_write_json(paths.updater_state_file, state)


def _run_cmd(
    args: list[str],
    home: Path,
    timeout: int = 120,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=cwd,
        env=subprocess_env(home),
    )


def _git_remote_head(repo_url: str, home: Path, timeout: int = 12) -> str:
    git_bin = find_bin("git", home) or shutil.which("git") or "git"
    proc = _run_cmd([git_bin, "ls-remote", repo_url, "HEAD"], home=home, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout).strip() or "git ls-remote failed")
    lines = (proc.stdout or "").strip().splitlines()
    if not lines:
        raise RuntimeError("Empty response from git ls-remote")
    return lines[0].split()[0].strip()


def _check_single_source(
    src: dict[str, Any],
    saved_commits: dict[str, str],
    adapter: AgentAdapter,
    paths: AppPaths,
) -> dict[str, Any]:
    sid = src["id"]
    stype = src["type"]
    home = paths.home
    base = {
        "id": sid,
        "label": src.get("label", sid),
        "type": stype,
        "repo": src.get("repo", ""),
        "current": "",
        "latest": "",
        "status": "unknown",
        "message": "",
        "checked_at": _utc_now(),
    }

    try:
        if stype == "agy-cli":
            agy_bin = find_bin("agy", home)
            if not agy_bin:
                base["status"] = "missing"
                base["message"] = "agy CLI not found"
                return base
            proc = _run_cmd([agy_bin, "--version"], home=home, timeout=10)
            ver = (proc.stdout or proc.stderr).strip()
            base["current"] = ver or "installed"
            base["latest"] = "self-check"
            base["status"] = "manual-ready"
            base["message"] = "Run Update to invoke `agy update`"
            return base

        if stype == "git-repo":
            raw_path = os.path.expanduser(str(src.get("path", "")))
            repo_path = Path(raw_path)
            if not (repo_path / ".git").exists():
                base["status"] = "missing"
                base["message"] = f"Repo not found at {repo_path}"
                return base
            git_bin = find_bin("git", home) or shutil.which("git") or "git"
            local_sha = (_run_cmd([git_bin, "-C", str(repo_path), "rev-parse", "HEAD"], home=home, timeout=10).stdout or "").strip()
            remote_url = (
                _run_cmd([git_bin, "-C", str(repo_path), "remote", "get-url", "origin"], home=home, timeout=10).stdout
                or src.get("repo", "")
            ).strip()
            remote_sha = _git_remote_head(remote_url, home=home, timeout=12)
            base["current"] = _short_sha(local_sha)
            base["latest"] = _short_sha(remote_sha)
            if local_sha and remote_sha and local_sha == remote_sha:
                base["status"] = "up-to-date"
                base["message"] = "Matches origin/HEAD"
            else:
                base["status"] = "update-available"
                base["message"] = "New commits available"
            return base

        if stype in ("git-plugin", "git-caveman", "git-skill", "git-multi-skill"):
            remote_sha = _git_remote_head(src["repo"], home=home, timeout=12)
            stored_sha = saved_commits.get(sid, "")
            local_ver = ""
            p_dir = adapter.plugin_dir()
            if stype in ("git-plugin", "git-caveman") and src.get("plugin") and p_dir:
                local_ver = read_plugin_version(p_dir / src["plugin"])
            if stored_sha:
                base["current"] = (
                    f"{local_ver} ({_short_sha(stored_sha)})".strip()
                    if local_ver
                    else _short_sha(stored_sha)
                )
                base["latest"] = _short_sha(remote_sha)
                if stored_sha == remote_sha:
                    base["status"] = "up-to-date"
                    base["message"] = "Matches tracked commit"
                else:
                    base["status"] = "update-available"
                    base["message"] = "New commits on HEAD"
            else:
                base["current"] = local_ver or "installed (unpinned)"
                base["latest"] = _short_sha(remote_sha)
                base["status"] = "unknown"
                base["message"] = "Click Update once to sync & record commit SHA"
            return base

        if stype == "npm-and-git-skill":
            ff_bin = find_bin("ffmpeg-skill", home)
            local_ver = ""
            if ff_bin:
                local_proc = _run_cmd([ff_bin, "--version"], home=home, timeout=10)
                m = VERSION_RE.search((local_proc.stdout or "") + " " + (local_proc.stderr or ""))
                local_ver = m.group(1) if m else ""
            npm_bin = find_bin("npm", home)
            remote_ver = ""
            if npm_bin:
                npm_proc = _run_cmd([npm_bin, "view", src["npm_package"], "version"], home=home, timeout=15)
                remote_ver = (npm_proc.stdout or "").strip() if npm_proc.returncode == 0 else ""
            base["current"] = local_ver or "not found"
            base["latest"] = remote_ver or "unknown"
            if local_ver and remote_ver:
                if local_ver == remote_ver:
                    base["status"] = "up-to-date"
                    base["message"] = "CLI matches npm latest"
                else:
                    base["status"] = "update-available"
                    base["message"] = f"npm has {remote_ver}"
            else:
                base["status"] = "unknown"
                base["message"] = "Could not compare npm versions"
            return base

        if stype == "uv-tool":
            pkg = src["package"]
            local_ver = ""
            uv_bin = find_bin("uv", home)
            if uv_bin:
                uv_proc = _run_cmd([uv_bin, "tool", "list"], home=home, timeout=12)
                if uv_proc.returncode == 0:
                    for line in (uv_proc.stdout or "").splitlines():
                        if line.lower().startswith(f"{pkg.lower()} "):
                            m = VERSION_RE.search(line)
                            if m:
                                local_ver = m.group(1)
                                break
            req = urllib.request.Request(
                f"https://pypi.org/pypi/{pkg}/json",
                headers={"User-Agent": "agent-skill-manager/1.0"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
                remote_ver = str(payload.get("info", {}).get("version", "")).strip()
            base["current"] = local_ver or "not found"
            base["latest"] = remote_ver or "unknown"
            if local_ver and remote_ver:
                if local_ver == remote_ver:
                    base["status"] = "up-to-date"
                    base["message"] = "Matches PyPI latest"
                else:
                    base["status"] = "update-available"
                    base["message"] = f"PyPI has {remote_ver}"
            else:
                base["status"] = "unknown"
                base["message"] = "Could not compare PyPI versions"
            return base

        if stype == "freefall-release":
            binary = find_freefall_binary(home=home)
            stored_tag = saved_commits.get(sid, "")
            release = fetch_latest_freefall_release()
            latest_tag = release.get("tag", "")
            base["current"] = stored_tag or ("installed (unpinned)" if binary else "not installed")
            base["latest"] = latest_tag or "unknown"
            if not binary:
                base["status"] = "missing"
                base["message"] = "Not installed (use Catalog or Update to install verified release)"
            elif stored_tag and latest_tag and stored_tag == latest_tag:
                base["status"] = "up-to-date"
                base["message"] = "Matches latest official GitHub release"
            elif stored_tag and latest_tag and stored_tag != latest_tag:
                base["status"] = "update-available"
                base["message"] = f"Official release {latest_tag} available"
            else:
                base["status"] = "unknown"
                base["message"] = "Click Update once to sync & pin release tag"
            return base

        base["status"] = "error"
        base["message"] = f"Unsupported source type: {stype}"
        return base
    except urllib.error.URLError as exc:
        if stype == "freefall-release":
            binary = find_freefall_binary(home=home)
            stored_tag = saved_commits.get(sid, "")
            release = fetch_latest_freefall_release()
            latest_tag = release.get("tag", "")
            base["current"] = stored_tag or ("installed (unpinned)" if binary else "not installed")
            base["latest"] = latest_tag or "unknown"
            if not binary:
                base["status"] = "missing"
                base["message"] = "Not installed (use Catalog or Update to install verified release)"
            elif stored_tag and latest_tag and stored_tag == latest_tag:
                base["status"] = "up-to-date"
                base["message"] = "Matches latest official GitHub release"
            elif stored_tag and latest_tag and stored_tag != latest_tag:
                base["status"] = "update-available"
                base["message"] = f"Official release {latest_tag} available"
            else:
                base["status"] = "unknown"
                base["message"] = "Click Update once to sync & pin release tag"
            return base

        base["status"] = "error"
        base["message"] = f"Network error: {exc.reason}"
        return base
    except Exception as exc:
        if stype == "freefall-release":
            binary = find_freefall_binary(home=home)
            stored_tag = saved_commits.get(sid, "")
            release = fetch_latest_freefall_release()
            latest_tag = release.get("tag", "")
            base["current"] = stored_tag or ("installed (unpinned)" if binary else "not installed")
            base["latest"] = latest_tag or "unknown"
            if not binary:
                base["status"] = "missing"
                base["message"] = "Not installed (use Catalog or Update to install verified release)"
            elif stored_tag and latest_tag and stored_tag == latest_tag:
                base["status"] = "up-to-date"
                base["message"] = "Matches latest official GitHub release"
            elif stored_tag and latest_tag and stored_tag != latest_tag:
                base["status"] = "update-available"
                base["message"] = f"Official release {latest_tag} available"
            else:
                base["status"] = "unknown"
                base["message"] = "Click Update once to sync & pin release tag"
            return base

        base["status"] = "error"
        base["message"] = str(exc)
        return base


def get_sources_with_state(paths: AppPaths) -> dict[str, Any]:
    sources = load_sources(paths)
    state = load_state(paths)
    saved_results = state.get("results", {})
    saved_commits = state.get("commits", {})
    merged: list[dict[str, Any]] = []
    for src in sources:
        sid = src["id"]
        entry = {
            "id": sid,
            "label": src.get("label", sid),
            "type": src["type"],
            "repo": src.get("repo", ""),
            "path": src.get("path", ""),
            "current": saved_results.get(sid, {}).get("current", ""),
            "latest": saved_results.get(sid, {}).get("latest", ""),
            "status": saved_results.get(sid, {}).get("status", "unchecked"),
            "message": saved_results.get(sid, {}).get("message", "Click Check for Updates"),
            "checked_at": saved_results.get(sid, {}).get("checked_at"),
            "recorded_sha": _short_sha(saved_commits.get(sid)),
        }
        merged.append(entry)
    return {"last_checked": state.get("last_checked"), "sources": merged}


def check_all_updates(adapter: AgentAdapter, paths: AppPaths) -> dict[str, Any]:
    sources = load_sources(paths)
    state = load_state(paths)
    saved_commits = state.get("commits", {})
    results: dict[str, dict[str, Any]] = {}

    with ThreadPoolExecutor(max_workers=6) as pool:
        future_map = {
            pool.submit(_check_single_source, src, saved_commits, adapter, paths): src["id"]
            for src in sources
        }
        for future in as_completed(future_map):
            sid = future_map[future]
            try:
                results[sid] = future.result()
            except Exception as exc:
                results[sid] = {
                    "id": sid,
                    "status": "error",
                    "message": str(exc),
                    "checked_at": _utc_now(),
                }

    state["results"] = results
    state["last_checked"] = _utc_now()
    save_state(state, paths)
    return get_sources_with_state(paths)


def _replace_dir_preserving_location(src_dir: Path, dst_path: Path) -> None:
    parent = dst_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = parent / f".{dst_path.name}.asm-tmp-{uuid.uuid4().hex[:8]}"
    old_dst = parent / f".{dst_path.name}.asm-old-{uuid.uuid4().hex[:8]}"
    copytree_safe(src_dir, tmp_dst, ignore=shutil.ignore_patterns(".git"))
    try:
        if os.path.lexists(dst_path):
            move_dir_safe(dst_path, old_dst)
        move_dir_safe(tmp_dst, dst_path)
    except Exception:
        if os.path.lexists(old_dst) and not os.path.lexists(dst_path):
            move_dir_safe(old_dst, dst_path)
        rmtree_safe(tmp_dst, ignore_errors=True)
        raise
    else:
        if os.path.lexists(old_dst):
            rmtree_safe(old_dst, ignore_errors=True)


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
    sha_proc = _run_cmd([git_bin, "-C", str(dest), "rev-parse", "HEAD"], home=home, timeout=10)
    return (sha_proc.stdout or "").strip()


def _get_plugin_enabled_map(adapter: AgentAdapter) -> dict[str, bool]:
    try:
        return {p["name"]: bool(p["enabled"]) for p in adapter.list_plugins()}
    except Exception:
        return {}


def _restore_plugin_state(
    adapter: AgentAdapter,
    plugin_name: str,
    was_enabled: bool | None,
    log_fn: Callable[[str, str], None],
) -> None:
    if was_enabled is None:
        return
    try:
        res = adapter.toggle_plugin(plugin_name, was_enabled)
        if res.get("changed"):
            state_lbl = "enabled" if was_enabled else "disabled"
            log_fn("info", f"Restored {plugin_name} state to {state_lbl}")
    except Exception as exc:
        log_fn("warn", f"Could not restore {plugin_name} state: {exc}")


def _update_single_source(
    src: dict[str, Any],
    state: dict[str, Any],
    adapter: AgentAdapter,
    log_fn: Callable[[str, str], None],
) -> None:
    sid = src["id"]
    stype = src["type"]
    home = adapter.paths.home
    enabled_dir, disabled_dir = adapter.primary_skill_dirs()
    log_fn("info", f"=== Updating {src.get('label', sid)} ({stype}) for {adapter.label} ===")

    if stype == "agy-cli":
        agy_bin = find_bin("agy", home)
        if not agy_bin:
            raise RuntimeError("`agy` CLI is not installed")
        code = _stream_cmd([agy_bin, "update"], log_fn, home=home, timeout=180)
        if code != 0:
            raise RuntimeError(f"agy update failed (exit {code})")
        ver = (_run_cmd([agy_bin, "--version"], home=home, timeout=10).stdout or "").strip()
        state["results"][sid] = {
            "id": sid,
            "current": ver,
            "latest": ver,
            "status": "up-to-date",
            "message": "Updated via agy update",
            "checked_at": _utc_now(),
        }
        return

    if stype == "git-repo":
        repo_path = Path(os.path.expanduser(str(src["path"])))
        git_bin = find_bin("git", home) or shutil.which("git") or "git"
        code = _stream_cmd([git_bin, "-C", str(repo_path), "pull", "--ff-only"], log_fn, home=home, timeout=180)
        if code != 0:
            raise RuntimeError(f"git pull failed (exit {code})")
        sha = (_run_cmd([git_bin, "-C", str(repo_path), "rev-parse", "HEAD"], home=home, timeout=10).stdout or "").strip()
        state["commits"][sid] = sha
        state["results"][sid] = {
            "id": sid,
            "current": _short_sha(sha),
            "latest": _short_sha(sha),
            "status": "up-to-date",
            "message": "Updated via git pull",
            "checked_at": _utc_now(),
        }
        return

    if stype in ("git-plugin", "git-caveman"):
        plugin_name = src["plugin"]
        enabled_map = _get_plugin_enabled_map(adapter)
        was_enabled = enabled_map.get(plugin_name)
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"asm-upd-{sid}-"))
        try:
            clone_dir = tmp_dir / "repo"
            sha = _clone_shallow(src["repo"], clone_dir, log_fn, home)
            if adapter.id == "antigravity":
                agy_bin = find_bin("agy", home)
                if not agy_bin:
                    raise RuntimeError("`agy` CLI is not installed")
                if stype == "git-caveman":
                    node_bin = find_bin("node", home) or shutil.which("node") or "node"
                    code = _stream_cmd(
                        [node_bin, str(clone_dir / "installer" / "install.js"), "--only", "antigravity-cli", "--non-interactive"],
                        log_fn,
                        home=home,
                        timeout=120,
                    )
                else:
                    target = clone_dir if src.get("subpath", ".") == "." else clone_dir / src["subpath"]
                    code = _stream_cmd([agy_bin, "plugin", "install", str(target)], log_fn, home=home, timeout=120)
                if code != 0:
                    raise RuntimeError(f"Plugin update failed (exit {code})")
                _restore_plugin_state(adapter, plugin_name, was_enabled, log_fn)
            else:
                # For Claude / Codex reuse catalog installer keeping current enabled state
                install_catalog_entry(
                    {
                        **src,
                        "install_method": stype,
                    },
                    adapter,
                    log_fn,
                    enable=bool(was_enabled) if was_enabled is not None else False,
                )
            state["commits"][sid] = sha
            p_dir = adapter.plugin_dir()
            ver = read_plugin_version(p_dir / plugin_name) if p_dir else ""
            state["results"][sid] = {
                "id": sid,
                "current": f"{ver} ({_short_sha(sha)})".strip() if ver else _short_sha(sha),
                "latest": _short_sha(sha),
                "status": "up-to-date",
                "message": "Updated plugin",
                "checked_at": _utc_now(),
            }
        finally:
            rmtree_safe(tmp_dir, ignore_errors=True)
        return

    if stype == "git-skill":
        skill_name = src["skill_name"]
        existing_path, is_enabled = adapter.find_skill_location(skill_name)
        dst_path = existing_path if existing_path is not None else disabled_dir / skill_name
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"asm-upd-{sid}-"))
        try:
            clone_dir = tmp_dir / "repo"
            sha = _clone_shallow(src["repo"], clone_dir, log_fn, home)
            src_skill_dir = clone_dir / src["skill_subpath"]
            if not src_skill_dir.is_dir():
                raise RuntimeError(f"Skill subpath {src['skill_subpath']} missing in repo")
            _replace_dir_preserving_location(src_skill_dir, dst_path)
            loc_lbl = "enabled" if (is_enabled or dst_path.parent == enabled_dir) else "disabled"
            log_fn("info", f"Updated {skill_name} ({loc_lbl}) at {dst_path}")
            state["commits"][sid] = sha
            state["results"][sid] = {
                "id": sid,
                "current": _short_sha(sha),
                "latest": _short_sha(sha),
                "status": "up-to-date",
                "message": "Updated skill",
                "checked_at": _utc_now(),
            }
        finally:
            rmtree_safe(tmp_dir, ignore_errors=True)
        return

    if stype == "git-multi-skill":
        mappings: dict[str, str] = src["mappings"]
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"asm-upd-{sid}-"))
        try:
            clone_dir = tmp_dir / "repo"
            sha = _clone_shallow(src["repo"], clone_dir, log_fn, home)
            for rel_subpath, skill_name in mappings.items():
                src_skill_dir = clone_dir / rel_subpath
                if not src_skill_dir.is_dir():
                    raise RuntimeError(f"Missing subpath {rel_subpath} in repo")
                existing_path, is_enabled = adapter.find_skill_location(skill_name)
                dst_path = existing_path if existing_path is not None else disabled_dir / skill_name
                _replace_dir_preserving_location(src_skill_dir, dst_path)
                loc_lbl = "enabled" if (is_enabled or dst_path.parent == enabled_dir) else "disabled"
                log_fn("info", f"Updated {skill_name} ({loc_lbl}) at {dst_path}")
            state["commits"][sid] = sha
            state["results"][sid] = {
                "id": sid,
                "current": _short_sha(sha),
                "latest": _short_sha(sha),
                "status": "up-to-date",
                "message": f"Updated {len(mappings)} skills",
                "checked_at": _utc_now(),
            }
        finally:
            rmtree_safe(tmp_dir, ignore_errors=True)
        return

    if stype == "npm-and-git-skill":
        npm_bin = find_bin("npm", home)
        if not npm_bin:
            raise RuntimeError("`npm` is not installed")
        default_prefix = (
            (Path(os.environ["APPDATA"]) / "npm" if os.environ.get("APPDATA", "").strip() else home / "AppData" / "Roaming" / "npm")
            if is_windows()
            else home / ".local"
        )
        prefix = os.path.expanduser(str(src.get("npm_prefix") or default_prefix))
        pkg = src["npm_package"]
        code = _stream_cmd([npm_bin, "install", "--prefix", prefix, "-g", pkg], log_fn, home=home, timeout=180)
        if code != 0:
            raise RuntimeError(f"npm install {pkg} failed (exit {code})")

        skill_name = src["skill_name"]
        existing_path, is_enabled = adapter.find_skill_location(skill_name)
        dst_path = existing_path if existing_path is not None else disabled_dir / skill_name
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"asm-upd-{sid}-"))
        try:
            clone_dir = tmp_dir / "repo"
            sha = _clone_shallow(src["repo"], clone_dir, log_fn, home)
            _replace_dir_preserving_location(clone_dir / src["skill_subpath"], dst_path)
            loc_lbl = "enabled" if (is_enabled or dst_path.parent == enabled_dir) else "disabled"
            log_fn("info", f"Updated {skill_name} ({loc_lbl}) at {dst_path}")
            state["commits"][sid] = sha
        finally:
            rmtree_safe(tmp_dir, ignore_errors=True)

        ff_bin = find_bin("ffmpeg-skill", home)
        ver = "updated"
        if ff_bin:
            ver_proc = _run_cmd([ff_bin, "--version"], home=home, timeout=10)
            m = VERSION_RE.search((ver_proc.stdout or "") + " " + (ver_proc.stderr or ""))
            if m:
                ver = m.group(1)
        state["results"][sid] = {
            "id": sid,
            "current": ver,
            "latest": ver,
            "status": "up-to-date",
            "message": "Updated CLI + skill",
            "checked_at": _utc_now(),
        }
        return

    if stype == "uv-tool":
        uv_bin = find_bin("uv", home)
        if not uv_bin:
            raise RuntimeError("`uv` is not installed")
        pkg = src["package"]
        code = _stream_cmd([uv_bin, "tool", "upgrade", pkg], log_fn, home=home, timeout=300)
        if code != 0:
            raise RuntimeError(f"uv tool upgrade {pkg} failed (exit {code})")
        uv_proc = _run_cmd([uv_bin, "tool", "list"], home=home, timeout=12)
        ver = "updated"
        for line in (uv_proc.stdout or "").splitlines():
            if line.lower().startswith(f"{pkg.lower()} "):
                m = VERSION_RE.search(line)
                if m:
                    ver = m.group(1)
                    break
        state["results"][sid] = {
            "id": sid,
            "current": ver,
            "latest": ver,
            "status": "up-to-date",
            "message": "Upgraded via uv tool upgrade",
            "checked_at": _utc_now(),
        }
        return

    if stype == "freefall-release":
        existing_mcps = {m["name"]: bool(m["enabled"]) for m in adapter.list_mcps()}
        was_enabled = existing_mcps.get("freefall", False)
        res = install_freefall(adapter, log_fn, enable=was_enabled, force_download=True)
        tag = str(res.get("tag") or "latest")
        state["commits"][sid] = tag
        state["results"][sid] = {
            "id": sid,
            "current": tag,
            "latest": tag,
            "status": "up-to-date",
            "message": "Updated from official SHA256SUMS-verified release",
            "checked_at": _utc_now(),
        }
        return

    raise RuntimeError(f"Unsupported source type: {stype}")


class UpdateJob:
    def __init__(self, job_id: str, target_ids: list[str], kind: str = "update") -> None:
        self.id = job_id
        self.kind = kind
        self.target_ids = target_ids
        self.status = "running"
        self.started_at = _utc_now()
        self.finished_at: str | None = None
        self.backup_path: str | None = None
        self.succeeded: list[str] = []
        self.failed: list[dict[str, str]] = []
        self.logs: list[dict[str, str]] = []
        self.cond = threading.Condition()

    def emit(self, level: str, message: str) -> None:
        event = {"ts": _utc_now(), "level": level, "message": message}
        with self.cond:
            self.logs.append(event)
            self.cond.notify_all()

    def finish(self, status: str) -> None:
        with self.cond:
            self.status = status
            self.finished_at = _utc_now()
            self.cond.notify_all()

    def snapshot(self) -> dict[str, Any]:
        with self.cond:
            return {
                "id": self.id,
                "kind": self.kind,
                "status": self.status,
                "target_ids": self.target_ids,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "backup_path": self.backup_path,
                "succeeded": list(self.succeeded),
                "failed": list(self.failed),
                "logs": list(self.logs),
            }


class JobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, UpdateJob] = {}
        self._active_job_id: str | None = None

    def get_job(self, job_id: str) -> UpdateJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def _claim_job(self, target_ids: list[str], kind: str) -> UpdateJob:
        with self._lock:
            if self._active_job_id is not None:
                active = self._jobs.get(self._active_job_id)
                if active and active.status == "running":
                    raise RuntimeError("A job is already running")
            job_id = uuid.uuid4().hex[:12]
            job = UpdateJob(job_id, target_ids, kind=kind)
            self._jobs[job_id] = job
            self._active_job_id = job_id
            return job

    def start_update(
        self,
        ids: list[str] | None,
        adapter: AgentAdapter,
        paths: AppPaths,
    ) -> UpdateJob:
        sources = load_sources(paths)
        by_id = {s["id"]: s for s in sources}
        if not ids:
            selected = sources
        else:
            missing = [i for i in ids if i not in by_id]
            if missing:
                raise ValueError(f"Unknown update source(s): {', '.join(missing)}")
            selected = [by_id[i] for i in ids]

        job = self._claim_job([s["id"] for s in selected], kind="update")
        thread = threading.Thread(
            target=self._run_update_job,
            args=(job, selected, adapter, paths),
            daemon=True,
        )
        thread.start()
        return job

    def start_install(
        self,
        catalog_ids: list[str],
        adapter: AgentAdapter,
        paths: AppPaths,
        enable: bool = False,
    ) -> UpdateJob:
        if not catalog_ids:
            raise ValueError("No catalog item IDs specified")
        catalog = load_catalog(paths)
        by_id = {c["id"]: c for c in catalog}
        missing = [i for i in catalog_ids if i not in by_id]
        if missing:
            raise ValueError(f"Unknown catalog item(s): {', '.join(missing)}")
        selected = [by_id[i] for i in catalog_ids]

        job = self._claim_job([c["id"] for c in selected], kind="install")
        thread = threading.Thread(
            target=self._run_install_job,
            args=(job, selected, adapter, enable),
            daemon=True,
        )
        thread.start()
        return job

    def _run_update_job(
        self,
        job: UpdateJob,
        selected: list[dict[str, Any]],
        adapter: AgentAdapter,
        paths: AppPaths,
    ) -> None:
        try:
            job.emit("info", f"Starting update for {len(selected)} item(s) on {adapter.label}...")
            backup_path = adapter.backup_config(job.emit)
            job.backup_path = str(backup_path)
            state = load_state(paths)

            for src in selected:
                sid = src["id"]
                try:
                    _update_single_source(src, state, adapter, job.emit)
                    job.succeeded.append(sid)
                    job.emit("ok", f"Finished {src.get('label', sid)}")
                    save_state(state, paths)
                except Exception as exc:
                    job.failed.append({"id": sid, "error": str(exc)})
                    job.emit("error", f"Failed {src.get('label', sid)}: {exc}")
                    state["results"].setdefault(sid, {"id": sid})
                    state["results"][sid]["status"] = "error"
                    state["results"][sid]["message"] = str(exc)
                    state["results"][sid]["checked_at"] = _utc_now()
                    save_state(state, paths)

            final_status = "done" if not job.failed else ("partial" if job.succeeded else "failed")
            job.emit(
                "ok" if final_status == "done" else "warn",
                f"Update complete: {len(job.succeeded)} succeeded, {len(job.failed)} failed.",
            )
            job.finish(final_status)
        except Exception as exc:
            job.emit("error", f"Fatal update error: {exc}")
            job.finish("failed")

    def _run_install_job(
        self,
        job: UpdateJob,
        selected: list[dict[str, Any]],
        adapter: AgentAdapter,
        enable: bool,
    ) -> None:
        try:
            mode_lbl = "enabled" if enable else "disabled by default"
            job.emit(
                "info",
                f"Installing {len(selected)} catalog item(s) for {adapter.label} ({mode_lbl})...",
            )
            try:
                backup_path = adapter.backup_config(job.emit)
                job.backup_path = str(backup_path)
            except Exception as exc:
                job.emit("warn", f"Backup skipped: {exc}")

            for entry in selected:
                cid = str(entry["id"])
                try:
                    res = install_catalog_entry(entry, adapter, job.emit, enable=enable)
                    job.succeeded.append(cid)
                    if res.get("status") == "manual":
                        job.emit("warn", f"Manual steps needed for {entry.get('label', cid)}")
                    else:
                        job.emit("ok", f"Installed {entry.get('label', cid)}")
                except Exception as exc:
                    job.failed.append({"id": cid, "error": str(exc)})
                    job.emit("error", f"Failed {entry.get('label', cid)}: {exc}")

            final_status = "done" if not job.failed else ("partial" if job.succeeded else "failed")
            job.emit(
                "ok" if final_status == "done" else "warn",
                f"Install complete: {len(job.succeeded)} succeeded, {len(job.failed)} failed.",
            )
            job.finish(final_status)
        except Exception as exc:
            job.emit("error", f"Fatal install error: {exc}")
            job.finish("failed")


job_manager = JobManager()
