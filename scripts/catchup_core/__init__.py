"""Evidence-led Catch-up core.

Provides the typed Catch-up modules used by ``scripts/pipeline.py``.
"""
from __future__ import annotations

import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

__all__ = ["CORE_CONTRACT_VERSION"]

#: Bumped when a persisted or cross-process contract in this package changes.
CORE_CONTRACT_VERSION = "0.8.0"
