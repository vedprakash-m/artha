"""Readers of encrypted State Files use the in-memory vault; none writes plaintext or re-encrypts."""
from __future__ import annotations

import sys
import os
import subprocess
from types import SimpleNamespace

import pytest

import domain_view
import vault
import foundation


def test_domain_view_reads_a_sealed_domain_in_memory_and_never_calls_decrypt_or_encrypt(tmp_path, monkeypatch):
    (tmp_path / "finance.md.age").write_bytes(b"sealed")
    monkeypatch.setattr(domain_view, "_STATE_DIR", tmp_path)
    calls = []

    def fake_read(domain):
        calls.append(domain)
        return "---\nstatus: green\n---\nsynthetic"
    monkeypatch.setattr(foundation, "get_age_vault", lambda **kwargs: SimpleNamespace(read=fake_read))
    monkeypatch.setattr(sys, "argv", ["domain_view.py", "finance"])
    assert domain_view.main() == 0
    assert calls == ["finance"]
    assert not (tmp_path / "finance.md").exists()


def test_domain_view_fails_closed_when_the_sealed_domain_cannot_be_read(tmp_path, monkeypatch, capsys):
    (tmp_path / "finance.md.age").write_bytes(b"sealed")
    monkeypatch.setattr(domain_view, "_STATE_DIR", tmp_path)
    monkeypatch.setattr(foundation, "get_age_vault", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("no key")))
    monkeypatch.setattr(sys, "argv", ["domain_view.py", "finance"])
    assert domain_view.main() == 1
    assert "could not be read" in capsys.readouterr().err
    assert not (tmp_path / "finance.md").exists()


def test_the_guardrail_treats_a_sealed_domain_as_readable_without_a_plaintext_file(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "ARTHA_DIR", tmp_path)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "finance.md.age").write_bytes(b"sealed")
    result = vault.check_file_readable("state/finance.md")
    assert result["readable"] is True and result.get("sealed") is True
    missing = vault.check_file_readable("state/goals.md")
    assert missing["readable"] is False and missing["reason"] == "file_missing"


def test_check_all_sensitive_withholds_vault_conflict_without_reading_plaintext(
    tmp_path, monkeypatch
):
    plaintext = tmp_path / "state" / "work" / "work-career.md"
    plaintext.parent.mkdir(parents=True)
    plaintext.write_text("synthetic plaintext", encoding="utf-8")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(
        vault,
        "_load_sensitive_records",
        lambda: {
            "work-career": {
                "state_file": "state/work/work-career.md",
                "requires_vault": True,
            }
        },
    )
    monkeypatch.setattr(
        vault,
        "check_file_readable",
        lambda _path: pytest.fail("plaintext reader called for encrypted declaration"),
    )

    result = vault.check_all_sensitive()

    assert result[0]["readable"] is False
    assert result[0]["reason"] == "declared_protection_conflict"


def test_check_all_sensitive_rechecks_plaintext_before_sealed_result(
    tmp_path, monkeypatch
):
    from pathlib import Path

    plaintext = tmp_path / "state" / "work" / "work-career.md"
    encrypted = plaintext.with_name("work-career.md.age")
    encrypted.parent.mkdir(parents=True)
    encrypted.write_bytes(b"synthetic-ciphertext")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(
        vault,
        "_load_sensitive_records",
        lambda: {
            "work-career": {
                "state_file": "state/work/work-career.md.age",
                "requires_vault": True,
            }
        },
    )
    original_is_file = Path.is_file
    plaintext_checks = 0

    def raced_is_file(path):
        nonlocal plaintext_checks
        if path == plaintext:
            plaintext_checks += 1
            if plaintext_checks >= 2:
                return True
            return False
        return original_is_file(path)

    monkeypatch.setattr(Path, "is_file", raced_is_file)
    monkeypatch.setattr(
        vault,
        "check_file_readable",
        lambda _path: pytest.fail("plaintext reader called after custody race"),
    )

    result = vault.check_all_sensitive()

    assert plaintext_checks >= 2
    assert result[0]["readable"] is False
    assert result[0]["reason"] == "both_copies_present"


def test_check_file_readable_withholds_plaintext_when_ciphertext_exists(
    tmp_path, monkeypatch
):
    root = tmp_path / "repo"
    plaintext = root / "state" / "work" / "work-career.md"
    encrypted = plaintext.with_name("work-career.md.age")
    plaintext.parent.mkdir(parents=True)
    plaintext.write_text("synthetic plaintext", encoding="utf-8")
    encrypted.write_bytes(b"synthetic-ciphertext")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", root)
    monkeypatch.setattr(
        vault,
        "_load_sensitive_records",
        lambda: {
            "work-career": {
                "state_file": "state/work/work-career.md.age",
                "requires_vault": True,
            }
        },
    )

    result = vault.check_file_readable(str(plaintext))

    assert result["readable"] is False
    assert result["reason"] == "both_copies_present"


