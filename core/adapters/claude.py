"""Anthropic Claude Code adapter (~/.claude/plugins + settings.json, skills, ~/.claude.json + sidecar)."""

from __future__ import annotations

import shutil
import stat
from pathlib import Path
from typing import Any, Callable

from ..config import AppPaths, atomic_write_json, copytree_safe, find_bin, is_windows, read_json_safe, validate_name
from ..skills import (
    find_skill_in_roots,
    list_skills_in_roots,
    measure_plugin_footprint,
    read_plugin_description,
    read_plugin_version,
    toggle_skill_in_roots,
)
from .base import AgentAdapter

IGNORED_PLUGIN_DIRS = {"cache", "marketplaces", "repos", "temp", "tmp"}


def _file_mode_or_default(path: Path, default: int = 0o600) -> int | None:
    if is_windows():
        return None
    if path.exists():
        try:
            return stat.S_IMODE(path.stat().st_mode)
        except OSError:
            pass
    return default


class ClaudeAdapter(AgentAdapter):
    id = "claude"
    label = "Claude Code"
    supports_plugins = True
    supports_skills = True
    supports_mcps = True

    def __init__(self, paths: AppPaths) -> None:
        super().__init__(paths)
        self.claude_dir = paths.claude_dir
        self.plugins_dir = self.claude_dir / "plugins"
        self.installed_plugins_file = self.plugins_dir / "installed_plugins.json"
        self.settings_file = paths.claude_settings_file
        self.skills_enabled_dir = self.claude_dir / "skills"
        self.skills_disabled_dir = self.claude_dir / "skills-disabled"
        self.claude_json_file = paths.claude_json_file
        self.mcp_sidecar_file = paths.claude_mcp_sidecar

    def hints(self) -> dict[str, str]:
        return {
            "plugins": "Toggles <code>enabledPlugins</code> in <code>~/.claude/settings.json</code> (preserves env, hooks, permissions).",
            "skills": "Moved atomically between <code>~/.claude/skills/</code> and <code>skills-disabled/</code> (symlinks preserved).",
            "mcps": "Moves disabled MCP servers from <code>~/.claude.json</code> to sidecar backup (configs never lost).",
            "backup": "~/.claude/ & ~/.claude.json",
        }

    def detect(self) -> dict[str, Any]:
        claude_bin = find_bin("claude", self.paths.home)
        dir_exists = self.claude_dir.is_dir()
        json_exists = self.claude_json_file.is_file()
        return {
            "detected": bool(claude_bin or dir_exists or json_exists),
            "cli": claude_bin or "",
            "claude_dir": str(self.claude_dir),
            "dir_exists": dir_exists,
            "claude_json_exists": json_exists,
        }

    def plugin_dir(self) -> Path:
        return self.plugins_dir

    def skill_roots(self) -> list[tuple[Path, Path, str]]:
        return [(self.skills_enabled_dir, self.skills_disabled_dir, "~/.claude")]

    def _read_settings(self) -> dict[str, Any]:
        data = read_json_safe(self.settings_file, {})
        return data if isinstance(data, dict) else {}

    def _read_enabled_plugins(self) -> dict[str, bool]:
        settings = self._read_settings()
        raw = settings.get("enabledPlugins")
        if not isinstance(raw, dict):
            return {}
        return {str(k): bool(v) for k, v in raw.items()}

    def _read_installed_plugins_manifest(self) -> dict[str, dict[str, Any]]:
        data = read_json_safe(self.installed_plugins_file, {})
        if not isinstance(data, dict):
            return {}
        # Claude Code v2 format: {"version": 2, "plugins": {"name@mkt": [{"installPath": ..., "version": ...}]}}
        source = data.get("plugins") if isinstance(data.get("plugins"), dict) else data
        out: dict[str, dict[str, Any]] = {}
        for key, val in source.items():
            if key in ("version", "schemaVersion"):
                continue
            record: dict[str, Any] = {}
            if isinstance(val, list) and val:
                first = val[0]
                if isinstance(first, dict):
                    record = first
            elif isinstance(val, dict):
                record = val
            else:
                continue
            out[str(key)] = record
        return out

    def list_plugins(self) -> list[dict[str, Any]]:
        enabled_map = self._read_enabled_plugins()
        manifest_map = self._read_installed_plugins_manifest()

        discovered: dict[str, dict[str, Any]] = {}

        # 1. From installed_plugins.json
        for key, meta in manifest_map.items():
            install_path_str = str(meta.get("installPath") or meta.get("path") or "")
            p_path = Path(install_path_str) if install_path_str else Path()
            short_name = key.split("@", 1)[0]
            version = str(meta.get("version") or "")
            if not version and install_path_str and p_path.is_dir():
                version = read_plugin_version(p_path)
            skills_dir = p_path / "skills" if install_path_str else None
            skills = (
                sorted(c.name for c in skills_dir.iterdir() if c.is_dir() and not c.name.startswith("."))
                if skills_dir and skills_dir.is_dir()
                else []
            )
            rules_dir = p_path / "rules" if install_path_str else None
            rules = (
                sorted(r.name for r in rules_dir.glob("*.md") if r.is_file())
                if rules_dir and rules_dir.is_dir()
                else []
            )
            footprint = (
                measure_plugin_footprint(p_path)
                if install_path_str and p_path.is_dir()
                else {"meta_chars": 0, "rule_chars": 0, "est_meta_tokens": 0, "est_rule_tokens": 0}
            )
            description = (
                read_plugin_description(p_path) if install_path_str and p_path.is_dir() else ""
            )
            discovered[key] = {
                "name": key,
                "short_name": short_name,
                "enabled": enabled_map.get(key, True),
                "version": version,
                "description": description,
                "path": install_path_str,
                "skills": skills,
                "skill_count": len(skills),
                "rules": rules,
                "rule_count": len(rules),
                "mcpServers": [],
                "mcp_count": 0,
                **footprint,
            }

        # 2. Direct subdirs inside ~/.claude/plugins/
        if self.plugins_dir.is_dir():
            try:
                entries = sorted(self.plugins_dir.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                entries = []
            for entry in entries:
                if entry.name.startswith(".") or entry.name in IGNORED_PLUGIN_DIRS:
                    continue
                if not entry.is_dir():
                    continue
                if entry.name in discovered or any(
                    v["short_name"] == entry.name for v in discovered.values()
                ):
                    continue
                skills_dir = entry / "skills"
                skills = (
                    sorted(c.name for c in skills_dir.iterdir() if c.is_dir() and not c.name.startswith("."))
                    if skills_dir.is_dir()
                    else []
                )
                rules_dir = entry / "rules"
                rules = (
                    sorted(r.name for r in rules_dir.glob("*.md") if r.is_file())
                    if rules_dir.is_dir()
                    else []
                )
                footprint = measure_plugin_footprint(entry)
                discovered[entry.name] = {
                    "name": entry.name,
                    "short_name": entry.name,
                    "enabled": enabled_map.get(entry.name, True),
                    "version": read_plugin_version(entry),
                    "description": read_plugin_description(entry),
                    "path": str(entry),
                    "skills": skills,
                    "skill_count": len(skills),
                    "rules": rules,
                    "rule_count": len(rules),
                    "mcpServers": [],
                    "mcp_count": 0,
                    **footprint,
                }

        # 3. Any keys listed in enabledPlugins not yet discovered on disk
        for key, is_on in enabled_map.items():
            if key in discovered:
                continue
            short_name = key.split("@", 1)[0]
            discovered[key] = {
                "name": key,
                "short_name": short_name,
                "enabled": is_on,
                "version": "",
                "description": "Configured in settings.json enabledPlugins",
                "path": "",
                "skills": [],
                "skill_count": 0,
                "rules": [],
                "rule_count": 0,
                "mcpServers": [],
                "mcp_count": 0,
                "meta_chars": 0,
                "rule_chars": 0,
                "est_meta_tokens": 0,
                "est_rule_tokens": 0,
            }

        plugins = list(discovered.values())
        plugins.sort(key=lambda p: p["name"].lower())
        return plugins

    def toggle_plugin(self, name: str, enable: bool) -> dict[str, Any]:
        safe = validate_name(name, "plugin name")
        existing = self.list_plugins()
        match = next((p for p in existing if p["name"] == safe), None)
        if match is None:
            # Allow toggling by short_name if unambiguous
            short_matches = [p for p in existing if p["short_name"] == safe]
            if len(short_matches) == 1:
                match = short_matches[0]
            else:
                raise FileNotFoundError(f"Plugin {safe!r} is not installed")

        canonical = match["name"]
        if match["enabled"] == enable:
            return {"name": canonical, "enabled": enable, "changed": False}

        settings = self._read_settings()
        enabled_plugins = settings.get("enabledPlugins")
        if not isinstance(enabled_plugins, dict):
            enabled_plugins = {}
            settings["enabledPlugins"] = enabled_plugins
        enabled_plugins[canonical] = bool(enable)
        mode = _file_mode_or_default(self.settings_file, 0o600)
        atomic_write_json(self.settings_file, settings, mode=mode)
        return {"name": canonical, "enabled": enable, "changed": True}

    def list_skills(self) -> list[dict[str, Any]]:
        return list_skills_in_roots(self.skill_roots())

    def find_skill_location(self, skill_id: str) -> tuple[Path | None, bool | None]:
        path, enabled, _owner = find_skill_in_roots(self.skill_roots(), skill_id)
        return path, enabled

    def toggle_skill(self, skill_id: str, enable: bool) -> dict[str, Any]:
        return toggle_skill_in_roots(self.skill_roots(), skill_id, enable)

    def _read_claude_json(self) -> dict[str, Any]:
        data = read_json_safe(self.claude_json_file, {})
        return data if isinstance(data, dict) else {}

    def _read_sidecar(self) -> dict[str, Any]:
        data = read_json_safe(self.mcp_sidecar_file, {"mcpServers": {}})
        if not isinstance(data, dict):
            return {"mcpServers": {}}
        if not isinstance(data.get("mcpServers"), dict):
            data["mcpServers"] = {}
        return data

    @staticmethod
    def _format_mcp_entry(name: str, cfg: dict[str, Any], enabled: bool) -> dict[str, Any]:
        url = str(cfg.get("url") or cfg.get("serverUrl") or "")
        cmd = str(cfg.get("command") or "")
        args = cfg.get("args")
        env_obj = cfg.get("env")
        return {
            "name": name,
            "type": str(cfg.get("type") or ("http" if url else "stdio")).lower(),
            "enabled": enabled,
            "target": url or cmd,
            "args": [str(a) for a in args] if isinstance(args, list) else [],
            "env_keys": sorted(env_obj.keys()) if isinstance(env_obj, dict) else [],
        }

    def list_mcps(self) -> list[dict[str, Any]]:
        claude_data = self._read_claude_json()
        active_servers = claude_data.get("mcpServers")
        if not isinstance(active_servers, dict):
            active_servers = {}
        sidecar = self._read_sidecar()
        disabled_servers = sidecar["mcpServers"]

        merged: dict[str, dict[str, Any]] = {}
        for name, cfg in active_servers.items():
            if isinstance(cfg, dict):
                merged[str(name)] = self._format_mcp_entry(str(name), cfg, enabled=True)
        for name, cfg in disabled_servers.items():
            if str(name) not in merged and isinstance(cfg, dict):
                merged[str(name)] = self._format_mcp_entry(str(name), cfg, enabled=False)
        return sorted(merged.values(), key=lambda m: m["name"].lower())

    def toggle_mcp(self, name: str, enable: bool) -> dict[str, Any]:
        safe = validate_name(name, "mcp server name")
        claude_data = self._read_claude_json()
        active_servers = claude_data.get("mcpServers")
        if not isinstance(active_servers, dict):
            active_servers = {}
        sidecar = self._read_sidecar()
        disabled_servers = sidecar["mcpServers"]

        in_active = safe in active_servers
        in_sidecar = safe in disabled_servers

        if enable:
            if in_active:
                return {"name": safe, "enabled": True, "changed": False}
            if not in_sidecar:
                raise FileNotFoundError(f"MCP server {safe!r} is not configured")
            # Crash-safe enable: write to ~/.claude.json FIRST, then remove from sidecar
            cfg = disabled_servers[safe]
            active_servers[safe] = cfg
            claude_data["mcpServers"] = active_servers
            mode = _file_mode_or_default(self.claude_json_file, 0o600)
            atomic_write_json(self.claude_json_file, claude_data, mode=mode)
            del disabled_servers[safe]
            atomic_write_json(self.mcp_sidecar_file, sidecar, mode=0o600)
            return {"name": safe, "enabled": True, "changed": True}

        if in_sidecar and not in_active:
            return {"name": safe, "enabled": False, "changed": False}
        if not in_active:
            raise FileNotFoundError(f"MCP server {safe!r} is not configured")
        # Crash-safe disable: write to sidecar FIRST, then remove from ~/.claude.json
        cfg = active_servers[safe]
        disabled_servers[safe] = cfg
        atomic_write_json(self.mcp_sidecar_file, sidecar, mode=0o600)
        del active_servers[safe]
        claude_data["mcpServers"] = active_servers
        mode = _file_mode_or_default(self.claude_json_file, 0o600)
        atomic_write_json(self.claude_json_file, claude_data, mode=mode)
        return {"name": safe, "enabled": False, "changed": True}

    def add_mcp_disabled(self, name: str, cfg: dict[str, Any]) -> dict[str, Any]:
        safe = validate_name(name, "mcp server name")
        claude_data = self._read_claude_json()
        active_servers = claude_data.get("mcpServers") if isinstance(claude_data.get("mcpServers"), dict) else {}
        if safe in active_servers:
            return {"name": safe, "added": False, "enabled": True}
        sidecar = self._read_sidecar()
        if safe in sidecar["mcpServers"]:
            return {"name": safe, "added": False, "enabled": False}
        sidecar["mcpServers"][safe] = dict(cfg)
        atomic_write_json(self.mcp_sidecar_file, sidecar, mode=0o600)
        return {"name": safe, "added": True, "enabled": False}

    def backup_config(self, log_fn: Callable[[str, str], None]) -> Path:
        dest = self._create_backup_dir(mode=0o700)
        for file_path, name in (
            (self.settings_file, "settings.json"),
            (self.claude_json_file, "claude.json"),
            (self.mcp_sidecar_file, "claude_disabled_mcps.json"),
        ):
            if file_path.is_file():
                shutil.copy2(file_path, dest / name)
        for dir_path, name in (
            (self.skills_enabled_dir, "skills"),
            (self.skills_disabled_dir, "skills-disabled"),
            (self.plugins_dir, "plugins"),
        ):
            if dir_path.is_dir():
                copytree_safe(
                    dir_path,
                    dest / name,
                    ignore=shutil.ignore_patterns(".git"),
                )
        self._prune_backups()
        log_fn("info", f"Backed up Claude Code config to {dest}")
        return dest
