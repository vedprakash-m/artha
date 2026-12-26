import json
import sys
from datetime import datetime, timezone

import pytest

from connectors import outlookctl_mail as mail


@pytest.fixture(autouse=True)
def windows(monkeypatch):
    monkeypatch.setattr(mail.platform, "system", lambda: "Windows")


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    script = tmp_path / "fake.py"
    script.write_text(
        "import json, os, sys, time\n"
        "args = sys.argv[1:]\n"
        "if args[0] == 'list':\n"
        "    items = json.loads(os.environ.get('FAKE_OUTLOOK_ITEMS', '[]'))\n"
        "    if os.environ.get('FAKE_OUTLOOK_TIMEOUT'):\n"
        "        time.sleep(30)\n"
        "    print(json.dumps({'version': '1.0', 'folder': {'name': 'Inbox'}, 'items': items}, ensure_ascii=False))\n"
        "elif args[0] == 'get':\n"
        "    detail = json.loads(os.environ.get('FAKE_OUTLOOK_GET', '{}'))\n"
        "    if not detail:\n"
        "        detail = next(item for item in json.loads(os.environ.get('FAKE_OUTLOOK_ITEMS', '[]')) "
        "if item['id'] == args[args.index('--id') + 1])\n"
        "    print(json.dumps(detail))\n"
        "else:\n"
        "    sys.exit(9)\n",
        encoding="utf-8",
    )
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_OUTLOOK_LOG", str(log))
    monkeypatch.setattr(mail, "_resolve_launcher", lambda configured=None: sys.executable)
    bounded = mail.run_bounded
    def native_shim(command, **kwargs):
        assert command[0] == sys.executable
        assert kwargs["env"]["PYTHONIOENCODING"] == "utf-8"
        assert kwargs["env"]["PYTHONUTF8"] == "1"
        with log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(command[1:]) + "\n")
        return bounded([command[0], "-B", str(script), *command[1:]], **kwargs)
    monkeypatch.setattr(mail, "run_bounded", native_shim)
    return log


def _item(index=1, received="2026-12-16T10:00:00Z", **extra):
    return {
        "id": {"entry_id": f"{index:04X}", "store_id": "ABCDEF"},
        "subject": "Synthetic subject", "from": {"name": "Sender", "email": "sender@example.com"},
        "received_at": received, "unread": True, "has_attachments": False, **extra,
    }


def _listing(items):
    return {"version": "1.0", "folder": {"name": "Inbox"}, "items": items}


def _calls(log):
    """Query calls only; the readiness probe has no --since."""
    lines = log.read_text().splitlines() if log.exists() else []
    return [call for call in map(json.loads, lines) if "--since" in call]


def test_list_only_filters_fields_and_marks_work(fake_cli, monkeypatch):
    monkeypatch.setenv("FAKE_OUTLOOK_ITEMS", json.dumps([_item()]))
    monkeypatch.setenv("FAKE_OUTLOOK_GET", json.dumps(_item(body="DO NOT KEEP", headers="private")))
    records = list(mail.fetch(since="2026-12-14T12:00:00Z", max_results=50, auth_context={},
                              now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc)))
    assert records == [{
        "id": "0001", "subject": "Synthetic subject", "from": "Sender <sender@example.com>",
        "received": "2026-12-16T10:00:00Z", "date_iso": "2026-12-16T10:00:00Z",
        "folder": "Inbox", "is_read": False,
        "ownership": "work", "source": "outlookctl_mail",
    }]
    calls = _calls(fake_cli)
    assert calls == [
        ["list", "--folder", "inbox", "--count", "50", "--since",
         "2026-12-14T12:00:00+00:00",
         "--output", "json"],
    ]


def test_since_preserves_explicit_offset(fake_cli, monkeypatch):
    monkeypatch.setenv("FAKE_OUTLOOK_ITEMS", "[]")
    list(mail.fetch(since="2026-12-15T04:00:00+09:00", auth_context={},
                    now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc)))
    assert _calls(fake_cli)[0][6] == "2026-12-15T04:00:00+09:00"


