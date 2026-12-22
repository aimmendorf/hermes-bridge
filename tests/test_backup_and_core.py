"""End-to-end tests for cross-platform Hermes core, backup export/import, and packaging."""

from __future__ import annotations

import base64
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
import zipfile

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
SERVER_DIR = PLUGIN_ROOT / "server"
for p in (str(SCRIPTS_DIR), str(SERVER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import hermes_backup  # noqa: E402
import hermes_core  # noqa: E402
import package_plugin  # noqa: E402


def _create_mock_state_db(db_path: pathlib.Path, title: str, msg_text: str) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT,
            model TEXT,
            title TEXT,
            cwd TEXT,
            git_branch TEXT,
            started_at REAL,
            last_activity_at REAL,
            message_count INTEGER,
            tool_call_count INTEGER,
            input_tokens INTEGER,
            output_tokens INTEGER,
            hidden INTEGER DEFAULT 0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            role TEXT,
            content TEXT,
            tool_name TEXT,
            timestamp REAL,
            active INTEGER DEFAULT 1
        );
        CREATE VIRTUAL TABLE messages_fts USING fts5(content, content='messages', content_rowid='id');
        """
    )
    conn.execute(
        "INSERT INTO sessions VALUES ('sess-1','cli','gemini-4',?,'/work','main',1700000000,1700000100,1,0,10,20,0)",
        (title,),
    )
    conn.execute(
        "INSERT INTO messages (session_id, role, content, tool_name, timestamp, active) VALUES ('sess-1','user',?,NULL,1700000050,1)",
        (msg_text,),
    )
    conn.execute("INSERT INTO messages_fts(rowid, content) SELECT id, content FROM messages;")
    conn.commit()
    conn.close()


def _create_mock_hermes_home(root: pathlib.Path) -> None:
    # Default profile
    (root / "memories").mkdir(parents=True)
    (root / "SOUL.md").write_text("# Default Soul\n", encoding="utf-8")
    (root / "memories" / "MEMORY.md").write_text("Fact one\n§\nFact two", encoding="utf-8")
    (root / "memories" / "USER.md").write_text("Prefers concise output", encoding="utf-8")

    # Secrets that MUST NEVER be exported or imported
    (root / ".env").write_text("OPENAI_API_KEY=sk-secret-1\n", encoding="utf-8")
    (root / ".env.bak-20261216T055305Z").write_text("OPENAI_API_KEY=sk-secret-2\n", encoding="utf-8")
    (root / "auth.json").write_text('{"token":"super-secret"}', encoding="utf-8")
    (root / "credentials").mkdir()
    (root / "credentials" / "oauth.json").write_text('{"refresh":"secret"}', encoding="utf-8")
    (root / "vault").mkdir()
    (root / "vault" / "keys.pem").write_text("PRIVATE KEY", encoding="utf-8")

    # Named profile: workprof
    prof = root / "profiles" / "workprof"
    (prof / "memories").mkdir(parents=True)
    (prof / "skills" / "productivity" / "demo-skill").mkdir(parents=True)
    (prof / "cron").mkdir(parents=True)
    (prof / "SOUL.md").write_text("# Work Profile Soul\n", encoding="utf-8")
    (prof / "memories" / "MEMORY.md").write_text("Work memory alpha\n§\nWork memory beta", encoding="utf-8")
    (prof / "memories" / "USER.md").write_text("Work user pref", encoding="utf-8")
    (prof / "skills" / "productivity" / "demo-skill" / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: A portable test skill\n---\n\n# Demo\n",
        encoding="utf-8",
    )
    (prof / "cron" / "jobs.json").write_text(
        json.dumps({"jobs": [{"id": "j1", "name": "Daily Check", "schedule": "0 9 * * *", "enabled": True}]}),
        encoding="utf-8",
    )
    (prof / ".env.bak-1").write_text("SECRET=should-not-export\n", encoding="utf-8")
    _create_mock_state_db(prof / "state.db", "Migration Planning", "We decided to package the Hermes plugin for macOS.")


class TestHermesPortableBackup(unittest.TestCase):
    def test_export_and_import_roundtrip_strips_all_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            src_home = tmp_p / "src_hermes"
            _create_mock_hermes_home(src_home)

            export_zip = tmp_p / "out" / "hermes-export.zip"
            exp = hermes_backup.export_backup(
                output_path=export_zip,
                hermes_home=src_home,
                plugin_root=tmp_p / "src_plugin",
            )
            self.assertTrue(exp["ok"])
            self.assertTrue(export_zip.is_file())

            with zipfile.ZipFile(export_zip, "r") as zf:
                names = zf.namelist()
            for forbidden in (".env", "auth.json", "credentials", "vault", "keys.pem", "-wal", "-shm"):
                self.assertFalse(
                    any(forbidden in n for n in names),
                    f"Forbidden secret/temp '{forbidden}' leaked into export: {names}",
                )
            self.assertIn(hermes_backup.MANIFEST_FILENAME, names)
            self.assertIn("profiles/workprof/state.db", names)

            # Inspect before import
            insp = hermes_backup.inspect_backup(export_zip)
            self.assertEqual(insp["kind"], "zip")
            self.assertEqual([p["name"] for p in insp["profiles"]], ["default", "workprof"])
            self.assertEqual(insp["blocked_secret_count"], 0)

            # Import into a fresh simulated Mac plugin root
            mac_plugin = tmp_p / "mac_plugin"
            mac_plugin.mkdir()
            mac_store = tmp_p / "mac_imported_data"
            imp = hermes_backup.import_backup(
                source_path=export_zip,
                target_dir=mac_store,
                activate=True,
                plugin_root=mac_plugin,
            )
            self.assertTrue(imp["ok"])
            self.assertTrue((mac_plugin / "bridge_state.json").is_file())
            self.assertTrue((mac_plugin / "rules" / "AGENTS.md").is_file())

            # Verify FTS5 session search works on the imported state.db!
            sess = hermes_core.search_sessions(
                query="macOS",
                profile="workprof",
                hermes_home=mac_store,
                plugin_root=mac_plugin,
            )
            self.assertEqual(len(sess["sessions"]), 1)
            self.assertEqual(sess["sessions"][0]["title"], "Migration Planning")

            # Verify skills & boards work on imported store
            skills = hermes_core.list_skills(profile="workprof", hermes_home=mac_store, plugin_root=mac_plugin)
            self.assertEqual(skills["total"], 1)
            self.assertEqual(skills["skills"][0]["name"], "demo-skill")

            boards = hermes_core.inspect_boards(profile="workprof", hermes_home=mac_store, plugin_root=mac_plugin)
            self.assertEqual(len(boards["cron_jobs"]), 1)

    def test_raw_unfiltered_zip_blocks_secrets_and_traversal_and_handles_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            raw_zip = tmp_p / "raw_hermes_backup.zip"
            with zipfile.ZipFile(raw_zip, "w") as zf:
                zf.writestr("hermes-snapshot/SOUL.md", "# Wrapped Soul\n")
                zf.writestr("hermes-snapshot/memories/MEMORY.md", "Portable fact A")
                zf.writestr("hermes-snapshot/.env", "API_KEY=secret")
                zf.writestr("hermes-snapshot/.env.bak-123", "API_KEY=old-secret")
                zf.writestr("hermes-snapshot/auth.json", '{"key":"secret"}')
                zf.writestr("hermes-snapshot/credentials/token.json", '{"t":1}')
                zf.writestr("../evil_escape.txt", "pwned")

            insp = hermes_backup.inspect_backup(raw_zip)
            self.assertEqual(insp["wrapper_prefix"], "hermes-snapshot")
            self.assertEqual(insp["blocked_secret_count"], 4)
            self.assertEqual(insp["skipped_traversal_count"], 1)

            dest = tmp_p / "dest_store"
            plugin = tmp_p / "plugin"
            plugin.mkdir()
            b64 = base64.b64encode(raw_zip.read_bytes()).decode("ascii")
            res = hermes_backup.import_backup_bytes(
                filename="raw_hermes_backup.zip",
                data_base64=b64,
                target_dir=dest,
                activate=True,
                plugin_root=plugin,
            )
            self.assertTrue(res["ok"])
            self.assertTrue((dest / "SOUL.md").is_file())
            self.assertTrue((dest / "memories" / "MEMORY.md").is_file())
            self.assertFalse((dest / ".env").exists())
            self.assertFalse((dest / ".env.bak-123").exists())
            self.assertFalse((dest / "auth.json").exists())
            self.assertFalse((dest / "credentials").exists())
            self.assertFalse((tmp_p / "evil_escape.txt").exists())

    def test_uninitialized_fresh_install_does_not_crash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            plugin = tmp_p / "fresh_mac_plugin"
            plugin.mkdir()
            missing_home = tmp_p / "does_not_exist_yet"
            ctx = hermes_core.get_context(hermes_home=missing_home, plugin_root=plugin)
            self.assertFalse(ctx["initialized"])
            self.assertEqual(ctx["profiles"], [])
            self.assertEqual(ctx["memory"]["entries"], [])

    def test_package_plugin_creates_clean_cross_platform_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_zip = pathlib.Path(tmp) / "plugin-dist.zip"
            res = package_plugin.package_plugin(output_path=out_zip, plugin_root=PLUGIN_ROOT)
            self.assertTrue(res["ok"])
            self.assertTrue(out_zip.is_file())

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = zf.namelist()
            # Must contain core portable files
            for req in ("plugin.json", "LICENSE", "install.sh", "install.ps1", "requirements.txt", "server/hermes_mcp.py", "scripts/hermes_backup.py", "ui/app.html"):
                self.assertTrue(any(n.endswith("/" + req) for n in names), f"Missing {req} in package")
            # Must NOT contain machine-specific or personal runtime files
            for excl in (".venv/", "backups/", "data/", "jobs.db", "bridge_state.json", "rules/AGENTS.md", ".git/", "__pycache__/", "mcp_config.json", "hooks.json"):
                self.assertFalse(any(excl in n for n in names), f"Unexpected local file '{excl}' in package")


if __name__ == "__main__":
    unittest.main()
