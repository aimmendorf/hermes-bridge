"""MCP server & MCP App host for Hermes Agent Desktop integration."""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import hermes_backup  # noqa: E402
import hermes_core  # noqa: E402
import hermes_gateway_ws  # noqa: E402
import hermes_runtime  # noqa: E402
import hermes_telemetry  # noqa: E402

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


def _format_pending_prompt_lines(pp: dict[str, Any]) -> list[str]:
    kind = pp.get("kind") or "prompt"
    akind = f"/{pp['approval_kind']}" if pp.get("approval_kind") else ""
    pid = f", prompt_id={pp['prompt_id']}" if pp.get("prompt_id") else ""
    rem = f", ~{int(round(pp['remaining_s']))}s left" if isinstance(pp.get("remaining_s"), (int, float)) else ""
    headline = pp.get("question") or pp.get("command") or pp.get("description") or ""
    lines = [f"AWAITING INPUT ({kind}{akind}{pid}{rem}): {headline}"]
    if pp.get("description") and pp.get("description") != headline:
        lines.append(f"Details: {pp['description']}")
    if pp.get("why"):
        lines.append(f"Why: {pp['why']}")
    if pp.get("effect"):
        lines.append(f"Effect: {pp['effect']}")
    if pp.get("runs_on"):
        lines.append(f"Runs on: {pp['runs_on']}")
    if pp.get("choices"):
        lines.append(f"Choices: {pp['choices']}")
    return lines


