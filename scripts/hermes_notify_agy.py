"""Secret-safe CLI for Hermes sessions, skills, or crons to notify Antigravity.

Enqueues a redacted, deduplicated `hermes_outbox` event into the plugin-local
`data/jobs.db` store. The Antigravity companion sidecar (`hermes-events`) picks it
up within ~1-2s and delivers it via `agentapi send-message <conversation_id>` (when
`--conversation-id` is supplied) or `agentapi new-conversation` (when omitted). If
the sidecar is unavailable and `--conversation-id` was set, the `PreInvocation`
inbox hook still delivers the event on the user's next turn.

Usage:
  python scripts/hermes_notify_agy.py --message "CI green on main" --title "Build OK"
  python scripts/hermes_notify_agy.py --conversation-id "<conv-id>" --message "Needs review"
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import hermes_gateway_ws  # noqa: E402
import hermes_jobs  # noqa: E402

MAX_NOTICE_CHARS = 8000


def send_notice(
    *,
    message: str,
    title: str = "",
    conversation_id: str = "",
    profile: str = "default",
    session_id: str = "",
    dedup_key: str = "",
    plugin_root: pathlib.Path | None = None,
    job_store: hermes_jobs.JobStore | None = None,
) -> dict[str, Any]:
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message must be a non-empty string.")
    if len(message) > MAX_NOTICE_CHARS:
        raise ValueError(f"message exceeds {MAX_NOTICE_CHARS} characters.")

    clean_body = hermes_gateway_ws.redact_text(message).strip()
    clean_title = hermes_gateway_ws.redact_text(title).strip()[:200] if title and title.strip() else None
    clean_dedup = dedup_key.strip()[:128] if dedup_key and dedup_key.strip() else None
    clean_sid = session_id.strip()[:128] if session_id and session_id.strip() else None
    clean_conv = hermes_jobs.sanitize_conversation_id(conversation_id) if conversation_id and conversation_id.strip() else None

    store = job_store or hermes_jobs.JobStore(plugin_root=plugin_root or PLUGIN_ROOT)
    event, created = store.enqueue_event(
        source="hermes_outbox",
        profile=profile or "default",
        event_kind="hermes_notice",
        body=clean_body,
        session_id=clean_sid,
        target_conversation_id=clean_conv,
        dedup_key=clean_dedup,
        title=clean_title,
    )
    return {
        "ok": True,
        "event_id": event["event_id"],
        "created": created,
        "profile": event["profile"],
        "target_conversation_id": event.get("target_conversation_id"),
        "delivery": "send-message" if event.get("target_conversation_id") else "new-conversation",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Enqueue a secret-safe notification from Hermes Agent to Antigravity."
    )
    parser.add_argument("--message", "-m", default="", help="Notification body (max 8000 chars)")
    parser.add_argument("--stdin", action="store_true", help="Read notification body from stdin")
    parser.add_argument("--title", "-t", default="", help="Optional short title (max 200 chars)")
    parser.add_argument("--conversation-id", "-c", default="", help="Target Antigravity conversation ID (omit to open a new conversation)")
    parser.add_argument("--profile", "-p", default="default", help="Hermes profile name (default: default)")
    parser.add_argument("--session-id", default="", help="Optional originating Hermes session ID")
    parser.add_argument("--dedup-key", default="", help="Optional deduplication key")
    parser.add_argument("--plugin-root", default="", help="Optional hermes-bridge plugin root override")
    args = parser.parse_args(argv)

    body = sys.stdin.read() if args.stdin else args.message
    root = pathlib.Path(args.plugin_root).expanduser().resolve() if args.plugin_root else PLUGIN_ROOT
    try:
        res = send_notice(
            message=body,
            title=args.title,
            conversation_id=args.conversation_id,
            profile=args.profile,
            session_id=args.session_id,
            dedup_key=args.dedup_key,
            plugin_root=root,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
