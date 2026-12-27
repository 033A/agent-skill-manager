"""Cross-platform launcher for agent-skill-manager with Windows app-mode browser detection."""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Mapping
from pathlib import Path

if not __package__:
    _ROOT = str(Path(__file__).resolve().parent.parent)
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)

from core.config import AppPaths, default_paths, get_env_port, is_windows

_WIN_EDGE_REL = ("Microsoft", "Edge", "Application", "msedge.exe")
_WIN_CHROME_REL = ("Google", "Chrome", "Application", "chrome.exe")


def _join_win_env_path(base: str, parts: tuple[str, ...]) -> str:
    sep = "\\" if ("\\" in base or (len(base) >= 2 and base[1] == ":")) else os.sep
    return base.rstrip("\\/") + sep + sep.join(parts)


def find_windows_browser(env: Mapping[str, str] | None = None) -> tuple[str, str] | None:
    """Locate Edge or Chrome on Windows, returning ('edge'|'chrome', exe_path) or None."""
    environ = env if env is not None else os.environ

    for exe in ("msedge.exe", "msedge"):
        found = shutil.which(exe)
        if found:
            return ("edge", found)
    for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = environ.get(var, "").strip()
        if base:
            candidate = _join_win_env_path(base, _WIN_EDGE_REL)
            if os.path.isfile(candidate):
                return ("edge", candidate)

    for exe in ("chrome.exe", "chrome"):
        found = shutil.which(exe)
        if found:
            return ("chrome", found)
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = environ.get(var, "").strip()
        if base:
            candidate = _join_win_env_path(base, _WIN_CHROME_REL)
            if os.path.isfile(candidate):
                return ("chrome", candidate)

    return None


def build_browser_command(
    url: str,
    paths: AppPaths | None = None,
    env: Mapping[str, str] | None = None,
) -> list[str] | None:
    """Build Chromium/Edge --app=<url> command, or None to fall back to webbrowser.open."""
    resolved = paths or default_paths()
    if is_windows():
        found = find_windows_browser(env=env)
        if found is None:
            return None
        kind, exe = found
        if kind == "edge":
            profile_dir = resolved.user_state_dir / "browser-profile"
            return [exe, f"--app={url}", f"--user-data-dir={profile_dir}"]
        return [exe, f"--app={url}"]

    for exe in (
        "microsoft-edge",
        "microsoft-edge-stable",
        "google-chrome",
        "chromium",
        "chromium-browser",
        "brave-browser",
    ):
        found = shutil.which(exe)
        if found:
            if "edge" in exe:
                profile_dir = resolved.user_state_dir / "browser-profile"
                return [found, f"--app={url}", "--class=agent-skill-manager", f"--user-data-dir={profile_dir}"]
            return [found, f"--app={url}"]
    return None


def _detached_popen_kwargs() -> dict[str, object]:
    if is_windows():
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        return {"creationflags": flags, "close_fds": True}
    return {"start_new_session": True, "close_fds": True}


def open_browser(
    url: str,
    paths: AppPaths | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Open URL in app-mode browser if available, else fall back to webbrowser.open."""
    cmd = build_browser_command(url, paths=paths, env=env)
    if cmd is not None:
        try:
            subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **_detached_popen_kwargs(),
            )
            return "app-mode"
        except OSError:
            pass
    webbrowser.open(url)
    return "webbrowser"


def _pid_file(port: int, paths: AppPaths) -> Path:
    return paths.user_state_dir / f"agent-skill-manager-{port}.pid"


def _log_file(port: int, paths: AppPaths) -> Path:
    return paths.user_state_dir / f"agent-skill-manager-{port}.log"


def is_healthy(url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/api/health", timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def start_server_background(port: int, paths: AppPaths) -> None:
    """Spawn server.py detached and wait until /api/health responds."""
    url = f"http://127.0.0.1:{port}"
    paths.user_state_dir.mkdir(parents=True, exist_ok=True)
    log_path = _log_file(port, paths)
    pid_path = _pid_file(port, paths)
    server_script = paths.app_dir / "server.py"

    with open(log_path, "ab") as log_handle:
        proc = subprocess.Popen(
            [sys.executable, str(server_script), "--port", str(port)],
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            cwd=str(paths.app_dir),
            **_detached_popen_kwargs(),
        )
    pid_path.write_text(str(proc.pid), encoding="utf-8")

    for _ in range(35):
        if is_healthy(url):
            return
        time.sleep(0.15)

    tail = ""
    try:
        tail = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    raise RuntimeError(f"Failed to start agent-skill-manager on {url}.\n{tail}".strip())


def stop_server(port: int, paths: AppPaths) -> None:
    """Stop running server via /api/shutdown, falling back to PID termination."""
    url = f"http://127.0.0.1:{port}"
    if is_healthy(url):
        req = urllib.request.Request(f"{url}/api/shutdown", data=b"", method="POST")
        try:
            with urllib.request.urlopen(req, timeout=2.0):
                pass
        except (urllib.error.URLError, OSError):
            pass
        for _ in range(20):
            if not is_healthy(url):
                break
            time.sleep(0.1)

    pid_path = _pid_file(port, paths)
    if pid_path.is_file():
        raw_pid = pid_path.read_text(encoding="utf-8", errors="replace").strip()
        if raw_pid.isdigit():
            pid = int(raw_pid)
            if is_windows():
                taskkill = shutil.which("taskkill")
                if taskkill:
                    subprocess.run(
                        [taskkill, "/PID", str(pid), "/T", "/F"],
                        capture_output=True,
                        timeout=5,
                    )
            else:
                try:
                    os.kill(pid, signal.SIGTERM)
                    time.sleep(0.2)
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        try:
            pid_path.unlink(missing_ok=True)
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="asm",
        description="Launch or manage the agent-skill-manager local control panel.",
    )
    parser.add_argument("--port", type=int, default=get_env_port(), help="Port on 127.0.0.1")
    parser.add_argument("--no-open", action="store_true", help="Start server without opening a window")
    parser.add_argument("--status", action="store_true", help="Check if server is running")
    parser.add_argument("--stop", action="store_true", help="Stop running server")
    args = parser.parse_args(argv)

    paths = default_paths()
    url = f"http://127.0.0.1:{args.port}"

    if args.status:
        if is_healthy(url):
            print(f"agent-skill-manager is running at {url}")
            return 0
        print(f"agent-skill-manager is not running on {url}")
        return 1

    if args.stop:
        stop_server(args.port, paths)
        print("agent-skill-manager stopped")
        return 0

    if not is_healthy(url):
        try:
            start_server_background(args.port, paths)
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            return 1

    if not args.no_open:
        open_browser(url, paths=paths)
    print(f"agent-skill-manager running at {url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
