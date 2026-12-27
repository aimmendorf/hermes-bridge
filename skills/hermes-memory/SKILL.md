---
name: hermes-memory
description: Reads, searches, updates, exports, and imports Hermes Agent memories (MEMORY.md, USER.md, SOUL.md), reusable skills, profile state, and SQLite FTS5 session logs from a live Hermes install or an imported backup store (Windows/macOS/Linux), and dispatches/monitors live Hermes Gateway sessions. Use when asked to recall past Hermes context, switch Hermes profiles, inspect or curate Hermes skills, export/import a Hermes backup, persist new user preferences and lessons learned, or drive local Hermes sessions.
---

# Hermes Agent Bridge (Memory, Sessions, Skills & Live Gateway)

## Goal
Provide seamless, secret-safe access to a local **Hermes Agent** installation (or an imported backup store) across Windows (`%LOCALAPPDATA%\hermes`), macOS (`~/Library/Application Support/hermes` or `~/.hermes`), and Linux (`~/.local/share/hermes` or `~/.hermes`, or `$HERMES_HOME` when set).

## Storage Layout
* **Default Profile (`default`):** `<HERMES_HOME>/` (`SOUL.md`, `memories/MEMORY.md`, `memories/USER.md`, `state.db`, `kanban.db`, `projects.db`, `cron/jobs.json`, `skills/`).
* **Named Profiles:** `<HERMES_HOME>/profiles/<profile>/` using the same layout.
* **Memory Format & Caps:**
  * `memories/MEMORY.md` — Durable environment/project facts (max **2,200** chars, `\n§\n`-delimited).
  * `memories/USER.md` — User preferences and constraints (max **1,375** chars, `\n§\n`-delimited).
  * `SOUL.md` — Active profile persona and operating rules.
* **Plugin-Local Runtime State (gitignored):** `<PLUGIN_ROOT>/bridge_state.json` (active profile / data source), `<PLUGIN_ROOT>/data/jobs.db` (Gateway Bridge dispatch receipts), `<PLUGIN_ROOT>/backups/` (pre-edit memory snapshots), and `<PLUGIN_ROOT>/rules/AGENTS.md` (auto-synced rule file).

