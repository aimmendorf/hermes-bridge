"""Portable, secret-safe Hermes Agent backup export, inspection, and import engine.

Supports:
- Exporting sanitized `.zip` archives from a local Hermes home (using SQLite's
  online backup API so WAL-mode databases copy cleanly without corruption).
- Inspecting and importing `.zip`, `.tar.gz`/`.tgz`, or raw folder backups
  (full Hermes home, single profile directory, or single-wrapper archive).
- Strict allowlist + secret blocklist so `.env*`, `auth.json*`, `credentials/`,
  `vault/`, `pairing/`, keys, locks, and temp files are never exported or extracted.
"""

from __future__ import annotations

import base64
import io
import json
import os
import pathlib
import platform
import posixpath
import re
import shutil
import sqlite3
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import hermes_core

MANIFEST_FILENAME = "hermes-backup-manifest.json"
BACKUP_SCHEMA_VERSION = 1
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MiB guard for base64 MCP uploads

# Directories that must NEVER be exported or imported anywhere in a path.
FORBIDDEN_DIR_NAMES = {
    "credentials",
    "vault",
    "pairing",
    ".git",
    "__pycache__",
    "node_modules",
    ".venv",
    "audio_cache",
    "image_cache",
    "cache",
    "logs",
    "runtime",
    "installs",
    "bin",
    "backups",
    ".curator_backups",
}

# Exact filenames or regex patterns that must NEVER be exported or imported.
FORBIDDEN_FILE_PATTERNS = [
    re.compile(r"^\.env(\..+)?$", re.IGNORECASE),
    re.compile(r"^auth(\..+)?$", re.IGNORECASE),
    re.compile(r"^cloud_install_accounts\.json$", re.IGNORECASE),
    re.compile(r"^gateway-connections\.json$", re.IGNORECASE),
    re.compile(r"^log_hash_salt$", re.IGNORECASE),
    re.compile(r"^\.hermes_history$", re.IGNORECASE),
    re.compile(r"^install_id$", re.IGNORECASE),
    re.compile(r"^\.disk_reserve$", re.IGNORECASE),
    re.compile(r".*\.lock$", re.IGNORECASE),
    re.compile(r".*\.pid$", re.IGNORECASE),
    re.compile(r".*-wal$", re.IGNORECASE),
    re.compile(r".*-shm$", re.IGNORECASE),
    re.compile(r".*\.(pem|key|p12|pfx|jks|kdbx)$", re.IGNORECASE),
    re.compile(r"^\.DS_Store$"),
    re.compile(r"^Thumbs\.db$", re.IGNORECASE),
]

