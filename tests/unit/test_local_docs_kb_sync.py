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
