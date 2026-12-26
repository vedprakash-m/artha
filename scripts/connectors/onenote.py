"""
scripts/connectors/onenote.py — Microsoft OneNote connector (standalone).

Fetches OneNote page records via the MS Graph API and yields standardised
dicts directly — no stdout-capture hack, no dependency on
msgraph_onenote_fetch.py.

Handler contract: implements fetch() and health_check() per connectors/base.py.

Ref: supercharge-reloaded.md §1.4
"""
from __future__ import annotations

import html
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Dict, Iterator, Optional

_SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

_MAX_PAGE_CHARS = 3_000
_PAGE_LIST_SIZE = 100
_SKIP_NOTEBOOKS = {"personal notebook"}
_CONTENT_WORKERS = 5   # parallel page-content fetches (Graph API throttle-safe)
_MAX_PAGES = 20
_MAX_DISCOVERY_ITEMS = 1000


# ---------------------------------------------------------------------------
# HTML → plain text stripper (moved from msgraph_onenote_fetch.py)
# ---------------------------------------------------------------------------

class _OneNoteHTMLStripper(HTMLParser):
    _SKIP = {"script", "style", "head", "meta", "noscript"}
    _BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3",
              "h4", "h5", "h6", "blockquote", "section", "article",
              "table", "td", "th", "figure"}

    def __init__(self) -> None:
        super().__init__()
        self._skip = False
        self._in_table = False
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        t = tag.lower()
        if t in self._SKIP:
            self._skip = True
        if t in self._BLOCK:
            self._parts.append("\n")
        if t == "li":
            self._parts.append("• ")
        if t in {"h1", "h2", "h3"}:
            self._parts.append("\n### ")
        if t == "table":
            self._in_table = True
        if t in {"td", "th"} and self._in_table:
            self._parts.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP:
            self._skip = False
        if t in {"p", "div", "tr", "li", "blockquote", "section"}:
            self._parts.append("\n")
        if t == "table":
            self._in_table = False
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = html.unescape("".join(self._parts))
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        raw = re.sub(r"[ \t]{2,}", " ", raw)
        return raw.strip()


def _onenote_html_to_text(html_content: str, max_chars: int = _MAX_PAGE_CHARS) -> str:
    """Convert OneNote HTML page content to plain text. Cap at max_chars."""
    stripper = _OneNoteHTMLStripper()
    try:
        stripper.feed(html_content)
        text = stripper.get_text()
    except Exception:
        text = html.unescape(re.sub(r"<[^>]+>", " ", html_content)).strip()
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n[... truncated — ~{len(text)} chars]"
    return text


# ---------------------------------------------------------------------------
# OneNote API helpers
# ---------------------------------------------------------------------------

def _list_notebooks(access_token: str, include_personal: bool = False, deadline=None) -> list[dict]:
    from lib.msgraph import _graph_get, _graph_get_full_url  # type: ignore[import]
    from lib.retry import with_retry  # type: ignore[import]
    notebooks = _graph_collect(
        access_token, _graph_get, _graph_get_full_url, with_retry,
        "/me/onenote/notebooks",
        {"$select": "id,displayName,lastModifiedDateTime",
         "$orderby": "lastModifiedDateTime desc"},
        "onenote.list-notebooks",
        deadline,
    )
    if not include_personal:
        notebooks = [nb for nb in notebooks
                     if nb.get("displayName", "").lower() not in _SKIP_NOTEBOOKS]
    return notebooks


def _list_sections(access_token: str, notebook_id: str, deadline=None) -> list[dict]:
    from lib.msgraph import _graph_get, _graph_get_full_url  # type: ignore[import]
    from lib.retry import with_retry  # type: ignore[import]
    return _graph_collect(
        access_token, _graph_get, _graph_get_full_url, with_retry,
        f"/me/onenote/notebooks/{notebook_id}/sections",
        {"$select": "id,displayName,lastModifiedDateTime"},
        f"onenote.sections:{notebook_id[:12]}",
        deadline,
    )


def _list_pages(access_token: str, section_id: str, modified_since: Optional[str] = None, deadline=None) -> list[dict]:
    from lib.msgraph import _graph_get, _graph_get_full_url  # type: ignore[import]
    from lib.retry import with_retry  # type: ignore[import]
    params: dict = {
        "$select": "id,title,lastModifiedDateTime",
        "$orderby": "lastModifiedDateTime desc",
        "$top": str(_PAGE_LIST_SIZE),
    }
    if modified_since:
        params["$filter"] = f"lastModifiedDateTime ge {modified_since}"
    return _graph_collect(
        access_token, _graph_get, _graph_get_full_url, with_retry,
        f"/me/onenote/sections/{section_id}/pages",
        params,
        f"onenote.pages:{section_id[:12]}",
        deadline,
    )


