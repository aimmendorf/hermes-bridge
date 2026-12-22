"""Canonical Hermes Gateway WebSocket bridge (`hermes-gateway-v1` over loopback `:9120/api/ws`).

Routes dispatch, status polling, `awaiting_input` (`clarify` & `approval`) replies, and
clean turn cancellation through the running Hermes gateway PID using OS-ACL Named Pipe
single-use tickets (never spawns competing `hermes chat -q` processes, never passes
`yolo=True`, never auto-approves specialist proposals, never leaks tickets or secrets).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import pathlib
import re
import time
import uuid
from contextlib import asynccontextmanager, suppress
from typing import Any, Callable
from urllib.parse import urlsplit

import hermes_core
import hermes_gateway_pipe
import hermes_jobs

GATEWAY_WS_PROTOCOL = "hermes-gateway-v1"
GATEWAY_WS_TICKET_PREFIX = "hermes-gateway-ticket."
DEFAULT_RPC_TIMEOUT = 30.0
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_PROMPT_CHARS = 65_536
NOT_SHOWN_CODE = 4404

_WINDOW_ONLY_REQUESTS = frozenset({"preview.read", "preview.act", "terminal.read", "window.read", "tour"})
_SECRET_PATTERNS = (
    re.compile(r"hermes-gateway-ticket\.[A-Za-z0-9_-]+"),
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|gsk_[A-Za-z0-9]{20,})\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
)


class GatewayBridgeError(RuntimeError):
    """Structured error from the Hermes WebSocket bridge."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def redact_text(text: str | None) -> str:
    if not text:
        return ""
    out = str(text)
    for pat in _SECRET_PATTERNS:
        out = pat.sub("<REDACTED>", out)
    return out


def _sanitize_prompt_entry(prompt: dict[str, Any], *, fallback_gen: int | None = None) -> dict[str, Any]:
    """Normalize a `CanonicalPendingPrompt` or `OpenRequestEntry` into a compact, secret-free dict."""
    kind = prompt.get("kind")
    if kind not in ("clarify", "approval"):
        method = str(prompt.get("method") or "")
        params = prompt.get("params") if isinstance(prompt.get("params"), dict) else {}
        if "clarify" in method:
            kind = "clarify"
        elif "approval" in method:
            kind = "approval"
        else:
            kind = method or "unknown"
        return {
            "kind": kind,
            "prompt_id": prompt.get("id") or params.get("prompt_id") or "",
            "execution_generation": params.get("execution_generation") or fallback_gen,
            "question": redact_text(params.get("question")) or None,
            "command": redact_text(params.get("command")) or None,
            "description": redact_text(params.get("description")) or None,
            "choices": list(params.get("choices") or []) if isinstance(params.get("choices"), list) else [],
            "multi_select": bool(params.get("multi_select")) if params.get("multi_select") is not None else None,
            "via_server_request": True,
        }

    return {
        "kind": kind,
        "prompt_id": str(prompt.get("prompt_id") or ""),
        "execution_generation": prompt.get("execution_generation") if prompt.get("execution_generation") is not None else fallback_gen,
        "question": redact_text(prompt.get("question")) or None,
        "command": redact_text(prompt.get("command")) or None,
        "description": redact_text(prompt.get("description")) or None,
        "choices": [str(c) for c in (prompt.get("choices") or [])] if isinstance(prompt.get("choices"), list) else [],
        "multi_select": bool(prompt.get("multi_select")) if prompt.get("multi_select") is not None else None,
    }


