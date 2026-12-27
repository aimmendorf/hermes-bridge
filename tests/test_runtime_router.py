"""Offline runtime dashboard and installed-router contract checks."""
import asyncio
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'server')]
import hermes_runtime as runtime
import hermes_mcp


class RouterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.plugin = self.home / 'plugins' / 'hermes-teammates'
        self.plugin.mkdir(parents=True)
        (self.plugin / '__init__.py').write_text('raise RuntimeError()')
        (self.plugin / 'teammates_config.py').write_text('''
CAPABILITIES = ('edit', 'inspect')
def parse(raw):
    assert raw['teammates']['ok']['instructions'] == 'PRIVATE'
    return dict(teammates=raw['teammates'], invalid_teammates={'broken':['PRIVATE']},
                global_config_errors=['unknown setting: PRIVATE'])
''')
        (self.plugin / 'quota_snapshot.py').write_text('def read_snapshot(path): return path.name')
        (self.plugin / 'capability_router.py').write_text('''
from .teammates_config import CAPABILITIES
def recommend(config, snapshot, metrics, *, now, capability):
    assert snapshot == 'snapshot.json'
    assert metrics['ok','transport','engine'] == dict(total=2,succeeded=1,median_tokens=42)
    top = dict(teammate='ok',route='transport',model='engine',score=7,quota_unknown=True,description='PRIVATE')
    return dict(recommended=top if capability == 'edit' else None, excluded=['PRIVATE'])
''')
        (self.home / 'teammates.yaml').write_text('teammates: {ok: {instructions: PRIVATE}, broken: {}}')
        self.snapshot = self.home / 'snapshot.json'
        self.snapshot.write_text('{}')

    def inspect(self):
        return runtime._inspect_teammates_router(self.home, 'live', self.snapshot)

    def test_read_only_metrics_projection_and_mcp(self):
        db = self.home / 'plugin-data' / 'hermes-teammates' / 'data.db'
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(db)
        conn.executescript('''CREATE TABLE runs(teammate,requested_route,provider,model,status,tokens_total,created_at);
            INSERT INTO runs VALUES ('ok',null,'transport','engine','succeeded',42,1),
            ('ok','transport','other','engine','failed',8,2),('ok',null,'transport','engine','running',99,3);''')
        conn.close()
        before = db.read_bytes()
        with patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            r = self.inspect()
        self.assertTrue(r['available'], r)
        self.assertIn('?mode=ro', connect.call_args.args[0])
        self.assertEqual(db.read_bytes(), before)
        self.assertFalse((self.plugin / '__pycache__').exists())
        self.assertEqual((r['valid_count'], r['role_count']), (1, 2))
        self.assertIn('broken', r['invalid_teammates'])
        self.assertTrue(r['global_config_errors'])
        self.assertNotIn('PRIVATE', json.dumps(r))
        self.assertEqual(r['recommendations']['edit'], dict(teammate='ok', route='transport', model='engine',
                                                           score=7, quota_unknown=True, excluded_count=1))
        self.assertIsNone(r['recommendations']['inspect']['teammate'])
        status = dict(profile='default', gateway={}, teammates={'router': r}, work_dir={})
        with patch.object(runtime, 'get_runtime_status', return_value=status):
            text = hermes_mcp.hermes_runtime_status().content[0].text
        self.assertRegex(text, r'Roster: 1/2 valid.*broken')

    def test_imported_public_entry_never_executes(self):
        marker = self.home / 'executed'
        (self.plugin / 'teammates_config.py').write_text(f'from pathlib import Path\nPath({str(marker)!r}).touch()')
        (self.home / 'bridge_state.json').write_text(json.dumps(dict(source_mode='imported', hermes_home=str(self.home))))
        with patch.object(runtime.hermes_gateway_pipe, 'discover_gateway', return_value={}), \
             patch.object(runtime, '_summarize_gateway', return_value={'online': False}):
            status = runtime.get_runtime_status(plugin_root=self.home, snapshot_path=self.snapshot)
        self.assertFalse(marker.exists())
        self.assertEqual(status['teammates'].get('router'), dict(available=False, reason='imported_mode'))

    def test_live_override_cannot_select_plugin_code(self):
        state = dict(source_mode='live', hermes_home=str(self.home / 'configured'))
        (self.home / 'bridge_state.json').write_text(json.dumps(state))
        with patch.object(runtime.hermes_gateway_pipe, 'discover_gateway', return_value={}), \
             patch.object(runtime, '_summarize_gateway', return_value={'online': False}), \
             patch.object(runtime._RouterSources, 'load') as load:
            status = runtime.get_runtime_status(plugin_root=self.home, hermes_home=self.home, snapshot_path=self.snapshot)
        load.assert_not_called()
        self.assertEqual(status['teammates']['router'], dict(available=False, reason='home_override'))

    def test_os_link_above_home_is_allowed(self):
        with patch.object(Path, 'is_symlink', lambda p: p == self.home.parent):
            self.assertTrue(runtime._unlinked(self.plugin, self.home))
        with patch.object(Path, 'is_symlink', lambda p: p == self.plugin.parent):
            self.assertFalse(runtime._unlinked(self.plugin, self.home))

    def test_non_string_invalid_key(self):
        (self.home / 'teammates.yaml').write_text('teammates: {123: {}}')
        (self.plugin / 'teammates_config.py').write_text(
            "CAPABILITIES = ()\ndef parse(raw): return dict(teammates={}, invalid_teammates=raw['teammates'])")
        r = self.inspect()
        self.assertTrue(r['available'], r)
        self.assertIn('Invalid name #1', r['invalid_teammates'])

    def test_oversized_snapshot_does_not_reach_plugin(self):
        self.snapshot.write_bytes(b' ' * (runtime._MAX_SNAPSHOT_BYTES + 1))
        (self.plugin / 'quota_snapshot.py').write_text('def read_snapshot(path): raise AssertionError()')
        (self.plugin / 'capability_router.py').write_text(
            'def recommend(config, snapshot, *args, **kwargs):\n    assert snapshot is None\n    return {}')
        self.assertTrue(self.inspect()['available'])

    def test_refuses_linked_plugin_and_missing_yaml(self):
        with patch.dict(sys.modules, {'yaml': None}):
            self.assertEqual(self.inspect(), dict(available=False, reason='yaml_unavailable'))
        with patch.object(Path, 'is_symlink', lambda p: p == self.plugin):
            self.assertFalse(self.inspect()['available'])

    def test_config_reads_only_roster_setting_and_rejects_unsafe_targets(self):
        import yaml
        config = self.home / 'config.yaml'
        for value in ('roles.yml', '../outside.yaml', '.env', 'auth.json', 'credentials.yaml', 'config.yaml'):
            config.write_text('unrelated: !private ignored\nplugins:\n  entries:\n    hermes-teammates:\n'
                              '      settings:\n        roster_file: ' + value)
            if value == 'roles.yml':
                self.assertEqual(runtime._roster_path(self.home, yaml), self.home / value)
            else:
                with self.assertRaises(ValueError):
                    runtime._roster_path(self.home, yaml)
        with self.assertRaises(ValueError):
            runtime.get_runtime_status(profile='../outside', plugin_root=self.home)

    def test_oversize_and_sensitive_snapshot(self):
        (self.home / 'teammates.yaml').write_bytes(b' ' * (1024 * 1024 + 1))
        self.assertEqual(self.inspect()['reason'], 'roster_unavailable')
        for name in ('auth.json', '.env', 'credentials.json'):
            self.assertIsNone(runtime._safe_snapshot_path(self.home / name))

    def test_dashboard_contract(self):
        tools = asyncio.run(hermes_mcp.mcp.list_tools())
        self.assertEqual(len(tools), 24)
        for tool in tools:
            self.assertEqual(len(tool.description.splitlines()), 1)
            ann = tool.model_dump(by_alias=True)['annotations']
            for key in ('readOnlyHint', 'destructiveHint', 'idempotentHint', 'openWorldHint'):
                self.assertIs(type(ann[key]), bool)
        desc = next(t.description for t in tools if t.name == 'hermes_dashboard')
        for tab in ('memory', 'sessions', 'skills', 'boards', 'runtime', 'efficiency', 'backup'):
            self.assertIn(tab, desc.lower())

    @unittest.skipUnless(shutil.which('node'), 'Node required to execute dashboard renderer')
    def test_live_gateway_and_roster_html(self):
        html = (ROOT / 'ui/app.html').read_text(encoding='utf-8')
        # Execute SDK declarations too: their minified globals can shadow tab renderers.
        bundle = html.split('<script>', 1)[1].split('</script>', 1)[0]
        js = 'globalThis.window = {location:{search:""}};\n' + bundle.split('dT();})();')[0]
        item = dict(kind='chat', session_id='sess-' + 'x'*80, model='<model>', elapsed_s=0)
        gateway = dict(active_work=dict(count=1, items=[item]), active_leases=dict(count=2, surfaces={'cli':2}))
        router = dict(available=True, valid_count=1, role_count=2, invalid_teammates={'broken':['error']},
                      global_config_errors=['warning'], recommendations={'edit':dict(teammate='winner', score=0)})
        weekly = dict(remaining_pct=85, reset_in='6d12h')
        quotas = dict(available=True, paid={'openai-codex': dict(buckets=dict(weekly=weekly))})
        data = dict(runtime=dict(gateway=gateway, teammates=dict(router=router), quotas=quotas))
        js += 'console.log(renderRuntime(' + json.dumps(data) + '));console.log(renderRuntime({runtime:{}}));'
        js += 'console.log(renderEfficiency({}));})();'
        result = subprocess.run(['node', '-'], input=js, capture_output=True, encoding='utf-8', timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr[-1200:])
        for label in ('active_turns=1', 'leases=2', 'cli:2', 'chat', 'sess-', '&lt;model&gt;', '0s',
                      'broken', 'warning', 'winner', '1/2', 'weekly=85% left (6d12h)'):
            self.assertIn(label, result.stdout)
        self.assertNotIn(item['session_id'], result.stdout)
