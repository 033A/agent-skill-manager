"""Multi-select composable workflow presets: union, preview, apply, and XDG-persisted CRUD."""

from __future__ import annotations

import fnmatch
import re
from itertools import combinations
from typing import Any

from .adapters.base import AgentAdapter
from .catalog import build_catalog_lookup, lookup_catalog_entry, resolve_plugin_equivalents
from .config import AppPaths, atomic_write_json, find_bin, read_json_safe, validate_name

SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(text: str) -> str:
    slug = SLUG_RE.sub("-", text.lower()).strip("-")
    return slug or "preset"


def _normalize_loaded_preset(preset: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(preset.get("id", "")),
        "name": str(preset.get("name", preset.get("id", ""))),
        "description": str(preset.get("description", "")),
        "builtin": bool(preset.get("builtin", False)),
        "plugins": sorted({str(p) for p in (preset.get("plugins") or []) if str(p).strip()}),
        "skills": sorted({str(s) for s in (preset.get("skills") or []) if str(s).strip()}),
        "mcps": sorted({str(m) for m in (preset.get("mcps") or []) if str(m).strip()}),
        "tools": sorted({str(t) for t in (preset.get("tools") or []) if str(t).strip()}),
    }


def load_presets(paths: AppPaths) -> list[dict[str, Any]]:
    source = paths.user_presets_file if paths.user_presets_file.is_file() else paths.default_presets_file
    data = read_json_safe(source, [])
    if not isinstance(data, list):
        return []
    return [_normalize_loaded_preset(p) for p in data if isinstance(p, dict) and p.get("id")]


def save_presets(presets: list[dict[str, Any]], paths: AppPaths) -> None:
    """Persist presets to XDG user config without modifying tracked data/presets.json."""
    atomic_write_json(paths.user_presets_file, presets)


def _normalize_preset_fields(payload: dict[str, Any], preset_id: str, builtin: bool) -> dict[str, Any]:
    name = str(payload.get("name", "")).strip()
    if not name:
        raise ValueError("Preset name is required")
    description = str(payload.get("description", "")).strip()
    raw_plugins = payload.get("plugins") or []
    raw_skills = payload.get("skills") or []
    raw_mcps = payload.get("mcps") or []
    raw_tools = payload.get("tools") or []
    if (
        not isinstance(raw_plugins, list)
        or not isinstance(raw_skills, list)
        or not isinstance(raw_mcps, list)
        or not isinstance(raw_tools, list)
    ):
        raise ValueError("plugins, skills, mcps, and tools must be arrays")
    plugins = sorted({validate_name(str(p), "plugin name") for p in raw_plugins if str(p).strip()})
    skills = sorted({validate_name(str(s), "skill id") for s in raw_skills if str(s).strip()})
    mcps = sorted({validate_name(str(m), "mcp server name") for m in raw_mcps if str(m).strip()})
    tools = sorted({validate_name(str(t), "tool name") for t in raw_tools if str(t).strip()})
    return {
        "id": preset_id,
        "name": name,
        "description": description,
        "builtin": builtin,
        "plugins": plugins,
        "skills": skills,
        "mcps": mcps,
        "tools": tools,
    }


def create_preset(payload: dict[str, Any], paths: AppPaths) -> dict[str, Any]:
    presets = load_presets(paths)
    existing_ids = {p["id"] for p in presets}
    requested_id = str(payload.get("id", "")).strip()
    base_id = (
        validate_name(requested_id, "preset id")
        if requested_id
        else _slugify(str(payload.get("name", "")))
    )
    preset_id = base_id
    counter = 2
    while preset_id in existing_ids:
        preset_id = f"{base_id}-{counter}"
        counter += 1
    preset = _normalize_preset_fields(payload, preset_id=preset_id, builtin=False)
    presets.append(preset)
    save_presets(presets, paths)
    return preset


def update_preset(preset_id: str, payload: dict[str, Any], paths: AppPaths) -> dict[str, Any]:
    safe = validate_name(preset_id, "preset id")
    presets = load_presets(paths)
    for idx, existing in enumerate(presets):
        if existing["id"] == safe:
            updated = _normalize_preset_fields(
                payload,
                preset_id=safe,
                builtin=bool(existing.get("builtin", False)),
            )
            presets[idx] = updated
            save_presets(presets, paths)
            return updated
    raise FileNotFoundError(f"Preset {safe!r} not found")