def _extract_pending_prompt(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    """Return the active clarify/approval prompt from a `session.resume` snapshot, if any."""
    gen = snapshot.get("execution_generation")
    prompts = snapshot.get("prompts")
    if isinstance(prompts, list):
        for item in prompts:
            if isinstance(item, dict) and item.get("kind") in ("clarify", "approval"):
                return _sanitize_prompt_entry(item, fallback_gen=gen)
    open_reqs = snapshot.get("open_requests")
    if isinstance(open_reqs, list):
        for item in open_reqs:
            if isinstance(item, dict):
                method = str(item.get("method") or "")
                if "clarify" in method or "approval" in method:
                    return _sanitize_prompt_entry(item, fallback_gen=gen)
    return None


def _map_receipt_state(receipt: dict[str, Any] | None, snapshot: dict[str, Any] | None) -> tuple[str, str, dict[str, Any] | None, str | None]:
    """Map canonical gateway receipt + snapshot -> `(status, output_text, usage, error)`."""
    snap = snapshot or {}
    pending = _extract_pending_prompt(snap)

    if receipt is not None:
        rstatus = str(receipt.get("status") or "")
        outcome = str(receipt.get("outcome") or "")
        result_obj = receipt.get("result") if isinstance(receipt.get("result"), dict) else {}
        usage = receipt.get("usage") if isinstance(receipt.get("usage"), dict) else None
        output = ""
        for key in ("final_response", "response", "text", "output"):
            val = result_obj.get(key)
            if isinstance(val, str) and val.strip():
                output = redact_text(val)
                break
        if rstatus == "terminal":
            if result_obj.get("interrupted") or outcome in ("interrupted", "cancelled", "canceled"):
                return "cancelled", output, usage, redact_text(result_obj.get("error") or "Turn interrupted")
            if result_obj.get("failed") or result_obj.get("error") or outcome in ("failed", "error"):
                return "failed", output, usage, redact_text(result_obj.get("error") or f"Turn {outcome or 'failed'}")
            if result_obj.get("completed") is False and result_obj.get("partial"):
                return "failed", output, usage, "Turn ended partial/incomplete"
            return "completed", output, usage, None
        if rstatus == "unknown":
            return "failed", output, usage, "Gateway reported unknown execution state across restart"
        if pending is not None:
            return "awaiting_input", output, usage, None
        if rstatus == "queued":
            return "queued", output, usage, None
        if rstatus == "started":
            return "running", output, usage, None

    if pending is not None:
        return "awaiting_input", "", None, None
    if snap.get("running"):
        return "running", "", None, None
    if snap.get("pending"):
        return "queued", "", None, None
    return "completed", "", None, None


def _last_assistant_from_state_db(
    profile_dir: pathlib.Path,
    session_id: str,
) -> str:
    """Read-only fallback to fetch the newest active assistant reply from `state.db`."""
    try:
        data = hermes_core.get_session_messages(
            session_id=session_id,
            profile=None,
            hermes_home=profile_dir if (profile_dir / "state.db").is_file() else None,
            limit=20,
        )
    except Exception:
        return ""
    msgs = data.get("messages") or []
    for m in reversed(msgs):
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"].strip():
            return redact_text(m["content"])
    return ""


class CanonicalWSClient:
    """Lightweight async JSON-RPC 2.0 client over `hermes-gateway-v1` WebSocket."""

    def __init__(self, ws: Any):
        self._ws = ws
        self._seq = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=2048)
        self._reader_task: asyncio.Task[None] | None = None
        self._closed = False

    async def __aenter__(self) -> "CanonicalWSClient":
        self._reader_task = asyncio.create_task(self._read_loop())
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self._closed = True
        if self._reader_task is not None:
            self._reader_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._reader_task

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                fid = frame.get("id")
                if isinstance(fid, int) and fid in self._pending:
                    fut = self._pending.pop(fid)
                    if not fut.done():
                        if "error" in frame and isinstance(frame["error"], dict):
                            err = frame["error"]
                            msg = str(err.get("message") or "gateway_rpc_error")
                            code = str(err.get("code") or "rpc_error")
                            fut.set_exception(GatewayBridgeError(code, redact_text(msg)))
                        else:
                            res = frame.get("result")
                            fut.set_result(res if isinstance(res, dict) else {"value": res})
                elif isinstance(fid, str) and "method" in frame:
                    # Server -> client request (e.g. window-only preview/terminal read).
                    method = str(frame.get("method") or "")
                    if method in _WINDOW_ONLY_REQUESTS:
                        with suppress(Exception):
                            await self._ws.send(json.dumps({
                                "jsonrpc": "2.0",
                                "id": fid,
                                "error": {"code": NOT_SHOWN_CODE, "message": "not shown"},
                            }))
                    else:
                        self._push_event({"kind": "server_request", "frame": frame})
                elif frame.get("method") == "event":
                    self._push_event({"kind": "event", "params": frame.get("params") or {}})
        except Exception:
            pass
        finally:
            self._closed = True
            err = GatewayBridgeError("gateway_disconnected", "Gateway WebSocket disconnected")
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()
            self._push_event(None)

    def _push_event(self, item: dict[str, Any] | None) -> None:
        if self.events.full():
            with suppress(asyncio.QueueEmpty):
                self.events.get_nowait()
        with suppress(asyncio.QueueFull):
            self.events.put_nowait(item)

    async def rpc(self, method: str, *, timeout: float = DEFAULT_RPC_TIMEOUT, **params: Any) -> dict[str, Any]:
        if self._closed:
            raise GatewayBridgeError("gateway_disconnected", "Gateway WebSocket is closed")
        self._seq += 1
        rid = self._seq
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[rid] = fut
        clean_params = {k: v for k, v in params.items() if v is not None}
        payload = json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": clean_params})
        try:
            await self._ws.send(payload)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(rid, None)
            raise GatewayBridgeError("rpc_timeout", f"Gateway RPC '{method}' timed out after {timeout}s") from exc
        finally:
            self._pending.pop(rid, None)
            if fut.done() and not fut.cancelled():
                with suppress(Exception):
                    fut.exception()


