"""Read-only token efficiency & telemetry aggregator for Hermes Agent.

Unifies three local stores (strictly `?mode=ro`, zero secrets, zero external calls):
1. `<profile>/state.db` (`sessions`, `session_model_usage`, `messages`) — ccusage-style
   daily/model/session rollups, cache hit rate, uncached input/call, paid-aux vs. local
   offload split, tool/skill hotspots, and leak counters (stale internal notifications,
   ad-hoc verification loops).
2. `<profile>/plugin-data/hermes-teammates/data.db` (optional) — per-role specialist
   token usage, average tokens/run, and failed-run waste percentage.
3. ProviderRouter `latest-snapshot.json` (optional) — weekly/5h subscription burn pace
   against a 7-day sustainable budget (14.3%/day).
"""

from __future__ import annotations

import json
import math
import pathlib
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from typing import Any

import hermes_core
import hermes_runtime

_AUX_TASKS = frozenset({"compression", "approval", "background_review", "prompt_suggestion", "title_generation"})
_LOCAL_PROVIDER_HINTS = ("local", "ollama", "llama", "vllm", "lmstudio")
_LOCAL_MODEL_HINTS = ("local-", "llama-swap/", "ollama/", "lmstudio/", "vllm/", "127.0.0.1", "localhost")
_WEEK_SECONDS = 7 * 86400.0
_SUSTAINABLE_DAILY_PCT = 100.0 / 7.0  # ~14.29%/day


def _connect_ro(path: pathlib.Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def _iso_utc(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError, TypeError):
        return None


def _local_day(ts: float | int | None) -> str:
    if ts is None:
        return "unknown"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError, TypeError):
        return "unknown"


def _is_local_target(provider: str | None, model: str | None, base_url: str | None = None) -> bool:
    p = (provider or "").strip().lower()
    m = (model or "").strip().lower()
    u = (base_url or "").strip().lower()
    if any(h in u for h in ("127.0.0.1", "localhost", "::1")):
        return True
    if any(h in p for h in _LOCAL_PROVIDER_HINTS):
        return True
    if any(h in m for h in _LOCAL_MODEL_HINTS):
        return True
    return False


def _cache_hit_pct(inp: int, cache_read: int) -> float:
    denom = inp + cache_read
    return round(100.0 * cache_read / denom, 1) if denom > 0 else 0.0


def _ratio_per(num: int, den: int) -> float:
    return round(num / den, 1) if den > 0 else 0.0


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.OperationalError:
        return set()


