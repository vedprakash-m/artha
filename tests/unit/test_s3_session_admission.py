from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

import handoff
import session_stop


NOW = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)


def _fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    monkeypatch.setattr(handoff, "host_id", lambda: "synthetic-host-a")
    state = tmp_path / "state"
    state.mkdir()
    target = state / "goals.md"
    target.write_bytes(b"synthetic\n")
    return target


def _seal(tmp_path, target):
    result = handoff.seal(tmp_path, targets=[target], owner_confirmed_sync=True,
                           now=NOW, hostname="synthetic-host-a")
    assert handoff.verify(tmp_path, targets=[target], now=NOW, hostname="synthetic-host-a").status == "verified"
    return result


def test_t28_passive_stop_never_consumes_or_logs_a_writable_admission(tmp_path, monkeypatch):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    admitted = _seal(tmp_path, target)
    assert session_mode.record("session-a", "writable", admitted.manifest_revision)
    path = session_mode._record_path("session-a", create=False)
    before = path.read_bytes()
    manifest = (tmp_path / "state" / ".handoff.json").read_bytes()
    monkeypatch.setenv("ARTHA_HOOK_SESSION_ID", "session-a")
    monkeypatch.setenv("ARTHA_PREFLIGHT_READ_ONLY", "1")
    monkeypatch.setattr(session_stop, "ROOT", tmp_path)

    assert session_stop.main(["--passive"]) == 0
    assert path.read_bytes() == before
    assert (tmp_path / "state" / ".handoff.json").read_bytes() == manifest
    assert not (tmp_path / "local" / "stop-hook-failures.log").exists()


def test_t28_replacement_same_manifest_is_not_consumed_by_stale_stop(tmp_path, monkeypatch):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    admitted = _seal(tmp_path, target)
    assert session_mode.record("session-a", "writable", admitted.manifest_revision)
    old = session_mode.writable_admission("session-a")
    assert old is not None
    assert session_mode.record("session-a", "writable", admitted.manifest_revision)
    replacement = session_mode.writable_admission("session-a")
    assert replacement is not None and replacement.generation != old.generation
    path = session_mode._record_path("session-a", create=False)
    before = path.read_bytes()
    manifest = (tmp_path / "state" / ".handoff.json").read_bytes()

    result = handoff.auto_seal(
        tmp_path, targets=[target], now=NOW, hostname="synthetic-host-a",
        expected_manifest_revision=admitted.manifest_revision,
        consume_session_id="session-a", expected_session_generation=old.generation,
    )

    assert result.status == "refused"
    assert path.read_bytes() == before
    assert (tmp_path / "state" / ".handoff.json").read_bytes() == manifest
    assert session_mode.writable_admission("session-a") == replacement


def test_t28_stop_pins_admission_before_manifest_fence(tmp_path, monkeypatch):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    admitted = _seal(tmp_path, target)
    assert session_mode.record("session-a", "writable", admitted.manifest_revision)
    original = session_mode.writable_admission("session-a")
    assert original is not None
    monkeypatch.setenv("ARTHA_HOOK_SESSION_ID", "session-a")
    monkeypatch.setattr(session_stop, "ROOT", tmp_path)
    real_auto_seal = handoff.auto_seal

    def replace_before_seal(*args, **kwargs):
        assert kwargs["expected_session_generation"] == original.generation
        assert session_mode.record("session-a", "writable", admitted.manifest_revision)
        return real_auto_seal(*args, **kwargs)

    monkeypatch.setattr(handoff, "auto_seal", replace_before_seal)
    assert session_stop.main([]) == 0
    latest = session_mode.writable_admission("session-a")
    assert latest is not None and latest.generation != original.generation


@pytest.mark.parametrize("manifest_bytes", [b"{invalid", b"{}"])
def test_t28_expected_revision_refuses_before_malformed_takeover(
    tmp_path, monkeypatch, manifest_bytes,
):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    admitted = _seal(tmp_path, target)
    assert session_mode.record("session-a", "writable", admitted.manifest_revision)
    manifest = tmp_path / "state" / ".handoff.json"
    manifest.write_bytes(manifest_bytes)
    before = session_mode._record_path("session-a", create=False).read_bytes()

    result = handoff.auto_seal(
        tmp_path, targets=[target], now=NOW, hostname="synthetic-host-a",
        expected_manifest_revision=admitted.manifest_revision,
    )

    assert result.status == "refused"
    assert manifest.read_bytes() == manifest_bytes
    assert session_mode._record_path("session-a", create=False).read_bytes() == before


