"""scripts/work/reflection_key.py — Idempotency guard for reflection artifacts.

Without idempotency, a retry after a crash may produce duplicate reflection
entries. ReflectionKey is the single canonical identifier for any reflection
artifact — every _persist_reflection() MUST check key.already_exists() first.

"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import Enum
from pathlib import Path


class Horizon(str, Enum):
    """Reflection time horizons. String mixin for YAML/JSON serialization."""
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    SEMI_ANNUAL = "semi_annual"
    YEARLY = "yearly"


@dataclass(frozen=True)
class ReflectionKey:
    """Stable, content-independent identifier for a reflection artifact.

    Format: <horizon>/<iso-week-or-period>
    Examples:
        weekly/2026-W14
        monthly/2026-04
        quarterly/2026-Q2
        daily/2030-04-01
    """
    horizon: Horizon
    period: str  # ISO week (2026-W14), month (2026-04), quarter (2026-Q2), or date

    @property
    def as_string(self) -> str:
        return f"{self.horizon.value}/{self.period}"

    @property
    def artifact_filename(self) -> str:
        """Relative path to the artifact file (relative to repo root)."""
        return f"state/work/reflections/{self.horizon.value}-{self.period}.md"

    def already_exists(self) -> bool:
        """Return True if the artifact file already exists on disk."""
        return Path(self.artifact_filename).exists()

    def history_entry_id(self) -> str:
        """Stable 12-char hash used in reflect-history.md to detect duplicates."""
        return hashlib.sha1(self.as_string.encode()).hexdigest()[:12]

    def __str__(self) -> str:
        return self.as_string
