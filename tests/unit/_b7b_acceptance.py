"""Synthetic independent page-acceptance records for B7b tests."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import stale_banner as sb

SOURCE = "synthetic-host"


def enable_source(monkeypatch) -> None:
    monkeypatch.setattr(sb, "_INDEPENDENT_ACCEPTANCE_SOURCES", frozenset({SOURCE}))


def proof_for(body: bytes | str, page_size: int = sb.DELIVERY_PAGE_BYTES) -> dict:
    """Rendered proof for a synthetic stage written by hand (production writes its own at staging)."""
    text = body.decode("utf-8") if isinstance(body, bytes) else body
    pages = sb._briefing_pages(text, page_size)
    return {
        "body_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "required_pages": len(pages), "page_size": page_size,
        "page_sha256s": [hashlib.sha256(page).hexdigest() for page in pages],
    }


def write_acceptance(coverage: Path, owner: dict, **overrides) -> Path:
    proof = owner["rendered_proof"]
    record = {
        "kind": "page_acceptance", "source": SOURCE, "run_id": owner["run_id"],
        "attempt": owner["attempt"], "runtime": owner.get("runtime"),
        "audience": owner.get("audience"), "body_sha256": proof["body_sha256"],
        "page_size": proof["page_size"],
        "pages": [{"page_number": number, "page_sha256": digest, "accepted_at": "synthetic"}
                  for number, digest in enumerate(proof["page_sha256s"], 1)],
    }
    record.update(overrides)
    path = sb._acceptance_path(coverage, owner["run_id"], owner["attempt"])
    if os.name == "nt":
        from catchup_core.quarantine_fs_windows import ensure_private_directory
        ensure_private_directory(path.parent)
    else:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path