def test_t28_exact_admission_is_single_use_and_foreign_is_not(tmp_path, monkeypatch):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    admitted = _seal(tmp_path, target)
    assert session_mode.record("session-a", "writable", admitted.manifest_revision)
    assert session_mode.record("session-b", "writable", admitted.manifest_revision)
    snapshot = session_mode.writable_admission("session-a")
    assert snapshot is not None
    foreign = session_mode._record_path("session-b", create=False).read_bytes()

    assert handoff.auto_seal(
        tmp_path, targets=[target], now=NOW, hostname="synthetic-host-a",
        expected_manifest_revision=admitted.manifest_revision,
        consume_session_id="session-a", expected_session_generation=snapshot.generation,
    ).status == "skipped"
    assert session_mode.writable_admission("session-a") is None
    assert session_mode._record_path("session-b", create=False).read_bytes() == foreign
    assert handoff.auto_seal(
        tmp_path, targets=[target], now=NOW, hostname="synthetic-host-a",
        expected_manifest_revision=admitted.manifest_revision,
        consume_session_id="session-a", expected_session_generation=snapshot.generation,
    ).status == "refused"


def test_t28_missing_or_expired_admission_cannot_admit(tmp_path, monkeypatch):
    from lib import session_mode

    _fixture(tmp_path, monkeypatch)
    assert session_mode.writable_admission("missing") is None
    assert not session_mode.record("bad", "writable", "")
    assert session_mode.record("session-a", "writable", "revision")
    path = session_mode._record_path("session-a", create=False)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["recorded_at"] = (NOW - timedelta(seconds=901)).isoformat()
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert session_mode.writable_admission("session-a", now=NOW) is None


def test_t28_passive_preflight_never_writes_session_records(tmp_path, monkeypatch, capsys):
    import preflight

    _fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(preflight, "ARTHA_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(sys, "argv", [
        "preflight.py", "--read-only", "--session-id", "session-a", "--json",
    ])
    with pytest.raises(SystemExit) as exc:
        preflight.main()
    assert exc.value.code == 3
    assert json.loads(capsys.readouterr().out)["write_authorized"] is False
    assert not (tmp_path / "local" / "session-modes").exists()


def test_t28_admission_requires_verified_handoff(tmp_path, monkeypatch):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    assert not session_mode.admit_verified("session-a", tmp_path, write_authorized=True)
    assert not (tmp_path / "local" / "session-modes").exists()
    admitted = _seal(tmp_path, target)
    assert not session_mode.admit_verified("session-a", tmp_path, write_authorized=False)
    assert session_mode.admit_verified("session-a", tmp_path, write_authorized=True)
    assert session_mode.writable_admission("session-a").manifest_revision == admitted.manifest_revision


def test_t28_failed_preflight_cannot_issue_writable_admission(tmp_path, monkeypatch):
    import preflight
    from lib import session_mode

    _fixture(tmp_path, monkeypatch)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "user_profile.yaml").write_text("schema_version: 1\n")
    monkeypatch.setattr(preflight, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", [
        "preflight.py", "--handoff-check", "--session-id", "session-a", "--quiet",
    ])
    with pytest.raises(SystemExit) as exc:
        preflight.main()
    assert exc.value.code == 1
    assert session_mode.writable_admission("session-a") is None


def test_t28_invalid_records_and_missing_local_root_fail_closed(tmp_path, monkeypatch):
    from lib import session_mode

    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "missing"))
    assert session_mode.writable_admission(None) is None
    assert session_mode.consume_writable_revision(None) is None
    assert session_mode.consume_writable_revision("session-a", expected_generation="old") is None
    assert session_mode.writable_revision("session-a") is None
    assert not session_mode.record("", "writable", "revision")
    assert not session_mode.record("session-a", "unknown")
    _fixture(tmp_path, monkeypatch)
    assert session_mode.record("session-a", "read-only")
    assert session_mode.writable_admission("session-a") is None
    assert session_mode.record("session-a", "writable", "revision")
    assert session_mode.writable_revision("session-a") == "revision"
    path = session_mode._record_path("session-a", create=False)
    path.write_text("{invalid", encoding="utf-8")
    assert session_mode.writable_admission("session-a") is None


def test_t28_record_refuses_real_unusable_destination(tmp_path, monkeypatch):
    from lib import session_mode

    local = tmp_path / "local"
    local.mkdir()
    (local / "session-modes").write_bytes(b"not a directory")
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))
    assert not session_mode.record("session-a", "writable", "revision")