def test_child_utf8_environment_and_non_ascii_json(fake_cli, monkeypatch):
    subject = "Résumé 東京"
    monkeypatch.setenv("FAKE_OUTLOOK_ITEMS", json.dumps([_item(subject=subject)], ensure_ascii=False))
    records = list(mail.fetch(auth_context={}, now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc)))
    assert records[0]["subject"] == subject


def test_localized_folder_name_is_not_scope_authority(monkeypatch):
    payload = _listing([_item()])
    payload["folder"] = {"name": "Boîte de réception"}
    calls = []
    def run(command, *args, **kwargs):
        calls.append((command, args))
        return payload
    monkeypatch.setattr(mail, "_run_outlookctl", run)
    records = list(mail.fetch(auth_context={}, now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc)))
    assert records[0]["folder"] == "Boîte de réception"
    assert calls[0][1][:2] == ("--folder", "inbox")


def test_folder_identity_wins_and_missing_display_name_is_allowed(monkeypatch):
    payload = _listing([_item()])
    payload["folder"] = {"name": "Sent", "folder_id": 6}
    monkeypatch.setattr(mail, "_run_outlookctl", lambda *a, **k: payload)
    assert list(mail.fetch(auth_context={}, now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc)))[0]["folder"] == "Sent"
    payload.pop("folder")
    assert list(mail.fetch(auth_context={}, now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc)))[0]["folder"] == "Inbox"
    assert mail._folder_identity({"folder_id": "6"})
    assert not mail._folder_identity({"folder_id": []})


def test_naive_since_is_emitted_with_an_offset(monkeypatch):
    calls = []
    def run(command, *args, **kwargs):
        calls.append(args)
        return _listing([])
    monkeypatch.setattr(mail, "_run_outlookctl", run)
    list(mail.fetch(since="2026-12-15T04:00:00", auth_context={},
                    now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc)))
    emitted = calls[-1][calls[-1].index("--since") + 1]
    assert datetime.fromisoformat(emitted).utcoffset() is not None


def test_empty_sender_fields_are_valid_but_missing_fields_are_not():
    assert mail._list_item({**_item(), "from": {"name": "", "email": ""}})
    assert mail._record({**_item(), "from": {"name": "", "email": ""}}, {})["from"] == ""
    with pytest.raises(RuntimeError, match="invalid sender"):
        mail._list_item({**_item(), "from": {"name": ""}})
    with pytest.raises(RuntimeError, match="invalid sender"):
        mail._list_item({**_item(), "from": {"name": "", "email": None}})


def test_native_list_shape_long_exchange_ids_and_naive_timestamp(fake_cli, monkeypatch):
    entry = "A1" * 400
    store = "BC" * 400
    item = _item(received="2026-12-16T10:00:00", id={"entry_id": entry, "store_id": store},
                 body_snippet="DO NOT KEEP", to=["private@example.com"])
    monkeypatch.setenv("FAKE_OUTLOOK_ITEMS", json.dumps([item]))
    now = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)
    records = list(mail.fetch(since="2026-12-14T12:00:00Z", auth_context={}, now=now))
    assert len(records) == 1 and records[0]["id"] == entry
    assert records[0]["date_iso"] == datetime(2026, 12, 16, 10).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    assert "store_id" not in records[0] and "body_snippet" not in records[0]
    assert len(_calls(fake_cli)) == 1 and _calls(fake_cli)[0][0] == "list"