def test_plain_work_policy_names_and_refuses_legacy_ciphertext(tmp_path, monkeypatch):
    plain = tmp_path / "state/work/work-career.md"
    plain.parent.mkdir(parents=True)
    legacy = plain.with_suffix(".md.age")
    legacy.write_bytes(b"synthetic ciphertext")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(vault, "_load_sensitive_records", lambda: {
        "work-career": {"state_file": "state/work/work-career.md", "requires_vault": False},
    })
    for path in (plain, legacy):
        result = vault.check_file_readable(str(path))
        assert result["readable"] is False
        assert result["reason"] == "legacy_work_ciphertext"
        assert legacy.name in result["hint"]
    assert legacy.read_bytes() == b"synthetic ciphertext"


def test_check_file_readable_withholds_plaintext_when_vault_is_required(
    tmp_path, monkeypatch
):
    root = tmp_path / "repo"
    plaintext = root / "state" / "work" / "work-career.md"
    plaintext.parent.mkdir(parents=True)
    plaintext.write_text("synthetic plaintext", encoding="utf-8")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", root)
    monkeypatch.setattr(
        vault,
        "_load_sensitive_records",
        lambda: {
            "work-career": {
                "state_file": "state/work/work-career.md",
                "requires_vault": True,
            }
        },
    )

    result = vault.check_file_readable(str(plaintext))

    assert result["readable"] is False
    assert result["reason"] == "declared_protection_conflict"


@pytest.mark.parametrize(
    "records",
    [
        pytest.param({}, id="unreadable-registry"),
        pytest.param(
            {
                "finance": {
                    "state_file": "state/finance.md.age",
                    "requires_vault": True,
                }
            },
            id="missing-work-entry",
        ),
    ],
)
def test_check_file_readable_blocks_work_plaintext_without_matching_policy(
    tmp_path, monkeypatch, records
):
    plaintext = tmp_path / "state" / "work" / "work-career.md"
    plaintext.parent.mkdir(parents=True)
    plaintext.write_text("synthetic plaintext", encoding="utf-8")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(vault, "_load_sensitive_records", lambda: records)

    result = vault.check_file_readable(str(plaintext))

    assert result["readable"] is False
    assert result["path"] == "state/work/work-career.md"
    assert result["reason"] == "policy_unavailable"


