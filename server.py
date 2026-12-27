#!/usr/bin/env python3
"""agent-skill-manager local HTTP server (loopback 127.0.0.1 only)."""

from __future__ import annotations

import argparse
import json
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from core.adapters import default_agent_id, get_adapter, list_agent_summaries
from core.catalog import enrich_catalog_for_agent, load_catalog
from core.config import (
    DEFAULT_PORT,
    AppPaths,
    default_paths,
    get_env_port,
    is_debug_enabled,
)
from core.freefall import run_freefall_preflight
from core.presets import (
    annotate_presets_missing,
    apply_preset,
    apply_presets,
    compute_preset_union,
    create_preset,
    delete_preset,
    detect_active_presets,
    load_presets,
    update_preset,
)
from core.sync import apply_skill_sync, preview_skill_sync
from core.updater import check_all_updates, get_sources_with_state, job_manager

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}


def build_state(agent_id: str | None = None, paths: AppPaths | None = None) -> dict[str, Any]:
    resolved = paths or default_paths()
    effective_agent = (agent_id or "").strip() if isinstance(agent_id, str) else ""
    adapter = get_adapter(effective_agent or "antigravity", resolved)
    plugins = adapter.list_plugins()
    skills = adapter.list_skills()
    mcps = adapter.list_mcps()
    catalog = load_catalog(resolved)
    raw_presets = load_presets(resolved)
    presets = annotate_presets_missing(raw_presets, adapter, plugins, skills, mcps, catalog)
    active_presets = detect_active_presets(
        raw_presets, plugins, skills, mcps, adapter=adapter, catalog=catalog
    )
    active_preset = active_presets[0] if len(active_presets) == 1 else None
    summary = adapter.build_summary(plugins, skills, mcps)

    # Refresh agents list reusing computed summary for the active agent
    agents = list_agent_summaries(resolved)
    for item in agents:
        if item["id"] == adapter.id:
            item["summary"] = summary

    return {
        "agent": adapter.id,
        "agent_info": adapter.info(),
        "agents": agents,
        "plugins": plugins,
        "skills": skills,
        "mcps": mcps,
        "presets": presets,
        "active_preset": active_preset,
        "active_presets": active_presets,
        "summary": summary,
    }


def build_catalog(agent_id: str | None = None, paths: AppPaths | None = None) -> dict[str, Any]:
    resolved = paths or default_paths()
    effective_agent = (agent_id or "").strip() if isinstance(agent_id, str) else ""
    adapter = get_adapter(effective_agent or "antigravity", resolved)
    plugins = adapter.list_plugins()
    skills = adapter.list_skills()
    mcps = adapter.list_mcps()
    raw_catalog = load_catalog(resolved)
    items = enrich_catalog_for_agent(raw_catalog, adapter, plugins, skills, mcps)
    categories = sorted({str(i.get("category", "General")) for i in items})
    return {
        "agent": adapter.id,
        "items": items,
        "categories": categories,
    }