@pytest.mark.parametrize(("payload", "reason"), [
    ({"folder": {"name": "Inbox", "folder_id": 5}, "items": []}, "Inbox only"),
    ({"folder": {"name": "Inbox"}, "items": [None]}, "message objects"),
    ({"folder": {"name": "Inbox"}, "items": [{"id": {"entry_id": "A1"}}]}, "missing store ID"),
])
def test_native_list_structure_is_strict(monkeypatch, payload, reason):
    monkeypatch.setattr(mail, "_run_outlookctl", lambda *a, **k: payload)
    with pytest.raises(RuntimeError, match=reason):
        list(mail.fetch(auth_context={}))


@pytest.mark.parametrize(("change", "reason"), [
    ({"id": "A1"}, "missing message ID"),
    ({"id": {"entry_id": "", "store_id": "A1"}}, "missing message ID"),
    ({"id": {"entry_id": "not-hex", "store_id": "A1"}}, "invalid message ID"),
    ({"subject": None}, "invalid subject"),
    ({"from": {"name": 1, "email": ""}}, "invalid sender"),
    ({"unread": "yes"}, "invalid unread status"),
    ({"received_at": "invalid"}, "invalid received timestamp"),
])
def test_native_list_fields_are_validated(change, reason):
    with pytest.raises(RuntimeError, match=reason):
        mail._list_item({**_item(), **change})


@pytest.mark.parametrize("command", ["draft", "send", "move", "delete", "mark-read", "search", "calendar"])
def test_disallowed_commands_refused_before_launch(fake_cli, command):
    with pytest.raises(ValueError, match="outlookctl_mail: subcommand refused"):
        mail._run_outlookctl(command)
    assert not fake_cli.exists()


def test_window_cap_dedup_and_inbox_are_enforced(fake_cli, monkeypatch):
    monkeypatch.setenv("FAKE_OUTLOOK_ITEMS", json.dumps([
        _item(1), _item(1), _item(2, "2026-12-13T11:00:00Z"),
        *[_item(i) for i in range(4, 60)],
    ]))
    now = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
    records = list(mail.fetch(since="2026-11-01T00:00:00Z", max_results=100, auth_context={},
                              now=now, timeout=120))
    assert len(records) == 50
    assert len(_calls(fake_cli)) == 1
    assert _calls(fake_cli)[0][6] == "2026-12-14T12:00:00+00:00"
    assert _calls(fake_cli)[0][4] == "50"
    assert all(r["ownership"] == "work" for r in records)


def test_missing_ids_and_invalid_output_are_named(fake_cli, monkeypatch):
    monkeypatch.setenv("FAKE_OUTLOOK_ITEMS", json.dumps([_item(id={"entry_id": "0001", "store_id": ""})]))
    with pytest.raises(RuntimeError, match="missing store ID"):
        list(mail.fetch(since="2026-12-14T00:00:00Z", auth_context={},
                        now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc)))
    assert len(_calls(fake_cli)) == 1
    monkeypatch.setattr(mail, "run_bounded", lambda *a, **k: type("R", (), {
        "stdout": b"not json", "stderr": b"", "stdout_truncated": False,
        "stderr_truncated": False, "returncode": 0,
    })())
    with pytest.raises(RuntimeError, match="invalid JSON"):
        list(mail.fetch(auth_context={}))


def test_timeout_is_named_and_deadline_shared(fake_cli, monkeypatch):
    monkeypatch.setenv("FAKE_OUTLOOK_ITEMS", json.dumps([_item()]))
    monkeypatch.setenv("FAKE_OUTLOOK_TIMEOUT", "1")
    with pytest.raises(RuntimeError, match="outlookctl_mail: timeout"):
        list(mail.fetch(auth_context={}, timeout=4))
    assert _calls(fake_cli) == []  # the readiness probe used the whole deadline


def test_empty_list(fake_cli):
    assert list(mail.fetch(auth_context={})) == []
    assert len(_calls(fake_cli)) == 1
    assert mail.health_check({}) is True


