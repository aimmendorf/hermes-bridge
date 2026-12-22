# Hermes Bridge

A cross-platform MCP bridge for **Hermes Agent** — packaged as a native **Google Antigravity** plugin (MCP server, MCP App side-pane GUI, SessionStart hook, and skill) with built-in **OpenAI Codex Desktop / CLI** support, working with both a live local Hermes installation (Windows, macOS, Linux) **and** standalone imported Hermes backups.

## Features

- **Live Gateway Bridge (`scripts/hermes_gateway_pipe.py`, `scripts/hermes_gateway_ws.py`, `scripts/hermes_jobs.py`)**
  - Dispatches turns, polls status, relays explicit user `clarify` / `approval` responses, and cancels active runs directly through your running local Hermes Desktop Gateway (`ws://127.0.0.1:9120/api/ws`)—without spawning competing `hermes chat -q` subprocesses.
  - Authenticates via OS-ACL local control pipe/socket single-use tickets (`\\.\pipe\hermes-gateway-<hash>` with same-user SID + elevation check on Windows; `AF_UNIX` on POSIX)—**zero secrets or tokens read from disk**.
  - Hard-enforces `yolo=False` (never auto-approves proposals), per-session busy guards, `idempotency_key` deduplication, secret redaction, loopback `proxy=None`, anti-recursion worker blocking, and Desktop/Mobile live sync (`session.detach` without closing sessions).
  - Tracks dispatch receipts in a gitignored plugin-local SQLite WAL store (`data/jobs.db`), keeping Hermes's own `state.db`, `kanban.db`, `projects.db`, and `hermes-teammates/data.db` strictly read-only (`?mode=ro`).
- **Always-On Persona & Memory Sync (`rules/AGENTS.md` + `hooks.json`)**
  - Automatically syncs the active profile's `SOUL.md`, `USER.md`, and `MEMORY.md` into `rules/AGENTS.md` on `SessionStart` and whenever you switch profiles, edit memory, or import a backup.
- **Interactive Side-Pane GUI (`ui/app.html`)**
  - Five tabs rendered natively inside Antigravity via `@modelcontextprotocol/ext-apps`:
    - **Memory & Soul** — View/edit `MEMORY.md` (2,200-char cap), `USER.md` (1,375-char cap), and `SOUL.md` with live character-budget meters, duplicate-entry hints, and one-click *Attach to Chat*.
    - **Sessions** — Read-only SQLite FTS5 full-text search across `state.db` transcripts.
    - **Skills** — Browse, filter (custom/bundled/category), inspect, and attach Hermes `SKILL.md` playbooks.
    - **Kanban & Cron** — Read-only view of `kanban.db`, `projects.db`, and `cron/jobs.json`.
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
├── plugin.json                      # Antigravity plugin manifest (v1.2.0)
├── LICENSE                          # MIT License
├── requirements.txt                 # mcp>=2.0.0,<3.0.0 and websockets>=15.0,<17.0
├── install.sh                       # macOS / Linux installer (creates .venv, mcp_config.json, hooks.json)
├── install.ps1                      # Windows PowerShell installer
├── assets/logo.svg                  # Plugin icon
├── server/hermes_mcp.py             # MCP server & MCP App host (hermes_hub, 19 tools)
├── scripts/
│   ├── hermes_core.py               # Profile, memory, FTS5 session, skills, boards & AGENTS.md sync
│   ├── hermes_backup.py             # Secret-safe export, inspect, and import engine
│   ├── hermes_gateway_pipe.py       # OS-ACL Windows Named Pipe / POSIX socket ticket client
│   ├── hermes_gateway_ws.py         # Async canonical hermes-gateway-v1 WebSocket bridge
│   ├── hermes_jobs.py               # Plugin-local SQLite WAL job store & idempotency/busy guards
│   ├── hermes_runtime.py            # Read-only gateway, teammates ledger, work/ hygiene & quota inspector
│   ├── hermes_web.py                # Loopback token-authenticated web GUI (for Codex)
│   ├── codex_setup.py               # Idempotent Codex Desktop/CLI configurator
│   ├── package_plugin.py            # Builds clean distributable plugin .zip (and optional backup .zip)
│   └── session_start_hook.py        # Antigravity SessionStart hook
├── skills/hermes-memory/SKILL.md    # Agent guidance for all hermes_hub tools
├── ui/app.html                      # Single-file MCP App dashboard
└── tests/
    ├── test_backup_and_core.py
    ├── test_codex_and_web.py
    └── test_gateway_bridge.py