def make_handler(bound_port: int, paths: AppPaths) -> type[BaseHTTPRequestHandler]:
    allowed_origins = {
        f"http://127.0.0.1:{bound_port}",
        f"http://localhost:{bound_port}",
    }

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            if is_debug_enabled():
                super().log_message(fmt, *args)

        def _send_json(self, payload: Any, status: int = 200) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_error_json(self, status: int, message: str) -> None:
            self._send_json({"error": message}, status=status)

        def _read_json(self) -> dict[str, Any]:
            length_str = self.headers.get("Content-Length", "0")
            try:
                length = int(length_str)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length") from exc
            if length <= 0:
                return {}
            if length > 1_048_576:
                raise ValueError("Request body too large")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def _check_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            live_port = self.server.server_port
            if origin in allowed_origins or origin in {
                f"http://127.0.0.1:{live_port}",
                f"http://localhost:{live_port}",
            }:
                return True
            self._send_error_json(HTTPStatus.FORBIDDEN, f"Disallowed Origin: {origin}")
            return False

        def _serve_static(self, rel_path: str) -> None:
            static_root = paths.static_dir.resolve()
            target = (paths.static_dir / rel_path).resolve()
            if not str(target).startswith(str(static_root)) or not target.is_file():
                self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
                return
            data = target.read_bytes()
            ctype = STATIC_TYPES.get(target.suffix.lower(), "application/octet-stream")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _stream_job(self, job_id: str) -> None:
            job = job_manager.get_job(job_id)
            if job is None:
                self._send_error_json(HTTPStatus.NOT_FOUND, "Job not found")
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            cursor = 0
            try:
                while True:
                    with job.cond:
                        if cursor >= len(job.logs) and job.status == "running":
                            job.cond.wait(timeout=1.0)
                        new_logs = job.logs[cursor:]
                        cursor = len(job.logs)
                        status = job.status

                    for entry in new_logs:
                        chunk = f"event: log\ndata: {json.dumps(entry)}\n\n".encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()

                    if status != "running" and not new_logs:
                        done_payload = {
                            "status": status,
                            "kind": job.kind,
                            "succeeded": job.succeeded,
                            "failed": job.failed,
                            "backup_path": job.backup_path,
                            "finished_at": job.finished_at,
                        }
                        self.wfile.write(
                            f"event: done\ndata: {json.dumps(done_payload)}\n\n".encode("utf-8")
                        )
                        self.wfile.flush()
                        return

                    if status == "running" and not new_logs:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return

        def _query_agent(self, qs: dict[str, list[str]]) -> str:
            vals = qs.get("agent")
            val = (vals[0] if vals else "").strip()
            return val or "antigravity"

        def _resolve_body_agent(self, body: dict[str, Any], qs: dict[str, list[str]]) -> str:
            raw = body.get("agent")
            cleaned = raw.strip() if isinstance(raw, str) else ""
            return cleaned or self._query_agent(qs)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query)
            agent_id = self._query_agent(qs)
            try:
                if path == "/":
                    self._serve_static("index.html")
                    return
                if path in ("/style.css", "/app.js", "/favicon.svg"):
                    self._serve_static(path.lstrip("/"))
                    return
                if path == "/api/health":
                    self._send_json(
                        {
                            "ok": True,
                            "name": "agent-skill-manager",
                            "ts": time.time(),
                            "port": self.server.server_port,
                        }
                    )
                    return
                if path == "/api/agents":
                    self._send_json(
                        {
                            "agents": list_agent_summaries(paths),
                            "default_agent": default_agent_id(paths),
                        }
                    )
                    return
                if path == "/api/state":
                    self._send_json(build_state(agent_id, paths))
                    return
                if path == "/api/catalog":
                    self._send_json(build_catalog(agent_id, paths))
                    return
                if path == "/api/preflight/freefall":
                    self._send_json(run_freefall_preflight(home=paths.home))
                    return
                if path == "/api/updates/sources":
                    self._send_json(get_sources_with_state(paths))
                    return
                if path.startswith("/api/jobs/"):
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 3:
                        job = job_manager.get_job(parts[2])
                        if job is None:
                            self._send_error_json(HTTPStatus.NOT_FOUND, "Job not found")
                        else:
                            self._send_json(job.snapshot())
                        return
                    if len(parts) == 4 and parts[3] == "stream":
                        self._stream_job(parts[2])
                        return
                self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            except Exception as exc:
                self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

        def do_POST(self) -> None:
            if not self._check_origin():
                return
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query)
            try:
                parts = [p for p in path.split("/") if p]
                if path == "/api/shutdown":
                    self._send_json({"ok": True, "shutting_down": True})
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                    return

                body = self._read_json()
                agent_id = self._resolve_body_agent(body, qs)

                if len(parts) == 4 and parts[0] == "api" and parts[1] == "plugins" and parts[3] == "toggle":
                    if "enabled" not in body or not isinstance(body["enabled"], bool):
                        self._send_error_json(HTTPStatus.BAD_REQUEST, "Boolean 'enabled' is required")
                        return
                    adapter = get_adapter(agent_id, paths)
                    res = adapter.toggle_plugin(parts[2], body["enabled"])
                    self._send_json({"result": res, "state": build_state(adapter.id, paths)})
                    return

                if len(parts) == 4 and parts[0] == "api" and parts[1] == "skills" and parts[3] == "toggle":
                    if "enabled" not in body or not isinstance(body["enabled"], bool):
                        self._send_error_json(HTTPStatus.BAD_REQUEST, "Boolean 'enabled' is required")
                        return
                    adapter = get_adapter(agent_id, paths)
                    res = adapter.toggle_skill(parts[2], body["enabled"])
                    self._send_json({"result": res, "state": build_state(adapter.id, paths)})
                    return

                if len(parts) == 4 and parts[0] == "api" and parts[1] == "mcps" and parts[3] == "toggle":
                    if "enabled" not in body or not isinstance(body["enabled"], bool):
                        self._send_error_json(HTTPStatus.BAD_REQUEST, "Boolean 'enabled' is required")
                        return
                    adapter = get_adapter(agent_id, paths)
                    res = adapter.toggle_mcp(parts[2], body["enabled"])
                    self._send_json({"result": res, "state": build_state(adapter.id, paths)})
                    return

                if path == "/api/presets/preview":
                    ids = body.get("ids")
                    if not isinstance(ids, list):
                        self._send_error_json(HTTPStatus.BAD_REQUEST, "'ids' array is required")
                        return
                    adapter = get_adapter(agent_id, paths)
                    presets = load_presets(paths)
                    union = compute_preset_union(
                        ids,
                        presets,
                        adapter,
                        adapter.list_plugins(),
                        adapter.list_skills(),
                        adapter.list_mcps(),
                        load_catalog(paths),
                    )
                    self._send_json(union)
                    return

                if path == "/api/presets/apply":
                    ids = body.get("ids")
                    if not isinstance(ids, list):
                        self._send_error_json(HTTPStatus.BAD_REQUEST, "'ids' array is required")
                        return
                    adapter = get_adapter(agent_id, paths)
                    res = apply_presets(ids, adapter, paths)
                    self._send_json({"result": res, "state": build_state(adapter.id, paths)})
                    return

                if len(parts) == 4 and parts[0] == "api" and parts[1] == "presets" and parts[3] == "apply":
                    adapter = get_adapter(agent_id, paths)
                    res = apply_preset(parts[2], adapter, paths)
                    self._send_json({"result": res, "state": build_state(adapter.id, paths)})
                    return

                if path == "/api/presets":
                    preset = create_preset(body, paths)
                    self._send_json(
                        {"preset": preset, "state": build_state(agent_id, paths)},
                        status=HTTPStatus.CREATED,
                    )
                    return

                if path == "/api/sync/preview":
                    target_agents = body.get("target_agents")
                    if not isinstance(target_agents, list):
                        self._send_error_json(HTTPStatus.BAD_REQUEST, "'target_agents' array is required")
                        return
                    preview = preview_skill_sync(
                        source_agent=str(body.get("source_agent") or agent_id),
                        target_agents=[str(t) for t in target_agents],
                        paths=paths,
                        include_plugin_skills=bool(body.get("include_plugin_skills", True)),
                        dest_state=str(body.get("dest_state") or "disabled"),
                        mode=str(body.get("mode") or "copy"),
                        overwrite=bool(body.get("overwrite", False)),
                    )
                    self._send_json(preview)
                    return

                if path == "/api/sync/apply":
                    target_agents = body.get("target_agents")
                    if not isinstance(target_agents, list):
                        self._send_error_json(HTTPStatus.BAD_REQUEST, "'target_agents' array is required")
                        return
                    res = apply_skill_sync(
                        source_agent=str(body.get("source_agent") or agent_id),
                        target_agents=[str(t) for t in target_agents],
                        paths=paths,
                        include_plugin_skills=bool(body.get("include_plugin_skills", True)),
                        dest_state=str(body.get("dest_state") or "disabled"),
                        mode=str(body.get("mode") or "copy"),
                        overwrite=bool(body.get("overwrite", False)),
                    )
                    self._send_json({"result": res, "state": build_state(agent_id, paths)})
                    return

                if path == "/api/catalog/install":
                    ids = body.get("ids")
                    if not isinstance(ids, list) or not ids:
                        self._send_error_json(HTTPStatus.BAD_REQUEST, "Non-empty 'ids' array is required")
                        return
                    enable = bool(body.get("enable", False))
                    adapter = get_adapter(agent_id, paths)
                    job = job_manager.start_install([str(i) for i in ids], adapter, paths, enable=enable)
                    self._send_json(
                        {"job_id": job.id, "target_ids": job.target_ids, "agent": adapter.id},
                        status=HTTPStatus.ACCEPTED,
                    )
                    return

                if path == "/api/updates/check":
                    adapter = get_adapter(agent_id, paths)
                    self._send_json(check_all_updates(adapter, paths))
                    return

                if path == "/api/updates/run":
                    ids = body.get("ids")
                    if ids is not None and not isinstance(ids, list):
                        self._send_error_json(HTTPStatus.BAD_REQUEST, "'ids' must be an array")
                        return
                    adapter = get_adapter(agent_id, paths)
                    job = job_manager.start_update(ids, adapter, paths)
                    self._send_json(
                        {"job_id": job.id, "target_ids": job.target_ids, "agent": adapter.id},
                        status=HTTPStatus.ACCEPTED,
                    )
                    return

                self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            except FileNotFoundError as exc:
                self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
            except FileExistsError as exc:
                self._send_error_json(HTTPStatus.CONFLICT, str(exc))
            except RuntimeError as exc:
                self._send_error_json(HTTPStatus.CONFLICT, str(exc))
            except Exception as exc:
                self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

        def do_PUT(self) -> None:
            if not self._check_origin():
                return
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query)
            try:
                parts = [p for p in path.split("/") if p]
                if len(parts) == 3 and parts[0] == "api" and parts[1] == "presets":
                    body = self._read_json()
                    agent_id = self._resolve_body_agent(body, qs)
                    preset = update_preset(parts[2], body, paths)
                    self._send_json({"preset": preset, "state": build_state(agent_id, paths)})
                    return
                self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
            except (ValueError, json.JSONDecodeError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            except FileNotFoundError as exc:
                self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
            except Exception as exc:
                self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

        def do_DELETE(self) -> None:
            if not self._check_origin():
                return
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query)
            try:
                parts = [p for p in path.split("/") if p]
                if len(parts) == 3 and parts[0] == "api" and parts[1] == "presets":
                    agent_id = self._query_agent(qs)
                    res = delete_preset(parts[2], paths)
                    self._send_json({"result": res, "state": build_state(agent_id, paths)})
                    return
                self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
            except ValueError as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
            except FileNotFoundError as exc:
                self._send_error_json(HTTPStatus.NOT_FOUND, str(exc))
            except Exception as exc:
                self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    return Handler


def create_server(port: int = DEFAULT_PORT, paths: AppPaths | None = None) -> ThreadingHTTPServer:
    resolved = paths or default_paths()
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(port, resolved))


def main() -> None:
    parser = argparse.ArgumentParser(description="agent-skill-manager local server")
    parser.add_argument(
        "--port",
        type=int,
        default=get_env_port(),
        help=f"Loopback port to bind (default: {DEFAULT_PORT})",
    )
    args = parser.parse_args()

    server = create_server(args.port)
    print(f"agent-skill-manager listening on http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
