"""
scripts/connectors/rss_feed.py — RSS/Atom feed connector for Artha.

Fetches items from RSS 2.0 and Atom 1.0 feeds using only Python stdlib
(xml.etree.ElementTree + urllib). No third-party dependencies required.

Output record format (matches email-adjacent schema for pipeline compatibility):
  - id:           <guid> or <link>
  - subject:      <title>
  - from:         feed title + feed URL
  - date_iso:     <pubDate> or <updated> as ISO-8601 UTC; date_basis="feed" when inherited
  - body:         <description> or <content> (HTML tags stripped)
  - source:       "rss"
  - feed_url:     the source feed URL
  - link:         item link for opening in browser

Connector registry entry (config/connectors.yaml):
  rss_feed:
    type: feed
    provider: rss
    enabled: false   # set to true and configure feeds below
    description: "RSS/Atom feed reader — no auth required"
    auth:
      method: none
    fetch:
      handler: "scripts/connectors/rss_feed.py"
      feeds:
        - url: "https://example.com/community.xml"
          tag: "community"
          domain: "social"
        - url: "https://feeds.finance.yahoo.com/news/..."
          tag: "finance_news"
          domain: "finance"
      default_max_results: 25
      timeout_seconds: 10
    output:
      format: jsonl
      source_tag: "rss"

"""
from __future__ import annotations

import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Iterator

# XML namespace maps
_ATOM_NS = "http://www.w3.org/2005/Atom"
_CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"
_DC_NS = "http://purl.org/dc/elements/1.1/"

_TAG_STRIP = re.compile(r"<[^>]+>")
_WHITESPACE_COLLAPSE = re.compile(r"\s{2,}")


def _strip_html(text: str) -> str:
    """Remove HTML tags and collapse whitespace."""
    if not text:
        return ""
    text = _TAG_STRIP.sub(" ", text)
    text = _WHITESPACE_COLLAPSE.sub(" ", text)
    return text.strip()


