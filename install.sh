#!/usr/bin/env bash
set -euo pipefail

# Portable installer for the Hermes Bridge plugin (macOS / Linux).
# Supports Antigravity (default), Codex (--codex), Claude Code (--claude-code),
# Antigravity + Codex (--both), or all three hosts (--all).
# Usage:
#   ./install.sh
#   ./install.sh --codex
#   ./install.sh --claude-code
#   ./install.sh --both --import ~/Downloads/hermes-backup.zip
#   ./install.sh --all
#   ./install.sh --import ~/Downloads/hermes-backup.zip --no-sessions
#   ./install.sh --dest ~/.gemini/config/plugins/hermes

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST_DIR="${HOME}/.gemini/config/plugins/hermes"
DEST_EXPLICIT="0"
IMPORT_PATH=""
INCLUDE_SESSIONS="1"
IMPORT_MODE="replace"
INSTALL_CODEX="0"
INSTALL_CLAUDE="0"
INSTALL_ANTIGRAVITY="1"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dest)
      DEST_DIR="$2"
      DEST_EXPLICIT="1"
      shift 2
      ;;
    --import)
      IMPORT_PATH="$2"
      shift 2
      ;;
    --no-sessions)
      INCLUDE_SESSIONS="0"
      shift
      ;;
    --merge)
      IMPORT_MODE="merge"
      shift
      ;;
    --codex)
      INSTALL_CODEX="1"
      INSTALL_ANTIGRAVITY="0"
      shift
      ;;
    --claude-code)
      INSTALL_CLAUDE="1"
      INSTALL_ANTIGRAVITY="0"
      shift
      ;;
    --both)
      INSTALL_CODEX="1"
      INSTALL_ANTIGRAVITY="1"
      shift
      ;;
    --all)
      INSTALL_CODEX="1"
      INSTALL_CLAUDE="1"
      INSTALL_ANTIGRAVITY="1"
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [--codex | --claude-code | --both | --all] [--dest DIR] [--import BACKUP_PATH] [--no-sessions] [--merge]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

if [[ "${DEST_EXPLICIT}" == "0" && "${INSTALL_ANTIGRAVITY}" == "0" ]]; then
  if [[ "${INSTALL_CODEX}" == "1" && "${INSTALL_CLAUDE}" == "0" ]]; then
    DEST_DIR="${HOME}/.codex/plugins/hermes"
  elif [[ "${INSTALL_CLAUDE}" == "1" && "${INSTALL_CODEX}" == "0" ]]; then
    DEST_DIR="${HOME}/.claude/plugins/hermes"
  fi
fi

echo "==> Installing Hermes Agent Antigravity plugin to: ${DEST_DIR}"
mkdir -p "${DEST_DIR}"

if [[ "${SCRIPT_DIR}" != "${DEST_DIR}" ]]; then
  for item in plugin.json README.md requirements.txt install.sh install.ps1 assets scripts server sidecars skills ui; do
    if [[ -e "${SCRIPT_DIR}/${item}" ]]; then
      rm -rf "${DEST_DIR}/${item}"
      cp -R "${SCRIPT_DIR}/${item}" "${DEST_DIR}/${item}"
    fi
  done
  chmod +x "${DEST_DIR}/install.sh"
fi

# 1. Create Python virtual environment
VENV_DIR="${DEST_DIR}/.venv"
PYTHON_BIN="${VENV_DIR}/bin/python"

if command -v uv >/dev/null 2>&1; then
  echo "==> Creating .venv with uv..."
  uv venv "${VENV_DIR}" --python 3.12 >/dev/null 2>&1 || uv venv "${VENV_DIR}"
  uv pip install --python "${PYTHON_BIN}" -r "${DEST_DIR}/requirements.txt"
else
  PY3="$(command -v python3 || true)"
  if [[ -z "${PY3}" ]]; then
    echo "Error: python3 (or uv) is required. Install Python 3.10+ or uv first." >&2
    exit 1
  fi
  echo "==> Creating .venv with ${PY3}..."
  "${PY3}" -m venv "${VENV_DIR}"
  "${PYTHON_BIN}" -m pip install --upgrade pip >/dev/null
  "${PYTHON_BIN}" -m pip install -r "${DEST_DIR}/requirements.txt"
fi

