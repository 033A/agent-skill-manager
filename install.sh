#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${XDG_BIN_HOME:-${HOME}/.local/bin}"
DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
INSTALL_DESKTOP=1

usage() {
  cat <<EOF
Usage: ./install.sh [OPTIONS]

Options:
  --bin-dir <DIR>   Target directory for asm / agy-manager symlinks (default: ${BIN_DIR})
  --no-desktop      Skip installing the Linux .desktop launcher and icon
  -h, --help        Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bin-dir)
      BIN_DIR="$2"
      shift 2
      ;;
    --no-desktop)
      INSTALL_DESKTOP=0
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

# Require Python >= 3.11 for stdlib tomllib
if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required (3.11+)." >&2
  exit 1
fi

if ! python3 -c "import sys, tomllib; assert sys.version_info >= (3, 11)" >/dev/null 2>&1; then
  echo "Error: Python 3.11+ (with stdlib tomllib) is required." >&2
  python3 --version >&2 || true
  exit 1
fi

chmod +x "${REPO_DIR}/bin/asm" "${REPO_DIR}/server.py"
mkdir -p "$BIN_DIR"

ln -sfn "${REPO_DIR}/bin/asm" "${BIN_DIR}/asm"
ln -sfn "${REPO_DIR}/bin/asm" "${BIN_DIR}/agy-manager"

echo "Installed CLI launchers:"
echo "  ${BIN_DIR}/asm -> ${REPO_DIR}/bin/asm"
echo "  ${BIN_DIR}/agy-manager -> ${REPO_DIR}/bin/asm"

if [[ "$(uname -s)" == "Linux" && "$INSTALL_DESKTOP" -eq 1 ]]; then
  APPS_DIR="${DATA_HOME}/applications"
  ICON_DIR="${DATA_HOME}/icons/hicolor/scalable/apps"
  mkdir -p "$APPS_DIR" "$ICON_DIR"
  cp "${REPO_DIR}/static/favicon.svg" "${ICON_DIR}/agent-skill-manager.svg"
  cat > "${APPS_DIR}/agent-skill-manager.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Agent Skill Manager
GenericName=Multi-Agent Skill & Plugin Manager
Comment=Manage skills, plugins, and MCP servers for Antigravity, Codex, and Claude Code
Exec=${BIN_DIR}/asm
Icon=${ICON_DIR}/agent-skill-manager.svg
Terminal=false
Categories=Development;Utility;
Keywords=Antigravity;Codex;Claude;Skills;Plugins;MCP;Presets;
StartupWMClass=agent-skill-manager
StartupNotify=false
Actions=stop-server;

[Desktop Action stop-server]
Name=Stop agent-skill-manager Server
Exec=${BIN_DIR}/asm --stop
Icon=process-stop
EOF
  echo "Installed desktop entry: ${APPS_DIR}/agent-skill-manager.desktop"
fi

case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    echo ""
    echo "Note: ${BIN_DIR} is not on your PATH. Add it to your shell profile:"
    echo "  export PATH=\"${BIN_DIR}:\$PATH\""
    ;;
esac

echo ""
echo "Done. Run 'asm' (or 'agy-manager') to launch."