def _parse_ts(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str) and val.strip():
        try:
            dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def _tool_kb(byte_count: int) -> float:
    """Match SQLite ROUND(..., 1) for nonnegative byte totals, including half ties."""
    return ((byte_count * 10 + 512) // 1024) / 10.0


def _analyze_state_db(
    state_db: pathlib.Path,
    cutoff_ts: float,
    session_limit: int,
) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "available": False,
        "sessions_active": 0,
        "sessions_new": 0,
        "sessions_spanning": 0,
        "kpis": {
            "api_calls": 0,
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
            "total_tokens": 0,
            "cache_hit_pct": 0.0,
            "uncached_input_per_call": 0.0,
            "new_sessions_uncached_per_call": 0.0,
            "new_sessions_cache_hit_pct": 0.0,
            "paid_aux_overhead_pct": 0.0,
            "paid_aux_non_compression_calls": 0,
            "local_offload_calls": 0,
            "local_offload_tokens": 0,
        },
        "leaks": {
            "internal_notifications": 0,
            "verify_stop_hits": 0,
            "skill_view_calls": 0,
            "skill_view_kb": 0.0,
            "sessions_needing_rollover": 0,
        },
        "daily": [],
        "by_model_task": [],
        "sessions": [],
        "top_tools": [],
        "top_skills": [],
    }
    if not state_db.is_file():
        return empty

    with closing(_connect_ro(state_db)) as conn:
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "sessions" not in tables:
            return empty

        scols = _table_columns(conn, "sessions")
        mcols = _table_columns(conn, "messages") if "messages" in tables else set()
        ucols = _table_columns(conn, "session_model_usage") if "session_model_usage" in tables else set()

        sel_last = "COALESCE(last_activity_at, started_at)" if "last_activity_at" in scols else "started_at"
        sel_cw = "COALESCE(cache_write_tokens, 0)" if "cache_write_tokens" in scols else "0"
        sel_reas = "COALESCE(reasoning_tokens, 0)" if "reasoning_tokens" in scols else "0"
        sel_calls = "COALESCE(api_call_count, 0)" if "api_call_count" in scols else "0"
        sel_arch = "COALESCE(archived, 0)" if "archived" in scols else "0"
        sel_proj = "project_id" if "project_id" in scols else "NULL"
        sel_prov = "billing_provider" if "billing_provider" in scols else "NULL"
        sel_burl = "billing_base_url" if "billing_base_url" in scols else "NULL"

        sess_rows = conn.execute(
            f"""
            SELECT id, title, source, model, {sel_prov} AS billing_provider, {sel_burl} AS billing_base_url,
                   {sel_proj} AS project_id, started_at, {sel_last} AS last_ts, ended_at, {sel_arch} AS archived,
                   COALESCE(input_tokens, 0) AS input_tokens,
                   COALESCE(output_tokens, 0) AS output_tokens,
                   COALESCE(cache_read_tokens, 0) AS cache_read_tokens,
                   {sel_cw} AS cache_write_tokens,
                   {sel_reas} AS reasoning_tokens,
                   {sel_calls} AS api_call_count
            FROM sessions
            WHERE {sel_last} >= ?
            ORDER BY {sel_last} DESC
            """,
            (cutoff_ts,),
        ).fetchall()

        sessions_by_id = {r["id"]: dict(r) for r in sess_rows}
        sids = list(sessions_by_id.keys())
        sessions_new = sum(1 for s in sessions_by_id.values() if (s["started_at"] or 0) >= cutoff_ts)
        sessions_spanning = len(sids) - sessions_new

        # Per-session active message & KB counts (respecting active=1 & compacted=0)
        active_stats: dict[str, tuple[int, float]] = {}
        rollover_count = 0
        if "messages" in tables and sids:
            live_cond = (
                "COALESCE(active, 1) = 1 AND COALESCE(compacted, 0) = 0"
                if "active" in mcols and "compacted" in mcols
                else ("COALESCE(compacted, 0) = 0" if "compacted" in mcols else "1=1")
            )
            ph = ",".join("?" for _ in sids)
            for mr in conn.execute(
                f"""
                SELECT session_id,
                       COUNT(*) AS active_messages,
                       COALESCE(SUM(length(CAST(COALESCE(content, '') AS BLOB))), 0) / 1024.0 AS active_kb
                FROM messages
                WHERE session_id IN ({ph}) AND {live_cond}
                GROUP BY session_id
                """,
                sids,
            ).fetchall():
                active_stats[mr["session_id"]] = (int(mr["active_messages"]), round(float(mr["active_kb"]), 1))
            for sid, s in sessions_by_id.items():
                if not s["archived"] and s["ended_at"] is None:
                    am, akb = active_stats.get(sid, (0, 0.0))
                    if am >= 100 or akb >= 250.0:
                        rollover_count += 1

        # Build usage rows from session_model_usage (preferred) or fallback to sessions table
        usage_rows: list[dict[str, Any]] = []
        if ucols and sids:
            ph = ",".join("?" for _ in sids)
            u_burl = "billing_base_url" if "billing_base_url" in ucols else "NULL"
            u_cw = "COALESCE(cache_write_tokens, 0)" if "cache_write_tokens" in ucols else "0"
            u_reas = "COALESCE(reasoning_tokens, 0)" if "reasoning_tokens" in ucols else "0"
            u_last = "COALESCE(last_seen, first_seen)" if "last_seen" in ucols else "NULL"
            seen_filter = f"AND ({u_last} IS NULL OR {u_last} >= ?)" if "last_seen" in ucols else ""
            u_params: list[Any] = list(sids)
            if "last_seen" in ucols:
                u_params.append(cutoff_ts)
            for r in conn.execute(
                f"""
                SELECT session_id, model, billing_provider, {u_burl} AS billing_base_url,
                       COALESCE(NULLIF(task, ''), 'main') AS task,
                       COALESCE(api_call_count, 0) AS api_call_count,
                       COALESCE(input_tokens, 0) AS input_tokens,
                       COALESCE(output_tokens, 0) AS output_tokens,
                       COALESCE(cache_read_tokens, 0) AS cache_read_tokens,
                       {u_cw} AS cache_write_tokens,
                       {u_reas} AS reasoning_tokens,
                       {u_last} AS seen_ts
                FROM session_model_usage
                WHERE session_id IN ({ph}) {seen_filter}
                """,
                u_params,
            ).fetchall():
                usage_rows.append(dict(r))

        if not usage_rows and sids:
            for sid, s in sessions_by_id.items():
                usage_rows.append(
                    {
                        "session_id": sid,
                        "model": s.get("model") or "unknown",
                        "billing_provider": s.get("billing_provider") or "",
                        "billing_base_url": s.get("billing_base_url") or "",
                        "task": "main",
                        "api_call_count": int(s.get("api_call_count") or 0),
                        "input_tokens": int(s.get("input_tokens") or 0),
                        "output_tokens": int(s.get("output_tokens") or 0),
                        "cache_read_tokens": int(s.get("cache_read_tokens") or 0),
                        "cache_write_tokens": int(s.get("cache_write_tokens") or 0),
                        "reasoning_tokens": int(s.get("reasoning_tokens") or 0),
                        "seen_ts": s.get("last_ts"),
                    }
                )

        # Aggregate KPIs, daily rollups, model/task split, and per-session totals
        tot_calls = tot_in = tot_cr = tot_cw = tot_out = tot_reas = 0
        new_main_calls = new_main_in = new_main_cr = 0
        paid_main_billable = paid_aux_billable = 0
        paid_aux_non_comp_calls = 0
        local_calls = local_tokens = 0

        daily_agg: dict[str, dict[str, Any]] = {}
        mt_agg: dict[tuple[str, str, str, bool], dict[str, Any]] = {}
        sess_usage_calls: dict[str, int] = defaultdict(int)

        for u in usage_rows:
            sid = u["session_id"]
            s = sessions_by_id.get(sid, {})
            prov = (u.get("billing_provider") or "").strip() or "unknown"
            model = (u.get("model") or "unknown").strip()
            task = (u.get("task") or "main").strip()
            is_local = _is_local_target(prov, model, u.get("billing_base_url"))
            calls = int(u["api_call_count"] or 0)
            inp = int(u["input_tokens"] or 0)
            cr = int(u["cache_read_tokens"] or 0)
            cw = int(u["cache_write_tokens"] or 0)
            outp = int(u["output_tokens"] or 0)
            reas = int(u["reasoning_tokens"] or 0)
            total_t = inp + cr + cw + outp

            tot_calls += calls
            tot_in += inp
            tot_cr += cr
            tot_cw += cw
            tot_out += outp
            tot_reas += reas
            sess_usage_calls[sid] += calls

            if is_local:
                local_calls += calls
                local_tokens += total_t
            else:
                if task in _AUX_TASKS:
                    paid_aux_billable += inp + outp
                    if task != "compression":
                        paid_aux_non_comp_calls += calls
                else:
                    paid_main_billable += inp + outp
                    if (s.get("started_at") or 0) >= cutoff_ts:
                        new_main_calls += calls
                        new_main_in += inp
                        new_main_cr += cr

            day = _local_day(u.get("seen_ts") or s.get("last_ts") or s.get("started_at"))
            d_entry = daily_agg.setdefault(
                day,
                {
                    "date": day,
                    "_sids": set(),
                    "calls": 0,
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                },
            )
            d_entry["_sids"].add(sid)
            d_entry["calls"] += calls
            d_entry["input_tokens"] += inp
            d_entry["cache_read_tokens"] += cr
            d_entry["cache_write_tokens"] += cw
            d_entry["output_tokens"] += outp
            d_entry["reasoning_tokens"] += reas

            mt_key = (prov, model, task, is_local)
            m_entry = mt_agg.setdefault(
                mt_key,
                {
                    "billing_provider": prov,
                    "model": model,
                    "task": task,
                    "is_local": is_local,
                    "_sids": set(),
                    "calls": 0,
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                },
            )
            m_entry["_sids"].add(sid)
            m_entry["calls"] += calls
            m_entry["input_tokens"] += inp
            m_entry["cache_read_tokens"] += cr
            m_entry["cache_write_tokens"] += cw
            m_entry["output_tokens"] += outp
            m_entry["reasoning_tokens"] += reas

        daily_list: list[dict[str, Any]] = []
        for day in sorted(daily_agg.keys(), reverse=True):
            d = daily_agg[day]
            s_cnt = len(d.pop("_sids"))
            d["sessions"] = s_cnt
            d["total_tokens"] = d["input_tokens"] + d["cache_read_tokens"] + d["cache_write_tokens"] + d["output_tokens"]
            d["cache_hit_pct"] = _cache_hit_pct(d["input_tokens"], d["cache_read_tokens"])
            d["uncached_input_per_call"] = _ratio_per(d["input_tokens"], d["calls"])
            daily_list.append(d)

        mt_list: list[dict[str, Any]] = []
        for m in mt_agg.values():
            m["sessions"] = len(m.pop("_sids"))
            m["total_tokens"] = m["input_tokens"] + m["cache_read_tokens"] + m["cache_write_tokens"] + m["output_tokens"]
            m["cache_hit_pct"] = _cache_hit_pct(m["input_tokens"], m["cache_read_tokens"])
            m["uncached_input_per_call"] = _ratio_per(m["input_tokens"], m["calls"])
            mt_list.append(m)
        mt_list.sort(key=lambda x: (x["is_local"], -x["input_tokens"], -x["calls"]))

        session_list: list[dict[str, Any]] = []
        for sid, s in sessions_by_id.items():
            inp = int(s["input_tokens"] or 0)
            cr = int(s["cache_read_tokens"] or 0)
            cw = int(s["cache_write_tokens"] or 0)
            outp = int(s["output_tokens"] or 0)
            calls = sess_usage_calls.get(sid) or int(s["api_call_count"] or 0)
            am, akb = active_stats.get(sid, (0, 0.0))
            session_list.append(
                {
                    "session_id": sid,
                    "title": hermes_core.redact_text(s.get("title") or "")[:96],
                    "source": s.get("source") or "",
                    "project_id": s.get("project_id"),
                    "model": s.get("model") or "",
                    "archived": bool(s.get("archived")),
                    "spans_before_window": (s.get("started_at") or 0) < cutoff_ts,
                    "started_at": _iso_utc(s.get("started_at")),
                    "last_activity_at": _iso_utc(s.get("last_ts")),
                    "calls": calls,
                    "input_tokens": inp,
                    "cache_read_tokens": cr,
                    "output_tokens": outp,
                    "total_tokens": inp + cr + cw + outp,
                    "cache_hit_pct": _cache_hit_pct(inp, cr),
                    "uncached_input_per_call": _ratio_per(inp, calls),
                    "active_messages": am,
                    "active_kb": akb,
                }
            )
        session_list.sort(key=lambda x: -(x["input_tokens"] + x["output_tokens"]))

        # Windowed message-level leak counters & tool/skill hotspots
        int_notifs = verify_hits = sv_calls = 0
        sv_bytes = 0
        top_tools: list[dict[str, Any]] = []
        top_skills: list[dict[str, Any]] = []
        if "messages" in tables and "timestamp" in mcols:
            has_dk = "display_kind" in mcols
            # Notification and verification counters retain their own deduplication rules.
            if has_dk:
                row_n = conn.execute(
                    """
                    SELECT COUNT(DISTINCT session_id || '|' || CAST(ROUND(timestamp) AS INT) || '|' || SUBSTR(COALESCE(content,''), 1, 64))
                    FROM messages
                    WHERE timestamp >= ? AND display_kind = 'internal_notification'
                    """,
                    (cutoff_ts,),
                ).fetchone()
                int_notifs = int(row_n[0] or 0)

        if {"timestamp", "session_id", "role", "tool_name", "content"} <= mcols:
            row_v = conn.execute(
                """
                SELECT COUNT(DISTINCT session_id || '|' || CAST(ROUND(timestamp) AS INT) || '|' || COALESCE(tool_name, ''))
                FROM messages
                WHERE timestamp >= ?
                  AND ((role = 'tool' AND content LIKE '%hermes-verify-%')
                       OR (role = 'assistant' AND (content LIKE '%Fresh ad-hoc verification%' OR content LIKE '%Ad-hoc verification passed%')))
                """,
                (cutoff_ts,),
            ).fetchone()
            verify_hits = int(row_v[0] or 0)

            # Scan all tool history once; active/compacted flags describe context, not calls.
            sel_id = "id" if "id" in mcols else "rowid"
            sel_call_id = "tool_call_id" if "tool_call_id" in mcols else "NULL"
            # Retain only identity, preference, byte count and parsed skill label, never payloads.
            winners: dict[tuple[Any, ...], tuple[bool, int, str, int, str | None]] = {}
            for tr in conn.execute(
                f"""
                SELECT {sel_id} AS message_id, session_id, timestamp, tool_name,
                       {sel_call_id} AS call_id,
                       substr(content, 1, 64) AS prefix,
                       length(CAST(COALESCE(content, '') AS BLOB)) AS byte_count,
                       CASE WHEN tool_name = 'skill_view' THEN content END AS skill_content
                FROM messages
                WHERE timestamp >= ? AND role = 'tool'
                """,
                (cutoff_ts,),
            ):
                timestamp = tr["timestamp"]
                if not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp):
                    continue
                call_id = tr["call_id"]
                if call_id is not None and call_id != "":
                    sig = (tr["session_id"], call_id)
                else:
                    # Legacy tool identity uses Python half-even, not SQL ROUND.
                    sig = (
                        tr["session_id"], int(round(timestamp)),
                        tr["tool_name"], tr["prefix"],
                    )
                prefix = tr["prefix"]
                pruned = isinstance(prefix, str) and prefix.startswith("[SKILL_PRUNED")
                message_id = tr["message_id"]
                previous = winners.get(sig)
                if previous is not None and (pruned, message_id) >= previous[:2]:
                    continue

                skill = None
                raw = tr["skill_content"]
                if isinstance(raw, str) and raw.startswith("{"):
                    try:
                        obj = json.loads(raw)
                    except (ValueError, RecursionError):
                        obj = None
                    if isinstance(obj, dict) and obj.get("name"):
                        sname = str(obj["name"])
                        sfile = str(obj.get("file") or "SKILL.md")
                        skill = f"{sname} ({sfile})" if sfile != "SKILL.md" else sname
                tool = tr["tool_name"] if tr["tool_name"] is not None else "<unknown>"
                winners[sig] = (pruned, message_id, tool, tr["byte_count"], skill)

            tool_agg: dict[str, list[int]] = {}
            skill_agg: dict[str, list[int]] = {}
            for _, _, tool, blen, skill in winners.values():
                entry = tool_agg.setdefault(tool, [0, 0])
                entry[0] += 1
                entry[1] += blen
                if tool == "skill_view":
                    sv_calls += 1
                    sv_bytes += blen
                if skill is None:
                    continue
                entry = skill_agg.setdefault(skill, [0, 0])
                entry[0] += 1
                entry[1] += blen

            for tool, (cnt, btot) in tool_agg.items():
                top_tools.append({"tool_name": tool, "calls": cnt, "total_kb": _tool_kb(btot)})
            top_tools.sort(key=lambda item: (-item["total_kb"], -item["calls"]))
            top_tools = top_tools[:10]
            for sname, (cnt, btot) in sorted(skill_agg.items(), key=lambda kv: (-kv[1][1], -kv[1][0]))[:10]:
                top_skills.append({"skill": sname, "calls": cnt, "total_kb": _tool_kb(btot)})

        paid_denom = paid_main_billable + paid_aux_billable
        paid_aux_pct = round(100.0 * paid_aux_billable / paid_denom, 1) if paid_denom > 0 else 0.0

        return {
            "available": True,
            "sessions_active": len(sids),
            "sessions_new": sessions_new,
            "sessions_spanning": sessions_spanning,
            "kpis": {
                "api_calls": tot_calls,
                "input_tokens": tot_in,
                "cache_read_tokens": tot_cr,
                "cache_write_tokens": tot_cw,
                "output_tokens": tot_out,
                "reasoning_tokens": tot_reas,
                "total_tokens": tot_in + tot_cr + tot_cw + tot_out,
                "cache_hit_pct": _cache_hit_pct(tot_in, tot_cr),
                "uncached_input_per_call": _ratio_per(tot_in, tot_calls),
                "new_sessions_uncached_per_call": _ratio_per(new_main_in, new_main_calls),
                "new_sessions_cache_hit_pct": _cache_hit_pct(new_main_in, new_main_cr),
                "paid_aux_overhead_pct": paid_aux_pct,
                "paid_aux_non_compression_calls": paid_aux_non_comp_calls,
                "local_offload_calls": local_calls,
                "local_offload_tokens": local_tokens,
            },
            "leaks": {
                "internal_notifications": int_notifs,
                "verify_stop_hits": verify_hits,
                "skill_view_calls": sv_calls,
                "skill_view_kb": _tool_kb(sv_bytes),
                "sessions_needing_rollover": rollover_count,
            },
            "daily": daily_list,
            "by_model_task": mt_list,
            "sessions": session_list[:session_limit],
            "top_tools": top_tools,
            "top_skills": top_skills,
        }