@asynccontextmanager
async def open_canonical_ws(
    hermes_home: pathlib.Path,
    profile: str = "default",
    *,
    ticket_factory: Callable[..., hermes_gateway_pipe.TicketGrant] | None = None,
    ws_connect: Any = None,
    timeout: float = 5.0,
):
    """Mint a single-use loopback ticket and open an authenticated `hermes-gateway-v1` WS."""
    factory = ticket_factory or hermes_gateway_pipe.mint_session_ticket
    grant = await asyncio.to_thread(factory, hermes_home, profile, timeout=timeout)

    if ws_connect is None:
        from websockets.asyncio.client import connect as ws_connect  # type: ignore[assignment]

    host = (urlsplit(grant.ws_url).hostname or "").lower()
    extra_kwargs: dict[str, Any] = {"max_size": MAX_FRAME_BYTES, "open_timeout": timeout}
    if host in ("127.0.0.1", "::1", "localhost"):
        extra_kwargs.update({"ping_interval": None, "ping_timeout": None})
        try:
            sig = inspect.signature(ws_connect)
            if "proxy" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                extra_kwargs["proxy"] = None
        except (TypeError, ValueError):
            pass

    subprotocols = [GATEWAY_WS_PROTOCOL, GATEWAY_WS_TICKET_PREFIX + grant.ticket]
    try:
        async with ws_connect(grant.ws_url, subprotocols=subprotocols, **extra_kwargs) as ws:
            negotiated = getattr(ws, "subprotocol", None)
            if negotiated != GATEWAY_WS_PROTOCOL:
                raise GatewayBridgeError(
                    "ws_protocol_mismatch",
                    f"Gateway did not negotiate {GATEWAY_WS_PROTOCOL!r} (got {negotiated!r}).",
                )
            async with CanonicalWSClient(ws) as client:
                yield client, grant
    except GatewayBridgeError:
        raise
    except Exception as exc:
        raise GatewayBridgeError("ws_connect_failed", f"Could not connect to Hermes gateway WS: {type(exc).__name__}: {redact_text(str(exc))}") from exc


async def _safe_detach(client: CanonicalWSClient, session_id: str, subscription_id: str | None) -> None:
    """Detach viewer subscription WITHOUT setting `end_reason` so the session stays live for Desktop/iOS."""
    if not subscription_id:
        return
    with suppress(Exception):
        await client.rpc("session.detach", session_id=session_id, subscription_id=subscription_id, timeout=3.0)


