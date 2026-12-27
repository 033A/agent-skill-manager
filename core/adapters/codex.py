"""OpenAI Codex CLI adapter (~/.agents/skills, ~/.codex/skills, ~/.codex/config.toml)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Callable

from ..config import AppPaths, copytree_safe, find_bin, validate_name
from ..skills import find_skill_in_roots, list_skills_in_roots, toggle_skill_in_roots
from ..toml_editor import parse_codex_mcps, set_codex_mcp_enabled, upsert_codex_mcp_server
from .base import AgentAdapter


class CodexAdapter(AgentAdapter):
    id = "codex"
    label = "Codex"
    supports_plugins = False
    supports_skills = True
    supports_mcps = True

    def __init__(self, paths: AppPaths) -> None:
        super().__init__(paths)
        self.agents_skills_dir = paths.agents_dir / "skills"
        self.agents_skills_disabled_dir = paths.agents_dir / "skills-disabled"
        self.codex_dir = paths.codex_dir
        self.codex_skills_dir = self.codex_dir / "skills"
        self.codex_skills_disabled_dir = self.codex_dir / "skills-disabled"
        self.config_toml = paths.codex_config_file

    def hints(self) -> dict[str, str]:
        return {
            "plugins": "Codex CLI has no native plugin registry; presets automatically map plugins to standalone skills and MCP servers.",
            "skills": "Moved atomically between <code>~/.agents/skills/</code> (and <code>~/.codex/skills/</code> if present) and <code>skills-disabled/</code>.",
            "mcps": "Toggles <code>enabled = true/false</code> in <code>~/.codex/config.toml</code> while preserving comments and formatting.",
            "backup": "~/.codex/ & ~/.agents/skills/",
        }

    def detect(self) -> dict[str, Any]:
        codex_bin = find_bin("codex", self.paths.home)
        codex_exists = self.codex_dir.is_dir()
        agents_skills_exists = self.agents_skills_dir.is_dir()
        return {
            "detected": bool(codex_bin or codex_exists or agents_skills_exists),
            "cli": codex_bin or "",
            "codex_dir": str(self.codex_dir),
            "codex_exists": codex_exists,
            "agents_skills_exists": agents_skills_exists,
            "config_toml": str(self.config_toml),
        }

    def skill_roots(self) -> list[tuple[Path, Path, str]]:
        roots: list[tuple[Path, Path, str]] = [
            (self.agents_skills_dir, self.agents_skills_disabled_dir, "~/.agents")
        ]
        if self.codex_skills_dir.is_dir() or self.codex_skills_disabled_dir.is_dir():
            roots.append(
                (self.codex_skills_dir, self.codex_skills_disabled_dir, "~/.codex")
            )
        return roots

    def list_plugins(self) -> list[dict[str, Any]]:
        return []

    def list_skills(self) -> list[dict[str, Any]]:
        return list_skills_in_roots(self.skill_roots())

    def find_skill_location(self, skill_id: str) -> tuple[Path | None, bool | None]:
        path, enabled, _owner = find_skill_in_roots(self.skill_roots(), skill_id)
        return path, enabled

    def toggle_skill(self, skill_id: str, enable: bool) -> dict[str, Any]:
        return toggle_skill_in_roots(self.skill_roots(), skill_id, enable)

    def list_mcps(self) -> list[dict[str, Any]]:
        return parse_codex_mcps(self.config_toml)

    def toggle_mcp(self, name: str, enable: bool) -> dict[str, Any]:
        safe = validate_name(name, "mcp server name")
        return set_codex_mcp_enabled(self.config_toml, safe, enable)

    def add_mcp_disabled(self, name: str, cfg: dict[str, Any]) -> dict[str, Any]:
        safe = validate_name(name, "mcp server name")
        return upsert_codex_mcp_server(self.config_toml, safe, cfg, enabled=False)

    def backup_config(self, log_fn: Callable[[str, str], None]) -> Path:
        dest = self._create_backup_dir()
        if self.config_toml.is_file():
            shutil.copy2(self.config_toml, dest / "config.toml")
        for dir_path, name in (
            (self.agents_skills_dir, "agents-skills"),
            (self.agents_skills_disabled_dir, "agents-skills-disabled"),
            (self.codex_skills_dir, "codex-skills"),
            (self.codex_skills_disabled_dir, "codex-skills-disabled"),
        ):
            if dir_path.is_dir():
                copytree_safe(
                    dir_path,
                    dest / name,
                    ignore=shutil.ignore_patterns(".git"),
                )
        self._prune_backups()
        log_fn("info", f"Backed up Codex config to {dest}")
        return dest
