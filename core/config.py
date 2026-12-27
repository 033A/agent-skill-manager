"""Paths, validation, atomic I/O, and subprocess environment helpers for agent-skill-manager."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import sys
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


def is_windows() -> bool:
    return sys.platform == "win32"


def _env_dir(env_var: str, fallback: Path) -> Path:
    raw = os.environ.get(env_var, "").strip()
    if raw:
        candidate = Path(raw)
        if candidate.is_absolute() or (
            is_windows() and len(raw) >= 3 and raw[1] == ":" and raw[2] in ("\\", "/")
        ):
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
    """Construct AppPaths using Path.home() and platform config/state directories."""
    resolved_home = (home or Path.home()).resolve()
    resolved_app = (app_dir or APP_DIR).resolve()
    data_dir = resolved_app / "data"
    static_dir = resolved_app / "static"

    if is_windows():
        default_cfg_base = resolved_home / "AppData" / "Roaming"
        default_state_base = resolved_home / "AppData" / "Local"
        if xdg_config_home is not None:
            cfg_base = xdg_config_home.resolve()
        elif home is not None:
            cfg_base = default_cfg_base
        else:
            cfg_base = _env_dir("APPDATA", default_cfg_base)

        if xdg_state_home is not None:
            state_base = xdg_state_home.resolve()
        elif home is not None:
            state_base = default_state_base
        else:
            state_base = _env_dir("LOCALAPPDATA", default_state_base)
    else:
        if xdg_config_home is not None:
            cfg_base = xdg_config_home.resolve()
        elif home is not None:
            cfg_base = resolved_home / ".config"
        else:
            cfg_base = _env_dir("XDG_CONFIG_HOME", resolved_home / ".config")

        if xdg_state_home is not None:
            state_base = xdg_state_home.resolve()
        elif home is not None:
            state_base = resolved_home / ".local" / "state"
        else:
            state_base = _env_dir("XDG_STATE_HOME", resolved_home / ".local" / "state")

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
        if candidate.is_file() and (is_windows() or os.access(candidate, os.X_OK)):
            return str(candidate)
    return name


def find_bin(name: str, home: Path | None = None) -> str | None:
    """Return full path to executable if installed, else None."""
    base = home or Path.home()
    found = shutil.which(name)
    if found:
        return found
    extra_path = subprocess_env(base).get("PATH")
    if extra_path:
        found = shutil.which(name, path=extra_path)
        if found:
            return found
    dirs = [
        base / ".local" / "bin",
        base / ".cargo" / "bin",
        base / ".npm-global" / "bin",
    ]
    if is_windows():
        appdata = os.environ.get("APPDATA", "").strip()
        dirs.append(Path(appdata) / "npm" if appdata else base / "AppData" / "Roaming" / "npm")
        dirs.append(base / ".npm-global")
        suffixes: tuple[str, ...] = ("", ".exe", ".cmd", ".bat")
    else:
        suffixes = ("",)
    for directory in dirs:
        for suffix in suffixes:
            candidate = directory / f"{name}{suffix}"
            if candidate.is_file() and (is_windows() or os.access(candidate, os.X_OK)):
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
    """Return process env with user-local bin directories on PATH."""
    base = home or Path.home()
    env = os.environ.copy()
    extra = [str(base / ".local" / "bin"), str(base / ".cargo" / "bin")]
    if is_windows():
        appdata = env.get("APPDATA", "").strip()
        npm_dir = Path(appdata) / "npm" if appdata else base / "AppData" / "Roaming" / "npm"
        extra.extend([str(npm_dir), str(base / ".npm-global")])
    current = env.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    for path in reversed(extra):
        if path not in parts:
            parts.insert(0, path)
    env["PATH"] = os.pathsep.join(parts)
    return env


def _clear_readonly_tree(path: Path) -> None:
    """Ensure read-only files and directories are writable (e.g. .git objects on Windows)."""
    if path.is_symlink():
        return
    if path.is_dir():
        for root, dirnames, filenames in os.walk(path, topdown=True):
            root_path = Path(root)
            try:
                os.chmod(root_path, os.stat(root_path).st_mode | stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
            except OSError:
                pass
            for name in dirnames:
                p = root_path / name
                try:
                    os.chmod(p, os.stat(p, follow_symlinks=False).st_mode | stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
                except OSError:
                    pass
            for name in filenames:
                p = root_path / name
                try:
                    os.chmod(p, os.stat(p, follow_symlinks=False).st_mode | stat.S_IWRITE | stat.S_IREAD)
                except OSError:
                    pass
    elif path.exists():
        try:
            os.chmod(path, os.stat(path, follow_symlinks=False).st_mode | stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass


def rmtree_safe(path: Path, ignore_errors: bool = False) -> None:
    """Remove a directory tree or symlink, clearing read-only attributes on Windows."""
    if not os.path.lexists(path):
        return
    if path.is_symlink():
        path.unlink(missing_ok=True)
        return

    def _handle_ro(func: Any, target: str, _exc: Any) -> None:
        try:
            current = os.stat(target, follow_symlinks=False).st_mode
            os.chmod(target, current | stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(target)

    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_handle_ro)
        else:
            shutil.rmtree(path, onerror=_handle_ro)
    except OSError:
        if not ignore_errors:
            raise


def copytree_safe(src: Path, dst: Path, ignore: Any = None) -> Path:
    """Copy directory tree, avoiding symlink privilege errors on Windows."""
    use_symlinks = not is_windows()
    try:
        return Path(shutil.copytree(src, dst, symlinks=use_symlinks, ignore=ignore))
    except OSError:
        if not use_symlinks:
            raise
        rmtree_safe(dst, ignore_errors=True)
        return Path(shutil.copytree(src, dst, symlinks=False, ignore=ignore))


def move_dir_safe(src: Path, dst: Path) -> None:
    """Move a directory or symlink safely across POSIX and Windows."""
    try:
        os.replace(src, dst)
        return
    except OSError:
        pass

    if src.is_symlink() and not is_windows():
        target = os.readlink(src)
        os.symlink(target, dst)
        src.unlink()
        return

    try:
        shutil.move(str(src), str(dst))
        return
    except OSError:
        pass

    _clear_readonly_tree(src)
    try:
        os.replace(src, dst)
        return
    except OSError:
        pass

    copytree_safe(src, dst)
    rmtree_safe(src)


def read_json_safe(path: Path, default: Any = None) -> Any:
    """Read and decode JSON file, returning default if missing or malformed."""
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    """Write text atomically via sibling temp file, preserving POSIX mode when applicable."""
    target_mode: int | None = None
    if not is_windows():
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
        if target_mode is not None and not is_windows():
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