def _parse_rfc2822_date(date_str: str) -> str | None:
    """Parse RFC 2822 date (used in RSS pubDate) to ISO-8601 UTC string."""
    if not date_str:
        return None
    try:
        dt = parsedate_to_datetime(date_str.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_iso_date(date_str: str) -> str | None:
    """Parse ISO-8601 date (used in Atom <updated>) to UTC ISO-8601 string."""
    if not date_str:
        return None
    try:
        dt = datetime.fromisoformat(date_str.strip().removesuffix("Z") + (
            "+00:00" if date_str.strip().endswith("Z") else ""
        ))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        return None


def _fetch_feed_text(url: str, timeout: int = 10) -> str:
    """Fetch a feed URL and return the response body as text."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Artha-RSS/1.0 (personal intelligence OS; https://github.com/ArthaOS/artha)",
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
        }
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset("utf-8")
        return resp.read().decode(charset, errors="replace")


def _date(raw: str, parser, issues: dict[str, int]) -> str | None:
    if not raw.strip():
        issues["missing dates"] = issues.get("missing dates", 0) + 1
        return None
    parsed = parser(raw)
    if not parsed:
        issues["invalid dates"] = issues.get("invalid dates", 0) + 1
    return parsed


def _record_id(guid: str, issues: dict[str, int]) -> bool:
    if not guid.strip():
        issues["record validation failed: missing id"] = issues.get("record validation failed: missing id", 0) + 1
        return False
    return True


def _parse_rss_channel(root: ET.Element, feed_url: str, max_results: int, since_dt: datetime | None,
                       issues: dict[str, int] | None = None, observed: set[str] | None = None) -> list[dict]:
    """Parse RSS 2.0 channel items."""
    items: list[dict] = []
    issues = issues if issues is not None else {}
    channel = root.find("channel")
    if channel is None:
        channel = root

    feed_title = (channel.findtext("title") or "").strip()
    channel_date = _parse_rfc2822_date(channel.findtext("pubDate") or "")

    for item in channel.findall("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub_date_raw = item.findtext("pubDate") or ""
        guid = (item.findtext("guid") or link).strip()
        description = item.findtext("description") or ""
        # content:encoded is richer when available
        content_encoded = item.findtext(f"{{{_CONTENT_NS}}}encoded") or ""
        body = _strip_html(content_encoded or description)[:2000]

        dc_date = item.findtext(f"{{{_DC_NS}}}date")
        date_basis = "feed" if not pub_date_raw.strip() and dc_date is None and channel_date else None
        date_iso = (channel_date if date_basis else _parse_iso_date(dc_date) if dc_date is not None and not pub_date_raw.strip()
                    else _date(pub_date_raw, _parse_rfc2822_date, issues))
        if dc_date is not None and not pub_date_raw.strip() and not date_iso:
            issues["invalid dates"] = issues.get("invalid dates", 0) + 1
        if not date_iso:
            continue

        # Respect `since` filter
        if since_dt and date_iso:
            try:
                item_dt = datetime.fromisoformat(date_iso)
                if item_dt.tzinfo is None:
                    item_dt = item_dt.replace(tzinfo=timezone.utc)
                if item_dt < since_dt:
                    continue
            except ValueError:
                pass

        if not _record_id(guid, issues):
            continue
        if observed is not None:
            observed.add(guid)
        if len(items) >= max_results:
            issues["max_results reached"] = issues.get("max_results reached", 0) + 1
            continue
        items.append({
            "id": guid,
            "subject": title,
            "from": f"{feed_title} <{feed_url}>",
            "date_iso": date_iso,
            "body": body,
            "source": "rss",
            "feed_url": feed_url,
            "link": link,
            **({"date_basis": date_basis} if date_basis else {}),
        })

    return items


def _parse_atom_feed(root: ET.Element, feed_url: str, max_results: int, since_dt: datetime | None,
                     issues: dict[str, int] | None = None, observed: set[str] | None = None) -> list[dict]:
    """Parse Atom 1.0 feed entries."""
    items: list[dict] = []
    issues = issues if issues is not None else {}
    feed_title_el = root.find(f"{{{_ATOM_NS}}}title")
    feed_title = (feed_title_el.text or "").strip() if feed_title_el is not None else ""

    for entry in root.findall(f"{{{_ATOM_NS}}}entry"):
        title_el = entry.find(f"{{{_ATOM_NS}}}title")
        title = (title_el.text or "").strip() if title_el is not None else ""

        link_el = entry.find(f"{{{_ATOM_NS}}}link[@rel='alternate']")
        if link_el is None:
            link_el = entry.find(f"{{{_ATOM_NS}}}link")
        link = link_el.get("href", "") if link_el is not None else ""

        id_el = entry.find(f"{{{_ATOM_NS}}}id")
        guid = (id_el.text or link or "").strip() if id_el is not None else link

        updated_el = entry.find(f"{{{_ATOM_NS}}}updated")
        updated_raw = (updated_el.text or "") if updated_el is not None else ""
        date_iso = _date(updated_raw, _parse_iso_date, issues)
        if not date_iso:
            continue

        content_el = entry.find(f"{{{_ATOM_NS}}}content")
        summary_el = entry.find(f"{{{_ATOM_NS}}}summary")
        content_raw = (content_el.text or "") if content_el is not None else ""
        summary_raw = (summary_el.text or "") if summary_el is not None else ""
        body = _strip_html(content_raw or summary_raw)[:2000]

        # `since` filter
        if since_dt and date_iso:
            try:
                item_dt = datetime.fromisoformat(date_iso)
                if item_dt.tzinfo is None:
                    item_dt = item_dt.replace(tzinfo=timezone.utc)
                if item_dt < since_dt:
                    continue
            except ValueError:
                pass

        if not _record_id(guid, issues):
            continue
        if observed is not None:
            observed.add(guid)
        if len(items) >= max_results:
            issues["max_results reached"] = issues.get("max_results reached", 0) + 1
            continue
        items.append({
            "id": guid,
            "subject": title,
            "from": f"{feed_title} <{feed_url}>",
            "date_iso": date_iso,
            "body": body,
            "source": "rss",
            "feed_url": feed_url,
            "link": link,
        })

    return items


def _parse_feed(xml_text: str, feed_url: str, max_results: int, since_dt: datetime | None,
                issues: dict[str, int] | None = None, observed: set[str] | None = None) -> list[dict]:
    """Detect feed format and parse accordingly."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid XML in feed {feed_url}: {exc}") from exc

    tag = root.tag.lower()
    # Atom: root tag is {namespace}feed or "feed"
    if tag in (f"{{{_ATOM_NS.lower()}}}feed", "feed"):
        return _parse_atom_feed(root, feed_url, max_results, since_dt, issues, observed)
    # RSS 2.0: root tag is "rss", "rdf:RDF", or similar
    if tag == "rss" or tag.endswith("}rdf"):
        return _parse_rss_channel(root, feed_url, max_results, since_dt, issues, observed)
    raise ValueError("Unrecognized feed XML")