## Preferred Tools (`hermes_hub` MCP Server)
Prefer the `hermes_hub` MCP tools over shell commands (they enforce file locking, backups, character caps, read-only SQLite access, and OS-ACL gateway authentication):
1. `hermes_dashboard(tab, profile, query)` — Opens the interactive 7-tab **Hermes** GUI (`memory`, `sessions`, `skills`, `boards`, `runtime`, `efficiency`, `backup`).
2. `hermes_get_context(profile)` — Reads `SOUL.md`, `USER.md`, `MEMORY.md`, exact char budgets, and duplicate-entry hints.
3. `hermes_switch_profile(profile)` — Switches the active profile and immediately resyncs synced rule files.
4. `hermes_update_memory(target, action, content, index, match_text, profile)` — Adds, replaces, removes, or sets entries in `memory`, `user`, or `soul`. Enforces `\n§\n` separation, `.lock` files, pre-edit backups, and the 2,200 / 1,375 character budgets.
5. `hermes_search_sessions(query, profile, limit)` — Queries `state.db` via `messages_fts` (FTS5) or lists recent sessions when `query` is empty.
6. `hermes_get_session(session_id, profile, limit, include_tools, max_chars)` — Reads active messages from a specific session (`include_tools=False` by default omits raw tool rows so turns remain readable within `max_chars`).
7. `hermes_list_skills(profile, category, query)`, `hermes_read_skill(skill_name, profile)`, `hermes_save_skill(category, skill_name, content, profile)` — Browse, inspect, or curate Hermes skills.
8. `hermes_inspect_boards(profile, board)` — Read-only multi-board view of default `kanban.db`, named `kanban/boards/*/kanban.db` (with optional `board` slug filter), `projects.db`, and `cron/jobs.json`.
9. `hermes_inspect_backup(source_path)` — Preview a `.zip`, `.tar.gz`, or directory Hermes backup before importing (profiles, file counts, sizes, blocked secrets).
10. `hermes_import_backup(source_path, target_dir, profiles, mode, include_sessions, include_boards, include_skills, activate)` — Import a Hermes backup into a local store (default `~/.hermes-bridge/data`), strictly blocking secrets/credentials, and activate it.
11. `hermes_import_backup_upload(filename, data_base64, ...)` — Import a base64-uploaded archive from the GUI (up to 25 MiB).
12. `hermes_export_backup(output_path, profiles, include_sessions, include_boards, include_skills)` — Export a sanitized, WAL-safe `.zip` backup ready for another machine.
13. `hermes_set_source(hermes_home, active_profile)` — Switch the active Hermes data directory between a live install and an imported store.
14. `hermes_runtime_status(profile, limit)` — Read-only gateway health (PID, version, served profiles via OS-ACL control pipe/socket), `hermes-teammates/data.db` recent runs + role scorecard, `work/` hygiene, enriched ProviderRouter quota snapshot (binding, effective %, reset countdowns, cooldowns, Bifrost aliases), and bridge jobs.
15. `hermes_dispatch(prompt, profile, session_id, title, workdir, idempotency_key, wait_seconds, callback_conversation_id)` — Send a prompt to the running Hermes Gateway over its canonical loopback WebSocket (`:9120/api/ws`, zero secrets, `yolo=False`, Desktop/Mobile live sync, per-session busy guard, `idempotency_key` deduplication, MCP progress heartbeats). In Antigravity, the `PreToolUse` hook automatically binds `callback_conversation_id` to the calling conversation.
16. `hermes_wait_job(job_id, max_wait_seconds, tail_chars)` — **Preferred way to wait on long-running Hermes jobs (replaces `schedule` timers and polling loops).** Configured with `background: "always"` in Antigravity so the chat stays unlocked while `hermes_wait_job` holds an event-driven WebSocket subscription (with auto-reconnect) and wakes the conversation automatically the instant Hermes completes, fails, or pauses at `awaiting_input`.
17. `hermes_job_status(job_id, wait_seconds, tail_chars)` — Quick foreground status peek or short wait (0..60s) on a dispatched job; surfaces live tool activity, active teammates, `awaiting_input` (`clarify` or `approval` prompt with `v1.1.0` metadata), `completed`, `failed`, or `cancelled` status plus line-clipped output tail.
18. `hermes_reply(job_id, message, wait_seconds, callback_conversation_id)` — Relay an explicit user approval, clarify answer, or follow-up turn to the job's Hermes session (never auto-approves). Follow up with `hermes_wait_job(job_id)` if the resumed turn stays running.
19. `hermes_job_cancel(job_id, reason)` — Cleanly cancel/interrupt an active turn via gateway RPC without killing the gateway PID.
20. `hermes_session_hygiene(profile="", min_active_messages=100, min_active_kb=250, include_ended=False, limit=25)` — Rank unarchived sessions by active body KB without returning message bodies. Either threshold flags rollover; this does not archive anything.
21. `hermes_archive_session(session_id, archived=True, profile="")` — Soft-archive an exact session ID, or restore with `archived=False`. Uses canonical WS `session.mutate` with `operation="archive"`, not standalone `session.archive` or direct database writes.
22. `hermes_efficiency_report(days=7, profile="default", session_limit=15)` — Read-only unified token efficiency scorecard combining `state.db` daily/model/session rollups (uncached input/call, cache hit %, paid aux overhead, local offload, leak counters, tool/skill hotspots), `hermes-teammates/data.db` per-role waste, and ProviderRouter weekly quota pace.

For new `hermes_dispatch` sessions, `workdir` selects the deepest matching active project folder. Set `project_id` to an exact ID or case-insensitive slug to override it.

## Bidirectional Event Push (Antigravity Sidecar & Inbox)
* **Antigravity Sidecar (`sidecars/hermes-events/`):** Watches active jobs without a live `hermes_wait_job` lease and delivers unsolicited notices written by Hermes via `scripts/hermes_notify_agy.py` directly into Antigravity via `agentapi send-message` / `agentapi new-conversation` (rate-limited, secret-redacted, no shell interpolation).
* **`PreInvocation` Inbox Fallback (`scripts/bridge_hooks.py`):** If `agentapi` is unavailable (CLI/IDE or sidecar stopped), unread events addressed to a conversation are atomically injected once at the start of the next turn (`invocationNum == 0`).
* **Hermes → Antigravity CLI:** From any Hermes session, skill, or cron job, run `python <plugin_root>/scripts/hermes_notify_agy.py --message "..." [--title "..."] [--conversation-id <id>]` to push a redacted alert into Antigravity.

Read-only MCP Resources are also exposed at `hermes://context/soul`, `hermes://context/memory`, `hermes://context/user`, and `hermes://runtime/status`.

## Constraints
* **Never** alter `state.db`, `kanban.db`, `projects.db`, or `hermes-teammates/data.db` schemas or write to them directly (strictly `?mode=ro`).
* **Never** exceed `2,200` chars in `MEMORY.md` or `1,375` chars in `USER.md`, and **never** replace `\n§\n` delimiters with markdown bullets.
* **Never** read or export `<HERMES_HOME>/.env`, `auth.json`, `credentials/`, or `vault/`.
* **Never** auto-approve `awaiting_input` prompts or pass `--yolo`; always relay pending prompts back to the user first.
* Confirm with the user before overwriting or deleting existing `MEMORY.md` / `USER.md` / `SOUL.md` entries.