def test_t28_bound_stop_without_admission_or_matching_manifest_does_not_seal(tmp_path, monkeypatch):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    admitted = _seal(tmp_path, target)
    monkeypatch.setattr(session_stop, "ROOT", tmp_path)
    monkeypatch.setenv("ARTHA_HOOK_SESSION_ID", "session-a")
    assert session_stop.main([]) == 0
    assert session_mode.record("session-a", "writable", admitted.manifest_revision)
    manifest = tmp_path / "state" / ".handoff.json"
    manifest.write_bytes(b"{invalid")
    assert session_stop.main([]) == 0
    assert manifest.read_bytes() == b"{invalid"
    assert session_mode.writable_revision("session-a") == admitted.manifest_revision


def test_t28_handoff_refuses_missing_expected_revision_and_manifest(tmp_path, monkeypatch):
    target = _fixture(tmp_path, monkeypatch)
    assert handoff.auto_seal(
        tmp_path, targets=[target], now=NOW, hostname="synthetic-host-a",
        consume_session_id="session-a",
    ).status == "refused"
    assert handoff.auto_seal(
        tmp_path, targets=[target], now=NOW, hostname="synthetic-host-a",
        expected_manifest_revision="missing",
    ).status == "refused"
    _seal(tmp_path, target)
    manifest = tmp_path / "state" / ".handoff.json"
    manifest.write_bytes(b"{invalid")
    assert handoff._auto_seal_fenced(
        tmp_path, targets=[target], now=NOW, hostname="synthetic-host-a",
        expected_manifest_revision="old",
    ).status == "refused"
    assert manifest.read_bytes() == b"{invalid"


def test_t28_direct_handoff_pins_current_admission_when_no_generation_was_supplied(tmp_path, monkeypatch):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    admitted = _seal(tmp_path, target)
    assert session_mode.record("session-a", "writable", admitted.manifest_revision)
    assert handoff.auto_seal(
        tmp_path, targets=[target], now=NOW, hostname="synthetic-host-a",
        consume_session_id="session-a",
    ).status == "skipped"
    assert session_mode.writable_admission("session-a") is None


def test_t28_wrong_expected_manifest_preserves_current_admission(tmp_path, monkeypatch):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    admitted = _seal(tmp_path, target)
    assert session_mode.record("session-a", "writable", admitted.manifest_revision)
    path = session_mode._record_path("session-a", create=False)
    before = path.read_bytes()
    assert handoff.auto_seal(
        tmp_path, targets=[target], now=NOW, hostname="synthetic-host-a",
        expected_manifest_revision="different", consume_session_id="session-a",
    ).status == "refused"
    assert path.read_bytes() == before


def test_t28_direct_consume_pins_under_its_own_lock(tmp_path, monkeypatch):
    from lib import session_mode

    _fixture(tmp_path, monkeypatch)
    assert session_mode.record("session-a", "writable", "revision")
    assert session_mode.consume_writable_revision("session-a") == "revision"
    assert session_mode.writable_admission("session-a") is None
    assert session_mode.consume_writable_revision("session-a") is None


def test_t28_missing_expected_manifest_revision_is_refused(tmp_path):
    assert handoff._admitted_manifest_mismatch(tmp_path, None)


def test_t28_stop_without_host_id_never_seals_and_reports_finalize_fallback(
    tmp_path, monkeypatch, capsys,
):
    target = _fixture(tmp_path, monkeypatch)
    monkeypatch.delenv("ARTHA_HOOK_SESSION_ID", raising=False)
    monkeypatch.setattr(session_stop, "ROOT", tmp_path)
    draft = tmp_path / "tmp" / "briefing_incoming_claude.md"
    draft.parent.mkdir()
    draft.write_bytes(b"unowned synthetic draft")

    assert session_stop.main([]) == 0

    assert target.read_bytes() == b"synthetic\n"
    assert not (tmp_path / "state" / ".handoff.json").exists()
    assert draft.read_bytes() == b"unowned synthetic draft"
    output = capsys.readouterr().err
    assert "Finalize" in output


def test_t28_cli_session_id_cannot_grant_writable_access(tmp_path, monkeypatch, capsys):
    import preflight
    from lib import session_mode

    _fixture(tmp_path, monkeypatch)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "user_profile.yaml").write_text("schema_version: 1\n")
    monkeypatch.delenv("ARTHA_HOOK_SESSION_ID", raising=False)
    monkeypatch.setattr(preflight, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", [
        "preflight.py", "--handoff-check", "--session-id", "cli-claim", "--quiet", "--json",
    ])
    with pytest.raises(SystemExit):
        preflight.main()
    assert json.loads(capsys.readouterr().out)["write_authorized"] is False
    assert session_mode.host_session_id() is None
    assert session_mode.writable_admission("cli-claim") is None
    assert not (tmp_path / "local" / "session-modes").exists()


