"""Sidecar entry point invoked by Antigravity App (`sidecars/hermes-events/sidecar.json`)."""

from __future__ import annotations

import pathlib
import sys

PLUGIN_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import hermes_sidecar  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(hermes_sidecar.main())
