"""Unit tests for hermes_telemetry token efficiency & telemetry reporting."""

from __future__ import annotations

import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))
sys.path.insert(0, str(PLUGIN_ROOT / "server"))

import hermes_telemetry  # noqa: E402
import hermes_web  # noqa: E402


class TestEfficiencyTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.home = self.tmp / "hermes"
        (self.home / "memories").mkdir(parents=True)
        (self.home / "SOUL.md").write_text("# Test\n", encoding="utf-8")
        (self.home / "memories" / "MEMORY.md").write_text("Entry 1", encoding="utf-8")
        (self.home / "memories" / "USER.md").write_text("Pref 1", encoding="utf-8")
        self.now = datetime(2026, 12, 26, 15, 0, 0, tzinfo=timezone.utc).timestamp()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_tool_replay_accounting(self) -> None:
        self._seed_state_db()
        path = self.home / "state.db"
        payload = json.dumps({"name": "demo", "content": "é" * 512}, ensure_ascii=False)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM messages")
            db.execute("ALTER TABLE messages ADD COLUMN tool_call_id TEXT")
            db.executemany(
                "INSERT INTO messages(session_id, role, content, tool_name, timestamp, active, compacted, tool_call_id) "
                "VALUES (?, 'tool', ?, ?, ?, ?, ?, ?)",
                [
                    ("s_new", payload, "skill_view", self.now, 0, 1, "a"),
                    ("s_new", "[SKILL_PRUNED: demo]", "skill_view", self.now + 2, 1, 0, "a"),
                    ("s_new", payload, "skill_view", self.now, 1, 0, "b"),
                    ("s_new", payload, "skill_view", self.now + 3, 1, 0, "b"),
                    ("s_span", "[SKILL_PRUNED: demo]", "skill_view", self.now, 1, 0, "a"),
                    ("s_span", payload, "skill_view", self.now, 1, 0, "a"),
                    ("s_new", "x" * 1024, "read_file", self.now, 0, 1, "c"),
                    ("s_new", "y" * 512, "read_file", self.now, 1, 0, ""),
                    ("s_new", "y" * 128, "read_file", self.now + 0.1, 1, 0, None),
                    ("s_new", "old", "other", self.now - 1, 1, 0, "d"),
                ],
            )
        result = hermes_telemetry._analyze_state_db(path, self.now, 10)
        kb = round(3 * len(payload.encode()) / 1024, 1)
        self.assertEqual(result["top_tools"], [
            {"tool_name": "skill_view", "calls": 3, "total_kb": kb},
            {"tool_name": "read_file", "calls": 2, "total_kb": 1.5},
        ])
        self.assertEqual(result["leaks"]["skill_view_calls"], 3)
        self.assertEqual(result["leaks"]["skill_view_kb"], kb)
        self.assertEqual(result["top_skills"], [{"skill": "demo", "calls": 3, "total_kb": kb}])

    def test_skill_totals_include_unnamed_results(self) -> None:
        self._seed_state_db()
        path = self.home / "state.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM messages")
            db.executemany(
                "INSERT INTO messages(session_id, role, content, tool_name, timestamp) "
                "VALUES ('s_new', 'tool', ?, 'skill_view', ?)",
                [(raw.ljust(256), self.now) for raw in (
                    '{"name":"demo","file":"notes.md"}', '{"error":"failed"}',
                    '[SKILL_PRUNED: demo]', 'not JSON', '{',
                )],
            )
        result = hermes_telemetry._analyze_state_db(path, self.now, 10)
        self.assertEqual(result["top_tools"], [{"tool_name": "skill_view", "calls": 5, "total_kb": 1.3}])
        self.assertEqual(result["leaks"]["skill_view_calls"], 5)
        self.assertEqual(result["leaks"]["skill_view_kb"], 1.3)
        self.assertEqual(result["top_skills"], [{"skill": "demo (notes.md)", "calls": 1, "total_kb": 0.3}])

    def test_legacy_tool_replay_accounting(self) -> None:
        self._seed_state_db()
        path = self.home / "state.db"
        payload = json.dumps({"name": "legacy", "content": "a" * 1024})
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DROP TABLE messages")
            db.execute("CREATE TABLE messages(session_id TEXT, role TEXT, tool_name TEXT, timestamp REAL, content TEXT)")
            db.executemany("INSERT INTO messages VALUES ('s_new', 'tool', 'skill_view', ?, ?)", [
                (self.now, payload), (self.now + 0.1, payload), (self.now, payload.replace('aaa', 'bbb')),
                ("bad", payload), (None, payload), (float("inf"), payload),
            ])
        result = hermes_telemetry._analyze_state_db(path, self.now, 10)
        kb = round(2 * len(payload.encode()) / 1024, 1)
        self.assertEqual(result["top_tools"], [{"tool_name": "skill_view", "calls": 2, "total_kb": kb}])
        self.assertEqual(result["leaks"]["skill_view_calls"], 2)
        self.assertEqual(result["leaks"]["skill_view_kb"], kb)
        self.assertEqual(result["top_skills"], [{"skill": "legacy", "calls": 2, "total_kb": kb}])

    def _seed_state_db(self) -> None:
        db = sqlite3.connect(self.home / "state.db")
        with db:
            db.executescript(
                """
                CREATE TABLE sessions(
                    id TEXT PRIMARY KEY, title TEXT, source TEXT, model TEXT,
                    billing_provider TEXT, billing_base_url TEXT, project_id TEXT,
                    started_at REAL, last_activity_at REAL, ended_at REAL, archived INTEGER,
                    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
                    cache_write_tokens INTEGER, reasoning_tokens INTEGER, api_call_count INTEGER
                );
                CREATE TABLE session_model_usage(
                    session_id TEXT, model TEXT, billing_provider TEXT, billing_base_url TEXT,
                    task TEXT, api_call_count INTEGER, input_tokens INTEGER, output_tokens INTEGER,
                    cache_read_tokens INTEGER, cache_write_tokens INTEGER, reasoning_tokens INTEGER,
                    first_seen REAL, last_seen REAL
                );
                CREATE TABLE messages(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT,
                    tool_name TEXT, timestamp REAL, active INTEGER, compacted INTEGER, display_kind TEXT
                );
                """
            )
            t_new = self.now - 3600
            t_old_start = self.now - 3 * 86400
            t_old_act = self.now - 7200
            db.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s_new", "Clean WO sk-abcdefghijklmnopqrstuvwx", "local", "gpt-main",
                 "paid-provider", "https://api.example.com", "p_1",
                 t_new, t_new + 600, None, 0, 50000, 5000, 450000, 0, 0, 10),
            )
            db.execute(
                "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s_span", "Legacy Thread", "local", "gpt-main",
                 "paid-provider", "https://api.example.com", None,
                 t_old_start, t_old_act, None, 0, 200000, 20000, 600000, 0, 0, 20),
            )
            # session_model_usage rows: new session main + local offload; legacy session main + paid aux
            db.execute(
                "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s_new", "gpt-main", "paid-provider", "https://api.example.com", "", 10, 50000, 5000, 450000, 0, 0, t_new, t_new + 600),
            )
            db.execute(
                "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s_new", "local-llama-swap/model-a", "custom-local", "http://127.0.0.1:8080/v1", "approval", 5, 2000, 20, 1000, 0, 0, t_new, t_new + 500),
            )
            db.execute(
                "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s_span", "gpt-main", "paid-provider", "https://api.example.com", "", 20, 200000, 20000, 600000, 0, 0, t_old_start, t_old_act),
            )
            db.execute(
                "INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("s_span", "gpt-main", "paid-provider", "https://api.example.com", "background_review", 3, 15000, 1000, 0, 0, 0, t_old_act, t_old_act),
            )
            # Messages: 1 internal_notification (duplicated by compaction), 1 verify hit, 2 skill_views (1 dup), tool payload
            sv_payload = json.dumps({"success": True, "name": "coding-controller", "content": "x" * 2048})
            db.executemany(
                "INSERT INTO messages(session_id, role, content, tool_name, timestamp, active, compacted, display_kind) VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("s_span", "user", "[kanban] Task t_1 handed off", None, t_old_act, 0, 1, "internal_notification"),
                    ("s_span", "user", "[kanban] Task t_1 handed off", None, t_old_act, 1, 0, "internal_notification"),
                    ("s_span", "assistant", "Fresh ad-hoc verification passed.", None, t_old_act + 10, 1, 0, None),
                    ("s_new", "tool", sv_payload, "skill_view", t_new + 5, 1, 0, None),
                    ("s_new", "tool", sv_payload, "skill_view", t_new + 5, 0, 1, None),
                    ("s_new", "tool", "y" * 4096, "execute_code", t_new + 20, 1, 0, None),
                    # Inactive post-compaction row should NOT inflate active_kb
                    ("s_new", "tool", "z" * 10240, "execute_code", t_new + 15, 0, 0, None),
                ],
            )
        db.close()

    def _seed_teammates_db(self) -> None:
        tdir = self.home / "plugin-data" / "hermes-teammates"
        tdir.mkdir(parents=True)
        db = sqlite3.connect(tdir / "data.db")
        with db:
            db.executescript(
                """
                CREATE TABLE runs(
                    run_id TEXT PRIMARY KEY, teammate TEXT, provider TEXT, model TEXT,
                    status TEXT, created_at REAL, tokens_input INTEGER, tokens_output INTEGER,
                    tokens_cache_read INTEGER, tokens_reasoning INTEGER, tokens_total INTEGER
                );
                """
            )
            db.executemany(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [
                    ("r1", "dev", "provider-a", "model-x", "succeeded", self.now - 1000, 10000, 2000, 80000, 1500, 92000),
                    ("r2", "dev", "provider-a", "model-x", "failed", self.now - 900, 5000, 500, 20000, 500, 25500),
                    ("r3", "rev", "provider-b", "model-y", "succeeded", self.now - 800, 4000, 500, 0, 50, 4500),
                    # Outside 1-day window
                    ("r_old", "dev", "provider-a", "model-x", "failed", self.now - 5 * 86400, 99999, 0, 0, 0, 99999),
                ],
            )
        db.close()

    def _seed_snapshot(self) -> pathlib.Path:
        snap = self.tmp / "latest-snapshot.json"
        now_dt = datetime.now(timezone.utc)
        # 6 days left of 7d -> 1 day elapsed, 25% used -> 25%/day (>1.3x of 14.3% -> hot)
        hot_reset = (now_dt + timedelta(days=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 5 days left -> 2 days elapsed, 10% used -> 5%/day (on_track)
        ok_reset = (now_dt + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        snap.write_text(
            json.dumps(
                {
                    "observed_utc": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "paid": {
                        "pool-hot": {"binding": "weekly", "buckets": {"weekly": {"remaining_pct": 75.0, "reset_utc": hot_reset}}},
                        "pool-ok": {"binding": "weekly", "buckets": {"weekly": {"remaining_pct": 90.0, "reset_utc": ok_reset}}},
                    },
                    "gateway": {"status": "online"},
                    "local": {"llama_swap": {"status": "LOADED"}},
                }
            ),
            encoding="utf-8",
        )
        return snap

    def test_unified_efficiency_report_metrics_alerts_and_redaction(self) -> None:
        self._seed_state_db()
        self._seed_teammates_db()
        snap = self._seed_snapshot()

        rep = hermes_telemetry.get_efficiency_report(
            profile="default",
            days=1,
            hermes_home=self.home,
            snapshot_path=snap,
            now_ts=self.now,
        )
        self.assertTrue(rep["ok"])
        st = rep["state"]
        self.assertTrue(st["available"])
        self.assertEqual(st["sessions_active"], 2)
        self.assertEqual(st["sessions_new"], 1)
        self.assertEqual(st["sessions_spanning"], 1)

        kpis = st["kpis"]
        self.assertEqual(kpis["new_sessions_uncached_per_call"], 5000.0)
        self.assertEqual(kpis["new_sessions_cache_hit_pct"], 90.0)
        self.assertEqual(kpis["local_offload_calls"], 5)
        self.assertEqual(kpis["paid_aux_non_compression_calls"], 3)

        # Leak counters deduplicated across compaction copies
        leaks = st["leaks"]
        self.assertEqual(leaks["internal_notifications"], 1)
        self.assertEqual(leaks["verify_stop_hits"], 1)
        self.assertEqual(leaks["skill_view_calls"], 1)

        # Secret redaction on session title & active_kb excludes active=0 rows
        s_new = next(s for s in st["sessions"] if s["session_id"] == "s_new")
        self.assertNotIn("abcdefghijklmnop", s_new["title"])
        self.assertIn("<REDACTED>", s_new["title"])
        self.assertLess(s_new["active_kb"], 10.0)

        # Teammates waste calculation (windowed to 1 day -> excludes r_old)
        tm = rep["teammates"]
        self.assertTrue(tm["available"])
        self.assertEqual(tm["runs_total"], 3)
        self.assertEqual(tm["runs_failed"], 1)
        self.assertEqual(tm["failed_tokens"], 25500)
        self.assertEqual(tm["waste_pct"], 20.9)

        # Quota pace flags hot vs on_track
        qp = rep["quota_pace"]
        self.assertTrue(qp["available"])
        by_pool = {p["pool"]: p for p in qp["pools"]}
        self.assertEqual(by_pool["pool-hot"]["weekly_pace"], "hot")
        self.assertEqual(by_pool["pool-ok"]["weekly_pace"], "on_track")

        # Alerts fire for leaks, paid aux, high teammate waste, and hot weekly pace
        codes = {a["code"] for a in rep["alerts"]}
        self.assertTrue(
            {"paid_aux_calls", "stale_internal_notifications", "verify_stop_loops", "high_teammate_waste", "hot_weekly_quota_pace"} <= codes
        )

        # Plain-text formatter works cleanly
        txt = hermes_telemetry.format_efficiency_text(rep)
        self.assertIn("Hermes Efficiency Report", txt)
        self.assertIn("Daily Rollup", txt)
        self.assertIn("pool-hot", txt)

    def test_graceful_degradation_when_optional_stores_missing(self) -> None:
        rep = hermes_telemetry.get_efficiency_report(
            profile="default",
            days=7,
            hermes_home=self.home,
            snapshot_path=self.tmp / "nonexistent.json",
            now_ts=self.now,
        )
        self.assertTrue(rep["ok"])
        self.assertFalse(rep["state"]["available"])
        self.assertFalse(rep["teammates"]["available"])
        self.assertFalse(rep["quota_pace"]["available"])
        self.assertEqual(rep["alerts"], [])

    def test_web_dispatch_routes_efficiency_report(self) -> None:
        self._seed_state_db()
        # Point plugin bridge_state at temp hermes_home
        (self.tmp / "bridge_state.json").write_text(
            json.dumps({"hermes_home": str(self.home), "active_profile": "default", "source_mode": "live"}),
            encoding="utf-8",
        )
        res = hermes_web.dispatch_tool("hermes_efficiency_report", {"days": 7}, plugin_root=self.tmp)
        self.assertTrue(res["ok"])
        self.assertEqual(res["days"], 7)


if __name__ == "__main__":
    unittest.main()
