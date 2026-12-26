from tools.prompt_linter import lint_all, lint_file


def test_rejects_old_and_compound_root_level_paths(tmp_path):
    path = tmp_path / "work-example.md"
    path.write_text(
        '---\nschema_version: "1.0"\n---\nstate/work-example.md\nstate/work-sample-domain.md\n'
        'state/work/work-example.md\n',
        encoding="utf-8",
    )
    assert lint_file(path) == [
        "work-example.md: references stale path 'state/work-example.md' — update to 'state/work/work-example.md'",
        "work-example.md: references stale path 'state/work-sample-domain.md' — update to 'state/work/work-sample-domain.md'",
    ]


def test_clean_and_stale_work_prompt_detection(tmp_path):
    clean = tmp_path / "work-test.md"
    clean.write_text(
        "---\napplyTo: state/work/work-test.md\n---\n\nRead `state/work/work-test.md` first.\n",
        encoding="utf-8",
    )
    assert not [error for error in lint_all(tmp_path) if "stale" in error or "non-canonical" in error]

    stale = tmp_path / "work-comms.md"
    stale.write_text("---\n---\n\nRead `state/work-comms.md` first.\n", encoding="utf-8")
    assert any("stale path" in error for error in lint_all(tmp_path))