async def _poll_or_wait(
    client: CanonicalWSClient,
    session_id: str,
    admission_id: str | None,
    *,
    wait_seconds: float,
    initial_snapshot: dict[str, Any] | None = None,
) -> tuple[str, str, dict[str, Any] | None, dict[str, Any] | None, str | None, int | None]:
    """Wait up to `wait_seconds` for `awaiting_input` or terminal settlement.

    Returns `(status, output_text, pending_prompt, usage, error, execution_generation)`.
    """
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    snapshot = initial_snapshot
    stream_buf: list[str] = []

    async def _check_once() -> tuple[str, str, dict[str, Any] | None, dict[str, Any] | None, str | None, int | None]:
        nonlocal snapshot
        snapshot = await client.rpc("session.resume", session_id=session_id, omit_messages=True)
        receipt = None
        if admission_id:
            with suppress(GatewayBridgeError):
                receipt = await client.rpc(
                    "prompt.receipt",
                    session_id=session_id,
                    admission_id=admission_id,
                    include_result=True,
                )
        status, output, usage, error = _map_receipt_state(receipt, snapshot)
        pending = _extract_pending_prompt(snapshot) if status == "awaiting_input" else None
        gen = (
            (receipt or {}).get("execution_generation")
            or (snapshot or {}).get("execution_generation")
        )
        if not output and stream_buf:
            output = redact_text("".join(stream_buf))
        return status, output, pending, usage, error, gen

    status, output, pending, usage, error, gen = await _check_once()
    if status in hermes_jobs.TERMINAL_STATUSES or status == "awaiting_input" or time.monotonic() >= deadline:
        return status, output, pending, usage, error, gen

    while time.monotonic() < deadline:
        rem = deadline - time.monotonic()
        poll_slice = min(rem, 1.5)
        try:
            ev = await asyncio.wait_for(client.events.get(), timeout=poll_slice)
        except asyncio.TimeoutError:
            status, output, pending, usage, error, gen = await _check_once()
            if status in hermes_jobs.TERMINAL_STATUSES or status == "awaiting_input":
                return status, output, pending, usage, error, gen
            continue

        if ev is None:
            break
        if ev.get("kind") == "server_request":
            frame = ev.get("frame") or {}
            method = str(frame.get("method") or "")
            if "clarify" in method or "approval" in method:
                status, output, pending, usage, error, gen = await _check_once()
                if pending is None:
                    pending = _sanitize_prompt_entry(frame, fallback_gen=gen)
                    status = "awaiting_input"
                return status, output, pending, usage, error, gen
            continue

        params = ev.get("params") or {}
        if params.get("session_id") and params.get("session_id") != session_id:
            continue
        etype = str(params.get("type") or "")
        payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
        if etype in ("message.delta", "stream.delta") and isinstance(payload.get("delta") or payload.get("text"), str):
            stream_buf.append(str(payload.get("delta") or payload.get("text")))
        elif etype in ("clarify.request", "approval.request", "turn.end", "turn.completed", "turn.failed", "turn.interrupted", "prompt.settled", "session.idle"):
            status, output, pending, usage, error, gen = await _check_once()
            if status in hermes_jobs.TERMINAL_STATUSES or status == "awaiting_input":
                return status, output, pending, usage, error, gen

    return await _check_once()