```

Machine-specific runtime files (`.venv/`, `backups/`, `data/`, `bridge_state.json`, `mcp_config.json`, `hooks.json`, generated `rules/AGENTS.md`, `dist/`, `imported_data/`) are `.gitignore`d and excluded from portable packages.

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

   - Plugin archive: `dist/hermes-bridge-v1.2.0.zip`
   - Backup archive: `~/Downloads/hermes-backup.zip` (add `--no-sessions` to omit `state.db`, or `--profiles <name>` to export specific profiles).

2. **On the target machine**, unzip and install (with optional immediate import):

   ```bash
   unzip hermes-bridge-v1.2.0.zip
   cd hermes-bridge-v1.2.0
   ./install.sh --import ~/Downloads/hermes-backup.zip
   ```

   Optional flags for `install.sh`: `--dest <DIR>`, `--import <PATH>`, `--no-sessions`, `--merge`, `--codex`, `--both`.

## MCP Tools Reference (`hermes_hub` — 19 Tools)

| Tool | Purpose |
| :--- | :--- |
| `hermes_dashboard` | Open/refresh the interactive side-pane GUI (`memory`, `sessions`, `skills`, `boards`, `backup`) |
| `hermes_get_context` | Read `SOUL.md`, `USER.md`, `MEMORY.md`, char budgets, and duplicate hints |
| `hermes_switch_profile` | Switch active profile and immediately resync `rules/AGENTS.md` |
| `hermes_update_memory` | Add/replace/remove/set entries in `memory`, `user`, or `soul` with cap, lock, and backup enforcement |
| `hermes_search_sessions` | Query `state.db` via FTS5 (or list recent sessions) |
| `hermes_get_session` | Read active messages for a specific session ID |
| `hermes_list_skills` / `hermes_read_skill` / `hermes_save_skill` | Browse, inspect, and curate `SKILL.md` files |
| `hermes_inspect_boards` | Read-only view of `kanban.db`, `projects.db`, and `cron/jobs.json` |
| `hermes_inspect_backup` | Preview a `.zip`, `.tar.gz`, or folder backup (profiles, sizes, blocked secrets) |
| `hermes_import_backup` | Import a backup from a local path (any size) into `~/.hermes-bridge/data` (or custom target) |
| `hermes_import_backup_upload` | Import a base64-uploaded archive from the GUI (up to 25 MiB) |
| `hermes_export_backup` | Export a sanitized, WAL-safe `.zip` backup |
| `hermes_set_source` | Switch `hermes_home` between a live Hermes directory and an imported backup store |
| `hermes_runtime_status` | Read-only local gateway health, `hermes-teammates/data.db` runs & scorecard, `work/` hygiene, optional quota snapshot, and bridge jobs |
| `hermes_dispatch` | Send a prompt to a new or existing live Hermes Gateway session (`yolo=False`, busy guard, `idempotency_key` deduplication) |
| `hermes_job_status` | Poll or wait (0..60s) on a dispatched job; surfaces `awaiting_input` (`clarify`/`approval`), terminal receipts, and bounded output tail |
| `hermes_reply` | Relay an explicit user approval, clarify response, or follow-up turn to a job's session (never auto-approves) |
| `hermes_job_cancel` | Cleanly interrupt an active turn via gateway RPC without killing the gateway PID |

*(Note: Live Gateway Bridge dispatch/status/reply/cancel is verified on Windows against Hermes Agent `1.0.7` via overlapped Named Pipes; POSIX `AF_UNIX` control socket support is implemented for macOS/Linux and should be treated as experimental until verified on your target host.)*

## Using with Codex Desktop on macOS

```bash
unzip hermes-bridge-v1.2.0.zip
cd hermes-bridge-v1.2.0
./install.sh --codex --import ~/Downloads/hermes-backup.zip
```

`--codex` idempotently registers `[mcp_servers.hermes_hub]` in `~/.codex/config.toml`, merges `SessionStart` sync into `~/.codex/hooks.json`, installs `SKILL.md`, syncs a fenced `<!-- HERMES-SYNC:START --> ... <!-- HERMES-SYNC:END -->` block into `~/.codex/AGENTS.md`, and creates `start-hermes-ui.sh` for the loopback-only token-authenticated web GUI.

## Running Tests

```powershell
# Windows
.venv\Scripts\python.exe -m unittest discover -s tests -v

# macOS / Linux
.venv/bin/python -m unittest discover -s tests -v
```
