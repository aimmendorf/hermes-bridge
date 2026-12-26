"""Loopback-only HTTP UI host for the Hermes Agent Dashboard (for Codex in-app browser).

Serves the exact same `ui/app.html` used by Antigravity's MCP App host over
127.0.0.1 with a per-session random bearer token, routing `POST /api/tool`
directly to `hermes_core` and `hermes_backup`.

Usage:
  python scripts/hermes_web.py
  python scripts/hermes_web.py --port 47831
  python scripts/hermes_web.py --port 47831 --open
"""

from __future__ import annotations

import argparse
import asyncio
import json
import pathlib
import secrets
import sys
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import hermes_backup  # noqa: E402
import hermes_core  # noqa: E402
import hermes_gateway_ws  # noqa: E402
import hermes_runtime  # noqa: E402
import hermes_telemetry  # noqa: E402

DEFAULT_PORT = 47831
MAX_REQUEST_BYTES = 40 * 1024 * 1024  # 40 MiB (covers 25 MiB base64 uploads)


def dispatch_tool(
    name: str,
    arguments: dict[str, Any] | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Dispatch a Hermes UI tool call and return its structured JSON result."""
    root = plugin_root or PLUGIN_ROOT
    args = arguments or {}

    if name == "hermes_dashboard":
        tab = str(args.get("tab") or "")
        profile = str(args.get("profile") or "") or None
        query = str(args.get("query") or "")
        ctx = hermes_core.get_context(profile=profile, plugin_root=root)
        resolved = ctx["profile"]
        runtime: dict[str, Any] | None = None
        efficiency: dict[str, Any] | None = None
        if ctx.get("initialized"):
            sessions = hermes_core.search_sessions(query=query, profile=resolved, limit=25, plugin_root=root)
            skills = hermes_core.list_skills(profile=resolved, plugin_root=root)
            boards = hermes_core.inspect_boards(profile=resolved, plugin_root=root)
            if ctx.get("source_mode") == "live":
                try:
                    runtime = hermes_runtime.get_runtime_status(profile=resolved, limit=15, plugin_root=root)
                except Exception:
                    runtime = None
            if tab == "efficiency":
                try:
                    efficiency = hermes_telemetry.get_efficiency_report(profile=resolved, days=7, plugin_root=root)
                except Exception:
                    efficiency = None
        else:
            sessions = {"profile": resolved, "query": "", "mode": "recent", "sessions": []}
            skills = {"profile": resolved, "skills_dir": "", "total": 0, "skills": []}
            boards = {"profile": resolved, "boards": [], "kanban_tasks": [], "projects": [], "cron_jobs": []}
        default_tab = "memory" if ctx.get("initialized") else "backup"
        return {
            "tab": tab or default_tab,
            "context": ctx,
            "sessions": sessions,
            "skills": skills,
            "boards": boards,
            "runtime": runtime,
            "efficiency": efficiency,
            "default_imported_home": str(hermes_core.DEFAULT_IMPORTED_HOME),
        }

    if name == "hermes_get_context":
        return hermes_core.get_context(profile=args.get("profile") or None, plugin_root=root)

    if name == "hermes_switch_profile":
        return hermes_core.switch_profile(profile=str(args["profile"]), plugin_root=root)

    if name == "hermes_update_memory":
        return hermes_core.update_memory(
            target=str(args["target"]),
            action=str(args["action"]),
            content=str(args.get("content") or ""),
            index=args.get("index"),
            match_text=args.get("match_text") or None,
            profile=args.get("profile") or None,
            plugin_root=root,
        )

    if name == "hermes_search_sessions":
        return hermes_core.search_sessions(
            query=str(args.get("query") or ""),
            profile=args.get("profile") or None,
            limit=int(args.get("limit") or 20),
            plugin_root=root,
        )

    if name == "hermes_get_session":
        return hermes_core.get_session_messages(
            session_id=str(args["session_id"]),
            profile=args.get("profile") or None,
            limit=int(args.get("limit") or 40),
            include_tools=bool(args.get("include_tools", False)),
            plugin_root=root,
        )

    if name == "hermes_list_skills":
        return hermes_core.list_skills(
            profile=args.get("profile") or None,
            category=str(args.get("category") or ""),
            query=str(args.get("query") or ""),
            plugin_root=root,
        )

    if name == "hermes_read_skill":
        return hermes_core.read_skill(
            skill_name=str(args["skill_name"]),
            profile=args.get("profile") or None,
            plugin_root=root,
        )

    if name == "hermes_save_skill":
        return hermes_core.save_skill(
            category=str(args["category"]),
            skill_name=str(args["skill_name"]),
            content=str(args["content"]),
            profile=args.get("profile") or None,
            plugin_root=root,
        )

    if name == "hermes_inspect_boards":
        return hermes_core.inspect_boards(
            profile=args.get("profile") or None,
            board=str(args.get("board") or ""),
            plugin_root=root,
        )

    if name == "hermes_inspect_backup":
        return hermes_backup.inspect_backup(source_path=str(args["source_path"]))

    if name == "hermes_import_backup":
        return hermes_backup.import_backup(
            source_path=str(args["source_path"]),
            target_dir=args.get("target_dir") or None,
            profiles=args.get("profiles") or None,
            mode=str(args.get("mode") or "replace"),
            include_sessions=bool(args.get("include_sessions", True)),
            include_boards=bool(args.get("include_boards", True)),
            include_skills=bool(args.get("include_skills", True)),
            activate=bool(args.get("activate", True)),
            plugin_root=root,
        )

    if name == "hermes_import_backup_upload":
        return hermes_backup.import_backup_bytes(
            filename=str(args.get("filename") or "backup.zip"),
            data_base64=str(args["data_base64"]),
            target_dir=args.get("target_dir") or None,
            profiles=args.get("profiles") or None,
            mode=str(args.get("mode") or "replace"),
            include_sessions=bool(args.get("include_sessions", True)),
            include_boards=bool(args.get("include_boards", True)),
            include_skills=bool(args.get("include_skills", True)),
            activate=bool(args.get("activate", True)),
            plugin_root=root,
        )

    if name == "hermes_export_backup":
        return hermes_backup.export_backup(
            output_path=args.get("output_path") or None,
            profiles=args.get("profiles") or None,
            include_sessions=bool(args.get("include_sessions", True)),
            include_boards=bool(args.get("include_boards", True)),
            include_skills=bool(args.get("include_skills", True)),
            plugin_root=root,
        )

    if name == "hermes_set_source":
        return hermes_core.set_hermes_source(
            hermes_home=str(args["hermes_home"]),
            active_profile=args.get("active_profile") or None,
            source_mode="live",
            plugin_root=root,
        )

    if name == "hermes_runtime_status":
        return hermes_runtime.get_runtime_status(
            profile=str(args.get("profile") or "default"),
            limit=int(args.get("limit") or 20),
            plugin_root=root,
        )

    if name == "hermes_efficiency_report":
        return hermes_telemetry.get_efficiency_report(
            profile=str(args.get("profile") or "default"),
            days=int(args.get("days") or 7),
            session_limit=int(args.get("session_limit") or 15),
            plugin_root=root,
        )

    if name == "hermes_job_status":
        return asyncio.run(
            hermes_gateway_ws.get_job_status(
                job_id=str(args["job_id"]),
                wait_seconds=float(args.get("wait_seconds") or 0),
                tail_chars=int(args.get("tail_chars") or 4000),
                plugin_root=root,
            )
        )

    if name == "hermes_reply":
        return asyncio.run(
            hermes_gateway_ws.reply_to_job(
                job_id=str(args["job_id"]),
                message=str(args["message"]),
                wait_seconds=float(args.get("wait_seconds") or 0),
                plugin_root=root,
            )
        )

    if name == "hermes_job_cancel":
        return asyncio.run(
            hermes_gateway_ws.cancel_job(
                job_id=str(args["job_id"]),
                reason=str(args.get("reason") or ""),
                plugin_root=root,
            )
        )

    raise ValueError(f"Unknown tool: {name}")


def create_server(
    port: int = DEFAULT_PORT,
    token: str | None = None,
    plugin_root: pathlib.Path | None = None,
) -> tuple[ThreadingHTTPServer, str, str]:
    """Create a loopback-only ThreadingHTTPServer and return (server, url, token)."""
    root = plugin_root or PLUGIN_ROOT
    auth_token = token or secrets.token_urlsafe(24)
    ui_html_path = root / "ui" / "app.html"

    class HermesHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _check_token(self, query_token: str = "") -> bool:
            header_token = self.headers.get("X-Hermes-Token", "")
            candidate = header_token or query_token
            return bool(candidate) and secrets.compare_digest(candidate, auth_token)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/healthz":
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if parsed.path in ("/", "/index.html"):
                qs = urllib.parse.parse_qs(parsed.query)
                q_tok = (qs.get("token") or [""])[0]
                if not self._check_token(q_tok):
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED,
                        {"error": "Missing or invalid session token. Open the URL printed by hermes_web.py."},
                    )
                    return
                if not ui_html_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "ui/app.html not found"})
                    return
                body = ui_html_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/api/tool":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            if not self._check_token():
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid or missing X-Hermes-Token"})
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length"})
                return
            if length <= 0 or length > MAX_REQUEST_BYTES:
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Request body empty or too large"})
                return

            try:
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                tool_name = str(req.get("name") or "")
                tool_args = req.get("arguments") or {}
                if not isinstance(tool_args, dict):
                    raise ValueError("arguments must be a JSON object")
                result = dispatch_tool(tool_name, tool_args, plugin_root=root)
                self._send_json(HTTPStatus.OK, {"ok": True, "structuredContent": result})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    server = ThreadingHTTPServer(("127.0.0.1", port), HermesHandler)
    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/?token={auth_token}"
    return server, url, auth_token


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the Hermes Agent loopback web dashboard (for Codex macOS in-app browser)."
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Loopback port (default: {DEFAULT_PORT}, 0 for auto)")
    parser.add_argument("--open", action="store_true", help="Open the dashboard URL in the default browser")
    args = parser.parse_args(argv)

    server, url, _ = create_server(port=args.port)
    print(f"Hermes Agent Dashboard (loopback only):\n  {url}", flush=True)
    print("Open this URL in Codex's in-app browser pane (Ctrl+C to stop).", flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
