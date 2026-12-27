"""Cross-agent skill sync with dry-run preview, backups, and symlink/copy safety."""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from .adapters import get_adapter
from .adapters.base import AgentAdapter
from .config import AppPaths, copytree_safe, is_windows, move_dir_safe, rmtree_safe
from .skills import parse_frontmatter

NATIVE_RUNTIME_FILES = (
    "mcp_config.json",
    "mcp.json",
    "server.json",
    "index.js",
    "server.mjs",
    "hook.mjs",
    "cli.mjs",
)
NATIVE_RUNTIME_DIRS = ("hooks", "rules")


def _detect_native_runtime_parts(plugin_path: Path, plugin_meta: dict[str, Any]) -> list[str]:
    parts: list[str] = []
    if int(plugin_meta.get("mcp_count", 0)) > 0:
        parts.append("MCP server")
    if int(plugin_meta.get("rule_count", 0)) > 0:
        parts.append("rules")
    for fname in NATIVE_RUNTIME_FILES:
        if (plugin_path / fname).is_file():
            if fname in ("mcp_config.json", "mcp.json", "server.json"):
                if "MCP config" not in parts:
                    parts.append("MCP config")
            elif fname not in parts:
                parts.append(fname)
    for dname in NATIVE_RUNTIME_DIRS:
        if (plugin_path / dname).is_dir() and dname not in parts:
            parts.append(f"{dname}/")
    return parts


