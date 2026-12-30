"""Single source of truth for on-disk locations.

``CODE_ROOT`` is the installed application tree (templates, static assets).
``STATE_ROOT`` holds runtime state: ``data/`` (SQLite, durable manifests, caches, source
extensions in ``data/sources``) and ``exports/`` (generated JSON). They are the same
directory by default, exactly like every previous release; set ``GSH_ROOT`` to keep
runtime state elsewhere (the test-suite uses this so it can never touch a real
installation's database or exports).
"""
from __future__ import annotations

import os
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parents[1]
STATE_ROOT = Path(os.getenv("GSH_ROOT") or CODE_ROOT)


def state_root() -> Path:
    """Runtime state root, read from the environment at call time."""
    return Path(os.getenv("GSH_ROOT") or CODE_ROOT)
