"""Retention limits for published backup stores."""

import os
import re
from pathlib import Path

MAX_BACKUPS = 30
GFS_RETENTION = {"daily": 7, "weekly": 4, "monthly": 12, "quarterly": 4, "yearly": 3}
BACKUP_SKIPPED_EXIT = 4


def publish_new_archive(staged: Path, destination: Path) -> None:
    """Publish a sibling archive without replacing an existing destination."""
    if os.name == "nt":
        staged.rename(destination)  # Windows refuses to overwrite the destination.
    else:
        os.link(staged, destination)


def dated_archives(tier_dir: Path) -> list[Path]:
    """List published ZIPs oldest first, including historical mirror copies."""
    return sorted(
        (path for path in tier_dir.glob("*.zip")
         if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:\.\d{8}T\d{6,12}Z)?\.zip", path.name)
         and path.is_file()),
        key=lambda path: path.stem,
    )