def _format_activity_lines(res: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    act = res.get("last_activity")
    if isinstance(act, dict):
        ev = act.get("event") or "active"
        tool = f" ({act['tool']})" if act.get("tool") else ""
        age = f" {act['age_seconds']}s ago" if act.get("age_seconds") is not None else ""
        detail = f" — {act['detail']}" if act.get("detail") else ""
        tcount = f", tools={act['tool_calls']}" if act.get("tool_calls") else ""
        lines.append(f"Activity: {ev}{tool}{age}{tcount}{detail}")
    tms = res.get("active_teammates")
    if isinstance(tms, list) and tms:
        parts = []
        for tm in tms[:5]:
            eff = f"/{tm['requested_effort']}" if tm.get("requested_effort") else ""
            dur = f" {tm['duration_seconds']}s" if tm.get("duration_seconds") is not None else ""
            task = f" card={tm['kanban_task']}" if tm.get("kanban_task") else ""
            parts.append(f"{tm['teammate']}({tm.get('model') or '?'}{eff}{dur}{task})")
        lines.append("Active teammates: " + ", ".join(parts))
    return lines


def _fmt_pct(val: Any) -> str:
    if isinstance(val, (int, float)):
        return f"{round(float(val), 1):g}%"
    return f"{val}%"


def _format_quota_lines(quotas: dict[str, Any]) -> list[str]:
    if not quotas or not quotas.get("available"):
        return []
    age = f"{quotas['age_seconds']}s" if quotas.get("age_seconds") is not None else "?"
    lines: list[str] = []
    qparts: list[str] = []
    for pname, pinfo in (quotas.get("paid") or {}).items():
        if not isinstance(pinfo, dict):
            continue
        binding = pinfo.get("binding")
        label = f"{pname}[{binding}]" if binding else pname
        buckets = pinfo.get("buckets") or {}
        bstrs: list[str] = []
        for bn, bv in buckets.items():
            if not isinstance(bv, dict) or bv.get("remaining_pct") is None:
                continue
            rem_s = f"{bn}={_fmt_pct(bv['remaining_pct'])} left"
            eff = bv.get("effective_pct")
            if eff is not None and round(float(eff), 1) != round(float(bv["remaining_pct"]), 1):
                rem_s += f" (eff {_fmt_pct(eff)})"
            if bv.get("reset_in"):
                rem_s += f" rst {bv['reset_in']}"
            bstrs.append(rem_s)
        if bstrs:
            qparts.append(f"{label}({', '.join(bstrs)})")
        elif pinfo.get("status") == "cooldown":
            until = pinfo.get("retry_in") or pinfo.get("retry_after_utc") or "cooldown"
            qparts.append(f"{label}[cooldown {until}]")
        elif pinfo.get("error"):
            qparts.append(f"{label}[error: {pinfo['error']}]")
        else:
            qparts.append(f"{label}[{pinfo.get('status') or 'unknown'}]")

    bf = quotas.get("bifrost_gateway") or {}
    if bf.get("status"):
        bf_bits = [f"bifrost={bf['status']}"]
        if bf.get("free_cloud_limit") is not None:
            win = f"/{bf['free_cloud_window']}" if bf.get("free_cloud_window") else ""
            bf_bits.append(f"free-cloud={bf['free_cloud_limit']}{win}")
        if bf.get("free_aliases"):
            bf_bits.append("aliases=" + ",".join(bf["free_aliases"][:6]))
        qparts.append(" ".join(bf_bits))

    ls = quotas.get("llama_swap") or {}
    if ls.get("status"):
        ls_status = str(ls["status"])
        ls_str = f"llama_swap={ls_status}" + ("/paused" if ls.get("paused") else "")
        detail = str(ls.get("detail") or "").strip()
        if detail and detail.lower() != ls_status.lower():
            if detail.lower().startswith(ls_status.lower()):
                ls_str = f"llama_swap={detail}" + (" [paused]" if ls.get("paused") else "")
            else:
                ls_str += f"({detail})"
        qparts.append(ls_str)

    if qparts:
        lines.append(f"Quotas ({age} ago): " + " | ".join(qparts))
    return lines


@mcp.resource(
    APP_URI,
    name="Hermes Agent GUI",
    title="Hermes Agent GUI",
    description="Interactive Hermes Agent memory, session recall, skills, boards, and live runtime dashboard.",
    mime_type="text/html;profile=mcp-app",
    meta={"ui": {"prefersBorder": False}},
)
def hermes_app_html() -> str:
    if not UI_HTML_PATH.is_file():
        return "<!doctype html><html><body><p>Hermes UI bundle missing.</p></body></html>"
    return UI_HTML_PATH.read_text(encoding="utf-8")


@mcp.resource(
    "hermes://context/soul",
    name="Hermes Active SOUL.md",
    title="Hermes Active Profile SOUL.md",
    description="Read-only SOUL.md persona and directives for the active Hermes profile.",
    mime_type="text/markdown",
)
def hermes_resource_soul() -> str:
    ctx = hermes_core.get_context()
    return (ctx.get("soul") or {}).get("content") or ""


@mcp.resource(
    "hermes://context/memory",
    name="Hermes Active MEMORY.md",
    title="Hermes Active Profile MEMORY.md",
    description="Read-only MEMORY.md durable facts and char budget for the active Hermes profile.",
    mime_type="text/markdown",
)
def hermes_resource_memory() -> str:
    ctx = hermes_core.get_context()
    mem = ctx.get("memory") or {}
    header = f"# MEMORY.md (profile={ctx.get('profile')}, {mem.get('char_count', 0)}/{mem.get('cap', 2200)} chars)\n\n"
    entries = mem.get("entries") or []
    return header + ("\n\n---\n\n".join(entries) if entries else "(No MEMORY.md entries)")


@mcp.resource(
    "hermes://context/user",
    name="Hermes Active USER.md",
    title="Hermes Active Profile USER.md",
    description="Read-only USER.md user preferences and char budget for the active Hermes profile.",
    mime_type="text/markdown",
)
def hermes_resource_user() -> str:
    ctx = hermes_core.get_context()
    usr = ctx.get("user") or {}
    header = f"# USER.md (profile={ctx.get('profile')}, {usr.get('char_count', 0)}/{usr.get('cap', 1375)} chars)\n\n"
    entries = usr.get("entries") or []
    return header + ("\n\n---\n\n".join(entries) if entries else "(No USER.md entries)")


@mcp.resource(
    "hermes://runtime/status",
    name="Hermes Runtime Status",
    title="Hermes Live Runtime Status (JSON)",
    description="Read-only JSON snapshot of Hermes Gateway health, teammates ledger, work/ hygiene, quotas, and bridge jobs.",
    mime_type="application/json",
)
def hermes_resource_runtime_status() -> str:
    try:
        ctx = hermes_core.get_context()
        if not ctx.get("initialized"):
            return json.dumps({"ok": True, "initialized": False}, indent=2)
        res = hermes_runtime.get_runtime_status(profile=ctx["profile"], limit=15)
        return json.dumps(res, ensure_ascii=False, indent=2)
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, indent=2)


