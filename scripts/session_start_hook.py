"""Antigravity SessionStart hook: syncs Hermes SOUL/USER/MEMORY into rules/AGENTS.md."""

from __future__ import annotations

import json
import pathlib
import sys

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import hermes_core  # noqa: E402


def main() -> int:
    try:
        # Drain stdin without failing on empty input.
        if not sys.stdin.isatty():
            sys.stdin.read()

        sync_info = hermes_core.sync_agents_rule()
        warnings: list[str] = []
        if sync_info.get("memory_pct", 0.0) >= 95.0:
            warnings.append(
                f"MEMORY.md is at {sync_info['memory_pct']}% of its 2,200-char cap"
            )
        if sync_info.get("user_pct", 0.0) >= 95.0:
            warnings.append(
                f"USER.md is at {sync_info['user_pct']}% of its 1,375-char cap"
            )

        if warnings:
            msg = (
                f"[Hermes Bridge | profile={sync_info['profile']}] "
                + "; ".join(warnings)
                + ". Consider consolidating duplicate entries via hermes_update_memory."
            )
            payload = {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}
        else:
            payload = {}

        sys.stdout.write(json.dumps(payload))
        return 0
    except Exception:
        # Fail open with valid empty protojson object.
        sys.stdout.write("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