def _analyze_teammates_db(profile_dir: pathlib.Path, cutoff_ts: float) -> dict[str, Any]:
    db_path = profile_dir / "plugin-data" / "hermes-teammates" / "data.db"
    empty: dict[str, Any] = {
        "available": False,
        "runs_total": 0,
        "runs_succeeded": 0,
        "runs_failed": 0,
        "runs_cancelled": 0,
        "tokens_input": 0,
        "tokens_cache_read": 0,
        "tokens_output": 0,
        "tokens_reasoning": 0,
        "tokens_total": 0,
        "failed_tokens": 0,
        "waste_pct": 0.0,
        "by_role": [],
    }
    if not db_path.is_file():
        return empty

    with closing(_connect_ro(db_path)) as conn:
        cols = _table_columns(conn, "runs")
        if not cols:
            return empty
        sel = [
            "teammate",
            "provider",
            "model",
            "status",
            "created_at",
            "tokens_input" if "tokens_input" in cols else "0 AS tokens_input",
            "tokens_output" if "tokens_output" in cols else "0 AS tokens_output",
            "tokens_cache_read" if "tokens_cache_read" in cols else "0 AS tokens_cache_read",
            "tokens_reasoning" if "tokens_reasoning" in cols else "0 AS tokens_reasoning",
            "tokens_total" if "tokens_total" in cols else "0 AS tokens_total",
        ]
        rows = conn.execute(f"SELECT {', '.join(sel)} FROM runs ORDER BY created_at DESC LIMIT 2000").fetchall()

    tot_runs = ok_runs = fail_runs = canc_runs = 0
    t_in = t_cr = t_out = t_reas = t_all = t_fail = 0
    by_role: dict[tuple[str, str, str], dict[str, Any]] = {}

    for r in rows:
        ep = _parse_ts(r["created_at"])
        if ep is None or ep < cutoff_ts:
            continue
        tot_runs += 1
        st = str(r["status"] or "").lower()
        if st == "succeeded":
            ok_runs += 1
        elif st == "failed":
            fail_runs += 1
        elif st == "cancelled":
            canc_runs += 1

        ri = int(r["tokens_input"] or 0)
        rcr = int(r["tokens_cache_read"] or 0)
        ro = int(r["tokens_output"] or 0)
        rreas = int(r["tokens_reasoning"] or 0)
        rtot = int(r["tokens_total"] or (ri + rcr + ro) or 0)

        t_in += ri
        t_cr += rcr
        t_out += ro
        t_reas += rreas
        t_all += rtot
        is_waste = st in ("failed", "cancelled")
        if is_waste:
            t_fail += rtot

        key = (str(r["teammate"] or "unknown"), str(r["provider"] or "unknown"), str(r["model"] or "unknown"))
        entry = by_role.setdefault(
            key,
            {
                "teammate": key[0],
                "provider": key[1],
                "model": key[2],
                "total": 0,
                "succeeded": 0,
                "failed": 0,
                "tokens_total": 0,
                "tokens_reasoning": 0,
                "failed_tokens": 0,
            },
        )
        entry["total"] += 1
        if st == "succeeded":
            entry["succeeded"] += 1
        elif is_waste:
            entry["failed"] += 1
            entry["failed_tokens"] += rtot
        entry["tokens_total"] += rtot
        entry["tokens_reasoning"] += rreas

    role_list: list[dict[str, Any]] = []
    for entry in by_role.values():
        entry["avg_tokens_per_run"] = round(entry["tokens_total"] / entry["total"]) if entry["total"] else 0
        entry["waste_pct"] = round(100.0 * entry["failed_tokens"] / entry["tokens_total"], 1) if entry["tokens_total"] else 0.0
        role_list.append(entry)
    role_list.sort(key=lambda x: (-x["tokens_total"], -x["total"]))

    return {
        "available": True,
        "runs_total": tot_runs,
        "runs_succeeded": ok_runs,
        "runs_failed": fail_runs,
        "runs_cancelled": canc_runs,
        "tokens_input": t_in,
        "tokens_cache_read": t_cr,
        "tokens_output": t_out,
        "tokens_reasoning": t_reas,
        "tokens_total": t_all,
        "failed_tokens": t_fail,
        "waste_pct": round(100.0 * t_fail / t_all, 1) if t_all > 0 else 0.0,
        "by_role": role_list,
    }


