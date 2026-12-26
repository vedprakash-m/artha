import pytest
import yaml

from setup_todo_lists import _todo_lists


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
