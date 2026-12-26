"""Runtime zones come from the profile: "UTC" when unset, a visible failure when invalid."""
from __future__ import annotations

from pathlib import Path

import pytest

from catchup_core import domain_pack as dp
from lib.calendar_time import owner_zone_name

PACKS = sorted((Path(dp.__file__).parent / "packs").glob("*.yaml"))


@pytest.fixture(autouse=True)
def real_profile_resolver(monkeypatch):
    monkeypatch.setattr(dp, "_profile_zone", owner_zone_name)


def _config(tmp_path: Path, text: str | None) -> Path:
    if text is not None:
        (tmp_path / "user_profile.yaml").write_text(text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("zone", ["Asia/Tokyo", "Africa/Nairobi"])
def test_every_pack_resolves_the_configured_zone(tmp_path, zone):
    config = _config(tmp_path, f"location:\n  timezone: {zone}\n")
    for path in PACKS:
        pack = dp.load_pack_file(path, config_dir=config)
        assert (pack.timezone_name, str(pack.timezone)) == (zone, zone), path.name


@pytest.mark.parametrize("text", [None, "{}\n", "location:\n  timezone: ''\n"])
def test_unset_zone_is_explicit_utc(tmp_path, text):
    config = _config(tmp_path, text)
    assert owner_zone_name(config) == "UTC"
    assert {dp.load_pack_file(path, config_dir=config).timezone_name for path in PACKS} == {"UTC"}


@pytest.mark.parametrize("text", ["location:\n  timezone: Mars/Olympus\n", "location:\n  timezone: 7\n", "location: [\n"])
def test_invalid_zone_or_profile_fails_visibly(tmp_path, text):
    config = _config(tmp_path, text)
    with pytest.raises(ValueError, match="location.timezone"):
        owner_zone_name(config)
    with pytest.raises(dp.PackError, match="location.timezone"):
        dp.load_pack_file(PACKS[0], config_dir=config)


def test_packs_ship_no_zone_of_their_own():
    assert not [path.name for path in PACKS if "America/" in path.read_text(encoding="utf-8")]
