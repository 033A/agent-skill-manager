"""OS-aware Freefall desktop-control preflight, SHA256SUMS verification, and installer."""

from __future__ import annotations

import configparser
import hashlib
import hmac
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

from .adapters.base import AgentAdapter
from .config import find_bin, rmtree_safe, subprocess_env

FREEFALL_REPO = "https://github.com/walidboulanouar/freefall"
FREEFALL_RELEASES_API = "https://api.github.com/repos/walidboulanouar/freefall/releases/latest"

OFFICIAL_ASSETS = {
    "linux": "Freefall-linux-x86_64.AppImage",
    "windows": "Freefall-windows-x64.msi",
    "macos": "Freefall-macOS.dmg",
}

ALLOWED_DOWNLOAD_PREFIXES = (
    "https://github.com/walidboulanouar/freefall/",
    "https://objects.githubusercontent.com/",
    "https://release-assets.githubusercontent.com/",
)

SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
LINUX_STOP_HINT = "freefall stop  (or send SIGUSR1, or press double-Esc)"
WIN_STOP_HINT = "freefall stop  (or press double-Esc)"
MAC_STOP_HINT = "freefall stop  (or press double-Esc)"

PKG_PORTAL = {
    "dnf": "xdg-desktop-portal",
    "apt": "xdg-desktop-portal",
    "pacman": "xdg-desktop-portal",
}
PKG_PORTAL_KDE = {
    "dnf": "xdg-desktop-portal-kde",
    "apt": "xdg-desktop-portal-kde",
    "pacman": "xdg-desktop-portal-kde",
}
PKG_PORTAL_GNOME = {
    "dnf": "xdg-desktop-portal-gnome",
    "apt": "xdg-desktop-portal-gnome",
    "pacman": "xdg-desktop-portal-gnome",
}
PKG_PORTAL_GTK = {
    "dnf": "xdg-desktop-portal-gtk",
    "apt": "xdg-desktop-portal-gtk",
    "pacman": "xdg-desktop-portal-gtk",
}
PKG_PIPEWIRE = {
    "dnf": "pipewire",
    "apt": "pipewire",
    "pacman": "pipewire",
}
PKG_ATSPI = {
    "dnf": "at-spi2-core",
    "apt": "at-spi2-core",
    "pacman": "at-spi2-core",
}
PKG_FUSE = {
    "dnf": "fuse fuse-libs",
    "apt": "libfuse2t64",
    "pacman": "fuse2",
}


def _join_win_env_path(base: str, parts: tuple[str, ...]) -> str:
    sep = "\\" if ("\\" in base or (len(base) >= 2 and base[1] == ":")) else os.sep
    return base.rstrip("\\/") + sep + sep.join(parts)


def _path_exists(path: str) -> bool:
    return os.path.exists(path)


def _is_file(path: str) -> bool:
    return os.path.isfile(path)


def _which(name: str) -> str | None:
    return shutil.which(name)


def _check_ldconfig_lib(lib_name: str) -> bool:
    ldconfig = _which("ldconfig") or ("/sbin/ldconfig" if _is_file("/sbin/ldconfig") else None)
    if ldconfig:
        try:
            proc = subprocess.run([ldconfig, "-p"], capture_output=True, text=True, timeout=5)
            if proc.returncode == 0 and lib_name in (proc.stdout or ""):
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    for directory in ("/lib64", "/usr/lib64", "/usr/lib/x86_64-linux-gnu", "/usr/lib"):
        if _path_exists(f"{directory}/{lib_name}"):
            return True
    return False


def _windows_build_number() -> int | None:
    getter = getattr(sys, "getwindowsversion", None)
    if callable(getter):
        try:
            return int(getter().build)
        except Exception:
            return None
    return None


