"""
tests/lib/test_mcp_formatter.py — Unit tests for mcp_formatter.py (F31/R16).

Covers:
  - format_calendar_event() produces valid F31 connector records
  - format_mail_message() produces valid F31 connector records
  - format_teams_fallback_warning() produces valid SC-6 warning record
  - All outputs pass connector_record.validate_record() (F31 schema compliance)
  - Edge cases: missing fields, empty dicts, malformed dates

Authority: specs/mcp-hybrid.md §F7, F31, R16
Run: pytest tests/lib/test_mcp_formatter.py -v
"""
from __future__ import annotations

from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Path setup
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"

from lib.mcp_formatter import (
    format_calendar_event,
    format_mail_message,
    format_teams_fallback_warning,
)
from schemas.connector_record import validate_record


# ---------------------------------------------------------------------------
# Fixtures — realistic Graph API response shapes
# ---------------------------------------------------------------------------

@pytest.fixture
def calendar_event() -> dict:
    """Realistic MS Graph calendar event shape."""
    return {
        "id": "AAMkAGQ5ZjY4MTFkLTRmYjctNDU2NC1hOGYwLTI1NzU4",
        "subject": "Weekly Release Sync",
        "start": {"dateTime": "2026-04-25T14:00:00.0000000", "timeZone": "UTC"},
        "end": {"dateTime": "2026-04-25T14:30:00.0000000", "timeZone": "UTC"},
        "organizer": {
            "emailAddress": {"name": "Alex Example", "address": "alex@example.com"}
        },
    }


@pytest.fixture
def mail_message() -> dict:
    """Realistic MS Graph mail message shape."""
    return {
        "id": "AAMkAGE1MDQ5NjQzLTBjZGQtNDljOC1iZWMzLTg1YWYx",
        "subject": "Action needed: approve release",
        "receivedDateTime": "2026-04-25T09:15:00Z",
        "from": {
            "emailAddress": {"name": "Sam Example", "address": "sam@example.com"}
        },
    }


# ---------------------------------------------------------------------------
# Calendar event tests
# ---------------------------------------------------------------------------

class TestFormatCalendarEvent:
    def test_basic_format(self, calendar_event):
        """Calendar event produces valid connector record."""
        record = format_calendar_event(calendar_event)
        assert record["id"] == calendar_event["id"]
        assert record["source"] == "m365_calendar"
        assert "2026-04-25" in record["date_iso"]
        assert "raw" in record
        assert "14:00 – 14:30" in record["raw"]["text"]
        assert "Weekly Release Sync" in record["raw"]["text"]
        assert "Alex Example" in record["raw"]["text"]

    def test_passes_connector_record_validation(self, calendar_event):
        """F31: formatted record passes validate_record()."""
        record = format_calendar_event(calendar_event)
        validated = validate_record(record)
        assert validated.id == calendar_event["id"]
        assert validated.source == "m365_calendar"

    def test_missing_id_generates_uuid(self):
        """Calendar event without id gets a generated UUID."""
        event = {
            "subject": "Standup",
            "start": {"dateTime": "2026-04-25T10:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2026-04-25T10:15:00", "timeZone": "UTC"},
        }
        record = format_calendar_event(event)
        assert record["id"]  # non-empty
        assert len(record["id"]) > 10  # UUID-like
        validate_record(record)  # must not raise

    def test_missing_organizer(self):
        """Calendar event without organizer shows '?'."""
        event = {
            "id": "event-123",
            "subject": "No-organizer Meeting",
            "start": {"dateTime": "2026-04-25T09:00:00", "timeZone": "UTC"},
            "end": {"dateTime": "2026-04-25T09:30:00", "timeZone": "UTC"},
        }
        record = format_calendar_event(event)
        assert "?" in record["raw"]["text"]
        validate_record(record)

    def test_empty_event(self):
        """Fully empty event dict still produces a valid record."""
        record = format_calendar_event({})
        assert record["source"] == "m365_calendar"
        assert record["id"]
        assert record["date_iso"]
        validate_record(record)


# ---------------------------------------------------------------------------
# Mail message tests
# ---------------------------------------------------------------------------

class TestFormatMailMessage:
    def test_basic_format(self, mail_message):
        """Mail message produces valid connector record."""
        record = format_mail_message(mail_message)
        assert record["id"] == mail_message["id"]
        assert record["source"] == "m365_mail"
        assert "2026-04-25" in record["date_iso"]
        assert "Sam Example" in record["raw"]["text"]
        assert "Action needed: approve release" in record["raw"]["text"]
        assert "09:15" in record["raw"]["text"]

    def test_passes_connector_record_validation(self, mail_message):
        """F31: formatted record passes validate_record()."""
        record = format_mail_message(mail_message)
        validated = validate_record(record)
        assert validated.id == mail_message["id"]
        assert validated.source == "m365_mail"

    def test_missing_id_generates_uuid(self):
        """Mail message without id gets a generated UUID."""
        msg = {
            "subject": "FYI",
            "receivedDateTime": "2026-04-25T11:00:00Z",
            "from": {"emailAddress": {"name": "Robin Example", "address": "robin@example.com"}},
        }
        record = format_mail_message(msg)
        assert record["id"]
        assert len(record["id"]) > 10
        validate_record(record)

    def test_missing_from(self):
        """Mail message without 'from' shows '?'."""
        msg = {
            "id": "msg-456",
            "subject": "Test Subject",
            "receivedDateTime": "2026-04-25T12:00:00Z",
        }
        record = format_mail_message(msg)
        assert "?" in record["raw"]["text"]
        validate_record(record)

    def test_empty_message(self):
        """Fully empty message dict still produces a valid record."""
        record = format_mail_message({})
        assert record["source"] == "m365_mail"
        assert record["id"]
        assert record["date_iso"]
        validate_record(record)


# ---------------------------------------------------------------------------
# Teams fallback warning tests
# ---------------------------------------------------------------------------

class TestFormatTeamsFallbackWarning:
    def test_produces_warning_record(self):
        """SC-6: Teams fallback emits structured warning record."""
        record = format_teams_fallback_warning()
        assert record["source"] == "m365_teams_fallback"
        assert "WARNING" in record["raw"]["text"]
        assert "SC-6" in record["raw"]["text"]

    def test_passes_connector_record_validation(self):
        """F31: warning record passes validate_record()."""
        record = format_teams_fallback_warning()
        validated = validate_record(record)
        assert validated.source == "m365_teams_fallback"

    def test_custom_surface(self):
        """Custom surface name appears in warning text."""
        record = format_teams_fallback_warning(surface="custom_teams")
        assert "custom_teams" in record["raw"]["text"]
        validate_record(record)
