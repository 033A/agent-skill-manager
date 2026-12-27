"""Google Antigravity adapter (`agy plugin`, ~/.gemini/config/skills, `agy mcp` / mcp_config.json)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from ..config import (
    AppPaths,
    atomic_write_json,
    find_bin,
    read_json_safe,
    subprocess_env,
    validate_name,
)
from ..skills import (
    find_skill_in_roots,
    list_skills_in_roots,
    measure_plugin_footprint,
    read_plugin_description,
    read_plugin_version,
    toggle_skill_in_roots,
)
from .base import AgentAdapter


class AntigravityAdapter(AgentAdapter):
    id = "antigravity"
    label = "Antigravity"
    supports_plugins = True
    supports_skills = True
    supports_mcps = True

    def __init__(self, paths: AppPaths) -> None:
        super().__init__(paths)
        self.config_dir = paths.gemini_config_dir
        self.skills_enabled_dir = self.config_dir / "skills"
        self.skills_disabled_dir = self.config_dir / "skills-disabled"
        self.plugins_dir = self.config_dir / "plugins"
        self.mcp_config_file = self.config_dir / "mcp_config.json"

    def _agy_bin(self) -> str | None:
        return find_bin("agy", self.paths.home)

    def _use_cli(self) -> bool:
        """Only invoke live `agy` CLI when operating on the user's real HOME."""
        return self.paths.home == Path.home().resolve() and self._agy_bin() is not None

    def hints(self) -> dict[str, str]:
        return {
            "plugins": "Managed via <code>agy plugin enable / disable</code>.",
            "skills": "Moved atomically between <code>~/.gemini/config/skills/</code> and <code>skills-disabled/</code> (symlinks preserved).",
            "mcps": "Managed via <code>agy mcp enable / disable</code> and <code>~/.gemini/config/mcp_config.json</code> (preserves config).",
            "backup": "~/.gemini/config/",
        }

    def detect(self) -> dict[str, Any]:
        agy_bin = self._agy_bin()
        config_exists = self.config_dir.is_dir()
        return {
            "detected": bool(agy_bin or config_exists),
            "cli": agy_bin or "",
            "config_dir": str(self.config_dir),
            "config_exists": config_exists,
        }

    def plugin_dir(self) -> Path:
        return self.plugins_dir

    def skill_roots(self) -> list[tuple[Path, Path, str]]:
        return [(self.skills_enabled_dir, self.skills_disabled_dir, "~/.gemini/config")]

    def _list_plugins_from_fs(self) -> list[dict[str, Any]]:
        if not self.plugins_dir.is_dir():
            return []
        plugins: list[dict[str, Any]] = []
        try:
            entries = sorted(self.plugins_dir.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return []
        for entry in entries:
            if entry.name.startswith(".") or not entry.is_dir():
                continue
            skills_dir = entry / "skills"
            skill_names = (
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
            plugins.append(
                {
                    "name": entry.name,
                    "short_name": entry.name,
                    "enabled": True,
                    "version": read_plugin_version(entry),
                    "description": read_plugin_description(entry),
                    "path": str(entry),
                    "skills": skill_names,
                    "skill_count": len(skill_names),
                    "rules": rules,
                    "rule_count": len(rules),
                    "mcpServers": [],
                    "mcp_count": 0,
                    **footprint,
                }
            )
        return plugins

    def list_plugins(self) -> list[dict[str, Any]]:
        if not self._use_cli():
            return self._list_plugins_from_fs()
        agy_bin = self._agy_bin()
        assert agy_bin is not None
        try:
            proc = subprocess.run(
                [agy_bin, "plugin", "list", "--json"],
                capture_output=True,
                text=True,
                timeout=15,
                env=subprocess_env(self.paths.home),
            )
            if proc.returncode != 0:
                return self._list_plugins_from_fs()
            raw = json.loads(proc.stdout or "[]")
            if not isinstance(raw, list):
                return self._list_plugins_from_fs()
        except Exception:
            return self._list_plugins_from_fs()

        plugins: list[dict[str, Any]] = []
        for entry in raw:
            name = str(entry.get("name", ""))
            path_str = str(entry.get("path", ""))
            p_path = Path(path_str) if path_str else Path()
            skills = list(entry.get("skills") or [])
            rules = list(entry.get("rules") or [])
            mcps = list(entry.get("mcpServers") or [])
            footprint = (
                measure_plugin_footprint(p_path)
                if path_str and p_path.is_dir()
                else {"meta_chars": 0, "rule_chars": 0, "est_meta_tokens": 0, "est_rule_tokens": 0}
            )
            description = read_plugin_description(p_path) if path_str and p_path.is_dir() else ""
            plugins.append(
                {
                    "name": name,
                    "short_name": name,
                    "enabled": bool(entry.get("enabled", False)),
                    "version": entry.get("version") or "",
                    "description": description,
                    "path": path_str,
                    "skills": sorted(skills),
                    "skill_count": len(skills),
                    "rules": rules,
                    "rule_count": len(rules),
                    "mcpServers": mcps,
                    "mcp_count": len(mcps),
                    **footprint,
                }
            )
        plugins.sort(key=lambda p: p["name"].lower())
        return plugins

    def toggle_plugin(self, name: str, enable: bool) -> dict[str, Any]:
        safe = validate_name(name, "plugin name")
        existing = {p["name"]: p for p in self.list_plugins()}
        if safe not in existing:
            raise FileNotFoundError(f"Plugin {safe!r} is not installed")
        if existing[safe]["enabled"] == enable:
            return {"name": safe, "enabled": enable, "changed": False}
        agy_bin = self._agy_bin()
        if not self._use_cli() or agy_bin is None:
            raise RuntimeError("`agy` CLI is not available to toggle Antigravity plugins")
        action = "enable" if enable else "disable"
        proc = subprocess.run(
            [agy_bin, "plugin", action, safe],
            capture_output=True,
            text=True,
            timeout=15,
            env=subprocess_env(self.paths.home),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"agy plugin {action} {safe} failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        return {"name": safe, "enabled": enable, "changed": True}

    def list_skills(self) -> list[dict[str, Any]]:
        return list_skills_in_roots(self.skill_roots())

    def find_skill_location(self, skill_id: str) -> tuple[Path | None, bool | None]:
        path, enabled, _owner = find_skill_in_roots(self.skill_roots(), skill_id)
        return path, enabled

    def toggle_skill(self, skill_id: str, enable: bool) -> dict[str, Any]:
        return toggle_skill_in_roots(self.skill_roots(), skill_id, enable)

    def _read_mcp_config(self) -> dict[str, Any]:
        data = read_json_safe(self.mcp_config_file, {})
        return data if isinstance(data, dict) else {}

    def _read_mcp_config_map(self) -> dict[str, dict[str, Any]]:
        raw = self._read_mcp_config()
        servers = raw.get("mcpServers")
        return servers if isinstance(servers, dict) else {}

    def _run_agy_mcp_list(self) -> list[dict[str, Any]]:
        agy_bin = self._agy_bin()
        if not self._use_cli() or agy_bin is None:
            raise RuntimeError("agy CLI unavailable")
        proc = subprocess.run(
            [agy_bin, "mcp", "list"],
            capture_output=True,
            text=True,
            timeout=15,
            env=subprocess_env(self.paths.home),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"agy mcp list failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )
        rows: list[dict[str, Any]] = []
        for raw_line in (proc.stdout or "").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("No MCP servers configured"):
                return []
            if line.startswith("NAME") and "STATUS" in line:
                continue
            parts = line.split(None, 3)
            if len(parts) < 3:
                continue
            name, transport, status = parts[0], parts[1], parts[2]
            target = parts[3] if len(parts) > 3 else ""
            rows.append(
                {
                    "name": name,
                    "type": transport.lower(),
                    "enabled": status.lower() == "enabled",
                    "target": target,
                }
            )
        return rows

    def list_mcps(self) -> list[dict[str, Any]]:
        cfg_map = self._read_mcp_config_map()
        cli_rows: list[dict[str, Any]] = []
        cli_error = False
        try:
            cli_rows = self._run_agy_mcp_list()
        except Exception:
            cli_error = True

        merged: dict[str, dict[str, Any]] = {}
        for row in cli_rows:
            name = row["name"]
            cfg = cfg_map.get(name, {}) if isinstance(cfg_map.get(name), dict) else {}
            args = cfg.get("args")
            env_obj = cfg.get("env")
            merged[name] = {
                "name": name,
                "type": row["type"],
                "enabled": row["enabled"],
                "target": row["target"]
                or str(cfg.get("serverUrl") or cfg.get("url") or cfg.get("command") or ""),
                "args": [str(a) for a in args] if isinstance(args, list) else [],
                "env_keys": sorted(env_obj.keys()) if isinstance(env_obj, dict) else [],
            }

        if cli_error or len(merged) < len(cfg_map):
            for name, cfg in cfg_map.items():
                if name in merged or not isinstance(cfg, dict):
                    continue
                url = str(cfg.get("serverUrl") or cfg.get("url") or "")
                cmd = str(cfg.get("command") or "")
                args = cfg.get("args")
                env_obj = cfg.get("env")
                merged[name] = {
                    "name": name,
                    "type": "http" if url else "stdio",
                    "enabled": not bool(cfg.get("disabled", False)),
                    "target": url or cmd,
                    "args": [str(a) for a in args] if isinstance(args, list) else [],
                    "env_keys": sorted(env_obj.keys()) if isinstance(env_obj, dict) else [],
                }
        return sorted(merged.values(), key=lambda m: m["name"].lower())

    def toggle_mcp(self, name: str, enable: bool) -> dict[str, Any]:
        safe = validate_name(name, "mcp server name")
        existing = {m["name"]: m for m in self.list_mcps()}
        if safe not in existing:
            raise FileNotFoundError(f"MCP server {safe!r} is not configured")
        if existing[safe]["enabled"] == enable:
            return {"name": safe, "enabled": enable, "changed": False}

        agy_bin = self._agy_bin()
        if self._use_cli() and agy_bin is not None:
            action = "enable" if enable else "disable"
            proc = subprocess.run(
                [agy_bin, "mcp", action, safe],
                capture_output=True,
                text=True,
                timeout=15,
                env=subprocess_env(self.paths.home),
            )
            if proc.returncode == 0:
                return {"name": safe, "enabled": enable, "changed": True}
            # Fall back to mcp_config.json only if server is present there
            raw = self._read_mcp_config()
            if isinstance(raw.get("mcpServers"), dict) and safe in raw["mcpServers"]:
                raw["mcpServers"][safe]["disabled"] = not enable
                atomic_write_json(self.mcp_config_file, raw)
                return {"name": safe, "enabled": enable, "changed": True}
            raise RuntimeError(
                f"agy mcp {action} {safe} failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
            )

        raw = self._read_mcp_config()
        servers = raw.get("mcpServers")
        if not isinstance(servers, dict) or safe not in servers:
            raise RuntimeError(f"Cannot toggle MCP {safe!r}: `agy` CLI unavailable and not in mcp_config.json")
        servers[safe]["disabled"] = not enable
        atomic_write_json(self.mcp_config_file, raw)
        return {"name": safe, "enabled": enable, "changed": True}

    def add_mcp_disabled(self, name: str, cfg: dict[str, Any]) -> dict[str, Any]:
        safe = validate_name(name, "mcp server name")
        raw = self._read_mcp_config()
        servers = raw.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            servers = {}
            raw["mcpServers"] = servers
        if safe in servers:
            return {"name": safe, "added": False, "enabled": not bool(servers[safe].get("disabled", False))}
        entry = dict(cfg)
        entry["disabled"] = True
        servers[safe] = entry
        atomic_write_json(self.mcp_config_file, raw)
        return {"name": safe, "added": True, "enabled": False}

    def backup_config(self, log_fn: Callable[[str, str], None]) -> Path:
        dest = self._create_backup_dir()
        if self.mcp_config_file.is_file():
            shutil.copy2(self.mcp_config_file, dest / "mcp_config.json")
        for dir_path, name in (
            (self.skills_enabled_dir, "skills"),
            (self.skills_disabled_dir, "skills-disabled"),
            (self.plugins_dir, "plugins"),
        ):
            if dir_path.is_dir():
                shutil.copytree(
                    dir_path,
                    dest / name,
                    symlinks=True,
                    ignore=shutil.ignore_patterns(".git"),
                )
        self._prune_backups()
        log_fn("info", f"Backed up Antigravity config to {dest}")
        return dest
