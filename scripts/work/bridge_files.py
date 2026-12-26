"""Bounded reads and journaled writes for shared Work files."""
from __future__ import annotations

import re
from pathlib import Path

WORK = Path(__file__).resolve().parents[2] / "state" / "work"
MAX_BYTES = 200_000


def _write(path: Path, text: str) -> None:
    from lib import work_publication
    from lib.state_writer import write_atomic

    def direct() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not write_atomic(path, text).success:
            raise OSError(f"{path.name} could not be written")

    work_publication.publish_text(path, text, legacy=direct)


def _read(path: Path) -> str:
    """Empty when the file is missing, linked, too large or not readable yet."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
            return ""
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        return data.decode("utf-8-sig", errors="replace") if len(data) <= MAX_BYTES else ""
    except OSError:
        return ""


def _field(text: str, name: str) -> str:
    head = re.match(r"---\s*\n(.*?)\n---", text.replace("\r\n", "\n"), re.DOTALL)
    found = re.search(rf"^{re.escape(name)}:\s*(.+?)\s*$", head[1], re.MULTILINE) if head else None
    return found[1].strip("'\"") if found else ""
