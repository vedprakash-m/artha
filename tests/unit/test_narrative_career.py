from types import SimpleNamespace

import pytest
import yaml

pytest.importorskip("work.helpers")
from narrative.career import generate_promo_case


@pytest.mark.parametrize("level", [None, "", "Level X"])
@pytest.mark.parametrize("role", ["Nurse", "Teacher", "Engineer", "Accountant"])
def test_promotion_thesis_reads_the_optional_scope_level(tmp_path, level, role):
    if level is not None:
        (tmp_path / "user_profile.yaml").write_text(
            yaml.safe_dump({"private_overrides": {"promotion_scope_level": level}}),
            encoding="utf-8",
        )
    base = SimpleNamespace(
        profile={"profile": {"role": role, "team": "Example Corp"}},
        _fm=lambda key: {"projects_tracked": 3} if key == "work-project-journeys" else {},
        _body=lambda key: "## Sample project\n| **2001-02** | Pilot complete |"
        if key == "work-project-journeys" else "",
        _freshness_footer=lambda: "",
    )
    text = generate_promo_case(base, narrative=True, config_dir=str(tmp_path))
    assert f"{role} drove scope expansion" in text
    ownership = "Level X ownership" if level else "ownership of the expanded scope"
    assert f"delivering documented priority outcomes and demonstrating {ownership}. Most recent: Pilot complete." in text
