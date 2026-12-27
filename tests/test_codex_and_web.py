"""Tests for Codex Desktop/CLI integration, fenced AGENTS.md sync, and loopback web UI."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import claude_setup  # noqa: E402
import codex_setup  # noqa: E402
import hermes_core  # noqa: E402
import hermes_web  # noqa: E402
import session_start_hook  # noqa: E402


class TestCodexAndWebUI(unittest.TestCase):
    def test_fenced_agents_md_preserves_existing_user_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            agents_path = pathlib.Path(tmp) / "AGENTS.md"
            agents_path.write_text("# My Personal Codex Rules\nKeep diffs small.\n", encoding="utf-8")

            res1 = hermes_core.sync_fenced_agents_md(agents_path, "## Hermes Block v1\nHello")
            self.assertTrue(res1["changed"])
            text1 = agents_path.read_text(encoding="utf-8")
            self.assertIn("# My Personal Codex Rules", text1)
            self.assertIn("Keep diffs small.", text1)
            self.assertIn("<!-- HERMES-SYNC:START -->", text1)
            self.assertIn("## Hermes Block v1", text1)

            # Append trailing content after fence and update fence in-place
            agents_path.write_text(text1 + "\n## Footer Rule\nDo not delete me.\n", encoding="utf-8")
            res2 = hermes_core.sync_fenced_agents_md(agents_path, "## Hermes Block v2\nUpdated")
            self.assertTrue(res2["changed"])
            text2 = agents_path.read_text(encoding="utf-8")
            self.assertIn("# My Personal Codex Rules", text2)
            self.assertIn("## Hermes Block v2", text2)
            self.assertNotIn("## Hermes Block v1", text2)
            self.assertIn("## Footer Rule", text2)
            self.assertIn("Do not delete me.", text2)

            # Idempotent re-sync reports changed=False
            res3 = hermes_core.sync_fenced_agents_md(agents_path, "## Hermes Block v2\nUpdated")
            self.assertFalse(res3["changed"])

    def test_configure_codex_is_idempotent_and_non_destructive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            mock_plugin = tmp_p / "plugin"
            (mock_plugin / "skills" / "hermes-memory").mkdir(parents=True)
            (mock_plugin / "skills" / "hermes-memory" / "SKILL.md").write_text("---\nname: hermes-memory\ndescription: test\n---\n", encoding="utf-8")
            (mock_plugin / "rules").mkdir(parents=True)

            mock_hermes = tmp_p / "hermes_data"
            (mock_hermes / "memories").mkdir(parents=True)
            (mock_hermes / "SOUL.md").write_text("# Test Soul", encoding="utf-8")
            (mock_hermes / "memories" / "MEMORY.md").write_text("Mem 1", encoding="utf-8")
            (mock_hermes / "memories" / "USER.md").write_text("User 1", encoding="utf-8")
            hermes_core.save_bridge_state(
                {"hermes_home": str(mock_hermes), "active_profile": "default", "source_mode": "imported"},
                mock_plugin,
            )

            codex_home = tmp_p / ".codex"
            codex_home.mkdir()
            (codex_home / "config.toml").write_text('model = "gpt-5"\n\n[mcp_servers.other]\ncommand = "echo"\n', encoding="utf-8")
            names = ("hq-spec", "hq-dispatch", "hq-deslop-audit", "extra")
            for name in names:
                src = mock_plugin / "codex_skills" / name / "SKILL.md"
                src.parent.mkdir(parents=True)
                src.write_bytes(name.encode())
            other = {"matcher": "startup", "hooks": [{"type": "command", "command": "echo hi"}]}
            initial = {"existing-hook": True, "hermes-session-sync": {"SessionStart": []},
                       "hooks": {"SessionStart": [other], "Stop": [other]}}
            (codex_home / "hooks.json").write_text(json.dumps(initial), encoding="utf-8")
            (codex_home / "AGENTS.md").write_text("# Existing Codex Instructions\n", encoding="utf-8")

            res = codex_setup.configure_codex(
                plugin_root=mock_plugin,
                codex_home=codex_home,
                python_bin="/opt/hermes/.venv/bin/python",
            )
            self.assertTrue(res["ok"])

            toml_txt = (codex_home / "config.toml").read_text(encoding="utf-8")
            self.assertIn('model = "gpt-5"', toml_txt)
            self.assertIn("[mcp_servers.other]", toml_txt)
            self.assertIn("[mcp_servers.hermes_hub]", toml_txt)
            self.assertIn("tool_timeout_sec = 600", toml_txt)
            self.assertIn("/opt/hermes/.venv/bin/python", toml_txt)

            hooks_obj = json.loads((codex_home / "hooks.json").read_text(encoding="utf-8"))
            script = mock_plugin.resolve() / "scripts" / "session_start_hook.py"
            entry = {"type": "command", "command": f'"/opt/hermes/.venv/bin/python" "{script}" --codex',
                     "timeout": 10, "statusMessage": "Syncing Hermes memory & AGENTS.md..."}
            del initial["hermes-session-sync"]
            initial["hooks"]["SessionStart"].append({"matcher": "startup", "hooks": [entry]})
            self.assertEqual(hooks_obj, initial)
            again = codex_setup.configure_codex(mock_plugin, codex_home, "/opt/hermes/.venv/bin/python")
            self.assertFalse(again["hooks_json"]["changed"])
            self.assertFalse(again["config_toml"]["changed"])

            self.assertTrue((codex_home / "skills" / "hermes-memory" / "SKILL.md").is_file())
            self.assertEqual(res["skill_path"], str(codex_home / "skills/hermes-memory/SKILL.md"))
            expected = [codex_home / "skills" / name / "SKILL.md" for name in names]
            self.assertCountEqual(res["synced_skills"], [res["skill_path"], *map(str, expected)])
            for path in expected:
                self.assertEqual(path.read_bytes(), path.parent.name.encode())
            agents_txt = (codex_home / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("# Existing Codex Instructions", agents_txt)
            self.assertIn("<!-- HERMES-SYNC:START -->", agents_txt)
            self.assertIn("# Test Soul", agents_txt)

            # Antigravity reads its own global rules on every turn. Keep the
            # persona discoverable without injecting its raw text there.
            rule = mock_plugin / "rules" / "AGENTS.md"
            rule_text = rule.read_text(encoding="utf-8")
            self.assertNotIn("# Test Soul", rule_text)
            self.assertIn("hermes_get_context", rule_text)
            self.assertIn("soul.content", rule_text)
            self.assertIn("User 1", rule_text)
            self.assertIn("Mem 1", rule_text)
            ctx = hermes_core.get_context(plugin_root=mock_plugin)
            self.assertEqual(ctx["soul"]["content"], "# Test Soul")
            self.assertFalse(hermes_core.sync_agents_rule(plugin_root=mock_plugin)["changed"])

    def test_codex_updates_existing_command_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "hooks.json"
            sibling = {"type": "command", "command": "python my_session_start_hook.py"}
            old = {"type": "command", "command": r'python "C:\old dir\session_start_hook.py"'}
            group = {"matcher": "startup", "hooks": [sibling, old]}
            path.write_text(json.dumps({"hooks": {"SessionStart": [group]}}), encoding="utf-8")
            args = (path, "new python", "/new/session_start_hook.py")
            self.assertTrue(codex_setup.upsert_codex_hooks_json(*args)["changed"])
            groups = json.loads(path.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
            self.assertEqual(len(groups), 1)
            first, second = groups[0]["hooks"]
            self.assertEqual(first, sibling)
            self.assertEqual(second["command"], '"new python" "/new/session_start_hook.py" --codex')
            self.assertFalse(codex_setup.upsert_codex_hooks_json(*args)["changed"])

    def test_loopback_web_server_auth_and_tool_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            mock_plugin = tmp_p / "plugin"
            (mock_plugin / "ui").mkdir(parents=True)
            (mock_plugin / "ui" / "app.html").write_text(
                (PLUGIN_ROOT / "ui" / "app.html").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            mock_hermes = tmp_p / "hermes_data"
            (mock_hermes / "memories").mkdir(parents=True)
            (mock_hermes / "SOUL.md").write_text("# Web Test Soul", encoding="utf-8")
            (mock_hermes / "memories" / "MEMORY.md").write_text("Web Mem A", encoding="utf-8")
            (mock_hermes / "memories" / "USER.md").write_text("Web User A", encoding="utf-8")
            hermes_core.save_bridge_state(
                {"hermes_home": str(mock_hermes), "active_profile": "default", "source_mode": "imported"},
                mock_plugin,
            )

            server, url, token = hermes_web.create_server(port=0, plugin_root=mock_plugin)
            base = f"http://127.0.0.1:{server.server_address[1]}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # Unauthorized GET / must fail with 401
                with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                    opener.open(f"{base}/")
                self.assertEqual(ctx_err.exception.code, 401)

                # Authorized GET /?token=... serves ui/app.html
                with opener.open(url) as resp:
                    self.assertEqual(resp.status, 200)
                    html = resp.read().decode("utf-8")
                    self.assertIn("<title>Hermes Agent</title>", html)

                # Unauthorized POST /api/tool must fail with 401
                req_unauth = urllib.request.Request(
                    f"{base}/api/tool",
                    data=json.dumps({"name": "hermes_get_context", "arguments": {}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as post_err:
                    opener.open(req_unauth)
                self.assertEqual(post_err.exception.code, 401)

                # Authorized POST /api/tool dispatches hermes_dashboard
                req_ok = urllib.request.Request(
                    f"{base}/api/tool",
                    data=json.dumps({"name": "hermes_dashboard", "arguments": {}}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Hermes-Token": token},
                    method="POST",
                )
                with opener.open(req_ok) as resp:
                    self.assertEqual(resp.status, 200)
                    payload = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(payload["ok"])
                    self.assertEqual(payload["structuredContent"]["context"]["memory"]["entries"], ["Web Mem A"])
                    self.assertIn("Runtime & Jobs", html)

                # Authorized POST /api/tool dispatches hermes_runtime_status
                req_rt = urllib.request.Request(
                    f"{base}/api/tool",
                    data=json.dumps({"name": "hermes_runtime_status", "arguments": {"profile": "default", "limit": 5}}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Hermes-Token": token},
                    method="POST",
                )
                with opener.open(req_rt) as resp:
                    self.assertEqual(resp.status, 200)
                    payload_rt = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(payload_rt["ok"])
                    self.assertEqual(payload_rt["structuredContent"]["profile"], "default")
                    self.assertIn("gateway", payload_rt["structuredContent"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_configure_claude_code_is_idempotent_and_non_destructive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            mock_plugin = tmp_p / "plugin"
            (mock_plugin / "skills" / "hermes-memory").mkdir(parents=True)
            (mock_plugin / "skills" / "hermes-memory" / "SKILL.md").write_text(
                "---\nname: hermes-memory\ndescription: test\n---\n",
                encoding="utf-8",
            )
            (mock_plugin / "rules").mkdir(parents=True)

            mock_hermes = tmp_p / "hermes_data"
            (mock_hermes / "memories").mkdir(parents=True)
            (mock_hermes / "SOUL.md").write_text("# Claude Soul Test", encoding="utf-8")
            (mock_hermes / "memories" / "MEMORY.md").write_text("Claude Mem 1", encoding="utf-8")
            (mock_hermes / "memories" / "USER.md").write_text("Claude User 1", encoding="utf-8")
            hermes_core.save_bridge_state(
                {"hermes_home": str(mock_hermes), "active_profile": "default", "source_mode": "imported"},
                mock_plugin,
            )

            claude_home = tmp_p / ".claude"
            claude_home.mkdir()
            claude_json = tmp_p / ".claude.json"
            claude_json.write_text(
                json.dumps({"existingTopKey": "keep-me", "mcpServers": {"other": {"command": "echo"}}}, indent=2) + "\n",
                encoding="utf-8",
            )
            (claude_home / "settings.json").write_text(
                json.dumps(
                    {
                        "theme": "dark",
                        "hooks": {
                            "SessionStart": [
                                {"matcher": "startup", "hooks": [{"type": "command", "command": "echo hi"}]}
                            ]
                        },
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            (claude_home / "CLAUDE.md").write_text("# My Personal Claude Rules\nKeep edits focused.\n", encoding="utf-8")

            res1 = claude_setup.configure_claude_code(
                plugin_root=mock_plugin,
                claude_home=claude_home,
                claude_json=claude_json,
                python_bin="/opt/hermes/.venv/bin/python",
            )
            self.assertTrue(res1["ok"])
            self.assertTrue(res1["claude_json"]["changed"])
            self.assertTrue(res1["settings_json"]["changed"])

            cj = json.loads(claude_json.read_text(encoding="utf-8"))
            self.assertEqual(cj["existingTopKey"], "keep-me")
            self.assertIn("other", cj["mcpServers"])
            self.assertEqual(cj["mcpServers"]["hermes_hub"]["command"], "/opt/hermes/.venv/bin/python")

            sj = json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(sj["theme"], "dark")
            ss_hooks = sj["hooks"]["SessionStart"]
            self.assertEqual(len(ss_hooks), 2)
            self.assertIn("--claude-code", ss_hooks[1]["hooks"][0]["command"])

            self.assertTrue((claude_home / "skills" / "hermes-memory" / "SKILL.md").is_file())
            claude_md_txt = (claude_home / "CLAUDE.md").read_text(encoding="utf-8")
            self.assertIn("# My Personal Claude Rules", claude_md_txt)
            self.assertIn("<!-- HERMES-SYNC:START -->", claude_md_txt)
            self.assertIn("# Claude Soul Test", claude_md_txt)

            # Antigravity rules/AGENTS.md must still keep SOUL.md out of inline rules
            ag_rule = (mock_plugin / "rules" / "AGENTS.md").read_text(encoding="utf-8")
            self.assertNotIn("# Claude Soul Test", ag_rule)

            # Re-running must be strictly idempotent (no duplicate hooks or diffs)
            res2 = claude_setup.configure_claude_code(
                plugin_root=mock_plugin,
                claude_home=claude_home,
                claude_json=claude_json,
                python_bin="/opt/hermes/.venv/bin/python",
            )
            self.assertFalse(res2["claude_json"]["changed"])
            self.assertFalse(res2["settings_json"]["changed"])
            sj2 = json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(len(sj2["hooks"]["SessionStart"]), 2)

            # Corrupt JSON must raise instead of wiping user config
            bad_json = tmp_p / "corrupt.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(ValueError):
                claude_setup.upsert_claude_mcp_json(bad_json, "/bin/py", "/srv/mcp.py")

    def test_session_start_hook_claude_code_and_codex_output_schema(self) -> None:
        import io
        from unittest import mock

        fake_sync = {"profile": "default", "memory_pct": 97.5, "user_pct": 50.0}
        for flag in ("--claude-code", "--codex"):
            with self.subTest(flag=flag), mock.patch.object(hermes_core, "sync_agents_rule", return_value=fake_sync), \
                    mock.patch.object(sys, "stdout", io.StringIO()) as buf, mock.patch.object(sys, "stdin", io.StringIO()):
                self.assertEqual(session_start_hook.main([flag]), 0)
                parsed = json.loads(buf.getvalue())
                self.assertEqual(set(parsed), {"hookSpecificOutput"})
                self.assertEqual(parsed["hookSpecificOutput"]["hookEventName"], "SessionStart")
                self.assertIn("97.5%", parsed["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()