def _fake_doctor(tmp_path, monkeypatch, body):
    from lib import outlook_probe as probe
    script = tmp_path / "fake_doctor.py"
    script.write_text(f"import sys, time\n{body}\n", encoding="utf-8")
    calls = []
    bounded = probe.run_bounded

    def run(command, **kwargs):
        calls.append(command[1:])
        return bounded([sys.executable, "-B", str(script), *command[1:]], **kwargs)

    monkeypatch.setattr(probe.shutil, "which", lambda name: "outlookctl")
    monkeypatch.setattr(probe, "run_bounded", run)
    return probe, calls


def _process(pid=4321, responding=False, command='"C:\\Office\\OUTLOOK.EXE" -Embedding'):
    return {"pid": pid, "responding": responding, "command": command}


@pytest.mark.parametrize(("processes", "named"), [
    ([_process()], True),
    ([_process(responding=True)], False),
    ([_process(command='"C:\\Office\\OUTLOOK.EXE"')], False),
    (None, False),
])
def test_outlook_probe_timeout_names_only_a_hung_automation_process(tmp_path, monkeypatch, processes, named):
    probe, calls = _fake_doctor(tmp_path, monkeypatch, "time.sleep(30)")
    monkeypatch.setattr(probe, "_outlook_processes", lambda: processes)
    fix = probe.hung_outlook(timeout=1)
    assert calls == [["doctor"]]
    assert ("process 4321" in fix) is named and "refresh again" in fix


@pytest.mark.parametrize("body", ["print('{}')", "sys.exit(1)"])
def test_outlook_probe_that_answers_does_not_skip(tmp_path, monkeypatch, body):
    probe, calls = _fake_doctor(tmp_path, monkeypatch, body)
    monkeypatch.setattr(probe, "_outlook_processes", lambda: [_process()])
    assert probe.hung_outlook() is None and calls == [["doctor"]]


def test_closed_outlook_is_not_probed_so_a_cold_start_keeps_its_wait(tmp_path, monkeypatch):
    probe, calls = _fake_doctor(tmp_path, monkeypatch, "time.sleep(30)")
    monkeypatch.setattr(probe, "_outlook_processes", lambda: [])
    assert probe.hung_outlook(timeout=1) is None and calls == []


def test_outlook_start_wait_is_separate_from_the_query_limit(monkeypatch):
    calls = []
    monkeypatch.setattr(mail, "_run_outlookctl", lambda *a, **k: calls.append((a, k["timeout"])) or _listing([]))
    list(mail.fetch(auth_context={}, timeout=110))
    assert calls[0] == (("list", "--folder", "inbox", "--count", "1"), mail._READY_TIMEOUT)
    assert "--since" in calls[1][0] and calls[1][1] == mail._QUERY_TIMEOUT


def test_outlook_not_ready_is_named_and_query_not_started(monkeypatch):
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("outlookctl_mail: timeout")

    monkeypatch.setattr(mail, "_run_outlookctl", run)
    with pytest.raises(RuntimeError, match="outlookctl_mail: timeout waiting for Outlook to be ready"):
        list(mail.fetch(auth_context={}))
    assert len(calls) == 1


def test_pipeline_mail_is_retried_once(monkeypatch):
    import pipeline
    binding = {"name": "outlookctl_mail", "ownership": "work", "operation": "fetch",
               "run_on": "windows", "fetch": {"handler": "connectors.outlookctl_mail"},
               "retry": {"max_attempts": 3, "base_delay_seconds": 0}}
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda cfg, name: binding)
    monkeypatch.setattr(pipeline, "_load_handler", lambda name: mail)
    calls = []

    def fetch(**kwargs):
        calls.append(1)
        raise RuntimeError("synthetic transient")

    monkeypatch.setattr(mail, "fetch", fetch)
    _, _, error = pipeline.fetch_work_single("outlookctl_mail", {"connectors": [binding]}, auth_ctx={},
                                             deadline=mail.time.monotonic() + 60)
    assert error and len(calls) == 2


