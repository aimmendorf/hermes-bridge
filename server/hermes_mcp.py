"""MCP server & MCP App host for Hermes Agent Desktop integration."""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import hermes_backup  # noqa: E402
import hermes_core  # noqa: E402
import hermes_gateway_ws  # noqa: E402
import hermes_runtime  # noqa: E402

APP_URI = "ui://hermes/app.html"
UI_HTML_PATH = PLUGIN_ROOT / "ui" / "app.html"

DASHBOARD_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI, "visibility": ["model", "app"]},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Hermes"},
            {"type": "global", "title": "Hermes"},
        ]
    },
    "openai/ui": {
        "resourceUri": APP_URI,
        "entrypoints": {
            "sidebar": {"enabled": True, "title": "Hermes"},
            "panel": {"enabled": True, "title": "Hermes"},
        },
    },
}

SHARED_TOOL_META: dict[str, Any] = {
    "ui": {"visibility": ["model", "app"]},
}

mcp = MCPServer("hermes-hub")


def _ok(text: str, data: dict[str, Any]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=data,
    )


def _err(message: str) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=f"Error: {message}")],
        structured_content={"error": message},
        is_error=True,
    )


@mcp.resource(
    APP_URI,
    name="Hermes Agent GUI",
    title="Hermes Agent GUI",
    description="Interactive Hermes Agent memory, session recall, skills, and board dashboard.",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def hermes_app_html() -> str:
    if not UI_HTML_PATH.is_file():
        return "<!doctype html><html><body><p>Hermes UI bundle missing.</p></body></html>"
    return UI_HTML_PATH.read_text(encoding="utf-8")


@mcp.tool(
    name="hermes_dashboard",
    title="Hermes Agent Dashboard",
    description=(
        "Open or refresh the interactive Hermes Agent GUI (Memory & Soul, "
        "state.db FTS5 sessions, skills library, Kanban/Cron boards, and Backup/Import)."
    ),
    meta=DASHBOARD_META,
)
def hermes_dashboard(tab: str = "", profile: str = "", query: str = "") -> CallToolResult:
    try:
        ctx = hermes_core.get_context(profile=profile or None)
        resolved = ctx["profile"]
        if ctx.get("initialized"):
            sessions = hermes_core.search_sessions(query=query, profile=resolved, limit=25)
            skills = hermes_core.list_skills(profile=resolved)
            boards = hermes_core.inspect_boards(profile=resolved)
        else:
            sessions = {"profile": resolved, "query": "", "mode": "recent", "sessions": []}
            skills = {"profile": resolved, "skills_dir": "", "total": 0, "skills": []}
            boards = {"profile": resolved, "kanban_tasks": [], "projects": [], "cron_jobs": []}

        default_tab = "memory" if ctx.get("initialized") else "backup"
        payload: dict[str, Any] = {
            "tab": tab or default_tab,
            "context": ctx,
            "sessions": sessions,
            "skills": skills,
            "boards": boards,
            "default_imported_home": str(hermes_core.DEFAULT_IMPORTED_HOME),
        }
        if ctx.get("initialized"):
            summary = (
                f"Hermes dashboard loaded for profile '{resolved}' ({ctx.get('source_mode', 'live')}): "
                f"MEMORY {ctx['memory']['char_count']}/{ctx['memory']['cap']} chars, "
                f"USER {ctx['user']['char_count']}/{ctx['user']['cap']} chars, "
                f"{len(sessions['sessions'])} sessions listed, "
                f"{skills['total']} skills, "
                f"{len(boards['cron_jobs'])} cron jobs."
            )
        else:
            summary = (
                f"Hermes dashboard opened in onboarding mode (no Hermes store found at "
                f"{ctx['hermes_home']}). Use the Backup / Import tab to import a Hermes backup."
            )
        return _ok(summary, payload)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_get_context",
    title="Get Hermes Profile Context",
    description="Read SOUL.md, USER.md, MEMORY.md, char budgets, and profile list.",
    meta=SHARED_TOOL_META,
)
def hermes_get_context(profile: str = "") -> CallToolResult:
    try:
        ctx = hermes_core.get_context(profile=profile or None)
        summary = (
            f"Profile '{ctx['profile']}' (active='{ctx['active_profile']}'). "
            f"MEMORY: {ctx['memory']['char_count']}/{ctx['memory']['cap']} chars "
            f"({len(ctx['memory']['entries'])} entries). "
            f"USER: {ctx['user']['char_count']}/{ctx['user']['cap']} chars "
            f"({len(ctx['user']['entries'])} entries)."
        )
        return _ok(summary + "\n\n" + json.dumps({
            "profile": ctx["profile"],
            "memory_entries": ctx["memory"]["entries"],
            "user_entries": ctx["user"]["entries"],
            "duplicate_hints": ctx["memory"]["duplicate_hints"],
        }, ensure_ascii=False, indent=2), ctx)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_switch_profile",
    title="Switch Active Hermes Profile",
    description="Switch the active Hermes profile (e.g. 'default' or a named profile) and sync rules/AGENTS.md.",
    meta=SHARED_TOOL_META,
)
def hermes_switch_profile(profile: str) -> CallToolResult:
    try:
        res = hermes_core.switch_profile(profile=profile)
        return _ok(
            f"Switched active Hermes profile to '{res['active_profile']}' and synced AGENTS.md.",
            res,
        )
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_update_memory",
    title="Update Hermes Memory or Soul",
    description=(
        "Update MEMORY.md (max 2200 chars), USER.md (max 1375 chars), or SOUL.md "
        "preserving § entry delimiters, lock files, backups, and AGENTS.md sync."
    ),
    meta=SHARED_TOOL_META,
)
def hermes_update_memory(
    target: str,
    action: str,
    content: str = "",
    index: int | None = None,
    match_text: str = "",
    profile: str = "",
) -> CallToolResult:
    try:
        res = hermes_core.update_memory(
            target=target,
            action=action,
            content=content,
            index=index,
            match_text=match_text or None,
            profile=profile or None,
        )
        upd = res["updated"]
        cap_str = f"/{upd['cap']}" if "cap" in upd else ""
        return _ok(
            f"Updated {target.upper()} ({action}) on profile '{res['profile']}': "
            f"{upd['char_count']}{cap_str} chars.",
            res,
        )
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_search_sessions",
    title="Search Hermes Sessions (state.db)",
    description="Search past Hermes Agent conversations in state.db via FTS5 (or list recent when query is empty).",
    meta=SHARED_TOOL_META,
)
def hermes_search_sessions(query: str = "", profile: str = "", limit: int = 20) -> CallToolResult:
    try:
        res = hermes_core.search_sessions(
            query=query, profile=profile or None, limit=limit
        )
        lines = [
            f"Found {len(res['sessions'])} sessions in profile '{res['profile']}' (mode={res['mode']}):"
        ]
        for s in res["sessions"][:10]:
            lines.append(
                f"- {s['id']} | {s.get('title') or '(untitled)'} | {s.get('last_activity_iso', '')} | {s.get('snippet', '')}"
            )
        return _ok("\n".join(lines), res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_get_session",
    title="Read Hermes Session Transcript",
    description="Read active messages and metadata for a specific Hermes session ID from state.db.",
    meta=SHARED_TOOL_META,
)
def hermes_get_session(session_id: str, profile: str = "", limit: int = 40) -> CallToolResult:
    try:
        res = hermes_core.get_session_messages(
            session_id=session_id, profile=profile or None, limit=limit
        )
        s = res["session"]
        header = (
            f"Session {s['id']} ({s.get('title') or 'untitled'}) | "
            f"model={s.get('model')} | msgs={len(res['messages'])}"
        )
        preview = "\n".join(
            f"[{m['role']}] {m['content'][:400]}" for m in res["messages"][-8:]
        )
        return _ok(f"{header}\n\n{preview}", res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_list_skills",
    title="List Hermes Skills",
    description="List Hermes skills with custom/bundled classification and global/project mount scopes.",
    meta=SHARED_TOOL_META,
)
def hermes_list_skills(profile: str = "", category: str = "", query: str = "") -> CallToolResult:
    try:
        res = hermes_core.list_skills(
            profile=profile or None, category=category, query=query
        )
        lines = [f"{res['total']} skills in profile '{res['profile']}':"]
        for sk in res["skills"][:30]:
            mounts = ",".join(sk["mounts"]) if sk["mounts"] else "on-demand"
            lines.append(f"- {sk['name']} [{sk['category']}/{sk['origin']}] ({mounts})")
        return _ok("\n".join(lines), res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_read_skill",
    title="Read Hermes Skill",
    description="Read the full SKILL.md and list bundled references/scripts/templates for a Hermes skill.",
    meta=SHARED_TOOL_META,
)
def hermes_read_skill(skill_name: str, profile: str = "") -> CallToolResult:
    try:
        res = hermes_core.read_skill(skill_name=skill_name, profile=profile or None)
        return _ok(f"# {res['name']} ({res['path']})\n\n{res['content']}", res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_save_skill",
    title="Save Hermes Skill",
    description="Create or update a SKILL.md in the Hermes skills library with frontmatter validation and backup.",
    meta=SHARED_TOOL_META,
)
def hermes_save_skill(
    category: str, skill_name: str, content: str, profile: str = ""
) -> CallToolResult:
    try:
        res = hermes_core.save_skill(
            category=category,
            skill_name=skill_name,
            content=content,
            profile=profile or None,
        )
        return _ok(f"Saved skill '{res['skill']}' to {res['path']}.", res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_inspect_boards",
    title="Inspect Hermes Kanban, Projects, & Cron",
    description="Read-only inspection of kanban.db, projects.db, and cron/jobs.json.",
    meta=SHARED_TOOL_META,
)
def hermes_inspect_boards(profile: str = "") -> CallToolResult:
    try:
        res = hermes_core.inspect_boards(profile=profile or None)
        summary = (
            f"Boards for profile '{res['profile']}': "
            f"{len(res['kanban_tasks'])} kanban tasks, "
            f"{len(res['projects'])} projects, "
            f"{len(res['cron_jobs'])} cron jobs."
        )
        return _ok(summary, res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_inspect_backup",
    title="Inspect Hermes Backup Archive or Folder",
    description=(
        "Preview a Hermes backup (.zip, .tar.gz, or folder) before importing: "
        "shows detected profiles, file counts, sizes, and any filtered secrets."
    ),
    meta=SHARED_TOOL_META,
)
def hermes_inspect_backup(source_path: str) -> CallToolResult:
    try:
        res = hermes_backup.inspect_backup(source_path=source_path)
        prof_names = [p["name"] for p in res["profiles"]]
        summary = (
            f"Backup '{res['source_path']}' ({res['kind']}): "
            f"profiles={prof_names}, {res['portable_files']} portable files "
            f"({res['portable_bytes'] / (1024 * 1024):.2f} MiB), "
            f"{res['blocked_secret_count']} secret/transient files blocked."
        )
        return _ok(summary, res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_import_backup",
    title="Import Hermes Backup from Local Path",
    description=(
        "Import a Hermes backup (.zip, .tar.gz, or folder) into a local store, "
        "strictly excluding secrets/credentials, and optionally activate it in Antigravity."
    ),
    meta=SHARED_TOOL_META,
)
def hermes_import_backup(
    source_path: str,
    target_dir: str = "",
    profiles: list[str] | None = None,
    mode: str = "replace",
    include_sessions: bool = True,
    include_boards: bool = True,
    include_skills: bool = True,
    activate: bool = True,
) -> CallToolResult:
    try:
        res = hermes_backup.import_backup(
            source_path=source_path,
            target_dir=target_dir or None,
            profiles=profiles or None,
            mode=mode,
            include_sessions=include_sessions,
            include_boards=include_boards,
            include_skills=include_skills,
            activate=activate,
        )
        rec = res["import_record"]
        summary = (
            f"Imported {rec['files_imported']} files ({rec['bytes_imported'] / (1024 * 1024):.2f} MiB) "
            f"for profiles {rec['profiles']} into {res['target_dir']} "
            f"(blocked {res['blocked_secret_count']} secrets/transient files)."
        )
        return _ok(summary, res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_import_backup_upload",
    title="Import Uploaded Hermes Backup Archive",
    description=(
        "Import a base64-encoded .zip or .tar.gz Hermes backup uploaded from the GUI "
        "(up to 25 MiB; use hermes_import_backup with a local path for larger state.db archives)."
    ),
    meta=SHARED_TOOL_META,
)
def hermes_import_backup_upload(
    filename: str,
    data_base64: str,
    target_dir: str = "",
    mode: str = "replace",
    include_sessions: bool = True,
    include_boards: bool = True,
    include_skills: bool = True,
    activate: bool = True,
) -> CallToolResult:
    try:
        res = hermes_backup.import_backup_bytes(
            filename=filename,
            data_base64=data_base64,
            target_dir=target_dir or None,
            mode=mode,
            include_sessions=include_sessions,
            include_boards=include_boards,
            include_skills=include_skills,
            activate=activate,
        )
        rec = res["import_record"]
        summary = (
            f"Imported uploaded archive '{filename}': {rec['files_imported']} files "
            f"for profiles {rec['profiles']} into {res['target_dir']}."
        )
        return _ok(summary, res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_export_backup",
    title="Export Portable Hermes Backup",
    description=(
        "Export a clean, secret-free portable .zip backup of selected Hermes profiles "
        "using WAL-safe SQLite backups, ready to import on another machine (e.g. macOS)."
    ),
    meta=SHARED_TOOL_META,
)
def hermes_export_backup(
    output_path: str = "",
    profiles: list[str] | None = None,
    include_sessions: bool = True,
    include_boards: bool = True,
    include_skills: bool = True,
) -> CallToolResult:
    try:
        res = hermes_backup.export_backup(
            output_path=output_path or None,
            profiles=profiles or None,
            include_sessions=include_sessions,
            include_boards=include_boards,
            include_skills=include_skills,
        )
        summary = (
            f"Exported sanitized backup to {res['output_path']} "
            f"({res['size_bytes'] / (1024 * 1024):.2f} MiB, {res['file_count']} files)."
        )
        return _ok(summary, res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_set_source",
    title="Switch Hermes Data Directory",
    description="Point the Hermes bridge at a different local Hermes home or imported backup directory.",
    meta=SHARED_TOOL_META,
)
def hermes_set_source(hermes_home: str, active_profile: str = "") -> CallToolResult:
    try:
        res = hermes_core.set_hermes_source(
            hermes_home=hermes_home,
            active_profile=active_profile or None,
            source_mode="live",
        )
        return _ok(
            f"Switched Hermes data source to {res['hermes_home']} (profile='{res['active_profile']}').",
            res,
        )
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_runtime_status",
    title="Inspect Hermes Runtime, Teammates Ledger, & Quotas",
    description=(
        "Read-only status of the local Hermes Gateway (PID, version, served profiles via OS-ACL control pipe), "
        "hermes-teammates/data.db recent runs and per-role scorecard, work/ directory hygiene, "
        "optional ProviderRouter quota snapshot, and plugin-local bridge jobs."
    ),
    meta=SHARED_TOOL_META,
)
def hermes_runtime_status(profile: str = "default", limit: int = 20) -> CallToolResult:
    try:
        res = hermes_runtime.get_runtime_status(profile=profile or "default", limit=limit)
        gw = res["gateway"]
        tm = res["teammates"]
        wk = res["work_dir"]
        gw_line = (
            f"Gateway ONLINE (PID {gw.get('pid')}, v{gw.get('version')}, {gw.get('api_origin')}, state={gw.get('state')})"
            if gw.get("online")
            else f"Gateway OFFLINE ({gw.get('error_code')}: {gw.get('error')})"
        )
        lines = [
            f"Profile '{res['profile']}' | {gw_line}",
            f"Teammates: total={tm.get('total_runs', 0)}, live={tm.get('live_runs', 0)} | work/ entries={wk.get('count', 0)}"
            + (" [ORPHAN WARNING]" if wk.get("orphan_warning") else ""),
        ]
        quotas = res.get("quotas") or {}
        if quotas.get("available"):
            qparts: list[str] = []
            for pname, pinfo in (quotas.get("paid") or {}).items():
                bstrs = [
                    f"{bn}={bv['remaining_pct']}%"
                    for bn, bv in (pinfo.get("buckets") or {}).items()
                    if bv.get("remaining_pct") is not None
                ]
                if bstrs:
                    qparts.append(f"{pname}({', '.join(bstrs)})")
            ls = quotas.get("llama_swap") or {}
            if ls.get("status"):
                qparts.append(f"llama_swap={ls['status']}" + ("/paused" if ls.get("paused") else ""))
            if qparts:
                age = f"{quotas['age_seconds']}s" if quotas.get("age_seconds") is not None else "?"
                lines.append(f"Quotas ({age} ago): " + " | ".join(qparts))
        for run in (tm.get("recent_runs") or [])[:10]:
            dur = f"{run['duration_seconds']}s" if run.get("duration_seconds") is not None else "-"
            effort = f"/{run['requested_effort']}" if run.get("requested_effort") else ""
            think = f" think={run['tokens_reasoning']}" if run.get("tokens_reasoning") is not None else ""
            lines.append(
                f"- {run['run_id']} | {run['teammate']} ({run['model']}{effort}) | {run['status']} "
                f"| mode={run.get('session_mode') or '-'} | {dur} | tok={run.get('tokens_total') or 0}{think}"
                + (f" | err={run['error']}" if run.get("error") else "")
            )
        return _ok("\n".join(lines), res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_dispatch",
    title="Dispatch Turn to Running Hermes Gateway",
    description=(
        "Send a prompt to the running local Hermes Gateway over its canonical loopback WebSocket "
        "(zero secrets, OS-ACL ticket, preserves Desktop/Mobile sync and in-process hermes-teammates ownership). "
        "Never uses --yolo or auto-approves proposals; enforces per-session busy guard and idempotency_key deduplication."
    ),
    meta=SHARED_TOOL_META,
)
async def hermes_dispatch(
    prompt: str,
    profile: str = "default",
    session_id: str = "",
    title: str = "",
    workdir: str = "",
    idempotency_key: str = "",
    wait_seconds: int = 0,
) -> CallToolResult:
    try:
        res = await hermes_gateway_ws.dispatch_job(
            prompt=prompt,
            profile=profile or "default",
            session_id=session_id or None,
            title=title or None,
            workdir=workdir or None,
            idempotency_key=idempotency_key or None,
            wait_seconds=wait_seconds,
        )
        replay = " [replayed]" if res.get("replayed") else ""
        lines = [
            f"Job {res['job_id']}{replay} | profile='{res['profile']}' | session={res['session_id']} | status={res['status']}"
        ]
        if res.get("pending_prompt"):
            pp = res["pending_prompt"]
            lines.append(
                f"AWAITING INPUT ({pp.get('kind')}): {pp.get('question') or pp.get('command') or pp.get('description') or ''}"
            )
            if pp.get("choices"):
                lines.append(f"Choices: {pp['choices']}")
        elif res.get("output_tail"):
            lines.append("")
            lines.append(res["output_tail"][:2000])
        return _ok("\n".join(lines), res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_job_status",
    title="Check Hermes Gateway Job Status",
    description=(
        "Poll or wait (0..60s) on a dispatched Hermes job. Surfaces running, awaiting_input "
        "(clarify or approval prompt requiring explicit user response via hermes_reply), "
        "completed, failed, or cancelled status plus bounded output tail and usage receipts."
    ),
    meta=SHARED_TOOL_META,
)
async def hermes_job_status(
    job_id: str,
    wait_seconds: int = 0,
    tail_chars: int = 4000,
) -> CallToolResult:
    try:
        res = await hermes_gateway_ws.get_job_status(
            job_id=job_id,
            wait_seconds=wait_seconds,
            tail_chars=tail_chars,
        )
        lines = [
            f"Job {res['job_id']} | profile='{res['profile']}' | session={res['session_id']} | status={res['status']} | turns={res['turn_count']}"
        ]
        if res.get("pending_prompt"):
            pp = res["pending_prompt"]
            lines.append(
                f"AWAITING INPUT ({pp.get('kind')}, prompt_id={pp.get('prompt_id')}): "
                f"{pp.get('question') or pp.get('command') or pp.get('description') or ''}"
            )
            if pp.get("choices"):
                lines.append(f"Choices: {pp['choices']}")
        if res.get("error"):
            lines.append(f"Error: {res['error']}")
        if res.get("output_tail"):
            lines.append("")
            lines.append(res["output_tail"])
        return _ok("\n".join(lines), res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_reply",
    title="Reply or Relay Approval to Hermes Job",
    description=(
        "Relay an explicit user approval, clarify answer, or follow-up turn to an existing Hermes job's session. "
        "Never auto-approves; validates approval choices against the pending prompt's allowed choices."
    ),
    meta=SHARED_TOOL_META,
)
async def hermes_reply(
    job_id: str,
    message: str,
    wait_seconds: int = 0,
) -> CallToolResult:
    try:
        res = await hermes_gateway_ws.reply_to_job(
            job_id=job_id,
            message=message,
            wait_seconds=wait_seconds,
        )
        lines = [
            f"Job {res['job_id']} ({res.get('reply_mode')}) | session={res['session_id']} | status={res['status']}"
        ]
        if res.get("pending_prompt"):
            pp = res["pending_prompt"]
            lines.append(
                f"AWAITING INPUT ({pp.get('kind')}): {pp.get('question') or pp.get('command') or pp.get('description') or ''}"
            )
        elif res.get("output_tail"):
            lines.append("")
            lines.append(res["output_tail"][:2000])
        return _ok("\n".join(lines), res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_job_cancel",
    title="Cancel Active Hermes Job Turn",
    description=(
        "Cancel or interrupt an active Hermes job turn cleanly via gateway RPC without killing the Hermes gateway PID."
    ),
    meta=SHARED_TOOL_META,
)
async def hermes_job_cancel(job_id: str, reason: str = "") -> CallToolResult:
    try:
        res = await hermes_gateway_ws.cancel_job(job_id=job_id, reason=reason)
        suffix = " (already terminal)" if res.get("already_terminal") else f" via {res.get('cancel_method')}"
        return _ok(
            f"Job {res['job_id']} | session={res['session_id']} | status={res['status']}{suffix}",
            res,
        )
    except Exception as exc:
        return _err(str(exc))


if __name__ == "__main__":
    mcp.run(transport="stdio")