def _since_to_datetime(since: str) -> datetime | None:
    """Convert a since string to a UTC-aware datetime, or None if unparseable."""
    if not since:
        return None
    # Relative: "7d", "24h", "30m"
    m = re.fullmatch(r"(\d+)([dhm])", since.lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        from datetime import timedelta  # noqa: PLC0415
        delta = {"d": timedelta(days=n), "h": timedelta(hours=n), "m": timedelta(minutes=n)}[unit]
        return datetime.now(timezone.utc) - delta
    # ISO-8601 absolute
    try:
        dt = datetime.fromisoformat(since)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _fetch_with_retry(url: str, timeout: int, deadline: float | None, retry_budget: list[float]) -> str:
    from lib.retry import request_timeout
    try:
        return _fetch_feed_text(url, timeout=request_timeout(timeout, deadline))
    except Exception as exc:
        if (str(exc) == "shared collection deadline exhausted" or not (
                isinstance(exc, TimeoutError) or isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError)
                or isinstance(exc, urllib.error.HTTPError) and 500 <= exc.code <= 599)):
            raise
        if retry_budget[0] <= 0 or deadline is not None and time.monotonic() + 0.25 >= deadline: raise
        started = time.monotonic()
        try:
            time.sleep(min(0.25, retry_budget[0]))
            remaining = retry_budget[0] - (time.monotonic() - started)
            if remaining <= 0: raise exc
            return _fetch_feed_text(url, timeout=min(request_timeout(timeout, deadline), remaining))
        except TimeoutError as retry_exc:
            if str(retry_exc) == "shared collection deadline exhausted":
                raise exc
            raise
        finally:
            retry_budget[0] = max(0.0, retry_budget[0] - (time.monotonic() - started))


# ---------------------------------------------------------------------------
# Public connector API (matches ConnectorHandler protocol)
# ---------------------------------------------------------------------------

