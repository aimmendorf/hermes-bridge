"""SessionStart hook for Antigravity, Codex, and Claude Code.

Syncs active Hermes USER.md / MEMORY.md into Antigravity `rules/AGENTS.md`
(keeping SOUL.md discoverable via MCP) and updates any configured fenced
Codex (`~/.codex/AGENTS.md`) or Claude Code (`~/.claude/CLAUDE.md`) blocks.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import hermes_core  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--claude-code", action="store_true")
        parser.add_argument("--codex", action="store_true")
        args, _ = parser.parse_known_args(argv)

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
            if args.claude_code or args.codex:
                payload = {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": msg,
                    }
                }
            else:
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
