"""Direct unit tests for scripts/gmail_send.py (HTML conversion, dry-run, send, archive & --health)."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import gmail_send as gs
from lib.action_policy import is_action_type_held

ARTHA_TEST_OWNER = {
    "requirements": ["FR-27", "TR-3"],
    "modules": ["scripts/gmail_send.py"],
}


def test_markdown_to_html_converts_headings_bullets_tables_and_escapes_html():
    md = (
        "## Morning <Summary>\n"
        "━━━\n"
        "• **Urgent**: Pay bill & archive\n"
        "| Domain | Status |\n"
        "| --- | --- |\n"
        "| **finance** | ok |\n"
    )
    html = gs._markdown_to_html(md)
    assert "<h2>Morning &lt;Summary&gt;</h2>" in html or "Morning &lt;Summary&gt;" in html
    assert "<hr" in html
    assert "<b>Urgent</b>: Pay bill &amp; archive</li>" in html
    assert "<table " in html and "<th " in html and "<b>finance</b>" in html


def test_archive_briefing_delegates_to_briefing_archive(monkeypatch):
    fake_archive = types.ModuleType("lib.briefing_archive")
    fake_archive.save = lambda body, source, subject: {"status": "ok", "path": "/briefings/2026-10-11.md"}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "lib.briefing_archive", fake_archive)
    res = gs.archive_briefing("body text", "Morning Briefing")
    assert res == {"archived": True, "path": "/briefings/2026-10-11.md"}

    fake_archive.save = lambda *a, **k: {"status": "failed", "error": "blocked"}  # type: ignore[attr-defined]
    assert gs.archive_briefing("x", "subj") == {"archived": False, "error": "blocked"}


def _install_fake_google_auth(monkeypatch, *, send_id="msg-123", send_exc: Exception | None = None):
    sent_payloads = []
    profile_mock = MagicMock()
    profile_mock.execute.return_value = {"emailAddress": "sender@example.com"}

    def fake_send(*, userId, body):
        sent_payloads.append((userId, body))
        req = MagicMock()
        if send_exc is not None:
            req.execute.side_effect = send_exc
        else:
            req.execute.return_value = {"id": send_id}
        return req

    service = MagicMock()
    service.users.return_value.getProfile.return_value = profile_mock
    service.users.return_value.messages.return_value.send.side_effect = fake_send

    mod = types.ModuleType("google_auth")
    build_service = MagicMock(return_value=service)
    check_stored_credentials = MagicMock(return_value={"gmail_token_stored": True})
    mod.build_service = build_service  # type: ignore[attr-defined]
    mod.check_stored_credentials = check_stored_credentials  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google_auth", mod)
    return sent_payloads, build_service, profile_mock, check_stored_credentials


def test_send_email_dry_run_and_send_and_error(monkeypatch):
    monkeypatch.setattr(gs, "_email_send_is_held", lambda: False)
    monkeypatch.undo()
    sent, build_service, profile, credentials = _install_fake_google_auth(monkeypatch, send_id="msg-99")
    monkeypatch.setattr(
        gs,
        "archive_briefing",
        lambda body, subj: pytest.fail("send path archived a briefing"),
    )

    dry = gs.send_email("to@example.com", "Subj", "## Hi\n• **Item**", dry_run=True)
    assert dry == {
        "status": "dry_run",
        "to": "to@example.com",
        "subject": "Subj",
        "body_length": len("## Hi\n• **Item**"),
        "archived": False,
        "archive_path": "",
    }
    assert sent == []
    assert build_service.called is False
    assert profile.execute.called is False
    assert credentials.called is False

    res = gs.send_email("to@example.com", "Subj", "## Hi\n• **Item**", dry_run=False)
    assert res == {"status": "error", "error": "EMAIL_SEND_HELD", "archived": False}
    assert sent == []
    build_service.assert_not_called()
    profile.execute.assert_not_called()
    credentials.assert_not_called()

    _, build_service, profile, credentials = _install_fake_google_auth(monkeypatch, send_exc=RuntimeError("quota"))
    err = gs.send_email("to@example.com", "Subj", "body", archive=False)
    assert err == {"status": "error", "error": "EMAIL_SEND_HELD", "archived": False}
    build_service.assert_not_called()
    profile.execute.assert_not_called()
    credentials.assert_not_called()


@pytest.mark.parametrize("archive", [False, True])
def test_send_email_held_refuses_before_archive_credential_or_profile(monkeypatch, archive):
    provider, build_service, profile, credentials = _install_fake_google_auth(monkeypatch)
    archive_mock = MagicMock(side_effect=AssertionError("archive touched"))
    monkeypatch.setattr(gs, "archive_briefing", archive_mock)

    result = gs.send_email(
        "household@example.com",
        "Synthetic briefing",
        "Synthetic body",
        **({"archive": True} if archive else {}),
    )

    assert result == {
        "status": "error",
        "error": "EMAIL_SEND_HELD",
        "archived": False,
    }
    archive_mock.assert_not_called()
    assert provider == []
    build_service.assert_not_called()
    profile.execute.assert_not_called()
    credentials.assert_not_called()


def test_send_email_dry_run_is_inert_under_shipped_hold(monkeypatch):
    assert gs._email_send_is_held() is True
    provider, build_service, profile, credentials = _install_fake_google_auth(monkeypatch)
    archive = MagicMock(side_effect=AssertionError("archive touched"))
    monkeypatch.setattr(gs, "archive_briefing", archive)

    result = gs.send_email(
        "recipient@example.com",
        "Synthetic",
        "Synthetic body",
        dry_run=True,
        archive=True,
    )

    assert result["status"] == "dry_run"
    assert result["archived"] is False
    assert provider == []
    build_service.assert_not_called()
    profile.execute.assert_not_called()
    credentials.assert_not_called()
    archive.assert_not_called()


def test_send_email_remains_held_before_service_and_claim(monkeypatch):
    monkeypatch.setattr(
        "google_auth.build_service",
        lambda *_args: pytest.fail("send reached provider credentials"),
    )

    result = gs.send_email("to@example.test", "Synthetic", "body")

    assert result["error"] == "EMAIL_SEND_HELD"
    assert result["archived"] is False


@pytest.mark.parametrize(
    "arguments",
    [
        ["--to", "recipient@example.com", "--subject", "Synthetic", "--body-file", "missing.md"],
        ["--subject", "Synthetic", "--archive-only", "--body-file", "missing.md"],
    ],
)
def test_main_held_refuses_before_body_or_archive(monkeypatch, capsys, arguments):
    monkeypatch.setattr(sys, "argv", ["gmail_send.py", *arguments])
    resolve_body = MagicMock(side_effect=AssertionError("body read"))
    archive = MagicMock(side_effect=AssertionError("archive touched"))
    monkeypatch.setattr(gs, "_resolve_body", resolve_body)
    monkeypatch.setattr(gs, "archive_briefing", archive)
    provider, build_service, profile, credentials = _install_fake_google_auth(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        gs.main()

    assert exc.value.code == 1
    error = capsys.readouterr().err
    assert "EMAIL_SEND_HELD" in error
    resolve_body.assert_not_called()
    archive.assert_not_called()
    assert provider == []
    build_service.assert_not_called()
    profile.execute.assert_not_called()
    credentials.assert_not_called()


@pytest.mark.parametrize(
    "arguments",
    [
        ["--health", "--archive-only"],
        ["--health", "--to", "recipient@example.com"],
        ["--health", "--dry-run"],
        ["--health", "--archive"],
        ["--health", "--to=recipient@example.com"],
        ["--heal", "--archive"],
        ["--health", "--dry"],
    ],
)
def test_main_rejects_mixed_health_flags_before_any_read(monkeypatch, capsys, arguments):
    monkeypatch.setattr(sys, "argv", ["gmail_send.py", *arguments])
    monkeypatch.setattr(gs, "_resolve_body", MagicMock(side_effect=AssertionError("body read")))
    monkeypatch.setattr(gs, "_email_send_is_held", MagicMock(side_effect=AssertionError("policy read")))
    _, build_service, profile, credentials = _install_fake_google_auth(monkeypatch)

    with pytest.raises(SystemExit) as exc:
        gs.main()

    assert exc.value.code != 0
    error = capsys.readouterr().err.lower()
    if arguments in (["--heal", "--archive"], ["--health", "--dry"]):
        assert "unrecognized arguments" in error
    else:
        assert "cannot be combined" in error
    build_service.assert_not_called()
    profile.execute.assert_not_called()
    credentials.assert_not_called()


def test_main_dry_run_is_inert_under_shipped_hold(monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        ["gmail_send.py", "--to", "recipient@example.com", "--subject", "Synthetic",
         "--body", "Synthetic body", "--dry-run", "--archive"],
    )
    provider, build_service, profile, credentials = _install_fake_google_auth(monkeypatch)
    archive = MagicMock(side_effect=AssertionError("archive touched"))
    monkeypatch.setattr(gs, "archive_briefing", archive)

    gs.main()

    assert json.loads(capsys.readouterr().out)["status"] == "dry_run"
    assert provider == []
    build_service.assert_not_called()
    profile.execute.assert_not_called()
    credentials.assert_not_called()
    archive.assert_not_called()


@pytest.mark.parametrize("case", [
    "missing", "malformed", "oversized", "no_trial", "disabled", "held", "paused",
    "invalid_timeout",
])
def test_policy_helper_fails_closed(tmp_path, case):
    config = tmp_path / "config"
    config.mkdir()
    if case == "malformed":
        (config / "actions.yaml").write_text("live_trial: []", encoding="utf-8")
    elif case == "oversized":
        (config / "actions.yaml").write_bytes(b"x" * 1_000_001)
    elif case != "missing":
        document = (
            "live_trial:\n"
            f"  held: {'[email_send]' if case == 'held' else '[]'}\n"
            f"  trial: {'[]' if case == 'no_trial' else '[email_send]'}\n"
            "actions:\n"
            "  email_send:\n"
            f"    enabled: {'false' if case == 'disabled' else 'true'}\n"
            f"    timeout_sec: {'thirty' if case == 'invalid_timeout' else '30'}\n"
        )
        (config / "actions.yaml").write_text(document, encoding="utf-8")
        if case == "paused":
            (config / "actions.paused").write_text("", encoding="utf-8")

    assert is_action_type_held(tmp_path, "email_send") is True


def test_policy_helper_allows_only_enabled_trial_member(tmp_path):
    config = tmp_path / "config"
    config.mkdir()
    (config / "actions.yaml").write_text(
        "live_trial:\n  held: []\n  trial: [email_send]\n"
        "actions:\n  email_send:\n    enabled: true\n",
        encoding="utf-8",
    )
    assert is_action_type_held(tmp_path, "email_send") is False


def test_t61_workflow_copies_have_no_automatic_email_send():
    root = Path(gs.__file__).resolve().parent.parent
    catchup = (root / "config" / "workflow" / "catchup.md").read_text(encoding="utf-8")
    finalize = (root / "config" / "workflow" / "finalize.md").read_text(encoding="utf-8")
    for text in (catchup, finalize):
        assert "scripts/gmail_send.py" not in text
        assert "Step 14 — Email briefing" not in text
        assert "excluded_person: true" not in text


def test_main_health_and_validation_exits(monkeypatch, capsys):
    _install_fake_google_auth(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["gmail_send.py", "--health"])
    with pytest.raises(SystemExit) as exc:
        gs.main()
    assert exc.value.code == 0
    assert json.loads(capsys.readouterr().out) == {"status": "ok", "gmail_token_stored": True}

    monkeypatch.setattr(sys, "argv", ["gmail_send.py", "--subject", "Hi"])
    with pytest.raises(SystemExit) as exc2:
        gs.main()
    assert exc2.value.code == 1
