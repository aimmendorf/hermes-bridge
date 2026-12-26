"""End-to-end tests for cross-platform Hermes core, backup export/import, and packaging."""

from __future__ import annotations

import ast
import base64
import contextlib
import io
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import tokenize
import unittest
import zipfile
from unittest import mock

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


TOOL_COUNT = 24
HINT_FIELDS = ("read_only_hint", "destructive_hint", "idempotent_hint", "open_world_hint")
HINT_ALIASES = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
_RO = (True, False, True, False)

# (readOnlyHint, destructiveHint, idempotentHint, openWorldHint) audited against handler side effects.
EXPECTED_TOOL_HINTS: dict[str, tuple[bool, bool, bool, bool]] = {
    "hermes_dashboard": _RO,
    "hermes_get_context": _RO,
    "hermes_switch_profile": (False, False, True, False),
    "hermes_update_memory": (False, True, False, False),
    "hermes_search_sessions": _RO,
    "hermes_get_session": _RO,
    "hermes_list_skills": _RO,
    "hermes_read_skill": _RO,
    # Overwrites SKILL.md and writes a fresh timestamped backup (pruning old ones) per call.
    "hermes_save_skill": (False, True, False, False),
    "hermes_inspect_boards": _RO,
    "hermes_inspect_backup": _RO,
    "hermes_import_backup": (False, True, False, False),
    "hermes_import_backup_upload": (False, True, False, False),
    # Default output filename is timestamped, so repeated calls are not idempotent.
    "hermes_export_backup": (False, False, False, False),
    "hermes_set_source": (False, False, True, False),
    "hermes_runtime_status": _RO,
    "hermes_session_hygiene": _RO,
    "hermes_efficiency_report": _RO,
    "hermes_archive_session": (False, False, True, False),
    "hermes_dispatch": (False, False, False, True),
    "hermes_job_status": _RO,
    "hermes_wait_job": _RO,
    "hermes_reply": (False, False, False, True),
    # Interrupts an in-flight turn (not additive); re-cancelling a terminal job is a no-op.
    "hermes_job_cancel": (False, True, True, False),
}


@contextlib.contextmanager
def _isolated_bridge(tmp_p: pathlib.Path, hermes_home: pathlib.Path):
    """Redirect every plugin/home/state/rules/backup root to temp paths (no live access)."""
    import hermes_mcp

    plugin = tmp_p / "isolated_plugin"
    plugin.mkdir(parents=True, exist_ok=True)
    fake_user_home = tmp_p / "isolated_user_home"
    fake_user_home.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ, {"HERMES_HOME": str(hermes_home)}))
        for attr, value in (
            ("PLUGIN_ROOT", plugin),
            ("BRIDGE_STATE_PATH", plugin / "bridge_state.json"),
            ("RULES_AGENTS_PATH", plugin / "rules" / "AGENTS.md"),
            ("BACKUPS_DIR", plugin / "backups"),
            ("DEFAULT_IMPORTED_HOME", tmp_p / "isolated_imported_default"),
            ("DEFAULT_HERMES_HOME", hermes_home),
        ):
            stack.enter_context(mock.patch.object(hermes_core, attr, value))
        stack.enter_context(mock.patch.object(hermes_mcp, "PLUGIN_ROOT", plugin))
        stack.enter_context(mock.patch.object(hermes_mcp, "UI_HTML_PATH", plugin / "ui" / "app.html"))
        stack.enter_context(
            mock.patch.object(pathlib.Path, "home", classmethod(lambda cls: fake_user_home))
        )
        hermes_core.save_bridge_state(
            {"hermes_home": str(hermes_home), "active_profile": "default", "source_mode": "live"},
            plugin,
        )
        yield plugin


def _read_state(plugin: pathlib.Path) -> dict:
    return json.loads((plugin / "bridge_state.json").read_text(encoding="utf-8"))