def _compute_quota_pace(quotas: dict[str, Any]) -> dict[str, Any]:
    if not quotas or not quotas.get("available"):
        return {"available": False, "pools": []}

    pools: list[dict[str, Any]] = []
    for name, info in (quotas.get("paid") or {}).items():
        if not isinstance(info, dict):
            continue
        buckets = info.get("buckets") or {}
        if not buckets and info.get("status") not in ("cooldown",):
            continue
        pool_entry: dict[str, Any] = {
            "pool": name,
            "binding": info.get("binding"),
            "status": info.get("status"),
            "retry_in": info.get("retry_in"),
            "buckets": {},
        }
        weekly = buckets.get("weekly")
        for bname, bv in buckets.items():
            if not isinstance(bv, dict) or bv.get("remaining_pct") is None:
                continue
            rem = float(bv["remaining_pct"])
            used = round(max(0.0, min(100.0, 100.0 - rem)), 1)
            b_rec: dict[str, Any] = {
                "remaining_pct": round(rem, 1),
                "used_pct": used,
                "reset_in": bv.get("reset_in"),
                "reset_in_seconds": bv.get("reset_in_seconds"),
            }
            if bname == "weekly" and isinstance(bv.get("reset_in_seconds"), (int, float)):
                rem_s = max(0.0, min(_WEEK_SECONDS, float(bv["reset_in_seconds"])))
                elapsed_days = max(0.25, (_WEEK_SECONDS - rem_s) / 86400.0)
                burn_per_day = round(used / elapsed_days, 1)
                pace_ratio = round(burn_per_day / _SUSTAINABLE_DAILY_PCT, 2)
                if pace_ratio > 1.3:
                    pace_status = "hot"
                elif pace_ratio > 1.0:
                    pace_status = "warm"
                else:
                    pace_status = "on_track"
                b_rec.update(
                    {
                        "elapsed_days": round(elapsed_days, 2),
                        "burn_pct_per_day": burn_per_day,
                        "sustainable_pct_per_day": round(_SUSTAINABLE_DAILY_PCT, 1),
                        "pace_ratio": pace_ratio,
                        "pace_status": pace_status,
                    }
                )
            pool_entry["buckets"][bname] = b_rec
        if weekly and "weekly" in pool_entry["buckets"]:
            pool_entry["weekly_pace"] = pool_entry["buckets"]["weekly"].get("pace_status")
        pools.append(pool_entry)

    return {
        "available": True,
        "observed_utc": quotas.get("observed_utc"),
        "age_seconds": quotas.get("age_seconds"),
        "pools": pools,
        "llama_swap": quotas.get("llama_swap"),
        "bifrost_gateway": quotas.get("bifrost_gateway"),
    }


