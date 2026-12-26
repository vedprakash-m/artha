from datetime import date

import pytest
import yaml

import pr_manager


@pytest.mark.parametrize("mode", ["absent", "empty", "filled"])
def test_generic_and_configured_moment_policies(tmp_path, mode):
    if mode != "absent":
        profile = ({"content_moment_types": {}, "content_occasion_types": {}, "content_project_moment_type": ""}
                   if mode == "empty" else {
                       "content_moment_types": {"library_project": {
                           "weight": 0.95, "threads": {"NT-3": 0.9}, "platforms": ["facebook"],
                       }},
                       "content_occasion_types": {"reading group": "library_project"},
                       "content_project_moment_type": "library_project",
                   })
        (tmp_path / "user_profile.yaml").write_text(yaml.safe_dump({"private_overrides": profile}))
    detector = pr_manager.MomentDetector({"enabled": True}, config_dir=str(tmp_path))
    [occasion] = detector.score_occasions([{
        "name": "Reading group", "type": "reading group" if mode == "filled" else "hobby",
        "date": date.today().isoformat(), "magnitude": 1.0,
    }])
    [project] = detector.score_from_trends([{"topic": "A project", "try_worthy": True, "relevance": "high"}])
    if mode == "filled":
        assert (occasion.moment_type, occasion.primary_thread, occasion.platforms) == (
            "library_project", "NT-3", ["facebook"],
        )
        assert (project.moment_type, project.signal_weight) == ("library_project", 0.95)
    else:
        assert occasion.moment_type == "hobby_event"
        assert (project.moment_type, project.signal_weight) == ("project_complete", 0.85)


@pytest.mark.parametrize("mode", ["absent", "empty", "filled"])
def test_content_occasion_types_audiences_and_timezone(tmp_path, mode):
    empty = {"content_occasion_types": {}, "content_platform_audiences": {}}
    filled = {
        "content_occasion_types": {"sample event": "goal_milestone"},
        "content_platform_audiences": {"instagram": {"audience": "Invited members", "note": "Use a caption"}},
    }
    if mode != "absent":
        profile = {
            "location": {"timezone": "Etc/UTC" if mode == "filled" else ""},
            "private_overrides": filled if mode == "filled" else empty,
        }
        (tmp_path / "user_profile.yaml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    cfg = str(tmp_path)
    detector = pr_manager.MomentDetector({"enabled": True}, config_dir=cfg)
    today = date.today().isoformat()
    moments = detector.score_occasions([
        {"name": "Example School event", "type": "school_milestone", "date": today},
        {"name": "Sample event", "date": today},
    ])
    assert {moment.label: moment.moment_type for moment in moments} == {
        "Example School event": "school_milestone",
        "Sample event": "goal_milestone" if mode == "filled" else "cultural_festival",
    }
    rules = pr_manager._platform_rules("instagram", config_dir=cfg)
    assert rules["best_time"] == "Weekends"
    assert rules["posting_timezone"] == ("Etc/UTC" if mode == "filled" else "Local time")
    assert rules["audience"] == ("Invited members" if mode == "filled" else "Selected audience")
    assert rules.get("note") == ("Use a caption" if mode == "filled" else None)


@pytest.mark.parametrize("occasion", [
    "festival", "holiday", "Christmas", "Thanksgiving", "New Year", "new_year",
    "Eid", "Diwali", "Holi", "Easter", "Hanukkah", "Lunar New Year", "lunar_new_year",
    "Nowruz", "Vesak", "Songkran", "Kwanzaa", "Matariki", "Inti Raymi", "Midsummer", "Día de Muertos",
])
def test_shipped_occasion_types_take_precedence_over_unrelated_name(tmp_path, occasion):
    detector = pr_manager.MomentDetector({"enabled": True}, config_dir=str(tmp_path))
    moments = detector.score_occasions([
        {"name": "Sample award", "type": occasion, "date": date.today().isoformat()},
    ])
    assert [moment.moment_type for moment in moments] == ["cultural_festival"]