PORTABLE_DB_NAMES = {"state.db", "kanban.db", "projects.db"}
BOARD_DB_NAMES = {"kanban.db", "projects.db"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_rel_parts(raw_path: str) -> list[str] | None:
    """Normalize an archive/relative path and reject traversal or absolute paths."""
    cleaned = raw_path.replace("\\", "/").strip()
    if not cleaned or cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned):
        return None
    norm = posixpath.normpath(cleaned)
    if norm in (".", "..") or norm.startswith("../") or "/../" in norm:
        return None
    parts = [p for p in norm.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    return parts


def is_forbidden_path(parts: list[str]) -> bool:
    """Return True if any path segment matches a secret, credential, or transient file."""
    if not parts:
        return True
    for seg in parts[:-1]:
        if seg.lower() in FORBIDDEN_DIR_NAMES:
            return True
    fname = parts[-1]
    if fname.lower() in FORBIDDEN_DIR_NAMES:
        return True
    for pat in FORBIDDEN_FILE_PATTERNS:
        if pat.match(fname):
            return True
    return False


def classify_profile_member(rel_parts: list[str]) -> str | None:
    """Classify a relative path inside a profile root into a portable category.

    Returns one of: 'soul', 'memory', 'sessions', 'boards', 'cron', 'skills',
    'meta', or None if the file is not part of the portable Hermes allowlist.
    """
    if not rel_parts or is_forbidden_path(rel_parts):
        return None

    if len(rel_parts) == 1:
        name = rel_parts[0]
        if name == "SOUL.md":
            return "soul"
        if name == "state.db":
            return "sessions"
        if name in BOARD_DB_NAMES:
            return "boards"
        if name == "profile.yaml":
            return "meta"
        return None

    head = rel_parts[0]
    if head == "memories" and len(rel_parts) == 2 and rel_parts[1].lower().endswith(".md"):
        return "memory"
    if head == "cron" and len(rel_parts) == 2 and rel_parts[1] == "jobs.json":
        return "cron"
    if head == "skills" and len(rel_parts) >= 2:
        # Exclude hidden files inside skills except .bundled_manifest
        if any(seg.startswith(".") and seg != ".bundled_manifest" for seg in rel_parts[1:]):
            return None
        return "skills"
    return None


def _strip_single_wrapper(entries: list[tuple[list[str], int]]) -> tuple[list[str], list[tuple[list[str], int]]]:
    """If every entry shares one non-Hermes top-level wrapper folder, strip it."""
    if not entries:
        return [], entries
    first_segs = {parts[0] for parts, _ in entries if parts}
    if len(first_segs) != 1:
        return [], entries
    wrapper = next(iter(first_segs))
    hermes_top = {"profiles", "memories", "skills", "cron", "SOUL.md", "state.db", "kanban.db", "projects.db", MANIFEST_FILENAME}
    if wrapper in hermes_top:
        return [], entries
    if not all(len(parts) > 1 for parts, _ in entries):
        return [], entries
    stripped = [(parts[1:], size) for parts, size in entries]
    return [wrapper], stripped


@dataclass
class _SourceEntry:
    orig_key: str
    rel_parts: list[str]
    size: int
    profile: str | None
    profile_rel: list[str]
    category: str | None
    blocked_secret: bool


def _map_to_profile(rel_parts: list[str]) -> tuple[str | None, list[str], str | None]:
    """Map a normalized root-relative path to (profile_name, profile_rel_parts, category)."""
    if rel_parts == [MANIFEST_FILENAME]:
        return None, rel_parts, "manifest"
    if len(rel_parts) >= 3 and rel_parts[0] == "profiles":
        prof_name = rel_parts[1]
        if prof_name.startswith(".") or not re.match(r"^[A-Za-z0-9_.-]+$", prof_name):
            return None, [], None
        inner = rel_parts[2:]
        cat = classify_profile_member(inner)
        return prof_name, inner, cat
    cat = classify_profile_member(rel_parts)
    if cat is not None:
        return "default", rel_parts, cat
    return None, [], None


def _enumerate_source(source_path: pathlib.Path) -> tuple[str, list[tuple[str, list[str], int]], dict[str, Any] | None]:
    """Return (kind, [(orig_key, normalized_parts, size)], manifest_dict_or_none)."""
    if not source_path.exists():
        raise FileNotFoundError(f"Backup source not found: {source_path}")

    raw_items: list[tuple[str, list[str], int]] = []
    manifest: dict[str, Any] | None = None

    if source_path.is_dir():
        kind = "directory"
        for root, dirs, files in os.walk(source_path):
            # Prune obvious huge/forbidden directories early for speed
            dirs[:] = [d for d in dirs if d.lower() not in FORBIDDEN_DIR_NAMES]
            root_p = pathlib.Path(root)
            for fname in files:
                fpath = root_p / fname
                if fpath.is_symlink():
                    continue
                rel = fpath.relative_to(source_path).as_posix()
                parts = _normalize_rel_parts(rel)
                if parts is None:
                    continue
                try:
                    size = fpath.stat().st_size
                except OSError:
                    size = 0
                raw_items.append((rel, parts, size))
                if parts[-1] == MANIFEST_FILENAME and len(parts) <= 2:
                    try:
                        manifest = json.loads(fpath.read_text(encoding="utf-8"))
                    except Exception:
                        pass
        return kind, raw_items, manifest

    lower_name = source_path.name.lower()
    if lower_name.endswith(".zip") or zipfile.is_zipfile(source_path):
        kind = "zip"
        with zipfile.ZipFile(source_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                parts = _normalize_rel_parts(info.filename)
                if parts is None:
                    raw_items.append((info.filename, ["__INVALID_TRAVERSAL__"], info.file_size))
                    continue
                raw_items.append((info.filename, parts, info.file_size))
                if parts[-1] == MANIFEST_FILENAME and len(parts) <= 2:
                    try:
                        manifest = json.loads(zf.read(info.filename).decode("utf-8"))
                    except Exception:
                        pass
        return kind, raw_items, manifest

    if lower_name.endswith((".tar.gz", ".tgz", ".tar")) or tarfile.is_tarfile(source_path):
        kind = "tar"
        with tarfile.open(source_path, "r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                parts = _normalize_rel_parts(member.name)
                if parts is None:
                    raw_items.append((member.name, ["__INVALID_TRAVERSAL__"], member.size))
                    continue
                raw_items.append((member.name, parts, member.size))
                if parts[-1] == MANIFEST_FILENAME and len(parts) <= 2:
                    try:
                        extracted = tf.extractfile(member)
                        if extracted is not None:
                            manifest = json.loads(extracted.read().decode("utf-8"))
                    except Exception:
                        pass
        return kind, raw_items, manifest

    raise ValueError(
        f"Unsupported backup format for '{source_path.name}'. "
        "Provide a .zip, .tar.gz/.tgz archive, or an extracted folder."
    )


def _analyze_source(source_path: pathlib.Path) -> dict[str, Any]:
    kind, raw_items, manifest = _enumerate_source(source_path)

    valid_for_strip = [(parts, size) for _, parts, size in raw_items if parts != ["__INVALID_TRAVERSAL__"]]
    wrapper_prefix, _ = _strip_single_wrapper(valid_for_strip)

    entries: list[_SourceEntry] = []
    skipped_traversal = 0
    blocked_secrets: list[str] = []
    skipped_other = 0

    for orig_key, parts, size in raw_items:
        if parts == ["__INVALID_TRAVERSAL__"]:
            skipped_traversal += 1
            continue
        effective = parts[len(wrapper_prefix):] if wrapper_prefix and parts[:len(wrapper_prefix)] == wrapper_prefix else parts
        if is_forbidden_path(effective):
            blocked_secrets.append("/".join(effective))
            entries.append(_SourceEntry(orig_key, effective, size, None, [], None, True))
            continue
        prof, prof_rel, cat = _map_to_profile(effective)
        if cat is None:
            skipped_other += 1
            continue
        entries.append(_SourceEntry(orig_key, effective, size, prof, prof_rel, cat, False))

    # Build per-profile summary
    prof_summary: dict[str, dict[str, Any]] = {}
    for e in entries:
        if e.blocked_secret or e.category == "manifest" or not e.profile:
            continue
        ps = prof_summary.setdefault(
            e.profile,
            {
                "name": e.profile,
                "has_soul": False,
                "memory_files": [],
                "has_state_db": False,
                "state_db_bytes": 0,
                "board_files": [],
                "has_cron": False,
                "skill_count": 0,
                "file_count": 0,
                "total_bytes": 0,
            },
        )
        ps["file_count"] += 1
        ps["total_bytes"] += e.size
        if e.category == "soul":
            ps["has_soul"] = True
        elif e.category == "memory":
            ps["memory_files"].append(e.profile_rel[-1])
        elif e.category == "sessions":
            ps["has_state_db"] = True
            ps["state_db_bytes"] = e.size
        elif e.category == "boards":
            ps["board_files"].append(e.profile_rel[-1])
        elif e.category == "cron":
            ps["has_cron"] = True
        elif e.category == "skills" and e.profile_rel[-1] == "SKILL.md":
            ps["skill_count"] += 1

    return {
        "source_path": str(source_path),
        "kind": kind,
        "wrapper_prefix": "/".join(wrapper_prefix) if wrapper_prefix else "",
        "manifest": manifest,
        "entries": entries,
        "profiles": [prof_summary[k] for k in sorted(prof_summary.keys())],
        "portable_files": sum(1 for e in entries if not e.blocked_secret and e.category != "manifest"),
        "portable_bytes": sum(e.size for e in entries if not e.blocked_secret and e.category != "manifest"),
        "blocked_secret_count": len(blocked_secrets),
        "blocked_secret_samples": blocked_secrets[:10],
        "skipped_other_count": skipped_other,
        "skipped_traversal_count": skipped_traversal,
    }


def inspect_backup(source_path: str | pathlib.Path) -> dict[str, Any]:
    """Inspect a Hermes backup (.zip, .tar.gz, or folder) without modifying disk."""
    src = pathlib.Path(source_path).expanduser().resolve()
    info = _analyze_source(src)
    return {k: v for k, v in info.items() if k != "entries"}


def _sqlite_clean_copy(src_db: pathlib.Path, dst_db: pathlib.Path) -> None:
    """Copy a SQLite database cleanly using the online backup API (WAL-safe)."""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    uri = src_db.resolve().as_uri() + "?mode=ro"
    src_conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    dst_conn = sqlite3.connect(str(dst_db))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def export_backup(
    output_path: str | pathlib.Path | None = None,
    profiles: list[str] | None = None,
    include_sessions: bool = True,
    include_boards: bool = True,
    include_skills: bool = True,
    hermes_home: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Export a sanitized, portable Hermes `.zip` archive (zero secrets)."""
    root = plugin_root or hermes_core.PLUGIN_ROOT
    home = hermes_core.get_hermes_home(hermes_home, root)
    available = hermes_core.list_profiles(home, root)
    if not available:
        raise ValueError(f"No Hermes profiles found in {home}")

    wanted = [p.strip() for p in profiles if p.strip()] if profiles else [p["name"] for p in available]
    avail_map = {p["name"]: pathlib.Path(p["path"]) for p in available}
    missing = [w for w in wanted if w not in avail_map]
    if missing:
        raise ValueError(f"Requested profile(s) not found: {missing}. Available: {sorted(avail_map.keys())}")

    if output_path:
        out_zip = pathlib.Path(output_path).expanduser().resolve()
        if out_zip.is_dir():
            out_zip = out_zip / f"hermes-backup-{hermes_core._ts_slug()}.zip"
    else:
        out_dir = pathlib.Path.home() / "Downloads"
        if not out_dir.is_dir():
            out_dir = root / "dist"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_zip = out_dir / f"hermes-backup-{hermes_core._ts_slug()}.zip"

    out_zip.parent.mkdir(parents=True, exist_ok=True)

    exported_files = 0
    exported_profiles: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="hermes-export-") as tmp_str:
        tmp_dir = pathlib.Path(tmp_str)
        staging_zip = tmp_dir / "export.zip"

        with zipfile.ZipFile(staging_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for pname in wanted:
                pdir = avail_map[pname]
                prefix = "" if pname == "default" else f"profiles/{pname}/"
                p_stats = {
                    "name": pname,
                    "files": 0,
                    "has_soul": False,
                    "has_state_db": False,
                    "skill_count": 0,
                }

                # 1. SOUL.md & profile.yaml
                for fname in ("SOUL.md", "profile.yaml"):
                    fpath = pdir / fname
                    if fpath.is_file():
                        zf.write(fpath, prefix + fname)
                        exported_files += 1
                        p_stats["files"] += 1
                        if fname == "SOUL.md":
                            p_stats["has_soul"] = True

                # 2. memories/*.md
                mem_dir = pdir / "memories"
                if mem_dir.is_dir():
                    for md in sorted(mem_dir.glob("*.md")):
                        if md.is_file() and not is_forbidden_path(["memories", md.name]):
                            zf.write(md, prefix + f"memories/{md.name}")
                            exported_files += 1
                            p_stats["files"] += 1

                # 3. state.db (WAL-safe online backup)
                if include_sessions:
                    sdb = pdir / "state.db"
                    if sdb.is_file():
                        clean_db = tmp_dir / f"{pname}_state.db"
                        _sqlite_clean_copy(sdb, clean_db)
                        zf.write(clean_db, prefix + "state.db")
                        exported_files += 1
                        p_stats["files"] += 1
                        p_stats["has_state_db"] = True

                # 4. boards & cron
                if include_boards:
                    for bname in ("kanban.db", "projects.db"):
                        bdb = pdir / bname
                        if bdb.is_file():
                            clean_b = tmp_dir / f"{pname}_{bname}"
                            _sqlite_clean_copy(bdb, clean_b)
                            zf.write(clean_b, prefix + bname)
                            exported_files += 1
                            p_stats["files"] += 1
                    cron_jobs = pdir / "cron" / "jobs.json"
                    if cron_jobs.is_file():
                        zf.write(cron_jobs, prefix + "cron/jobs.json")
                        exported_files += 1
                        p_stats["files"] += 1

                # 5. skills/
                if include_skills:
                    sdir = pdir / "skills"
                    if sdir.is_dir():
                        for sroot, sdirs, sfiles in os.walk(sdir):
                            sdirs[:] = [
                                d for d in sdirs
                                if d.lower() not in FORBIDDEN_DIR_NAMES and not d.startswith(".")
                            ]
                            sroot_p = pathlib.Path(sroot)
                            for sf in sorted(sfiles):
                                sf_path = sroot_p / sf
                                if sf_path.is_symlink():
                                    continue
                                rel_skill = sf_path.relative_to(pdir).as_posix()
                                parts = _normalize_rel_parts(rel_skill)
                                if not parts or classify_profile_member(parts) != "skills":
                                    continue
                                zf.write(sf_path, prefix + rel_skill)
                                exported_files += 1
                                p_stats["files"] += 1
                                if sf == "SKILL.md":
                                    p_stats["skill_count"] += 1

                exported_profiles.append(p_stats)

            manifest = {
                "schema_version": BACKUP_SCHEMA_VERSION,
                "created_at": _now_iso(),
                "source_platform": platform.system(),
                "sanitized": True,
                "excluded_secrets": sorted(FORBIDDEN_DIR_NAMES),
                "options": {
                    "include_sessions": include_sessions,
                    "include_boards": include_boards,
                    "include_skills": include_skills,
                },
                "profiles": exported_profiles,
                "file_count": exported_files,
            }
            zf.writestr(MANIFEST_FILENAME, json.dumps(manifest, indent=2) + "\n")

        shutil.move(str(staging_zip), str(out_zip))

    return {
        "ok": True,
        "output_path": str(out_zip),
        "size_bytes": out_zip.stat().st_size,
        "profiles": exported_profiles,
        "file_count": exported_files,
        "sanitized": True,
    }


def _read_source_bytes(kind: str, source_path: pathlib.Path, orig_key: str, archive_handle: Any) -> bytes:
    if kind == "directory":
        return (source_path / orig_key).read_bytes()
    if kind == "zip":
        return archive_handle.read(orig_key)
    if kind == "tar":
        extracted = archive_handle.extractfile(orig_key)
        if extracted is None:
            return b""
        return extracted.read()
    raise ValueError(f"Unsupported archive kind: {kind}")


def import_backup(
    source_path: str | pathlib.Path,
    target_dir: str | pathlib.Path | None = None,
    profiles: list[str] | None = None,
    mode: str = "replace",
    include_sessions: bool = True,
    include_boards: bool = True,
    include_skills: bool = True,
    activate: bool = True,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Import a Hermes backup (.zip, .tar.gz, or folder) into a local store."""
    root = plugin_root or hermes_core.PLUGIN_ROOT
    src = pathlib.Path(source_path).expanduser().resolve()
    mode_norm = (mode or "replace").strip().lower()
    if mode_norm not in ("replace", "merge"):
        raise ValueError("mode must be 'replace' or 'merge'")

    analysis = _analyze_source(src)
    available_profs = [p["name"] for p in analysis["profiles"]]
    if not available_profs:
        raise ValueError(
            f"No portable Hermes profiles found in '{src.name}'. "
            "Expected SOUL.md, memories/*.md, skills/, or profiles/<name>/."
        )

    wanted_profs = (
        [p.strip() for p in profiles if p.strip()]
        if profiles
        else available_profs
    )
    missing = [p for p in wanted_profs if p not in available_profs]
    if missing:
        raise ValueError(f"Profile(s) {missing} not present in backup. Available: {available_profs}")

    allowed_cats = {"soul", "memory", "meta"}
    if include_sessions:
        allowed_cats.add("sessions")
    if include_boards:
        allowed_cats.update({"boards", "cron"})
    if include_skills:
        allowed_cats.add("skills")

    dest_home = (
        pathlib.Path(target_dir).expanduser().resolve()
        if target_dir
        else hermes_core.DEFAULT_IMPORTED_HOME.resolve()
    )
    dest_home.mkdir(parents=True, exist_ok=True)

    # Back up any existing memories before overwriting
    for pname in wanted_profs:
        pdest = dest_home if pname == "default" else dest_home / "profiles" / pname
        for rel_m in ("SOUL.md", "memories/MEMORY.md", "memories/USER.md"):
            existing = pdest / rel_m
            if existing.is_file():
                hermes_core._backup_file(existing, f"pre_import_{pname}_{existing.stem}", root / "backups")

        if mode_norm == "replace":
            # Remove only managed portable subdirs/files in the target profile
            if include_skills and (pdest / "skills").is_dir():
                shutil.rmtree(pdest / "skills", ignore_errors=True)
            if include_sessions and (pdest / "state.db").is_file():
                (pdest / "state.db").unlink(missing_ok=True)
            if include_boards:
                for bname in ("kanban.db", "projects.db"):
                    (pdest / bname).unlink(missing_ok=True)

    selected_entries: list[_SourceEntry] = [
        e for e in analysis["entries"]
        if not e.blocked_secret
        and e.profile in wanted_profs
        and e.category in allowed_cats
    ]

    kind = analysis["kind"]
    written_files = 0
    written_bytes = 0

    archive_ctx: Any = None
    if kind == "zip":
        archive_ctx = zipfile.ZipFile(src, "r")
    elif kind == "tar":
        archive_ctx = tarfile.open(src, "r:*")

    try:
        for e in selected_entries:
            pdest = dest_home if e.profile == "default" else dest_home / "profiles" / e.profile  # type: ignore[operator]
            out_path = (pdest / pathlib.Path(*e.profile_rel)).resolve()
            # Defense-in-depth: guarantee out_path stays strictly inside dest_home
            try:
                out_path.relative_to(dest_home)
            except ValueError:
                continue

            out_path.parent.mkdir(parents=True, exist_ok=True)
            data = _read_source_bytes(kind, src, e.orig_key, archive_ctx)

            # In merge mode for MEMORY.md / USER.md, union unique §-entries if within cap
            if (
                mode_norm == "merge"
                and e.category == "memory"
                and e.profile_rel[-1].upper() in ("MEMORY.MD", "USER.MD")
                and out_path.is_file()
            ):
                existing_entries = hermes_core.parse_entries(out_path.read_text(encoding="utf-8", errors="replace"))
                incoming_entries = hermes_core.parse_entries(data.decode("utf-8", errors="replace"))
                seen = {re.sub(r"\s+", " ", x.strip().lower()) for x in existing_entries}
                merged = list(existing_entries)
                cap = hermes_core.MEMORY_CAPS["memory"] if e.profile_rel[-1].upper() == "MEMORY.MD" else hermes_core.MEMORY_CAPS["user"]
                for item in incoming_entries:
                    key = re.sub(r"\s+", " ", item.strip().lower())
                    if key not in seen:
                        candidate_text = hermes_core.format_entries(merged + [item])
                        if len(candidate_text) <= cap:
                            merged.append(item)
                            seen.add(key)
                final_text = hermes_core.format_entries(merged)
                hermes_core._atomic_write_text(out_path, final_text)
                written_bytes += len(final_text.encode("utf-8"))
            else:
                out_path.write_bytes(data)
                written_bytes += len(data)
            written_files += 1
    finally:
        if archive_ctx is not None:
            archive_ctx.close()

    import_record = {
        "imported_at": _now_iso(),
        "source_name": src.name,
        "source_kind": kind,
        "profiles": wanted_profs,
        "mode": mode_norm,
        "files_imported": written_files,
        "bytes_imported": written_bytes,
        "blocked_secret_count": analysis["blocked_secret_count"],
    }

    activation_info = None
    if activate:
        chosen_profile = "default" if "default" in wanted_profs else wanted_profs[0]
        activation_info = hermes_core.set_hermes_source(
            hermes_home=dest_home,
            active_profile=chosen_profile,
            source_mode="imported",
            last_import=import_record,
            plugin_root=root,
        )

    return {
        "ok": True,
        "target_dir": str(dest_home),
        "activated": activate,
        "activation": activation_info,
        "import_record": import_record,
        "blocked_secret_count": analysis["blocked_secret_count"],
        "skipped_traversal_count": analysis["skipped_traversal_count"],
    }


def import_backup_bytes(
    filename: str,
    data_base64: str,
    target_dir: str | pathlib.Path | None = None,
    profiles: list[str] | None = None,
    mode: str = "replace",
    include_sessions: bool = True,
    include_boards: bool = True,
    include_skills: bool = True,
    activate: bool = True,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Import a base64-encoded `.zip` or `.tar.gz` backup uploaded from the GUI."""
    raw = base64.b64decode(data_base64)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError(
            f"Uploaded archive is {len(raw) / (1024 * 1024):.1f} MiB, exceeding the "
            f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MiB direct-upload limit. "
            "Save the file locally and use 'Import from Local Path' instead."
        )
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", pathlib.Path(filename or "backup.zip").name)
    if not safe_name.lower().endswith((".zip", ".tar.gz", ".tgz", ".tar")):
        safe_name += ".zip"
    with tempfile.TemporaryDirectory(prefix="hermes-upload-") as tmp_str:
        tmp_file = pathlib.Path(tmp_str) / safe_name
        tmp_file.write_bytes(raw)
        return import_backup(
            source_path=tmp_file,
            target_dir=target_dir,
            profiles=profiles,
            mode=mode,
            include_sessions=include_sessions,
            include_boards=include_boards,
            include_skills=include_skills,
            activate=activate,
            plugin_root=plugin_root,
        )
