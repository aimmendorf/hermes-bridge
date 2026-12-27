"""Idempotent Codex Desktop / CLI integration helper (macOS, Linux, Windows).

Safely configures:
1. ~/.codex/config.toml   -> [mcp_servers.hermes_hub]
2. ~/.codex/hooks.json    -> SessionStart hook running session_start_hook.py
3. ~/.codex/skills/       -> hermes-memory and bundled Codex skills
4. bridge_state.json      -> codex_agents_md = ~/.codex/AGENTS.md (fenced sync)
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import shutil
import sys
from typing import Any

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import hermes_core  # noqa: E402


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def upsert_codex_mcp_toml(
    config_toml_path: pathlib.Path,
    python_bin: str,
    mcp_script: str,
    server_name: str = "hermes_hub",
) -> dict[str, Any]:
    """Idempotently add or update [mcp_servers.<server_name>] in config.toml."""
    config_toml_path.parent.mkdir(parents=True, exist_ok=True)
    existing = config_toml_path.read_text(encoding="utf-8") if config_toml_path.exists() else ""

    block = (
        f"[mcp_servers.{server_name}]\n"
        f"command = {_toml_str(python_bin)}\n"
        f"args = [{_toml_str(mcp_script)}]\n"
        f"env = {{ PYTHONIOENCODING = \"utf-8\" }}\n"
        f"tool_timeout_sec = 600\n"
    )

    section_re = re.compile(
        rf"(?ms)^\[mcp_servers\.{re.escape(server_name)}\]\n.*?(?=^\[|\Z)"
    )
    if section_re.search(existing):
        updated = section_re.sub(lambda _: block, existing, count=1)
    else:
        sep = "" if (not existing or existing.endswith("\n\n")) else ("\n" if existing.endswith("\n") else "\n\n")
        updated = f"{existing}{sep}{block}"

    changed = updated != existing
    if changed:
        hermes_core._atomic_write_text(config_toml_path, updated)
    return {"path": str(config_toml_path), "changed": changed}


def upsert_codex_hooks_json(
    hooks_json_path: pathlib.Path,
    python_bin: str,
    hook_script: str,
) -> dict[str, Any]:
    """Merge the Hermes SessionStart hook into ~/.codex/hooks.json without clobbering existing hooks."""
    hooks_json_path.parent.mkdir(parents=True, exist_ok=True)
    existing = hooks_json_path.read_text(encoding="utf-8") if hooks_json_path.exists() else ""
    data = json.loads(existing) if existing.strip() else {}
    data.pop("hermes-session-sync", None)
    groups = data.setdefault("hooks", {}).setdefault("SessionStart", [])
    entry = {
        "type": "command",
        "command": f'"{python_bin}" "{hook_script}" --codex',
        "timeout": 10,
        "statusMessage": "Syncing Hermes memory & AGENTS.md...",
    }
    script = re.compile(r'''(?:^|[\\/\s"'])session_start_hook\.py(?=$|[\s"'])''')
    found = False
    for group in groups:
        for hook in group.get("hooks", []):
            if hook.get("type") == "command" and script.search(hook.get("command", "")):
                hook.update(entry)
                found = True
    if not found:
        groups.append({"matcher": "startup", "hooks": [entry]})
    rendered = json.dumps(data, indent=2) + "\n"
    changed = rendered != existing
    if changed:
        hermes_core._atomic_write_text(hooks_json_path, rendered)
    return {"path": str(hooks_json_path), "changed": changed}


def configure_codex(
    plugin_root: pathlib.Path | None = None,
    codex_home: pathlib.Path | None = None,
    python_bin: str | None = None,
) -> dict[str, Any]:
    root = (plugin_root or PLUGIN_ROOT).resolve()
    c_home = (codex_home or (pathlib.Path.home() / ".codex")).expanduser().resolve()
    c_home.mkdir(parents=True, exist_ok=True)

    if python_bin:
        py = python_bin
    elif sys.platform == "win32":
        py = str(root / ".venv" / "Scripts" / "python.exe")
    else:
        py = str(root / ".venv" / "bin" / "python")

    mcp_script = str(root / "server" / "hermes_mcp.py")
    hook_script = str(root / "scripts" / "session_start_hook.py")

    toml_res = upsert_codex_mcp_toml(c_home / "config.toml", py, mcp_script)
    hooks_res = upsert_codex_hooks_json(c_home / "hooks.json", py, hook_script)

    memory = root / "skills" / "hermes-memory" / "SKILL.md"
    synced_skills = []
    for src in [memory, *sorted((root / "codex_skills").glob("*/SKILL.md"))]:
        if src.is_file():
            dst = c_home / "skills" / src.parent.name / "SKILL.md"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            synced_skills.append(str(dst))

    # Enable fenced AGENTS.md sync into ~/.codex/AGENTS.md
    agents_md = c_home / "AGENTS.md"
    state = hermes_core.load_bridge_state(root)
    state["codex_agents_md"] = str(agents_md)
    hermes_core.save_bridge_state(state, root)
    sync_res = hermes_core.sync_agents_rule(plugin_root=root)

    return {
        "ok": True,
        "codex_home": str(c_home),
        "config_toml": toml_res,
        "hooks_json": hooks_res,
        "skill_path": synced_skills[0] if memory.is_file() else "",
        "synced_skills": synced_skills,
        "agents_sync": sync_res,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Configure Hermes Agent plugin for Codex Desktop/CLI.")
    parser.add_argument("--plugin-root", default=str(PLUGIN_ROOT), help="Installed plugin directory")
    parser.add_argument("--codex-home", default="", help="Codex config directory (default: ~/.codex)")
    parser.add_argument("--python-bin", default="", help="Path to plugin .venv python binary")
    args = parser.parse_args(argv)

    res = configure_codex(
        plugin_root=pathlib.Path(args.plugin_root),
        codex_home=pathlib.Path(args.codex_home) if args.codex_home else None,
        python_bin=args.python_bin or None,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