# 2. Generate OS-specific mcp_config.json, hooks.json, and sidecar.json
cat > "${DEST_DIR}/mcp_config.json" <<EOF
{
  "mcpServers": {
    "hub": {
      "command": "${PYTHON_BIN}",
      "args": ["\${PLUGIN_ROOT}/server/hermes_mcp.py"],
      "timeoutSeconds": 3600,
      "tools": {
        "hermes_wait_job": {
          "background": "always"
        }
      },
      "env": {
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
EOF

cat > "${DEST_DIR}/hooks.json" <<EOF
{
  "hermes-session-sync": {
    "SessionStart": [
      {
        "type": "command",
        "command": ".venv/bin/python scripts/session_start_hook.py",
        "timeout": 10
      }
    ]
  },
  "hermes-bridge-events": {
    "PreToolUse": [
      {
        "matcher": "call_mcp_tool|mcp_hermes_hub_hermes_dispatch|mcp_hermes_hub_hermes_reply|hermes_dispatch|hermes_reply",
        "hooks": [
          {
            "type": "command",
            "command": ".venv/bin/python scripts/bridge_hooks.py pre-tool-use",
            "timeout": 5
          }
        ]
      }
    ],
    "PreInvocation": [
      {
        "type": "command",
        "command": ".venv/bin/python scripts/bridge_hooks.py pre-invocation",
        "timeout": 5
      }
    ]
  }
}
EOF

mkdir -p "${DEST_DIR}/sidecars/hermes-events"
cat > "${DEST_DIR}/sidecars/hermes-events/sidecar.json" <<EOF
{
  "display_name": "Hermes Bridge Events",
  "description": "Bidirectional event-driven push bridge between the local Hermes Gateway and Antigravity via agentapi.",
  "command": "${PYTHON_BIN}",
  "args": ["run_sidecar.py"],
  "restart_policy": "on-failure",
  "env": {
    "PYTHONIOENCODING": "utf-8"
  }
}
EOF

# 3. Optional immediate backup import
if [[ -n "${IMPORT_PATH}" ]]; then
  echo "==> Importing Hermes backup from: ${IMPORT_PATH}"
  "${PYTHON_BIN}" - "${DEST_DIR}" "${IMPORT_PATH}" "${INCLUDE_SESSIONS}" "${IMPORT_MODE}" <<'PYEOF'
import json, pathlib, sys
plugin_root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(plugin_root / "scripts"))
import hermes_backup
res = hermes_backup.import_backup(
    source_path=sys.argv[2],
    include_sessions=(sys.argv[3] == "1"),
    mode=sys.argv[4],
    activate=True,
    plugin_root=plugin_root,
)
print(json.dumps(res["import_record"], indent=2))
PYEOF
fi

# 4. Write convenient loopback UI launcher (for Codex in-app browser)
cat > "${DEST_DIR}/start-hermes-ui.sh" <<EOF
#!/usr/bin/env bash
exec "${PYTHON_BIN}" "${DEST_DIR}/scripts/hermes_web.py" "\$@"
EOF
chmod +x "${DEST_DIR}/start-hermes-ui.sh"

# 5. Optional Codex Desktop / CLI wiring
if [[ "${INSTALL_CODEX}" == "1" ]]; then
  echo "==> Configuring Codex Desktop/CLI (~/.codex/config.toml, hooks.json, skills, AGENTS.md)..."
  "${PYTHON_BIN}" "${DEST_DIR}/scripts/codex_setup.py" --plugin-root "${DEST_DIR}" --python-bin "${PYTHON_BIN}"
fi

# 6. Optional Claude Code wiring
if [[ "${INSTALL_CLAUDE}" == "1" ]]; then
  echo "==> Configuring Claude Code (~/.claude.json, ~/.claude/settings.json, skills, CLAUDE.md)..."
  "${PYTHON_BIN}" "${DEST_DIR}/scripts/claude_setup.py" --plugin-root "${DEST_DIR}" --python-bin "${PYTHON_BIN}"
fi

echo ""
if [[ "${INSTALL_ANTIGRAVITY}" == "1" ]]; then
  echo "Done! Next steps in Antigravity:"
  echo "  1. Open Antigravity (restart if it was already running)."
  echo "  2. Enable the 'Hermes Agent' plugin under Customizations -> Plugins."
  echo "  3. Open the Hermes side-pane GUI (or ask: 'Open the Hermes dashboard')."
  if [[ -z "${IMPORT_PATH}" ]]; then
    echo "  4. In the Hermes GUI, open the 'Backup / Import' tab to import a Hermes backup."
  fi
fi
if [[ "${INSTALL_CODEX}" == "1" ]]; then
  echo ""
  echo "Done! Next steps in Codex Desktop (macOS):"
  echo "  1. Restart Codex Desktop so it loads [mcp_servers.hermes_hub] and ~/.codex/AGENTS.md."
  echo "  2. Start the side-pane web dashboard and open the printed URL in Codex's in-app browser:"
  echo "       ${DEST_DIR}/start-hermes-ui.sh"
fi
if [[ "${INSTALL_CLAUDE}" == "1" ]]; then
  echo ""
  echo "Done! Next steps in Claude Code:"
  echo "  1. Start a new Claude Code session so it loads mcpServers.hermes_hub and ~/.claude/CLAUDE.md."
  echo "  2. Optionally start the local web dashboard:"
  echo "       ${DEST_DIR}/start-hermes-ui.sh"
fi
