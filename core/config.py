"""Paths, validation, atomic I/O, and subprocess environment helpers for agent-skill-manager."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

APP_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = APP_DIR / "data"
STATIC_DIR = APP_DIR / "static"

DEFAULT_PORT = 8742
MAX_AUTO_BACKUPS = 10
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._@-]+$")


def _xdg_dir(env_var: str, fallback: Path) -> Path:
    raw = os.environ.get(env_var, "").strip()
    if raw:
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
    return fallback


@dataclass(frozen=True)
class AppPaths:
    """Resolved filesystem paths, injectable for isolated tests."""

    home: Path
    app_dir: Path
    data_dir: Path
    static_dir: Path
    user_config_dir: Path
    user_state_dir: Path
    user_presets_file: Path
    updater_state_file: Path
    claude_mcp_sidecar: Path
    backups_dir: Path
    catalog_file: Path
    default_presets_file: Path
    sources_file: Path

    @property
    def gemini_config_dir(self) -> Path:
        return self.home / ".gemini" / "config"

    @property
    def agents_dir(self) -> Path:
        return self.home / ".agents"

    @property
    def codex_dir(self) -> Path:
        return self.home / ".codex"

    @property
    def codex_config_file(self) -> Path:
        return self.codex_dir / "config.toml"

    @property
    def claude_dir(self) -> Path:
        return self.home / ".claude"

    @property
    def claude_settings_file(self) -> Path:
        return self.claude_dir / "settings.json"

    @property
    def claude_json_file(self) -> Path:
        return self.home / ".claude.json"


def default_paths(
    home: Path | None = None,
    xdg_config_home: Path | None = None,
    xdg_state_home: Path | None = None,
    xdg_data_home: Path | None = None,
    app_dir: Path | None = None,
) -> AppPaths:
    """Construct AppPaths using Path.home() and XDG base directories."""
    resolved_home = (home or Path.home()).resolve()
    resolved_app = (app_dir or APP_DIR).resolve()
    data_dir = resolved_app / "data"
    static_dir = resolved_app / "static"

    if xdg_config_home is not None:
        cfg_base = xdg_config_home.resolve()
    elif home is not None:
        cfg_base = resolved_home / ".config"
    else:
        cfg_base = _xdg_dir("XDG_CONFIG_HOME", resolved_home / ".config")

    if xdg_state_home is not None:
        state_base = xdg_state_home.resolve()
    elif home is not None:
        state_base = resolved_home / ".local" / "state"
    else:
        state_base = _xdg_dir("XDG_STATE_HOME", resolved_home / ".local" / "state")

    # xdg_data_home accepted for symmetry/future extensions
    _ = xdg_data_home

    user_config_dir = cfg_base / "agent-skill-manager"
    user_state_dir = state_base / "agent-skill-manager"

    return AppPaths(
        home=resolved_home,
        app_dir=resolved_app,
        data_dir=data_dir,
        static_dir=static_dir,
        user_config_dir=user_config_dir,
        user_state_dir=user_state_dir,
        user_presets_file=user_config_dir / "presets.json",
        updater_state_file=user_state_dir / "updater_state.json",
        claude_mcp_sidecar=user_state_dir / "claude_disabled_mcps.json",
        backups_dir=user_state_dir / "backups",
        catalog_file=data_dir / "catalog.json",
        default_presets_file=data_dir / "presets.json",
        sources_file=data_dir / "sources.json",
    )


def get_env_port() -> int:
    raw = os.environ.get("ASM_PORT") or os.environ.get("AGY_MANAGER_PORT") or str(DEFAULT_PORT)
    return int(raw)


def is_debug_enabled() -> bool:
    return bool(os.environ.get("ASM_DEBUG") or os.environ.get("AGY_MANAGER_DEBUG"))


def resolve_bin(name: str, fallbacks: list[Path] | None = None) -> str:
    """Resolve an executable on PATH or known user-local locations."""
    found = shutil.which(name)
    if found:
        return found
    for candidate in fallbacks or []:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return name


def find_bin(name: str, home: Path | None = None) -> str | None:
    """Return full path to executable if installed, else None."""
    base = home or Path.home()
    found = shutil.which(name)
    if found:
        return found
    for candidate in (
        base / ".local" / "bin" / name,
        base / ".cargo" / "bin" / name,
        base / ".npm-global" / "bin" / name,
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def validate_name(name: str, label: str = "name") -> str:
    """Ensure a skill, plugin, preset, or source identifier is safe for paths and args."""
    if not isinstance(name, str) or not name:
        raise ValueError(f"Invalid {label}: empty")
    if name in (".", "..") or "/" in name or "\\" in name or ".." in name:
        raise ValueError(f"Invalid {label}: {name!r}")
    if not SAFE_NAME_RE.match(name):
        raise ValueError(f"Invalid {label}: {name!r}")
    return name


def subprocess_env(home: Path | None = None) -> dict[str, str]:
    """Return process env with ~/.local/bin and ~/.cargo/bin on PATH."""
    base = home or Path.home()
    env = os.environ.copy()
    extra = [str(base / ".local" / "bin"), str(base / ".cargo" / "bin")]
    current = env.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    for path in reversed(extra):
        if path not in parts:
            parts.insert(0, path)
    env["PATH"] = os.pathsep.join(parts)
    return env


def read_json_safe(path: Path, default: Any = None) -> Any:
    """Read and decode JSON file, returning default if missing or malformed."""
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    """Write text atomically via sibling temp file, preserving existing mode if unspecified."""
    existing_mode: int | None = None
    if mode is None and path.exists():
        try:
            existing_mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            existing_mode = None
    target_mode = mode if mode is not None else existing_mode

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if target_mode is not None:
            try:
                os.chmod(tmp_name, target_mode)
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def atomic_write_json(path: Path, data: Any, mode: int | None = None) -> None:
    """Atomically write formatted JSON with trailing newline."""
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, payload, mode=mode)