def _format_job_view(job: dict[str, Any], *, tail_chars: int = 4000, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    bounded_tail = max(200, min(32000, int(tail_chars)))
    raw_out = job.get("last_output") or ""
    clipped = len(raw_out) > bounded_tail
    tail = raw_out[-bounded_tail:] if clipped else raw_out
    view: dict[str, Any] = {
        "ok": True,
        "job_id": job["job_id"],
        "profile": job["profile"],
        "session_id": job["session_id"],
        "admission_id": job.get("admission_id"),
        "status": job["status"],
        "title": job.get("title"),
        "workdir": job.get("workdir"),
        "turn_count": job.get("turn_count", 1),
        "execution_generation": job.get("execution_generation"),
        "pending_prompt": job.get("pending_prompt"),
        "output_tail": tail,
        "output_clipped": clipped,
        "output_total_chars": len(raw_out),
        "usage": job.get("usage"),
        "error": job.get("error"),
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
        "completed_at": job.get("completed_at"),
    }
    if extra:
        view.update(extra)
    return view


async def dispatch_job(
    *,
    prompt: str,
    profile: str = "default",
    session_id: str | None = None,
    title: str | None = None,
    workdir: str | None = None,
    idempotency_key: str | None = None,
    wait_seconds: int | float = 0,
    hermes_home: pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
    job_store: hermes_jobs.JobStore | None = None,
    ticket_factory: Any = None,
    ws_connect: Any = None,
) -> dict[str, Any]:
    """Dispatch a prompt into the running Hermes Gateway without spawning subprocesses or `--yolo`."""
    hermes_gateway_pipe.assert_not_teammate_worker()

    if not isinstance(prompt, str) or not prompt.strip():
        raise GatewayBridgeError("invalid_prompt", "prompt must be a non-empty string.")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise GatewayBridgeError("invalid_prompt", f"prompt exceeds {MAX_PROMPT_CHARS} characters.")
    bounded_wait = max(0.0, min(60.0, float(wait_seconds or 0)))

    idem = idempotency_key.strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else None
    if idem and (len(idem) > 128 or any(ord(c) < 33 or ord(c) > 126 for c in idem)):
        raise GatewayBridgeError("invalid_idempotency_key", "idempotency_key must be 1-128 visible ASCII chars.")

    root_home = hermes_core.get_hermes_home(hermes_home, plugin_root)
    resolved_profile, profile_dir = hermes_core.resolve_profile(profile or "default", root_home, plugin_root)
    store = job_store or hermes_jobs.JobStore(plugin_root=plugin_root)
    req_sid = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
    req_title = title.strip()[:200] if isinstance(title, str) and title.strip() else None
    req_cwd = workdir.strip() if isinstance(workdir, str) and workdir.strip() else None

    fingerprint = hermes_jobs.canonical_fingerprint(
        profile=resolved_profile,
        prompt=prompt,
        session_id=req_sid,
        title=req_title,
        workdir=req_cwd,
    )

    # 1. Check idempotency BEFORE touching the gateway (dedup mobile retries immediately).
    if idem:
        existing = store.lookup_idempotency(resolved_profile, idem, fingerprint)
        if existing is not None:
            return _format_job_view(existing, extra={"replayed": True})

    # 2. Local per-session busy guard before dialing gateway.
    if req_sid:
        active = store.active_for_session(resolved_profile, req_sid)
        if active is not None:
            raise GatewayBridgeError(
                "session_busy",
                f"Session '{req_sid}' already has active job {active['job_id']} (status={active['status']}). "
                "Use hermes_job_status, hermes_reply, or hermes_job_cancel instead of double-dispatching.",
                details={"active_job_id": active["job_id"], "active_status": active["status"]},
            )

    # 3. Connect to live canonical `:9120` `/api/ws` via Named Pipe ticket.
    job_id = f"hj_{uuid.uuid4().hex[:12]}"
    sub_id: str | None = None
    actual_sid: str = req_sid or ""
    async with open_canonical_ws(
        root_home, resolved_profile, ticket_factory=ticket_factory, ws_connect=ws_connect
    ) as (client, grant):
        try:
            if req_sid:
                snap = await client.rpc("session.resume", session_id=req_sid, omit_messages=True)
                actual_sid = str(snap.get("session_id") or req_sid)
                sub_id = snap.get("subscription_id")
                if snap.get("running") or snap.get("pending") or _extract_pending_prompt(snap):
                    raise GatewayBridgeError(
                        "session_busy",
                        f"Hermes session '{actual_sid}' is currently busy or awaiting input on the gateway.",
                        details={"session_id": actual_sid, "running": bool(snap.get("running"))},
                    )
            else:
                # Hard-enforce yolo=False (Constraint #2: never pass --yolo or auto-approve!).
                snap = await client.rpc(
                    "session.create",
                    source="gui",
                    cwd=req_cwd,
                    title=req_title,
                    yolo=False,
                )
                actual_sid = str(snap.get("session_id") or "")
                sub_id = snap.get("subscription_id")
                if not actual_sid:
                    raise GatewayBridgeError("session_create_failed", "Gateway did not return a session_id.")

            submit = await client.rpc(
                "prompt.submit",
                session_id=actual_sid,
                text=prompt,
                submission_id=idem or job_id,
                surface="desktop",
            )
            admission_id = submit.get("admission_id")
            gen = submit.get("execution_generation")
            raw_st = str(submit.get("status") or "queued")
            init_status = "running" if raw_st == "started" else ("queued" if raw_st == "queued" else raw_st)

            job, replayed = store.create_job(
                job_id=job_id,
                profile=resolved_profile,
                session_id=actual_sid,
                admission_id=admission_id,
                request_fingerprint=fingerprint,
                status=init_status if init_status in hermes_jobs.ACTIVE_STATUSES else "running",
                idempotency_key=idem,
                title=req_title or (snap.get("info") or {}).get("title"),
                workdir=req_cwd or (snap.get("info") or {}).get("cwd"),
                execution_generation=gen,
            )

            if bounded_wait > 0 and not replayed:
                status, output, pending, usage, error, latest_gen = await _poll_or_wait(
                    client,
                    actual_sid,
                    admission_id,
                    wait_seconds=bounded_wait,
                    initial_snapshot=snap,
                )
                if not output and status in hermes_jobs.TERMINAL_STATUSES:
                    output = _last_assistant_from_state_db(profile_dir, actual_sid)
                job = store.update_job(
                    job["job_id"],
                    status=status,
                    execution_generation=latest_gen,
                    pending_prompt=pending,
                    clear_pending=(pending is None),
                    last_output=output or None,
                    usage=usage,
                    error=error,
                )
            return _format_job_view(job, extra={"replayed": replayed, "gateway_pid": grant.pid})
        finally:
            if actual_sid and sub_id:
                await _safe_detach(client, actual_sid, sub_id)


async def get_job_status(
    *,
    job_id: str,
    wait_seconds: int | float = 0,
    tail_chars: int = 4000,
    hermes_home: pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
    job_store: hermes_jobs.JobStore | None = None,
    ticket_factory: Any = None,
    ws_connect: Any = None,
) -> dict[str, Any]:
    """Poll or wait on a dispatched Hermes job, surfacing `awaiting_input` prompts and receipts."""
    store = job_store or hermes_jobs.JobStore(plugin_root=plugin_root)
    job = store.get(job_id)
    if job is None:
        raise GatewayBridgeError("unknown_job", f"Unknown Hermes job_id '{job_id}'.")

    bounded_wait = max(0.0, min(60.0, float(wait_seconds or 0)))
    if job["status"] in hermes_jobs.TERMINAL_STATUSES and bounded_wait == 0:
        return _format_job_view(job, tail_chars=tail_chars)

    root_home = hermes_core.get_hermes_home(hermes_home, plugin_root)
    resolved_profile, profile_dir = hermes_core.resolve_profile(job["profile"], root_home, plugin_root)

    sub_id: str | None = None
    async with open_canonical_ws(
        root_home, resolved_profile, ticket_factory=ticket_factory, ws_connect=ws_connect
    ) as (client, grant):
        try:
            snap = await client.rpc("session.resume", session_id=job["session_id"], omit_messages=True)
            sub_id = snap.get("subscription_id")
            status, output, pending, usage, error, latest_gen = await _poll_or_wait(
                client,
                job["session_id"],
                job.get("admission_id"),
                wait_seconds=bounded_wait,
                initial_snapshot=snap,
            )
            if not output and status in hermes_jobs.TERMINAL_STATUSES:
                output = _last_assistant_from_state_db(profile_dir, job["session_id"])
            updated = store.update_job(
                job_id,
                status=status,
                execution_generation=latest_gen,
                pending_prompt=pending,
                clear_pending=(pending is None),
                last_output=output or None,
                usage=usage,
                error=error,
                clear_error=(error is None and status != "failed"),
            )
            return _format_job_view(updated, tail_chars=tail_chars, extra={"gateway_pid": grant.pid})
        finally:
            if sub_id:
                await _safe_detach(client, job["session_id"], sub_id)


async def reply_to_job(
    *,
    job_id: str,
    message: str,
    wait_seconds: int | float = 0,
    tail_chars: int = 4000,
    hermes_home: pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
    job_store: hermes_jobs.JobStore | None = None,
    ticket_factory: Any = None,
    ws_connect: Any = None,
) -> dict[str, Any]:
    """Relay an explicit user approval, clarify answer, or follow-up turn to the job's session."""
    hermes_gateway_pipe.assert_not_teammate_worker()

    if not isinstance(message, str) or not message.strip():
        raise GatewayBridgeError("invalid_message", "message must be a non-empty string.")
    if len(message) > MAX_PROMPT_CHARS:
        raise GatewayBridgeError("invalid_message", f"message exceeds {MAX_PROMPT_CHARS} characters.")
    bounded_wait = max(0.0, min(30.0, float(wait_seconds or 0)))

    store = job_store or hermes_jobs.JobStore(plugin_root=plugin_root)
    job = store.get(job_id)
    if job is None:
        raise GatewayBridgeError("unknown_job", f"Unknown Hermes job_id '{job_id}'.")

    root_home = hermes_core.get_hermes_home(hermes_home, plugin_root)
    resolved_profile, profile_dir = hermes_core.resolve_profile(job["profile"], root_home, plugin_root)

    sub_id: str | None = None
    async with open_canonical_ws(
        root_home, resolved_profile, ticket_factory=ticket_factory, ws_connect=ws_connect
    ) as (client, grant):
        try:
            snap = await client.rpc("session.resume", session_id=job["session_id"], omit_messages=True)
            sub_id = snap.get("subscription_id")
            pending = _extract_pending_prompt(snap)
            sid = job["session_id"]
            admission_id = job.get("admission_id")
            reply_mode = ""

            if pending is not None:
                kind = pending.get("kind")
                prompt_id = str(pending.get("prompt_id") or "")
                gen = pending.get("execution_generation")
                if gen is None:
                    gen = snap.get("execution_generation")
                if kind == "approval":
                    choices = [str(c) for c in (pending.get("choices") or [])]
                    normalized = message.strip().lower()
                    if choices and normalized not in choices:
                        raise GatewayBridgeError(
                            "invalid_approval_choice",
                            f"Approval choice must be one of {choices}; got {message.strip()!r}.",
                            details={"choices": choices, "prompt_id": prompt_id},
                        )
                    await client.rpc(
                        "approval.respond",
                        session_id=sid,
                        execution_generation=gen,
                        prompt_id=prompt_id,
                        choice=normalized,
                    )
                    reply_mode = "approval_respond"
                else:
                    await client.rpc(
                        "clarify.respond",
                        session_id=sid,
                        execution_generation=gen,
                        prompt_id=prompt_id,
                        answer=message,
                    )
                    reply_mode = "clarify_respond"

                job = store.update_job(
                    job_id,
                    status="running",
                    execution_generation=gen,
                    clear_pending=True,
                    clear_error=True,
                )
            elif snap.get("running") or snap.get("pending"):
                raise GatewayBridgeError(
                    "session_busy",
                    f"Session '{sid}' is currently running with no pending clarify/approval prompt. "
                    "Wait via hermes_job_status or cancel via hermes_job_cancel.",
                )
            else:
                next_turn = int(job.get("turn_count") or 1) + 1
                submit = await client.rpc(
                    "prompt.submit",
                    session_id=sid,
                    text=message,
                    submission_id=f"{job_id}-turn-{next_turn}",
                    surface="desktop",
                )
                admission_id = submit.get("admission_id")
                gen = submit.get("execution_generation")
                reply_mode = "follow_up_turn"
                job = store.update_job(
                    job_id,
                    status="running",
                    admission_id=admission_id,
                    execution_generation=gen,
                    clear_pending=True,
                    clear_error=True,
                    increment_turn=True,
                )

            if bounded_wait > 0:
                status, output, next_pending, usage, error, latest_gen = await _poll_or_wait(
                    client,
                    sid,
                    admission_id,
                    wait_seconds=bounded_wait,
                    initial_snapshot=snap,
                )
                if not output and status in hermes_jobs.TERMINAL_STATUSES:
                    output = _last_assistant_from_state_db(profile_dir, sid)
                job = store.update_job(
                    job_id,
                    status=status,
                    execution_generation=latest_gen,
                    pending_prompt=next_pending,
                    clear_pending=(next_pending is None),
                    last_output=output or None,
                    usage=usage,
                    error=error,
                )
            return _format_job_view(job, tail_chars=tail_chars, extra={"reply_mode": reply_mode, "gateway_pid": grant.pid})
        finally:
            if sub_id:
                await _safe_detach(client, job["session_id"], sub_id)


async def cancel_job(
    *,
    job_id: str,
    reason: str = "",
    hermes_home: pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
    job_store: hermes_jobs.JobStore | None = None,
    ticket_factory: Any = None,
    ws_connect: Any = None,
) -> dict[str, Any]:
    """Interrupt an active Hermes job cleanly via RPC without touching the gateway PID."""
    hermes_gateway_pipe.assert_not_teammate_worker()

    store = job_store or hermes_jobs.JobStore(plugin_root=plugin_root)
    job = store.get(job_id)
    if job is None:
        raise GatewayBridgeError("unknown_job", f"Unknown Hermes job_id '{job_id}'.")

    if job["status"] in hermes_jobs.TERMINAL_STATUSES:
        return _format_job_view(job, extra={"already_terminal": True})

    root_home = hermes_core.get_hermes_home(hermes_home, plugin_root)
    resolved_profile, _ = hermes_core.resolve_profile(job["profile"], root_home, plugin_root)
    cancel_reason = (reason or "").strip()[:500] or "Cancelled via hermes_job_cancel"

    sub_id: str | None = None
    cancel_method = ""
    async with open_canonical_ws(
        root_home, resolved_profile, ticket_factory=ticket_factory, ws_connect=ws_connect
    ) as (client, grant):
        try:
            snap = await client.rpc("session.resume", session_id=job["session_id"], omit_messages=True)
            sub_id = snap.get("subscription_id")
            sid = job["session_id"]
            admission_id = job.get("admission_id")
            gen = snap.get("execution_generation")

            if admission_id:
                try:
                    await client.rpc("prompt.cancel", session_id=sid, admission_id=admission_id)
                    cancel_method = "prompt.cancel"
                except GatewayBridgeError:
                    if snap.get("running") and gen is not None:
                        await client.rpc("session.interrupt", session_id=sid, execution_generation=gen)
                        cancel_method = "session.interrupt"
                    else:
                        raise
            elif snap.get("running") and gen is not None:
                await client.rpc("session.interrupt", session_id=sid, execution_generation=gen)
                cancel_method = "session.interrupt"
            else:
                cancel_method = "already_idle"

            updated = store.update_job(
                job_id,
                status="cancelled",
                execution_generation=gen,
                clear_pending=True,
                error=cancel_reason,
            )
            return _format_job_view(
                updated,
                extra={"cancel_method": cancel_method, "gateway_pid": grant.pid},
            )
        finally:
            if sub_id:
                await _safe_detach(client, job["session_id"], sub_id)