@pytest.mark.parametrize(
    "records",
    [
        pytest.param({}, id="unreadable-registry"),
        pytest.param(
            {
                "finance": {
                    "state_file": "state/finance.md.age",
                    "requires_vault": True,
                }
            },
            id="missing-work-entry",
        ),
    ],
)
def test_check_all_sensitive_blocks_work_plaintext_without_matching_policy(
    tmp_path, monkeypatch, records
):
    plaintext = tmp_path / "state" / "work" / "work-career.md"
    plaintext.parent.mkdir(parents=True)
    plaintext.write_text("synthetic plaintext", encoding="utf-8")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setitem(vault._config, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(vault, "_load_sensitive_records", lambda: records)

    results = vault.check_all_sensitive()

    work_result = next(
        result for result in results
        if result["path"] == "state/work/work-career.md"
    )
    assert work_result["readable"] is False
    assert work_result["reason"] == "policy_unavailable"


def test_sensitive_registry_loader_fails_closed_and_lists_valid_records(monkeypatch):
    from lib import config_loader

    monkeypatch.setattr(
        config_loader,
        "load_config",
        lambda _name: {"domains": []},
    )
    assert vault._load_sensitive_records() == {}

    def unreadable(_name):
        raise OSError("synthetic unreadable registry")

    monkeypatch.setattr(config_loader, "load_config", unreadable)
    assert vault._load_sensitive_records() == {}

    monkeypatch.setattr(
        vault,
        "_load_sensitive_records",
        lambda: {"work-career": {}},
    )
    assert vault._load_sensitive_domains() == ["work-career"]


def test_work_policy_helpers_reject_paths_and_records_without_admissible_custody(
    tmp_path,
):
    outside = tmp_path.parent / "state" / "work" / "outside.md.age"

    assert vault._work_path_under_root(tmp_path, outside) is False
    unresolved = vault._unresolved_work_policy(tmp_path, outside)
    assert unresolved["path"] == str(outside.with_suffix(""))
    assert unresolved["reason"] == "policy_unavailable"

    plaintext = tmp_path / "state" / "work" / "work-career.md"
    assert vault._check_sensitive_custody(tmp_path, {}) == (None, None)

    plaintext.parent.mkdir(parents=True)
    plaintext.write_text("# synthetic", encoding="utf-8")
    encrypted = plaintext.with_name(plaintext.name + ".age")
    encrypted.write_bytes(b"synthetic ciphertext")
    path, custody = vault._check_sensitive_custody(
        tmp_path,
        {
            "state_file": "state/work/work-career.md",
            "requires_vault": False,
        },
    )
    assert path == plaintext
    assert custody["reason"] == "both_copies_present"

    path, custody = vault._check_sensitive_custody(
        tmp_path,
        {
            "state_file": "state/work/work-career.md",
            "requires_vault": False,
        },
        requested_path=tmp_path / "state" / "other.md",
    )
    assert path is None and custody is None


def test_check_all_sensitive_handles_invalid_and_plain_records(tmp_path, monkeypatch):
    plaintext = tmp_path / "state" / "work" / "work-notes.md"
    plaintext.parent.mkdir(parents=True)
    plaintext.write_text("# synthetic\n\n" + "content " * 12, encoding="utf-8")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(
        vault,
        "_load_sensitive_records",
        lambda: {
            "invalid": {},
            "work-notes": {
                "state_file": "state/work/work-notes.md",
                "requires_vault": False,
            },
        },
    )

    results = vault.check_all_sensitive()

    assert results == [{
        "readable": True,
        "path": "state/work/work-notes.md",
    }]


@pytest.mark.parametrize("bulk", [False, True], ids=["single-file", "bulk"])
def test_t14_allows_plaintext_work_people_with_declared_policy(
    tmp_path, monkeypatch, bulk
):
    from lib import config_loader

    plaintext = tmp_path / "state" / "work" / "work-people.md"
    plaintext.parent.mkdir(parents=True)
    plaintext.write_text("# synthetic\n\n" + "content " * 12, encoding="utf-8")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setitem(vault._config, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(
        config_loader,
        "load_config",
        lambda _name: {
            "domains": {
                "work-people": {
                    "state_file": "state/work/work-people.md",
                    "requires_vault": False,
                    "sensitivity": "medium",
                }
            }
        },
    )

    if bulk:
        result = next(
            item for item in vault.check_all_sensitive()
            if item["path"] == "state/work/work-people.md"
        )
    else:
        result = vault.check_file_readable(str(plaintext))

    assert result == {
        "readable": True,
        "path": "state/work/work-people.md",
    }


@pytest.mark.parametrize(
    "path_parts",
    [
        ("state", "other", "..", "work", "work-people.md"),
        pytest.param(
            ("STATE", "WORK", "work-people.md"),
            marks=pytest.mark.skipif(
                os.name != "nt", reason="Windows path case normalization"
            ),
        ),
    ],
    ids=["dot-segments", "mixed-case"],
)
def test_work_boundary_normalizes_path_before_policy_lookup(
    tmp_path, monkeypatch, path_parts
):
    plaintext = tmp_path / "state" / "work" / "work-people.md"
    plaintext.parent.mkdir(parents=True)
    plaintext.write_text("# synthetic", encoding="utf-8")
    (tmp_path / "state" / "other").mkdir()
    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(vault, "_load_sensitive_records", lambda: {})

    result = vault.check_file_readable(str(tmp_path.joinpath(*path_parts)))

    assert result["readable"] is False
    assert result["path"] == "state/work/work-people.md"
    assert result["reason"] == "policy_unavailable"


@pytest.mark.parametrize("bulk", [False, True], ids=["single-file", "bulk"])
@pytest.mark.parametrize(
    "link_under_work",
    [
        True,
        False,
    ],
    ids=["inside-to-outside", "outside-to-inside"],
)
def test_work_boundary_crossing_links_fail_closed(
    tmp_path, monkeypatch, bulk, link_under_work
):
    work = tmp_path / "state" / "work"
    outside = tmp_path / "state" / "outside"
    work.mkdir(parents=True)
    outside.mkdir()
    target_dir = outside if link_under_work else work
    target = target_dir / "record.md"
    target.write_text("# synthetic\n\n" + "content " * 12, encoding="utf-8")
    link_dir = (work / "alias") if link_under_work else (tmp_path / "state" / "alias")
    if os.name == "nt":
        linked = subprocess.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(link_dir), str(target_dir)],
            capture_output=True,
            text=True,
            check=False,
        ).returncode == 0
    else:
        try:
            link_dir.symlink_to(target_dir, target_is_directory=True)
            linked = True
        except (OSError, NotImplementedError):
            linked = False
    if not linked:
        pytest.skip("filesystem does not permit symlinks")
    link = link_dir / target.name

    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setitem(vault._config, "STATE_DIR", tmp_path / "state")
    records = (
        {}
        if bulk and link_under_work
        else {
            "linked-work": {
                "state_file": link.relative_to(tmp_path).as_posix(),
                "requires_vault": False,
            }
        }
    )
    monkeypatch.setattr(
        vault,
        "_load_sensitive_records",
        lambda: records,
    )

    if bulk:
        results = vault.check_all_sensitive()
        expected = link_dir if link_under_work else link
        result = next(item for item in results if item["path"] == expected.relative_to(tmp_path).as_posix())
    else:
        result = vault.check_file_readable(str(link))

    assert result["readable"] is False
    assert result["reason"] == "work_boundary_crossing"


