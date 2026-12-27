"""Shared skill discovery, SKILL.md frontmatter parsing, plugin footprint, and atomic toggling."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .config import move_dir_safe, validate_name


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _fold_block_scalar(lines: list[str], folded: bool) -> str:
    if not lines:
        return ""
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return ""
    indent = min(len(line) - len(line.lstrip(" ")) for line in non_empty)
    stripped = [line[indent:] if len(line) >= indent else "" for line in lines]
    if not folded:
        return "\n".join(stripped).strip()
    paragraphs: list[str] = []
    current: list[str] = []
    for line in stripped:
        if not line.strip():
            if current:
                paragraphs.append(" ".join(current))
                current = []
            paragraphs.append("")
        else:
            current.append(line.strip())
    if current:
        paragraphs.append(" ".join(current))
    return "\n".join(paragraphs).strip()


def parse_frontmatter(skill_md_path: Path) -> dict[str, Any]:
    """Parse leading YAML frontmatter from SKILL.md without external dependencies."""
    try:
        text = skill_md_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {
            "name": "",
            "description": "",
            "full_chars": 0,
            "meta_chars": 0,
            "est_tokens": 0,
        }

    full_chars = len(text)
    fields: dict[str, str] = {}
    lines = text.splitlines()

    if lines and lines[0].strip() == "---":
        fm_lines: list[str] = []
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                fm_lines = lines[1:idx]
                break

        i = 0
        while i < len(fm_lines):
            raw = fm_lines[i]
            if not raw.strip() or raw.lstrip().startswith("#"):
                i += 1
                continue
            if raw[0] in (" ", "\t") or ":" not in raw:
                i += 1
                continue
            key, rest = raw.split(":", 1)
            key = key.strip()
            val = rest.strip()
            if val in (">", ">-", ">+", "|", "|-", "|+"):
                folded = val.startswith(">")
                block: list[str] = []
                i += 1
                while i < len(fm_lines):
                    nxt = fm_lines[i]
                    if nxt.strip() == "" or nxt[0] in (" ", "\t"):
                        block.append(nxt)
                        i += 1
                    else:
                        break
                fields[key] = _fold_block_scalar(block, folded=folded)
                continue
            fields[key] = _strip_quotes(val)
            i += 1

    name = fields.get("name", "").strip()
    description = " ".join(fields.get("description", "").split()).strip()
    meta_chars = len(name) + len(description)
    est_tokens = max(1, round(meta_chars / 4)) if meta_chars > 0 else 0
    return {
        "name": name,
        "description": description,
        "full_chars": full_chars,
        "meta_chars": meta_chars,
        "est_tokens": est_tokens,
    }


def measure_plugin_footprint(plugin_path: Path) -> dict[str, int]:
    """Estimate always-on metadata and rule tokens for a plugin directory."""
    meta_chars = 0
    rule_chars = 0
    skills_dir = plugin_path / "skills"
    if skills_dir.is_dir():
        try:
            for child in skills_dir.iterdir():
                skill_md = child / "SKILL.md"
                if skill_md.is_file():
                    meta = parse_frontmatter(skill_md)
                    meta_chars += meta["meta_chars"]
        except OSError:
            pass

    rules_dir = plugin_path / "rules"
    if rules_dir.is_dir():
        try:
            for rule_file in rules_dir.glob("*.md"):
                if rule_file.is_file():
                    try:
                        rule_chars += len(rule_file.read_text(encoding="utf-8", errors="replace"))
                    except OSError:
                        pass
        except OSError:
            pass

    return {
        "meta_chars": meta_chars,
        "rule_chars": rule_chars,
        "est_meta_tokens": round(meta_chars / 4) if meta_chars else 0,
        "est_rule_tokens": round(rule_chars / 4) if rule_chars else 0,
    }


def read_plugin_description(plugin_path: Path) -> str:
    """Read plugin description from known manifest locations."""
    for candidate in (
        plugin_path / "plugin.json",
        plugin_path / ".antigravity-plugin" / "plugin.json",
        plugin_path / ".gemini-plugin" / "plugin.json",
        plugin_path / ".claude-plugin" / "plugin.json",
    ):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                desc = str(data.get("description", "")).strip()
                if desc:
                    return desc
            except (OSError, json.JSONDecodeError):
                pass
    return ""


def read_plugin_version(plugin_path: Path) -> str:
    """Read plugin version from known manifest locations."""
    for candidate in (
        plugin_path / "plugin.json",
        plugin_path / ".antigravity-plugin" / "plugin.json",
        plugin_path / ".gemini-plugin" / "plugin.json",
        plugin_path / ".claude-plugin" / "plugin.json",
    ):
        if candidate.is_file():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                ver = str(data.get("version", "")).strip()
                if ver:
                    return ver
            except (OSError, json.JSONDecodeError):
                pass
    return ""


def _scan_dir(base: Path, enabled: bool, scope: str = "") -> list[dict[str, Any]]:
    if not base.exists():
        return []
    items: list[dict[str, Any]] = []
    try:
        entries = sorted(base.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []

    for entry in entries:
        if entry.name.startswith("."):
            continue
        is_symlink = entry.is_symlink()
        symlink_target = None
        if is_symlink:
            try:
                symlink_target = os.readlink(entry)
            except OSError:
                symlink_target = None
        if not entry.is_dir():
            continue

        skill_md = entry / "SKILL.md"
        has_skill_md = skill_md.is_file()
        meta = (
            parse_frontmatter(skill_md)
            if has_skill_md
            else {
                "name": "",
                "description": "",
                "full_chars": 0,
                "meta_chars": 0,
                "est_tokens": 0,
            }
        )
        items.append(
            {
                "id": entry.name,
                "name": meta["name"] or entry.name,
                "description": meta["description"],
                "enabled": enabled,
                "path": str(entry),
                "scope": scope,
                "is_symlink": is_symlink,
                "symlink_target": symlink_target,
                "has_skill_md": has_skill_md,
                "meta_chars": meta["meta_chars"],
                "full_chars": meta["full_chars"],
                "est_tokens": meta["est_tokens"],
            }
        )
    return items


def list_skills_in_roots(roots: list[tuple[Path, Path, str]]) -> list[dict[str, Any]]:
    """List standalone skills across one or more (enabled_dir, disabled_dir, scope) roots.

    When the same skill ID exists across multiple roots, the earlier (primary) root wins.
    """
    seen: set[str] = set()
    skills: list[dict[str, Any]] = []
    for enabled_dir, disabled_dir, scope in roots:
        root_items = _scan_dir(enabled_dir, enabled=True, scope=scope) + _scan_dir(
            disabled_dir, enabled=False, scope=scope
        )
        for item in root_items:
            sid = item["id"]
            if sid in seen:
                continue
            seen.add(sid)
            skills.append(item)
    skills.sort(key=lambda s: s["id"].lower())
    return skills


def find_skill_in_roots(
    roots: list[tuple[Path, Path, str]],
    skill_id: str,
) -> tuple[Path | None, bool | None, tuple[Path, Path, str] | None]:
    """Return (path, is_enabled, owning_root) for an existing skill across roots."""
    safe = validate_name(skill_id, "skill id")
    for root in roots:
        enabled_dir, disabled_dir, _scope = root
        enabled_path = enabled_dir / safe
        disabled_path = disabled_dir / safe
        if os.path.lexists(enabled_path):
            return enabled_path, True, root
        if os.path.lexists(disabled_path):
            return disabled_path, False, root
    return None, None, None


def toggle_skill_in_roots(
    roots: list[tuple[Path, Path, str]],
    skill_id: str,
    enable: bool,
) -> dict[str, Any]:
    """Atomically move a skill folder or symlink between skills/ and skills-disabled/."""
    safe = validate_name(skill_id, "skill id")
    _existing_path, _is_enabled, owner = find_skill_in_roots(roots, safe)
    if owner is None:
        raise FileNotFoundError(f"Skill {safe!r} not found")

    enabled_dir, disabled_dir, scope = owner
    enabled_dir.mkdir(parents=True, exist_ok=True)
    disabled_dir.mkdir(parents=True, exist_ok=True)

    src = (disabled_dir if enable else enabled_dir) / safe
    dst = (enabled_dir if enable else disabled_dir) / safe

    src_exists = os.path.lexists(src)
    dst_exists = os.path.lexists(dst)

    if dst_exists and not src_exists:
        return {"id": safe, "enabled": enable, "changed": False, "path": str(dst), "scope": scope}
    if not src_exists:
        raise FileNotFoundError(f"Skill {safe!r} not found")
    if dst_exists:
        raise FileExistsError(
            f"Skill {safe!r} exists in both skills/ and skills-disabled/; refusing to overwrite"
        )

    move_dir_safe(src, dst)
    return {"id": safe, "enabled": enable, "changed": True, "path": str(dst), "scope": scope}