@mcp.resource(
    "hermes://runtime/efficiency",
    name="Hermes Token Efficiency Report",
    title="Hermes 7-Day Token Efficiency Report (JSON)",
    description="Read-only 7-day JSON telemetry report uniting state.db usage, teammates waste, leak counters, and weekly quota pace.",
    mime_type="application/json",
)
def hermes_resource_efficiency() -> str:
    try:
        ctx = hermes_core.get_context()
        if not ctx.get("initialized"):
            return json.dumps({"ok": True, "initialized": False}, indent=2)
        res = hermes_telemetry.get_efficiency_report(profile=ctx["profile"], days=7)
        return json.dumps(res, ensure_ascii=False, indent=2)
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, indent=2)


@mcp.tool(
    name="hermes_dashboard",
    title="Hermes Agent Dashboard",
    description="Open or refresh the interactive 7-tab Hermes Agent GUI (memory, sessions, skills, boards, runtime, efficiency, backup).",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    meta=DASHBOARD_META,
)
def hermes_dashboard(tab: str = "", profile: str = "", query: str = "") -> CallToolResult:
    try:
        ctx = hermes_core.get_context(profile=profile or None)
        resolved = ctx["profile"]
        runtime: dict[str, Any] | None = None
        efficiency: dict[str, Any] | None = None
        if ctx.get("initialized"):
            sessions = hermes_core.search_sessions(query=query, profile=resolved, limit=25)
            skills = hermes_core.list_skills(profile=resolved)
            boards = hermes_core.inspect_boards(profile=resolved)
            if ctx.get("source_mode") == "live":
                try:
                    runtime = hermes_runtime.get_runtime_status(profile=resolved, limit=15)
                except Exception:
                    runtime = None
            if tab == "efficiency":
                try:
                    efficiency = hermes_telemetry.get_efficiency_report(profile=resolved, days=7)
                except Exception:
                    efficiency = None
        else:
            sessions = {"profile": resolved, "query": "", "mode": "recent", "sessions": []}
            skills = {"profile": resolved, "skills_dir": "", "total": 0, "skills": []}
            boards = {"profile": resolved, "boards": [], "kanban_tasks": [], "projects": [], "cron_jobs": []}

        default_tab = "memory" if ctx.get("initialized") else "backup"
        payload: dict[str, Any] = {
            "tab": tab or default_tab,
            "context": ctx,
            "sessions": sessions,
            "skills": skills,
            "boards": boards,
            "runtime": runtime,
            "efficiency": efficiency,
            "default_imported_home": str(hermes_core.DEFAULT_IMPORTED_HOME),
        }
        if ctx.get("initialized"):
            summary = (
                f"Hermes dashboard loaded for profile '{resolved}' ({ctx.get('source_mode', 'live')}): "
                f"MEMORY {ctx['memory']['char_count']}/{ctx['memory']['cap']} chars, "
                f"USER {ctx['user']['char_count']}/{ctx['user']['cap']} chars, "
                f"{len(sessions['sessions'])} sessions listed, "
                f"{skills['total']} skills, "
                f"{len(boards.get('boards') or [])} kanban board(s), "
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
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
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
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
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
    description="Update MEMORY.md (max 2200 chars), USER.md (max 1375 chars), or SOUL.md preserving § entry delimiters, lock files, backups, and AGENTS.md sync.",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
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
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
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
    description="Read active messages and metadata for a specific Hermes session ID from state.db. By default omits raw tool-call/result rows (include_tools=False) so conversation turns stay readable.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    meta=SHARED_TOOL_META,
)
def hermes_get_session(
    session_id: str,
    profile: str = "",
    limit: int = 40,
    include_tools: bool = False,
    max_chars: int = 8000,
) -> CallToolResult:
    try:
        res = hermes_core.get_session_messages(
            session_id=session_id,
            profile=profile or None,
            limit=limit,
            include_tools=include_tools,
        )
        s = res["session"]
        msgs = res["messages"]
        omitted_tools = res.get("omitted_tool_count", 0)
        tool_note = f" | omitted_tools={omitted_tools}" if not include_tools and omitted_tools else ""
        header = (
            f"Session {s['id']} ({s.get('title') or 'untitled'}) | "
            f"model={s.get('model')} | shown={len(msgs)}{tool_note}"
        )

        budget = max(500, min(32000, int(max_chars or 8000)))
        selected_rev: list[str] = []
        used = 0
        per_msg_cap = max(400, min(2400, budget // 2))
        for m in reversed(msgs):
            role_lbl = f"[{m['role']}" + (f":{m['tool_name']}" if m.get("tool_name") else "") + "]"
            body = (m.get("content") or "").strip()
            if len(body) > per_msg_cap:
                body = body[:per_msg_cap] + "..."
            entry = f"{role_lbl} {body}"
            cost = len(entry) + (2 if selected_rev else 0)
            if selected_rev and used + cost > budget:
                break
            if not selected_rev and len(entry) > budget:
                entry = entry[: max(100, budget - 3)] + "..."
            selected_rev.append(entry)
            used += len(entry) + 2

        omitted_earlier = len(msgs) - len(selected_rev)
        preview_parts: list[str] = []
        if omitted_earlier > 0:
            preview_parts.append(f"...({omitted_earlier} earlier message(s) omitted to fit max_chars={budget})...")
        preview_parts.extend(reversed(selected_rev))
        preview = "\n\n".join(preview_parts) if preview_parts else "(No matching messages)"
        return _ok(f"{header}\n\n{preview}", res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_list_skills",
    title="List Hermes Skills",
    description="List Hermes skills with custom/bundled classification and global/project mount scopes.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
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
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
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
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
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
    description="Read-only inspection of default and named Kanban boards (kanban/boards/*/kanban.db), projects.db, and cron/jobs.json. Optional board slug filter.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    meta=SHARED_TOOL_META,
)
def hermes_inspect_boards(profile: str = "", board: str = "") -> CallToolResult:
    try:
        res = hermes_core.inspect_boards(profile=profile or None, board=board)
        boards_list = res.get("boards") or []
        avail = res.get("available_boards") or []
        header = (
            f"Boards for profile '{res['profile']}': "
            f"{len(res['kanban_tasks'])} kanban task(s) across {len(boards_list)} board(s)"
            + (f" (filter='{board}', available={avail})" if board else (f" ({', '.join(avail)})" if avail else ""))
            + f", {len(res['projects'])} project(s), {len(res['cron_jobs'])} cron job(s)."
        )
        lines = [header]
        for b in boards_list:
            counts = ", ".join(f"{k}={v}" for k, v in sorted((b.get("status_counts") or {}).items())) or "empty"
            arch = " [archived]" if b.get("archived") else ""
            lines.append(f"\nBoard '{b['slug']}' ({b['name']}{arch}): {b['total_tasks']} tasks ({counts})")
            tasks = b.get("tasks") or []
            active = [t for t in tasks if str(t.get("status") or "").lower() not in ("done", "archived")]
            shown = active[:25] if active else tasks[:5]
            for t in shown:
                asgn = f" @{t['assignee']}" if t.get("assignee") else ""
                lines.append(f"  - [{t.get('status')}] {t.get('id')} | {t.get('title')}{asgn}")
            if active and len(active) > len(shown):
                lines.append(f"  ...(+{len(active) - len(shown)} more active task(s))")
        if res["projects"]:
            lines.append("\nProjects:")
            for p in res["projects"][:15]:
                path_s = f" ({p['primary_path']})" if p.get("primary_path") else ""
                lines.append(f"  - {p.get('slug')}: {p.get('name')}{path_s}")
        if res["cron_jobs"]:
            lines.append("\nCron Jobs:")
            for j in res["cron_jobs"][:15]:
                en = "enabled" if j.get("enabled") else "disabled"
                last = f" last={j['last_status']}" if j.get("last_status") else ""
                lines.append(f"  - {j.get('name') or j.get('id')} [{en}, {j.get('state') or 'idle'}] {j.get('schedule') or ''}{last}")
        return _ok("\n".join(lines), res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_inspect_backup",
    title="Inspect Hermes Backup Archive or Folder",
    description="Preview a Hermes backup (.zip, .tar.gz, or folder) before importing: shows detected profiles, file counts, sizes, and any filtered secrets.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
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
    description="Import a Hermes backup (.zip, .tar.gz, or folder) into a local store, strictly excluding secrets/credentials, and optionally activate it in Antigravity.",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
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
    description="Import a base64-encoded .zip or .tar.gz Hermes backup uploaded from the GUI (up to 25 MiB; use hermes_import_backup with a local path for larger state.db archives).",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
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
    description="Export a clean, secret-free portable .zip backup of selected Hermes profiles using WAL-safe SQLite backups, ready to import on another machine (e.g. macOS).",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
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
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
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
    description="Read-only status of the local Hermes Gateway (PID, version, served profiles via OS-ACL control pipe), hermes-teammates/data.db recent runs and per-role scorecard, work/ directory hygiene, optional ProviderRouter quota snapshot, and plugin-local bridge jobs.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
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
        router = tm.get("router") or {}
        if router.get("available"):
            roster = [f"Roster: {router.get('valid_count', 0)}/{router.get('role_count', 0)} valid"]
            invalid = router.get("invalid_teammates") or {}
            errors = router.get("global_config_errors") or []
            if invalid:
                roster.append("invalid: " + ", ".join(sorted(invalid)))
            if errors:
                roster.append("global errors: " + "; ".join(errors))
            lines.append(" ".join(" | ".join(roster).splitlines()))
        work = gw.get("active_work") or {}
        count = work.get("count")
        lines[0] += f" | active_turns={count if count is not None else '?'}"
        if count:
            turns = []
            for item in work.get("items", [])[:5]:
                kind = item.get("kind") or item.get("type") or "turn"
                if kind == "chat":
                    kind = "chat turn"
                session = next((item[k] for k in ("session", "session_key", "session_id", "id", "job_id") if k in item), "")
                details = []
                elapsed = item.get("elapsed_s", item.get("elapsed_seconds"))
                if elapsed is not None:
                    minutes, seconds = divmod(int(elapsed), 60)
                    details.append(f"{minutes}m{seconds:02d}s" if minutes else f"{seconds}s")
                if item.get("model"):
                    details.append(item["model"])
                suffix = f" ({', '.join(details)})" if details else ""
                turns.append(f"{kind} {session}".rstrip() + suffix)
            if count > len(turns):
                turns.append(f"+{count - len(turns)} more" if turns else str(count))
            lines.append("Active gateway turns: " + "; ".join(turns))
        leases = gw.get("active_leases") or {}
        if leases.get("count"):
            breakdown = ", ".join(f"{k}={v}" for k, v in sorted(leases["surfaces"].items()))
            lines.append(f"Active session leases: {leases['count']} ({breakdown})")
        lines.extend(_format_quota_lines(res.get("quotas") or {}))
        active_jobs = [
            j for j in (res.get("bridge_jobs") or []) if j.get("status") in ("queued", "running", "awaiting_input")
        ]
        if active_jobs:
            jparts = [f"{j['job_id']}({j['status']})" for j in active_jobs[:5]]
            lines.append("Active bridge jobs: " + ", ".join(jparts))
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
    name="hermes_session_hygiene",
    title="Inspect Session Hygiene",
    description="Rank unarchived sessions by active message KB (read-only, no message bodies). Either threshold flags rollover; ended sessions are optional.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    meta=SHARED_TOOL_META,
)
def hermes_session_hygiene(profile: str = "", min_active_messages: int = 100, min_active_kb: int = 250,
                           include_ended: bool = False, limit: int = 25) -> CallToolResult:
    try:
        res = hermes_core.session_hygiene(profile, min_active_messages, min_active_kb, include_ended, limit)
        lines = [f"{row['session_id']} ({row['status']}): {row['active_kb']:.2f} KB, "
                 f"{row['active_messages']} active messages, needs_rollover={row['needs_rollover']}"
                 for row in res['sessions']]
        return _ok("\n".join(lines) or "No matching sessions.", res)
    except Exception as exc:
        return _err(hermes_core.redact_text(str(exc)))


@mcp.tool(
    name="hermes_efficiency_report",
    title="Hermes Token Efficiency & Telemetry Report",
    description="Read-only unified token efficiency scorecard combining state.db daily/model/session rollups (uncached input/call, cache hit %, paid aux overhead, local offload, leak counters, tool/skill hotspots), hermes-teammates/data.db per-role waste, and ProviderRouter weekly subscription burn pace.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    meta=SHARED_TOOL_META,
)
def hermes_efficiency_report(
    days: int = 7,
    profile: str = "default",
    session_limit: int = 15,
) -> CallToolResult:
    try:
        res = hermes_telemetry.get_efficiency_report(
            profile=profile or "default",
            days=days,
            session_limit=session_limit,
        )
        return _ok(hermes_telemetry.format_efficiency_text(res), res)
    except Exception as exc:
        return _err(hermes_core.redact_text(str(exc)))


@mcp.tool(
    name="hermes_archive_session",
    title="Archive or Restore a Session",
    description="Soft-archive one exact session ID, or restore with archived=false. Uses canonical :9120/api/ws session.mutate (operation=archive), not standalone session.archive, bulk CLI or direct database writes.",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    meta=SHARED_TOOL_META,
)
async def hermes_archive_session(session_id: str, archived: bool = True, profile: str = "") -> CallToolResult:
    try:
        res = await hermes_gateway_ws.archive_session(session_id, archived, profile)
        return _ok(f"Session {session_id}: archived={res['archived']}", res)
    except Exception as exc:
        return _err(hermes_core.redact_text(str(exc)))


@mcp.tool(
    name="hermes_dispatch",
    title="Dispatch Turn to Running Hermes Gateway",
    description="Send a prompt to the running local Hermes Gateway over its canonical loopback WebSocket (zero secrets, OS-ACL ticket, preserves Desktop/Mobile sync and in-process hermes-teammates ownership). For new sessions, project_id (ID or slug) overrides automatic project selection by workdir. Never uses --yolo or auto-approves proposals; enforces per-session busy guard and idempotency_key deduplication.",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
    meta=SHARED_TOOL_META,
)
async def hermes_dispatch(
    prompt: str,
    profile: str = "default",
    session_id: str = "",
    title: str = "",
    workdir: str = "",
    project_id: str = "",
    idempotency_key: str = "",
    wait_seconds: int = 0,
    callback_conversation_id: str = "",
    ctx: Context | None = None,
) -> CallToolResult:
    try:
        res = await hermes_gateway_ws.dispatch_job(
            prompt=prompt,
            profile=profile or "default",
            session_id=session_id or None,
            title=title or None,
            workdir=workdir or None,
            project_id=project_id,
            idempotency_key=idempotency_key or None,
            wait_seconds=wait_seconds,
            callback_conversation_id=callback_conversation_id or None,
            progress_callback=(ctx.report_progress if ctx is not None else None),
        )
        replay = " [replayed]" if res.get("replayed") else ""
        lines = [
            f"Job {res['job_id']}{replay} | profile='{res['profile']}' | session={res['session_id']} | status={res['status']}"
        ]
        if res.get("pending_prompt"):
            lines.extend(_format_pending_prompt_lines(res["pending_prompt"]))
        else:
            lines.extend(_format_activity_lines(res))
            if res.get("output_tail"):
                lines.append("")
                lines.append(res["output_tail"][:2000])
        return _ok("\n".join(lines), res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_job_status",
    title="Check Hermes Gateway Job Status",
    description="Poll or wait (0..60s) on a dispatched Hermes job. Surfaces running (with live tool activity and active teammates), awaiting_input (clarify or approval prompt requiring explicit user response via hermes_reply), completed, failed, or cancelled status plus bounded output tail and usage receipts.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    meta=SHARED_TOOL_META,
)
async def hermes_job_status(
    job_id: str,
    wait_seconds: int = 0,
    tail_chars: int = 4000,
    ctx: Context | None = None,
) -> CallToolResult:
    try:
        res = await hermes_gateway_ws.get_job_status(
            job_id=job_id,
            wait_seconds=wait_seconds,
            tail_chars=tail_chars,
            progress_callback=(ctx.report_progress if ctx is not None else None),
        )
        lines = [
            f"Job {res['job_id']} | profile='{res['profile']}' | session={res['session_id']} | status={res['status']} | turns={res['turn_count']}"
        ]
        if res.get("pending_prompt"):
            lines.extend(_format_pending_prompt_lines(res["pending_prompt"]))
        lines.extend(_format_activity_lines(res))
        if res.get("error"):
            lines.append(f"Error: {res['error']}")
        if res.get("output_tail"):
            lines.append("")
            lines.append(res["output_tail"])
        return _ok("\n".join(lines), res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_wait_job",
    title="Wait in Background for Hermes Job Settlement",
    description="Wait asynchronously in the background (up to 3600s, default 1800s) over the live Hermes Gateway WebSocket until a dispatched Hermes job reaches a terminal state (completed/failed/cancelled) or pauses at awaiting_input (clarify/approval prompt). Configured with background='always' in Antigravity so your chat stays responsive and wakes automatically the instant Hermes finishes or needs input — no polling loops or schedule timers required.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    meta=SHARED_TOOL_META,
)
async def hermes_wait_job(
    job_id: str,
    max_wait_seconds: int = 1800,
    tail_chars: int = 4000,
    ctx: Context | None = None,
) -> CallToolResult:
    try:
        res = await hermes_gateway_ws.wait_for_job(
            job_id=job_id,
            max_wait_seconds=max_wait_seconds,
            tail_chars=tail_chars,
            progress_callback=(ctx.report_progress if ctx is not None else None),
        )
        waited = f" | waited={res['waited_seconds']}s" if res.get("waited_seconds") is not None else ""
        reconn = f" | reconnects={res['reconnects']}" if res.get("reconnects") else ""
        timed = " [timed_out]" if res.get("timed_out") else ""
        lines = [
            f"Job {res['job_id']}{timed} | profile='{res['profile']}' | session={res['session_id']} "
            f"| status={res['status']} | turns={res['turn_count']}{waited}{reconn}"
        ]
        if res.get("pending_prompt"):
            lines.extend(_format_pending_prompt_lines(res["pending_prompt"]))
        lines.extend(_format_activity_lines(res))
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
    description="Relay an explicit user approval, clarify answer, or follow-up turn to an existing Hermes job's session. Never auto-approves; validates approval choices against the pending prompt's allowed choices.",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
    meta=SHARED_TOOL_META,
)
async def hermes_reply(
    job_id: str,
    message: str,
    wait_seconds: int = 0,
    callback_conversation_id: str = "",
    ctx: Context | None = None,
) -> CallToolResult:
    try:
        res = await hermes_gateway_ws.reply_to_job(
            job_id=job_id,
            message=message,
            wait_seconds=wait_seconds,
            callback_conversation_id=callback_conversation_id or None,
            progress_callback=(ctx.report_progress if ctx is not None else None),
        )
        lines = [
            f"Job {res['job_id']} ({res.get('reply_mode')}) | session={res['session_id']} | status={res['status']}"
        ]
        if res.get("pending_prompt"):
            lines.extend(_format_pending_prompt_lines(res["pending_prompt"]))
        else:
            lines.extend(_format_activity_lines(res))
            if res.get("output_tail"):
                lines.append("")
                lines.append(res["output_tail"][:2000])
        return _ok("\n".join(lines), res)
    except Exception as exc:
        return _err(str(exc))


@mcp.tool(
    name="hermes_job_cancel",
    title="Cancel Active Hermes Job Turn",
    description="Cancel or interrupt an active Hermes job turn cleanly via gateway RPC without killing the Hermes gateway PID.",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False),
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