def test_t28_host_session_id_is_authority_and_cli_only_matches(tmp_path, monkeypatch):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    admitted = _seal(tmp_path, target)
    monkeypatch.setenv("ARTHA_HOOK_SESSION_ID", "host-session")
    assert session_mode.host_session_id() == "host-session"
    assert session_mode.admit_verified(
        session_mode.host_session_id(), tmp_path, write_authorized=True,
    ) is True
    assert session_mode.writable_revision("host-session") == admitted.manifest_revision
    assert session_mode.writable_revision("cli-claim") is None


def test_t28_unowned_claude_draft_survives_stop_after_matching_handoff(
    tmp_path, monkeypatch, capsys,
):
    from lib import session_mode

    target = _fixture(tmp_path, monkeypatch)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "light_mode.yaml").write_text("state_files:\n  - state/goals.md\n")
    admitted = _seal(tmp_path, target)
    admitted = handoff.seal(tmp_path, targets=[target], owner_confirmed_sync=True,
                            now=datetime.now(timezone.utc), hostname="synthetic-host-a")
    assert handoff.verify(tmp_path, targets=[target], hostname="synthetic-host-a").status == "verified"
    draft = tmp_path / "tmp" / "briefing_incoming_claude.md"
    draft.parent.mkdir()
    draft.write_bytes(b"unowned synthetic draft\r\n")
    assert session_mode.record("host-session", "writable", admitted.manifest_revision)
    monkeypatch.setenv("ARTHA_HOOK_SESSION_ID", "host-session")
    monkeypatch.setattr(session_stop, "ROOT", tmp_path)

    assert session_stop.main([]) == 0

    assert draft.read_bytes() == b"unowned synthetic draft\r\n"
    assert not (tmp_path / "briefings").exists()








def test_t28_no_hook_id_preserves_base_writable_formula_and_cli_parity(tmp_path, monkeypatch):
    import preflight

    _fixture(tmp_path, monkeypatch)
    monkeypatch.delenv("ARTHA_HOOK_SESSION_ID", raising=False)
    assert preflight.writable_authorized(True, False, False, True) is True
    assert preflight.writable_authorized(False, False, False, True) is False
    assert preflight.writable_authorized(True, True, False, True) is False
    assert preflight.writable_authorized(True, False, True, True) is False
    assert preflight.writable_authorized(True, False, False, False) is False


def test_t28_no_hook_stop_does_not_read_regular_unowned_draft(tmp_path, monkeypatch):
    _fixture(tmp_path, monkeypatch)
    monkeypatch.delenv("ARTHA_HOOK_SESSION_ID", raising=False)
    monkeypatch.setattr(session_stop, "ROOT", tmp_path)
    draft = tmp_path / "tmp" / "briefing_incoming_claude.md"
    draft.parent.mkdir()
    draft.write_bytes(b"unowned synthetic draft")
    opened = []
    active = True

    def audit(event, args):
        if active and event == "open" and args and "briefing_incoming_claude.md" in str(args[0]):
            opened.append(args[0])

    sys.addaudithook(audit)
    assert session_stop.main([]) == 0
    active = False
    assert opened == []
    assert draft.read_bytes() == b"unowned synthetic draft"


def test_t28_no_hook_stop_rejects_reparse_before_draft_read(tmp_path, monkeypatch):
    _fixture(tmp_path, monkeypatch)
    monkeypatch.delenv("ARTHA_HOOK_SESSION_ID", raising=False)
    monkeypatch.setattr(session_stop, "ROOT", tmp_path)
    target = tmp_path / "target"
    target.mkdir()
    draft_target = target / "briefing_incoming_claude.md"
    draft_target.write_bytes(b"linked synthetic draft")
    link = tmp_path / "tmp"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    opened = []
    active = True

    def audit(event, args):
        if active and event == "open" and args and "briefing_incoming_claude.md" in str(args[0]):
            opened.append(args[0])

    sys.addaudithook(audit)
    assert session_stop.main([]) == 0
    assert session_stop.check(tmp_path, local=tmp_path / "local") == []
    active = False
    assert opened == []
    assert draft_target.read_bytes() == b"linked synthetic draft"