def _build_alerts(
    state: dict[str, Any],
    teammates: dict[str, Any],
    quota_pace: dict[str, Any],
) -> list[dict[str, str]]:
    alerts: list[dict[str, str]] = []
    kpis = state.get("kpis") or {}
    leaks = state.get("leaks") or {}

    new_ipc = kpis.get("new_sessions_uncached_per_call") or 0.0
    if new_ipc > 8000:
        alerts.append(
            {
                "severity": "warn",
                "code": "high_uncached_per_call",
                "message": f"New sessions average {new_ipc:,.0f} uncached input tokens/call (target < 6,000).",
            }
        )
    if (kpis.get("api_calls") or 0) >= 10 and (kpis.get("cache_hit_pct") or 0.0) < 85.0:
        alerts.append(
            {
                "severity": "warn",
                "code": "low_cache_hit",
                "message": f"Cache hit rate is {kpis['cache_hit_pct']}% (target >= 90%).",
            }
        )
    if (kpis.get("paid_aux_non_compression_calls") or 0) > 0:
        alerts.append(
            {
                "severity": "warn",
                "code": "paid_aux_calls",
                "message": f"{kpis['paid_aux_non_compression_calls']} non-compression auxiliary call(s) hit a paid provider.",
            }
        )
    if (leaks.get("internal_notifications") or 0) > 0:
        alerts.append(
            {
                "severity": "warn",
                "code": "stale_internal_notifications",
                "message": f"{leaks['internal_notifications']} internal_notification wake(s) fired in this window.",
            }
        )
    if (leaks.get("verify_stop_hits") or 0) > 0:
        alerts.append(
            {
                "severity": "warn",
                "code": "verify_stop_loops",
                "message": f"{leaks['verify_stop_hits']} ad-hoc verify-on-stop gate hit(s) detected.",
            }
        )
    if (leaks.get("sessions_needing_rollover") or 0) > 0:
        alerts.append(
            {
                "severity": "info",
                "code": "sessions_need_rollover",
                "message": f"{leaks['sessions_needing_rollover']} open session(s) exceed active rollover thresholds.",
            }
        )
    if teammates.get("available") and (teammates.get("waste_pct") or 0.0) > 15.0:
        alerts.append(
            {
                "severity": "warn",
                "code": "high_teammate_waste",
                "message": f"Failed/cancelled teammate runs account for {teammates['waste_pct']}% of teammate tokens.",
            }
        )
    for pool in quota_pace.get("pools") or []:
        wk = (pool.get("buckets") or {}).get("weekly") or {}
        if wk.get("pace_status") == "hot":
            alerts.append(
                {
                    "severity": "warn",
                    "code": "hot_weekly_quota_pace",
                    "message": (
                        f"{pool['pool']} weekly burn is {wk['burn_pct_per_day']}%/day "
                        f"({wk['pace_ratio']}x sustainable {wk['sustainable_pct_per_day']}%/day; "
                        f"{wk['remaining_pct']}% left, resets in {wk.get('reset_in') or '?'})."
                    ),
                }
            )
    return alerts