def _collect_source_items(
    source_adapter: AgentAdapter,
    include_plugin_skills: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect syncable skills and incompatible native plugin runtimes from source agent."""
    syncable: list[dict[str, Any]] = []
    incompatible: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for skill in source_adapter.list_skills():
        sid = str(skill["id"])
        if sid in seen_ids:
            continue
        seen_ids.add(sid)
        syncable.append(
            {
                "id": sid,
                "name": str(skill.get("name") or sid),
                "source_path": str(skill["path"]),
                "enabled": bool(skill.get("enabled", False)),
                "est_tokens": int(skill.get("est_tokens", 0)),
                "is_symlink": bool(skill.get("is_symlink", False)),
                "source_kind": "standalone",
                "source_label": "Standalone",
            }
        )

    if include_plugin_skills and source_adapter.supports_plugins:
        for plugin in source_adapter.list_plugins():
            raw_path = str(plugin.get("path") or "")
            if not raw_path:
                continue
            plugin_path = Path(raw_path)
            if not plugin_path.is_dir():
                continue

            runtime_parts = _detect_native_runtime_parts(plugin_path, plugin)
            if runtime_parts:
                incompatible.append(
                    {
                        "id": str(plugin["name"]),
                        "label": str(plugin["name"]),
                        "reason": "Skipped: requires native plugin",
                        "details": ", ".join(runtime_parts),
                    }
                )

            skills_dir = plugin_path / "skills"
            if not skills_dir.is_dir():
                continue
            try:
                children = sorted(skills_dir.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for child in children:
                if child.name.startswith(".") or not child.is_dir():
                    continue
                skill_md = child / "SKILL.md"
                if not skill_md.is_file():
                    continue
                if child.name in seen_ids:
                    continue
                seen_ids.add(child.name)
                meta = parse_frontmatter(skill_md)
                syncable.append(
                    {
                        "id": child.name,
                        "name": meta["name"] or child.name,
                        "source_path": str(child),
                        "enabled": bool(plugin.get("enabled", False)),
                        "est_tokens": int(meta["est_tokens"]),
                        "is_symlink": child.is_symlink(),
                        "source_kind": "plugin",
                        "source_label": f"Plugin: {plugin['name']}",
                    }
                )

    syncable.sort(key=lambda item: item["id"].lower())
    incompatible.sort(key=lambda item: item["id"].lower())
    return syncable, incompatible


def _normalize_sync_options(
    source_agent: str,
    target_agents: list[str],
    paths: AppPaths,
    dest_state: str,
    mode: str,
) -> tuple[AgentAdapter, list[AgentAdapter], str, str, bool]:
    source = get_adapter(source_agent, paths)
    if not target_agents:
        raise ValueError("Select at least one target agent")
    targets: list[AgentAdapter] = []
    seen: set[str] = set()
    for tid in target_agents:
        t_clean = str(tid).strip()
        if not t_clean or t_clean == source.id or t_clean in seen:
            continue
        seen.add(t_clean)
        targets.append(get_adapter(t_clean, paths))
    if not targets:
        raise ValueError("Select at least one target agent different from the source agent")

    norm_dest = (dest_state or "disabled").strip().lower()
    if norm_dest not in ("disabled", "match"):
        raise ValueError(f"Invalid dest_state: {dest_state!r} (expected 'disabled' or 'match')")

    norm_mode = (mode or "copy").strip().lower()
    if norm_mode not in ("copy", "symlink"):
        raise ValueError(f"Invalid mode: {mode!r} (expected 'copy' or 'symlink')")

    symlink_supported = not is_windows()
    effective_mode = "copy" if not symlink_supported else norm_mode
    return source, targets, norm_dest, effective_mode, symlink_supported


def preview_skill_sync(
    source_agent: str,
    target_agents: list[str],
    paths: AppPaths,
    include_plugin_skills: bool = True,
    dest_state: str = "disabled",
    mode: str = "copy",
    overwrite: bool = False,
) -> dict[str, Any]:
    """Build a dry-run preview diff for syncing skills from one agent to one or more targets."""
    source, targets, norm_dest, effective_mode, symlink_supported = _normalize_sync_options(
        source_agent, target_agents, paths, dest_state, mode
    )
    syncable, incompatible = _collect_source_items(source, include_plugin_skills=include_plugin_skills)

    target_previews: list[dict[str, Any]] = []
    total_to_add = 0
    total_skipped = 0
    total_incompatible = 0
    total_added_tokens = 0
    total_synced_tokens = 0

    for target in targets:
        target_enabled_dir, target_disabled_dir = target.primary_skill_dirs()
        to_add: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        for item in syncable:
            sid = item["id"]
            src_resolved = Path(item["source_path"]).resolve()
            existing_path, existing_enabled = target.find_skill_location(sid)
            target_enabled = item["enabled"] if norm_dest == "match" else False
            target_dir = target_enabled_dir if target_enabled else target_disabled_dir

            if existing_path is not None:
                try:
                    same_path = existing_path.resolve() == src_resolved
                except OSError:
                    same_path = False
                if same_path:
                    skipped.append(
                        {
                            "id": sid,
                            "source_label": item["source_label"],
                            "reason": "Already points to same source path",
                            "existing_path": str(existing_path),
                        }
                    )
                    continue
                if not overwrite:
                    skipped.append(
                        {
                            "id": sid,
                            "source_label": item["source_label"],
                            "reason": "Already exists in target",
                            "existing_path": str(existing_path),
                        }
                    )
                    continue

            record = {
                "id": sid,
                "name": item["name"],
                "source_path": item["source_path"],
                "source_kind": item["source_kind"],
                "source_label": item["source_label"],
                "source_enabled": item["enabled"],
                "target_enabled": target_enabled,
                "target_path": str(target_dir / sid),
                "overwrite": existing_path is not None,
                "existing_path": str(existing_path) if existing_path is not None else None,
                "existing_enabled": existing_enabled,
                "est_tokens": item["est_tokens"],
            }
            to_add.append(record)

        target_added_tokens = sum(r["est_tokens"] for r in to_add if r["target_enabled"])
        target_synced_tokens = sum(r["est_tokens"] for r in to_add)

        target_incompat = [dict(x) for x in incompatible] if not target.supports_plugins else []

        total_to_add += len(to_add)
        total_skipped += len(skipped)
        total_incompatible += len(target_incompat)
        total_added_tokens += target_added_tokens
        total_synced_tokens += target_synced_tokens

        target_previews.append(
            {
                "agent": target.id,
                "label": target.label,
                "supports_plugins": target.supports_plugins,
                "to_add": to_add,
                "skipped": skipped,
                "incompatible": target_incompat,
                "est_added_tokens": target_added_tokens,
                "total_synced_tokens": target_synced_tokens,
            }
        )

    return {
        "source_agent": source.id,
        "source_label": source.label,
        "target_agents": [t.id for t in targets],
        "include_plugin_skills": include_plugin_skills,
        "dest_state": norm_dest,
        "requested_mode": mode,
        "effective_mode": effective_mode,
        "symlink_supported": symlink_supported,
        "overwrite": bool(overwrite),
        "targets": target_previews,
        "totals": {
            "to_add": total_to_add,
            "skipped": total_skipped,
            "incompatible": total_incompatible,
            "est_added_tokens": total_added_tokens,
            "total_synced_tokens": total_synced_tokens,
        },
    }


def _remove_existing_entry(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif os.path.lexists(path):
        rmtree_safe(path)


def apply_skill_sync(
    source_agent: str,
    target_agents: list[str],
    paths: AppPaths,
    include_plugin_skills: bool = True,
    dest_state: str = "disabled",
    mode: str = "copy",
    overwrite: bool = False,
) -> dict[str, Any]:
    """Backup target agent configs and perform atomic skill copies or symlinks."""
    preview = preview_skill_sync(
        source_agent=source_agent,
        target_agents=target_agents,
        paths=paths,
        include_plugin_skills=include_plugin_skills,
        dest_state=dest_state,
        mode=mode,
        overwrite=overwrite,
    )
    effective_mode = preview["effective_mode"]
    results: list[dict[str, Any]] = []
    total_added = 0
    total_overwritten = 0
    total_skipped = 0
    total_errors = 0

    for t_preview in preview["targets"]:
        target_adapter = get_adapter(t_preview["agent"], paths)
        target_enabled_dir, target_disabled_dir = target_adapter.primary_skill_dirs()
        to_add = t_preview["to_add"]
        backup_path: str | None = None
        added: list[str] = []
        overwritten: list[str] = []
        errors: list[str] = []

        if to_add:
            target_enabled_dir.mkdir(parents=True, exist_ok=True)
            target_disabled_dir.mkdir(parents=True, exist_ok=True)
            bp = target_adapter.backup_config(lambda _lvl, _msg: None)
            backup_path = str(bp)

            for record in to_add:
                sid = record["id"]
                real_src = Path(record["source_path"]).resolve()
                dst_parent = target_enabled_dir if record["target_enabled"] else target_disabled_dir
                dst = dst_parent / sid
                existing_str = record.get("existing_path")
                existing_path = Path(existing_str) if existing_str else None
                try:
                    if not real_src.is_dir():
                        raise FileNotFoundError(f"Source directory missing: {real_src}")

                    if effective_mode == "copy":
                        tmp = dst_parent / f".{sid}.asm-sync-{uuid.uuid4().hex[:8]}"
                        try:
                            copytree_safe(real_src, tmp, ignore=shutil.ignore_patterns(".git"))
                            if existing_path is not None and os.path.lexists(existing_path):
                                _remove_existing_entry(existing_path)
                            if os.path.lexists(dst):
                                _remove_existing_entry(dst)
                            move_dir_safe(tmp, dst)
                        except Exception:
                            rmtree_safe(tmp, ignore_errors=True)
                            raise
                    else:
                        if existing_path is not None and os.path.lexists(existing_path):
                            _remove_existing_entry(existing_path)
                        if os.path.lexists(dst):
                            _remove_existing_entry(dst)
                        os.symlink(str(real_src), str(dst))

                    added.append(sid)
                    if record.get("overwrite"):
                        overwritten.append(sid)
                except Exception as exc:
                    errors.append(f"{sid}: {exc}")

        total_added += len(added)
        total_overwritten += len(overwritten)
        total_skipped += len(t_preview["skipped"])
        total_errors += len(errors)

        results.append(
            {
                "agent": t_preview["agent"],
                "label": t_preview["label"],
                "backup_path": backup_path,
                "added": added,
                "overwritten": overwritten,
                "skipped": t_preview["skipped"],
                "incompatible": t_preview["incompatible"],
                "errors": errors,
            }
        )

    return {
        "source_agent": preview["source_agent"],
        "effective_mode": effective_mode,
        "symlink_supported": preview["symlink_supported"],
        "dest_state": preview["dest_state"],
        "overwrite": preview["overwrite"],
        "targets": results,
        "totals": {
            "added": total_added,
            "overwritten": total_overwritten,
            "skipped": total_skipped,
            "incompatible": preview["totals"]["incompatible"],
            "errors": total_errors,
            "est_added_tokens": preview["totals"]["est_added_tokens"],
        },
    }
