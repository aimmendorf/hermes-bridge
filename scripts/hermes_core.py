"""Core library for the Antigravity <-> Hermes Agent Desktop bridge.

Provides profile discovery, §-delimited memory reads/writes with strict
character budgets, read-only SQLite FTS5 session search, kanban/projects/cron
inspection, skills catalog access, and live rules/AGENTS.md synchronization.
"""

from __future__ import annotations

import json
import os
import pathlib
import platform
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from typing import Any

try:
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows fallback
    msvcrt = None  # type: ignore[assignment]

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
BRIDGE_STATE_PATH = PLUGIN_ROOT / "bridge_state.json"
RULES_AGENTS_PATH = PLUGIN_ROOT / "rules" / "AGENTS.md"
BACKUPS_DIR = PLUGIN_ROOT / "backups"
DEFAULT_IMPORTED_HOME = pathlib.Path.home() / ".hermes-bridge" / "data"


def get_default_hermes_home() -> pathlib.Path:
    """Resolve the default Hermes data directory for the current OS."""
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return pathlib.Path(env_home).expanduser()

    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            return pathlib.Path(local_app) / "hermes"
        return pathlib.Path.home() / "AppData" / "Local" / "hermes"

    if sys.platform == "darwin":
        candidates = [
            pathlib.Path.home() / "Library" / "Application Support" / "hermes",
            pathlib.Path.home() / ".hermes",
            DEFAULT_IMPORTED_HOME,
        ]
        for cand in candidates:
            if cand.exists():
                return cand
        return DEFAULT_IMPORTED_HOME

    # Linux / other POSIX
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    candidates = [
        pathlib.Path(xdg) / "hermes" if xdg else pathlib.Path.home() / ".local" / "share" / "hermes",
        pathlib.Path.home() / ".hermes",
        DEFAULT_IMPORTED_HOME,
    ]
    for cand in candidates:
        if cand.exists():
            return cand
    return DEFAULT_IMPORTED_HOME


DEFAULT_HERMES_HOME = get_default_hermes_home()

