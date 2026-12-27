"""Comment- and formatting-preserving TOML editor for Codex [mcp_servers.<name>] tables."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

from .config import atomic_write_text

BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
ENABLED_LINE_RE = re.compile(
    r"^([ \t]*enabled[ \t]*=[ \t]*)(true|false)([ \t]*(?:#.*)?)$"
)


def _split_table_keys(header_body: str) -> list[str] | None:
    """Parse dot-separated TOML table header keys (supporting bare and quoted keys)."""
    keys: list[str] = []
    i = 0
    n = len(header_body)
    while i < n:
        while i < n and header_body[i] in " \t":
            i += 1
        if i >= n:
            break
        ch = header_body[i]
        if ch == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                c = header_body[i]
                if c == "\\" and i + 1 < n:
                    buf.append(header_body[i + 1])
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    break
                buf.append(c)
                i += 1
            else:
                return None
            keys.append("".join(buf))
        elif ch == "'":
            i += 1
            start = i
            while i < n and header_body[i] != "'":
                i += 1
            if i >= n:
                return None
            keys.append(header_body[start:i])
            i += 1
        else:
            start = i
            while i < n and header_body[i] not in ". \t":
                i += 1
            token = header_body[start:i]
            if not token:
                return None
            keys.append(token)
        while i < n and header_body[i] in " \t":
            i += 1
        if i < n:
            if header_body[i] != ".":
                return None
            i += 1
    return keys if keys else None


def _parse_header_line(line: str) -> list[str] | None:
    """If line is a standard [table.header] (not [[array]]), return key segments."""
    stripped = line.strip()
    if not stripped.startswith("[") or stripped.startswith("[["):
        return None
    # Strip trailing comment outside quotes
    in_quote: str | None = None
    escaped = False
    close_idx = -1
    for idx in range(1, len(stripped)):
        c = stripped[idx]
        if in_quote == '"':
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_quote = None
        elif in_quote == "'":
            if c == "'":
                in_quote = None
        else:
            if c in ('"', "'"):
                in_quote = c
            elif c == "]":
                close_idx = idx
                break
            elif c == "#":
                return None
    if close_idx == -1:
        return None
    trailing = stripped[close_idx + 1 :].strip()
    if trailing and not trailing.startswith("#"):
        return None
    body = stripped[1:close_idx].strip()
    return _split_table_keys(body)


def _format_key(key: str) -> str:
    if BARE_KEY_RE.match(key):
        return key
    escaped = key.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _format_toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    if isinstance(value, list):
        return "[" + ", ".join(_format_toml_value(v) for v in value) + "]"
    raise ValueError(f"Unsupported TOML value type: {type(value).__name__}")


def _detect_newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def parse_codex_mcps(toml_path: Path) -> list[dict[str, Any]]:
    """Read [mcp_servers.*] entries from Codex config.toml safely (never exposing env values)."""
    if not toml_path.is_file():
        return []
    try:
        raw = toml_path.read_text(encoding="utf-8")
        data = tomllib.loads(raw)
    except (OSError, tomllib.TOMLDecodeError):
        return []

    servers = data.get("mcp_servers")
    if not isinstance(servers, dict):
        return []

    items: list[dict[str, Any]] = []
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        url = str(cfg.get("url") or cfg.get("serverUrl") or "")
        cmd = str(cfg.get("command") or "")
        args = cfg.get("args")
        env_obj = cfg.get("env")
        env_vars = cfg.get("env_vars")
        env_keys: set[str] = set()
        if isinstance(env_obj, dict):
            env_keys.update(str(k) for k in env_obj.keys())
        if isinstance(env_vars, list):
            env_keys.update(str(k) for k in env_vars)
        items.append(
            {
                "name": str(name),
                "type": "http" if url else "stdio",
                "enabled": bool(cfg.get("enabled", True)),
                "target": url or cmd,
                "args": [str(a) for a in args] if isinstance(args, list) else [],
                "env_keys": sorted(env_keys),
            }
        )
    items.sort(key=lambda m: m["name"].lower())
    return items


def set_codex_mcp_enabled(toml_path: Path, server_name: str, enabled: bool) -> dict[str, Any]:
    """Surgically toggle `enabled = true|false` inside [mcp_servers.<server_name>].

    Preserves comments, blank lines, formatting, sub-tables, and unrelated sections.
    Validates the resulting TOML with `tomllib.loads` before atomic replacement.
    """
    if not toml_path.is_file():
        raise FileNotFoundError(f"Codex config not found at {toml_path}")

    original = toml_path.read_text(encoding="utf-8")
    # Ensure existing file is valid TOML before touching it
    try:
        parsed = tomllib.loads(original)
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(f"Invalid TOML in {toml_path}: {exc}") from exc

    servers = parsed.get("mcp_servers")
    if not isinstance(servers, dict) or server_name not in servers:
        raise FileNotFoundError(f"MCP server {server_name!r} is not configured in {toml_path}")

    current_enabled = bool(servers[server_name].get("enabled", True))
    if current_enabled == enabled:
        return {"name": server_name, "enabled": enabled, "changed": False}

    newline = _detect_newline(original)
    lines = original.splitlines(keepends=True)
    target_keys = ["mcp_servers", server_name]

    section_start: int | None = None
    section_end = len(lines)
    for idx, line in enumerate(lines):
        header_keys = _parse_header_line(line)
        if header_keys is None:
            # Also end current section on [[array]] headers
            if section_start is not None and line.strip().startswith("[["):
                section_end = idx
                break
            continue
        if section_start is None:
            if header_keys == target_keys:
                section_start = idx
        else:
            section_end = idx
            break

    if section_start is None:
        # Server may have been defined solely via dotted key (e.g., mcp_servers.foo.command = ...)
        raise RuntimeError(
            f"Could not find [mcp_servers.{_format_key(server_name)}] section header in {toml_path}"
        )

    bool_str = "true" if enabled else "false"
    replaced = False
    for idx in range(section_start + 1, section_end):
        raw_line = lines[idx]
        line_ending = ""
        body = raw_line
        if raw_line.endswith("\r\n"):
            body, line_ending = raw_line[:-2], "\r\n"
        elif raw_line.endswith("\n"):
            body, line_ending = raw_line[:-1], "\n"
        match = ENABLED_LINE_RE.match(body)
        if match:
            lines[idx] = f"{match.group(1)}{bool_str}{match.group(3)}{line_ending}"
            replaced = True
            break

    if not replaced:
        header_line = lines[section_start]
        if not header_line.endswith(("\n", "\r\n")):
            lines[section_start] = header_line + newline
        lines.insert(section_start + 1, f"enabled = {bool_str}{newline}")

    new_text = "".join(lines)
    try:
        reparsed = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(f"Refusing to write invalid TOML after edit: {exc}") from exc

    if bool(reparsed.get("mcp_servers", {}).get(server_name, {}).get("enabled", True)) != enabled:
        raise RuntimeError(f"Verification failed after toggling MCP server {server_name!r}")

    atomic_write_text(toml_path, new_text)
    return {"name": server_name, "enabled": enabled, "changed": True}


def upsert_codex_mcp_server(
    toml_path: Path,
    server_name: str,
    cfg: dict[str, Any],
    enabled: bool = False,
) -> dict[str, Any]:
    """Append a new [mcp_servers.<name>] table if absent (disabled by default)."""
    if toml_path.is_file():
        original = toml_path.read_text(encoding="utf-8")
        try:
            parsed = tomllib.loads(original)
        except tomllib.TOMLDecodeError as exc:
            raise RuntimeError(f"Invalid TOML in {toml_path}: {exc}") from exc
        servers = parsed.get("mcp_servers")
        if isinstance(servers, dict) and server_name in servers:
            return {"name": server_name, "added": False, "enabled": bool(servers[server_name].get("enabled", True))}
        newline = _detect_newline(original)
    else:
        original = ""
        newline = "\n"

    block_lines = [f"[mcp_servers.{_format_key(server_name)}]", f"enabled = {'true' if enabled else 'false'}"]
    if cfg.get("url") or cfg.get("serverUrl"):
        block_lines.append(f"url = {_format_toml_value(str(cfg.get('url') or cfg.get('serverUrl')))}")
    elif cfg.get("command"):
        block_lines.append(f"command = {_format_toml_value(str(cfg['command']))}")
        if isinstance(cfg.get("args"), list):
            block_lines.append(f"args = {_format_toml_value([str(a) for a in cfg['args']])}")
    if isinstance(cfg.get("env_vars"), list) and cfg["env_vars"]:
        block_lines.append(f"env_vars = {_format_toml_value([str(k) for k in cfg['env_vars']])}")

    block = newline.join(block_lines) + newline
    if original:
        sep = "" if original.endswith(newline + newline) else (newline if original.endswith(newline) else newline + newline)
        new_text = original + sep + block
    else:
        new_text = block

    try:
        tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise RuntimeError(f"Refusing to write invalid TOML: {exc}") from exc

    atomic_write_text(toml_path, new_text)
    return {"name": server_name, "added": True, "enabled": enabled}