def _graph_collect(access_token, first_get, next_get, with_retry, path, params, context, deadline=None):
    from lib.retry import request_timeout
    def options():
        return {"timeout": request_timeout(30, deadline), "deadline": deadline} if deadline is not None else {}
    items: list[dict] = []
    next_link: str | None = None
    seen: set[str] = set()
    for _ in range(_MAX_PAGES):
        data = with_retry(
            lambda link=next_link: next_get(access_token, link, **options()) if link else first_get(access_token, path, params, **options()),
            context=context,
            **({"deadline": deadline} if deadline is not None else {}),
        )
        page = data.get("value")
        if not isinstance(page, list):
            raise ValueError("OneNote page did not contain a value list")
        items.extend(item for item in page if isinstance(item, dict))
        if len(items) > _MAX_DISCOVERY_ITEMS:
            raise RuntimeError("OneNote discovery result bound reached")
        next_link = data.get("@odata.nextLink")
        if not next_link:
            return items
        if not isinstance(next_link, str) or next_link in seen:
            raise RuntimeError("OneNote pagination is invalid or repeated")
        seen.add(next_link)
    raise RuntimeError("OneNote pagination limit reached")


def _fetch_page_content(access_token: str, page_id: str, deadline=None) -> str:
    from lib.msgraph import _graph_get_content  # type: ignore[import]
    from lib.retry import with_retry, request_timeout  # type: ignore[import]
    def options():
        return {"timeout": request_timeout(30, deadline), "deadline": deadline} if deadline is not None else {}
    return with_retry(
        lambda: _graph_get_content(access_token, f"/me/onenote/pages/{page_id}/content", **options()),
        context=f"onenote.content:{page_id[:12]}",
        **({"deadline": deadline} if deadline is not None else {}),
    )


def _ready(futures, deadline, scope):
    from lib.connector_coverage import report_scope
    if deadline is None:
        yield from as_completed(futures)
        return
    consumed = set()
    def completion(future):
        stamp = getattr(future, "finished_at", None)
        if isinstance(stamp, dict):
            stamp = stamp.get("at")
        return stamp if isinstance(stamp, (int, float)) else None

    def available(future):
        stamp = completion(future)
        if stamp is not None and stamp >= deadline:
            report_scope(scope(futures[future]), "truncated", reason="late result after collection deadline")
            return False
        return True

    remaining = max(0, deadline - time.monotonic())
    try:
        for future in as_completed(futures, timeout=remaining):
            consumed.add(future)
            if available(future):
                yield future
    except TimeoutError:
        pass
    for future, value in futures.items():
        if future in consumed:
            continue
        if future.done():
            stamp = completion(future)
            if stamp is None:
                stamp = time.monotonic()
            if stamp < deadline:
                consumed.add(future)
                yield future
            else:
                report_scope(scope(value), "truncated", reason="late result after collection deadline")
        else:
            report_scope(scope(value), "truncated", reason="collection deadline exhausted")


def _submit(pool, function, *args, **kwargs):
    completion = {}
    def timed():
        try:
            return function(*args, **kwargs)
        finally:
            completion["at"] = time.monotonic()
    future = pool.submit(timed)
    future.finished_at = completion
    return future


# ---------------------------------------------------------------------------
# Public handler interface
# ---------------------------------------------------------------------------

