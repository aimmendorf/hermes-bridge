# Hermes Bridge
[![M8ven Score](https://m8ven.ai/badge/mcp/aimmendorf-hermes-bridge-tzet4k?v=adc3e336e2e099cde803b90fa628fcdc)](https://m8ven.ai/mcp/aimmendorf-hermes-bridge-tzet4k?s=readme)

A cross-platform MCP bridge for **Hermes Agent** — packaged as a native **Google Antigravity** plugin (MCP server, MCP App side-pane GUI, SessionStart hook, MCP Resources, and skill) with built-in **OpenAI Codex Desktop / CLI** and **Claude Code** installers, working with both a live local Hermes installation (Windows, macOS, Linux) **and** standalone imported Hermes backups.

## Features

- **Live Gateway Bridge (`scripts/hermes_gateway_pipe.py`, `scripts/hermes_gateway_ws.py`, `scripts/hermes_jobs.py`)**
  - Dispatches turns, polls status, relays explicit user `clarify` / `approval` responses (including Hermes `v1.1.0` `approval_kind`, `why`, `effect`, `runs_on`, and `remaining_s` countdown metadata), and cancels active runs directly through your running local Hermes Desktop Gateway (`ws://127.0.0.1:9120/api/ws`)—without spawning competing `hermes chat -q` subprocesses.
  - Authenticates via OS-ACL local control pipe/socket single-use tickets (`\\.\pipe\hermes-gateway-<hash>` with same-user SID + elevation check on Windows; `AF_UNIX` on POSIX)—**zero secrets or tokens read from disk**.
  - Hard-enforces `yolo=False` (never auto-approves proposals), per-session busy guards, `idempotency_key` deduplication, secret redaction, loopback `proxy=None`, anti-recursion worker blocking, line-boundary output clipping, and Desktop/Mobile live sync (`session.detach` without closing sessions).
  - Surfaces live tool activity (`tool.start`/`tool.complete`/`tool.progress`), active `hermes-teammates` workers, and MCP `ctx.report_progress` heartbeats during `wait_seconds > 0`.
  - **Event-Driven Background Waiting (`hermes_wait_job`):** Configured in Antigravity's `mcp_config.json` with `tools.hermes_wait_job.background = "always"` and `timeoutSeconds = 3600` so long-running Hermes turns run as native Antigravity Background Tasks over the live WebSocket (with automatic reconnect on transient drops) and wake the chat immediately on completion or `awaiting_input`—eliminating manual timers and polling loops.
  - **Bidirectional Push & Inbox (`sidecars/hermes-events/`, `scripts/bridge_hooks.py`, `scripts/hermes_notify_agy.py`):** A `PreToolUse` hook automatically binds the calling Antigravity `conversationId` to `hermes_dispatch`/`hermes_reply`; an Antigravity App companion sidecar delivers unleased job transitions and unsolicited Hermes notices (`scripts/hermes_notify_agy.py`) via `agentapi send-message` / `agentapi new-conversation` (rate-limited, secret-redacted, no shell interpolation); and a `PreInvocation` inbox hook guarantees lossless single-delivery fallback when `agentapi` is unavailable.
  - Tracks dispatch receipts and deduplicated push events in a gitignored plugin-local SQLite WAL store (`data/jobs.db`), keeping Hermes's own `state.db`, `kanban.db`, `projects.db`, and `hermes-teammates/data.db` strictly read-only (`?mode=ro`).
- **Always-On Memory & Persona Sync (`rules/AGENTS.md`, `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md`)**
  - Automatically syncs the active profile's `USER.md` and `MEMORY.md` into Antigravity `rules/AGENTS.md` (keeping `SOUL.md` discoverable via `hermes_get_context` / `hermes://context/soul` to avoid backend rule-prompt 429 collisions) and syncs fenced `<!-- HERMES-SYNC:START --> ... <!-- HERMES-SYNC:END -->` blocks (with `SOUL.md` included) into Codex and Claude Code on `SessionStart` and on profile/memory/backup changes.
- **MCP Standards (`ToolAnnotations` & Read-Only Resources)**
  - All 24 tools declare inline MCP `ToolAnnotations` with explicit booleans for `readOnlyHint`, `destructiveHint`, `idempotentHint`, and `openWorldHint` (SDK fields `read_only_hint`, `destructive_hint`, `idempotent_hint`, `open_world_hint`) and a single-line description.
  - Exposes 6 read-only MCP Resources: `hermes://context/soul`, `hermes://context/memory`, `hermes://context/user`, `hermes://runtime/status`, and `hermes://runtime/efficiency`, alongside the `ui://hermes/app.html` MCP App.
- **Interactive 7-Tab GUI (`ui/app.html` + `scripts/hermes_web.py`)**
  - Rendered natively inside Antigravity via `@modelcontextprotocol/ext-apps` or over loopback token-auth HTTP for Codex / Claude Code:
    - **Memory & Soul** — View/edit `MEMORY.md` (2,200-char cap), `USER.md` (1,375-char cap), and `SOUL.md` with live character-budget meters, duplicate-entry hints, and one-click *Attach to Chat*.
    - **Sessions** — Read-only SQLite FTS5 full-text search across `state.db` transcripts with optional tool-call toggle (`include_tools`).
    - **Skills** — Browse, filter (custom/bundled/category), inspect, and attach Hermes `SKILL.md` playbooks.
    - **Kanban & Cron** — Read-only multi-board view across default `kanban.db` and `kanban/boards/*/kanban.db`, `projects.db`, and `cron/jobs.json`.
    - **Runtime & Jobs** — Live Gateway health, enriched ProviderRouter quotas & GPU `llama-swap` status, dispatched jobs with explicit Approve/Deny/Reply & Cancel controls, and `hermes-teammates` / `work/` hygiene.
    - **Efficiency** — Review token usage, cache hit rates, teammate waste, and weekly quota pace.
    - **Backup / Import** — Inspect and import `.zip`, `.tar.gz`, or copied Hermes folders, upload smaller archives directly (up to 25 MiB), export sanitized `.zip` backups, and switch data directories.
- **Secret-Safe Portable Backups (`scripts/hermes_backup.py`)**
  - Uses a strict **allowlist + secret blocklist** on both export and import.
  - **Never** exports or extracts `.env`, `.env.*`, `auth*`, `credentials/`, `vault/`, `pairing/`, `*.key`, `*.pem`, `*.lock`, `*-wal`, `*-shm`, `*.pid`, caches, or path-traversal (`../`) entries.
  - Uses SQLite's online `backup()` API during export so WAL-mode databases (`state.db`, `kanban.db`, `projects.db`) copy cleanly without corruption.
- **Cross-Platform Core (`scripts/hermes_core.py`)**
  - Native file locking on Windows (`msvcrt`) and macOS/Linux (`fcntl.flock`).
  - Graceful onboarding mode when no Hermes store exists yet—opens directly to the **Backup / Import** tab instead of erroring.

## Repository Layout

```text
.
├── plugin.json                      # Antigravity plugin manifest (v1.4.0)
├── LICENSE                          # MIT License
├── requirements.txt                 # mcp>=2.0.0,<3.0.0 and websockets>=15.0,<17.0
├── install.sh                       # macOS / Linux installer (Antigravity, --codex, --claude-code, --all)
├── install.ps1                      # Windows PowerShell installer (Antigravity, -Codex, -ClaudeCode, -All)
├── assets/logo.svg                  # Plugin icon
├── server/hermes_mcp.py             # MCP server & MCP App host (hermes_hub: 24 tools + 6 resources)
├── sidecars/hermes-events/
│   └── run_sidecar.py               # Antigravity App companion sidecar launcher (sidecar.json generated at install)
├── scripts/
│   ├── hermes_core.py               # Profile, memory, FTS5 session, multi-board Kanban, skills & rules sync
│   ├── hermes_backup.py             # Secret-safe export, inspect, and import engine
│   ├── hermes_gateway_pipe.py       # OS-ACL Windows Named Pipe / POSIX socket ticket client
│   ├── hermes_gateway_ws.py         # Async canonical hermes-gateway-v1 WebSocket bridge + background waiter
│   ├── hermes_jobs.py               # Plugin-local SQLite WAL job/event store, waiter leases & dedup guards
│   ├── hermes_runtime.py            # Read-only gateway, teammates ledger, work/ hygiene & enriched quota inspector
│   ├── hermes_sidecar.py            # Event-driven sidecar delivering job callbacks & Hermes notices via agentapi
│   ├── hermes_notify_agy.py         # Secret-safe CLI for Hermes sessions/crons to push notices into Antigravity
│   ├── bridge_hooks.py              # Antigravity PreToolUse (auto-bind callback ID) & PreInvocation (inbox fallback)
│   ├── hermes_web.py                # Loopback token-authenticated web GUI (for Codex / Claude Code)
│   ├── codex_setup.py               # Idempotent Codex Desktop/CLI configurator
│   ├── claude_setup.py              # Idempotent Claude Code configurator (~/.claude.json, settings.json, CLAUDE.md)
│   ├── package_plugin.py            # Builds clean distributable plugin .zip (and optional backup .zip)
│   └── session_start_hook.py        # Antigravity, Codex & Claude Code SessionStart hook
├── skills/hermes-memory/SKILL.md    # Agent guidance for all hermes_hub tools & bidirectional push
├── ui/app.html                      # Single-file 7-tab MCP App dashboard
└── tests/
    ├── test_backup_and_core.py
    ├── test_codex_and_web.py
    ├── test_event_push_and_wait.py
    └── test_gateway_bridge.py
```

Machine-specific runtime files (`.venv/`, `backups/`, `data/`, `bridge_state.json`, `mcp_config.json`, `hooks.json`, `sidecars/*/sidecar.json`, generated `rules/AGENTS.md`, `dist/`, `imported_data/`) are `.gitignore`d and excluded from portable packages.

## Quick Start

### Windows (PowerShell)

```powershell
git clone https://github.com/aimmendorf/hermes-bridge.git "$HOME\.gemini\config\plugins\hermes"
cd "$HOME\.gemini\config\plugins\hermes"
.\install.ps1
```

### macOS / Linux

```bash
git clone https://github.com/aimmendorf/hermes-bridge.git ~/.gemini/config/plugins/hermes
cd ~/.gemini/config/plugins/hermes
./install.sh
```

Enable **Hermes Agent** under **Customizations → Plugins** in Antigravity (restart if Antigravity hadn't discovered the new directory yet; subsequent reloads only require toggling the plugin off and back on).

### Moving a Sanitized Hermes Backup to Another Machine

1. **On your source machine**, build the portable plugin `.zip` and export a sanitized backup:

   ```powershell
   # Windows (or use .venv/bin/python on macOS/Linux)
   .venv\Scripts\python.exe scripts\package_plugin.py --export-backup "$HOME\Downloads\hermes-backup.zip"
   ```

   - Plugin archive: `dist/hermes-bridge-v1.4.0.zip`
   - Backup archive: `~/Downloads/hermes-backup.zip` (add `--no-sessions` to omit `state.db`, or `--profiles <name>` to export specific profiles).

2. **On the target machine**, unzip and install (with optional immediate import):

   ```bash
   unzip hermes-bridge-v1.4.0.zip
   cd hermes-bridge-v1.4.0
   ./install.sh --import ~/Downloads/hermes-backup.zip
   ```

   Optional flags for `install.sh`: `--dest <DIR>`, `--import <PATH>`, `--no-sessions`, `--merge`, `--codex`, `--claude-code`, `--both`, `--all`.

## MCP Tools & Resources Reference (`hermes_hub` — 24 Tools, 6 Resources)

| Tool | Purpose |
| :--- | :--- |
| `hermes_dashboard` | Open/refresh the interactive 7-tab GUI (`memory`, `sessions`, `skills`, `boards`, `runtime`, `efficiency`, `backup`) |
| `hermes_get_context` | Read `SOUL.md`, `USER.md`, `MEMORY.md`, char budgets, and duplicate hints |
| `hermes_switch_profile` | Switch active profile and immediately resync synced rule files |
| `hermes_update_memory` | Add/replace/remove/set entries in `memory`, `user`, or `soul` with cap, lock, and backup enforcement |
| `hermes_search_sessions` | Query `state.db` via FTS5 (or list recent sessions) |
| `hermes_get_session` | Read active messages for a specific session ID (`include_tools=False` default, configurable `max_chars`) |
| `hermes_efficiency_report` | Read-only token efficiency scorecard (default 7 days): `state.db` daily/model/session rollups (uncached input/call, cache hit %, paid aux overhead, local offload, leak counters, tool/skill hotspots), `hermes-teammates/data.db` per-role waste, and ProviderRouter weekly subscription burn pace |
| `hermes_session_hygiene` | Read-only bloat report across unarchived sessions (`active_messages`, `active_kb`, `compression_failure_error`, `needs_rollover` flag) |
| `hermes_archive_session` | Soft-archive or restore an exact session ID via canonical `:9120/api/ws` `session.mutate(operation="archive")` (zero direct `state.db` writes) |
| `hermes_list_skills` / `hermes_read_skill` / `hermes_save_skill` | Browse, inspect, and curate `SKILL.md` files |
| `hermes_inspect_boards` | Read-only multi-board view of default `kanban.db`, `kanban/boards/*/kanban.db` (optional `board` filter), `projects.db`, and `cron/jobs.json` |
| `hermes_inspect_backup` | Preview a `.zip`, `.tar.gz`, or folder backup (profiles, sizes, blocked secrets) |
| `hermes_import_backup` | Import a backup from a local path (any size) into `~/.hermes-bridge/data` (or custom target) |
| `hermes_import_backup_upload` | Import a base64-uploaded archive from the GUI (up to 25 MiB) |
| `hermes_export_backup` | Export a sanitized, WAL-safe `.zip` backup |
| `hermes_set_source` | Switch `hermes_home` between a live Hermes directory and an imported backup store |
| `hermes_runtime_status` | Read-only local gateway health, `hermes-teammates/data.db` runs & scorecard, `work/` hygiene, enriched ProviderRouter quotas (binding, effective %, reset countdowns, cooldowns, Bifrost aliases), and bridge jobs |
| `hermes_dispatch` | Send a prompt to a new or existing live Hermes Gateway session (`yolo=False`, busy guard, `idempotency_key` deduplication, automatic `workdir` → `project_id` resolution from `projects.db`, auto-bound `callback_conversation_id`, MCP progress heartbeats) |
| `hermes_wait_job` | Wait asynchronously in the background (`background: "always"`, up to 3600s) over the live WebSocket until a job finishes or hits `awaiting_input`, waking the chat automatically with auto-reconnect and zero polling timers |
| `hermes_job_status` | Foreground status peek or short wait (0..60s) on a dispatched job; surfaces live tool activity, active teammates, `awaiting_input` (`clarify`/`approval` with `v1.1.0` metadata), terminal receipts, and line-clipped output tail |
| `hermes_reply` | Relay an explicit user approval, clarify response, or follow-up turn to a job's session (never auto-approves) |
| `hermes_job_cancel` | Cleanly interrupt an active turn via gateway RPC without killing the gateway PID |

**Read-Only MCP Resources (6):** `ui://hermes/app.html` (MCP App), `hermes://context/soul`, `hermes://context/memory`, `hermes://context/user`, `hermes://runtime/status`, and `hermes://runtime/efficiency` (7-day JSON token efficiency report for the active profile).

**Tool annotation matrix:** read-only (`readOnlyHint=true`, idempotent): `hermes_dashboard`, `hermes_get_context`, `hermes_search_sessions`, `hermes_get_session`, `hermes_list_skills`, `hermes_read_skill`, `hermes_inspect_boards`, `hermes_inspect_backup`, `hermes_runtime_status`, `hermes_session_hygiene`, `hermes_efficiency_report`, `hermes_job_status`, `hermes_wait_job`. Idempotent state changes: `hermes_switch_profile`, `hermes_set_source`, `hermes_archive_session`. Destructive: `hermes_update_memory`, `hermes_save_skill` (overwrites `SKILL.md`, writes timestamped backups), `hermes_import_backup`, `hermes_import_backup_upload`, `hermes_job_cancel` (idempotent). Open-world gateway turns: `hermes_dispatch`, `hermes_reply`. `hermes_export_backup` sets all four hints to `false` (timestamped output, not idempotent).

*(Note: Live Gateway Bridge dispatch/status/reply/cancel is verified on Windows against Hermes Agent `1.0.7`–`1.1.0` via overlapped Named Pipes; POSIX `AF_UNIX` control socket support is implemented for macOS/Linux and should be treated as experimental until verified on your target host.)*

## Using with Codex Desktop or Claude Code

```bash
# Codex Desktop / CLI (macOS / Linux)
./install.sh --codex --import ~/Downloads/hermes-backup.zip

# Claude Code (macOS / Linux)
./install.sh --claude-code

# Windows PowerShell (Antigravity + Claude Code, or -All for all 3 hosts)
.\install.ps1 -ClaudeCode
```

- **`--codex` / `-Codex`** idempotently registers `[mcp_servers.hermes_hub]` in `~/.codex/config.toml`, merges `SessionStart` sync into `~/.codex/hooks.json`, installs `SKILL.md`, syncs a fenced `<!-- HERMES-SYNC:START --> ... <!-- HERMES-SYNC:END -->` block into `~/.codex/AGENTS.md`, and creates `start-hermes-ui.sh` for the loopback-only token-authenticated web GUI.
- **`--claude-code` / `-ClaudeCode`** idempotently registers `mcpServers.hermes_hub` in `~/.claude.json` (preserving all other keys), merges a `SessionStart` hook (`--claude-code`) into `~/.claude/settings.json`, installs `~/.claude/skills/hermes-memory/SKILL.md`, and syncs a fenced `<!-- HERMES-SYNC:START --> ... <!-- HERMES-SYNC:END -->` block into `~/.claude/CLAUDE.md`.

## Running Tests

```powershell
# Windows
.venv\Scripts\python.exe -m unittest discover -s tests -v

# macOS / Linux
.venv/bin/python -m unittest discover -s tests -v
```