def delete_preset(preset_id: str, paths: AppPaths) -> dict[str, Any]:
    safe = validate_name(preset_id, "preset id")
    presets = load_presets(paths)
    kept = [p for p in presets if p["id"] != safe]
    if len(kept) == len(presets):
        raise FileNotFoundError(f"Preset {safe!r} not found")
    save_presets(kept, paths)
    return {"id": safe, "deleted": True}


def _match_plugin(target: str, plugins: list[dict[str, Any]]) -> dict[str, Any] | None:
    for p in plugins:
        if p["name"] == target or p.get("short_name") == target:
            return p
    return None


def _expand_skill_targets(targets: set[str], skills: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """Expand glob patterns (like roblox-*) against installed skills."""
    installed_ids = [s["id"] for s in skills]
    matched: set[str] = set()
    missing: set[str] = set()
    for target in sorted(targets):
        if "*" in target or "?" in target:
            hits = [sid for sid in installed_ids if fnmatch.fnmatch(sid, target)]
            if hits:
                matched.update(hits)
            else:
                missing.add(target)
        elif target in installed_ids:
            matched.add(target)
        else:
            missing.add(target)
    return matched, missing


def _make_missing_record(
    item_id: str,
    kind: str,
    lookup: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    cat = lookup_catalog_entry(lookup, kind, item_id)
    if cat is None:
        return {
            "id": item_id,
            "kind": kind,
            "catalog_id": None,
            "label": item_id,
            "repo": "",
            "install_method": "manual",
            "installable": False,
            "est_tokens": 0,
        }
    return {
        "id": item_id,
        "kind": kind,
        "catalog_id": cat["id"],
        "label": cat.get("label", item_id),
        "repo": cat.get("repo", ""),
        "install_method": cat.get("install_method", "manual"),
        "installable": cat.get("install_method") != "manual",
        "est_tokens": int(cat.get("est_tokens", 0)),
    }


def compute_preset_union(
    preset_ids: list[str],
    presets: list[dict[str, Any]],
    adapter: AgentAdapter,
    plugins: list[dict[str, Any]],
    skills: list[dict[str, Any]],
    mcps: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute union of selected presets, token preview, and missing catalog items."""
    by_id = {p["id"]: p for p in presets}
    selected_presets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for pid in preset_ids:
        safe = validate_name(str(pid), "preset id")
        if safe in seen_ids:
            continue
        if safe not in by_id:
            raise FileNotFoundError(f"Preset {safe!r} not found")
        seen_ids.add(safe)
        selected_presets.append(by_id[safe])

    raw_plugins: set[str] = set()
    raw_skills: set[str] = set()
    raw_mcps: set[str] = set()
    raw_tools: set[str] = set()
    for preset in selected_presets:
        raw_plugins.update(preset.get("plugins") or [])
        raw_skills.update(preset.get("skills") or [])
        raw_mcps.update(preset.get("mcps") or [])
        raw_tools.update(preset.get("tools") or [])

    lookup = build_catalog_lookup(catalog)
    want_plugin_canonical: set[str] = set()
    want_skill_ids: set[str] = set()
    want_mcp_names: set[str] = set()
    missing_items: list[dict[str, Any]] = []

    skill_by_id = {s["id"]: s for s in skills}
    mcp_by_name = {m["name"]: m for m in mcps}

    # Resolve plugins (with capability-aware skill/MCP mapping on agents without plugins like Codex)
    for target in sorted(raw_plugins):
        matched_plugin = _match_plugin(target, plugins)
        if matched_plugin is not None:
            want_plugin_canonical.add(matched_plugin["name"])
        elif not adapter.supports_plugins:
            eq_skills, eq_mcps = resolve_plugin_equivalents(target, skills, mcps, lookup)
            if eq_skills or eq_mcps:
                want_skill_ids.update(eq_skills)
                want_mcp_names.update(eq_mcps)
            else:
                missing_items.append(_make_missing_record(target, "plugin", lookup))
        else:
            missing_items.append(_make_missing_record(target, "plugin", lookup))

    # Resolve standalone skills (supports glob patterns)
    matched_skills, missing_skills = _expand_skill_targets(raw_skills, skills)
    want_skill_ids.update(matched_skills)
    for sid in sorted(missing_skills):
        missing_items.append(_make_missing_record(sid, "skill", lookup))

    # Resolve MCP servers
    for mname in sorted(raw_mcps):
        if mname in mcp_by_name:
            want_mcp_names.add(mname)
        else:
            missing_items.append(_make_missing_record(mname, "mcp", lookup))

    # Resolve CLI tools
    for tname in sorted(raw_tools):
        if find_bin(tname, adapter.paths.home) is None:
            missing_items.append(_make_missing_record(tname, "tool", lookup))

    # Calculate current vs projected always-on token footprint
    current_tokens = (
        sum(int(p.get("est_meta_tokens", 0)) + int(p.get("est_rule_tokens", 0)) for p in plugins if p["enabled"])
        + sum(int(s.get("est_tokens", 0)) for s in skills if s["enabled"])
    )
    projected_plugin_tokens = sum(
        int(p.get("est_meta_tokens", 0)) + int(p.get("est_rule_tokens", 0))
        for p in plugins
        if p["name"] in want_plugin_canonical
    )
    projected_skill_tokens = sum(
        int(s.get("est_tokens", 0)) for s in skills if s["id"] in want_skill_ids
    )
    projected_tokens = projected_plugin_tokens + projected_skill_tokens

    changes_plugins = sum(1 for p in plugins if bool(p["enabled"]) != (p["name"] in want_plugin_canonical))
    changes_skills = sum(1 for s in skills if bool(s["enabled"]) != (s["id"] in want_skill_ids))
    changes_mcps = sum(1 for m in mcps if bool(m["enabled"]) != (m["name"] in want_mcp_names))

    # Deduplicate missing items by (catalog_id or id, kind)
    dedup_missing: list[dict[str, Any]] = []
    seen_missing: set[tuple[str, str]] = set()
    for item in missing_items:
        key = (item["kind"], item["id"])
        if key not in seen_missing:
            seen_missing.add(key)
            dedup_missing.append(item)

    return {
        "preset_ids": [p["id"] for p in selected_presets],
        "preset_names": [p["name"] for p in selected_presets],
        "plugins": sorted(want_plugin_canonical),
        "skills": sorted(want_skill_ids),
        "mcps": sorted(want_mcp_names),
        "tools": sorted(raw_tools),
        "raw_plugins": sorted(raw_plugins),
        "raw_skills": sorted(raw_skills),
        "raw_mcps": sorted(raw_mcps),
        "current_tokens": current_tokens,
        "est_tokens": projected_tokens,
        "delta_tokens": projected_tokens - current_tokens,
        "changes_needed": changes_plugins + changes_skills + changes_mcps,
        "missing_items": dedup_missing,
    }


def annotate_presets_missing(
    presets: list[dict[str, Any]],
    adapter: AgentAdapter,
    plugins: list[dict[str, Any]],
    skills: list[dict[str, Any]],
    mcps: list[dict[str, Any]],
    catalog: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach `missing_items`, `est_tokens`, and capability-aware `display_counts` for UI chips."""
    out: list[dict[str, Any]] = []
    for preset in presets:
        union = compute_preset_union([preset["id"]], presets, adapter, plugins, skills, mcps, catalog)
        if adapter.supports_plugins:
            display_counts = {
                "plugins": len(preset.get("plugins") or []),
                "skills": len(preset.get("skills") or []),
                "mcps": len(preset.get("mcps") or []),
            }
        else:
            display_counts = {
                "plugins": 0,
                "skills": len(union["skills"]),
                "mcps": len(union["mcps"]),
            }
        out.append(
            {
                **preset,
                "est_tokens": union["est_tokens"],
                "missing_items": union["missing_items"],
                "display_counts": display_counts,
            }
        )
    return out


def detect_active_presets(
    presets: list[dict[str, Any]],
    plugins: list[dict[str, Any]],
    skills: list[dict[str, Any]],
    mcps: list[dict[str, Any]],
    adapter: AgentAdapter | None = None,
    catalog: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Return exact single preset match, or smallest exact union (up to 2 presets)."""
    enabled_plugins = {p["name"] for p in plugins if p["enabled"]}
    enabled_plugins_short = {p.get("short_name", p["name"]) for p in plugins if p["enabled"]}
    enabled_skills = {s["id"] for s in skills if s["enabled"]}
    enabled_mcps = {m["name"] for m in mcps if m["enabled"]}
    pluginless_agent = adapter is not None and not adapter.supports_plugins
    lookup = build_catalog_lookup(catalog or []) if pluginless_agent else {}

    def _matches_set(chosen: list[dict[str, Any]]) -> bool:
        p_set: set[str] = set()
        s_set: set[str] = set()
        m_set: set[str] = set()
        for preset in chosen:
            if pluginless_agent:
                for pname in preset.get("plugins") or []:
                    eq_skills, eq_mcps = resolve_plugin_equivalents(pname, skills, mcps, lookup)
                    s_set.update(eq_skills)
                    m_set.update(eq_mcps)
                matched_skills, _missing = _expand_skill_targets(set(preset.get("skills") or []), skills)
                s_set.update(matched_skills)
                m_set.update(preset.get("mcps") or [])
            else:
                p_set.update(preset.get("plugins") or [])
                s_set.update(preset.get("skills") or [])
                m_set.update(preset.get("mcps") or [])
        if pluginless_agent:
            return s_set == enabled_skills and m_set == enabled_mcps
        plugins_ok = (p_set == enabled_plugins) or (p_set == enabled_plugins_short)
        return plugins_ok and s_set == enabled_skills and m_set == enabled_mcps

    # 1. Exact single match
    for preset in presets:
        if _matches_set([preset]):
            return [preset["id"]]

    # 2. Exact union of 2 presets
    if len(presets) <= 20:
        for pair in combinations(presets, 2):
            if _matches_set(list(pair)):
                return [pair[0]["id"], pair[1]["id"]]
    return []


def detect_active_preset(
    presets: list[dict[str, Any]],
    plugins: list[dict[str, Any]],
    skills: list[dict[str, Any]],
    mcps: list[dict[str, Any]],
) -> str | None:
    active = detect_active_presets(presets, plugins, skills, mcps)
    return active[0] if len(active) == 1 else None


def apply_presets(
    preset_ids: list[str],
    adapter: AgentAdapter,
    paths: AppPaths,
    catalog: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Apply the union of one or more presets without failing on uninstalled items."""
    from .catalog import load_catalog

    presets = load_presets(paths)
    plugins = adapter.list_plugins()
    skills = adapter.list_skills()
    mcps = adapter.list_mcps()
    loaded_catalog = catalog if catalog is not None else load_catalog(paths)

    union = compute_preset_union(preset_ids, presets, adapter, plugins, skills, mcps, loaded_catalog)
    want_plugins = set(union["plugins"])
    want_skills = set(union["skills"])
    want_mcps = set(union["mcps"])

    changed_plugins: list[dict[str, Any]] = []
    changed_skills: list[dict[str, Any]] = []
    changed_mcps: list[dict[str, Any]] = []
    errors: list[str] = []

    for plugin in plugins:
        name = plugin["name"]
        desired = name in want_plugins
        if bool(plugin["enabled"]) != desired:
            try:
                adapter.toggle_plugin(name, desired)
                changed_plugins.append({"name": name, "enabled": desired})
            except Exception as exc:
                errors.append(f"Plugin {name}: {exc}")

    for skill in skills:
        skill_id = skill["id"]
        desired = skill_id in want_skills
        if bool(skill["enabled"]) != desired:
            try:
                adapter.toggle_skill(skill_id, desired)
                changed_skills.append({"id": skill_id, "enabled": desired})
            except Exception as exc:
                errors.append(f"Skill {skill_id}: {exc}")

    for mcp in mcps:
        name = mcp["name"]
        desired = name in want_mcps
        if bool(mcp["enabled"]) != desired:
            try:
                adapter.toggle_mcp(name, desired)
                changed_mcps.append({"name": name, "enabled": desired})
            except Exception as exc:
                errors.append(f"MCP {name}: {exc}")

    return {
        "presets": union["preset_ids"],
        "preset_names": union["preset_names"],
        "changed_plugins": changed_plugins,
        "changed_skills": changed_skills,
        "changed_mcps": changed_mcps,
        "missing_items": union["missing_items"],
        "missing_plugins": [m["id"] for m in union["missing_items"] if m["kind"] == "plugin"],
        "missing_skills": [m["id"] for m in union["missing_items"] if m["kind"] == "skill"],
        "missing_mcps": [m["id"] for m in union["missing_items"] if m["kind"] == "mcp"],
        "est_tokens": union["est_tokens"],
        "errors": errors,
    }


def apply_preset(preset_id: str, adapter: AgentAdapter, paths: AppPaths) -> dict[str, Any]:
    res = apply_presets([preset_id], adapter, paths)
    res["preset"] = preset_id
    return res
