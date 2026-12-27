"""Tests for Stage 1 (`hermes_wait_job` background waiter) and Stage 2 (Sidecar push + hooks + outbox CLI)."""

from __future__ import annotations

import asyncio
import io
import json
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest
from typing import Any
from unittest import mock

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
SERVER_DIR = PLUGIN_ROOT / "server"
TESTS_DIR = PLUGIN_ROOT / "tests"
for p in (str(SCRIPTS_DIR), str(SERVER_DIR), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import bridge_hooks  # noqa: E402
import hermes_gateway_ws  # noqa: E402
import hermes_jobs  # noqa: E402
import hermes_notify_agy  # noqa: E402
import hermes_sidecar  # noqa: E402
from test_gateway_bridge import MockCanonicalGateway  # noqa: E402


class TestAgentApiShim(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.exe = self.root / "language server.exe"
        self.exe.touch()
        self.shim = self.root / "agentapi.BaT"
        self.event = {"event_id": "e", "target_conversation_id": "target",
                      "title": "Ready", "body": "first\r\nsecond\rthird\nlast"}

    def deliver(self, binary: pathlib.Path) -> list[str]:
        store = mock.Mock()
        store.list_pending_push_events.return_value = [self.event]
        sidecar = hermes_sidecar.HermesEventSidecar(job_store=store, agentapi_bin=str(binary))
        with mock.patch.object(hermes_sidecar, "os", wraps=hermes_sidecar.os) as platform, \
                mock.patch.object(hermes_sidecar.subprocess, "run") as run:
            platform.name = "nt"
            run.return_value.returncode = 0
            run.return_value.stderr = run.return_value.stdout = ""
            self.assertEqual(sidecar.deliver_events_once()["pushed"], 1)
            self.assertIs(run.call_args.kwargs["shell"], False)
            return run.call_args.args[0]

    def test_native_agentapi_delivery(self) -> None:
        self.shim.write_text(f'@echo off\nrem shim\n:: comment\n\n"{self.exe}" agentapi %*\n', encoding="utf-8")
        prompt = hermes_sidecar.format_agentapi_prompt(self.event)
        self.assertIn("\n\nTitle: Ready", prompt)
        self.assertEqual(self.deliver(self.shim), [str(self.exe), "agentapi", "send-message", "target", prompt])
        self.assertEqual(self.deliver(self.exe), [str(self.exe), "send-message", "target", prompt])

    def test_cmd_size_boundary(self) -> None:
        shim = self.shim.with_suffix(".CMD")
        data = f'@ECHO OFF\r\nREM shim\r\n"{self.exe}" agentapi --opt=a:b@c %*\r\n'.encode("utf-8-sig")
        shim.write_bytes(data.ljust(4096))
        self.assertEqual(self.deliver(shim), [str(self.exe), "agentapi", "--opt=a:b@c", "send-message",
                                              "target", hermes_sidecar.format_agentapi_prompt(self.event)])
        shim.write_bytes(data.ljust(4097))
        self.assertEqual(self.deliver(shim)[0], str(shim))

    def test_reject_unsafe_shims(self) -> None:
        resolve = hermes_sidecar._resolve_agentapi_command
        directory = self.root / "directory.cmd"
        directory.mkdir()
        self.assertEqual(resolve(str(directory), is_windows=True), ([str(directory)], True))
        for name in ("not.txt", "bad&file.exe"):
            (self.root / name).touch()
        (self.root / "dir.exe").mkdir()
        valid = f'"{self.exe}" agentapi %*'
        for line in [f'"{self.root / name}" %*' for name in ("missing.exe", "not.txt", "bad&file.exe", "dir.exe")] + [
            valid + "\necho unexpected", f'"{self.exe}" %VAR% %*', " " * 4096 + valid,
        ]:
            with self.subTest(line=line[:100]):
                self.shim.write_text(line, encoding="utf-8")
                self.assertEqual(resolve(str(self.shim), is_windows=True), ([str(self.shim)], True))
        self.shim.write_text(valid, encoding="utf-8")
        self.assertEqual(resolve(str(self.shim), is_windows=False), ([str(self.shim)], False))

    def test_reject_symlinks(self) -> None:
        self.shim.write_text(f'"{self.exe}" agentapi %*', encoding="utf-8")
        lstat = hermes_sidecar.os.lstat
        for link in (self.shim, self.exe):
            def link_stat(path):
                if path == str(link):
                    return mock.Mock(st_mode=0o120777)
                return lstat(path)

            with mock.patch.object(hermes_sidecar.os, "lstat", side_effect=link_stat):
                self.assertEqual(hermes_sidecar._resolve_agentapi_command(str(self.shim), is_windows=True),
                                 ([str(self.shim)], True))

    def test_unknown_agentapi_delivery(self) -> None:
        self.event.pop("target_conversation_id")
        for ext in (".bat", ".CMD"):
            shim = self.shim.with_suffix(ext)
            shim.write_text(f'"{self.exe}" agentapi & echo %*', encoding="utf-8")
            *cmd, prompt = self.deliver(shim)
            self.assertEqual(cmd, [str(shim), "new-conversation"])
            self.assertNotRegex(prompt, r"[\r\n]")
            self.assertRegex(prompt, r"Title: Ready.*first.*second.*third.*last")


class TestStage1WaitForJob(unittest.TestCase):
    def test_wait_for_job_wakes_immediately_on_push_and_clears_lease(self) -> None:
        async def _run() -> None:
            gw = MockCanonicalGateway()
            await gw.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = pathlib.Path(tmp)
                    home = tmp_p / "hermes"
                    (home / "memories").mkdir(parents=True)
                    store = hermes_jobs.JobStore(tmp_p / "jobs.db")

                    gw.next_submit_behavior = "slow_running"
                    res = await hermes_gateway_ws.dispatch_job(
                        prompt="Long running build",
                        profile="default",
                        wait_seconds=0,
                        callback_conversation_id="conv-abc-123",
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    self.assertEqual(res["status"], "running")
                    self.assertEqual(res["callback_conversation_id"], "conv-abc-123")
                    jid = res["job_id"]
                    sid = res["session_id"]
                    adm_id = res["admission_id"]

                    async def _settle_later() -> None:
                        await asyncio.sleep(0.25)
                        # Verify waiter lease is actively held while waiting
                        mid = store.get(jid)
                        self.assertIsNotNone(mid["waiter_until"])
                        self.assertGreater(mid["waiter_until"], time.time())
                        gw.sessions[sid]["running"] = False
                        gw.admissions[adm_id].update(
                            {
                                "status": "terminal",
                                "outcome": "completed",
                                "result": {"final_response": "Build succeeded cleanly!"},
                            }
                        )

                    settler = asyncio.create_task(_settle_later())
                    progress: list[str] = []

                    async def _on_prog(_p: float, _t: float | None, m: str) -> None:
                        progress.append(m)

                    waited = await hermes_gateway_ws.wait_for_job(
                        job_id=jid,
                        max_wait_seconds=10,
                        poll_interval=0.2,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                        progress_callback=_on_prog,
                    )
                    await settler

                    self.assertEqual(waited["status"], "completed")
                    self.assertFalse(waited["timed_out"])
                    self.assertIn("Build succeeded cleanly!", waited["output_tail"])
                    # Lease cleared and notification signature marked so sidecar will NOT double-push
                    final_row = store.get(jid)
                    self.assertIsNone(final_row["waiter_until"])
                    self.assertEqual(final_row["last_notified_sig"], hermes_jobs.event_signature(final_row))
                    self.assertTrue(any("completed" in m for m in progress))
            finally:
                await gw.stop()

        asyncio.run(_run())

    def test_wait_for_job_reconnects_after_transient_gateway_drop(self) -> None:
        async def _run() -> None:
            gw = MockCanonicalGateway()
            await gw.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = pathlib.Path(tmp)
                    home = tmp_p / "hermes"
                    (home / "memories").mkdir(parents=True)
                    store = hermes_jobs.JobStore(tmp_p / "jobs.db")

                    gw.next_submit_behavior = "slow_running"
                    res = await hermes_gateway_ws.dispatch_job(
                        prompt="Reconnect test",
                        profile="default",
                        wait_seconds=0,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    jid, sid, adm_id = res["job_id"], res["session_id"], res["admission_id"]

                    ticket_calls = 0

                    def flaky_ticket(h: pathlib.Path, p: str = "default", **kw: Any) -> Any:
                        nonlocal ticket_calls
                        ticket_calls += 1
                        if ticket_calls == 1:
                            raise hermes_gateway_ws.GatewayBridgeError("gateway_offline", "Simulated restart")
                        # Settle job on the second connection attempt
                        gw.sessions[sid]["running"] = False
                        gw.admissions[adm_id].update(
                            {
                                "status": "terminal",
                                "outcome": "completed",
                                "result": {"final_response": "Recovered after reconnect"},
                            }
                        )
                        return gw.ticket_grant(h, p, **kw)

                    waited = await hermes_gateway_ws.wait_for_job(
                        job_id=jid,
                        max_wait_seconds=5,
                        poll_interval=0.2,
                        reconnect_backoff=0.05,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=flaky_ticket,
                    )
                    self.assertEqual(waited["status"], "completed")
                    self.assertEqual(waited["reconnects"], 1)
                    self.assertIn("Recovered after reconnect", waited["output_tail"])
                    self.assertEqual(ticket_calls, 2)
            finally:
                await gw.stop()

        asyncio.run(_run())

    def test_wait_for_job_surfaces_awaiting_input_and_mcp_wrapper(self) -> None:
        import hermes_mcp

        async def _run() -> None:
            gw = MockCanonicalGateway()
            await gw.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = pathlib.Path(tmp)
                    home = tmp_p / "hermes"
                    (home / "memories").mkdir(parents=True)
                    store = hermes_jobs.JobStore(tmp_p / "jobs.db")

                    gw.next_submit_behavior = "approval_v110"
                    res = await hermes_gateway_ws.dispatch_job(
                        prompt="Edit protected file",
                        profile="default",
                        wait_seconds=0,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    waited = await hermes_gateway_ws.wait_for_job(
                        job_id=res["job_id"],
                        max_wait_seconds=5,
                        poll_interval=0.2,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    self.assertEqual(waited["status"], "awaiting_input")
                    self.assertEqual(waited["pending_prompt"]["approval_kind"], "protected_instruction_file")

                    with mock.patch.object(hermes_mcp.hermes_gateway_ws, "wait_for_job", return_value=waited):
                        mcp_res = await hermes_mcp.hermes_wait_job(job_id=res["job_id"], max_wait_seconds=60)
                    self.assertFalse(mcp_res.is_error)
                    txt = mcp_res.content[0].text
                    self.assertIn("AWAITING INPUT (approval/protected_instruction_file", txt)
                    self.assertIn("<write to AGENTS.md>", txt)
            finally:
                await gw.stop()

        asyncio.run(_run())

    def test_wait_for_job_wakes_immediately_on_message_complete_event(self) -> None:
        async def _run() -> None:
            gw = MockCanonicalGateway()
            await gw.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = pathlib.Path(tmp)
                    home = tmp_p / "hermes"
                    (home / "memories").mkdir(parents=True)
                    store = hermes_jobs.JobStore(tmp_p / "jobs.db")

                    gw.next_submit_behavior = "slow_running"
                    res = await hermes_gateway_ws.dispatch_job(
                        prompt="Hermes 1.1 message.complete wake test",
                        profile="default",
                        wait_seconds=0,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    jid, sid, adm_id = res["job_id"], res["session_id"], res["admission_id"]

                    async def _emit_message_complete() -> None:
                        await asyncio.sleep(0.15)
                        gw.sessions[sid]["running"] = False
                        gw.admissions[adm_id].update(
                            {
                                "status": "terminal",
                                "outcome": "completed",
                                "result": {"final_response": "Finished via message.complete!"},
                            }
                        )
                        await gw.broadcast_event(
                            sid, "message.complete", {"text": "Finished via message.complete!", "status": "complete"}
                        )

                    emitter = asyncio.create_task(_emit_message_complete())
                    t0 = time.monotonic()
                    waited = await hermes_gateway_ws.wait_for_job(
                        job_id=jid,
                        max_wait_seconds=30,
                        poll_interval=30.0,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    elapsed = time.monotonic() - t0
                    await emitter

                    self.assertEqual(waited["status"], "completed")
                    self.assertFalse(waited["timed_out"])
                    self.assertLess(elapsed, 2.0)
                    self.assertIn("Finished via message.complete!", waited["output_tail"])
            finally:
                await gw.stop()

        asyncio.run(_run())

    def test_wait_for_job_not_starved_by_continuous_background_events(self) -> None:
        async def _run() -> None:
            gw = MockCanonicalGateway()
            await gw.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = pathlib.Path(tmp)
                    home = tmp_p / "hermes"
                    (home / "memories").mkdir(parents=True)
                    store = hermes_jobs.JobStore(tmp_p / "jobs.db")

                    gw.next_submit_behavior = "slow_running"
                    res = await hermes_gateway_ws.dispatch_job(
                        prompt="Starvation regression test",
                        profile="default",
                        wait_seconds=0,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    jid, sid, adm_id = res["job_id"], res["session_id"], res["admission_id"]
                    stop_noise = asyncio.Event()

                    async def _blast_noise() -> None:
                        tick = 0
                        while not stop_noise.is_set():
                            tick += 1
                            # Events from other sessions AND non-terminal ticks on this session every 30ms
                            await gw.broadcast_event("other-session-xyz", "message.delta", {"text": "noise"})
                            await gw.broadcast_event(sid, "session.usage", {"api_calls": tick})
                            await asyncio.sleep(0.03)

                    async def _settle_silently() -> None:
                        await asyncio.sleep(0.25)
                        gw.sessions[sid]["running"] = False
                        gw.admissions[adm_id].update(
                            {
                                "status": "terminal",
                                "outcome": "completed",
                                "result": {"final_response": "Settled under heavy WS noise!"},
                            }
                        )

                    noise_task = asyncio.create_task(_blast_noise())
                    settle_task = asyncio.create_task(_settle_silently())
                    t0 = time.monotonic()
                    try:
                        waited = await hermes_gateway_ws.wait_for_job(
                            job_id=jid,
                            max_wait_seconds=10,
                            poll_interval=0.2,
                            hermes_home=home,
                            plugin_root=tmp_p,
                            job_store=store,
                            ticket_factory=gw.ticket_grant,
                        )
                    finally:
                        stop_noise.set()
                        await noise_task
                        await settle_task
                    elapsed = time.monotonic() - t0

                    self.assertEqual(waited["status"], "completed")
                    self.assertFalse(waited["timed_out"])
                    self.assertLess(elapsed, 2.0)
                    self.assertIn("Settled under heavy WS noise!", waited["output_tail"])
            finally:
                await gw.stop()

        asyncio.run(_run())

    def test_jobs_db_v2_to_v3_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = pathlib.Path(tmp) / "jobs.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO meta VALUES ('schema_version', '2');
                CREATE TABLE jobs (
                    job_id TEXT PRIMARY KEY, profile TEXT NOT NULL, session_id TEXT NOT NULL,
                    admission_id TEXT, idempotency_key TEXT, request_fingerprint TEXT NOT NULL,
                    status TEXT NOT NULL, title TEXT, workdir TEXT, execution_generation INTEGER,
                    pending_prompt_id TEXT, pending_kind TEXT, pending_payload_json TEXT,
                    last_output TEXT, usage_json TEXT, error TEXT, turn_count INTEGER NOT NULL DEFAULT 1,
                    turn_started_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL, completed_at REAL
                );
                INSERT INTO jobs (job_id, profile, session_id, request_fingerprint, status, created_at, updated_at)
                VALUES ('hj_old1', 'default', 's1', 'fp1', 'completed', 100.0, 100.0);
                """
            )
            conn.commit()
            conn.close()

            store = hermes_jobs.JobStore(db_path)
            row = store.get("hj_old1")
            self.assertIsNotNone(row)
            self.assertIn("callback_conversation_id", row)
            self.assertIn("waiter_until", row)
            self.assertIn("last_notified_sig", row)
            ev, created = store.enqueue_event(
                source="hermes_outbox",
                profile="default",
                event_kind="hermes_notice",
                body="Migration test notice",
            )
            self.assertTrue(created)
            self.assertEqual(ev["event_kind"], "hermes_notice")


class TestStage2HooksOutboxAndSidecar(unittest.TestCase):
    def test_pre_tool_use_binds_conversation_id_for_lazy_and_eager_calls(self) -> None:
        # Lazy call_mcp_tool targeting hermes_hub/hermes_dispatch -> injects callback_conversation_id
        lazy_in = {
            "conversationId": "conv-hq-999",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "hermes_hub",
                    "ToolName": "hermes_dispatch",
                    "Arguments": {"prompt": "Run tests", "profile": "default"},
                },
            },
        }
        lazy_out = bridge_hooks.handle_pre_tool_use(lazy_in)
        self.assertEqual(lazy_out["decision"], "allow")
        self.assertEqual(lazy_out["overwrite"]["Arguments"]["callback_conversation_id"], "conv-hq-999")
        self.assertEqual(lazy_out["overwrite"]["Arguments"]["prompt"], "Run tests")

        # Already explicitly set -> no overwrite
        lazy_in["toolCall"]["args"]["Arguments"]["callback_conversation_id"] = "conv-explicit"
        self.assertEqual(bridge_hooks.handle_pre_tool_use(lazy_in), {"decision": "allow"})

        # Unrelated MCP server -> untouched
        other_in = {
            "conversationId": "conv-hq-999",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "qmd", "ToolName": "query", "Arguments": {"q": "test"}},
            },
        }
        self.assertEqual(bridge_hooks.handle_pre_tool_use(other_in), {"decision": "allow"})

        # Eager tool call -> injects directly
        eager_in = {
            "conversationId": "conv-hq-888",
            "toolCall": {
                "name": "mcp_hermes_hub_hermes_reply",
                "args": {"job_id": "hj_1", "message": "once"},
            },
        }
        eager_out = bridge_hooks.handle_pre_tool_use(eager_in)
        self.assertEqual(eager_out, {"decision": "allow", "overwrite": {"callback_conversation_id": "conv-hq-888"}})

    def test_pre_invocation_inbox_gates_on_invocation_zero_and_claims_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            store = hermes_jobs.JobStore(tmp_p / "data" / "jobs.db")
            # Delivered event -> MUST NOT be injected again
            ev_done, _ = store.enqueue_event(
                source="job_watcher",
                profile="default",
                event_kind="job_completed",
                body="Already pushed",
                target_conversation_id="conv-1",
            )
            store.mark_event_pushed(ev_done["event_id"], error=None)

            # Failed-push event -> MUST be claimed by PreInvocation fallback
            ev_fb, _ = store.enqueue_event(
                source="hermes_outbox",
                profile="default",
                event_kind="hermes_notice",
                body="Cron finished (Bearer secret1234567890abcdef)",
                target_conversation_id="conv-1",
                title="Nightly check",
            )
            store.mark_event_pushed(ev_fb["event_id"], error="agentapi CLI not found on PATH")

            # invocationNum != 0 -> skipped immediately
            mid = bridge_hooks.handle_pre_invocation(
                {"conversationId": "conv-1", "invocationNum": 2},
                plugin_root=tmp_p,
            )
            self.assertEqual(mid, {})

            # invocationNum == 0 -> injects redacted inbox message once
            first = bridge_hooks.handle_pre_invocation(
                {"conversationId": "conv-1", "invocationNum": 0},
                plugin_root=tmp_p,
            )
            self.assertIn("injectSteps", first)
            msg = first["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Nightly check", msg)
            self.assertIn("<REDACTED>", msg)
            self.assertNotIn("secret1234567890abcdef", msg)
            self.assertNotIn("Already pushed", msg)

            # Second turn -> empty (already claimed)
            second = bridge_hooks.handle_pre_invocation(
                {"conversationId": "conv-1", "invocationNum": 0},
                plugin_root=tmp_p,
            )
            self.assertEqual(second, {})

    def test_hermes_notify_agy_cli_redacts_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            out1 = io.StringIO()
            with mock.patch.object(sys, "stdout", out1):
                rc1 = hermes_notify_agy.main(
                    [
                        "--plugin-root",
                        str(tmp_p),
                        "--title",
                        "Alert",
                        "--message",
                        "Token sk-secret1234567890abcdef leaked?",
                        "--conversation-id",
                        "conv-target-1",
                        "--dedup-key",
                        "alert-1",
                    ]
                )
            self.assertEqual(rc1, 0)
            p1 = json.loads(out1.getvalue())
            self.assertTrue(p1["ok"])
            self.assertTrue(p1["created"])
            self.assertEqual(p1["delivery"], "send-message")

            # Duplicate key does not enqueue a second event
            out2 = io.StringIO()
            with mock.patch.object(sys, "stdout", out2):
                rc2 = hermes_notify_agy.main(
                    [
                        "--plugin-root",
                        str(tmp_p),
                        "--message",
                        "Duplicate alert",
                        "--dedup-key",
                        "alert-1",
                    ]
                )
            self.assertEqual(rc2, 0)
            p2 = json.loads(out2.getvalue())
            self.assertFalse(p2["created"])
            self.assertEqual(p2["event_id"], p1["event_id"])

            store = hermes_jobs.JobStore(tmp_p / "data" / "jobs.db")
            evs = store.list_recent_events()
            self.assertEqual(len(evs), 1)
            self.assertIn("<REDACTED>", evs[0]["body"])
            self.assertNotIn("sk-secret1234567890abcdef", evs[0]["body"])

    def test_sidecar_pushes_unleased_job_and_outbox_respects_lease_and_rate_limit(self) -> None:
        async def _run() -> None:
            gw = MockCanonicalGateway()
            await gw.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = pathlib.Path(tmp)
                    home = tmp_p / "hermes"
                    (home / "memories").mkdir(parents=True)
                    store = hermes_jobs.JobStore(tmp_p / "data" / "jobs.db")

                    # Job A: unleased callback job that finishes on gateway
                    gw.next_submit_behavior = "slow_running"
                    res_a = await hermes_gateway_ws.dispatch_job(
                        prompt="Background job A",
                        profile="default",
                        wait_seconds=0,
                        callback_conversation_id="conv-a",
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    # Job B: has active hermes_wait_job lease -> MUST be skipped by sidecar
                    res_b = await hermes_gateway_ws.dispatch_job(
                        prompt="Leased job B",
                        profile="default",
                        wait_seconds=0,
                        callback_conversation_id="conv-b",
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    store.set_waiter_lease(res_b["job_id"], time.time() + 120.0)

                    # Settle both on mock gateway
                    for res in (res_a, res_b):
                        gw.sessions[res["session_id"]]["running"] = False
                        gw.admissions[res["admission_id"]].update(
                            {
                                "status": "terminal",
                                "outcome": "completed",
                                "result": {"final_response": f"Finished {res['job_id']}"},
                            }
                        )

                    # Also enqueue an unsolicited Hermes outbox notice with NO conversation_id (-> new-conversation)
                    hermes_notify_agy.send_notice(
                        message="Cron triage needed",
                        title="Hermes Cron",
                        plugin_root=tmp_p,
                        job_store=store,
                    )

                    invocations: list[list[str]] = []

                    def fake_runner(cmd: list[str], _timeout: float) -> tuple[int, str]:
                        invocations.append(cmd)
                        return 0, "ok"

                    sidecar = hermes_sidecar.HermesEventSidecar(
                        plugin_root=tmp_p,
                        hermes_home=home,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                        agentapi_bin="/usr/local/bin/agentapi",
                        agentapi_runner=fake_runner,
                        max_pushes_per_min=2,
                    )
                    summary1 = await sidecar.run_once()
                    self.assertEqual(summary1["jobs"]["skipped_leased"], 1)
                    self.assertEqual(summary1["jobs"]["checked"], 1)
                    self.assertEqual(summary1["jobs"]["enqueued"], 1)
                    self.assertEqual(summary1["events"]["pushed"], 2)
                    self.assertEqual(len(invocations), 2)

                    # Check exact non-shell argv shapes
                    by_subcmd = {cmd[1]: cmd for cmd in invocations}
                    self.assertIn("send-message", by_subcmd)
                    self.assertEqual(by_subcmd["send-message"][2], "conv-a")
                    self.assertIn(res_a["job_id"], by_subcmd["send-message"][3])
                    self.assertIn("new-conversation", by_subcmd)
                    self.assertIn("Cron triage needed", by_subcmd["new-conversation"][2])

                    # Third event in the same 60s window hits rate limit (max_pushes_per_min=2)
                    hermes_notify_agy.send_notice(
                        message="Burst notice",
                        conversation_id="conv-c",
                        plugin_root=tmp_p,
                        job_store=store,
                    )
                    summary2 = await sidecar.run_once()
                    self.assertEqual(summary2["events"]["rate_limited"], 1)
                    self.assertEqual(summary2["events"]["pushed"], 0)
            finally:
                await gw.stop()

        asyncio.run(_run())

    def test_sidecar_missing_agentapi_preserves_inbox_fallback(self) -> None:
        async def _run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                tmp_p = pathlib.Path(tmp)
                store = hermes_jobs.JobStore(tmp_p / "data" / "jobs.db")
                hermes_notify_agy.send_notice(
                    message="Fallback works when agentapi is absent",
                    conversation_id="conv-fb",
                    plugin_root=tmp_p,
                    job_store=store,
                )
                sidecar = hermes_sidecar.HermesEventSidecar(
                    plugin_root=tmp_p,
                    job_store=store,
                    agentapi_bin="",
                )
                summary = await sidecar.run_once()
                self.assertEqual(summary["events"]["failed"], 1)
                self.assertEqual(summary["events"]["pushed"], 0)

                # PreInvocation hook still recovers and injects the message cleanly!
                injected = bridge_hooks.handle_pre_invocation(
                    {"conversationId": "conv-fb", "invocationNum": 0},
                    plugin_root=tmp_p,
                )
                self.assertIn("Fallback works when agentapi is absent", injected["injectSteps"][0]["systemMessage"]["systemMessage"])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
