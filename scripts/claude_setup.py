"""Idempotent Claude Code integration helper (Windows, macOS, Linux).

Safely configures user-scope Hermes Bridge integration without clobbering existing
Claude Code settings, hooks, MCP servers, or CLAUDE.md notes:
1. ~/.claude.json                           -> mcpServers.hermes_hub
2. ~/.claude/settings.json                  -> hooks.SessionStart (session_start_hook.py --claude-code)
3. ~/.claude/skills/hermes-memory/SKILL.md  -> shared bridge skill
4. bridge_state.json + ~/.claude/CLAUDE.md  -> fenced HERMES-SYNC block
"""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import sys
from typing import Any

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import hermes_core  # noqa: E402


def _load_json_dict(path: pathlib.Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    loaded = json.loads(raw)
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return loaded


def upsert_claude_mcp_json(
    claude_json_path: pathlib.Path,
    python_bin: str,
    mcp_script: str,
    server_name: str = "hermes_hub",
) -> dict[str, Any]:
    """Idempotently register `mcpServers.<server_name>` in `~/.claude.json` without reading or altering other keys."""
    claude_json_path.parent.mkdir(parents=True, exist_ok=True)
    data = _load_json_dict(claude_json_path)

    mcp_servers = data.get("mcpServers")
    if mcp_servers is None:
        mcp_servers = {}
        data["mcpServers"] = mcp_servers
    elif not isinstance(mcp_servers, dict):
        raise ValueError(f"Expected 'mcpServers' in {claude_json_path} to be a JSON object")

    desired = {
        "command": python_bin,
        "args": [mcp_script],
        "env": {"PYTHONIOENCODING": "utf-8"},
    }
    changed = mcp_servers.get(server_name) != desired
    if changed:
        mcp_servers[server_name] = desired
        hermes_core._atomic_write_text(
            claude_json_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        )
    return {
        "path": str(claude_json_path),
        "server_name": server_name,
        "changed": changed,
    }


def _is_hermes_hook_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    hooks = entry.get("hooks")
    if isinstance(hooks, list):
        for h in hooks:
            if isinstance(h, dict) and "session_start_hook.py" in str(h.get("command") or ""):
                return True
    if "session_start_hook.py" in str(entry.get("command") or ""):
        return True
    return False


def upsert_claude_hooks_settings(
    settings_json_path: pathlib.Path,
    python_bin: str,
    hook_script: str,
) -> dict[str, Any]:
    """Idempotently merge the Hermes `SessionStart` hook into `~/.claude/settings.json`."""
    settings_json_path.parent.mkdir(parents=True, exist_ok=True)
    data = _load_json_dict(settings_json_path)

    hooks_root = data.get("hooks")
    if hooks_root is None:
        hooks_root = {}
        data["hooks"] = hooks_root
    elif not isinstance(hooks_root, dict):
        raise ValueError(f"Expected 'hooks' in {settings_json_path} to be a JSON object")

    session_start = hooks_root.get("SessionStart")
    if session_start is None:
        session_start = []
        hooks_root["SessionStart"] = session_start
    elif not isinstance(session_start, list):
        raise ValueError(f"Expected 'hooks.SessionStart' in {settings_json_path} to be a JSON array")

    desired_entry = {
        "matcher": "startup|resume",
        "hooks": [
            {
                "type": "command",
                "command": f'"{python_bin}" "{hook_script}" --claude-code',
                "timeout": 10,
            }
        ],
    }

    existing_raw = settings_json_path.read_text(encoding="utf-8") if settings_json_path.exists() else ""
    replaced = False
    new_list: list[Any] = []
    for item in session_start:
        if _is_hermes_hook_entry(item):
            if not replaced:
                new_list.append(desired_entry)
                replaced = True
        else:
            new_list.append(item)
    if not replaced:
        new_list.append(desired_entry)
    hooks_root["SessionStart"] = new_list

    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    changed = rendered != existing_raw
    if changed:
        hermes_core._atomic_write_text(settings_json_path, rendered)
    return {"path": str(settings_json_path), "changed": changed}


def configure_claude_code(
    plugin_root: pathlib.Path | None = None,
    claude_home: pathlib.Path | None = None,
    claude_json: pathlib.Path | None = None,
    python_bin: str | None = None,
) -> dict[str, Any]:
    root = (plugin_root or PLUGIN_ROOT).resolve()
    c_home = (claude_home or (pathlib.Path.home() / ".claude")).expanduser().resolve()
    c_home.mkdir(parents=True, exist_ok=True)
    c_json = (claude_json or (pathlib.Path.home() / ".claude.json")).expanduser().resolve()

    if python_bin:
        py = python_bin
    elif sys.platform == "win32":
        py = str(root / ".venv" / "Scripts" / "python.exe")
    else:
        py = str(root / ".venv" / "bin" / "python")

    mcp_script = str(root / "server" / "hermes_mcp.py")
    hook_script = str(root / "scripts" / "session_start_hook.py")

    mcp_res = upsert_claude_mcp_json(c_json, py, mcp_script)
    hooks_res = upsert_claude_hooks_settings(c_home / "settings.json", py, hook_script)

    # Copy skill into ~/.claude/skills/hermes-memory/SKILL.md
    src_skill = root / "skills" / "hermes-memory" / "SKILL.md"
    dst_skill = c_home / "skills" / "hermes-memory" / "SKILL.md"
    skill_copied = False
    if src_skill.is_file():
        dst_skill.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_skill, dst_skill)
        skill_copied = True

    # Enable fenced CLAUDE.md sync into ~/.claude/CLAUDE.md
    claude_md = c_home / "CLAUDE.md"
    state = hermes_core.load_bridge_state(root)
    state["claude_md"] = str(claude_md)
    hermes_core.save_bridge_state(state, root)
    sync_res = hermes_core.sync_agents_rule(plugin_root=root)

    return {
        "ok": True,
        "claude_home": str(c_home),
        "claude_json": mcp_res,
        "settings_json": hooks_res,
        "skill_path": str(dst_skill) if skill_copied else "",
        "claude_md_sync": sync_res.get("claude_md"),
        "agents_sync": sync_res,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Configure Hermes Bridge for Claude Code.")
    parser.add_argument("--plugin-root", default=str(PLUGIN_ROOT), help="Installed plugin directory")
    parser.add_argument("--claude-home", default="", help="Claude config directory (default: ~/.claude)")
    parser.add_argument("--claude-json", default="", help="Claude MCP config file (default: ~/.claude.json)")
    parser.add_argument("--python-bin", default="", help="Path to plugin .venv python binary")
    args = parser.parse_args(argv)

    res = configure_claude_code(
        plugin_root=pathlib.Path(args.plugin_root),
        claude_home=pathlib.Path(args.claude_home) if args.claude_home else None,
        claude_json=pathlib.Path(args.claude_json) if args.claude_json else None,
        python_bin=args.python_bin or None,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
