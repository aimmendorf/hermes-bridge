"""Plugin-local SQLite job & event ledger (`data/jobs.db`) for Hermes Gateway bridge.

Keeps Hermes's own `state.db`, `kanban.db`, and `hermes-teammates/data.db` strictly
read-only from `hermes_hub`. Stores dispatch receipts, per-session busy state,
idempotency deduplication, pending `awaiting_input` prompt metadata, active background
waiter leases, and deduplicated bidirectional push/inbox events.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Any

import hermes_core

TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
ACTIVE_STATUSES = frozenset({"queued", "running", "awaiting_input"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    session_id TEXT NOT NULL,
    admission_id TEXT,
    idempotency_key TEXT,
    request_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    title TEXT,
    workdir TEXT,
    project_id TEXT,
    execution_generation INTEGER,
    pending_prompt_id TEXT,
    pending_kind TEXT,
    pending_payload_json TEXT,
    last_output TEXT,
    usage_json TEXT,
    error TEXT,
    turn_count INTEGER NOT NULL DEFAULT 1,
    turn_started_at REAL,
    callback_conversation_id TEXT,
    last_notified_sig TEXT,
    waiter_until REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_profile_idem
    ON jobs(profile, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_jobs_profile_session_status
    ON jobs(profile, session_id, status);

CREATE INDEX IF NOT EXISTS idx_jobs_updated
    ON jobs(updated_at DESC);

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    profile TEXT NOT NULL,
    session_id TEXT,
    job_id TEXT,
    target_conversation_id TEXT,
    event_kind TEXT NOT NULL,
    dedup_key TEXT UNIQUE,
    title TEXT,
    body TEXT NOT NULL,
    created_at REAL NOT NULL,
    pushed_at REAL,
    push_error TEXT,
    injected_at REAL
);

CREATE INDEX IF NOT EXISTS idx_events_pending_push
    ON events(pushed_at, injected_at, created_at);

CREATE INDEX IF NOT EXISTS idx_events_target_inbox
    ON events(target_conversation_id, injected_at, created_at);
"""


