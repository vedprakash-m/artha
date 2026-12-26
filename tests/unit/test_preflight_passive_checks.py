from __future__ import annotations

import os
import stat
import types

from preflight.passive_checks import run_passive_checks


def test_required_unknowns_fail_passive_gate(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "missing-local"))

    results = run_passive_checks(root)

    required = [
        result
        for result in results
        if result.severity == "P0"
        and result.status != "not_applicable"
    ]
    assert required
    assert all(not result.passed and result.status == "unknown" for result in required)


def test_offline_coverage_placeholder_is_not_opened(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "config").mkdir(parents=True)
    (root / "state").mkdir()
    (root / "config" / "user_profile.yaml").write_text("schema_version: 1\n")
    local = tmp_path / "local"
    local.mkdir()
    coverage = local / "connector_coverage.json"
    coverage.write_text('{"connectors":{}}\n')
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))

    real_lstat = os.lstat

    def offline_lstat(path):
        metadata = real_lstat(path)
        if os.fspath(path) == os.fspath(coverage):
            values = {
                key: getattr(metadata, key)
                for key in dir(metadata)
                if key.startswith("st_")
            }
            values["st_file_attributes"] = getattr(
                stat, "FILE_ATTRIBUTE_OFFLINE", 0x1000
            )
            return types.SimpleNamespace(**values)
        return metadata

    monkeypatch.setattr(os, "lstat", offline_lstat)
    real_read = type(coverage).read_text
    monkeypatch.setattr(
        type(coverage),
        "read_text",
        lambda path, *args, **kwargs: (
            (_ for _ in ()).throw(AssertionError("offline file opened"))
            if path == coverage
            else real_read(path, *args, **kwargs)
        ),
    )

    results = run_passive_checks(root)
    cached = next(result for result in results if result.name == "cached connector evidence")

    assert cached.status == "unknown"
    assert not cached.passed


def test_reparse_cache_parent_is_not_opened(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "config").mkdir(parents=True)
    (root / "state").mkdir()
    (root / "config" / "user_profile.yaml").write_text("schema_version: 1\n")
    local = tmp_path / "local"
    local.mkdir()
    coverage = local / "connector_coverage.json"
    coverage.write_text('{"connectors":{}}\n')
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(local))

    real_lstat = os.lstat

    def reparse_lstat(path):
        metadata = real_lstat(path)
        if os.fspath(path) == os.fspath(local):
            values = {
                key: getattr(metadata, key)
                for key in dir(metadata)
                if key.startswith("st_")
            }
            values["st_file_attributes"] = getattr(
                stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
            )
            return types.SimpleNamespace(**values)
        return metadata

    monkeypatch.setattr(os, "lstat", reparse_lstat)
    real_read = type(coverage).read_text
    monkeypatch.setattr(
        type(coverage),
        "read_text",
        lambda path, *args, **kwargs: (
            (_ for _ in ()).throw(AssertionError("reparse parent cache opened"))
            if path == coverage
            else real_read(path, *args, **kwargs)
        ),
    )

    results = run_passive_checks(root)
    cached = next(result for result in results if result.name == "cached connector evidence")

    assert cached.status == "unknown"
    assert cached.message.endswith("not resident")


def test_residency_walks_from_root_to_leaf(monkeypatch, tmp_path):
    from preflight.passive_checks import _resident

    target = tmp_path / "local" / "connector_coverage.json"
    target.parent.mkdir()
    target.write_text("{}")
    visited = []
    real_lstat = os.lstat

    def recording_lstat(path):
        visited.append(os.fspath(path))
        return real_lstat(path)

    monkeypatch.setattr(os, "lstat", recording_lstat)

    assert _resident(target) == (True, "resident")
    assert visited[0] == os.path.splitdrive(str(target))[0] + os.sep
    assert visited.index(os.fspath(target.parent)) < visited.index(os.fspath(target))


def test_a_recorded_catch_up_without_shared_history_is_unknown():
    from lib.connector_coverage import recorded_catch_up
    assert recorded_catch_up(None) is None
    assert "missing" in recorded_catch_up(None, "2026-01-02T03:04:05+00:00")["unknown"]