def fetch(
    *,
    since: str,
    max_results: int = 500,
    auth_context: Dict[str, Any],
    source_tag: str = "onenote",
    notebook_filter: Optional[str] = None,
    section_filter: Optional[str] = None,
    include_personal: bool = False,
    deadline: float | None = None,
    **kwargs: Any,
) -> Iterator[Dict[str, Any]]:
    """Yield OneNote page records modified since *since*.

    Parallel strategy (3 stages):
      1. List all sections across notebooks concurrently.
      2. List pages (with modified_since filter) across sections concurrently.
      3. Fetch page HTML content concurrently (up to _CONTENT_WORKERS threads).
    This turns N×serial_content_latency into ~1×max_content_latency.
    """
    access_token = auth_context.get("access_token", "")
    if not access_token:
        raise RuntimeError("[onenote] auth_context missing access_token")
    if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results <= 0:
        raise ValueError("max_results must be a positive integer")

    # Normalize modified_since to ISO 8601 UTC
    modified_since: Optional[str] = None
    try:
        dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
        modified_since = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        import re
        from datetime import timedelta
        relative = re.fullmatch(r"(\d+)([dh])", since.lower())
        if relative:
            amount, unit = int(relative[1]), relative[2]
            delta = timedelta(hours=amount) if unit == "h" else timedelta(days=amount)
            modified_since = (datetime.now(timezone.utc) - delta).strftime("%Y-%m-%dT%H:%M:%SZ")

    print(f"[onenote] modified_since={modified_since} notebook_filter={notebook_filter}",
          file=sys.stderr)

    notebooks = _list_notebooks(access_token, include_personal=include_personal,
                                **({"deadline": deadline} if deadline is not None else {}))
    if notebook_filter:
        filt = notebook_filter.lower()
        notebooks = [nb for nb in notebooks if filt in nb.get("displayName", "").lower()]
    if not notebooks:
        print("[onenote] No notebooks found", file=sys.stderr)
        return

    # ── Stage 1: list sections across all notebooks in parallel ────────────
    nb_sections: list[tuple[dict, dict]] = []   # (notebook, section)
    pool = ThreadPoolExecutor(max_workers=min(len(notebooks), 4))
    try:
        fut_to_nb = {_submit(pool, _list_sections, access_token, nb["id"],
                                 **({"deadline": deadline} if deadline is not None else {})): nb
                     for nb in notebooks}
        for fut in _ready(fut_to_nb, deadline, lambda nb: f"onenote:notebook:{nb.get('id', '')}"):
            nb = fut_to_nb[fut]
            nb_name = nb.get("displayName", "Unknown")
            try:
                sections = fut.result()
            except Exception as exc:
                from lib.connector_coverage import report_scope  # type: ignore[import]
                report_scope(f"onenote:notebook:{nb.get('id', '')}", "failed", reason=type(exc).__name__)
                print(f"[onenote] WARN: skipping notebook '{nb_name}': {exc}", file=sys.stderr)
                continue
            if section_filter:
                s_filt = section_filter.lower()
                sections = [s for s in sections if s_filt in s.get("displayName", "").lower()]
            nb_sections.extend((nb, s) for s in sections)
    finally:
        pool.shutdown(wait=deadline is None, cancel_futures=deadline is not None)

    if not nb_sections:
        return

    # ── Stage 2: list pages across all sections in parallel ────────────────
    pages_to_fetch: list[tuple[dict, dict, dict]] = []  # (notebook, section, page)
    pool = ThreadPoolExecutor(max_workers=min(len(nb_sections), 8))
    try:
        fut_to_sec = {_submit(pool, _list_pages, access_token, sec["id"], modified_since,
                                  **({"deadline": deadline} if deadline is not None else {})): (nb, sec)
                      for nb, sec in nb_sections}
        for fut in _ready(fut_to_sec, deadline, lambda pair: f"onenote:section:{pair[1].get('id', '')}"):
            nb, sec = fut_to_sec[fut]
            sec_name = sec.get("displayName", "Unknown")
            try:
                pages = fut.result()
            except Exception as exc:
                from lib.connector_coverage import report_scope  # type: ignore[import]
                report_scope(f"onenote:section:{sec.get('id', '')}", "failed", reason=type(exc).__name__)
                print(f"[onenote] WARN: skipping section '{sec_name}': {exc}", file=sys.stderr)
                continue
            pages_to_fetch.extend((nb, sec, page) for page in pages)
    finally:
        pool.shutdown(wait=deadline is None, cancel_futures=deadline is not None)

    # Respect max_results cap before spawning content threads
    if len(pages_to_fetch) > max_results:
        from lib.connector_coverage import report_scope  # type: ignore[import]
        report_scope("onenote:pages", "truncated", records=max_results, reason="max_results reached")
    pages_to_fetch = pages_to_fetch[:max_results]
    if not pages_to_fetch:
        return

    print(f"[onenote] fetching content for {len(pages_to_fetch)} pages "
          f"({_CONTENT_WORKERS} workers)", file=sys.stderr)

    # ── Stage 3: fetch page content in parallel ─────────────────────────────
    def _fetch_one(nb: dict, sec: dict, page: dict) -> Dict[str, Any]:
        raw_html = _fetch_page_content(access_token, page["id"],
                                       **({"deadline": deadline} if deadline is not None else {}))
        content_text = _onenote_html_to_text(raw_html)
        if not content_text.strip():
            raise ValueError("OneNote page content is unavailable")
        modified = page.get("lastModifiedDateTime", "")
        return {
            "id": page["id"],
            "date_iso": modified,
            "subject": page.get("title", "(no title)"),
            "body": content_text,
            "notebook": nb.get("displayName", "Unknown"),
            "section": sec.get("displayName", "Unknown"),
            "page_title": page.get("title", "(no title)"),
            "last_modified": modified,
            "content_text": content_text,
            "source": source_tag,
        }

    pool = ThreadPoolExecutor(max_workers=_CONTENT_WORKERS)
    try:
        fut_to_page = {_submit(pool, _fetch_one, nb, sec, page): page
                       for nb, sec, page in pages_to_fetch}
        for fut in _ready(fut_to_page, deadline, lambda page: f"onenote:page:{page.get('id', '')}"):
            page = fut_to_page[fut]
            page_title = page.get("title", "(no title)")
            try:
                yield fut.result()
            except Exception as exc:
                from lib.connector_coverage import report_scope  # type: ignore[import]
                report_scope(f"onenote:page:{page.get('id', '')}", "failed", reason=type(exc).__name__)
                print(f"[onenote] WARN: skipping page '{page_title}': {exc}", file=sys.stderr)
    finally:
        pool.shutdown(wait=deadline is None, cancel_futures=deadline is not None)


def health_check(auth_context: Dict[str, Any]) -> bool:
    """Verify MS Graph token and OneNote API reachability."""
    try:
        from lib.msgraph import _graph_get  # type: ignore[import]
        access_token = auth_context.get("access_token", "")
        if not access_token:
            return False
        resp = _graph_get(access_token, "/me/onenote/notebooks", {"$top": "1"})
        return "value" in resp
    except Exception as exc:
        print(f"[onenote] health_check failed: {exc}", file=sys.stderr)
        return False
        return False