def get_efficiency_report(
    profile: str = "default",
    days: int = 7,
    *,
    session_limit: int = 15,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
    snapshot_path: pathlib.Path | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Compute a unified read-only token efficiency report for the active profile."""
    bounded_days = max(1, min(90, int(days)))
    bounded_limit = max(1, min(50, int(session_limit)))
    now = float(now_ts) if now_ts is not None else time.time()
    cutoff = now - bounded_days * 86400.0

    root_home = hermes_core.get_hermes_home(hermes_home, plugin_root)
    resolved_profile, profile_dir = hermes_core.resolve_profile(profile or "default", root_home, plugin_root)

    state = _analyze_state_db(profile_dir / "state.db", cutoff, bounded_limit)
    teammates = _analyze_teammates_db(profile_dir, cutoff)
    quotas_raw = hermes_runtime._inspect_quota_snapshot(snapshot_path)
    quota_pace = _compute_quota_pace(quotas_raw)
    alerts = _build_alerts(state, teammates, quota_pace)

    return {
        "ok": True,
        "profile": resolved_profile,
        "days": bounded_days,
        "generated_at": _iso_utc(now),
        "window_start": _iso_utc(cutoff),
        "state": state,
        "teammates": teammates,
        "quota_pace": quota_pace,
        "alerts": alerts,
    }


def _fmt_tok(n: int | float) -> str:
    v = float(n or 0)
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}k"
    return str(int(round(v)))


def format_efficiency_text(report: dict[str, Any]) -> str:
    """Format a compact ccusage/TokenTelemetry-inspired plain-text scorecard."""
    st = report.get("state") or {}
    kpis = st.get("kpis") or {}
    leaks = st.get("leaks") or {}
    tm = report.get("teammates") or {}
    qp = report.get("quota_pace") or {}

    lines = [
        f"Hermes Efficiency Report — profile '{report.get('profile')}' (last {report.get('days')}d)",
        (
            f"Main Store: {st.get('sessions_active', 0)} active session(s) "
            f"({st.get('sessions_new', 0)} new, {st.get('sessions_spanning', 0)} spanning) | "
            f"{kpis.get('api_calls', 0)} calls | in={_fmt_tok(kpis.get('input_tokens', 0))} "
            f"({kpis.get('uncached_input_per_call', 0):,.0f}/call) | "
            f"cr={_fmt_tok(kpis.get('cache_read_tokens', 0))} ({kpis.get('cache_hit_pct', 0)}%) | "
            f"out={_fmt_tok(kpis.get('output_tokens', 0))}"
        ),
    ]
    if st.get("sessions_new", 0) > 0:
        lines.append(
            f"New-in-Window Main: {kpis.get('new_sessions_uncached_per_call', 0):,.0f} uncached in/call | "
            f"cache hit={kpis.get('new_sessions_cache_hit_pct', 0)}% | "
            f"paid aux overhead={kpis.get('paid_aux_overhead_pct', 0)}% | "
            f"local offload={kpis.get('local_offload_calls', 0)} calls ({_fmt_tok(kpis.get('local_offload_tokens', 0))})"
        )
    else:
        lines.append(
            f"Aux & Offload: paid aux overhead={kpis.get('paid_aux_overhead_pct', 0)}% | "
            f"local offload={kpis.get('local_offload_calls', 0)} calls ({_fmt_tok(kpis.get('local_offload_tokens', 0))})"
        )

    lines.append(
        f"Leaks: internal_notifs={leaks.get('internal_notifications', 0)} | "
        f"verify_stop_hits={leaks.get('verify_stop_hits', 0)} | "
        f"skill_views={leaks.get('skill_view_calls', 0)} ({leaks.get('skill_view_kb', 0)} KB) | "
        f"rollover_needed={leaks.get('sessions_needing_rollover', 0)}"
    )

    if tm.get("available"):
        lines.append(
            f"Teammates: {tm.get('runs_total', 0)} runs ({tm.get('runs_succeeded', 0)} ok / "
            f"{tm.get('runs_failed', 0)} fail) | total={_fmt_tok(tm.get('tokens_total', 0))} | "
            f"waste={_fmt_tok(tm.get('failed_tokens', 0))} ({tm.get('waste_pct', 0)}%)"
        )

    if qp.get("available") and qp.get("pools"):
        pparts: list[str] = []
        for p in qp["pools"]:
            wk = (p.get("buckets") or {}).get("weekly")
            if wk:
                pparts.append(
                    f"{p['pool']}: {wk['remaining_pct']}% left "
                    f"({wk.get('burn_pct_per_day', '?')}%/d [{wk.get('pace_status', '?')}], rst {wk.get('reset_in') or '?'})"
                )
        if pparts:
            lines.append("Quota Pace: " + " | ".join(pparts))

    daily = st.get("daily") or []
    if daily:
        lines.append("")
        lines.append("Daily Rollup (date | sess | calls | uncached in | cache read | output | hit% | in/call):")
        for d in daily[:7]:
            lines.append(
                f"  {d['date']} | {d['sessions']:2d} | {d['calls']:4d} | {_fmt_tok(d['input_tokens']):>7s} | "
                f"{_fmt_tok(d['cache_read_tokens']):>8s} | {_fmt_tok(d['output_tokens']):>7s} | "
                f"{d['cache_hit_pct']:5.1f}% | {d['uncached_input_per_call']:7,.0f}"
            )

    alerts = report.get("alerts") or []
    if alerts:
        lines.append("")
        lines.append("Alerts:")
        for a in alerts:
            lines.append(f"  [{a['severity'].upper()}] {a['message']}")

    return "\n".join(lines)
