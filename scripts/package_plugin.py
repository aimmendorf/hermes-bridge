"""Package the Hermes Agent Antigravity plugin as a clean, cross-platform archive.

Usage:
  python scripts/package_plugin.py
  python scripts/package_plugin.py --output ~/Downloads/hermes-plugin.zip
  python scripts/package_plugin.py --export-backup ~/Downloads/hermes-backup.zip --no-sessions
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import zipfile

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import hermes_backup  # noqa: E402

PORTABLE_TOP_ITEMS = [
    "plugin.json",
    "LICENSE",
    "README.md",
    "requirements.txt",
    "install.sh",
    "install.ps1",
    "assets",
    "scripts",
    "server",
    "sidecars",
    "skills",
    "ui",
]

EXCLUDED_NAMES = {
    "__pycache__",
    ".DS_Store",
    "Thumbs.db",
    ".git",
    ".venv",
    "backups",
    "data",
    "bridge_state.json",
    "imported_data",
    "dist",
    "sidecar.json",
}


def package_plugin(
    output_path: str | pathlib.Path | None = None,
    plugin_root: pathlib.Path | None = None,
) -> dict[str, object]:
    root = plugin_root or PLUGIN_ROOT
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    version = manifest.get("version", "1.0.0")

    if output_path:
        out_zip = pathlib.Path(output_path).expanduser().resolve()
        if out_zip.is_dir():
            out_zip = out_zip / f"hermes-bridge-v{version}.zip"
    else:
        dist_dir = root / "dist"
        dist_dir.mkdir(parents=True, exist_ok=True)
        out_zip = dist_dir / f"hermes-bridge-v{version}.zip"

    out_zip.parent.mkdir(parents=True, exist_ok=True)
    wrapper = f"hermes-bridge-v{version}"
    files_added: list[str] = []

    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in PORTABLE_TOP_ITEMS:
            target = root / item
            if not target.exists():
                continue
            if target.is_file():
                arcname = f"{wrapper}/{item}"
                info = zipfile.ZipInfo(arcname)
                if item == "install.sh":
                    info.external_attr = 0o100755 << 16
                else:
                    info.external_attr = 0o100644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, target.read_bytes())
                files_added.append(arcname)
            elif target.is_dir():
                for dirpath, dirnames, filenames in os.walk(target):
                    dirnames[:] = [d for d in sorted(dirnames) if d not in EXCLUDED_NAMES]
                    dp = pathlib.Path(dirpath)
                    for fname in sorted(filenames):
                        if fname in EXCLUDED_NAMES or fname.endswith((".pyc", ".pyo", ".bak")):
                            continue
                        fpath = dp / fname
                        rel = fpath.relative_to(root).as_posix()
                        arcname = f"{wrapper}/{rel}"
                        zf.write(fpath, arcname)
                        files_added.append(arcname)

    return {
        "ok": True,
        "output_path": str(out_zip),
        "version": version,
        "file_count": len(files_added),
        "size_bytes": out_zip.stat().st_size,
        "files": files_added,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Package the Hermes Antigravity plugin (and optionally export a sanitized Hermes backup).")
    parser.add_argument("--output", "-o", default="", help="Output path for the portable plugin .zip")
    parser.add_argument("--export-backup", default="", help="Also export a sanitized Hermes data backup .zip to this path")
    parser.add_argument("--profiles", nargs="*", default=None, help="Optional profile names for --export-backup")
    parser.add_argument("--no-sessions", action="store_true", help="Exclude state.db from --export-backup")
    parser.add_argument("--no-boards", action="store_true", help="Exclude kanban.db/projects.db/cron from --export-backup")
    parser.add_argument("--no-skills", action="store_true", help="Exclude skills/ from --export-backup")
    args = parser.parse_args(argv)

    pkg = package_plugin(output_path=args.output or None)
    print(json.dumps({k: v for k, v in pkg.items() if k != "files"}, indent=2))

    if args.export_backup:
        bk = hermes_backup.export_backup(
            output_path=args.export_backup,
            profiles=args.profiles,
            include_sessions=not args.no_sessions,
            include_boards=not args.no_boards,
            include_skills=not args.no_skills,
        )
        print(json.dumps(bk, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
