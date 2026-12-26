"""A requested Catch-up is not answered from an old refusal."""
import io
import json

import pytest

import prompt_hook


def _answer(monkeypatch, capsys, text):
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    assert prompt_hook.main() == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("prompt", ["brief", " Catch-up\n", "catch up", "/catch-up", "brief:deep", "SITREP"])
def test_catchup_requests_get_the_rule(monkeypatch, capsys, prompt):
    out = json.loads(_answer(monkeypatch, capsys, "\ufeff" + json.dumps({"prompt": prompt})))
    assert "--catchup start" in out["additionalContext"] == out["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("payload", ['{"prompt": "why did catch-up fail?"}', '{"prompt": "items"}', "null", "[]", "", "{}"])
def test_other_prompts_pass_untouched(monkeypatch, capsys, payload):
    assert _answer(monkeypatch, capsys, payload) == ""


def _log(tmp_path, *events):
    path = tmp_path / "events.jsonl"
    path.write_text("".join(json.dumps({"type": kind, "data": data}) + "\n" for kind, data in events), encoding="utf-8")
    return {"transcriptPath": str(path), "stop_hook_active": False}


ASK = ("user.message", {"content": "catch-up"})
REFUSAL = ("assistant.message", {"content": "Catch-up is still blocked", "toolRequests": []})
START = ("assistant.message", {"toolRequests": [{"arguments": {"command": "PY scripts/pipeline.py --catchup start"}}]})


def test_a_refusal_from_memory_is_sent_back_once(tmp_path):
    assert prompt_hook.owed(_log(tmp_path, START, ASK, REFUSAL)) == prompt_hook.NOTE
    assert prompt_hook.owed({**_log(tmp_path, ASK, REFUSAL), "stop_hook_active": True}) is None
    assert prompt_hook.owed(_log(tmp_path, ASK, REFUSAL, ("user.message", {"content": prompt_hook.NOTE}), REFUSAL)) is None
    odd = ("assistant.message", {"toolRequests": 1})
    again = _log(tmp_path, ASK, REFUSAL, ("user.message", {"content": prompt_hook.NOTE}), START, odd, ASK, REFUSAL)
    assert prompt_hook.owed(again) == prompt_hook.NOTE


def test_a_started_or_unrelated_turn_may_stop(tmp_path):
    assert prompt_hook.owed(_log(tmp_path, ASK, START, REFUSAL)) is None
    assert prompt_hook.owed(_log(tmp_path, ASK, REFUSAL, ("user.message", {"content": "items"}), REFUSAL)) is None
    assert prompt_hook.owed({}) is None and prompt_hook.owed(None) is None


def test_stop_hook_returns_the_decision_and_survives_bad_input(tmp_path, monkeypatch, capsys):
    import session_stop
    for text, blocked in ((json.dumps(_log(tmp_path, ASK, REFUSAL)), True), ("", False), ("not json", False),
                          (json.dumps({"transcriptPath": str(tmp_path / "missing")}), False)):
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        assert session_stop.main(["--passive"] if not blocked else []) == 0  # older launchers pass no option
        out = capsys.readouterr().out
        assert (json.loads(out)["decision"] == "block") if blocked else out == ""

def test_a_byte_order_mark_never_breaks_a_hook(monkeypatch, capsys):
    import tool_guard
    for encoding in ("cp1252", "cp437", "utf-8"):
        stream = io.TextIOWrapper(io.BytesIO(b'\xef\xbb\xbf{"prompt": "brief"}'), encoding=encoding)
        assert json.loads(prompt_hook.read_input(stream)) == {"prompt": "brief"}
        stream = io.TextIOWrapper(io.BytesIO(b'\xef\xbb\xbf{"tool_name": "Read", "tool_input": {}}'), encoding=encoding)
        assert tool_guard.main(stream) == 0


READY = ("tool.execution_complete", {"result": {"content": '{"run_id": "r", "outcome": "ready"}'}})
FINISH = ("assistant.message", {"toolRequests": [{"arguments": {"command": "PY scripts/pipeline.py --catchup finish"}}]})


def test_a_started_catchup_is_sent_on_to_finish(tmp_path):
    assert prompt_hook.owed(_log(tmp_path, ASK, START, READY, REFUSAL)) == prompt_hook.UNFINISHED
    assert prompt_hook.owed(_log(tmp_path, ASK, START, READY, FINISH, REFUSAL)) is None
    refused = ("tool.execution_complete", {"result": {"content": '{"outcome": "read_only"}'}})
    assert prompt_hook.owed(_log(tmp_path, ASK, START, refused, REFUSAL)) is None
    assert prompt_hook.owed(_log(tmp_path, ("user.message", {"content": "fix the code"}), READY, REFUSAL)) is None
    grep = ("assistant.message", {"toolRequests": [{"arguments": {"pattern": "scripts/pipeline.py --catchup start"}}]})
    assert prompt_hook.owed(_log(tmp_path, ("user.message", {"content": "fix the code"}), grep, READY, REFUSAL)) is None
    later = ("user.message", {"content": "what is due today?"})
    assert prompt_hook.owed(_log(tmp_path, ASK, START, READY, later, REFUSAL)) is None
