"""Freeze existing structural debt without granting new exceptions."""

import ast
import pathlib
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
EXCLUDED = {"tests", ".venv", "backups", "data", "sidecars", ".git", "__pycache__"}
GRANDFATHERED_FILES = {
    "scripts/hermes_backup.py": 734,
    "scripts/hermes_core.py": 1423,
    "scripts/hermes_gateway_ws.py": 1308,
    "scripts/hermes_jobs.py": 542,
    "scripts/hermes_runtime.py": 718,
    "scripts/hermes_telemetry.py": 951,
    "server/hermes_mcp.py": 1067,
}
GRANDFATHERED_FUNCTIONS = {
    "scripts/hermes_backup.py:export_backup": 152,
    "scripts/hermes_backup.py:import_backup": 159,
    "scripts/hermes_core.py:search_sessions": 105,
    "scripts/hermes_gateway_ws.py:_poll_or_wait": 201,
    "scripts/hermes_gateway_ws.py:dispatch_job": 163,
    "scripts/hermes_gateway_ws.py:reply_to_job": 154,
    "scripts/hermes_gateway_ws.py:wait_for_job": 143,
    "scripts/hermes_runtime.py:_inspect_teammates_db": 105,
    "scripts/hermes_runtime.py:_inspect_quota_snapshot": 110,
    "scripts/hermes_sidecar.py:HermesEventSidecar.poll_jobs_once": 102,
    "scripts/hermes_telemetry.py:_analyze_state_db": 449,
    "scripts/hermes_telemetry.py:_analyze_teammates_db": 116,
    "scripts/hermes_web.py:dispatch_tool": 205,
}
# Existing error payload constructors, read-only SQLite setup and UTC formatting.
KNOWN_DUPLICATES = {
    ("scripts/hermes_gateway_ws.py:GatewayBridgeError.__init__", "scripts/hermes_jobs.py:JobStoreError.__init__"),
    ("scripts/hermes_runtime.py:_connect_sqlite_ro", "scripts/hermes_telemetry.py:_connect_ro"),
    ("scripts/hermes_runtime.py:_iso_utc", "scripts/hermes_telemetry.py:_iso_utc"),
}


def sources(directory):
    for path in directory.iterdir():
        if path.is_dir():
            if path.name not in EXCLUDED and not path.is_symlink():
                yield from sources(path)
        elif path.suffix == ".py":
            yield path


def functions(node, prefix="", nested=False):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield prefix + child.name, child, nested
            yield from functions(child, prefix + child.name + ".", True)
        elif isinstance(child, ast.ClassDef):
            yield from functions(child, prefix + child.name + ".", False)
        else:
            yield from functions(child, prefix, nested)


class DebtRatchetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.spans, cls.duplicates = {}, {}, set()
        seen = {}
        for path in sources(ROOT):
            rel = path.relative_to(ROOT).as_posix()
            source = path.read_text(encoding="utf-8-sig")
            cls.files[rel] = len(source.splitlines())
            for name, fn, nested in functions(ast.parse(source, filename=rel)):
                key = f"{rel}:{name}"
                if not nested:
                    span = fn.end_lineno - fn.lineno + 1
                    cls.spans[key] = max(span, cls.spans.get(key, 0))
                body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
                if sum(1 for stmt in body for _ in ast.walk(stmt)) < 25:
                    continue
                signature = tuple(ast.dump(stmt, include_attributes=False) for stmt in body)
                matches = seen.setdefault(signature, [])
                for other in matches:
                    cls.duplicates.add(tuple(sorted((other, key))))
                matches.append(key)

    def check_caps(self, actual, caps, default):
        for key in caps.keys() - actual.keys():
            with self.subTest(stale=key):
                self.fail(f"Remove stale cap for {key}")
        for key, size in actual.items():
            with self.subTest(target=key):
                cap = caps.get(key, default)
                self.assertLessEqual(size, cap, f"{key}: {size} LOC exceeds {cap}")
                if key in caps and cap - size > 25:
                    self.fail(f"{key}: tighten {cap} LOC cap (now {size})")

    def test_file_loc(self):
        self.check_caps(self.files, GRANDFATHERED_FILES, 500)

    def test_function_loc(self):
        self.check_caps(self.spans, GRANDFATHERED_FUNCTIONS, 100)

    def test_duplicate_helpers(self):
        self.assertSetEqual(self.duplicates, KNOWN_DUPLICATES)
