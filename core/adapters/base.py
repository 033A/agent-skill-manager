"""Base adapter contract and shared summary/backup helpers."""

from __future__ import annotations

import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..config import MAX_AUTO_BACKUPS, AppPaths, is_windows, rmtree_safe


class AgentAdapter:
    """Common interface for managing plugins, standalone skills, and MCP servers."""

    id: str = ""
    label: str = ""
    supports_plugins: bool = True
    supports_skills: bool = True
    supports_mcps: bool = True

    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths

    def hints(self) -> dict[str, str]:
        return {
            "plugins": "",
            "skills": "",
            "mcps": "",
            "backup": str(self.paths.backups_dir / self.id),
        }

    def detect(self) -> dict[str, Any]:
        raise NotImplementedError

    def list_plugins(self) -> list[dict[str, Any]]:
        return []

    def toggle_plugin(self, name: str, enable: bool) -> dict[str, Any]:
        raise NotImplementedError(f"{self.label} does not support plugins")

    def skill_roots(self) -> list[tuple[Path, Path, str]]:
        return []

    def primary_skill_dirs(self) -> tuple[Path, Path]:
        roots = self.skill_roots()
        if not roots:
            raise RuntimeError(f"{self.label} does not define skill directories")
        return roots[0][0], roots[0][1]

    def list_skills(self) -> list[dict[str, Any]]:
        return []

    def toggle_skill(self, skill_id: str, enable: bool) -> dict[str, Any]:
        raise NotImplementedError(f"{self.label} does not support skills")

    def find_skill_location(self, skill_id: str) -> tuple[Path | None, bool | None]:
        return None, None

    def list_mcps(self) -> list[dict[str, Any]]:
        return []

    def toggle_mcp(self, name: str, enable: bool) -> dict[str, Any]:
        raise NotImplementedError(f"{self.label} does not support MCP servers")

    def add_mcp_disabled(self, name: str, cfg: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError(f"{self.label} does not support adding MCP servers")

    def plugin_dir(self) -> Path | None:
        return None

    def backup_config(self, log_fn: Callable[[str, str], None]) -> Path:
        raise NotImplementedError

    def _create_backup_dir(self, mode: int | None = None) -> Path:
        agent_backups = self.paths.backups_dir / self.id
        agent_backups.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = agent_backups / f"asm-{stamp}"
        suffix = 1
        while dest.exists():
            suffix += 1
            dest = agent_backups / f"asm-{stamp}-{suffix}"
        dest.mkdir(parents=True, exist_ok=True)
        if mode is not None and not is_windows():
            try:
                dest.chmod(mode)
            except OSError:
                pass
        return dest

    def _prune_backups(self) -> None:
        agent_backups = self.paths.backups_dir / self.id
        if not agent_backups.is_dir():
            return
        auto_backups = sorted(
            [p for p in agent_backups.iterdir() if p.is_dir() and p.name.startswith("asm-")],
            key=lambda p: p.name,
        )
        while len(auto_backups) > MAX_AUTO_BACKUPS:
            oldest = auto_backups.pop(0)
            rmtree_safe(oldest, ignore_errors=True)

    @staticmethod
    def build_summary(
        plugins: list[dict[str, Any]],
        skills: list[dict[str, Any]],
        mcps: list[dict[str, Any]],
    ) -> dict[str, int]:
        enabled_plugins = [p for p in plugins if p.get("enabled")]
        enabled_skills = [s for s in skills if s.get("enabled")]
        enabled_mcps = [m for m in mcps if m.get("enabled")]
        plugin_meta_tokens = sum(int(p.get("est_meta_tokens", 0)) for p in enabled_plugins)
        plugin_rule_tokens = sum(int(p.get("est_rule_tokens", 0)) for p in enabled_plugins)
        skill_meta_tokens = sum(int(s.get("est_tokens", 0)) for s in enabled_skills)
        return {
            "plugins_enabled": len(enabled_plugins),
            "plugins_total": len(plugins),
            "skills_enabled": len(enabled_skills),
            "skills_total": len(skills),
            "mcps_enabled": len(enabled_mcps),
            "mcps_total": len(mcps),
            "plugin_meta_tokens": plugin_meta_tokens,
            "plugin_rule_tokens": plugin_rule_tokens,
            "skill_meta_tokens": skill_meta_tokens,
            "total_est_tokens": plugin_meta_tokens + plugin_rule_tokens + skill_meta_tokens,
        }

    def info(self) -> dict[str, Any]:
        det = self.detect()
        return {
            "id": self.id,
            "label": self.label,
            "detected": bool(det.get("detected")),
            "details": det,
            "supports_plugins": self.supports_plugins,
            "supports_skills": self.supports_skills,
            "supports_mcps": self.supports_mcps,
            "hints": self.hints(),
        }
