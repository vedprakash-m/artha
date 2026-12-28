import pytest
import yaml

from setup_todo_lists import _todo_lists


def test_setup_reports_full_store_without_sign_in_advice(monkeypatch, capsys):
    import sys

    import setup_msgraph_oauth
    import setup_todo_lists as setup
    from lib import action_policy
    from lib.credentials import CredentialStoreFull

    def full():
        raise CredentialStoreFull()

    monkeypatch.setattr(setup_msgraph_oauth, "ensure_valid_token", full)
    monkeypatch.setattr(setup, "_todo_lists", lambda: {})
    monkeypatch.setattr(action_policy, "provider_call_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(sys, "argv", ["setup_todo_lists.py"])
    with pytest.raises(SystemExit) as failure:
        setup.main()
    assert failure.value.code == 1
    assert capsys.readouterr().err.strip() == CredentialStoreFull.message


@pytest.mark.parametrize("mode", ["absent", "empty", "filled"])
def test_todo_list_names_follow_enabled_domains(tmp_path, mode):
    profile = {"domains": {"learning": {"enabled": True}, "shopping": {"enabled": False}}}
    if mode != "absent":
        filled = {"general": "Artha · General", "learning": "Course tasks"}
        profile["private_overrides"] = {"todo_list_names": filled if mode == "filled" else {}}
    (tmp_path / "user_profile.yaml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    assert _todo_lists(str(tmp_path)) == {
        "general": "Artha · General", "learning": "Course tasks" if mode == "filled" else "Artha · Learning",
    }
    assert _todo_lists(str(tmp_path / "no-profile")) == {"general": "Artha · General"}
