import pytest

import profile_loader


@pytest.fixture
def profile_name(tmp_path, monkeypatch):
    path = tmp_path / "user_profile.yaml"
    path.write_text("family:\n  primary_user:\n    name: Sam Example\n", encoding="utf-8")
    monkeypatch.setattr(profile_loader, "_PROFILE_PATH", path)
    profile_loader.load_profile.cache_clear()
    yield
    profile_loader.load_profile.cache_clear()


@pytest.mark.parametrize("name,expected", [
    ("", ("Sam", "Example")),
    ("Alex (Al) Example", ("Alex", "Example")),
])
def test_visual_cv_uses_profile_only_without_a_cv_name(profile_name, name, expected):
    from skills.career_pdf_generator import _split_name

    assert _split_name(name) == expected


def test_reflections_drop_only_the_profile_users_marked_personal_row(profile_name):
    from work.regenerate_reflections import filter_personal_from_body

    own_personal = "| **Sam Example** ✅ | 0 | Personal |"
    own_work = "| **Sam Example** ✅ | 0 | Work |"
    other_row = "| **Alex Example** ✅ | 0 | Personal |"
    existing_block = "| Sam Example | 1 | Personal block |"
    body = "\n".join((own_personal, own_work, other_row, existing_block))
    assert filter_personal_from_body(body) == "\n".join((own_work, other_row))
