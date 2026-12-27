"""Adapter registry, auto-detection, and lightweight agent summaries."""

from __future__ import annotations

from typing import Any

from ..config import AppPaths, default_paths
from .antigravity import AntigravityAdapter
from .base import AgentAdapter
from .claude import ClaudeAdapter
from .codex import CodexAdapter

ADAPTER_ORDER: tuple[str, ...] = ("antigravity", "codex", "claude")

_ADAPTER_CLASSES: dict[str, type[AgentAdapter]] = {
    "antigravity": AntigravityAdapter,
    "codex": CodexAdapter,
    "claude": ClaudeAdapter,
}


def get_adapter(agent_id: str | None = None, paths: AppPaths | None = None) -> AgentAdapter:
    resolved = paths or default_paths()
    if not agent_id:
        agent_id = default_agent_id(resolved)
    cls = _ADAPTER_CLASSES.get(agent_id)
    if cls is None:
        raise ValueError(
            f"Unknown agent {agent_id!r}. Supported: {', '.join(ADAPTER_ORDER)}"
        )
    return cls(resolved)


def default_agent_id(paths: AppPaths | None = None) -> str:
    resolved = paths or default_paths()
    for agent_id in ADAPTER_ORDER:
        adapter = _ADAPTER_CLASSES[agent_id](resolved)
        if adapter.detect().get("detected"):
            return agent_id
    return ADAPTER_ORDER[0]


def list_agent_summaries(paths: AppPaths | None = None) -> list[dict[str, Any]]:
    resolved = paths or default_paths()
    summaries: list[dict[str, Any]] = []
    for agent_id in ADAPTER_ORDER:
        adapter = _ADAPTER_CLASSES[agent_id](resolved)
        det = adapter.detect()
        detected = bool(det.get("detected"))
        if detected:
            try:
                plugins = adapter.list_plugins()
            except Exception:
                plugins = []
            try:
                skills = adapter.list_skills()
            except Exception:
                skills = []
            try:
                mcps = adapter.list_mcps()
            except Exception:
                mcps = []
            summary = adapter.build_summary(plugins, skills, mcps)
        else:
            summary = adapter.build_summary([], [], [])
        summaries.append(
            {
                "id": adapter.id,
                "label": adapter.label,
                "detected": detected,
                "supports_plugins": adapter.supports_plugins,
                "supports_skills": adapter.supports_skills,
                "supports_mcps": adapter.supports_mcps,
                "summary": summary,
            }
        )
    return summaries


__all__ = [
    "ADAPTER_ORDER",
    "AgentAdapter",
    "AntigravityAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "default_agent_id",
    "get_adapter",
    "list_agent_summaries",
]