class JobStoreError(RuntimeError):
    """Structured error from the plugin-local job store."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def canonical_fingerprint(
    *,
    profile: str,
    prompt: str,
    session_id: str | None = None,
    title: str | None = None,
    workdir: str | None = None,
    project_id: str | None = None,
) -> str:
    payload = {
        "profile": (profile or "default").strip().lower(),
        "session_id": (session_id or "").strip(),
        "title": (title or "").strip(),
        "workdir": (workdir or "").strip(),
        "prompt": prompt,
    }
    if project_id:  # Preserve fingerprints for projectless jobs.
        payload['project_id'] = project_id
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def event_signature(job: dict[str, Any]) -> str:
    """Deterministic state signature used to prevent duplicate push/inbox notices."""
    status = str(job.get("status") or "")
    turn = int(job.get("turn_count") or 1)
    pp = job.get("pending_prompt") if isinstance(job.get("pending_prompt"), dict) else {}
    pid = str(job.get("pending_prompt_id") or pp.get("prompt_id") or "")
    comp = job.get("completed_at")
    comp_s = f"{float(comp):.3f}" if isinstance(comp, (int, float)) else ""
    return f"{status}:{turn}:{pid}:{comp_s}"


def sanitize_conversation_id(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > 128 or any(ord(c) < 33 or ord(c) > 126 for c in cleaned):
        raise JobStoreError(
            "invalid_conversation_id",
            "callback_conversation_id must be 1-128 visible ASCII characters.",
        )
    return cleaned


def default_jobs_db_path(plugin_root: pathlib.Path | None = None) -> pathlib.Path:
    root = plugin_root or hermes_core.PLUGIN_ROOT
    return root / "data" / "jobs.db"


class JobStore:
    """Thread- and multi-process-safe SQLite WAL store for gateway dispatch jobs and push events."""

    def __init__(self, db_path: pathlib.Path | None = None, *, plugin_root: pathlib.Path | None = None):
        self.path = pathlib.Path(db_path) if db_path is not None else default_jobs_db_path(plugin_root)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self, *, immediate: bool = False):
        conn = sqlite3.connect(str(self.path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            if immediate:
                conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                if immediate and conn.in_transaction:
                    conn.execute("COMMIT;")
            except BaseException:
                if immediate and conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect(immediate=False) as conn:
            conn.executescript(_SCHEMA)
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            if "project_id" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN project_id TEXT")
            if "turn_started_at" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN turn_started_at REAL")
                conn.execute("UPDATE jobs SET turn_started_at = created_at WHERE turn_started_at IS NULL")
            if "callback_conversation_id" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN callback_conversation_id TEXT")
            if "last_notified_sig" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN last_notified_sig TEXT")
            if "waiter_until" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN waiter_until REAL")
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', '3')")

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        pending_raw = d.pop("pending_payload_json", None)
        usage_raw = d.pop("usage_json", None)
        d["pending_prompt"] = json.loads(pending_raw) if pending_raw else None
        d["usage"] = json.loads(usage_raw) if usage_raw else None
        return d

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            return self._row_to_dict(row)

    def lookup_idempotency(
        self,
        profile: str,
        idempotency_key: str,
        fingerprint: str,
    ) -> dict[str, Any] | None:
        """Return existing job if `(profile, idempotency_key)` matches fingerprint; raise on conflict."""
        prof = (profile or "default").strip().lower()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE profile=? AND idempotency_key=?",
                (prof, idempotency_key),
            ).fetchone()
            if row is None:
                return None
            if row["request_fingerprint"] != fingerprint:
                raise JobStoreError(
                    "idempotency_key_conflict",
                    f"idempotency_key '{idempotency_key}' was already used for a different request payload (job {row['job_id']}).",
                    details={"existing_job_id": row["job_id"], "existing_status": row["status"]},
                )
            return self._row_to_dict(row)

    def active_for_session(self, profile: str, session_id: str) -> dict[str, Any] | None:
        prof = (profile or "default").strip().lower()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE profile=? AND session_id=? AND status IN ('queued','running','awaiting_input') "
                "ORDER BY updated_at DESC LIMIT 1",
                (prof, session_id),
            ).fetchone()
            return self._row_to_dict(row)

    def list_active_jobs(self, profile: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        bounded = max(1, min(200, int(limit)))
        with self._connect() as conn:
            if profile:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE profile=? AND status IN ('queued','running','awaiting_input') "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (profile.strip().lower(), bounded),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status IN ('queued','running','awaiting_input') "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (bounded,),
                ).fetchall()
            return [self._row_to_dict(r) or {} for r in rows]

    def create_job(
        self,
        *,
        profile: str,
        session_id: str,
        admission_id: str | None,
        request_fingerprint: str,
        status: str = "queued",
        idempotency_key: str | None = None,
        title: str | None = None,
        workdir: str | None = None,
        project_id: str | None = None,
        execution_generation: int | None = None,
        callback_conversation_id: str | None = None,
        job_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically insert a new job or replay an identical `idempotency_key`. Returns `(job, replayed)`."""
        prof = (profile or "default").strip().lower()
        cb_conv = sanitize_conversation_id(callback_conversation_id)
        now = time.time()
        jid = job_id or f"hj_{uuid.uuid4().hex[:12]}"
        with self._connect(immediate=True) as conn:
            if idempotency_key:
                existing = conn.execute(
                    "SELECT * FROM jobs WHERE profile=? AND idempotency_key=?",
                    (prof, idempotency_key),
                ).fetchone()
                if existing is not None:
                    if existing["request_fingerprint"] != request_fingerprint:
                        raise JobStoreError(
                            "idempotency_key_conflict",
                            f"idempotency_key '{idempotency_key}' was already used with different inputs.",
                            details={"existing_job_id": existing["job_id"]},
                        )
                    return self._row_to_dict(existing) or {}, True

            busy = conn.execute(
                "SELECT job_id, status FROM jobs WHERE profile=? AND session_id=? "
                "AND status IN ('queued','running','awaiting_input') LIMIT 1",
                (prof, session_id),
            ).fetchone()
            if busy is not None:
                raise JobStoreError(
                    "session_busy",
                    f"Session '{session_id}' already has an active job ({busy['job_id']}, status={busy['status']}).",
                    details={"active_job_id": busy["job_id"], "active_status": busy["status"]},
                )

            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, profile, session_id, admission_id, idempotency_key,
                    request_fingerprint, status, title, workdir, project_id, execution_generation,
                    turn_count, turn_started_at, callback_conversation_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    jid, prof, session_id, admission_id, idempotency_key,
                    request_fingerprint, status, title, workdir, project_id, execution_generation,
                    now, cb_conv, now, now,
                ),
            )
            created = conn.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone()
            return self._row_to_dict(created) or {}, False

    def update_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        admission_id: str | None = None,
        execution_generation: int | None = None,
        pending_prompt: dict[str, Any] | None = None,
        clear_pending: bool = False,
        last_output: str | None = None,
        clear_output: bool = False,
        usage: dict[str, Any] | None = None,
        error: str | None = None,
        clear_error: bool = False,
        increment_turn: bool = False,
        callback_conversation_id: str | None = None,
        last_notified_sig: str | None = None,
        clear_notified: bool = False,
        waiter_until: float | None = None,
        clear_waiter: bool = False,
    ) -> dict[str, Any]:
        cb_conv = sanitize_conversation_id(callback_conversation_id) if callback_conversation_id is not None else None
        now = time.time()
        with self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise JobStoreError("unknown_job", f"Unknown Hermes job_id '{job_id}'.")

            updates: dict[str, Any] = {"updated_at": now}
            if status is not None:
                updates["status"] = status
                if status in TERMINAL_STATUSES:
                    updates["completed_at"] = row["completed_at"] or now
                    updates["pending_prompt_id"] = None
                    updates["pending_kind"] = None
                    updates["pending_payload_json"] = None
                else:
                    updates["completed_at"] = None
            if admission_id is not None:
                updates["admission_id"] = admission_id
            if execution_generation is not None:
                updates["execution_generation"] = execution_generation
            if clear_pending:
                updates["pending_prompt_id"] = None
                updates["pending_kind"] = None
                updates["pending_payload_json"] = None
            elif pending_prompt is not None:
                updates["pending_prompt_id"] = pending_prompt.get("prompt_id")
                updates["pending_kind"] = pending_prompt.get("kind")
                updates["pending_payload_json"] = json.dumps(pending_prompt, ensure_ascii=False)
            if clear_output:
                updates["last_output"] = None
            elif last_output is not None:
                updates["last_output"] = last_output[-65536:]
            if usage is not None:
                updates["usage_json"] = json.dumps(usage, ensure_ascii=False)
            if clear_error:
                updates["error"] = None
            elif error is not None:
                updates["error"] = str(error)[:2000]
            if increment_turn:
                updates["turn_count"] = int(row["turn_count"] or 1) + 1
                updates["turn_started_at"] = now
            if cb_conv is not None:
                updates["callback_conversation_id"] = cb_conv
            if clear_notified:
                updates["last_notified_sig"] = None
            elif last_notified_sig is not None:
                updates["last_notified_sig"] = last_notified_sig
            if clear_waiter:
                updates["waiter_until"] = None
            elif waiter_until is not None:
                updates["waiter_until"] = float(waiter_until)

            cols_sql = ", ".join(f"{k}=?" for k in updates)
            conn.execute(f"UPDATE jobs SET {cols_sql} WHERE job_id=?", (*updates.values(), job_id))
            updated = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            return self._row_to_dict(updated) or {}

    def set_waiter_lease(self, job_id: str, until_ts: float | None) -> None:
        """Record or release an active background `hermes_wait_job` lease so the sidecar avoids racing it."""
        with self._connect(immediate=True) as conn:
            conn.execute(
                "UPDATE jobs SET waiter_until=? WHERE job_id=?",
                (float(until_ts) if until_ts is not None else None, job_id),
            )

    def mark_notified(self, job_id: str, sig: str) -> None:
        with self._connect(immediate=True) as conn:
            conn.execute("UPDATE jobs SET last_notified_sig=? WHERE job_id=?", (sig, job_id))

    def list_recent(self, profile: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        bounded = max(1, min(100, int(limit)))
        with self._connect() as conn:
            if profile:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE profile=? ORDER BY updated_at DESC LIMIT ?",
                    (profile.strip().lower(), bounded),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY updated_at DESC LIMIT ?",
                    (bounded,),
                ).fetchall()
            return [self._row_to_dict(r) or {} for r in rows]

    # --- Bidirectional Push / Inbox Events ---

    def enqueue_event(
        self,
        *,
        source: str,
        profile: str,
        event_kind: str,
        body: str,
        session_id: str | None = None,
        job_id: str | None = None,
        target_conversation_id: str | None = None,
        dedup_key: str | None = None,
        title: str | None = None,
        already_delivered: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a deduplicated bridge event for sidecar push and/or PreInvocation inbox."""
        prof = (profile or "default").strip().lower()
        target_conv = sanitize_conversation_id(target_conversation_id)
        now = time.time()
        eid = f"hev_{uuid.uuid4().hex[:12]}"
        clean_title = title.strip()[:200] if isinstance(title, str) and title.strip() else None
        clean_body = str(body).strip()[:8192]
        if not clean_body:
            raise JobStoreError("invalid_event", "event body must be non-empty.")

        with self._connect(immediate=True) as conn:
            if dedup_key:
                existing = conn.execute("SELECT * FROM events WHERE dedup_key=?", (dedup_key,)).fetchone()
                if existing is not None:
                    return dict(existing), False
            delivered_ts = now if already_delivered else None
            conn.execute(
                """
                INSERT INTO events (
                    event_id, source, profile, session_id, job_id,
                    target_conversation_id, event_kind, dedup_key, title, body,
                    created_at, pushed_at, injected_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eid, source, prof, session_id, job_id,
                    target_conv, event_kind, dedup_key, clean_title, clean_body,
                    now, delivered_ts, delivered_ts,
                ),
            )
            row = conn.execute("SELECT * FROM events WHERE event_id=?", (eid,)).fetchone()
            return dict(row), True

    def list_pending_push_events(self, limit: int = 20) -> list[dict[str, Any]]:
        bounded = max(1, min(100, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE pushed_at IS NULL AND injected_at IS NULL "
                "ORDER BY created_at ASC LIMIT ?",
                (bounded,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_event_pushed(self, event_id: str, *, error: str | None = None) -> dict[str, Any] | None:
        now = time.time()
        with self._connect(immediate=True) as conn:
            conn.execute(
                "UPDATE events SET pushed_at=?, push_error=? WHERE event_id=?",
                (now, str(error)[:500] if error else None, event_id),
            )
            row = conn.execute("SELECT * FROM events WHERE event_id=?", (event_id,)).fetchone()
            return dict(row) if row is not None else None

    def claim_inbox_events(self, conversation_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """Atomically claim unread, undelivered events addressed to `conversation_id` for PreInvocation injection."""
        target = sanitize_conversation_id(conversation_id)
        if not target:
            return []
        bounded = max(1, min(50, int(limit)))
        now = time.time()
        with self._connect(immediate=True) as conn:
            rows = conn.execute(
                """
                SELECT * FROM events
                WHERE target_conversation_id = ?
                  AND injected_at IS NULL
                  AND (pushed_at IS NULL OR push_error IS NOT NULL)
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (target, bounded),
            ).fetchall()
            if not rows:
                return []
            ids = [r["event_id"] for r in rows]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE events SET injected_at=? WHERE event_id IN ({placeholders})",
                (now, *ids),
            )
            return [dict(r) for r in rows]

    def list_recent_events(self, limit: int = 20) -> list[dict[str, Any]]:
        bounded = max(1, min(100, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY created_at DESC LIMIT ?",
                (bounded,),
            ).fetchall()
            return [dict(r) for r in rows]