def test_unsupported_platform_never_launches(monkeypatch):
    monkeypatch.setattr(mail.platform, "system", lambda: "Linux")
    monkeypatch.setattr(mail, "_resolve_launcher", lambda configured=None: pytest.fail("launcher resolved"))
    assert list(mail.fetch(auth_context={})) == []
    assert mail.health_check({}) is True


def test_missing_executable_and_invalid_response(monkeypatch):
    monkeypatch.setattr(mail.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="native .exe launcher not found"):
        mail._run_outlookctl("list")
    monkeypatch.setattr(mail, "_resolve_launcher", lambda configured=None: sys.executable)
    for code, stdout, truncated, reason in [
        (2, b"{}", False, "returned 2"), (0, b"{}", True, "output exceeded"),
        (0, b"[]", False, "expected a JSON object"),
    ]:
        monkeypatch.setattr(mail, "run_bounded", lambda *a, **k: type("R", (), {
            "stdout": stdout, "stderr": b"", "stdout_truncated": truncated,
            "stderr_truncated": False, "returncode": code,
        })())
        with pytest.raises(RuntimeError, match=reason):
            mail._run_outlookctl("list")


def test_parameter_and_record_boundaries(monkeypatch):
    for kwargs, reason in [
        ({"ownership": "personal"}, "Work ownership"),
        ({"surface": "personal"}, "Work ownership"),
        ({"folder": "Sent"}, "Inbox only"),
        ({"max_results": -1}, "max_results"),
        ({"since": "invalid"}, "invalid since"),
        ({"timeout": 0}, "timeout must be positive"),
    ]:
        with pytest.raises(ValueError, match=reason):
            list(mail.fetch(auth_context={}, **kwargs))
    assert list(mail.fetch(auth_context={}, max_results=0)) == []
    assert mail._date("not a date") is None
    assert mail._sender({"name": "Synthetic", "address": "sender@example.com"}) == (
        "Synthetic <sender@example.com>"
    )
    assert mail._sender({"name": "Synthetic"}) == "Synthetic"
    assert mail._sender(None) == ""
    item = _item(unread=True)
    assert mail._record(item, {})["is_read"] is False
    assert mail._record(_item(unread=False), {})["is_read"] is True
    monkeypatch.setattr(mail, "_run_outlookctl", lambda *a, **k: _listing([]))
    assert list(mail.fetch(auth_context={}, since="2026-12-15T00:00:00Z",
                           now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc))) == []
    monkeypatch.setattr(mail, "_run_outlookctl", lambda *a, **k: _listing([None]))
    with pytest.raises(RuntimeError, match="list response must contain message objects"):
        list(mail.fetch(auth_context={}))


def test_detail_response_validation_and_window(monkeypatch):
    item = _item()
    for detail, reason in [
        ({}, "empty get response"), ({"item": []}, "message object"),
        ({"item": {}}, "empty get response"),
        ({"item": {"subject": "Synthetic"}}, "missing message ID"),
    ]:
        with pytest.raises(RuntimeError, match=reason):
            mail._validate_message(detail, "0001")
    monkeypatch.setattr(mail, "_run_outlookctl", lambda *a, **k: _listing([
        _item(folder={"name": "Sent", "folder_id": 5}),
    ]))
    with pytest.raises(RuntimeError, match="Inbox only"):
        list(mail.fetch(auth_context={}, now=datetime(2026, 12, 16, 12, tzinfo=timezone.utc)))
    with pytest.raises(RuntimeError, match="message ID mismatch"):
        mail._validate_message(item, "0002")
    with pytest.raises(RuntimeError, match="invalid received timestamp"):
        mail._validate_message({**item, "received_at": "invalid"}, "0001")