def _work_link(link, target):
    if os.name == "nt":
        return subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True, text=True, check=False).returncode == 0
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


@pytest.mark.parametrize("root_link", [False, True], ids=["md-folder", "work-root"])
def test_bulk_work_links_are_reported_once_without_walking_linked_root(tmp_path, monkeypatch, root_link):
    state = tmp_path / "state"
    state.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("synthetic outside", encoding="utf-8")
    work = state / "work"
    if root_link:
        link = work
    else:
        work.mkdir()
        link = work / "alias.md"
    if not _work_link(link, outside):
        pytest.skip("filesystem does not permit directory links")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setitem(vault._config, "STATE_DIR", state)
    monkeypatch.setattr(vault, "_load_sensitive_records", lambda: {})
    results = [item for item in vault.check_all_sensitive() if item["reason"] == "work_boundary_crossing"]
    assert [item["path"] for item in results] == [link.relative_to(tmp_path).as_posix()]


def test_missing_file_result_and_external_work_link_location(tmp_path, monkeypatch):
    work = tmp_path / "state" / "work"
    work.mkdir(parents=True)
    target = work / "record.md"
    target.write_text("# synthetic", encoding="utf-8")
    link_dir = tmp_path.parent / f"{tmp_path.name}-outside-link"
    if os.name == "nt":
        linked = subprocess.run(
            ["cmd", "/d", "/c", "mklink", "/J", str(link_dir), str(work)],
            capture_output=True,
            text=True,
            check=False,
        ).returncode == 0
    else:
        try:
            link_dir.symlink_to(work, target_is_directory=True)
            linked = True
        except (OSError, NotImplementedError):
            linked = False
    if not linked:
        pytest.skip("filesystem does not permit symlinks")

    crossing = vault._work_boundary_crossing(tmp_path, link_dir / target.name)
    assert crossing is not None
    assert crossing["reason"] == "work_boundary_crossing"
    assert crossing["path"] == os.path.normcase(str(link_dir / target.name))

    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(vault, "_load_sensitive_records", lambda: {})
    missing = vault.check_file_readable("state/missing.md")
    assert missing["reason"] == "file_missing"


@pytest.mark.parametrize(
    ("contents", "locked", "reason"),
    [
        ("x", False, "locked_placeholder"),
        ("x", True, "suspicious_size"),
        ("age-encryption.org/v1\n" + "ciphertext" * 8, False, "encrypted_ciphertext"),
    ],
)
def test_sensitive_plaintext_readability_rejects_unusable_content(
    tmp_path, monkeypatch, contents, locked, reason
):
    state = tmp_path / "state"
    state.mkdir()
    path = state / "finance.md"
    path.write_text(contents, encoding="utf-8")
    lock = tmp_path / ".artha-decrypted"
    if locked:
        lock.write_text("synthetic", encoding="utf-8")
    monkeypatch.setitem(vault._config, "ARTHA_DIR", tmp_path)
    monkeypatch.setattr(vault, "LOCK_FILE", lock)
    monkeypatch.setattr(vault, "_load_sensitive_records", lambda: {})

    result = vault.check_file_readable(str(path))

    assert result["readable"] is False
    assert result["reason"] == reason


def test_preflight_rejects_non_mapping_vault_registry(tmp_path, monkeypatch):
    from preflight import runtime_checks

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "domain_registry.yaml").write_text(
        "domains: []\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_checks, "ARTHA_DIR", str(tmp_path))
    monkeypatch.setattr(
        "lib.config_loader.load_config",
        lambda *_args, **_kwargs: {"domains": []},
    )

    result = runtime_checks.check_vault_policy_enforcement()

    assert result.passed is False
    assert "not a mapping" in result.message


def test_vault_decrypt_retires_the_offline_edit_flag(monkeypatch, capsys):
    called = []
    monkeypatch.setattr(vault, "do_decrypt", lambda: called.append(1))
    monkeypatch.setattr(sys, "argv", ["vault.py", "decrypt"])
    vault.main()
    assert called == [1]
    monkeypatch.setattr(sys, "argv", ["vault.py", "decrypt", "--offline-edit"])
    with pytest.raises(SystemExit) as refused:
        vault.main()
    assert refused.value.code == 2 and "no longer accepts" in capsys.readouterr().err
