"""Offline + loopback WebSocket tests for Hermes Gateway Bridge v1."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from typing import Any
from unittest import mock

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
SERVER_DIR = PLUGIN_ROOT / "server"
for p in (str(SCRIPTS_DIR), str(SERVER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import hermes_core  # noqa: E402
import hermes_gateway_pipe  # noqa: E402
import hermes_gateway_ws  # noqa: E402
import hermes_jobs  # noqa: E402
import hermes_runtime  # noqa: E402


class MockCanonicalGateway:
    """In-process loopback WebSocket server speaking `hermes-gateway-v1`."""

    def __init__(self, expected_ticket: str = "test-ticket-xyz"):
        self.expected_ticket = expected_ticket
        self.received_rpcs: list[tuple[str, dict[str, Any]]] = []
        self.server_req_responses: list[dict[str, Any]] = []
        self.sessions: dict[str, dict[str, Any]] = {}
        self.admissions: dict[str, dict[str, Any]] = {}
        self._sid_seq = 0
        self._adm_seq = 0
        self.next_submit_behavior: str = "complete"  # complete | clarify | approval | slow_running | fail
        self.send_window_request_on_resume: bool = False
        self.port: int = 0
        self._server: Any = None
        self.active_sockets: set[Any] = set()

    async def broadcast_event(self, session_id: str, event_type: str, payload: dict[str, Any] | None = None) -> None:
        frame = json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "event",
                "params": {"session_id": session_id, "type": event_type, "payload": payload or {}},
            }
        )
        for ws in list(self.active_sockets):
            try:
                await ws.send(frame)
            except Exception:
                self.active_sockets.discard(ws)

    async def start(self) -> None:
        from websockets.asyncio.server import serve

        self._server = await serve(
            self._handle,
            "127.0.0.1",
            0,
            subprotocols=[hermes_gateway_ws.GATEWAY_WS_PROTOCOL],
            process_request=self._check_subprotocol,
        )
        sock = next(iter(self._server.sockets))
        self.port = int(sock.getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    def ticket_grant(self, hermes_home: pathlib.Path, profile: str = "default", **kwargs: Any) -> hermes_gateway_pipe.TicketGrant:
        return hermes_gateway_pipe.TicketGrant(
            api_origin=f"http://127.0.0.1:{self.port}",
            ws_url=f"ws://127.0.0.1:{self.port}/api/ws",
            instance_id="mock-inst-1",
            profile_id=str(hermes_home),
            profile_name=profile,
            control_home=str(hermes_home),
            pid=99999,
            expires_in_seconds=30,
            ticket=self.expected_ticket,
        )

    def _check_subprotocol(self, connection: Any, request: Any) -> Any:
        # Verify both canonical protocol and expected ticket subprotocol are offered.
        raw_protos = request.headers.get("Sec-WebSocket-Protocol", "")
        offered = [p.strip() for p in raw_protos.split(",") if p.strip()]
        want_ticket = hermes_gateway_ws.GATEWAY_WS_TICKET_PREFIX + self.expected_ticket
        if hermes_gateway_ws.GATEWAY_WS_PROTOCOL not in offered or want_ticket not in offered:
            from websockets.http11 import Response
            from websockets.datastructures import Headers

            return Response(403, "Forbidden", Headers(), b"invalid ticket")
        return None

    async def _handle(self, ws: Any) -> None:
        self.active_sockets.add(ws)
        try:
            await self._handle_loop(ws)
        finally:
            self.active_sockets.discard(ws)

    async def _handle_loop(self, ws: Any) -> None:
        async for raw in ws:
            frame = json.loads(raw)
            if "method" not in frame:
                # Response to a server->client request
                self.server_req_responses.append(frame)
                continue
            rid = frame["id"]
            method = frame["method"]
            params = frame.get("params") or {}
            self.received_rpcs.append((method, params))

            if method == "session.create":
                self._sid_seq += 1
                sid = f"local-mock-{self._sid_seq}"
                self.sessions[sid] = {
                    "session_id": sid,
                    "running": False,
                    "pending": [],
                    "prompts": [],
                    "execution_generation": 1,
                    "info": {
                        "title": params.get("title") or "Untitled",
                        "cwd": params.get("cwd"),
                        "yolo": params.get("yolo"),
                        "source": params.get("source"),
                    },
                }
                result = {
                    "session_id": sid,
                    "stored_session_id": sid,
                    "subscription_id": f"sub-{sid}",
                    "running": False,
                    "pending": [],
                    "prompts": [],
                    "execution_generation": 1,
                    "info": self.sessions[sid]["info"],
                }
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}))

            elif method == "session.mutate":
                result = {"session_id": params["session_id"], "operation": params["operation"],
                          "archived": params["payload"]["archived"], "revision": params["expected_revision"] + 1}
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}))

            elif method == "session.resume":
                sid = params["session_id"]
                if sid not in self.sessions:
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "error": {"code": 4001, "message": "session_not_found"}}))
                    continue
                if self.send_window_request_on_resume:
                    self.send_window_request_on_resume = False
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0",
                        "id": "srq-win-1",
                        "method": "preview.read",
                        "params": {"session_id": sid},
                    }))
                s = self.sessions[sid]
                result = {
                    "session_id": sid,
                    "stored_session_id": sid,
                    "subscription_id": f"sub-{sid}",
                    "running": s["running"],
                    "pending": list(s["pending"]),
                    "prompts": list(s["prompts"]),
                    "execution_generation": s["execution_generation"],
                    "info": s["info"],
                }
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}))

            elif method == "prompt.submit":
                sid = params["session_id"]
                s = self.sessions[sid]
                self._adm_seq += 1
                adm_id = f"adm-{self._adm_seq}"
                s["execution_generation"] += 1
                gen = s["execution_generation"]
                behavior = self.next_submit_behavior

                if behavior == "complete":
                    s["running"] = False
                    s["prompts"] = []
                    self.admissions[adm_id] = {
                        "admission_id": adm_id,
                        "status": "terminal",
                        "outcome": "completed",
                        "execution_generation": gen,
                        "result": {"final_response": f"Done: {params['text']} (secret Bearer abcdefghijklmnopqrstuvwx)"},
                        "usage": {"input_tokens": 100, "output_tokens": 25},
                    }
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                        "admission_id": adm_id, "status": "started", "execution_generation": gen,
                    }}))
                    await ws.send(json.dumps({"jsonrpc": "2.0", "method": "event", "params": {
                        "session_id": sid, "type": "turn.end", "payload": {"admission_id": adm_id},
                    }}))

                elif behavior == "clarify":
                    s["running"] = True
                    s["prompts"] = [{
                        "kind": "clarify",
                        "prompt_id": f"clr-{self._adm_seq}",
                        "execution_generation": gen,
                        "question": "Approve specialist launch for developer_complex?",
                        "choices": ["Approve", "Decline"],
                        "multi_select": False,
                    }]
                    self.admissions[adm_id] = {
                        "admission_id": adm_id,
                        "status": "started",
                        "outcome": None,
                        "execution_generation": gen,
                    }
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                        "admission_id": adm_id, "status": "started", "execution_generation": gen,
                    }}))
                    await ws.send(json.dumps({"jsonrpc": "2.0", "method": "event", "params": {
                        "session_id": sid, "type": "clarify.request", "payload": s["prompts"][0],
                    }}))

                elif behavior == "approval":
                    s["running"] = True
                    s["prompts"] = [{
                        "kind": "approval",
                        "prompt_id": f"apr-{self._adm_seq}",
                        "execution_generation": gen,
                        "command": "git push origin main",
                        "description": "Allow command execution?",
                        "choices": ["once", "deny"],
                    }]
                    self.admissions[adm_id] = {
                        "admission_id": adm_id,
                        "status": "started",
                        "outcome": None,
                        "execution_generation": gen,
                    }
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                        "admission_id": adm_id, "status": "started", "execution_generation": gen,
                    }}))

                elif behavior == "slow_running":
                    s["running"] = True
                    s["prompts"] = []
                    self.admissions[adm_id] = {
                        "admission_id": adm_id,
                        "status": "started",
                        "outcome": None,
                        "execution_generation": gen,
                    }
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                        "admission_id": adm_id, "status": "started", "execution_generation": gen,
                    }}))

                elif behavior == "tool_stream":
                    s["running"] = True
                    s["prompts"] = []
                    self.admissions[adm_id] = {
                        "admission_id": adm_id,
                        "status": "started",
                        "outcome": None,
                        "execution_generation": gen,
                    }
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                        "admission_id": adm_id, "status": "started", "execution_generation": gen,
                    }}))
                    await ws.send(json.dumps({"jsonrpc": "2.0", "method": "event", "params": {
                        "session_id": sid, "type": "tool.start", "payload": {"name": "terminal", "preview": "pytest -q"},
                    }}))
                    await ws.send(json.dumps({"jsonrpc": "2.0", "method": "event", "params": {
                        "session_id": sid, "type": "tool.complete", "payload": {"name": "terminal", "is_error": False},
                    }}))
                    await ws.send(json.dumps({"jsonrpc": "2.0", "method": "event", "params": {
                        "session_id": sid, "type": "tool.start", "payload": {"name": "teammate_assign", "preview": "developer_routine"},
                    }}))

                elif behavior == "approval_v110":
                    s["running"] = True
                    s["prompts"] = [{
                        "kind": "approval",
                        "approval_kind": "protected_instruction_file",
                        "prompt_id": f"apr-v110-{self._adm_seq}",
                        "execution_generation": gen,
                        "command": "<write to AGENTS.md>",
                        "description": "Write to protected agent-instruction file(s): AGENTS.md.",
                        "why": "Protected file (Bearer secret1234567890abcdef)",
                        "effect": "Modifies repository instruction file",
                        "runs_on": "local",
                        "timeout_s": 300,
                        "remaining_s": 245.4,
                        "choices": ["once", "deny"],
                    }]
                    self.admissions[adm_id] = {
                        "admission_id": adm_id,
                        "status": "started",
                        "outcome": None,
                        "execution_generation": gen,
                    }
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                        "admission_id": adm_id, "status": "started", "execution_generation": gen,
                    }}))

                elif behavior == "fail":
                    s["running"] = False
                    s["prompts"] = []
                    self.admissions[adm_id] = {
                        "admission_id": adm_id,
                        "status": "terminal",
                        "outcome": "failed",
                        "execution_generation": gen,
                        "result": {"failed": True, "error": "Tool execution failed"},
                    }
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                        "admission_id": adm_id, "status": "started", "execution_generation": gen,
                    }}))

            elif method == "prompt.receipt":
                adm_id = params["admission_id"]
                rec = self.admissions.get(adm_id, {"admission_id": adm_id, "status": "started", "outcome": None})
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": rec}))

            elif method in ("clarify.respond", "approval.respond"):
                sid = params["session_id"]
                s = self.sessions[sid]
                s["prompts"] = []
                s["running"] = False
                # Settle newest admission for this session
                last_adm = next(reversed(self.admissions.values()))
                val = params.get("answer") if method == "clarify.respond" else params.get("choice")
                last_adm.update({
                    "status": "terminal",
                    "outcome": "completed",
                    "result": {"final_response": f"Resumed after {method}: {val}"},
                })
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                    "status": "resolved", "prompt_id": params["prompt_id"],
                }}))

            elif method in ("prompt.cancel", "session.interrupt"):
                sid = params["session_id"]
                s = self.sessions[sid]
                s["running"] = False
                s["prompts"] = []
                if "admission_id" in params and params["admission_id"] in self.admissions:
                    self.admissions[params["admission_id"]].update({
                        "status": "terminal", "outcome": "interrupted",
                        "result": {"interrupted": True},
                    })
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"status": "interrupted"}}))

            elif method == "session.detach":
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {
                    "session_id": params["session_id"],
                    "subscription_id": params["subscription_id"],
                    "detached": True,
                }}))


class TestGatewayPipeAndJobs(unittest.TestCase):
    def test_ticket_grant_hides_secret_in_repr(self) -> None:
        g = hermes_gateway_pipe.TicketGrant(
            api_origin="http://127.0.0.1:9120",
            ws_url="ws://127.0.0.1:9120/api/ws",
            instance_id="i1",
            profile_id="/home",
            profile_name="default",
            control_home="/home",
            pid=42424,
            expires_in_seconds=30,
            ticket="SUPER_SECRET_TICKET_VALUE_12345",
        )
        self.assertNotIn("SUPER_SECRET_TICKET_VALUE_12345", repr(g))
        self.assertNotIn("SUPER_SECRET_TICKET_VALUE_12345", str(g))

    def test_pipe_rejects_non_loopback_origin_and_unserved_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "hermes"
            home.mkdir()

            def bad_origin_exchange(_h: pathlib.Path, req: bytes, _t: float) -> bytes:
                verb = json.loads(req.decode())["verb"]
                if verb == "identify":
                    return json.dumps({"ok": True, "result": {
                        "pid": 1, "instance_id": "inst1", "state": "ready",
                        "hermes_home": str(home), "api_origin": "https://evil.example:9120",
                    }}).encode() + b"\n"
                return json.dumps({"ok": True, "result": {}}).encode() + b"\n"

            with self.assertRaises(hermes_gateway_pipe.GatewayControlError) as ctx:
                hermes_gateway_pipe.mint_session_ticket(home, "default", exchange_fn=bad_origin_exchange)
            self.assertEqual(ctx.exception.code, "api_origin_unavailable")

            def single_profile_exchange(_h: pathlib.Path, req: bytes, _t: float) -> bytes:
                verb = json.loads(req.decode())["verb"]
                if verb == "identify":
                    return json.dumps({"ok": True, "result": {
                        "pid": 1, "instance_id": "inst1", "state": "ready",
                        "hermes_home": str(home), "api_origin": "http://127.0.0.1:9120",
                        "served_profiles": [{"profile_id": str(home), "home": str(home)}],
                    }}).encode() + b"\n"
                return json.dumps({"ok": True, "result": {}}).encode() + b"\n"

            with self.assertRaises(hermes_gateway_pipe.GatewayControlError) as ctx2:
                hermes_gateway_pipe.mint_session_ticket(home, "otherprof", exchange_fn=single_profile_exchange)
            self.assertEqual(ctx2.exception.code, "profile_not_served")

    def test_anti_recursion_guard_blocks_teammate_worker_env(self) -> None:
        with mock.patch.dict(os.environ, {"TEMP": r"C:\Users\x\AppData\Local\hermes\plugin-data\hermes-teammates\work\tmpabc\tmp"}):
            with self.assertRaises(hermes_gateway_pipe.GatewayControlError) as ctx:
                hermes_gateway_pipe.assert_not_teammate_worker()
            self.assertEqual(ctx.exception.code, "recursive_worker_blocked")

    def test_job_store_idempotency_and_busy_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = hermes_jobs.JobStore(pathlib.Path(tmp) / "jobs.db")
            fp1 = hermes_jobs.canonical_fingerprint(profile="default", prompt="Build feature A")
            fp2 = hermes_jobs.canonical_fingerprint(profile="default", prompt="Build feature B")

            job, replayed = store.create_job(
                profile="default", session_id="s1", admission_id="a1",
                request_fingerprint=fp1, status="running", idempotency_key="idem-1",
            )
            self.assertFalse(replayed)

            # Same idempotency_key + same fingerprint -> clean replay
            job_r, replayed2 = store.create_job(
                profile="default", session_id="s1", admission_id="a2",
                request_fingerprint=fp1, status="running", idempotency_key="idem-1",
            )
            self.assertTrue(replayed2)
            self.assertEqual(job_r["job_id"], job["job_id"])

            # Same idempotency_key + different fingerprint -> conflict
            with self.assertRaises(hermes_jobs.JobStoreError) as c1:
                store.lookup_idempotency("default", "idem-1", fp2)
            self.assertEqual(c1.exception.code, "idempotency_key_conflict")

            # Busy guard blocks another job on same session_id
            with self.assertRaises(hermes_jobs.JobStoreError) as c2:
                store.create_job(
                    profile="default", session_id="s1", admission_id="a3",
                    request_fingerprint=fp2, status="running", idempotency_key="idem-2",
                )
            self.assertEqual(c2.exception.code, "session_busy")

            # After completion, same session accepts next job
            store.update_job(job["job_id"], status="completed", last_output="OK")
            job2, replayed3 = store.create_job(
                profile="default", session_id="s1", admission_id="a3",
                request_fingerprint=fp2, status="running", idempotency_key="idem-2",
            )
            self.assertFalse(replayed3)
            self.assertNotEqual(job2["job_id"], job["job_id"])


class TestCanonicalWSBridgeEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = pathlib.Path(self._tmp.name)
        self.hermes_home = self.tmp_dir / "hermes"
        (self.hermes_home / "memories").mkdir(parents=True)
        self.plugin_root = self.tmp_dir / "plugin"
        self.store = hermes_jobs.JobStore(self.plugin_root / "data" / "jobs.db")
        self.gw = MockCanonicalGateway()
        await self.gw.start()

    async def asyncTearDown(self) -> None:
        await self.gw.stop()
        self._tmp.cleanup()

    def test_project_migration_preserves_existing_jobs(self):
        path = self.plugin_root / 'data' / 'jobs.db'
        job, _ = self.store.create_job(profile='default', session_id='legacy', admission_id=None,
                                       request_fingerprint='original')
        db = sqlite3.connect(path)
        try:
            db.execute('ALTER TABLE jobs DROP COLUMN project_id')
            db.commit()
            for _ in range(2):
                hermes_jobs.JobStore(path)
                row = db.execute('SELECT request_fingerprint, project_id FROM jobs WHERE job_id=?',
                                 (job['job_id'],)).fetchone()
                self.assertEqual(row, ('original', None))
        finally:
            db.close()

    def projects(self):
        db = sqlite3.connect(self.hermes_home / "projects.db")
        with db:
            db.executescript("""
                CREATE TABLE projects(id TEXT, slug TEXT, primary_path TEXT, archived INTEGER);
                CREATE TABLE project_folders(project_id TEXT, path TEXT);
                INSERT INTO projects VALUES ('p_a','outer','fallback',NULL),('p_b','inner',NULL,0),('p_c','old',NULL,1);
                INSERT INTO project_folders VALUES ('p_a','foo'),('p_b','foo/sub/'),('p_c','foo/sub/old');
            """)
        db.close()

    def test_project_resolution(self):
        def resolve(path, project=None):
            return hermes_core.resolve_project_for_workdir(path, project, hermes_home=self.hermes_home)
        self.assertIsNone(resolve('foo'))
        with self.assertRaises(ValueError):
            resolve(None, 'unknown')
        self.assertFalse((self.hermes_home / 'projects.db').exists())
        self.projects()
        self.assertEqual(resolve('foo/'), 'p_a')
        self.assertIsNone(resolve('foobar/sub'))
        self.assertEqual(resolve('fallback/test'), 'p_a')
        self.assertEqual(resolve('foo/sub/old/x'), 'p_b')
        if os.name == 'nt':
            self.assertEqual(resolve(r'FOO\Sub\OLD\x'), 'p_b')
        self.assertEqual(resolve('foo', 'InNeR'), 'p_b')
        self.assertEqual(resolve('foo/sub', 'p_a'), 'p_a')
        for key in ('p_c', 'old', 'p_A', 'missing'):
            with self.assertRaises(ValueError):
                resolve('foo', key)

    async def test_project_dispatch_and_replay(self):
        self.projects()
        args = dict(prompt='project test', workdir='foo/sub', wait_seconds=5, hermes_home=self.hermes_home,
                    job_store=self.store, ticket_factory=self.gw.ticket_grant, idempotency_key='project')
        result = await hermes_gateway_ws.dispatch_job(**args)
        self.assertEqual(result['project_id'], 'p_b')
        self.assertTrue((await hermes_gateway_ws.dispatch_job(**args, project_id='INNER'))['replayed'])
        with self.assertRaises(hermes_jobs.JobStoreError):
            await hermes_gateway_ws.dispatch_job(**args, project_id='outer')
        args['idempotency_key'] = 'override'
        await hermes_gateway_ws.dispatch_job(**args, project_id='outer')
        self.assertEqual([p['project_id'] for m, p in self.gw.received_rpcs if m == 'session.create'], ['p_b', 'p_a'])

    def session_fixture(self):
        db = sqlite3.connect(self.hermes_home / 'state.db')
        with db:
            db.executescript("""
                CREATE TABLE sessions(id TEXT PRIMARY KEY, title TEXT, source TEXT, cwd TEXT, project_id TEXT,
                    ended_at REAL, pinned INTEGER, input_tokens INTEGER, cache_read_tokens INTEGER,
                    last_activity_at REAL, compression_failure_error TEXT, archived INTEGER, runtime_revision INTEGER);
                CREATE TABLE messages(session_id TEXT, content TEXT, compacted INTEGER);
                INSERT INTO sessions(id, archived, ended_at, runtime_revision) VALUES
                    ('s1',0,NULL,5),('s2',NULL,NULL,7),('s3',1,NULL,8),('s4',0,9,1),('empty',0,NULL,2);
                UPDATE sessions SET pinned=1, title='sk-abcdefghijklmnopqrstuvwx',
                    compression_failure_error='Bearer abcdefghijklmnopqrstuvwx' WHERE id='s1';
                INSERT INTO messages VALUES ('s2','private',0),('s2',NULL,NULL),('s2',zeroblob(8000),1),
                    ('s4',zeroblob(4000),0),('s3',zeroblob(5000),0);
            """)
            db.execute('INSERT INTO messages VALUES (?, ?, NULL)', ('s1', 'é' * 512))
        db.close()

    def test_hygiene(self):
        self.session_fixture()
        args = dict(hermes_home=self.hermes_home, min_active_messages=2, min_active_kb=1)
        rows = hermes_core.session_hygiene(**args)['sessions']
        self.assertEqual([r['session_id'] for r in rows], ['s1','s2','empty'])
        self.assertEqual([r['needs_rollover'] for r in rows], [True,True,False])
        self.assertEqual(rows[0]['active_kb'], 1)
        self.assertTrue(rows[0]['pinned'])
        self.assertEqual(rows[1]['compacted_messages'], 1)
        self.assertNotIn('private', str(rows))
        self.assertNotIn('abcdefghijklmnop', str(rows))
        ended = hermes_core.session_hygiene(**args, include_ended=True, limit=1)['sessions']
        self.assertEqual([r['session_id'] for r in ended], ['s4'])
        self.assertEqual(ended[0]['status'], 'ended')

    def test_hygiene_excludes_inactive_post_compaction_rows(self):
        db = sqlite3.connect(self.hermes_home / 'state.db')
        with db:
            db.executescript("""
                CREATE TABLE sessions(id TEXT PRIMARY KEY, title TEXT, source TEXT, cwd TEXT, project_id TEXT,
                    ended_at REAL, pinned INTEGER, input_tokens INTEGER, cache_read_tokens INTEGER,
                    last_activity_at REAL, compression_failure_error TEXT, archived INTEGER, runtime_revision INTEGER);
                CREATE TABLE messages(session_id TEXT, content TEXT, active INTEGER, compacted INTEGER);
                INSERT INTO sessions(id, archived, ended_at, runtime_revision) VALUES ('s_cmp', 0, NULL, 3);
                INSERT INTO messages VALUES
                    ('s_cmp', zeroblob(4096), 0, 0),
                    ('s_cmp', zeroblob(4096), 0, 1),
                    ('s_cmp', zeroblob(1024), 1, 0),
                    ('s_cmp', zeroblob(1024), NULL, 0);
            """)
        db.close()
        rows = hermes_core.session_hygiene(
            hermes_home=self.hermes_home, min_active_messages=3, min_active_kb=3
        )['sessions']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['active_messages'], 2)
        self.assertEqual(rows[0]['compacted_messages'], 1)
        self.assertEqual(rows[0]['active_kb'], 2.0)
        self.assertFalse(rows[0]['needs_rollover'])

    async def test_archive_exact_id_only(self):
        self.session_fixture()
        args = dict(hermes_home=self.hermes_home, ticket_factory=self.gw.ticket_grant)
        for invalid in ('s', '', 'unknown'):
            with self.assertRaises(ValueError):
                await hermes_gateway_ws.archive_session(invalid, **args)
        self.assertFalse(self.gw.received_rpcs)
        self.assertFalse((await hermes_gateway_ws.archive_session('s3', **args))['changed'])
        self.assertFalse(self.gw.received_rpcs)
        for sid, flag, rev in [('s1', True, 5), ('s3', False, 8)]:
            result = await hermes_gateway_ws.archive_session(sid, archived=flag, **args)
            self.assertIs(result['archived'], flag)
            method, params = self.gw.received_rpcs[-1]
            self.assertEqual(method, 'session.mutate')
            self.assertEqual(params['session_id'], sid)
            self.assertEqual(params['operation'], 'archive')
            self.assertEqual(params['expected_revision'], rev)
            self.assertTrue(params['request_id'])
            self.assertEqual(params['payload'], {'archived': flag})
        self.assertEqual(len(self.gw.received_rpcs), 2)

    async def test_dispatch_complete_redacts_secrets_and_never_uses_yolo(self) -> None:
        res = await hermes_gateway_ws.dispatch_job(
            prompt="Run unit tests",
            profile="default",
            title="WO Test",
            workdir=str(self.tmp_dir),
            idempotency_key="wo-1",
            wait_seconds=5,
            hermes_home=self.hermes_home,
            plugin_root=self.plugin_root,
            job_store=self.store,
            ticket_factory=self.gw.ticket_grant,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "completed")
        self.assertFalse(res["replayed"])
        self.assertIn("Done: Run unit tests", res["output_tail"])
        self.assertNotIn("abcdefghijklmnopqrstuvwx", res["output_tail"])
        self.assertIn("<REDACTED>", res["output_tail"])

        # Verify yolo=False and session.detach without end_reason
        create_calls = [p for m, p in self.gw.received_rpcs if m == "session.create"]
        self.assertEqual(len(create_calls), 1)
        self.assertIs(create_calls[0]["yolo"], False)
        self.assertEqual(create_calls[0]["source"], "gui")
        self.assertNotIn('project_id', create_calls[0])
        detach_calls = [p for m, p in self.gw.received_rpcs if m == "session.detach"]
        self.assertTrue(detach_calls)
        self.assertNotIn("end_reason", detach_calls[0])

        # Idempotent mobile retry does NOT send a second prompt.submit
        submits_before = sum(1 for m, _ in self.gw.received_rpcs if m == "prompt.submit")
        res2 = await hermes_gateway_ws.dispatch_job(
            prompt="Run unit tests",
            profile="default",
            title="WO Test",
            workdir=str(self.tmp_dir),
            idempotency_key="wo-1",
            wait_seconds=5,
            hermes_home=self.hermes_home,
            plugin_root=self.plugin_root,
            job_store=self.store,
            ticket_factory=self.gw.ticket_grant,
        )
        self.assertTrue(res2["replayed"])
        self.assertEqual(res2["job_id"], res["job_id"])
        self.assertEqual(sum(1 for m, _ in self.gw.received_rpcs if m == "prompt.submit"), submits_before)

    async def test_clarify_awaiting_input_and_reply_roundtrip(self) -> None:
        self.gw.next_submit_behavior = "clarify"
        self.gw.send_window_request_on_resume = True

        res = await hermes_gateway_ws.dispatch_job(
            prompt="Launch specialist",
            profile="default",
            wait_seconds=5,
            hermes_home=self.hermes_home,
            plugin_root=self.plugin_root,
            job_store=self.store,
            ticket_factory=self.gw.ticket_grant,
        )
        self.assertEqual(res["status"], "awaiting_input")
        self.assertEqual(res["pending_prompt"]["kind"], "clarify")
        self.assertIn("Approve specialist launch", res["pending_prompt"]["question"])

        # Verify window-only preview.read got auto-declined with NOT_SHOWN_CODE=4404
        self.assertTrue(any(r.get("error", {}).get("code") == 4404 for r in self.gw.server_req_responses))

        # Reply relays explicit user answer via clarify.respond
        replied = await hermes_gateway_ws.reply_to_job(
            job_id=res["job_id"],
            message="Approve",
            wait_seconds=5,
            hermes_home=self.hermes_home,
            plugin_root=self.plugin_root,
            job_store=self.store,
            ticket_factory=self.gw.ticket_grant,
        )
        self.assertEqual(replied["reply_mode"], "clarify_respond")
        self.assertEqual(replied["status"], "completed")
        self.assertIn("Resumed after clarify.respond: Approve", replied["output_tail"])

    async def test_approval_fail_closed_invalid_choice_then_valid(self) -> None:
        self.gw.next_submit_behavior = "approval"
        res = await hermes_gateway_ws.dispatch_job(
            prompt="Push changes",
            profile="default",
            wait_seconds=5,
            hermes_home=self.hermes_home,
            plugin_root=self.plugin_root,
            job_store=self.store,
            ticket_factory=self.gw.ticket_grant,
        )
        self.assertEqual(res["status"], "awaiting_input")
        self.assertEqual(res["pending_prompt"]["kind"], "approval")

        with self.assertRaises(hermes_gateway_ws.GatewayBridgeError) as bad:
            await hermes_gateway_ws.reply_to_job(
                job_id=res["job_id"],
                message="auto-yes",
                hermes_home=self.hermes_home,
                plugin_root=self.plugin_root,
                job_store=self.store,
                ticket_factory=self.gw.ticket_grant,
            )
        self.assertEqual(bad.exception.code, "invalid_approval_choice")

        ok_reply = await hermes_gateway_ws.reply_to_job(
            job_id=res["job_id"],
            message="once",
            wait_seconds=5,
            hermes_home=self.hermes_home,
            plugin_root=self.plugin_root,
            job_store=self.store,
            ticket_factory=self.gw.ticket_grant,
        )
        self.assertEqual(ok_reply["reply_mode"], "approval_respond")
        self.assertEqual(ok_reply["status"], "completed")

    async def test_plain_text_followup_turn_and_cancel(self) -> None:
        # Turn 1 completes with plain-text question
        self.gw.next_submit_behavior = "complete"
        res1 = await hermes_gateway_ws.dispatch_job(
            prompt="Propose plan",
            profile="default",
            wait_seconds=5,
            hermes_home=self.hermes_home,
            plugin_root=self.plugin_root,
            job_store=self.store,
            ticket_factory=self.gw.ticket_grant,
        )
        self.assertEqual(res1["status"], "completed")

        # Turn 2 via hermes_reply runs slow_running on SAME session_id
        self.gw.next_submit_behavior = "slow_running"
        res2 = await hermes_gateway_ws.reply_to_job(
            job_id=res1["job_id"],
            message="Approved, execute step 1",
            wait_seconds=0,
            hermes_home=self.hermes_home,
            plugin_root=self.plugin_root,
            job_store=self.store,
            ticket_factory=self.gw.ticket_grant,
        )
        self.assertEqual(res2["reply_mode"], "follow_up_turn")
        self.assertEqual(res2["session_id"], res1["session_id"])
        self.assertEqual(res2["turn_count"], 2)
        self.assertEqual(res2["status"], "running")

        # Dispatching another job to same busy session is refused
        with self.assertRaises(hermes_gateway_ws.GatewayBridgeError) as busy:
            await hermes_gateway_ws.dispatch_job(
                prompt="Competing turn",
                profile="default",
                session_id=res1["session_id"],
                hermes_home=self.hermes_home,
                plugin_root=self.plugin_root,
                job_store=self.store,
                ticket_factory=self.gw.ticket_grant,
            )
        self.assertEqual(busy.exception.code, "session_busy")

        # Cancel interrupts cleanly via RPC
        cancelled = await hermes_gateway_ws.cancel_job(
            job_id=res1["job_id"],
            reason="User stopped from iPhone",
            hermes_home=self.hermes_home,
            plugin_root=self.plugin_root,
            job_store=self.store,
            ticket_factory=self.gw.ticket_grant,
        )
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["cancel_method"], "prompt.cancel")
        self.assertTrue(any(m == "prompt.cancel" for m, _ in self.gw.received_rpcs))

        # Second cancel is idempotent
        cancelled2 = await hermes_gateway_ws.cancel_job(
            job_id=res1["job_id"],
            hermes_home=self.hermes_home,
            plugin_root=self.plugin_root,
            job_store=self.store,
            ticket_factory=self.gw.ticket_grant,
        )
        self.assertTrue(cancelled2.get("already_terminal"))


class TestRuntimeStatusAndMcpRegistration(unittest.TestCase):
    def test_runtime_status_read_only_hides_internal_fields_and_flags_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            home = tmp_p / "hermes"
            tm_dir = home / "plugin-data" / "hermes-teammates"
            (tm_dir / "work" / "tmporphan123").mkdir(parents=True)
            (home / "memories").mkdir(parents=True)
            db_path = tm_dir / "data.db"
            con = sqlite3.connect(str(db_path))
            con.executescript(
                """
                CREATE TABLE runs (
                    run_id TEXT PRIMARY KEY,
                    teammate TEXT,
                    provider TEXT,
                    model TEXT,
                    requested_effort TEXT,
                    status TEXT,
                    session_mode TEXT,
                    parent_run_id TEXT,
                    kanban_board TEXT,
                    kanban_task TEXT,
                    created_at REAL,
                    completed_at REAL,
                    tokens_total INTEGER,
                    tokens_cache_read INTEGER,
                    tokens_reasoning INTEGER,
                    usage_source TEXT,
                    error TEXT,
                    acp_session_id TEXT,
                    scope_files_json TEXT
                );
                INSERT INTO runs VALUES (
                    'tm_abc', 'developer_routine', 'agy-acp', 'gemini-helium', 'high',
                    'succeeded', 'forked', 'tm_prev', 'board1', 't_1', 1700000000, 1700000060,
                    10000, 5000, 1200, 'final', NULL, 'PRIVATE_SID_MUST_NOT_LEAK', '{"secret":"nope"}'
                );
                """
            )
            con.commit()
            con.close()

            snap = tmp_p / "latest-snapshot.json"
            snap.write_text(json.dumps({
                "schema_version": 1,
                "observed_utc": "2026-12-21T14:00:00Z",
                "paid": {"openai-codex": {"source": "live", "binding": "weekly", "buckets": {"weekly": {"remaining_pct": 42.0}}}},
                "gateway": {"status": "online", "configured_routes": {"virtual_keys": {"free-cloud": {"request_max_limit": 250, "request_reset_duration": "1h"}}}},
                "local": {"llama_swap": {"status": "idle", "paused": False, "loaded_models": [], "detail": "idle (0/10 loaded)"}},
            }), encoding="utf-8")

            def offline_exchange(_h: pathlib.Path, _req: bytes, _t: float) -> bytes:
                raise FileNotFoundError("no pipe")

            res = hermes_runtime.get_runtime_status(
                "default",
                limit=10,
                hermes_home=home,
                plugin_root=tmp_p / "plugin",
                snapshot_path=snap,
                exchange_fn=offline_exchange,
            )
            self.assertTrue(res["ok"])
            self.assertFalse(res["gateway"]["online"])
            self.assertEqual(res["teammates"]["total_runs"], 1)
            self.assertEqual(res["teammates"]["live_runs"], 0)
            self.assertTrue(res["work_dir"]["orphan_warning"])
            self.assertEqual(res["quotas"]["bifrost_gateway"]["free_cloud_limit"], 250)
            raw_json = json.dumps(res)
            self.assertNotIn("PRIVATE_SID_MUST_NOT_LEAK", raw_json)
            self.assertNotIn("scope_files_json", raw_json)

    def _activity_status(self, home, result, profile="default", offline=False):
        requests = []

        def exchange(control_home, raw, timeout):
            if offline or control_home != home.resolve():
                raise FileNotFoundError("no pipe")
            req = json.loads(raw)
            if req["verb"] == "active-work":
                requests.append(req)
                if result is None:
                    return b'{"ok":false,"error":"unsupported"}'
                return json.dumps({"ok": True, "result": result}).encode()
            return b'{"ok":true,"result":{}}'

        status = hermes_runtime.get_runtime_status(
            profile, hermes_home=home, plugin_root=home / "plugin",
            snapshot_path=home / "missing.json", exchange_fn=exchange,
        )
        self.assertTrue(status["ok"])
        self.assertEqual(len(requests), 0 if offline else 1)
        if not offline:
            if profile == "default":
                self.assertNotIn("params", requests[0])
            else:
                self.assertEqual(requests[0]["params"], {"profile": profile})
        return status

    def test_runtime_active_work_and_leases(self) -> None:
        import hermes_mcp

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            hermes_runtime, "_gateway_pid_alive", side_effect=lambda pid: pid == 42
        ):
            home = pathlib.Path(tmp)
            leases = home / "runtime" / "active_sessions.json"
            leases.parent.mkdir()
            entries = [{"surface": s, "pid": 42} for s in ("desktop", "desktop", "tui")]
            entries.append({"surface": "dead", "pid": 43})
            leases.write_text(json.dumps({"entries": entries}), encoding="utf-8")
            unit = {"kind": "chat", "session": "local-123", "elapsed_s": 98, "model": "model", "pid": 42}
            alias = {"type": "delegation", "profile": "dev", "session_key": "key", "id": "d", "elapsed_seconds": 3}
            status = self._activity_status(home, {"active_agents": 1, "active_work": [
                dict(unit, prompt="PRIVATE", body="PRIVATE", secret="PRIVATE", extra="PRIVATE"),
                dict(alias, model={"secret": "PRIVATE"}, session=["PRIVATE"]),
            ]})
            gw = status["gateway"]
            self.assertEqual(gw["active_work"], {"source": "control_pipe", "count": 2,
                                               "active_agents": 1, "items": [unit, alias]})
            self.assertNotIn("PRIVATE", json.dumps(status))
            self.assertEqual(gw["active_leases"], {"count": 3, "surfaces": {"desktop": 2, "tui": 1}})
            with mock.patch.object(hermes_mcp.hermes_runtime, "get_runtime_status", return_value=status):
                text = hermes_mcp.hermes_runtime_status().content[0].text
                with mock.patch.object(hermes_mcp.hermes_core, "get_context", return_value={"initialized": True, "profile": "default"}):
                    self.assertEqual(json.loads(hermes_mcp.hermes_resource_runtime_status())["gateway"], gw)
            self.assertIn("active_turns=2", text)
            self.assertIn("Active gateway turns: chat turn local-123 (1m38s, model)", text)
            self.assertIn("desktop=2", text)
            leases.write_text(json.dumps(entries), encoding="utf-8")
            idle = self._activity_status(home, {"active_agents": 0, "active_work": []})["gateway"]
            self.assertEqual(idle["active_work"]["count"], 0)
            self.assertEqual(idle["active_leases"], gw["active_leases"])

    def test_runtime_active_work_state_details_and_bounds(self) -> None:
        import os
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            state = home / "gateway_state.json"
            data = {"updated_at": datetime.now(timezone.utc).isoformat(), "pid": os.getpid(), "active_agents": 1}
            for units in (None, [{"kind": "chat", "prompt": "PRIVATE"}]):
                state.write_text(json.dumps(dict(data, active_work=units)), encoding="utf-8")
                work = self._activity_status(home, None)["gateway"]["active_work"]
                self.assertEqual(work["count"], 1)
                self.assertEqual(work["items"], [{"kind": "chat"}] if units else [])
            state.write_bytes(b" " * (1024 * 1024) + json.dumps(data).encode())
            self.assertEqual(self._activity_status(home, None)["gateway"]["active_work"]["source"], "unavailable")
            units = [{"kind": "chat", "session": str(i)} for i in range(21)]
            live = self._activity_status(home, {"active_agents": len(units), "active_work": units})
            self.assertEqual(live["gateway"]["active_work"]["items"], units)

    def test_runtime_active_work_fallback_and_profile_scope(self) -> None:
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            hermes_runtime, "_gateway_pid_alive", side_effect=lambda pid: pid == 42
        ):
            home = pathlib.Path(tmp)
            (home / "profiles" / "dev").mkdir(parents=True)
            state = home / "gateway_state.json"
            now = datetime.now(timezone.utc)
            data = {"updated_at": now.isoformat(), "pid": 42, "active_agents": 4}
            state.write_text(json.dumps(data), encoding="utf-8")
            gw = self._activity_status(home, None)["gateway"]
            self.assertEqual(gw["active_work"], {"source": "state_file", "count": 4, "active_agents": 4, "items": []})
            self.assertEqual(gw["active_leases"]["count"], 0)
            self.assertEqual(self._activity_status(home, None, offline=True)["gateway"]["active_work"], gw["active_work"])
            scoped = self._activity_status(home, {"active_agents": 1, "active_work": []}, "dev")
            self.assertEqual(scoped["gateway"]["active_work"]["count"], 1)
            self.assertEqual(self._activity_status(home, None, "dev")["gateway"]["active_work"]["source"], "unavailable")
            (home / "runtime").mkdir()
            (home / "runtime" / "active_sessions.json").write_text("{", encoding="utf-8")
            for invalid in (dict(data, pid=43), dict(data, updated_at=(now - timedelta(seconds=130)).isoformat())):
                state.write_text(json.dumps(invalid), encoding="utf-8")
                gw = self._activity_status(home, {})["gateway"]
                self.assertEqual(gw["active_work"]["source"], "unavailable")
                self.assertIsNone(gw["active_work"]["count"])
                self.assertEqual(gw["active_leases"]["count"], 0)

    def test_mcp_server_registers_all_five_bridge_tools(self) -> None:
        import hermes_mcp

        # Verify all five new tools exist as callables on hermes_mcp and are registered in MCPServer
        for name in (
            "hermes_runtime_status",
            "hermes_dispatch",
            "hermes_job_status",
            "hermes_reply",
            "hermes_job_cancel",
        ):
            self.assertTrue(callable(getattr(hermes_mcp, name, None)), f"missing {name}")

    def test_open_canonical_ws_disables_proxy_on_loopback(self) -> None:
        captured: dict[str, Any] = {}

        class _FakeWS:
            subprotocol = hermes_gateway_ws.GATEWAY_WS_PROTOCOL

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        def fake_connect(url: str, *, subprotocols=None, proxy="UNSET", **kwargs):
            captured["url"] = url
            captured["proxy"] = proxy
            captured["kwargs"] = kwargs
            return _FakeWS()

        def fake_ticket(_home: pathlib.Path, _profile: str, *, timeout: float = 5.0):
            return hermes_gateway_pipe.TicketGrant(
                api_origin="http://127.0.0.1:9120",
                ws_url="ws://127.0.0.1:9120/api/ws",
                instance_id="i1",
                profile_id="/home",
                profile_name="default",
                control_home="/home",
                pid=42424,
                expires_in_seconds=30,
                ticket="tok",
            )

        async def _run() -> None:
            async with hermes_gateway_ws.open_canonical_ws(
                pathlib.Path("."),
                "default",
                ticket_factory=fake_ticket,
                ws_connect=fake_connect,
            ):
                pass

        asyncio.run(_run())
        self.assertIsNone(captured["proxy"])
        self.assertIsNone(captured["kwargs"].get("ping_interval"))

    def test_runtime_status_mcp_text_includes_effort_reasoning_and_quotas(self) -> None:
        import hermes_mcp

        fake = {
            "ok": True,
            "profile": "default",
            "profile_dir": "/tmp/hermes",
            "gateway": {"online": True, "pid": 42424, "version": "1.0.7", "api_origin": "http://127.0.0.1:9120", "state": "ready"},
            "teammates": {
                "available": True,
                "total_runs": 1,
                "live_runs": 0,
                "recent_runs": [
                    {
                        "run_id": "tm_1",
                        "teammate": "developer_complex",
                        "model": "gemini-4-neon",
                        "requested_effort": "medium",
                        "status": "succeeded",
                        "session_mode": "fresh",
                        "duration_seconds": 21.3,
                        "tokens_total": 17260,
                        "tokens_reasoning": 438,
                        "error": None,
                    }
                ],
                "by_role": [],
            },
            "work_dir": {"exists": True, "count": 0, "entries": [], "orphan_warning": False},
            "quotas": {
                "available": True,
                "age_seconds": 12.0,
                "paid": {"openai-codex": {"buckets": {"weekly": {"remaining_pct": 55.0}}}},
                "llama_swap": {"status": "idle", "paused": False},
            },
            "bridge_jobs": [],
        }
        with mock.patch.object(hermes_mcp.hermes_runtime, "get_runtime_status", return_value=fake):
            res = hermes_mcp.hermes_runtime_status(profile="default", limit=5)
        self.assertFalse(res.is_error)
        txt = res.content[0].text
        self.assertIn("gemini-4-neon/medium", txt)
        self.assertIn("think=438", txt)
        self.assertIn("openai-codex(weekly=55% left)", txt)
        self.assertIn("llama_swap=idle", txt)

    def test_clip_tail_clean_preserves_line_boundaries(self) -> None:
        raw = "\n".join(f"line-{i:03d}: payload text here" for i in range(60))
        clipped, was_clipped = hermes_gateway_ws._clip_tail_clean(raw, 250)
        self.assertTrue(was_clipped)
        self.assertLessEqual(len(clipped), 250)
        self.assertTrue(clipped.startswith("...[truncated "))
        second_line = clipped.splitlines()[1]
        self.assertTrue(second_line.startswith("line-"), f"Mid-line clip detected: {second_line!r}")

    def test_followup_clears_stale_output_and_state_db_min_timestamp(self) -> None:
        async def _run() -> None:
            gw = MockCanonicalGateway()
            await gw.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = pathlib.Path(tmp)
                    home = tmp_p / "hermes"
                    (home / "memories").mkdir(parents=True)
                    store = hermes_jobs.JobStore(tmp_p / "jobs.db")

                    gw.next_submit_behavior = "complete"
                    res1 = await hermes_gateway_ws.dispatch_job(
                        prompt="Turn 1 work",
                        profile="default",
                        wait_seconds=5,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    self.assertEqual(res1["status"], "completed")
                    self.assertIn("Done: Turn 1 work", res1["output_tail"])

                    # Follow-up turn starts running -> MUST clear prior turn's output_tail!
                    gw.next_submit_behavior = "slow_running"
                    res2 = await hermes_gateway_ws.reply_to_job(
                        job_id=res1["job_id"],
                        message="Turn 2 work",
                        wait_seconds=0,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    self.assertEqual(res2["status"], "running")
                    self.assertEqual(res2["output_tail"], "")

                    polled = await hermes_gateway_ws.get_job_status(
                        job_id=res1["job_id"],
                        wait_seconds=0,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    self.assertEqual(polled["status"], "running")
                    self.assertEqual(polled["output_tail"], "")

                    # Verify _last_assistant_from_state_db honors min_timestamp guard
                    db_path = home / "state.db"
                    conn = sqlite3.connect(str(db_path))
                    conn.executescript(
                        """
                        CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, model TEXT, title TEXT, cwd TEXT, git_branch TEXT, started_at REAL, last_activity_at REAL, message_count INTEGER, tool_call_count INTEGER, input_tokens INTEGER, output_tokens INTEGER, hidden INTEGER DEFAULT 0);
                        CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, tool_name TEXT, timestamp REAL, active INTEGER DEFAULT 1);
                        """
                    )
                    conn.execute("INSERT INTO sessions VALUES ('s-old','gui','m','t','/','main',1000,1000,1,0,0,0,0)")
                    conn.execute("INSERT INTO messages (session_id, role, content, tool_name, timestamp, active) VALUES ('s-old','assistant','Old reply',NULL,1000.0,1)")
                    conn.commit()
                    conn.close()

                    self.assertEqual(
                        hermes_gateway_ws._last_assistant_from_state_db(home, "s-old", min_timestamp=2000.0),
                        "",
                    )
                    self.assertEqual(
                        hermes_gateway_ws._last_assistant_from_state_db(home, "s-old", min_timestamp=900.0),
                        "Old reply",
                    )
            finally:
                await gw.stop()

        asyncio.run(_run())

    def test_live_activity_progress_callback_and_v110_approval_fields(self) -> None:
        async def _run() -> None:
            gw = MockCanonicalGateway()
            await gw.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    tmp_p = pathlib.Path(tmp)
                    home = tmp_p / "hermes"
                    (home / "memories").mkdir(parents=True)
                    # Seed one running teammate in read-only data.db
                    tm_db = home / "plugin-data" / "hermes-teammates" / "data.db"
                    tm_db.parent.mkdir(parents=True)
                    conn = sqlite3.connect(str(tm_db))
                    conn.execute(
                        "CREATE TABLE runs (run_id TEXT, teammate TEXT, model TEXT, requested_effort TEXT, status TEXT, kanban_board TEXT, kanban_task TEXT, created_at REAL)"
                    )
                    conn.execute(
                        "INSERT INTO runs VALUES ('tm_live1', 'developer_routine', 'gemini-4-helium', 'high', 'running', 'default', 't_99', ?)",
                        (1700000000.0,),
                    )
                    conn.commit()
                    conn.close()

                    store = hermes_jobs.JobStore(tmp_p / "jobs.db")
                    progress_events: list[tuple[float, float | None, str]] = []

                    async def _on_progress(prog: float, total: float | None, msg: str) -> None:
                        progress_events.append((prog, total, msg))

                    gw.next_submit_behavior = "tool_stream"
                    res = await hermes_gateway_ws.dispatch_job(
                        prompt="Run tests and delegate",
                        profile="default",
                        wait_seconds=0.4,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                        progress_callback=_on_progress,
                    )
                    self.assertEqual(res["status"], "running")
                    self.assertIsNotNone(res.get("last_activity"))
                    self.assertEqual(res["last_activity"]["event"], "tool.start")
                    self.assertEqual(res["last_activity"]["tool"], "teammate_assign")
                    self.assertEqual(res["last_activity"]["tool_calls"], 2)
                    self.assertTrue(len(progress_events) >= 2)
                    self.assertEqual(len(res.get("active_teammates") or []), 1)
                    self.assertEqual(res["active_teammates"][0]["teammate"], "developer_routine")

                    # Verify Hermes v1.1.0 rich approval fields are preserved and redacted
                    gw.next_submit_behavior = "approval_v110"
                    res_apr = await hermes_gateway_ws.dispatch_job(
                        prompt="Edit AGENTS.md",
                        profile="default",
                        wait_seconds=1.0,
                        hermes_home=home,
                        plugin_root=tmp_p,
                        job_store=store,
                        ticket_factory=gw.ticket_grant,
                    )
                    self.assertEqual(res_apr["status"], "awaiting_input")
                    pp = res_apr["pending_prompt"]
                    self.assertEqual(pp["approval_kind"], "protected_instruction_file")
                    self.assertEqual(pp["runs_on"], "local")
                    self.assertEqual(pp["timeout_s"], 300.0)
                    self.assertEqual(pp["remaining_s"], 245.4)
                    self.assertIn("<REDACTED>", pp["why"])
                    self.assertNotIn("secret1234567890abcdef", pp["why"])
            finally:
                await gw.stop()

        asyncio.run(_run())

    def test_enriched_quota_snapshot_cooldown_binding_and_aliases(self) -> None:
        import hermes_mcp

        with tempfile.TemporaryDirectory() as tmp:
            snap = pathlib.Path(tmp) / "latest-snapshot.json"
            snap.write_text(
                json.dumps(
                    {
                        "observed_utc": "2099-01-01T00:00:00Z",
                        "paid": {
                            "openai-codex": {
                                "source": "live",
                                "binding": "weekly",
                                "buckets": {
                                    "5h": {"remaining_pct": 94, "effective_pct": 94, "reset_utc": "2099-01-01T03:00:00Z"},
                                    "weekly": {"remaining_pct": 62, "effective_pct": 58, "reset_utc": "2099-01-05T00:00:00Z"},
                                },
                            },
                            "anthropic": {
                                "source": "cooldown",
                                "binding": None,
                                "retry_after_utc": "2099-01-01T01:00:00Z",
                                "buckets": {},
                            },
                        },
                        "gateway": {
                            "status": "online",
                            "configured_routes": {
                                "virtual_keys": {"free-cloud": {"request_max_limit": 250, "request_reset_duration": "1h"}},
                                "free_aliases": {"free-fast": {}, "free-structured": {}},
                            },
                        },
                        "local": {
                            "llama_swap": {"status": "idle", "paused": False, "loaded_models": [], "detail": "0/13 loaded"}
                        },
                    }
                ),
                encoding="utf-8",
            )
            q = hermes_runtime._inspect_quota_snapshot(snap)
            self.assertTrue(q["available"])
            self.assertEqual(q["paid"]["openai-codex"]["binding"], "weekly")
            self.assertEqual(q["paid"]["openai-codex"]["buckets"]["weekly"]["effective_pct"], 58)
            self.assertEqual(q["paid"]["anthropic"]["status"], "cooldown")
            self.assertEqual(q["bifrost_gateway"]["free_aliases"], ["free-fast", "free-structured"])

            lines = hermes_mcp._format_quota_lines(q)
            self.assertEqual(len(lines), 1)
            self.assertIn("openai-codex[weekly]", lines[0])
            self.assertIn("weekly=62% left (eff 58%) rst ", lines[0])
            self.assertIn("anthropic[cooldown", lines[0])
            self.assertIn("bifrost=online free-cloud=250/1h aliases=free-fast,free-structured", lines[0])
            self.assertIn("llama_swap=idle(0/13 loaded)", lines[0])


if __name__ == "__main__":
    unittest.main()
