"""scripts/work/compaction_manifest.py — Transaction envelope for multi-file compaction.

Without a manifest, a crash between any two writes during compaction produces
permanently inconsistent state (e.g. history updated but current not cleared).

Contract: Every compaction MUST begin by writing a manifest and MUST delete it
on successful completion. The manifest is the crash-recovery record.

"""
from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List

# Resolved relative to CWD (repo root) at runtime — same as all other Work OS state paths
# Transient crash-recovery marker, rewritten after every compacted file. Kept outside the
# journaled Work roots so it cannot cause Work member drift.
MANIFEST_PATH = (
    Path(os.environ.get("ARTHA_LOCAL_DIR") or Path.home() / ".artha-local").expanduser()
    / "logs" / ".compaction-manifest.json"
)


@dataclass
class CompactionManifest:
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    started_at: float = field(default_factory=time.time)
    files_to_write: List[str] = field(default_factory=list)  # paths, in write order
    files_written: List[str] = field(default_factory=list)  # updated after each write

    def save(self) -> None:
        """Persist manifest to disk."""
        MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
        MANIFEST_PATH.write_text(json.dumps(asdict(self)), encoding="utf-8")

    def record_written(self, path: str) -> None:
        """Mark a file as successfully written; re-saves manifest."""
        self.files_written.append(path)
        self.save()

    def complete(self) -> None:
        """Delete the manifest — signals successful completion."""
        MANIFEST_PATH.unlink(missing_ok=True)

    @classmethod
    def load_if_exists(cls) -> "CompactionManifest | None":
        """Load manifest from disk, or return None if absent."""
        if not MANIFEST_PATH.exists():
            return None
        try:
            data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            return cls(**data)
        except Exception:
            return None


def check_stale_compaction() -> None:
    """Called at pipeline startup. Raises RuntimeError if a prior compaction was interrupted.

    A stale manifest means a prior compaction was interrupted mid-write.
    The pipeline halts to prevent further writes on potentially inconsistent state.
    Use '--repair-compaction' to resolve, or delete the manifest manually if you
    are certain the state is consistent.
    """
    manifest = CompactionManifest.load_if_exists()
    if manifest:
        written = set(manifest.files_written)
        pending = [f for f in manifest.files_to_write if f not in written]
        raise RuntimeError(
            f"Stale compaction manifest detected (run_id={manifest.run_id}, "
            f"started={manifest.started_at}). "
            f"Pending writes: {pending}. "
            f"Run '--repair-compaction' to resolve, or delete "
            f"{MANIFEST_PATH} manually if you are certain "
            f"the state is consistent."
        )