@pytest.mark.parametrize(("value", "reason"), [
    ("bad value", "invalid message ID"), ("../../bad", "invalid message ID"),
    ("bad+value", "invalid message ID"), ("a" * 2049, "invalid message ID"),
])
def test_ids_refused_before_launch(monkeypatch, value, reason):
    monkeypatch.setattr(mail, "run_bounded", lambda *a, **k: pytest.fail("launched"))
    with pytest.raises(ValueError, match=reason):
        mail._run_outlookctl("get", "--id", value, "--store", "A1")
    with pytest.raises(ValueError, match="invalid store ID"):
        mail._run_outlookctl("get", "--id", "A1", "--store", value)


def test_launcher_requires_absolute_native_exe(tmp_path, monkeypatch):
    for name in ("outlookctl.cmd", "outlookctl.bat"):
        path = tmp_path / name
        path.touch()
        monkeypatch.setattr(mail.shutil, "which", lambda name: str(path))
        with pytest.raises(RuntimeError, match="native .exe launcher required"):
            mail._resolve_launcher()
    monkeypatch.setattr(mail.shutil, "which", lambda name: "outlookctl.exe")
    with pytest.raises(RuntimeError, match="absolute path required"):
        mail._resolve_launcher()
    native = tmp_path / "outlookctl.exe"
    native.touch()
    monkeypatch.setattr(mail.shutil, "which", lambda name: str(native))
    assert mail._resolve_launcher() == str(native)
    native.unlink()
    with pytest.raises(RuntimeError, match="native .exe launcher not found"):
        mail._resolve_launcher()


def test_utf8_decode_failure_is_named(monkeypatch):
    monkeypatch.setattr(mail, "_resolve_launcher", lambda configured=None: sys.executable)
    monkeypatch.setattr(mail, "run_bounded", lambda *a, **k: type("R", (), {
        "stdout": b"\xff", "stderr": b"", "stdout_truncated": False,
        "stderr_truncated": False, "returncode": 0,
    })())
    with pytest.raises(RuntimeError, match="invalid UTF-8"):
        mail._run_outlookctl("list")


def test_get_argument_shape_and_message_validation(monkeypatch):
    with pytest.raises(ValueError, match="get requires --id and --store"):
        mail._run_outlookctl("get", "--id", "A1")
    with pytest.raises(ValueError, match="missing message ID"):
        mail._run_outlookctl("get", "--id", "", "--store", "A1")
    with pytest.raises(RuntimeError, match="invalid message ID"):
        mail._validate_message({**_item(), "id": {"entry_id": "bad value"}}, "A1")
    monkeypatch.setattr(mail, "_resolve_launcher", lambda configured=None: (_ for _ in ()).throw(
        RuntimeError("synthetic missing")))
    assert mail.health_check({}) is False


def test_pipeline_registration_is_work_only():
    import pipeline
    from lib.capability_scope import connector_surface
    assert "connectors.outlookctl_mail" in pipeline._ALLOWED_MODULES
    assert connector_surface({"ownership": "personal"}, name="outlookctl_mail") == "work"


def test_pipeline_dispatch_requires_work_surface(monkeypatch):
    import pipeline
    binding = {"name": "outlookctl_mail", "ownership": "work", "operation": "fetch",
               "run_on": "windows", "enabled": True,
               "fetch": {"handler": "scripts/connectors/outlookctl_mail.py"}}
    cfg = {"connectors": [binding]}
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda cfg, name: binding)
    monkeypatch.setattr(pipeline, "_load_handler", lambda name: object())
    monkeypatch.setattr(pipeline, "_fetch_one", lambda *a, **k: ("outlookctl_mail", ["{}"], 0, None))
    assert pipeline.fetch_work_single("outlookctl_mail", cfg, auth_ctx={})[2] is None
    assert pipeline.fetch_single("outlookctl_mail", cfg, auth_ctx={})[2] == "work_isolated"
    assert pipeline.fetch_single("outlookctl_mail", cfg, auth_ctx={}, surface="work")[2] == (
        "personal_surface_required"
    )