def _make_second_home(root: pathlib.Path) -> pathlib.Path:
    (root / "memories").mkdir(parents=True)
    (root / "SOUL.md").write_text("# Second Soul\n", encoding="utf-8")
    (root / "memories" / "MEMORY.md").write_text("Second fact", encoding="utf-8")
    alt = root / "profiles" / "alt" / "memories"
    alt.mkdir(parents=True)
    (alt / "MEMORY.md").write_text("Alt fact", encoding="utf-8")
    return root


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

    def test_core_switch_profile_save_skill_and_set_source_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            home = tmp_p / "core_home"
            _create_mock_hermes_home(home)
            with _isolated_bridge(tmp_p, home) as plugin:
                rules_path = plugin / "rules" / "AGENTS.md"
                backups = plugin / "backups"

                # switch_profile: state + rules sync
                sw = hermes_core.switch_profile(profile="workprof", hermes_home=home, plugin_root=plugin)
                self.assertEqual(sw["active_profile"], "workprof")
                self.assertEqual(sw["rules_synced"]["path"], str(rules_path))
                self.assertEqual(sw["rules_synced"]["profile"], "workprof")
                state = _read_state(plugin)
                self.assertEqual(state["active_profile"], "workprof")
                self.assertEqual(state["hermes_home"], str(home))
                rules_txt = rules_path.read_text(encoding="utf-8")
                self.assertIn("Profile: workprof", rules_txt)
                self.assertIn("Work memory alpha", rules_txt)
                again = hermes_core.switch_profile(profile="workprof", hermes_home=home, plugin_root=plugin)
                self.assertFalse(again["rules_synced"]["changed"])
                with self.assertRaises(ValueError):
                    hermes_core.switch_profile(profile="ghost", hermes_home=home, plugin_root=plugin)
                self.assertEqual(_read_state(plugin)["active_profile"], "workprof")

                # save_skill: create, overwrite with backup, validation
                v1 = "---\nname: core-skill\ndescription: Core v1\n---\n\n# V1\n"
                v2 = "---\nname: core-skill\ndescription: Core v2\n---\n\n# V2\n"
                saved = hermes_core.save_skill(
                    category="Productivity", skill_name="Core Skill", content=v1,
                    profile="workprof", hermes_home=home, plugin_root=plugin,
                )
                target = home / "profiles" / "workprof" / "skills" / "productivity" / "core-skill" / "SKILL.md"
                self.assertEqual(saved["skill"], "core-skill")
                self.assertEqual(saved["category"], "productivity")
                self.assertEqual(saved["profile"], "workprof")
                self.assertEqual(pathlib.Path(saved["path"]), target)
                self.assertEqual(target.read_text(encoding="utf-8"), v1)
                self.assertEqual(list(backups.glob("workprof_skill_core-skill.*.bak")), [])
                hermes_core.save_skill(
                    category="productivity", skill_name="core-skill", content=v2,
                    profile="workprof", hermes_home=home, plugin_root=plugin,
                )
                self.assertEqual(target.read_text(encoding="utf-8"), v2)
                baks = list(backups.glob("workprof_skill_core-skill.*.bak"))
                self.assertEqual(len(baks), 1)
                self.assertEqual(baks[0].read_text(encoding="utf-8"), v1)
                with self.assertRaises(ValueError):
                    hermes_core.save_skill(
                        category="productivity", skill_name="core-skill", content="# no frontmatter\n",
                        profile="workprof", hermes_home=home, plugin_root=plugin,
                    )
                self.assertEqual(target.read_text(encoding="utf-8"), v2)

                # set_hermes_source: re-point state + rules
                home2 = _make_second_home(tmp_p / "second_home")
                src = hermes_core.set_hermes_source(home2, active_profile="alt", plugin_root=plugin)
                self.assertEqual(src["hermes_home"], str(home2.resolve()))
                self.assertEqual(src["active_profile"], "alt")
                self.assertEqual(src["source_mode"], "live")
                self.assertEqual(sorted(p["name"] for p in src["profiles"]), ["alt", "default"])
                state = _read_state(plugin)
                self.assertEqual(state["hermes_home"], str(home2.resolve()))
                self.assertEqual(state["active_profile"], "alt")
                self.assertIn("Alt fact", rules_path.read_text(encoding="utf-8"))
                with self.assertRaises(FileNotFoundError):
                    hermes_core.set_hermes_source(tmp_p / "missing_home", plugin_root=plugin)
                with self.assertRaises(ValueError):
                    hermes_core.set_hermes_source(home2, active_profile="ghost", plugin_root=plugin)
                self.assertEqual(_read_state(plugin)["active_profile"], "alt")

    def test_core_export_backup_and_import_backup_bytes_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            home = tmp_p / "core_home"
            _create_mock_hermes_home(home)
            with _isolated_bridge(tmp_p, home) as plugin:
                out = tmp_p / "exports" / "workprof.zip"
                exp = hermes_backup.export_backup(
                    output_path=out, profiles=["workprof"], include_sessions=False,
                    hermes_home=home, plugin_root=plugin,
                )
                self.assertTrue(exp["ok"])
                self.assertEqual(pathlib.Path(exp["output_path"]), out.resolve())
                self.assertEqual(exp["size_bytes"], out.stat().st_size)
                self.assertEqual([p["name"] for p in exp["profiles"]], ["workprof"])
                with zipfile.ZipFile(out, "r") as zf:
                    names = zf.namelist()
                    manifest = json.loads(zf.read(hermes_backup.MANIFEST_FILENAME))
                self.assertIn("profiles/workprof/SOUL.md", names)
                self.assertIn("profiles/workprof/skills/productivity/demo-skill/SKILL.md", names)
                self.assertNotIn("profiles/workprof/state.db", names)
                self.assertNotIn("SOUL.md", names)
                self.assertFalse(any(".env" in n for n in names))
                self.assertFalse(manifest["options"]["include_sessions"])
                self.assertEqual(manifest["file_count"], exp["file_count"])
                with self.assertRaises(ValueError):
                    hermes_backup.export_backup(
                        output_path=tmp_p / "exports" / "ghost.zip", profiles=["ghost"],
                        hermes_home=home, plugin_root=plugin,
                    )

                full_zip = tmp_p / "exports" / "full.zip"
                hermes_backup.export_backup(output_path=full_zip, hermes_home=home, plugin_root=plugin)
                dest = tmp_p / "bytes_dest"
                (dest / "memories").mkdir(parents=True)
                (dest / "memories" / "MEMORY.md").write_text("Old local fact", encoding="utf-8")
                res = hermes_backup.import_backup_bytes(
                    filename="full.zip",
                    data_base64=base64.b64encode(full_zip.read_bytes()).decode("ascii"),
                    target_dir=dest,
                    activate=True,
                    plugin_root=plugin,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["target_dir"], str(dest.resolve()))
                self.assertEqual(res["import_record"]["source_kind"], "zip")
                self.assertEqual(res["import_record"]["profiles"], ["default", "workprof"])
                self.assertGreater(res["import_record"]["files_imported"], 0)
                self.assertEqual(
                    (dest / "memories" / "MEMORY.md").read_text(encoding="utf-8"), "Fact one\n§\nFact two"
                )
                pre = list((plugin / "backups").glob("pre_import_default_MEMORY.*.bak"))
                self.assertEqual(len(pre), 1)
                self.assertEqual(pre[0].read_text(encoding="utf-8"), "Old local fact")
                self.assertTrue((dest / "profiles" / "workprof" / "state.db").is_file())
                self.assertFalse((dest / ".env").exists())
                state = _read_state(plugin)
                self.assertEqual(state["source_mode"], "imported")
                self.assertEqual(state["hermes_home"], str(dest.resolve()))
                self.assertEqual(state["active_profile"], "default")
                self.assertEqual(state["last_import"]["source_name"], "full.zip")
                self.assertTrue((plugin / "rules" / "AGENTS.md").is_file())
                with self.assertRaises(ValueError):
                    hermes_backup.import_backup_bytes(
                        filename="full.zip",
                        data_base64=base64.b64encode(full_zip.read_bytes()).decode("ascii"),
                        target_dir=dest, mode="bogus", plugin_root=plugin,
                    )

    def test_mcp_mutating_wrappers_effects_on_isolated_roots(self) -> None:
        import hermes_mcp

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            home = tmp_p / "wrap_home"
            _create_mock_hermes_home(home)
            with _isolated_bridge(tmp_p, home) as plugin:
                # hermes_switch_profile
                sw = hermes_mcp.hermes_switch_profile(profile="workprof")
                self.assertFalse(sw.is_error)
                self.assertIn("Switched active Hermes profile to 'workprof'", sw.content[0].text)
                self.assertEqual(sw.structured_content["active_profile"], "workprof")
                self.assertEqual(_read_state(plugin)["active_profile"], "workprof")
                self.assertIn("Profile: workprof", (plugin / "rules" / "AGENTS.md").read_text(encoding="utf-8"))
                bad = hermes_mcp.hermes_switch_profile(profile="ghost")
                self.assertTrue(bad.is_error)
                self.assertTrue(bad.content[0].text.startswith("Error:"))
                self.assertEqual(_read_state(plugin)["active_profile"], "workprof")

                # hermes_save_skill (active profile = workprof)
                c1 = "---\nname: wrapped-skill\ndescription: Saved via MCP v1\n---\n\n# W1\n"
                c2 = "---\nname: wrapped-skill\ndescription: Saved via MCP v2\n---\n\n# W2\n"
                target = home / "profiles" / "workprof" / "skills" / "productivity" / "wrapped-skill" / "SKILL.md"
                s1 = hermes_mcp.hermes_save_skill(category="Productivity", skill_name="Wrapped Skill", content=c1)
                self.assertFalse(s1.is_error)
                self.assertEqual(s1.structured_content["skill"], "wrapped-skill")
                self.assertEqual(s1.structured_content["profile"], "workprof")
                self.assertIn("Saved skill 'wrapped-skill'", s1.content[0].text)
                self.assertEqual(target.read_text(encoding="utf-8"), c1)
                s2 = hermes_mcp.hermes_save_skill(category="productivity", skill_name="wrapped-skill", content=c2)
                self.assertFalse(s2.is_error)
                self.assertEqual(target.read_text(encoding="utf-8"), c2)
                baks = list((plugin / "backups").glob("workprof_skill_wrapped-skill.*.bak"))
                self.assertEqual(len(baks), 1)
                self.assertEqual(baks[0].read_text(encoding="utf-8"), c1)
                s_bad = hermes_mcp.hermes_save_skill(category="productivity", skill_name="wrapped-skill", content="no frontmatter")
                self.assertTrue(s_bad.is_error)
                self.assertEqual(target.read_text(encoding="utf-8"), c2)

                # hermes_export_backup
                out = tmp_p / "mcp_out" / "export.zip"
                ex = hermes_mcp.hermes_export_backup(output_path=str(out), profiles=["workprof"])
                self.assertFalse(ex.is_error)
                self.assertIn("Exported sanitized backup to", ex.content[0].text)
                self.assertEqual(pathlib.Path(ex.structured_content["output_path"]), out.resolve())
                with zipfile.ZipFile(out, "r") as zf:
                    names = zf.namelist()
                self.assertIn("profiles/workprof/skills/productivity/wrapped-skill/SKILL.md", names)
                self.assertFalse(any(".env" in n for n in names))
                ex_bad = hermes_mcp.hermes_export_backup(output_path=str(tmp_p / "mcp_out" / "g.zip"), profiles=["ghost"])
                self.assertTrue(ex_bad.is_error)
                self.assertFalse((tmp_p / "mcp_out" / "g.zip").exists())

                # hermes_import_backup_upload
                dest = tmp_p / "mcp_dest"
                up = hermes_mcp.hermes_import_backup_upload(
                    filename="export.zip",
                    data_base64=base64.b64encode(out.read_bytes()).decode("ascii"),
                    target_dir=str(dest),
                )
                self.assertFalse(up.is_error)
                self.assertIn("Imported uploaded archive 'export.zip'", up.content[0].text)
                self.assertEqual(up.structured_content["import_record"]["profiles"], ["workprof"])
                self.assertTrue(
                    (dest / "profiles" / "workprof" / "skills" / "productivity" / "wrapped-skill" / "SKILL.md").is_file()
                )
                state = _read_state(plugin)
                self.assertEqual(state["source_mode"], "imported")
                self.assertEqual(state["hermes_home"], str(dest.resolve()))
                self.assertEqual(state["active_profile"], "workprof")
                up_bad = hermes_mcp.hermes_import_backup_upload(
                    filename="export.zip",
                    data_base64=base64.b64encode(out.read_bytes()).decode("ascii"),
                    target_dir=str(dest),
                    mode="bogus",
                )
                self.assertTrue(up_bad.is_error)

                # hermes_set_source
                home2 = _make_second_home(tmp_p / "wrap_second_home")
                ss = hermes_mcp.hermes_set_source(hermes_home=str(home2), active_profile="alt")
                self.assertFalse(ss.is_error)
                self.assertIn("(profile='alt')", ss.content[0].text)
                self.assertEqual(ss.structured_content["hermes_home"], str(home2.resolve()))
                state = _read_state(plugin)
                self.assertEqual(state["hermes_home"], str(home2.resolve()))
                self.assertEqual(state["active_profile"], "alt")
                self.assertEqual(state["source_mode"], "live")
                ss_bad = hermes_mcp.hermes_set_source(hermes_home=str(tmp_p / "missing_home"))
                self.assertTrue(ss_bad.is_error)
                self.assertEqual(_read_state(plugin)["hermes_home"], str(home2.resolve()))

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
            for req in ("plugin.json", "LICENSE", "install.sh", "install.ps1", "requirements.txt", "server/hermes_mcp.py", "scripts/hermes_backup.py", "scripts/claude_setup.py", "ui/app.html"):
                self.assertTrue(any(n.endswith("/" + req) for n in names), f"Missing {req} in package")
            # Must NOT contain machine-specific or personal runtime files
            for excl in (".venv/", "backups/", "data/", "jobs.db", "bridge_state.json", "rules/AGENTS.md", ".git/", "__pycache__/", "mcp_config.json", "hooks.json"):
                self.assertFalse(any(excl in n for n in names), f"Unexpected local file '{excl}' in package")

    def test_get_session_filters_tool_noise_and_respects_budget(self) -> None:
        import hermes_mcp

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            home = tmp_p / "hermes"
            (home / "memories").mkdir(parents=True)
            _create_mock_state_db(home / "state.db", "Tool Noise Session", "First user question")
            conn = sqlite3.connect(str(home / "state.db"))
            for i in range(15):
                conn.execute(
                    "INSERT INTO messages (session_id, role, content, tool_name, timestamp, active) VALUES ('sess-1','tool',?, 'terminal', ?, 1)",
                    (f'{{"stdout": "tool output {i}"}}', 1700000060 + i),
                )
            conn.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp, active) VALUES ('sess-1','assistant','   ',NULL,1700000080,1)"
            )
            conn.execute(
                "INSERT INTO messages (session_id, role, content, tool_name, timestamp, active) VALUES ('sess-1','assistant','Final synthesized answer here.',NULL,1700000090,1)"
            )
            conn.commit()
            conn.close()

            filtered = hermes_core.get_session_messages("sess-1", limit=10, hermes_home=home, plugin_root=tmp_p)
            self.assertFalse(filtered["include_tools"])
            self.assertEqual(filtered["omitted_tool_count"], 16)
            self.assertEqual([m["role"] for m in filtered["messages"]], ["user", "assistant"])
            self.assertEqual(filtered["messages"][-1]["content"], "Final synthesized answer here.")

            raw = hermes_core.get_session_messages("sess-1", limit=5, include_tools=True, hermes_home=home, plugin_root=tmp_p)
            self.assertTrue(raw["include_tools"])
            self.assertEqual(len(raw["messages"]), 5)

            from unittest import mock

            with mock.patch.object(hermes_mcp.hermes_core, "get_session_messages", return_value=filtered):
                res = hermes_mcp.hermes_get_session(session_id="sess-1", limit=10, max_chars=2000)
            self.assertFalse(res.is_error)
            txt = res.content[0].text
            self.assertIn("omitted_tools=16", txt)
            self.assertIn("First user question", txt)
            self.assertIn("Final synthesized answer here.", txt)

    def test_inspect_boards_enumerates_named_boards_and_filters(self) -> None:
        import hermes_mcp
        from unittest import mock

        def _init_kanban(db_path: pathlib.Path, rows: list[tuple[str, str, str, str]]) -> None:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, status TEXT, priority INTEGER, created_by TEXT, created_at REAL)"
            )
            for tid, title, status, assignee in rows:
                conn.execute(
                    "INSERT INTO tasks VALUES (?, ?, 'body', ?, ?, 1, 'user', 1700000000)",
                    (tid, title, assignee, status),
                )
            conn.commit()
            conn.close()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            home = tmp_p / "hermes"
            (home / "memories").mkdir(parents=True)
            _init_kanban(home / "kanban.db", [("t_def1", "Default review card", "review", "dev"), ("t_def2", "Old card", "done", "")])
            named_dir = home / "kanban" / "boards" / "alpha-board"
            _init_kanban(named_dir / "kanban.db", [("t_a1", "Alpha active task", "in_progress", "coder")])
            (named_dir / "board.json").write_text(
                json.dumps({"slug": "alpha-board", "name": "Alpha Board", "default_workdir": "/work/alpha", "archived": False}),
                encoding="utf-8",
            )

            all_res = hermes_core.inspect_boards(hermes_home=home, plugin_root=tmp_p)
            self.assertEqual(all_res["available_boards"], ["default", "alpha-board"])
            self.assertEqual(len(all_res["boards"]), 2)
            self.assertEqual(len(all_res["kanban_tasks"]), 3)
            self.assertEqual({t["board"] for t in all_res["kanban_tasks"]}, {"default", "alpha-board"})

            only_alpha = hermes_core.inspect_boards(board="alpha-board", hermes_home=home, plugin_root=tmp_p)
            self.assertEqual(len(only_alpha["boards"]), 1)
            self.assertEqual(only_alpha["boards"][0]["slug"], "alpha-board")
            self.assertEqual(only_alpha["boards"][0]["status_counts"], {"in_progress": 1})
            self.assertEqual(len(only_alpha["kanban_tasks"]), 1)

            with mock.patch.object(hermes_mcp.hermes_core, "inspect_boards", return_value=all_res):
                mcp_res = hermes_mcp.hermes_inspect_boards()
            self.assertFalse(mcp_res.is_error)
            txt = mcp_res.content[0].text
            self.assertIn("Board 'default'", txt)
            self.assertIn("Board 'alpha-board'", txt)
            self.assertIn("t_def1 | Default review card", txt)
            self.assertIn("t_a1 | Alpha active task", txt)

    def test_mcp_tool_annotations_and_readonly_resources(self) -> None:
        import asyncio
        import hermes_mcp

        async def _inspect() -> tuple[list[object], list[object]]:
            tools = await hermes_mcp.mcp.list_tools()
            resources = await hermes_mcp.mcp.list_resources()
            return tools, resources

        tools, resources = asyncio.run(_inspect())
        self.assertEqual(len(tools), TOOL_COUNT)
        by_name = {t.name: t for t in tools}
        self.assertEqual(len(by_name), TOOL_COUNT)
        self.assertEqual(set(by_name), set(EXPECTED_TOOL_HINTS))
        for name, tool in by_name.items():
            self.assertIsInstance(tool.description, str, name)
            self.assertTrue(tool.description.strip(), f"Blank description on {name}")
            self.assertNotIn("\n", tool.description, name)
            ann = tool.annotations
            self.assertIsNotNone(ann, f"Missing ToolAnnotations on {name}")
            sdk_vals = tuple(getattr(ann, f) for f in HINT_FIELDS)
            for field, val in zip(HINT_FIELDS, sdk_vals):
                self.assertIsInstance(val, bool, f"{name}.{field} must be an explicit bool")
            wire_ann = ann.model_dump(by_alias=True, mode="json")
            wire_tool = tool.model_dump(by_alias=True, mode="json")["annotations"]
            for alias in HINT_ALIASES:
                self.assertIsInstance(wire_ann.get(alias), bool, f"{name} wire {alias} must be bool")
                self.assertIsInstance(wire_tool.get(alias), bool, f"{name} tool wire {alias} must be bool")
            self.assertEqual(tuple(wire_ann[a] for a in HINT_ALIASES), sdk_vals, name)
            self.assertEqual(sdk_vals, EXPECTED_TOOL_HINTS[name], f"Unexpected hints on {name}")
        export_ann = by_name["hermes_export_backup"].annotations
        for field in HINT_FIELDS:
            self.assertIs(getattr(export_ann, field), False, f"hermes_export_backup.{field}")
        save_ann = by_name["hermes_save_skill"].annotations
        self.assertTrue(save_ann.destructive_hint)
        self.assertFalse(save_ann.idempotent_hint)
        self.assertTrue(by_name['hermes_session_hygiene'].annotations.read_only_hint)
        archive = by_name['hermes_archive_session'].annotations
        self.assertFalse(archive.read_only_hint)
        self.assertFalse(archive.destructive_hint)
        self.assertTrue(archive.idempotent_hint)
        for name, tool in by_name.items():
            self.assertIsNotNone(tool.annotations, f"Missing ToolAnnotations on {name}")
        for ro_name in (
            "hermes_dashboard",
            "hermes_get_context",
            "hermes_search_sessions",
            "hermes_get_session",
            "hermes_list_skills",
            "hermes_read_skill",
            "hermes_inspect_boards",
            "hermes_inspect_backup",
            "hermes_runtime_status",
            "hermes_session_hygiene",
            "hermes_efficiency_report",
            "hermes_job_status",
            "hermes_wait_job",
        ):
            self.assertTrue(by_name[ro_name].annotations.read_only_hint, f"{ro_name} should be read_only_hint=True")
        self.assertTrue(by_name["hermes_update_memory"].annotations.destructive_hint)
        self.assertTrue(by_name["hermes_import_backup"].annotations.destructive_hint)
        self.assertTrue(by_name["hermes_dispatch"].annotations.open_world_hint)
        self.assertTrue(by_name["hermes_reply"].annotations.open_world_hint)

        uris = {str(r.uri) for r in resources}
        for req_uri in (
            "ui://hermes/app.html",
            "hermes://context/soul",
            "hermes://context/memory",
            "hermes://context/user",
            "hermes://runtime/status",
            "hermes://runtime/efficiency",
        ):
            self.assertIn(req_uri, uris)

        # Verify read-only resources render cleanly on an isolated mock store
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            home = tmp_p / "hermes"
            (home / "memories").mkdir(parents=True)
            (home / "SOUL.md").write_text("# Res Soul\n", encoding="utf-8")
            (home / "memories" / "MEMORY.md").write_text("Res Mem 1", encoding="utf-8")
            (home / "memories" / "USER.md").write_text("Res User 1", encoding="utf-8")
            ctx = hermes_core.get_context(hermes_home=home, plugin_root=tmp_p)
            with mock.patch.object(hermes_mcp.hermes_core, "get_context", return_value=ctx):
                self.assertIn("# Res Soul", hermes_mcp.hermes_resource_soul())
                self.assertIn("Res Mem 1", hermes_mcp.hermes_resource_memory())
                self.assertIn("Res User 1", hermes_mcp.hermes_resource_user())
                with mock.patch.object(
                    hermes_mcp.hermes_runtime,
                    "get_runtime_status",
                    return_value={"ok": True, "profile": "default", "gateway": {"online": False}},
                ):
                    rt_json = json.loads(hermes_mcp.hermes_resource_runtime_status())
                    self.assertTrue(rt_json["ok"])

    def test_mcp_tool_source_uses_direct_descriptions_and_inline_annotations(self) -> None:
        source = (SERVER_DIR / "hermes_mcp.py").read_text(encoding="utf-8")
        tree = ast.parse(source)

        def _is_mcp_tool(dec: ast.expr) -> bool:
            return (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "tool"
                and isinstance(dec.func.value, ast.Name)
                and dec.func.value.id == "mcp"
            )

        skip_types = {tokenize.NEWLINE, tokenize.NL, tokenize.ENDMARKER, tokenize.INDENT, tokenize.DEDENT}
        seen: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not _is_mcp_tool(dec):
                    continue
                kws = {kw.arg: kw for kw in dec.keywords}
                self.assertIn("name", kws, node.name)
                self.assertIsInstance(kws["name"].value, ast.Constant)
                tool_name = kws["name"].value.value
                seen.append(tool_name)

                # description: one direct, single-line string literal token
                self.assertIn("description", kws, tool_name)
                dkw = kws["description"]
                dval = dkw.value
                self.assertIsInstance(dval, ast.Constant, f"{tool_name}: description must be a literal")
                self.assertIsInstance(dval.value, str, tool_name)
                self.assertTrue(dval.value.strip(), tool_name)
                self.assertEqual(dkw.lineno, dkw.end_lineno, f"{tool_name}: description spans lines")
                self.assertEqual(dval.lineno, dval.end_lineno, f"{tool_name}: description spans lines")
                self.assertEqual(dval.lineno, dkw.lineno, tool_name)
                self.assertEqual(
                    dval.col_offset, dkw.col_offset + len("description="),
                    f"{tool_name}: description must not be parenthesized",
                )
                seg = ast.get_source_segment(source, dkw)
                self.assertIsNotNone(seg, tool_name)
                self.assertTrue(seg.startswith("description="), f"{tool_name}: {seg!r}")
                literal = seg[len("description="):]
                self.assertNotIn("\n", seg, tool_name)
                self.assertIn(literal[:1], ('"', "'"), f"{tool_name}: description must start with a quote")
                self.assertFalse(literal.startswith(('"""', "'''")), tool_name)
                self.assertFalse(literal.rstrip().endswith(")"), f"{tool_name}: description wrapped in parentheses")
                toks = [
                    t for t in tokenize.generate_tokens(io.StringIO(literal).readline)
                    if t.type not in skip_types
                ]
                self.assertEqual(len(toks), 1, f"{tool_name}: adjacent/concatenated literals not allowed")
                self.assertEqual(toks[0].type, tokenize.STRING, tool_name)
                self.assertEqual(toks[0].string, literal, tool_name)
                self.assertEqual(ast.literal_eval(literal), dval.value, tool_name)

                # annotations: inline ToolAnnotations with four camelCase literal booleans
                self.assertIn("annotations", kws, tool_name)
                call = kws["annotations"].value
                self.assertIsInstance(call, ast.Call, f"{tool_name}: annotations must be inline")
                self.assertIsInstance(call.func, ast.Name, tool_name)
                self.assertEqual(call.func.id, "ToolAnnotations", tool_name)
                self.assertEqual(call.args, [], tool_name)
                self.assertEqual([k.arg for k in call.keywords], list(HINT_ALIASES), tool_name)
                vals = []
                for k in call.keywords:
                    self.assertIsInstance(k.value, ast.Constant, f"{tool_name}.{k.arg}")
                    self.assertIs(type(k.value.value), bool, f"{tool_name}.{k.arg}")
                    vals.append(k.value.value)
                self.assertEqual(tuple(vals), EXPECTED_TOOL_HINTS[tool_name], tool_name)

        self.assertEqual(len(seen), TOOL_COUNT)
        self.assertEqual(sorted(seen), sorted(EXPECTED_TOOL_HINTS))

        # Shared annotation constants must be gone; every ToolAnnotations call lives inside @mcp.tool.
        shared = [
            n.id for n in ast.walk(tree)
            if isinstance(n, ast.Name) and n.id.upper().endswith("_ANNOTATIONS")
        ]
        self.assertEqual(shared, [])
        ann_calls = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "ToolAnnotations"
        ]
        self.assertEqual(len(ann_calls), TOOL_COUNT)
        for stmt in tree.body:
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
                self.assertFalse(
                    any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == "ToolAnnotations" for n in ast.walk(stmt.value)),
                    "Module-level ToolAnnotations constant found",
                )


if __name__ == "__main__":
    unittest.main()
