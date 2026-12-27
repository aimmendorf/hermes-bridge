"""Read-only runtime status inspector for Hermes Gateway, hermes-teammates, and quotas.

Replaces ad-hoc shell/Python ledger probes with a structured, secret-free MCP call:
- Live gateway health and turns via local OS-ACL control pipe (`identify`, `status`, `active-work`).
- Strictly read-only (`?mode=ro`) `hermes-teammates/data.db` recent runs + role scorecard
  (never exposes internal `acp_session_id` or `scope_files_json`).
- `hermes-teammates/work/` temp directory hygiene check.
- Optional read-only ProviderRouter `latest-snapshot.json` quota & local-GPU summary.
"""

from __future__ import annotations

import importlib.abc
import importlib.util
import json
import logging
import os
import pathlib
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from statistics import median
from typing import Any

import hermes_core
import hermes_gateway_pipe
import hermes_jobs

_MAX_SNAPSHOT_BYTES = 128 * 1024


def _iso_utc(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError, TypeError):
        return None


def _connect_sqlite_ro(path: pathlib.Path) -> sqlite3.Connection:
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def _unlinked(path: pathlib.Path, root: pathlib.Path) -> bool:
    """Check from the trusted root down, not OS aliases above it."""
    if path.as_posix().startswith('//') or '..' in path.parts or not path.is_relative_to(root):
        return False
    part = root
    for component in ('', *path.relative_to(root).parts):
        part = part / component
        if part.is_symlink() or getattr(part.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
    return True


def _bounded_source(path: pathlib.Path, root: pathlib.Path) -> bytes:
    limit = 1024 * 1024
    if not _unlinked(path, root) or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError('unsafe file')
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError('oversized file')
    return data


class _RouterSources(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    """Private flat package: allow relative imports, never run registration or read/write pyc."""

    def __init__(self, directory):
        self.directory = directory
        self.name = f'_runtime_router_{id(self):x}'

    def find_spec(self, fullname, path=None, target=None):
        if fullname == self.name or fullname.startswith(self.name + '.'):
            return importlib.util.spec_from_loader(fullname, self, is_package=fullname == self.name)
        return None

    def exec_module(self, module):
        if module.__name__ == self.name:
            return
        leaf = module.__name__[len(self.name) + 1:]
        if not leaf.isidentifier() or leaf == '__init__':
            raise ImportError(leaf)
        path = self.directory / (leaf + '.py')
        module.__file__ = str(path)
        exec(compile(_bounded_source(path, self.directory), str(path), 'exec', dont_inherit=True), vars(module))

    @contextmanager
    def load(self):
        sys.meta_path.insert(0, self)
        try:
            yield tuple(importlib.import_module(f'{self.name}.{leaf}') for leaf in
                        ('teammates_config', 'capability_router', 'quota_snapshot'))
        finally:
            sys.meta_path.remove(self)
            for key in tuple(sys.modules):
                if key == self.name or key.startswith(self.name + '.'):
                    sys.modules.pop(key, None)


def _roster_path(home, yaml):
    config = home / 'config.yaml'
    default = home / 'teammates.yaml'
    if not config.exists():
        return default
    # Traverse nodes, never construct settings or resolve tags from the profile config.
    node = yaml.compose(_bounded_source(config, home), Loader=yaml.SafeLoader)
    for field in ('plugins', 'entries', 'hermes-teammates', 'settings', 'roster_file'):
        if not isinstance(node, yaml.MappingNode):
            return default
        node = next((v for k, v in node.value if k.value == field), None)
    if not isinstance(node, yaml.ScalarNode) or node.tag != 'tag:yaml.org,2002:str' or not node.value.strip():
        return default
    path = home / node.value.strip()
    parts = path.relative_to(home).parts
    if path.suffix.lower() not in ('.yaml', '.yml') or any(
        part.startswith('.') or ':' in part or re.search('auth|secret|credential|config|token|key', part, re.I)
        for part in parts
    ):
        raise ValueError('unsafe roster')
    return path


def _router_metrics(home):
    db = home / 'plugin-data' / 'hermes-teammates' / 'data.db'
    groups = {}
    try:
        if not db.is_file() or not _unlinked(db, home):
            return {}
        with closing(_connect_sqlite_ro(db)) as conn:
            rows = conn.execute("""SELECT teammate, coalesce(requested_route, provider), model, status, tokens_total
                FROM runs WHERE created_at >= 0 AND status IN ('succeeded','failed','interrupted')
                ORDER BY rowid DESC LIMIT 10000""")
            for name, route, model, status, tokens in rows:
                stats = groups.setdefault((name, route, model), dict(total=0, succeeded=0, receipts=[]))
                stats['total'] += 1
                if status == 'succeeded':
                    stats['succeeded'] += 1
                    if type(tokens) is int and tokens > 0:
                        stats['receipts'].append(tokens)
    except (sqlite3.Error, OSError):
        return {}
    for stats in groups.values():
        receipts = stats.pop('receipts')
        stats['median_tokens'] = median(receipts) if receipts else None
    return groups


def _inspect_teammates_router(profile_dir: pathlib.Path, source_mode: str,
                              snapshot_path: pathlib.Path | None = None, *, trusted_home=None) -> dict[str, Any]:
    if source_mode != 'live':
        return dict(available=False, reason='imported_mode')
    try:
        import yaml
    except ImportError:
        return dict(available=False, reason='yaml_unavailable')
    reason = 'plugin_unavailable'
    try:
        plugin = profile_dir / 'plugins' / 'hermes-teammates'
        if not _unlinked(plugin, trusted_home or profile_dir) or not plugin.is_dir():
            return dict(available=False, reason=reason)
        for leaf in ('teammates_config.py', 'capability_router.py', 'quota_snapshot.py'):
            if not _unlinked(plugin / leaf, plugin) or not (plugin / leaf).is_file():
                return dict(available=False, reason=reason)
        reason = 'roster_unavailable'
        path = _roster_path(profile_dir, yaml)
        data = _bounded_source(path, profile_dir)
        # Prevent recursive or exponentially expanded YAML merge keys.
        if any(isinstance(token, yaml.tokens.AliasToken) for token in yaml.scan(data)):
            return dict(available=False, reason='unsupported_roster_alias')
        raw = yaml.safe_load(data)
        if not isinstance(raw, dict) or not isinstance(raw.get('teammates'), dict):
            return dict(available=False, reason='invalid_roster')
        reason = 'router_unavailable'
        with _RouterSources(plugin).load() as (config, router, quota):
            # Parser diagnostics can contain raw user input; never log or forward them.
            config.logger = logging.Logger(config.__name__, level=logging.CRITICAL + 1)
            parsed = config.parse({'teammates': raw['teammates']})
            errors = ['Invalid roster setting' for _ in parsed.get('global_config_errors', [])]
            if raw.keys() - {'teammates'}:
                errors.append('Unknown roster field')
                parsed['global_config_errors'] = errors
            invalid = parsed.get('invalid_teammates', {})
            roles = set(parsed['teammates'])
            warnings = {}
            for i, name in enumerate(invalid, 1):
                if not isinstance(name, str) or not re.fullmatch(r'[\w.-]{1,100}', name):
                    name = f'Invalid name #{i}'
                warnings[name] = ['Invalid role']
            metrics = _router_metrics(profile_dir)
            snapshot_file = _safe_snapshot_path(snapshot_path)
            snapshot = None
            if snapshot_file and snapshot_file.stat().st_size <= _MAX_SNAPSHOT_BYTES:
                snapshot = quota.read_snapshot(snapshot_file)
            now = datetime.now(timezone.utc)
            recommendations = {}
            for cap in config.CAPABILITIES:
                result = router.recommend(parsed, snapshot, metrics, now=now, capability=cap)
                top = result.get('recommended') or {}
                row = {key: top.get(key) for key in ('teammate', 'route', 'model', 'score', 'quota_unknown')}
                row['excluded_count'] = len(result.get('excluded', []))
                recommendations[cap] = row
            return dict(available=True, roster_path=path.name, role_count=len(roles.union(invalid)),
                        valid_count=len(roles.difference(invalid)), global_config_errors=errors,
                        invalid_teammates=warnings, recommendations=recommendations)
    except Exception:
        # Missing/incompatible optional plugin or malformed YAML must not break Runtime.
        return dict(available=False, reason=reason)


def _inspect_teammates_db(profile_dir: pathlib.Path, limit: int) -> dict[str, Any]:
    db_path = profile_dir / "plugin-data" / "hermes-teammates" / "data.db"
    if not db_path.is_file():
        return {"available": False, "db_path": str(db_path), "total_runs": 0, "live_runs": 0, "recent_runs": [], "by_role": []}

    conn = _connect_sqlite_ro(db_path)
    try:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
        has_session_mode = "session_mode" in cols
        has_parent_run = "parent_run_id" in cols
        has_effort = "requested_effort" in cols
        has_reasoning = "tokens_reasoning" in cols
        has_usage_src = "usage_source" in cols

        total_runs = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
        live_runs = int(conn.execute("SELECT COUNT(*) FROM runs WHERE status='running'").fetchone()[0])

        select_cols = [
            "run_id",
            "teammate",
            "provider",
            "model",
            "requested_effort" if has_effort else "NULL AS requested_effort",
            "status",
            "session_mode" if has_session_mode else "NULL AS session_mode",
            "parent_run_id" if has_parent_run else "NULL AS parent_run_id",
            "kanban_board",
            "kanban_task",
            "created_at",
            "completed_at",
            "tokens_total",
            "tokens_cache_read",
            "tokens_reasoning" if has_reasoning else "NULL AS tokens_reasoning",
            "usage_source" if has_usage_src else "NULL AS usage_source",
            "error",
        ]
        recent_rows = conn.execute(
            f"SELECT {', '.join(select_cols)} FROM runs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()

        now = time.time()
        recent_runs: list[dict[str, Any]] = []
        for r in recent_rows:
            created = r["created_at"]
            completed = r["completed_at"]
            dur = (
                round(float(completed) - float(created), 1)
                if created is not None and completed is not None
                else (round(now - float(created), 1) if created is not None and r["status"] == "running" else None)
            )
            recent_runs.append(
                {
                    "run_id": r["run_id"],
                    "teammate": r["teammate"],
                    "provider": r["provider"],
                    "model": r["model"],
                    "requested_effort": r["requested_effort"],
                    "status": r["status"],
                    "session_mode": r["session_mode"],
                    "parent_run_id": r["parent_run_id"],
                    "kanban_board": r["kanban_board"],
                    "kanban_task": r["kanban_task"],
                    "created_at": _iso_utc(created),
                    "completed_at": _iso_utc(completed),
                    "duration_seconds": dur,
                    "tokens_total": r["tokens_total"],
                    "tokens_cache_read": r["tokens_cache_read"],
                    "tokens_reasoning": r["tokens_reasoning"],
                    "usage_source": r["usage_source"],
                    "error": r["error"],
                }
            )

        fork_expr = "SUM(CASE WHEN session_mode='forked' THEN 1 ELSE 0 END)" if has_session_mode else "0"
        agg_rows = conn.execute(
            f"""
            SELECT teammate, provider, model,
                   COUNT(*) AS total,
                   SUM(CASE WHEN status='succeeded' THEN 1 ELSE 0 END) AS succeeded,
                   SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                   SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS running,
                   SUM(CASE WHEN status='cancelled' THEN 1 ELSE 0 END) AS cancelled,
                   {fork_expr} AS forked,
                   ROUND(AVG(CASE WHEN completed_at IS NOT NULL AND created_at IS NOT NULL
                                  THEN completed_at - created_at END), 1) AS avg_duration_seconds,
                   SUM(COALESCE(tokens_total, 0)) AS sum_tokens,
                   SUM(COALESCE(tokens_cache_read, 0)) AS sum_cache_read
            FROM runs
            GROUP BY teammate, provider, model
            ORDER BY total DESC, teammate ASC
            """
        ).fetchall()
        by_role = [dict(r) for r in agg_rows]

        return {
            "available": True,
            "db_path": str(db_path),
            "total_runs": total_runs,
            "live_runs": live_runs,
            "recent_runs": recent_runs,
            "by_role": by_role,
        }
    finally:
        conn.close()


def _inspect_work_dir(profile_dir: pathlib.Path, live_runs: int) -> dict[str, Any]:
    work_dir = profile_dir / "plugin-data" / "hermes-teammates" / "work"
    if not work_dir.is_dir():
        return {"exists": False, "path": str(work_dir), "count": 0, "entries": [], "orphan_warning": False}
    now = time.time()
    entries: list[dict[str, Any]] = []
    for child in sorted(work_dir.iterdir(), key=lambda p: p.name):
        try:
            st = child.stat()
            age_s = round(max(0.0, now - st.st_mtime), 1)
        except OSError:
            age_s = None
        entries.append({"name": child.name, "is_dir": child.is_dir(), "age_seconds": age_s})
    orphan_warning = len(entries) > live_runs
    return {
        "exists": True,
        "path": str(work_dir),
        "count": len(entries),
        "entries": entries[:50],
        "orphan_warning": orphan_warning,
    }


def _default_provider_router_snapshot_path() -> pathlib.Path | None:
    override = (os.environ.get('PROVIDER_ROUTER_LATEST_SNAPSHOT') or os.environ.get('PROVIDER_ROUTER_SNAPSHOT', '')).strip()
    if override:
        return pathlib.Path(override).expanduser()
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return pathlib.Path(local_app) / "ProviderRouter" / "latest-snapshot.json"
    return None


def _safe_snapshot_path(path: pathlib.Path | None) -> pathlib.Path | None:
    path = path or _default_provider_router_snapshot_path()
    if not path or path.suffix.lower() != '.json' or path.name.startswith('.') or ':' in path.name:
        return None
    if re.search('auth|secret|credential|config|token|key', path.name, re.I):
        return None
    try:
        if _unlinked(path, path.parent) and path.is_file() and path.stat().st_nlink == 1:
            return path
    except OSError:
        pass
    return None


def _format_countdown(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s"
    mins, rem_s = divmod(sec, 60)
    hours, rem_m = divmod(mins, 60)
    days, rem_h = divmod(hours, 24)
    if days > 0:
        return f"{days}d{rem_h}h"
    if hours > 0:
        return f"{hours}h{rem_m}m"
    return f"{rem_m}m{rem_s:02d}s"


def _seconds_until_iso(iso_ts: Any, now_dt: datetime) -> float | None:
    if not isinstance(iso_ts, str) or not iso_ts.strip():
        return None
    try:
        dt = datetime.fromisoformat(iso_ts.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return round(max(0.0, (dt - now_dt).total_seconds()), 1)
    except ValueError:
        return None


def _inspect_quota_snapshot(snapshot_path: pathlib.Path | None = None) -> dict[str, Any]:
    path = _safe_snapshot_path(snapshot_path)
    if path is None:
        return {"available": False}
    try:
        with path.open('rb') as stream:
            raw = stream.read(_MAX_SNAPSHOT_BYTES + 1)
        if len(raw) > _MAX_SNAPSHOT_BYTES:
            return {"available": False, "error": "snapshot_too_large"}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return {"available": False, "error": "snapshot_invalid"}
    except Exception as exc:
        return {"available": False, "error": f"{type(exc).__name__}"}

    now_dt = datetime.now(timezone.utc)
    observed = data.get("observed_utc")
    age_seconds = None
    if isinstance(observed, str):
        try:
            dt = datetime.fromisoformat(observed.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_seconds = round(max(0.0, (now_dt - dt).total_seconds()), 1)
        except ValueError:
            pass

    paid_summary: dict[str, Any] = {}
    paid = data.get("paid")
    if isinstance(paid, dict):
        for name, entry in paid.items():
            if not isinstance(entry, dict):
                continue
            buckets = entry.get("buckets") if isinstance(entry.get("buckets"), dict) else {}
            compact_buckets: dict[str, Any] = {}
            for bname, bval in buckets.items():
                if not isinstance(bval, dict):
                    continue
                reset_utc = bval.get("reset_utc")
                reset_secs = _seconds_until_iso(reset_utc, now_dt)
                b_out: dict[str, Any] = {
                    "remaining_pct": bval.get("remaining_pct"),
                    "reset_utc": reset_utc,
                }
                if bval.get("effective_pct") is not None:
                    b_out["effective_pct"] = bval.get("effective_pct")
                if reset_secs is not None:
                    b_out["reset_in_seconds"] = reset_secs
                    b_out["reset_in"] = _format_countdown(reset_secs)
                compact_buckets[bname] = b_out

            source = entry.get("source")
            retry_after = entry.get("retry_after_utc")
            retry_secs = _seconds_until_iso(retry_after, now_dt)
            err = entry.get("error")
            if source == "cooldown" or retry_after:
                pool_status = "cooldown"
            elif err:
                pool_status = "error"
            elif compact_buckets:
                pool_status = "ok"
            else:
                pool_status = "unknown"

            p_out: dict[str, Any] = {
                "source": source,
                "binding": entry.get("binding"),
                "status": pool_status,
                "buckets": compact_buckets,
            }
            if retry_after:
                p_out["retry_after_utc"] = retry_after
                if retry_secs is not None:
                    p_out["retry_in_seconds"] = retry_secs
                    p_out["retry_in"] = _format_countdown(retry_secs)
            if err:
                p_out["error"] = str(err)[:240]
            paid_summary[name] = p_out

    gw = data.get("gateway") if isinstance(data.get("gateway"), dict) else {}
    cfg_routes = gw.get("configured_routes") if isinstance(gw.get("configured_routes"), dict) else {}
    vkeys = cfg_routes.get("virtual_keys") if isinstance(cfg_routes.get("virtual_keys"), dict) else {}
    free_vk = vkeys.get("free-cloud") if isinstance(vkeys, dict) else {}
    free_aliases_raw = cfg_routes.get("free_aliases")
    if isinstance(free_aliases_raw, dict):
        free_aliases = sorted(str(k) for k in free_aliases_raw.keys())
    elif isinstance(free_aliases_raw, list):
        free_aliases = [str(x) for x in free_aliases_raw if x]
    else:
        free_aliases = []
    local_ls = (data.get("local") or {}).get("llama_swap") if isinstance(data.get("local"), dict) else {}

    return {
        "available": True,
        "observed_utc": observed,
        "age_seconds": age_seconds,
        "paid": paid_summary,
        "bifrost_gateway": {
            "status": gw.get("status"),
            "free_cloud_limit": free_vk.get("request_max_limit") if isinstance(free_vk, dict) else None,
            "free_cloud_window": free_vk.get("request_reset_duration") if isinstance(free_vk, dict) else None,
            "free_aliases": free_aliases,
        },
        "llama_swap": {
            "status": local_ls.get("status") if isinstance(local_ls, dict) else None,
            "paused": local_ls.get("paused") if isinstance(local_ls, dict) else None,
            "loaded_models": local_ls.get("loaded_models") if isinstance(local_ls, dict) else [],
            "detail": local_ls.get("detail") if isinstance(local_ls, dict) else None,
        },
    }


def _summarize_gateway(info: dict[str, Any]) -> dict[str, Any]:
    ident = info.get("identify") or {}
    status = info.get("status") or {}
    platforms_raw = status.get("platforms") if isinstance(status.get("platforms"), dict) else {}
    platforms = {
        name: {
            "state": p.get("state"),
            "needs_attention": p.get("needs_attention"),
            "error_code": p.get("error_code"),
        }
        for name, p in platforms_raw.items()
        if isinstance(p, dict)
    }
    served_raw = ident.get("served_profiles") or status.get("served_profiles") or []
    served_profiles: list[str] = []
    if isinstance(served_raw, list):
        for item in served_raw:
            if isinstance(item, dict):
                val = item.get("home") or item.get("profile_id")
                if isinstance(val, str):
                    served_profiles.append(val)
            elif isinstance(item, str):
                served_profiles.append(item)

    return {
        "online": True,
        "pid": ident.get("pid") or status.get("pid"),
        "version": ident.get("code_version") or status.get("code_version"),
        "state": ident.get("state"),
        "gateway_state": status.get("gateway_state"),
        "api_origin": ident.get("api_origin"),
        "authority_epoch": ident.get("authority_epoch"),
        "capabilities": ident.get("capabilities") or [],
        "served_profiles": served_profiles,
        "active_agents": status.get("active_agents"),
        "restart_requested": status.get("restart_requested"),
        "session_store": (status.get("session_store") or {}).get("status") if isinstance(status.get("session_store"), dict) else None,
        "platforms": platforms,
    }


def _gateway_pid_alive(pid: Any) -> bool:
    if type(pid) is not int or not 0 < pid <= 0x7fffffff:
        return False
    if os.name == "nt":
        # Windows os.kill(pid, 0) can terminate the process. Wait without signalling.
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32")
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _gateway_json(path: pathlib.Path) -> Any:
    limit = 1024 * 1024
    try:
        if path.is_file():
            with path.open("rb") as stream:
                raw = stream.read(limit + 1)
            if len(raw) <= limit:
                return json.loads(raw)
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _active_leases(home: pathlib.Path) -> dict[str, Any]:
    data = _gateway_json(home / "runtime" / "active_sessions.json")
    entries = data.get("entries") if isinstance(data, dict) else data
    surfaces: dict[str, int] = {}
    if isinstance(entries, list):
        for entry in entries[:1024]:
            surface = entry.get("surface") if isinstance(entry, dict) else None
            if not isinstance(surface, str) or not 0 < len(surface) <= 64 or not surface.isprintable():
                continue
            if _gateway_pid_alive(entry.get("pid")):
                surfaces[surface] = surfaces.get(surface, 0) + 1
    return {"count": sum(surfaces.values()), "surfaces": surfaces}


def _work_summary(data: dict[str, Any], source: str) -> dict[str, Any] | None:
    agents = data.get("active_agents")
    units = data.get("active_work")
    if source == "state_file" and units is None:
        # Outside draining, gateway_state may carry only the agent count.
        units = []
    if type(agents) is not int or not 0 <= agents <= 0x7fffffff or not isinstance(units, list):
        return None
    items = []
    for unit in units:
        if not isinstance(unit, dict):
            continue
        item = {}
        for key in ("kind", "type", "session", "session_key", "session_id", "id", "job_id", "model", "profile"):
            value = unit.get(key)
            if isinstance(value, str) and value[:128].isprintable():
                item[key] = value[:128]
            elif key in ("id", "session_id") and type(value) is int and 0 <= value < 2**63:
                item[key] = value
        for key in ("elapsed_s", "elapsed_seconds", "pid"):
            value = unit.get(key)
            if type(value) in (int, float) and 0 <= value <= 0x7fffffff:
                item[key] = value
        if item:
            items.append(item)
    return {"count": max(agents, len(units)), "active_agents": agents, "items": items, "source": source}


def _active_work(home: pathlib.Path, profile: str, online: bool, exchange_fn: Any) -> dict[str, Any]:
    # Default observes the whole gateway, including unprofiled delegations.
    params = None if profile == "default" else {"profile": profile}
    if online:
        try:
            data = hermes_gateway_pipe.query_control(home, "active-work", params=params, exchange_fn=exchange_fn)
            summary = _work_summary(data, "control_pipe")
            if summary is not None:
                return summary
        except (hermes_gateway_pipe.GatewayControlError, RecursionError):
            pass
    if params is None:
        state = _gateway_json(home / "gateway_state.json")
        if isinstance(state, dict) and isinstance(state.get("updated_at"), str):
            try:
                updated = datetime.fromisoformat(state["updated_at"].replace("Z", "+00:00"))
                age = (datetime.now(timezone.utc) - updated).total_seconds()
                if 0 <= age <= 120 and _gateway_pid_alive(state.get("pid")):
                    summary = _work_summary(state, "state_file")
                    if summary is not None:
                        return summary
            except (ValueError, TypeError, OverflowError):
                pass
    return {"count": None, "active_agents": None, "items": [], "source": "unavailable"}


def get_runtime_status(
    profile: str = "default",
    limit: int = 20,
    *,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
    snapshot_path: pathlib.Path | None = None,
    exchange_fn: Any = None,
) -> dict[str, Any]:
    """Collect read-only gateway health, teammates ledger, work/ hygiene, and quota status."""
    bounded_limit = max(1, min(100, int(limit)))
    state = hermes_core.load_bridge_state(plugin_root)
    root_home = pathlib.Path(hermes_home or state['hermes_home']).expanduser()
    requested = (profile or '').strip() or 'default'
    if requested in ('.', '..') or any(c in requested for c in '/\\:'):
        raise ValueError('Invalid profile name')
    resolved_profile, profile_dir = hermes_core.resolve_profile(requested, root_home, plugin_root)

    try:
        gw_raw = hermes_gateway_pipe.discover_gateway(root_home, resolved_profile, exchange_fn=exchange_fn)
        gateway = _summarize_gateway(gw_raw)
    except hermes_gateway_pipe.GatewayControlError as exc:
        gateway = {"online": False, "error_code": exc.code, "error": str(exc)}

    control_home = pathlib.Path(gw_raw["control_home"]) if gateway["online"] else root_home
    gateway["active_work"] = _active_work(control_home, resolved_profile, gateway["online"], exchange_fn)
    gateway["active_leases"] = _active_leases(profile_dir)

    teammates = _inspect_teammates_db(profile_dir, bounded_limit)
    trusted_home = pathlib.Path(state['hermes_home']).expanduser()
    if state.get('source_mode') == 'live' and root_home.absolute() != trusted_home.absolute():
        teammates['router'] = dict(available=False, reason='home_override')
    else:
        teammates['router'] = _inspect_teammates_router(
            profile_dir, state.get('source_mode'), snapshot_path, trusted_home=root_home)
    work = _inspect_work_dir(profile_dir, teammates.get("live_runs", 0))
    quotas = _inspect_quota_snapshot(snapshot_path)
    bridge_jobs: list[dict[str, Any]] = []
    jobs_db = hermes_jobs.default_jobs_db_path(plugin_root)
    if jobs_db.is_file():
        try:
            bridge_jobs = hermes_jobs.JobStore(jobs_db).list_recent(profile=resolved_profile, limit=min(bounded_limit, 20))
        except Exception:
            bridge_jobs = []

    return {
        "ok": True,
        "profile": resolved_profile,
        "profile_dir": str(profile_dir),
        "gateway": gateway,
        "teammates": teammates,
        "work_dir": work,
        "quotas": quotas,
        "bridge_jobs": bridge_jobs,
    }