def test_real_pipeline_validator_accepts_utc_date_and_empty_subject(monkeypatch):
    import pipeline
    from schemas.connector_record import validate_record
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = cls(2026, 12, 17, 12, tzinfo=timezone.utc)
            return fixed if tz is not None else fixed.replace(tzinfo=None)

    binding = {"name": "outlookctl_mail", "ownership": "work", "operation": "fetch",
               "run_on": "windows", "enabled": True,
               "fetch": {"handler": "scripts/connectors/outlookctl_mail.py"}}
    cfg = {"connectors": [binding]}
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda cfg, name: binding)
    monkeypatch.setattr(mail, "datetime", Clock)
    monkeypatch.setattr(pipeline, "datetime", Clock)
    item = _item(received="2026-12-16T12:00:00+02:00", subject="")
    monkeypatch.setattr(mail, "_run_outlookctl", lambda *a, **k: _listing([item]))
    lines, _, error = pipeline.fetch_work_single("outlookctl_mail", cfg, auth_ctx={})
    assert error is None
    record = json.loads(lines[0])
    assert record["subject"] == ""
    assert record["date_iso"] == "2026-12-16T10:00:00Z"
    assert validate_record(record).date_iso == record["date_iso"]


@pytest.mark.parametrize(("fields", "reason"), [
    ({"ownership": "personal"}, "ownership"),
    ({"operation": "other"}, "operation"),
    ({"run_on": "linux"}, "run_on"),
    ({"ownership": None}, "ownership"),
    ({"operation": None}, "operation"),
    ({"run_on": None}, "run_on"),
])
def test_generic_dispatch_refuses_inexact_mail_binding(monkeypatch, fields, reason):
    import pipeline
    binding = {"name": "outlookctl_mail", "ownership": "work", "operation": "fetch",
               "run_on": "windows", "fetch": {"handler": "connectors.outlookctl_mail"}, **fields}
    cfg = {"connectors": [binding]}
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda cfg, name: binding)
    monkeypatch.setattr(pipeline, "_load_handler", lambda name: pytest.fail("handler loaded"))
    lines, _, error = pipeline.fetch_work_single("outlookctl_mail", cfg, auth_ctx={})
    assert lines == [] and error and "outlookctl_mail" in error and reason in error


def test_pipeline_mail_deadline_is_shared_with_retries(monkeypatch):
    import pipeline
    binding = {"name": "outlookctl_mail", "ownership": "work", "operation": "fetch",
               "run_on": "windows", "enabled": True,
               "fetch": {"handler": "connectors.outlookctl_mail"},
               "retry": {"max_attempts": 1, "base_delay_seconds": 0}}
    cfg = {"connectors": [binding]}
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda cfg, name: binding)
    monkeypatch.setattr(pipeline, "_load_handler", lambda name: mail)
    seen = []
    def fetch(**kwargs):
        seen.append(kwargs["deadline"])
        if len(seen) == 1:
            raise RuntimeError("synthetic transient")
        return []
    monkeypatch.setattr(mail, "fetch", fetch)
    deadline = mail.time.monotonic() + 20
    assert pipeline.fetch_work_single("outlookctl_mail", cfg, auth_ctx={},
                                      deadline=deadline)[2] is None
    assert seen == [deadline, deadline]


def test_pipeline_mail_deadline_stops_retry(monkeypatch):
    import time
    import pipeline
    binding = {"name": "outlookctl_mail", "ownership": "work", "operation": "fetch",
               "run_on": "windows", "fetch": {"handler": "connectors.outlookctl_mail"},
               "retry": {"max_attempts": 2, "base_delay_seconds": 0}}
    cfg = {"connectors": [binding]}
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda cfg, name: binding)
    monkeypatch.setattr(pipeline, "_load_handler", lambda name: mail)
    calls = []
    def fetch(**kwargs):
        calls.append(kwargs["deadline"])
        time.sleep(0.08)
        raise RuntimeError("synthetic transient")
    monkeypatch.setattr(mail, "fetch", fetch)
    deadline = time.monotonic() + 0.05
    _, _, error = pipeline.fetch_work_single("outlookctl_mail", cfg, auth_ctx={},
                                              deadline=deadline)
    assert len(calls) == 1 and "shared collection deadline exhausted" in error


