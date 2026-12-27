# agent-skill-manager (`asm` / `agy-manager`)

Lightweight, zero-dependency local control panel for managing **skills**, **plugins**, and **MCP servers** across **Google Antigravity**, **OpenAI Codex CLI**, and **Anthropic Claude Code**.

- **Backend**: Python 3.11+ stdlib only (`ThreadingHTTPServer` + `tomllib`), strictly bound to `127.0.0.1`
- **Frontend**: Dark-mode vanilla HTML/CSS/JS (no build step, no npm runtime dependencies)
- **CLI Aliases**: `asm` and `agy-manager`

## Screenshots

> _Screenshot placeholder: add screenshots of the Agent Switcher, Composable Presets union preview, and Catalog tab in `docs/screenshots/`._

## Features

- **Multi-Agent Adapter Layer** (auto-detects installed agents on startup):
  - **Google Antigravity**: `agy plugin` CLI, `~/.gemini/config/skills/` ↔ `skills-disabled/`, and `agy mcp` / `~/.gemini/config/mcp_config.json`.
  - **OpenAI Codex CLI**: `~/.agents/skills/` (plus `~/.codex/skills/` when present) ↔ `skills-disabled/`, and surgical comment- & formatting-preserving `enabled = true/false` edits in `~/.codex/config.toml`.
  - **Anthropic Claude Code**: `~/.claude/plugins/` + `~/.claude/settings.json` (`enabledPlugins`), `~/.claude/skills/` ↔ `skills-disabled/`, and crash-safe `~/.claude.json` ↔ sidecar MCP toggling so server configs are never lost.
- **Top-Bar Agent Switcher**: Live detection indicator and active estimated always-on token footprint for Antigravity, Codex, and Claude Code.
- **Multi-Select / Composable Presets**:
  - Toggle multiple presets (e.g. `Coding` + `Roblox Maps`, or `UI Polish` + `Reels & Marketing`) to compute the **union** of plugins, skills, and MCP servers.
  - Live combined token budget preview with delta vs. current footprint, optional **Instant apply** toggle, **Clear / Minimal**, and **+ Save Current**.
  - Custom/edited presets are stored in `$XDG_CONFIG_HOME/agent-skill-manager/presets.json` so repository defaults stay clean.
- **Curated Skill Catalog (Install on Demand, Disabled by Default)**:
  - `data/catalog.json` organizes curated skills, plugins, MCPs, and CLI tools across **Extra High**, **High**, **Medium**, and **Low** tiers with GitHub repo URLs and install specs.
  - Missing items in a preset show a subtle `Not installed` badge with a one-click **Install** button instead of failing.
  - Everything installs **disabled by default** to keep context windows lean.
- **Security & Privacy**:
  - Strictly binds to `127.0.0.1` with Origin checks.
  - Never exposes MCP environment variable values (only `env_keys`).
  - Uses `Path.home()` and XDG base directories everywhere with zero hardcoded personal paths.
  - Preserves file permissions (e.g., `0600` on Claude settings/sidecar).

## Pre-Configured Composable Presets

| Preset | Included |
| --- | --- |
| `Minimal / Clean` | `context-mode` |
| `Coding` | `context-mode`, `caveman`, `superpowers` |
| `AI Training` | `context-mode`, `caveman` |
| `Plan & Review` | `context-mode`, `Plannotator`, `superpowers` |
| `UI Polish` | `context-mode`, `design-taste-frontend`, `taste-copywriting` |
| `Figma → Code` | `context-mode`, `figma`, `design-taste-frontend`, `taste-copywriting` |
| `Reels & Marketing` | `instagram-agent`, `ffmpeg-skill`, `openmotion` + MCP, HyperFrames skills, `rembg` |
| `YouTube & Shorts` | `YouTube Agent Skill`, `YouTube MCP`, `Claude Shorts`, `Video Shotcraft`, `Herk Edit Kit`, `ffmpeg-skill` |
| `Motion & Remotion` | `OpenMotion`, `OpenMontage`, `Remotion Skills`, `Stickman Director` |
| `Roblox Maps` | `context-mode`, `caveman`, `roblox-*` skills, `Roblox_Studio` MCP |
| `3D / Blender` | `context-mode`, `blender-skills` |
| `Trend Research` | `last30days`, `Apify MCP`, `Anything→NotebookLM` |
| `E-Commerce & Ads` | `eCommerce-Skills`, `claude-ads` |
| `Automation & Meta` | `n8n Skills`, `find-skills`, `skills`, `CLI-Anything` |

## Quickstart (Linux / macOS)

Requires **Python 3.11+**.

```bash
git clone https://github.com/<your-username>/agent-skill-manager.git
cd agent-skill-manager
./install.sh
```

Launch the control panel:

```bash
asm              # Start server + open app window (alias: agy-manager)
asm --no-open    # Start server only (http://127.0.0.1:8742)
asm --port 8750  # Custom loopback port
asm --status     # Check if running
asm --stop       # Stop running server
```

Options for `./install.sh`:
- `--bin-dir <DIR>` — Custom directory for `asm` / `agy-manager` symlinks (default: `$XDG_BIN_HOME` or `~/.local/bin`)
- `--no-desktop` — Skip installing the Linux `.desktop` launcher and icon

## Project Layout

```text
bin/asm                Portable launcher script (Linux & macOS)
install.sh             Installer creating `asm` & `agy-manager` symlinks
server.py              Loopback HTTP API & SSE job streamer
core/
  config.py            XDG paths, atomic I/O, validation
  skills.py            SKILL.md frontmatter parser & atomic symlink-preserving toggle
  toml_editor.py       Comment-preserving TOML editor for Codex config.toml
  catalog.py           Curated catalog enrichment & install-on-demand runner
  presets.py           Multi-select union, preview, apply, and XDG CRUD
  updater.py           Source update checker & unified SSE JobManager
  adapters/
    antigravity.py     Google Antigravity adapter
    codex.py           OpenAI Codex CLI adapter
    claude.py          Anthropic Claude Code adapter
data/
  catalog.json         Curated skills/plugins/MCPs (Extra High / High / Medium / Low)
  presets.json         14 built-in composable presets
  sources.json         Tracked update sources
static/                Vanilla HTML/CSS/JS frontend
tests/test_manager.py  Isolated unittest suite (uses temp HOME/XDG)
```

## Running Tests

Tests run strictly against isolated temporary `HOME` / XDG directories and never touch your real agent configs:

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