def fetch(
    *,
    since: str = "7d",
    max_results: int = 25,
    auth_context: Dict[str, Any] | None = None,
    source_tag: str = "rss",
    feeds: list[dict] | None = None,
    timeout_seconds: int = 10,
    deadline: float | None = None,
    **kwargs: Any,
) -> Iterator[Dict[str, Any]]:
    """Yield RSS/Atom feed items from configured feed URLs.

    Args:
        since:           Fetch items published after this point (ISO or relative like "7d").
        max_results:     Maximum total items to return across all feeds.
        auth_context:    Not used for RSS (public feeds require no auth).
        source_tag:      Tag to apply as "source" field (default: "rss").
        feeds:           List of feed dicts: {"url": "...", "tag": "...", "domain": "..."}.
                         Reads from auth_context["feeds"] if not provided directly.
        timeout_seconds: HTTP request timeout per feed.

    Completed feeds stream immediately; when several feeds compete for a small cap,
    buffered overflow is interleaved fairly. Failed feeds are named in Coverage.
    """
    if feeds is None:
        feeds = (auth_context or {}).get("feeds", [])

    since_dt = _since_to_datetime(since)
    max_results = max(0, max_results)
    retry_budget = [20.0]
    from lib.connector_coverage import CoverageStore

    coverage = CoverageStore()
    observations: list[tuple[str, str, set[str] | None, set[str]]] = []
    parsed: list[tuple[str, str, str, list[dict], dict[str, int], set[str], str]] = []
    emitted: list[int] = []
    total_yielded = 0
    def emit(index: int):
        nonlocal total_yielded
        scope, feed_tag, domain_hint, items, issues, _, _ = parsed[index]
        if emitted[index] >= len(items) or total_yielded >= max_results:
            return None
        item = items[emitted[index]]
        emitted[index] += 1
        total_yielded += 1
        return {**item, "source": source_tag or feed_tag, "domain_hint": domain_hint}

    def finish(index: int):
        scope, tag, _domain, items, issues, observed, url = parsed[index]
        remaining = len(items) - emitted[index]
        if remaining:
            issues["max_results reached"] = issues.get("max_results reached", 0) + remaining
        observations.append((tag, url, observed, {item["id"] for item in items[:emitted[index]]}))
        if issues:
            for reason, count in issues.items():
                _report(scope, "truncated", f"{reason}: {count}", records=emitted[index])
        else:
            _report(scope, "complete", records=emitted[index])

    for feed_index, feed_cfg in enumerate(feeds):
        feed_tag = feed_cfg.get("tag", "rss")
        domain_hint = feed_cfg.get("domain", "")
        scope = f"rss:{feed_tag}"
        if deadline is not None and time.monotonic() >= deadline:
            _report(scope, "truncated", "collection deadline exhausted")
            continue
        url = feed_cfg.get("url")
        if url is not None and not isinstance(url, str):
            _report(scope, "failed", "feed URL invalid")
            continue
        url = url.strip() if isinstance(url, str) else ""
        if not url:
            _report(scope, "failed", "feed URL missing")
            continue
        try:
            xml_text = _fetch_with_retry(url, timeout_seconds, deadline, retry_budget)
        except TimeoutError as exc:
            observations.append((feed_tag, url, None, set()))
            if deadline is not None and str(exc) == "shared collection deadline exhausted":
                _report(scope, "truncated", "collection deadline exhausted")
                continue
            _report(scope, "failed", "fetch error: TimeoutError")
            continue
        except Exception as exc:
            observations.append((feed_tag, url, None, set()))
            reason = f"fetch error: {type(exc).__name__}"
            if isinstance(exc, urllib.error.HTTPError):
                reason += f" {exc.code}"
            _report(scope, "failed", reason)
            continue
        try:
            issues: dict[str, int] = {}
            observed: set[str] = set()
            items = _parse_feed(xml_text, url, max_results + 1, since_dt, issues, observed)
        except (ValueError, TypeError):
            observations.append((feed_tag, url, None, set()))
            _report(scope, "failed", "parse error: invalid feed XML")
            continue
        rejected = issues.get("record validation failed: missing id", 0)
        if rejected:
            from lib.connector_coverage import report_rejected
            report_rejected(scope, rejected, "record validation failed: missing id")
        parsed.append((scope, feed_tag, domain_hint, items, issues, observed, url))
        emitted.append(0)
        index = len(parsed) - 1
        remaining_capacity = max_results - total_yielded
        reserve = min(len(feeds) - feed_index - 1, max(0, remaining_capacity - 1))
        available = max(0, remaining_capacity - reserve)
        fair = reserve > 0 and len(items) > available
        while emitted[index] < len(items) and emitted[index] < available and total_yielded < max_results:
            record = emit(index)
            if record is not None:
                yield record
        if not fair and emitted[index] == len(items):
            finish(index)
            parsed[index] = (scope, feed_tag, domain_hint, [], {}, set(), url)

    while total_yielded < max_results:
        progress = False
        for index, (_, _, _, items, _, _, _) in enumerate(parsed):
            if total_yielded >= max_results:
                break
            if emitted[index] >= len(items):
                continue
            record = emit(index)
            if record is not None:
                progress = True
                yield record
        if not progress:
            break
    for index, (scope, _tag, _domain, items, issues, observed, _) in enumerate(parsed):
        if items or issues or observed:
            finish(index)
    for observation in observations:
        coverage.observe_rss_loss(*observation)


def _report(scope: str, status: str, reason: str = "", *, records: int = 0) -> None:
    from lib.connector_coverage import report_scope

    report_scope(scope, status, records=records, reason=reason)
    if status != "complete":
        print(f"[rss] {scope}: {status}: {reason}", file=sys.stderr)


def health_check(auth_context: Dict[str, Any] | None = None) -> bool:
    """Verify that at least one configured feed is reachable.

    Returns True if any configured feed can be fetched, False if all fail.
    When no feeds are configured, returns True (vacuously healthy).
    """
    feeds = (auth_context or {}).get("feeds", [])
    if not feeds:
        return True  # nothing to check

    for feed_cfg in feeds:
        url = feed_cfg.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        try:
            _fetch_feed_text(url.strip(), timeout=5)
            return True  # at least one feed works
        except Exception:
            continue

    return False  # all feeds failed