def test_generic_dispatch_refuses_missing_mail_binding(monkeypatch):
    import pipeline
    monkeypatch.setattr(pipeline, "_load_handler", lambda name: pytest.fail("handler loaded"))
    lines, _, error = pipeline.fetch_work_single("outlookctl_mail", {"connectors": {}}, auth_ctx={})
    assert lines == [] and "outlookctl_mail: binding missing" in error


def test_generic_dispatch_refuses_held_mail_binding(monkeypatch):
    import pipeline
    binding = {"name": "outlookctl_mail", "ownership": "work", "operation": "fetch",
               "run_on": "windows", "held": True, "hold_reason": "synthetic hold",
               "fetch": {"handler": "connectors.outlookctl_mail"}}
    cfg = {"connectors": [binding]}
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda cfg, name: binding)
    monkeypatch.setattr(pipeline, "_load_handler", lambda name: pytest.fail("handler loaded"))
    lines, _, error = pipeline.fetch_work_single("outlookctl_mail", cfg, auth_ctx={})
    assert lines == [] and "held" in error and "synthetic hold" in error


def test_mail_binding_and_expired_deadline_edges(monkeypatch):
    import pipeline
    assert "binding missing" in pipeline.outlookctl_mail_binding_reason(None, "Windows")
    assert "unauthorized handler" in pipeline.outlookctl_mail_binding_reason(
        {"ownership": "work", "operation": "fetch", "run_on": "windows",
         "fetch": {"handler": "connectors.other"}}, "Windows")
    with pytest.raises(RuntimeError, match="timeout"):
        list(mail.fetch(auth_context={}, deadline=0))
    item = _item(received=None)
    monkeypatch.setattr(mail, "_run_outlookctl", lambda *a, **k: _listing([item]))
    with pytest.raises(RuntimeError, match="missing received"):
        list(mail.fetch(auth_context={}))


def test_pipeline_mail_revalidates_binding_and_default_handler(monkeypatch):
    import pipeline
    binding = {"name": "outlookctl_mail", "ownership": "work", "operation": "fetch",
               "run_on": "windows"}
    cfg = {"connectors": [binding]}
    monkeypatch.setattr(pipeline.platform, "system", lambda: "Windows")
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda cfg, name: None)
    assert "binding missing" in pipeline.fetch_work_single("outlookctl_mail", cfg, auth_ctx={})[2]
    monkeypatch.setattr(pipeline, "_current_connector_binding", lambda cfg, name: binding)
    monkeypatch.setattr(pipeline, "_load_handler", lambda name: object())
    monkeypatch.setattr(pipeline, "_fetch_one", lambda *a, **k: ("outlookctl_mail", [], 0, None))
    assert pipeline.fetch_work_single("outlookctl_mail", cfg, auth_ctx={})[2] is None
    hosts = iter(["Windows", "Linux"])
    monkeypatch.setattr(pipeline.platform, "system", lambda: next(hosts))
    monkeypatch.setattr(pipeline, "load_auth_context", lambda cfg: pytest.fail("auth loaded"))
    assert "unsupported host" in pipeline.fetch_work_single("outlookctl_mail", cfg)[2]
    hosts = iter(["Windows", "Linux"])
    monkeypatch.setattr(pipeline.platform, "system", lambda: next(hosts))
    def binding_check(*args, **kwargs):
        kwargs["binding_check"]()
        return ("outlookctl_mail", [], 0, None)
    monkeypatch.setattr(pipeline, "_fetch_one", binding_check)
    assert "unsupported host" in pipeline.fetch_work_single("outlookctl_mail", cfg, auth_ctx={})[2]
