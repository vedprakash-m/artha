import pytest
import yaml

import local_docs_kb_sync as local_docs


@pytest.mark.parametrize("mode", ["absent", "empty", "filled"])
def test_local_document_roots_are_explicit(tmp_path, mode):
    folder = tmp_path / "documents"
    folder.mkdir()
    if mode != "absent":
        roots = [str(folder)] if mode == "filled" else []
        profile = {"private_overrides": {"local_doc_roots": roots}}
        (tmp_path / "user_profile.yaml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    assert local_docs._default_scan_roots(str(tmp_path)) == ([folder] if mode == "filled" else [])
    args = local_docs._build_parser().parse_args(["--add-root", str(folder)])
    assert args.extra_roots == [str(folder)]


def test_local_indexer_rechecks_work_policy_before_extraction(tmp_path, monkeypatch):
    folder = tmp_path / "knowledge"
    folder.mkdir()
    source = folder / "record.md"
    source.write_text("SYNTHETIC_WORK_LOCAL_NOTE", encoding="utf-8")
    config = tmp_path / "config"
    config.mkdir()
    (config / "user_profile.yaml").write_text(
        "private_overrides: {work_knowledge_paths: [knowledge]}\n", encoding="utf-8")
    monkeypatch.setattr(local_docs, "_ARTHA", tmp_path)
    monkeypatch.setattr(local_docs, "_NOTES_DIR", tmp_path / "notes")
    monkeypatch.setattr(local_docs, "_iter_files", lambda *_a, **_k: iter([source]))
    monkeypatch.setattr(local_docs, "_extract_text_from_path", lambda _: pytest.fail("Read Work source"))
    result = local_docs.sync(roots=[folder], dry_run=True, full_sync=True)
    assert result["files_skipped"] == 1 and result["docs_ingested"] == 0 and not result["errors"]
