"""tests/work/test_work_reader_contract.py — Phase 3: API contract snapshot.

Verifies that work_reader.py re-exports exactly the same public cmd_* functions
with the same signatures as before decomposition, so no downstream caller
(manual scripts, tests) silently breaks.

This is a "freeze test" — if any signature changes during Phase 3, this test
catches it immediately.

"""
from __future__ import annotations

import inspect

import yaml


# ---------------------------------------------------------------------------
# Authoritative API snapshot captured from work_reader before decomposition.
# Format: {name: signature_string}
# Only cmd_* functions and WorkBriefingConfig are frozen — internal helpers
# are not part of the public contract.
# ---------------------------------------------------------------------------
_EXPECTED_SIGNATURES: dict[str, str] = {
    "cmd_review_cycle": "() -> 'str'",
    "cmd_review_cycle_prep": "(mode: 'str' = '') -> 'str'",
    "cmd_day": "() -> 'str'",
    "cmd_decide": "(context: 'str') -> 'str'",
    "cmd_deck": "(topic: 'str' = '') -> 'str'",
    "cmd_docs": "() -> 'str'",
    "cmd_graph": "() -> 'str'",
    "cmd_health": "(quality: 'bool' = False) -> 'str'",
    "cmd_incidents": "() -> 'str'",
    "cmd_journey": "(project: 'str' = '') -> 'str'",
    "cmd_live": "(meeting_id: 'str' = '') -> 'str'",
    "cmd_mark_preread": "(meeting_id: 'str') -> 'str'",
    "cmd_memo": "(period: 'str' = '', weekly: 'bool' = False, escalation_context: 'str' = '', decision_id: 'str' = '') -> 'str'",
    "cmd_newsletter": "(period: 'str' = '') -> 'str'",
    "cmd_people": "(query: 'str') -> 'str'",
    "cmd_prep": "(for_date: 'Optional[date]' = None) -> 'str'",
    "cmd_promo_case": "(narrative: 'bool' = False) -> 'str'",
    "cmd_pulse": "() -> 'str'",
    "cmd_repos": "() -> 'str'",
    "cmd_return": "(window: 'str' = '1d') -> 'str'",
    "cmd_sources": "(query: 'str' = '') -> 'str'",
    "cmd_sources_add": "(url: 'str', context: 'str' = '') -> 'str'",
    "cmd_sprint": "() -> 'str'",
    "cmd_talking_points": "(topic: 'str') -> 'str'",
    "cmd_work": "(workiq_blocks: 'Any' = None, workiq_gaps: 'Any' = None) -> 'str'",
    "main": "(argv: 'Optional[list[str]]' = None) -> 'int'",
}


def test_work_reader_public_api_contract():
    """All cmd_* functions and main() must be importable from work_reader with
    the same signatures captured before Phase 3 decomposition.

    If this test fails, a Phase 3 step introduced a signature change.
    """
    import work_reader  # noqa: PLC0415

    mismatches: list[str] = []
    missing: list[str] = []

    for name, expected_sig in _EXPECTED_SIGNATURES.items():
        obj = getattr(work_reader, name, None)
        if obj is None:
            missing.append(name)
            continue
        try:
            actual_sig = str(inspect.signature(obj))
        except (ValueError, TypeError):
            actual_sig = "(...)"
        if actual_sig != expected_sig:
            mismatches.append(
                f"{name}: expected {expected_sig!r}, got {actual_sig!r}"
            )

    errors: list[str] = []
    if missing:
        errors.append("Missing from work_reader:\n" + "\n".join(f"  - {n}" for n in missing))
    if mismatches:
        errors.append("Signature drift:\n" + "\n".join(f"  - {m}" for m in mismatches))

    assert not errors, "\n".join(errors)


def test_work_briefing_config_importable():
    """WorkBriefingConfig dataclass must be importable from work_reader."""
    import work_reader
    assert hasattr(work_reader, "WorkBriefingConfig")
    cfg = work_reader.WorkBriefingConfig()
    assert not cfg.flash_mode


def test_original_commands_still_dispatch(work_config_dir, monkeypatch, capsys):
    import work_reader
    from lib.agent_registry import AgentRegistry

    aliases = {"example-review": "review-cycle", "example-review-prep": "review-cycle-prep"}
    (work_config_dir / "user_profile.yaml").write_text(
        yaml.safe_dump({"private_overrides": {"work_command_aliases": aliases}}), encoding="utf-8",
    )
    original = (
        "work menu : pulse sprint health return example-review review-prep "
        "example-review-prep review people docs sources sources-add prep live newsletter deck memo talking-points "
        "promo-case promo-narrative journey day decide graph preread incidents repos notes products products-add "
        "reflect ops standup plan 11 context findings program-add program-end weekly-priorities"
    ).split()
    assert len(set(original)) == 43

    def no_registry(*args, **kwargs):
        raise FileNotFoundError

    def handler(name):
        return lambda *args, **kwargs: name

    monkeypatch.setattr(AgentRegistry, "load", no_registry)
    helpers = {"_owner_program", "_ops_command", "_program_context", "_save_findings", "_save_weekly_priorities"}
    for name in vars(work_reader):
        if name.startswith("cmd_") or name in helpers:
            monkeypatch.setattr(work_reader, name, handler(name))

    review_handlers = {
        "review": "cmd_review_cycle", "review-cycle": "cmd_review_cycle", "example-review": "cmd_review_cycle",
        "review-prep": "cmd_review_cycle_prep", "review-cycle-prep": "cmd_review_cycle_prep",
        "example-review-prep": "cmd_review_cycle_prep",
    }
    for command in [*original, "review-cycle", "review-cycle-prep"]:
        assert work_reader.main(["--command", command]) == 0, command
        output = capsys.readouterr()
        if command in review_handlers:
            assert output.out.splitlines()[0] == review_handlers[command], command