def find_freefall_binary(
    home: Path | None = None,
    platform_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate an installed Freefall executable across Linux, Windows, and macOS."""
    resolved_home = home or Path.home()
    plat = platform_name or sys.platform
    environ = env if env is not None else os.environ

    if plat == "win32":
        for exe in ("freefall.exe", "freefall"):
            found = _which(exe)
            if found:
                return found
        candidates: list[str] = []
        local_app = environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            candidates.append(_join_win_env_path(local_app, ("Programs", "Freefall", "freefall.exe")))
            candidates.append(_join_win_env_path(local_app, ("Freefall", "freefall.exe")))
        for var in ("ProgramFiles", "ProgramFiles(x86)"):
            base = environ.get(var, "").strip()
            if base:
                candidates.append(_join_win_env_path(base, ("Freefall", "freefall.exe")))
        candidates.append(str(resolved_home / ".local" / "bin" / "freefall.exe"))
        for candidate in candidates:
            if _is_file(candidate):
                return candidate
        return None

    if plat == "darwin":
        found = _which("freefall")
        if found:
            return found
        for candidate in (
            "/Applications/Freefall.app/Contents/MacOS/freefall",
            "/Applications/Freefall.app/Contents/MacOS/Freefall",
            str(resolved_home / "Applications" / "Freefall.app" / "Contents" / "MacOS" / "freefall"),
            str(resolved_home / ".local" / "bin" / "freefall"),
        ):
            if _is_file(candidate):
                return candidate
        return None

    found = find_bin("freefall", resolved_home)
    if found:
        return found
    for candidate in (
        str(resolved_home / ".local" / "bin" / "freefall"),
        str(resolved_home / ".local" / "share" / "freefall" / "squashfs-root" / "AppRun"),
    ):
        if _is_file(candidate):
            return candidate
    return None


def detect_linux_distro(os_release_text: str | None = None) -> dict[str, str]:
    """Parse /etc/os-release and map the distribution to dnf, apt, or pacman."""
    raw = os_release_text
    if raw is None:
        try:
            raw = Path("/etc/os-release").read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw = ""

    fields: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        fields[key.strip()] = val.strip().strip('"').strip("'")

    distro_id = fields.get("ID", "").lower()
    id_like = fields.get("ID_LIKE", "").lower()
    pretty = fields.get("PRETTY_NAME", "") or distro_id or "Linux"
    tokens = {distro_id, *id_like.split()}

    if tokens & {"fedora", "rhel", "centos", "rocky", "almalinux", "nobara"}:
        pkg_manager = "dnf"
    elif tokens & {"debian", "ubuntu", "pop", "linuxmint", "elementary", "kali", "raspbian"}:
        pkg_manager = "apt"
    elif tokens & {"arch", "manjaro", "endeavouros", "cachyos", "garuda"}:
        pkg_manager = "pacman"
    else:
        pkg_manager = "unknown"

    return {
        "id": distro_id or "linux",
        "name": pretty,
        "pkg_manager": pkg_manager,
    }


def format_pkg_install_cmd(pkg_manager: str, pkg_map: dict[str, str]) -> str:
    """Return a copyable distro-specific install command without ever executing sudo."""
    pkg = pkg_map.get(pkg_manager) or pkg_map.get("dnf", "")
    if not pkg:
        return ""
    if pkg_manager == "dnf":
        return f"sudo dnf install -y {pkg}"
    if pkg_manager == "apt":
        return f"sudo apt install -y {pkg}"
    if pkg_manager == "pacman":
        return f"sudo pacman -S --needed {pkg}"
    return (
        f"Fedora: sudo dnf install -y {pkg_map['dnf']} | "
        f"Debian/Ubuntu: sudo apt install -y {pkg_map['apt']} | "
        f"Arch: sudo pacman -S --needed {pkg_map['pacman']}"
    )


def _format_multi_pkg_cmd(pkg_manager: str, pkg_maps: list[dict[str, str]]) -> str:
    if pkg_manager not in ("dnf", "apt", "pacman"):
        return "; ".join(format_pkg_install_cmd(pkg_manager, m) for m in pkg_maps if m)
    pkgs: list[str] = []
    for pkg_map in pkg_maps:
        for tok in pkg_map.get(pkg_manager, "").split():
            if tok and tok not in pkgs:
                pkgs.append(tok)
    if not pkgs:
        return ""
    joined = " ".join(pkgs)
    if pkg_manager == "dnf":
        return f"sudo dnf install -y {joined}"
    if pkg_manager == "apt":
        return f"sudo apt install -y {joined}"
    return f"sudo pacman -S --needed {joined}"


def _check_linux_accessibility_enabled(
    home: Path,
    env: Mapping[str, str],
    desktop: str,
) -> tuple[bool, str]:
    if env.get("QT_LINUX_ACCESSIBILITY_ALWAYS_ON", "").strip() == "1":
        return True, "QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 is set."

    gtk_modules = env.get("GTK_MODULES", "")
    if "atk-bridge" in gtk_modules:
        return True, "GTK atk-bridge module is enabled."

    kaccessrc = home / ".config" / "kaccessrc"
    if kaccessrc.is_file():
        parser = configparser.ConfigParser()
        try:
            parser.read(kaccessrc, encoding="utf-8")
            if parser.getboolean("ScreenReader", "Enabled", fallback=False):
                return True, "KDE accessibility (ScreenReader/AT-SPI) is enabled in kaccessrc."
        except (configparser.Error, OSError):
            pass

    gsettings = _which("gsettings")
    if gsettings:
        try:
            proc = subprocess.run(
                [gsettings, "get", "org.gnome.desktop.interface", "toolkit-accessibility"],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if proc.returncode == 0 and (proc.stdout or "").strip().lower() == "true":
                return True, "GNOME toolkit-accessibility is enabled."
        except (OSError, subprocess.SubprocessError):
            pass

    upper_desktop = desktop.upper()
    if "KDE" in upper_desktop or "PLASMA" in upper_desktop:
        hint = (
            "Enable accessibility in KDE System Settings -> Accessibility -> Screen Reader "
            "(or set QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1) so Freefall can read app trees."
        )
    elif "GNOME" in upper_desktop:
        hint = (
            "Enable accessibility with: gsettings set org.gnome.desktop.interface "
            "toolkit-accessibility true"
        )
    else:
        hint = (
            "Enable desktop accessibility (toolkit-accessibility=true / "
            "QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1) so Freefall can read app trees."
        )
    return False, hint


def _preflight_linux(
    home: Path,
    arch: str,
    env: Mapping[str, str],
    os_release_text: str | None,
) -> dict[str, Any]:
    distro = detect_linux_distro(os_release_text)
    pkg_mgr = distro["pkg_manager"]
    raw_session = env.get("XDG_SESSION_TYPE", "").strip().lower()
    if raw_session in ("wayland", "x11"):
        session_type = raw_session
    elif env.get("WAYLAND_DISPLAY"):
        session_type = "wayland"
    elif env.get("DISPLAY"):
        session_type = "x11"
    else:
        session_type = "unknown"

    desktop = env.get("XDG_CURRENT_DESKTOP", "").strip() or env.get("DESKTOP_SESSION", "").strip()
    upper_desktop = desktop.upper()
    is_wayland = session_type == "wayland"

    checks: list[dict[str, str]] = []
    notes: list[str] = []

    binary = find_freefall_binary(home=home, platform_name="linux", env=env)
    if binary:
        checks.append(
            {
                "id": "binary",
                "label": "Freefall binary",
                "status": "ok",
                "detail": f"Found at {binary}",
                "install_cmd": "",
            }
        )
    else:
        checks.append(
            {
                "id": "binary",
                "label": "Freefall binary",
                "status": "warn",
                "detail": "Not installed yet. Click Install to download the verified official AppImage.",
                "install_cmd": "",
            }
        )

    # xdg-desktop-portal + desktop backend
    portal_core = bool(_which("xdg-desktop-portal")) or any(
        _path_exists(p)
        for p in (
            "/usr/libexec/xdg-desktop-portal",
            "/usr/lib/xdg-desktop-portal",
            "/usr/lib/xdg-desktop-portal/xdg-desktop-portal",
        )
    )
    kde_backend = any(
        _path_exists(p)
        for p in (
            "/usr/libexec/xdg-desktop-portal-kde",
            "/usr/lib/xdg-desktop-portal-kde",
        )
    )
    gnome_backend = any(
        _path_exists(p)
        for p in (
            "/usr/libexec/xdg-desktop-portal-gnome",
            "/usr/lib/xdg-desktop-portal-gnome",
        )
    )
    gtk_backend = any(
        _path_exists(p)
        for p in (
            "/usr/libexec/xdg-desktop-portal-gtk",
            "/usr/lib/xdg-desktop-portal-gtk",
        )
    )

    missing_portal_pkgs: list[dict[str, str]] = []
    if not portal_core:
        missing_portal_pkgs.append(PKG_PORTAL)

    if "KDE" in upper_desktop or "PLASMA" in upper_desktop:
        backend_ok = kde_backend
        backend_label = "xdg-desktop-portal-kde"
        if not kde_backend:
            missing_portal_pkgs.append(PKG_PORTAL_KDE)
    elif "GNOME" in upper_desktop:
        backend_ok = gnome_backend or gtk_backend
        backend_label = "xdg-desktop-portal-gnome" if gnome_backend else "xdg-desktop-portal-gtk"
        if not backend_ok:
            missing_portal_pkgs.append(PKG_PORTAL_GNOME)
    else:
        backend_ok = kde_backend or gnome_backend or gtk_backend
        backend_label = "desktop portal backend"
        if not backend_ok:
            missing_portal_pkgs.append(PKG_PORTAL_GTK)

    if portal_core and backend_ok:
        checks.append(
            {
                "id": "portal",
                "label": "xdg-desktop-portal",
                "status": "ok",
                "detail": f"Core portal and {backend_label} are present.",
                "install_cmd": "",
            }
        )
    else:
        missing_desc = []
        if not portal_core:
            missing_desc.append("xdg-desktop-portal")
        if not backend_ok:
            missing_desc.append(backend_label)
        checks.append(
            {
                "id": "portal",
                "label": "xdg-desktop-portal",
                "status": "missing" if is_wayland else "warn",
                "detail": f"Missing: {', '.join(missing_desc)}",
                "install_cmd": _format_multi_pkg_cmd(pkg_mgr, missing_portal_pkgs),
            }
        )

    # PipeWire
    pipewire_ok = bool(_which("pipewire")) or _path_exists("/usr/bin/pipewire")
    if pipewire_ok:
        checks.append(
            {
                "id": "pipewire",
                "label": "PipeWire",
                "status": "ok",
                "detail": "PipeWire is installed for screen/audio portal capture.",
                "install_cmd": "",
            }
        )
    else:
        checks.append(
            {
                "id": "pipewire",
                "label": "PipeWire",
                "status": "missing" if is_wayland else "warn",
                "detail": "PipeWire not found (required for Wayland ScreenCast capture).",
                "install_cmd": format_pkg_install_cmd(pkg_mgr, PKG_PIPEWIRE),
            }
        )

    # AT-SPI accessibility bus + toolkit flag
    atspi_launcher = bool(_which("at-spi-bus-launcher")) or any(
        _path_exists(p)
        for p in (
            "/usr/libexec/at-spi-bus-launcher",
            "/usr/lib/at-spi2-core/at-spi-bus-launcher",
            "/usr/lib/at-spi-bus-launcher",
        )
    )
    if not atspi_launcher:
        checks.append(
            {
                "id": "at-spi",
                "label": "AT-SPI Accessibility",
                "status": "missing",
                "detail": "at-spi-bus-launcher not found (required for reading app UI trees).",
                "install_cmd": format_pkg_install_cmd(pkg_mgr, PKG_ATSPI),
            }
        )
    else:
        a11y_on, a11y_detail = _check_linux_accessibility_enabled(home, env, desktop)
        checks.append(
            {
                "id": "at-spi",
                "label": "AT-SPI Accessibility",
                "status": "ok" if a11y_on else "warn",
                "detail": (
                    f"at-spi-bus-launcher present. {a11y_detail}"
                    if a11y_on
                    else f"at-spi-bus-launcher present, but accessibility appears disabled. {a11y_detail}"
                ),
                "install_cmd": "",
            }
        )

    # FUSE / libfuse.so.2 for AppImage
    libfuse_ok = _check_ldconfig_lib("libfuse.so.2")
    fusermount_ok = bool(_which("fusermount") or _which("fusermount3")) or any(
        _path_exists(p) for p in ("/usr/bin/fusermount", "/bin/fusermount", "/usr/bin/fusermount3", "/bin/fusermount3")
    )
    if libfuse_ok and fusermount_ok:
        checks.append(
            {
                "id": "fuse",
                "label": "FUSE (AppImage)",
                "status": "ok",
                "detail": "libfuse.so.2 and fusermount are available.",
                "install_cmd": "",
            }
        )
    else:
        missing_fuse = []
        if not libfuse_ok:
            missing_fuse.append("libfuse.so.2")
        if not fusermount_ok:
            missing_fuse.append("fusermount")
        checks.append(
            {
                "id": "fuse",
                "label": "FUSE (AppImage)",
                "status": "warn",
                "detail": (
                    f"Missing {', '.join(missing_fuse)}. Install FUSE or run the AppImage "
                    "with --appimage-extract as a fallback."
                ),
                "install_cmd": format_pkg_install_cmd(pkg_mgr, PKG_FUSE),
            }
        )

    if is_wayland:
        notes.append(
            "Wayland: On first run, approve the xdg-desktop-portal ScreenCast picker "
            "(your choice is remembered afterward)."
        )
        notes.append(
            "Privacy note: Password-manager windows are not auto-blacked-out on Wayland yet."
        )
    elif session_type == "x11":
        notes.append("X11 session detected: Direct screen capture is supported without ScreenCast picker.")
    else:
        notes.append("Session type unknown; verify Wayland or X11 capture permissions on first run.")

    notes.append(f"Universal stop command: {LINUX_STOP_HINT}")

    has_missing = any(c["status"] == "missing" for c in checks)
    has_warn = any(c["status"] == "warn" for c in checks)
    return {
        "platform": "linux",
        "arch": arch,
        "session_type": session_type,
        "desktop": desktop or "Unknown",
        "distro": distro,
        "binary": binary,
        "status": "missing_deps" if has_missing else ("warning" if has_warn else "ready"),
        "ready": not has_missing,
        "stop_hint": LINUX_STOP_HINT,
        "checks": checks,
        "notes": notes,
    }


def _preflight_windows(home: Path, arch: str, env: Mapping[str, str]) -> dict[str, Any]:
    binary = find_freefall_binary(home=home, platform_name="win32", env=env)
    build = _windows_build_number()
    checks: list[dict[str, str]] = [
        {
            "id": "binary",
            "label": "Freefall binary",
            "status": "ok" if binary else "warn",
            "detail": (
                f"Found at {binary}"
                if binary
                else "Not installed yet. Click Install to download and verify Freefall-windows-x64.msi."
            ),
            "install_cmd": "",
        }
    ]

    if build is None:
        checks.append(
            {
                "id": "wgc",
                "label": "Windows.Graphics.Capture",
                "status": "warn",
                "detail": "Requires Windows 10 1903+ (build 18362) or Windows 11. Build version could not be read.",
                "install_cmd": "",
            }
        )
    elif build >= 18362:
        checks.append(
            {
                "id": "wgc",
                "label": "Windows.Graphics.Capture",
                "status": "ok",
                "detail": f"Windows build {build} supports Windows.Graphics.Capture (18362+).",
                "install_cmd": "",
            }
        )
    else:
        checks.append(
            {
                "id": "wgc",
                "label": "Windows.Graphics.Capture",
                "status": "missing",
                "detail": f"Windows build {build} is older than 18362 (Windows 10 1903). Update Windows to use Freefall.",
                "install_cmd": "",
            }
        )

    checks.append(
        {
            "id": "uia",
            "label": "UI Automation",
            "status": "ok",
            "detail": "Windows UI Automation works out of the box.",
            "install_cmd": "",
        }
    )

    notes = [
        "Preview MSI is unsigned: Windows SmartScreen may prompt on first run after SHA256SUMS verification.",
        "Windows UI Automation works out of the box with no extra permissions.",
        f"Stop command: {WIN_STOP_HINT}",
    ]
    has_missing = any(c["status"] == "missing" for c in checks)
    has_warn = any(c["status"] == "warn" for c in checks)
    return {
        "platform": "windows",
        "arch": arch,
        "session_type": "native",
        "desktop": "Windows",
        "distro": {"id": "windows", "name": "Windows 10/11", "pkg_manager": "msi"},
        "binary": binary,
        "status": "missing_deps" if has_missing else ("warning" if has_warn else "ready"),
        "ready": not has_missing,
        "stop_hint": WIN_STOP_HINT,
        "checks": checks,
        "notes": notes,
    }


def _preflight_macos(home: Path, arch: str, env: Mapping[str, str]) -> dict[str, Any]:
    binary = find_freefall_binary(home=home, platform_name="darwin", env=env)
    is_arm = arch.lower() in ("arm64", "aarch64")
    checks: list[dict[str, str]] = [
        {
            "id": "arch",
            "label": "Apple Silicon (arm64)",
            "status": "ok" if is_arm else "missing",
            "detail": (
                "Apple Silicon (arm64) detected."
                if is_arm
                else f"Detected {arch}. Official Freefall macOS DMG requires Apple Silicon (arm64)."
            ),
            "install_cmd": "",
        },
        {
            "id": "binary",
            "label": "Freefall binary",
            "status": "ok" if binary else "warn",
            "detail": (
                f"Found at {binary}"
                if binary
                else "Not installed yet. Click Install to download and verify Freefall-macOS.dmg."
            ),
            "install_cmd": "",
        },
        {
            "id": "permissions",
            "label": "Privacy & Security permissions",
            "status": "warn",
            "detail": "Manual approval required in System Settings -> Privacy & Security: Screen Recording, Accessibility, Microphone.",
            "install_cmd": "",
        },
    ]

    notes = [
        "Grant these 3 permissions in System Settings -> Privacy & Security: Screen Recording, Accessibility, and Microphone.",
        f"Stop command: {MAC_STOP_HINT}",
    ]
    has_missing = any(c["status"] == "missing" for c in checks)
    has_warn = any(c["status"] == "warn" for c in checks)
    return {
        "platform": "macos",
        "arch": arch,
        "session_type": "native",
        "desktop": "macOS",
        "distro": {"id": "macos", "name": "macOS", "pkg_manager": "dmg"},
        "binary": binary,
        "status": "missing_deps" if has_missing else ("warning" if has_warn else "ready"),
        "ready": not has_missing,
        "stop_hint": MAC_STOP_HINT,
        "checks": checks,
        "notes": notes,
    }


def run_freefall_preflight(
    home: Path | None = None,
    platform_name: str | None = None,
    machine: str | None = None,
    env: Mapping[str, str] | None = None,
    os_release_text: str | None = None,
) -> dict[str, Any]:
    """Run read-only OS-specific Freefall readiness checks (never runs sudo)."""
    resolved_home = home or Path.home()
    plat = platform_name or sys.platform
    arch = machine or platform.machine()
    environ = env if env is not None else os.environ

    if plat == "win32":
        return _preflight_windows(resolved_home, arch, environ)
    if plat == "darwin":
        return _preflight_macos(resolved_home, arch, environ)
    return _preflight_linux(resolved_home, arch, environ, os_release_text)


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse standard sha256sum manifest lines into {filename: lowercase_hex}."""
    sums: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = SHA256_LINE_RE.match(line)
        if not match:
            continue
        digest, fname = match.group(1).lower(), Path(match.group(2).strip()).name
        sums[fname] = digest
    return sums


def verify_file_sha256(file_path: Path, expected_hex: str) -> str:
    """Verify a downloaded file's SHA-256 digest using constant-time comparison."""
    expected = expected_hex.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise RuntimeError(f"Invalid SHA-256 digest in manifest: {expected_hex!r}")
    hasher = hashlib.sha256()
    with open(file_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    actual = hasher.hexdigest().lower()
    if not hmac.compare_digest(actual, expected):
        raise RuntimeError(
            f"SHA-256 mismatch for {file_path.name}: expected {expected}, got {actual}"
        )
    return actual


def _validate_download_url(url: str) -> str:
    if not any(url.startswith(prefix) for prefix in ALLOWED_DOWNLOAD_PREFIXES):
        raise RuntimeError(f"Refusing to download from untrusted URL: {url}")
    return url


def _download_to_file(url: str, dest: Path, timeout: int = 180) -> None:
    _validate_download_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "agent-skill-manager/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        if final_url:
            _validate_download_url(final_url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as out:
            shutil.copyfileobj(resp, out)


def fetch_latest_freefall_release(timeout: int = 20) -> dict[str, Any]:
    """Fetch official latest GitHub release metadata and validated asset URLs."""
    req = urllib.request.Request(
        FREEFALL_RELEASES_API,
        headers={
            "User-Agent": "agent-skill-manager/1.0",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    tag = str(payload.get("tag_name") or "").strip()
    assets: dict[str, str] = {}
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        if name and url and any(url.startswith(p) for p in ALLOWED_DOWNLOAD_PREFIXES):
            assets[name] = url
    return {"tag": tag, "assets": assets}


def _log_preflight(preflight: dict[str, Any], log_fn: Callable[[str, str], None]) -> None:
    log_fn(
        "info",
        f"Preflight ({preflight['platform']} · {preflight['session_type']} · {preflight['desktop']}): {preflight['status']}",
    )
    for check in preflight["checks"]:
        lvl = "ok" if check["status"] == "ok" else ("warn" if check["status"] == "warn" else "error")
        log_fn(lvl, f"[{check['status'].upper()}] {check['label']}: {check['detail']}")
        if check.get("install_cmd"):
            log_fn("warn", f"  Install manually: {check['install_cmd']}")
    for note in preflight["notes"]:
        log_fn("info", f"Note: {note}")


def _extract_appimage_fallback(
    appimage_path: Path,
    home: Path,
    log_fn: Callable[[str, str], None],
) -> str:
    extract_base = home / ".local" / "share" / "freefall"
    extract_base.mkdir(parents=True, exist_ok=True)
    log_fn("info", f"FUSE unavailable; extracting AppImage to {extract_base}...")
    proc = subprocess.run(
        [str(appimage_path), "--appimage-extract"],
        cwd=str(extract_base),
        capture_output=True,
        text=True,
        timeout=120,
        env=subprocess_env(home),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"--appimage-extract failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
        )
    apprun = extract_base / "squashfs-root" / "AppRun"
    if not apprun.is_file():
        raise RuntimeError(f"Expected extracted AppRun at {apprun}, but it was not found")

    wrapper = home / ".local" / "bin" / "freefall"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(f'#!/usr/bin/env sh\nexec "{apprun}" "$@"\n', encoding="utf-8")
    os.chmod(wrapper, 0o755)
    log_fn("ok", f"Installed extracted Freefall wrapper at {wrapper}")
    return str(wrapper)


def install_freefall(
    adapter: AgentAdapter,
    log_fn: Callable[[str, str], None],
    enable: bool = False,
    force_download: bool = False,
) -> dict[str, Any]:
    """Run preflight, verify official SHA256SUMS release if needed, and register MCP disabled by default."""
    home = adapter.paths.home
    preflight = run_freefall_preflight(home=home)
    _log_preflight(preflight, log_fn)

    plat = preflight["platform"]
    binary = None if force_download else find_freefall_binary(home=home)
    tag = ""

    if binary is None:
        if plat == "macos" and preflight["arch"].lower() not in ("arm64", "aarch64"):
            raise RuntimeError("Official Freefall macOS DMG requires Apple Silicon (arm64).")

        asset_name = OFFICIAL_ASSETS.get(plat)
        if not asset_name:
            raise RuntimeError(f"Unsupported platform for Freefall installer: {plat}")

        log_fn("info", f"Fetching latest official release from {FREEFALL_REPO}...")
        release = fetch_latest_freefall_release()
        tag = release.get("tag", "")
        assets = release.get("assets", {})
        if "SHA256SUMS" not in assets:
            raise RuntimeError("Official release is missing SHA256SUMS; refusing unverified download.")
        if asset_name not in assets:
            raise RuntimeError(f"Official release {tag or 'latest'} does not include {asset_name}.")

        tmp_dir = Path(tempfile.mkdtemp(prefix="asm-freefall-"))
        try:
            sums_path = tmp_dir / "SHA256SUMS"
            log_fn("info", f"Downloading SHA256SUMS ({tag or 'latest'})...")
            _download_to_file(assets["SHA256SUMS"], sums_path, timeout=30)
            sums = parse_sha256sums(sums_path.read_text(encoding="utf-8", errors="replace"))
            if asset_name not in sums:
                raise RuntimeError(f"{asset_name} not listed in official SHA256SUMS.")

            dl_path = tmp_dir / asset_name
            log_fn("info", f"Downloading official asset {asset_name}...")
            _download_to_file(assets[asset_name], dl_path, timeout=300)

            verified_sha = verify_file_sha256(dl_path, sums[asset_name])
            log_fn("ok", f"Verified SHA-256 for {asset_name}: {verified_sha[:12]}…")

            if plat == "linux":
                fuse_check = next((c for c in preflight["checks"] if c["id"] == "fuse"), None)
                fuse_ok = fuse_check is not None and fuse_check["status"] == "ok"
                target_bin = home / ".local" / "bin" / "freefall"
                target_bin.parent.mkdir(parents=True, exist_ok=True)
                if fuse_ok:
                    shutil.copy2(dl_path, target_bin)
                    os.chmod(target_bin, 0o755)
                    binary = str(target_bin)
                    log_fn("ok", f"Installed verified AppImage to {binary}")
                else:
                    os.chmod(dl_path, 0o755)
                    binary = _extract_appimage_fallback(dl_path, home, log_fn)

            elif plat == "windows":
                dl_dir = adapter.paths.user_state_dir / "downloads"
                dl_dir.mkdir(parents=True, exist_ok=True)
                msi_path = dl_dir / asset_name
                shutil.copy2(dl_path, msi_path)
                msiexec = _which("msiexec")
                if msiexec:
                    log_fn("info", f"Launching verified installer: {msi_path}")
                    log_fn("warn", "If Windows SmartScreen prompts for the unsigned preview MSI, approve it to continue.")
                    subprocess.run([msiexec, "/i", str(msi_path)], timeout=600)
                else:
                    log_fn("warn", f"msiexec not found; run {msi_path} manually.")
                binary = find_freefall_binary(home=home) or "freefall.exe"

            elif plat == "macos":
                dmg_dest = home / "Downloads" / asset_name
                dmg_dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dl_path, dmg_dest)
                opener = _which("open")
                if opener:
                    log_fn("info", f"Opening verified DMG: {dmg_dest}")
                    subprocess.run([opener, str(dmg_dest)], timeout=30)
                log_fn(
                    "warn",
                    "Drag Freefall.app to /Applications and grant Screen Recording, Accessibility, "
                    "and Microphone in System Settings -> Privacy & Security.",
                )
                binary = find_freefall_binary(home=home) or "/Applications/Freefall.app/Contents/MacOS/freefall"
        finally:
            rmtree_safe(tmp_dir, ignore_errors=True)
    else:
        log_fn("ok", f"Using existing Freefall binary: {binary}")

    mcp_cfg = {"command": binary, "args": ["mcp"]}
    res = adapter.add_mcp_disabled("freefall", mcp_cfg)
    if enable and res.get("added"):
        adapter.toggle_mcp("freefall", True)
    log_fn(
        "ok",
        f"Configured MCP server 'freefall' ({binary} mcp) [{'enabled' if enable else 'disabled'}]",
    )
    return {
        "id": "freefall",
        "status": "installed",
        "binary": binary,
        "tag": tag,
        "preflight": preflight,
        "result": res,
    }
