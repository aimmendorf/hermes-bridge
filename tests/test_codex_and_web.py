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

import codex_setup  # noqa: E402
import hermes_core  # noqa: E402
import hermes_web  # noqa: E402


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
            (codex_home / "hooks.json").write_text(json.dumps({"existing-hook": {"SessionEnd": []}}), encoding="utf-8")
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
            self.assertIn("/opt/hermes/.venv/bin/python", toml_txt)

            hooks_obj = json.loads((codex_home / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("existing-hook", hooks_obj)
            self.assertIn("hermes-session-sync", hooks_obj)

            self.assertTrue((codex_home / "skills" / "hermes-memory" / "SKILL.md").is_file())
            agents_txt = (codex_home / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("# Existing Codex Instructions", agents_txt)
            self.assertIn("<!-- HERMES-SYNC:START -->", agents_txt)
            self.assertIn("# Test Soul", agents_txt)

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
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