MEMORY_CAPS: dict[str, int] = {
    "memory": 2200,
    "user": 1375,
}
ENTRY_SEPARATOR = "\n§\n"
MAX_BACKUPS_PER_KEY = 20
SKILL_CATEGORIES_EXCLUDED_ON_WINDOWS = {"apple"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts_slug() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def load_bridge_state(plugin_root: pathlib.Path | None = None) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    state_path = root / "bridge_state.json"
    default_state: dict[str, Any] = {
        "hermes_home": str(get_default_hermes_home()),
        "active_profile": "default",
        "source_mode": "live",
    }
    if not state_path.exists():
        return default_state
    try:
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            merged = {**default_state, **loaded}
            return merged
    except Exception:
        pass
    return default_state


def save_bridge_state(state: dict[str, Any], plugin_root: pathlib.Path | None = None) -> None:
    root = plugin_root or PLUGIN_ROOT
    state_path = root / "bridge_state.json"
    _atomic_write_text(state_path, json.dumps(state, indent=2) + "\n")


def _atomic_write_text(target: pathlib.Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def _lock_file(lock_path: pathlib.Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+", encoding="utf-8")
    try:
        if msvcrt is not None:
            deadline = time.monotonic() + 3.0
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock {lock_path}")
                    time.sleep(0.05)
        elif fcntl is not None:
            deadline = time.monotonic() + 3.0
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for lock {lock_path}")
                    time.sleep(0.05)
        yield
    finally:
        if msvcrt is not None:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        elif fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _backup_file(src: pathlib.Path, key: str, backups_dir: pathlib.Path | None = None) -> None:
    if not src.exists():
        return
    bdir = backups_dir or BACKUPS_DIR
    bdir.mkdir(parents=True, exist_ok=True)
    safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", key)
    dest = bdir / f"{safe_key}.{_ts_slug()}.bak"
    shutil.copy2(src, dest)
    existing = sorted(bdir.glob(f"{safe_key}.*.bak"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in existing[MAX_BACKUPS_PER_KEY:]:
        try:
            old.unlink()
        except OSError:
            pass


def get_hermes_home(
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> pathlib.Path:
    if hermes_home:
        return pathlib.Path(hermes_home).expanduser()
    state = load_bridge_state(plugin_root)
    return pathlib.Path(state.get("hermes_home") or get_default_hermes_home()).expanduser()


def list_profiles(
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    home = get_hermes_home(hermes_home, plugin_root)
    state = load_bridge_state(plugin_root)
    active = state.get("active_profile", "default")
    profiles: list[dict[str, Any]] = []

    if home.exists():
        has_default_content = any(
            (home / marker).exists()
            for marker in ("SOUL.md", "memories", "state.db", "skills", "kanban.db", "projects.db")
        )
        if has_default_content or not (home / "profiles").is_dir():
            profiles.append(
                {
                    "name": "default",
                    "path": str(home),
                    "active": active == "default",
                    "has_soul": (home / "SOUL.md").exists(),
                    "has_state_db": (home / "state.db").exists(),
                }
            )
        pdir = home / "profiles"
        if pdir.is_dir():
            for child in sorted(pdir.iterdir(), key=lambda p: p.name.lower()):
                if child.is_dir() and not child.name.startswith("."):
                    profiles.append(
                        {
                            "name": child.name,
                            "path": str(child),
                            "active": active == child.name,
                            "has_soul": (child / "SOUL.md").exists(),
                            "has_state_db": (child / "state.db").exists(),
                        }
                    )
    return profiles


def resolve_profile(
    profile: str | None = None,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> tuple[str, pathlib.Path]:
    state = load_bridge_state(plugin_root)
    home = pathlib.Path(hermes_home).expanduser() if hermes_home else pathlib.Path(state["hermes_home"]).expanduser()
    requested = (profile or "").strip()
    if requested:
        if requested == "default":
            return "default", home
        candidate = home / "profiles" / requested
        if not candidate.is_dir():
            available = [p["name"] for p in list_profiles(home, plugin_root)]
            raise ValueError(f"Unknown Hermes profile '{requested}'. Available: {available}")
        return requested, candidate

    active = (state.get("active_profile") or "default").strip()
    if active == "default":
        if home.exists() and not any((home / m).exists() for m in ("SOUL.md", "memories", "state.db", "skills")):
            profs = list_profiles(home, plugin_root)
            if profs and profs[0]["name"] != "default":
                return profs[0]["name"], pathlib.Path(profs[0]["path"])
        return "default", home

    candidate = home / "profiles" / active
    if candidate.is_dir():
        return active, candidate

    # Graceful fallback to first available profile (or uninitialized default)
    profs = list_profiles(home, plugin_root)
    if profs:
        return profs[0]["name"], pathlib.Path(profs[0]["path"])
    return "default", home


def set_hermes_source(
    hermes_home: str | pathlib.Path,
    active_profile: str | None = None,
    source_mode: str = "live",
    last_import: dict[str, Any] | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    home = pathlib.Path(hermes_home).expanduser().resolve()
    if not home.exists():
        raise FileNotFoundError(f"Hermes data directory does not exist: {home}")
    state = load_bridge_state(root)
    state["hermes_home"] = str(home)
    state["source_mode"] = source_mode
    if last_import is not None:
        state["last_import"] = last_import
    profs = list_profiles(home, root)
    prof_names = [p["name"] for p in profs]
    chosen = (active_profile or "").strip()
    if chosen:
        if chosen not in prof_names and chosen != "default":
            raise ValueError(f"Profile '{chosen}' not found in {home}. Available: {prof_names}")
    else:
        prev = state.get("active_profile", "")
        if prev in prof_names:
            chosen = prev
        elif prof_names:
            chosen = prof_names[0]
        else:
            chosen = "default"
    state["active_profile"] = chosen
    save_bridge_state(state, root)
    sync_info = sync_agents_rule(hermes_home=home, plugin_root=root, profile=chosen)
    return {
        "hermes_home": str(home),
        "active_profile": chosen,
        "source_mode": source_mode,
        "profiles": list_profiles(home, root),
        "rules_synced": sync_info,
    }


def switch_profile(
    profile: str,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    state = load_bridge_state(root)
    home = pathlib.Path(hermes_home) if hermes_home else pathlib.Path(state["hermes_home"])
    resolved_name, _ = resolve_profile(profile, home, root)
    state["hermes_home"] = str(home)
    state["active_profile"] = resolved_name
    save_bridge_state(state, root)
    sync_info = sync_agents_rule(hermes_home=home, plugin_root=root, profile=resolved_name)
    return {
        "active_profile": resolved_name,
        "rules_synced": sync_info,
    }


def parse_entries(raw_text: str) -> list[str]:
    normalized = raw_text.replace("\r\n", "\n").strip()
    if not normalized:
        return []
    parts = re.split(r"\n§\n", normalized)
    entries = [p.strip() for p in parts if p.strip()]
    return entries


def format_entries(entries: list[str]) -> str:
    cleaned = [e.replace("\r\n", "\n").strip() for e in entries if e and e.strip()]
    return ENTRY_SEPARATOR.join(cleaned)


def _find_duplicate_hints(entries: list[str]) -> list[dict[str, Any]]:
    hints: list[dict[str, Any]] = []
    seen_prefixes: dict[str, int] = {}
    for idx, entry in enumerate(entries):
        norm = re.sub(r"\s+", " ", entry.lower()).strip()
        prefix = norm[:64]
        if prefix in seen_prefixes:
            hints.append(
                {
                    "indices": [seen_prefixes[prefix], idx],
                    "reason": "Shared opening prefix; candidates for consolidation",
                    "preview": entry[:90],
                }
            )
        else:
            seen_prefixes[prefix] = idx

    # Generic token-overlap check across entries to spot likely duplicates
    stop = {"the", "and", "for", "with", "that", "this", "from", "are", "not", "use", "has", "have"}
    token_sets = [
        {t for t in re.findall(r"[a-z0-9_]{4,}", e.lower()) if t not in stop}
        for e in entries
    ]
    flagged_pairs: set[tuple[int, int]] = set()
    for i in range(len(entries)):
        if len(token_sets[i]) < 4:
            continue
        for j in range(i + 1, len(entries)):
            if len(token_sets[j]) < 4:
                continue
            overlap = token_sets[i] & token_sets[j]
            smaller = min(len(token_sets[i]), len(token_sets[j]))
            if smaller and (len(overlap) / smaller) >= 0.5 and (i, j) not in flagged_pairs:
                flagged_pairs.add((i, j))
                hints.append(
                    {
                        "indices": [i, j],
                        "reason": "High keyword overlap; candidates for merging to save budget",
                        "preview": entries[i][:90],
                    }
                )
    return hints


def read_memory_file(path: pathlib.Path, cap: int | None) -> dict[str, Any]:
    raw = path.read_text(encoding="utf-8") if path.exists() else ""
    normalized = raw.replace("\r\n", "\n")
    entries = parse_entries(normalized)
    chars = len(normalized)
    utf8_bytes = len(normalized.encode("utf-8"))
    info: dict[str, Any] = {
        "path": str(path),
        "exists": path.exists(),
        "raw": normalized,
        "entries": entries,
        "char_count": chars,
        "byte_count": utf8_bytes,
    }
    if cap is not None:
        info["cap"] = cap
        info["remaining_chars"] = cap - chars
        info["pct_used"] = round((chars / cap) * 100.0, 1) if cap else 0.0
        info["over_cap"] = chars > cap
        info["duplicate_hints"] = _find_duplicate_hints(entries)
    return info


def get_context(
    profile: str | None = None,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    state = load_bridge_state(root)
    name, pdir = resolve_profile(profile, hermes_home, root)
    home = get_hermes_home(hermes_home, root)
    profiles = list_profiles(home, root)
    initialized = home.exists() and len(profiles) > 0
    mem_dir = pdir / "memories"
    memory = read_memory_file(mem_dir / "MEMORY.md", MEMORY_CAPS["memory"])
    user = read_memory_file(mem_dir / "USER.md", MEMORY_CAPS["user"])
    soul_path = pdir / "SOUL.md"
    soul_raw = soul_path.read_text(encoding="utf-8").replace("\r\n", "\n") if soul_path.exists() else ""
    return {
        "hermes_home": str(home),
        "initialized": initialized,
        "platform": platform.system(),
        "source_mode": state.get("source_mode", "live"),
        "last_import": state.get("last_import"),
        "active_profile": state.get("active_profile", name),
        "profile": name,
        "profile_dir": str(pdir),
        "profiles": profiles,
        "soul": {
            "path": str(soul_path),
            "exists": soul_path.exists(),
            "content": soul_raw,
            "char_count": len(soul_raw),
        },
        "memory": memory,
        "user": user,
    }


def update_memory(
    target: str,
    action: str,
    content: str = "",
    index: int | None = None,
    match_text: str | None = None,
    profile: str | None = None,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    target_norm = target.strip().lower()
    action_norm = action.strip().lower()
    if target_norm not in ("memory", "user", "soul"):
        raise ValueError("target must be one of: memory, user, soul")
    if action_norm not in ("add", "replace", "remove", "set_all"):
        raise ValueError("action must be one of: add, replace, remove, set_all")

    name, pdir = resolve_profile(profile, hermes_home, root)
    home = get_hermes_home(hermes_home)

    if target_norm == "soul":
        file_path = pdir / "SOUL.md"
        cap = None
    elif target_norm == "memory":
        file_path = pdir / "memories" / "MEMORY.md"
        cap = MEMORY_CAPS["memory"]
    else:
        file_path = pdir / "memories" / "USER.md"
        cap = MEMORY_CAPS["user"]

    lock_path = file_path.with_name(file_path.name + ".lock")
    with _lock_file(lock_path):
        current_raw = file_path.read_text(encoding="utf-8") if file_path.exists() else ""
        if target_norm == "soul":
            if action_norm in ("replace", "set_all"):
                new_text = content.replace("\r\n", "\n").strip()
            elif action_norm == "add":
                base = current_raw.replace("\r\n", "\n").strip()
                add_txt = content.replace("\r\n", "\n").strip()
                new_text = f"{base}\n\n{add_txt}" if base else add_txt
            else:
                raise ValueError("SOUL.md does not support 'remove'; use 'replace' or 'set_all'")
        else:
            entries = parse_entries(current_raw)
            if action_norm == "add":
                addition = content.replace("\r\n", "\n").strip()
                if not addition:
                    raise ValueError("content is required for action='add'")
                entries.append(addition)
            elif action_norm == "replace":
                replacement = content.replace("\r\n", "\n").strip()
                if not replacement:
                    raise ValueError("content is required for action='replace'")
                target_idx = _resolve_entry_index(entries, index, match_text)
                entries[target_idx] = replacement
            elif action_norm == "remove":
                target_idx = _resolve_entry_index(entries, index, match_text)
                entries.pop(target_idx)
            elif action_norm == "set_all":
                entries = parse_entries(content)
            new_text = format_entries(entries)

        if cap is not None and len(new_text) > cap:
            raise ValueError(
                f"{target_norm.upper()}.md exceeds Hermes character budget: "
                f"{len(new_text)}/{cap} chars (+{len(new_text) - cap} over). "
                "Shorten or consolidate entries before saving."
            )

        _backup_file(file_path, f"{name}_{target_norm}", root / "backups")
        _atomic_write_text(file_path, new_text)

    state = load_bridge_state(root)
    synced = None
    if name == state.get("active_profile", "default"):
        synced = sync_agents_rule(hermes_home=home, plugin_root=root, profile=name)

    updated = read_memory_file(file_path, cap) if target_norm != "soul" else {
        "path": str(file_path),
        "content": new_text,
        "char_count": len(new_text),
    }
    return {
        "ok": True,
        "profile": name,
        "target": target_norm,
        "action": action_norm,
        "updated": updated,
        "rules_synced": synced,
    }


def _resolve_entry_index(
    entries: list[str], index: int | None, match_text: str | None
) -> int:
    if index is not None:
        if index < 0 or index >= len(entries):
            raise ValueError(f"Entry index {index} out of range (0..{len(entries) - 1})")
        return index
    if match_text:
        needle = match_text.lower().strip()
        hits = [i for i, e in enumerate(entries) if needle in e.lower()]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise ValueError(f"match_text '{match_text}' matched multiple entries: {hits}")
        raise ValueError(f"match_text '{match_text}' matched no entries")
    raise ValueError("Either index or match_text is required for replace/remove")


def _open_ro_sqlite(db_path: pathlib.Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


_SECRET_PATTERNS = (
    re.compile(r"hermes-gateway-ticket\.[A-Za-z0-9_-]+"),
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|gsk_[A-Za-z0-9]{20,})\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r'''(?i)\b(?:\w*token|\w*api[_-]?key|password|secret)["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;]+)'''),
)


def redact_text(text: str | None) -> str:
    out = str(text or "")
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub("<REDACTED>", out)
    return out


def resolve_project_for_workdir(workdir, project_id=None, profile=None, hermes_home=None, plugin_root=None):
    """Resolve an explicit active project or the deepest enclosing registered folder."""
    if not project_id and not workdir:
        return None
    _, directory = resolve_profile(profile, hermes_home, plugin_root)
    path = directory / "projects.db"
    if not path.is_file():
        if project_id:
            raise ValueError("No projects database for the selected profile")
        return None
    with closing(_open_ro_sqlite(path)) as db:
        if project_id:
            rows = db.execute("SELECT id, slug FROM projects WHERE COALESCE(archived, 0)=0").fetchall()
            for row in rows:
                if row['id'] == project_id:
                    return project_id
            ids = [r['id'] for r in rows if (r['slug'] or '').casefold() == project_id.casefold()]
            if len(ids) != 1:
                raise ValueError("Unknown, archived or ambiguous project ID or slug")
            return ids[0]
        cwd = pathlib.Path(workdir).expanduser().resolve()
        best, depth = None, -1
        for pid, folder in db.execute("""
            SELECT p.id, f.path FROM project_folders f JOIN projects p ON p.id=f.project_id
            WHERE COALESCE(p.archived, 0)=0
            UNION ALL SELECT id, primary_path FROM projects WHERE COALESCE(archived, 0)=0
        """):
            if folder:
                # Native Windows paths compare whole components case-insensitively.
                parent = pathlib.Path(folder).expanduser().resolve()
                if len(parent.parts) > depth and cwd.is_relative_to(parent):
                    best, depth = pid, len(parent.parts)
        return best


def session_hygiene(profile="", min_active_messages=100, min_active_kb=250, include_ended=False,
                    limit=25, hermes_home=None, plugin_root=None):
    """Measure active UTF-8 bytes inside SQLite; never return message bodies."""
    name, directory = resolve_profile(profile or None, hermes_home, plugin_root)
    with closing(_open_ro_sqlite(directory / "state.db")) as db:
        msg_cols = {row["name"] for row in db.execute("PRAGMA table_info(messages)").fetchall()}
        live_filter = (
            "COALESCE(m.active,1)=1 AND COALESCE(m.compacted,0)=0"
            if "active" in msg_cols
            else "COALESCE(m.compacted,0)=0"
        )
        rows = db.execute(f"""
            SELECT s.id AS session_id, s.title, s.source, s.cwd, s.project_id,
                   CASE WHEN s.ended_at IS NULL THEN 'open' ELSE 'ended' END AS status,
                   s.pinned, s.input_tokens, s.cache_read_tokens, s.last_activity_at,
                   s.compression_failure_error,
                   COUNT(m.session_id) FILTER (WHERE {live_filter}) AS active_messages,
                   COUNT(m.session_id) FILTER (WHERE m.compacted<>0) AS compacted_messages,
                   COALESCE(SUM(length(CAST(m.content AS BLOB))) FILTER (
                       WHERE {live_filter}), 0) / 1024.0 AS active_kb
            FROM sessions s LEFT JOIN messages m ON m.session_id=s.id
            WHERE COALESCE(s.archived,0)=0 AND (? OR s.ended_at IS NULL)
            GROUP BY s.id ORDER BY active_kb DESC, s.id LIMIT ?
        """, (include_ended, max(0, limit))).fetchall()
    sessions = []
    for row in rows:
        item = dict(row)
        for field in ('title', 'compression_failure_error', 'source', 'cwd'):
            if item[field]:
                item[field] = redact_text(item[field])
        item['pinned'] = bool(item['pinned'])
        item['needs_rollover'] = (item['active_messages'] >= min_active_messages or
                                  item['active_kb'] >= min_active_kb)
        sessions.append(item)
    return {'profile': name, 'sessions': sessions}


def session_archive_state(directory: pathlib.Path, session_id: str) -> tuple[bool, int]:
    """Require one exact ID and capture its optimistic concurrency guard."""
    if not session_id.strip() or session_id != session_id.strip():
        raise ValueError('An exact session ID is required')
    with closing(_open_ro_sqlite(directory / 'state.db')) as db:
        rows = db.execute('SELECT archived, runtime_revision FROM sessions WHERE id=? COLLATE BINARY',
                          (session_id,)).fetchall()
    if len(rows) != 1:
        raise ValueError('Unknown or ambiguous session ID; supply the full ID')
    return bool(rows[0]['archived']), int(rows[0]['runtime_revision'] or 0)


def _sanitize_fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    if not tokens:
        return '""'
    return " ".join(f'"{t}"' for t in tokens)


def _make_excerpt(text: str, query: str, width: int = 180) -> str:
    clean = re.sub(r"\s+", " ", (text or "")).strip()
    if not clean:
        return ""
    terms = [t for t in re.findall(r"[A-Za-z0-9_]+", query) if len(t) >= 2]
    lower = clean.lower()
    hit_idx = -1
    for term in terms:
        pos = lower.find(term.lower())
        if pos != -1:
            hit_idx = pos
            break
    if hit_idx == -1 or len(clean) <= width:
        return clean[:width] + ("..." if len(clean) > width else "")
    start = max(0, hit_idx - width // 3)
    end = min(len(clean), start + width)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(clean) else ""
    return prefix + clean[start:end] + suffix


def search_sessions(
    query: str = "",
    profile: str | None = None,
    limit: int = 20,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    name, pdir = resolve_profile(profile, hermes_home, root)
    db_path = pdir / "state.db"
    if not db_path.exists():
        return {"profile": name, "db_path": str(db_path), "sessions": [], "note": "state.db not found"}

    limit = max(1, min(int(limit), 100))
    q = (query or "").strip()
    conn = _open_ro_sqlite(db_path)
    try:
        if not q:
            rows = conn.execute(
                """
                SELECT id, source, model, title, cwd, git_branch,
                       started_at, last_activity_at, message_count,
                       tool_call_count, input_tokens, output_tokens
                FROM sessions
                WHERE COALESCE(hidden, 0) = 0
                ORDER BY COALESCE(last_activity_at, started_at) DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return {
                "profile": name,
                "query": "",
                "mode": "recent",
                "sessions": [_row_to_session(r) for r in rows],
            }

        # Try native FTS5 first, then sanitized token query, then LIKE fallback.
        for fts_expr in (q, _sanitize_fts_query(q)):
            try:
                rows = conn.execute(
                    """
                    SELECT s.id, s.source, s.model, s.title, s.cwd, s.git_branch,
                           s.started_at, s.last_activity_at, s.message_count,
                           s.tool_call_count, s.input_tokens, s.output_tokens,
                           COUNT(m.id) AS matched_messages,
                           MAX(CASE WHEN m.role <> 'tool' THEN m.id ELSE 0 END) AS best_msg_id,
                           MAX(m.id) AS any_msg_id
                    FROM messages_fts
                    JOIN messages m ON m.id = messages_fts.rowid
                    JOIN sessions s ON s.id = m.session_id
                    WHERE messages_fts MATCH ?
                      AND COALESCE(s.hidden, 0) = 0
                    GROUP BY s.id
                    ORDER BY COALESCE(s.last_activity_at, s.started_at) DESC
                    LIMIT ?
                    """,
                    (fts_expr, limit),
                ).fetchall()
                sessions = []
                for r in rows:
                    sdict = _row_to_session(r)
                    msg_id = sdict.pop("best_msg_id", 0) or sdict.pop("any_msg_id", 0)
                    sdict.pop("any_msg_id", None)
                    snippet_txt = ""
                    if msg_id:
                        mrow = conn.execute(
                            "SELECT content FROM messages WHERE id = ?", (msg_id,)
                        ).fetchone()
                        if mrow and mrow["content"]:
                            snippet_txt = _make_excerpt(mrow["content"], q)
                    sdict["snippet"] = snippet_txt
                    sessions.append(sdict)
                return {
                    "profile": name,
                    "query": q,
                    "mode": "fts5",
                    "sessions": sessions,
                }
            except sqlite3.OperationalError:
                continue

        like_pat = f"%{q}%"
        rows = conn.execute(
            """
            SELECT DISTINCT s.id, s.source, s.model, s.title, s.cwd, s.git_branch,
                   s.started_at, s.last_activity_at, s.message_count,
                   s.tool_call_count, s.input_tokens, s.output_tokens
            FROM sessions s
            LEFT JOIN messages m ON m.session_id = s.id
            WHERE COALESCE(s.hidden, 0) = 0
              AND (COALESCE(s.title, '') LIKE ? OR COALESCE(m.content, '') LIKE ?)
            ORDER BY COALESCE(s.last_activity_at, s.started_at) DESC
            LIMIT ?
            """,
            (like_pat, like_pat, limit),
        ).fetchall()
        return {
            "profile": name,
            "query": q,
            "mode": "like",
            "sessions": [_row_to_session(r) for r in rows],
        }
    finally:
        conn.close()


def _row_to_session(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    ts = d.get("last_activity_at") or d.get("started_at")
    d["last_activity_iso"] = (
        datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if isinstance(ts, (int, float)) and ts > 0
        else ""
    )
    return d


def get_session_messages(
    session_id: str,
    profile: str | None = None,
    limit: int = 40,
    include_tools: bool = False,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    name, pdir = resolve_profile(profile, hermes_home, root)
    db_path = pdir / "state.db"
    limit = max(1, min(int(limit), 200))
    conn = _open_ro_sqlite(db_path)
    try:
        srow = conn.execute(
            """
            SELECT id, source, model, title, cwd, git_branch,
                   started_at, last_activity_at, message_count,
                   tool_call_count, input_tokens, output_tokens
            FROM sessions WHERE id = ?
            """,
            (session_id,),
        ).fetchone()
        if srow is None:
            raise ValueError(f"Session '{session_id}' not found in profile '{name}'")

        if include_tools:
            mrows = conn.execute(
                """
                SELECT id, role, content, tool_name, timestamp
                FROM messages
                WHERE session_id = ? AND COALESCE(active, 1) = 1
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
            omitted_tool_count = 0
        else:
            omitted_tool_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM messages
                    WHERE session_id = ?
                      AND COALESCE(active, 1) = 1
                      AND (role = 'tool' OR TRIM(COALESCE(content, '')) = '')
                    """,
                    (session_id,),
                ).fetchone()[0]
            )
            mrows = conn.execute(
                """
                SELECT id, role, content, tool_name, timestamp
                FROM messages
                WHERE session_id = ?
                  AND COALESCE(active, 1) = 1
                  AND role <> 'tool'
                  AND TRIM(COALESCE(content, '')) <> ''
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()

        messages = []
        for r in reversed(mrows):
            content = r["content"] or ""
            max_len = 800 if r["role"] == "tool" else 2400
            truncated = len(content) > max_len
            messages.append(
                {
                    "id": r["id"],
                    "role": r["role"],
                    "tool_name": r["tool_name"],
                    "timestamp": r["timestamp"],
                    "content": content[:max_len] + ("..." if truncated else ""),
                    "truncated": truncated,
                }
            )
        return {
            "profile": name,
            "session": _row_to_session(srow),
            "include_tools": bool(include_tools),
            "omitted_tool_count": omitted_tool_count,
            "messages": messages,
        }
    finally:
        conn.close()


def _parse_frontmatter(text: str) -> dict[str, str]:
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}
    end = normalized.find("\n---\n", 4)
    if end == -1:
        return {}
    block = normalized[4:end].splitlines()
    meta: dict[str, str] = {}
    i = 0
    while i < len(block):
        line = block[i]
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val in (">-", ">", "|", "|-"):
                parts = []
                i += 1
                while i < len(block) and (block[i].startswith("  ") or not block[i].strip()):
                    parts.append(block[i].strip())
                    i += 1
                meta[key] = " ".join(p for p in parts if p)
                continue
            meta[key] = val.strip('"').strip("'")
        i += 1
    return meta


def _collect_mounted_skills_map() -> dict[str, list[str]]:
    mounts: dict[str, list[str]] = {}
    config_skills = pathlib.Path.home() / ".gemini" / "config" / "skills.json"
    configs: list[tuple[str, pathlib.Path]] = [("global", config_skills)]

    for root_dir in (
        pathlib.Path.home() / "claude",
        pathlib.Path.home() / "dev",
    ):
        if root_dir.is_dir():
            for child in root_dir.iterdir():
                sf = child / ".agents" / "skills.json"
                if sf.is_file():
                    configs.append((f"project:{child.name}", sf))

    for scope, cfg_path in configs:
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        for entry in data.get("entries", []):
            p = pathlib.Path(entry.get("path", ""))
            if not p.is_dir():
                continue
            include_only = set(entry.get("include_only", []) or [])
            exclude = set(entry.get("exclude", []) or [])
            for item in p.iterdir():
                if not item.is_dir() or not (item / "SKILL.md").is_file():
                    continue
                if include_only and item.name not in include_only:
                    continue
                if item.name in exclude:
                    continue
                mounts.setdefault(item.name, []).append(scope)
    return mounts


def list_skills(
    profile: str | None = None,
    category: str = "",
    query: str = "",
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    name, pdir = resolve_profile(profile, hermes_home, root)
    skills_dir = pdir / "skills"
    bundled_set: set[str] = set()
    manifest = skills_dir / ".bundled_manifest"
    if manifest.is_file():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if ":" in line:
                bundled_set.add(line.split(":", 1)[0].strip())

    mounts = _collect_mounted_skills_map()
    cat_filter = category.strip().lower()
    q = query.strip().lower()
    skills: list[dict[str, Any]] = []

    if skills_dir.is_dir():
        for md in sorted(skills_dir.rglob("SKILL.md")):
            rel = md.relative_to(skills_dir)
            parts = rel.parts
            if any(p.startswith(".") for p in parts):
                continue
            if len(parts) == 2:
                cat, sname = "custom", parts[0]
            elif len(parts) >= 3:
                cat, sname = parts[0], parts[-2]
            else:
                continue

            if cat_filter and cat.lower() != cat_filter:
                continue

            meta = _parse_frontmatter(md.read_text(encoding="utf-8", errors="replace"))
            display_name = meta.get("name") or sname
            desc = meta.get("description", "")
            if q and q not in display_name.lower() and q not in desc.lower() and q not in cat.lower():
                continue

            origin = "bundled" if sname in bundled_set else "custom"
            is_windows = sys.platform == "win32"
            platform_compat = (
                cat.lower() not in SKILL_CATEGORIES_EXCLUDED_ON_WINDOWS
                if is_windows
                else True
            )
            skills.append(
                {
                    "name": display_name,
                    "dir_name": sname,
                    "category": cat,
                    "origin": origin,
                    "windows_compatible": cat.lower() not in SKILL_CATEGORIES_EXCLUDED_ON_WINDOWS,
                    "platform_compatible": platform_compat,
                    "mounts": mounts.get(sname, []),
                    "description": desc,
                    "path": str(md),
                }
            )

    return {
        "profile": name,
        "skills_dir": str(skills_dir),
        "total": len(skills),
        "skills": skills,
    }


def read_skill(
    skill_name: str,
    profile: str | None = None,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    catalog = list_skills(profile=profile, hermes_home=hermes_home, plugin_root=plugin_root)
    needle = skill_name.strip().lower()
    match = next(
        (
            s
            for s in catalog["skills"]
            if s["name"].lower() == needle or s["dir_name"].lower() == needle
        ),
        None,
    )
    if match is None:
        raise ValueError(f"Skill '{skill_name}' not found in profile '{catalog['profile']}'")

    md_path = pathlib.Path(match["path"])
    skill_dir = md_path.parent
    extras: list[str] = []
    for sub in ("references", "scripts", "templates"):
        sdir = skill_dir / sub
        if sdir.is_dir():
            for f in sorted(sdir.rglob("*")):
                if f.is_file():
                    extras.append(str(f.relative_to(skill_dir)).replace("\\", "/"))
    return {
        **match,
        "content": md_path.read_text(encoding="utf-8"),
        "extras": extras,
    }


def save_skill(
    category: str,
    skill_name: str,
    content: str,
    profile: str | None = None,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    name, pdir = resolve_profile(profile, hermes_home, root)
    cat = re.sub(r"[^a-z0-9_-]+", "-", category.strip().lower()).strip("-")
    sname = re.sub(r"[^a-z0-9_-]+", "-", skill_name.strip().lower()).strip("-")
    if not sname:
        raise ValueError("skill_name must not be empty")

    meta = _parse_frontmatter(content)
    if not meta.get("name") or not meta.get("description"):
        raise ValueError("SKILL.md must include YAML frontmatter with 'name' and 'description'")

    if cat in ("", "custom", "root"):
        skill_dir = pdir / "skills" / sname
    else:
        skill_dir = pdir / "skills" / cat / sname
    target = skill_dir / "SKILL.md"
    _backup_file(target, f"{name}_skill_{sname}", root / "backups")
    _atomic_write_text(target, content.replace("\r\n", "\n"))
    return {
        "ok": True,
        "profile": name,
        "skill": sname,
        "category": cat or "custom",
        "path": str(target),
    }


def _read_kanban_db(db_path: pathlib.Path, board_slug: str, limit: int = 100) -> tuple[list[dict[str, Any]], dict[str, int], int]:
    """Read tasks and status counts from one kanban.db strictly read-only."""
    if not db_path.is_file():
        return [], {}, 0
    conn = _open_ro_sqlite(db_path)
    try:
        counts_rows = conn.execute(
            "SELECT COALESCE(status, 'unknown') AS status, COUNT(*) AS cnt FROM tasks GROUP BY status"
        ).fetchall()
        status_counts = {str(r["status"]): int(r["cnt"]) for r in counts_rows}
        total_tasks = sum(status_counts.values())
        rows = conn.execute(
            "SELECT id, title, body, assignee, status, priority, created_by, created_at "
            "FROM tasks ORDER BY priority DESC, created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        tasks = [{**dict(r), "board": board_slug} for r in rows]
        return tasks, status_counts, total_tasks
    except sqlite3.OperationalError:
        return [], {}, 0
    finally:
        conn.close()


def _discover_kanban_boards(pdir: pathlib.Path, home: pathlib.Path) -> list[dict[str, Any]]:
    """Discover default kanban.db plus named boards under kanban/boards/<slug>/kanban.db."""
    seen_paths: set[pathlib.Path] = set()
    entries: list[dict[str, Any]] = []

    default_db = pdir / "kanban.db" if (pdir / "kanban.db").is_file() else home / "kanban.db"
    if default_db.is_file():
        resolved = default_db.resolve()
        seen_paths.add(resolved)
        entries.append(
            {
                "slug": "default",
                "name": "Default",
                "description": "",
                "default_workdir": None,
                "archived": False,
                "kanban_db": default_db,
            }
        )

    board_roots: list[pathlib.Path] = [pdir / "kanban" / "boards"]
    if (home / "kanban" / "boards").resolve() != (pdir / "kanban" / "boards").resolve():
        board_roots.append(home / "kanban" / "boards")

    for broot in board_roots:
        if not broot.is_dir():
            continue
        for bdir in sorted(broot.iterdir(), key=lambda p: p.name.lower()):
            if not bdir.is_dir():
                continue
            db_file = bdir / "kanban.db"
            if not db_file.is_file():
                continue
            resolved = db_file.resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            meta: dict[str, Any] = {}
            meta_file = bdir / "board.json"
            if meta_file.is_file():
                try:
                    loaded = json.loads(meta_file.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        meta = loaded
                except Exception:
                    meta = {}
            slug = str(meta.get("slug") or bdir.name)
            entries.append(
                {
                    "slug": slug,
                    "name": str(meta.get("name") or slug),
                    "description": str(meta.get("description") or ""),
                    "default_workdir": meta.get("default_workdir"),
                    "archived": bool(meta.get("archived", False)),
                    "kanban_db": db_file,
                }
            )
    return entries


def inspect_boards(
    profile: str | None = None,
    board: str = "",
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    name, pdir = resolve_profile(profile, hermes_home, root)
    home = get_hermes_home(hermes_home, root)

    board_filter = (board or "").strip().lower()
    discovered = _discover_kanban_boards(pdir, home)
    kanban_path = pdir / "kanban.db" if (pdir / "kanban.db").exists() else home / "kanban.db"

    boards_out: list[dict[str, Any]] = []
    kanban_tasks: list[dict[str, Any]] = []
    for entry in discovered:
        slug = entry["slug"]
        bname = entry["name"]
        if board_filter and board_filter not in (slug.lower(), bname.lower()):
            continue
        tasks, status_counts, total_tasks = _read_kanban_db(entry["kanban_db"], slug)
        boards_out.append(
            {
                "slug": slug,
                "name": bname,
                "description": entry["description"],
                "default_workdir": entry["default_workdir"],
                "archived": entry["archived"],
                "kanban_db": str(entry["kanban_db"]),
                "total_tasks": total_tasks,
                "status_counts": status_counts,
                "tasks": tasks,
            }
        )
        kanban_tasks.extend(tasks)

    projects_path = pdir / "projects.db" if (pdir / "projects.db").exists() else home / "projects.db"
    projects: list[dict[str, Any]] = []
    if projects_path.exists():
        conn = _open_ro_sqlite(projects_path)
        try:
            rows = conn.execute(
                "SELECT id, slug, name, description, board_slug, primary_path, created_at FROM projects ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
            projects = [dict(r) for r in rows]
        except sqlite3.OperationalError:
            projects = []
        finally:
            conn.close()

    jobs_path = pdir / "cron" / "jobs.json"
    if not jobs_path.exists():
        jobs_path = home / "cron" / "jobs.json"
    cron_jobs: list[dict[str, Any]] = []
    if jobs_path.exists():
        try:
            raw = json.loads(jobs_path.read_text(encoding="utf-8"))
            for j in raw.get("jobs", []):
                if isinstance(j, dict):
                    cron_jobs.append(
                        {
                            "id": j.get("id"),
                            "name": j.get("name"),
                            "schedule": j.get("schedule_display") or j.get("schedule"),
                            "enabled": j.get("enabled"),
                            "state": j.get("state"),
                            "model": j.get("model"),
                            "provider": j.get("provider"),
                            "last_status": j.get("last_status"),
                            "last_run_at": j.get("last_run_at"),
                            "next_run_at": j.get("next_run_at"),
                            "workdir": j.get("workdir"),
                            "skills": j.get("skills") or ([j["skill"]] if j.get("skill") else []),
                        }
                    )
        except Exception:
            cron_jobs = []

    return {
        "profile": name,
        "board_filter": board_filter or None,
        "available_boards": [e["slug"] for e in discovered],
        "boards": boards_out,
        "kanban_db": str(kanban_path),
        "kanban_tasks": kanban_tasks,
        "projects_db": str(projects_path),
        "projects": projects,
        "cron_jobs_path": str(jobs_path),
        "cron_jobs": cron_jobs,
    }


def build_agents_rule_markdown(ctx: dict[str, Any], *, inline_soul: bool = False) -> str:
    profile = ctx["profile"]
    # A raw persona in Antigravity's global rules can cause generation to
    # return HTTP 429 even with quota available. Keep the full text in MCP.
    if inline_soul:
        soul_text = ctx["soul"]["content"].strip() or "You are Hermes Agent, built by Nous Research."
    else:
        soul_text = "For this profile's communication preferences, consult `soul.content` via `hermes_get_context` when needed."
    user_entries = ctx["user"]["entries"]
    mem_entries = ctx["memory"]["entries"]

    user_block = "\n\n---\n\n".join(user_entries) if user_entries else "(No USER.md entries)"
    mem_block = "\n\n---\n\n".join(mem_entries) if mem_entries else "(No MEMORY.md entries)"

    source_mode = ctx.get("source_mode", "live")
    source_note = (
        f"Imported backup store at `{ctx['hermes_home']}` (`{ctx['profile_dir']}`)."
        if source_mode == "imported"
        else f"`{ctx['hermes_home']}` (`{ctx['profile_dir']}`)."
    )

    lines = [
        f"## Antigravity Runtime Bridge (Active Profile: `{profile}`)",
        "",
        f"- **Hermes Home ({source_mode}):** {source_note}",
        "- Use `hermes_session_hygiene` to rank unarchived sessions by active KB and `hermes_efficiency_report` for daily/weekly token efficiency, cache hit %, teammate waste, leak counters, and weekly quota pace. On request, use `hermes_archive_session` with an exact session ID to soft-archive or restore (`archived=false`) via canonical WS.",
        "- **Live Tools (`hermes_hub` MCP):** Use `hermes_get_context`, `hermes_update_memory`, `hermes_search_sessions`, `hermes_get_session`, `hermes_list_skills`, `hermes_read_skill`, `hermes_save_skill`, `hermes_switch_profile`, `hermes_inspect_boards`, `hermes_inspect_backup`, `hermes_import_backup`, `hermes_export_backup`, `hermes_dashboard`, `hermes_runtime_status`, `hermes_efficiency_report`, `hermes_dispatch`, `hermes_wait_job`, `hermes_job_status`, `hermes_reply`, and `hermes_job_cancel` instead of hand-editing Hermes files or opening `state.db` directly.",
        "- **Memory Caps & Format:** Hermes stores `MEMORY.md` (max `2,200` chars) and `USER.md` (max `1,375` chars) as `\\n§\\n`-separated entries. Always use `hermes_update_memory` so character limits and `.lock`/backup discipline are enforced.",
        "- **Subagent Quota Guard:** Antigravity's `invoke_subagent` defaults to `Model: \"inherit\"`. Never fan out subagents by habit—prefer deterministic scripts or one bounded worker with explicit `Model` (`flash` / `flash_lite` when appropriate) to protect the 5-hour usage quota.",
    ]

    bridge_section = "\n".join(lines)

    doc = (
        f"# Hermes Agent Persona & Memory (Profile: {profile})\n\n"
        f"{soul_text}\n\n"
        f"{bridge_section}\n\n"
        f"## User Profile (`USER.md` — {ctx['user']['char_count']}/{ctx['user']['cap']} chars)\n\n"
        f"{user_block}\n\n"
        f"## Durable Memory (`MEMORY.md` — {ctx['memory']['char_count']}/{ctx['memory']['cap']} chars)\n\n"
        f"{mem_block}\n"
    )
    return doc


HERMES_FENCE_START = "<!-- HERMES-SYNC:START -->"
HERMES_FENCE_END = "<!-- HERMES-SYNC:END -->"


def sync_fenced_agents_md(target_path: str | pathlib.Path, doc: str) -> dict[str, Any]:
    """Update only the fenced Hermes block inside an AGENTS.md file (e.g. ~/.codex/AGENTS.md)."""
    target = pathlib.Path(target_path).expanduser()
    fenced_block = f"{HERMES_FENCE_START}\n{doc.rstrip()}\n{HERMES_FENCE_END}\n"
    existing = target.read_text(encoding="utf-8") if target.exists() else ""

    if HERMES_FENCE_START in existing and HERMES_FENCE_END in existing:
        start_idx = existing.index(HERMES_FENCE_START)
        end_idx = existing.index(HERMES_FENCE_END) + len(HERMES_FENCE_END)
        # Preserve trailing newline cleanliness
        prefix = existing[:start_idx]
        suffix = existing[end_idx:]
        if suffix.startswith("\n"):
            suffix = suffix[1:]
        new_content = f"{prefix}{fenced_block}{suffix}"
    elif existing.strip():
        sep = "\n\n" if not existing.endswith("\n\n") else ""
        if existing.endswith("\n") and not existing.endswith("\n\n"):
            sep = "\n"
        new_content = f"{existing}{sep}{fenced_block}"
    else:
        new_content = fenced_block

    changed = new_content != existing
    if changed:
        _atomic_write_text(target, new_content)
    return {
        "path": str(target),
        "changed": changed,
        "byte_count": len(new_content.encode("utf-8")),
    }


def sync_agents_rule(
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    root = plugin_root or PLUGIN_ROOT
    ctx = get_context(profile=profile, hermes_home=hermes_home, plugin_root=root)
    doc = build_agents_rule_markdown(ctx)
    target = root / "rules" / "AGENTS.md"
    existing = target.read_text(encoding="utf-8") if target.exists() else None
    changed = existing != doc
    if changed:
        _atomic_write_text(target, doc)

    state = load_bridge_state(root)
    codex_sync = None
    codex_target = (state.get("codex_agents_md") or "").strip()
    if codex_target:
        codex_doc = build_agents_rule_markdown(ctx, inline_soul=True)
        codex_sync = sync_fenced_agents_md(codex_target, codex_doc)

    claude_sync = None
    claude_target = (state.get("claude_md") or "").strip()
    if claude_target:
        claude_doc = build_agents_rule_markdown(ctx, inline_soul=True)
        claude_sync = sync_fenced_agents_md(claude_target, claude_doc)

    return {
        "path": str(target),
        "profile": ctx["profile"],
        "changed": changed,
        "byte_count": len(doc.encode("utf-8")),
        "memory_pct": ctx["memory"]["pct_used"],
        "user_pct": ctx["user"]["pct_used"],
        "codex_agents_md": codex_sync,
        "claude_md": claude_sync,
    }
