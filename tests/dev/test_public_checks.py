"""Synthetic checks for the publication gate; all values below are invented."""
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    obj = importlib.util.module_from_spec(spec)
    sys.modules[name] = obj
    spec.loader.exec_module(obj)
    return obj


checks = module("test_public_checks_module", ROOT / "tools/public_checks.py")
publisher = module("test_public_publisher_module", ROOT / "tools/publish.py")


def scan(text, path="tests/example.md", **kwargs):
    return checks.scan_files({path: text.encode()}, [path], **kwargs)


def test_planted_leaks_are_blocked_and_values_never_returned():
    word = "Invented " + "Canary"
    email = "person@" + "outside.example.edu"
    phone = "212-" + "555-" + "02" + "00"
    date = "2025" + "-04-17"
    amount = "$" + "42,731.25"
    identifier = "ID-" + "76254183"
    user = "/Users/" + "InventedAlias" + "/project"
    values = ((word, "M3"), (email, "M5"), (phone, "M5"), (date, "M6"), (amount, "M6"),
              (identifier, "M6"), (user, "M6"), ("name: Unlisted Person\n", "M5"))
    for index, (value, rule) in enumerate(values):
        findings = scan(value, words=[word])
        assert any(f.rule == rule for f in findings), (index, rule, [f.render() for f in findings])
        assert all(value not in f.render() for f in findings)


def test_clean_cast_reserved_ranges_and_allowlisted_literals_pass():
    text = "name: Alex Example\nmail: alex@" + "example.com\nphone: 212-555-01" + "23\n"
    text += "date: 2010-01-01\namount: $0\nid: 00000000-0000-0000-0000-000000000000\n"
    assert not [f.render() for f in scan(
        text, cast=["Alex Example"], literals={"id": {"00000000-0000-0000-0000-000000000000"}},
    )]
    assert not scan("date: 2031-01-01\n")
    date = "2025" + "-04-17"
    assert not scan("date: " + date + "\n", literals={"date": {date}})
    assert scan("date: " + date[:4] + "\n", literals={"date": {date}})
    address = "en.usa#holiday@" + "group.v.calendar.google.com"
    text = f'holidays: "{address}"\n'
    assert not scan(text, path="config/user_profile.example.yaml", literals={"mail": {address}})
    assert scan(text.replace("holidays:", "account:"), path="config/user_profile.example.yaml",
                literals={"mail": {address}})
    assert not scan("""{'@odata.nextLink': 'https://graph.example.com'}""")
    assert not scan("jid: 12025550100@" + "s.whatsapp.net")
    assert scan("jid: 12025550200@" + "s.whatsapp.net")


def test_imports_scripts_hooks_presence_and_unknown_dynamic():
    paths = ["scripts/main.py", "scripts/ok.py", "config/commands.yaml", ".githooks/pre-commit"]
    files = {"scripts/main.py": b"import os\nimport scripts.ok\nfrom scripts import ok\n"
             b"from scripts.work import addon_health\nimport scripts.work_reader\n"
             b"import subprocess\nsubprocess.run(['python', 'scripts/ok.py'])\n"
             b"subprocess.run(['git', 'ls-files', 'scripts/*.py'])\n",
             "scripts/ok.py": b"", "config/commands.yaml": b"command: python scripts/ok.py\n",
             ".githooks/pre-commit": b"python scripts/ok.py\n"}
    assert not checks.scan_files(files, paths)
    for source in (b"import scripts.private_module\n", b"from scripts import ok, private_module\n",
                   b"from importlib import import_module as load\nload(name)\n",
                   b"import builtins as b\nb.__import__('scripts.private_module')\n",
                   b"subprocess.run(['python', 'scripts/private.py'])\n"):
        assert any(f.rule == "M1" for f in checks.scan_files({**files, "scripts/main.py": source}, paths))
    assert any(f.rule == "M1" for f in checks.scan_files(
        {**files, "config/commands.yaml": b"command: python scripts/private.py\n"}, paths))


@pytest.mark.parametrize(("caller", "registry", "source", "target"), [
    ("scripts/action_executor.py", "scripts/actions/__init__.py",
     b'_HANDLER_MAP = {"sample": "actions.sample"}\n', "scripts/actions/sample.py"),
    ("scripts/lib/action_process.py", "scripts/actions/__init__.py",
     b'_HANDLER_MAP = {"sample": "actions.sample"}\n', "scripts/actions/sample.py"),
    ("scripts/skill_runner.py", "scripts/skill_runner.py",
     b'_ALLOWED_SKILLS = frozenset({"sample"})\n', "scripts/skills/sample.py"),
    ("scripts/preflight/__init__.py", "scripts/preflight/__init__.py",
     b'_CHECK_EXPORTS = {"sample": ("check",)}\n', "scripts/preflight/sample.py"),
    ("scripts/eval/middleware_overhead.py", "scripts/eval/middleware_overhead.py",
     b'_attempts = [("middleware.sample", "Sample")]\n', "scripts/middleware/sample.py"),
])
def test_reviewed_registry_imports_resolve_only_the_declared_modules(caller, registry, source, target):
    expressions = {
        "scripts/action_executor.py": "module_path",
        "scripts/lib/action_process.py": "module",
        "scripts/skill_runner.py": 'f"scripts.skills.{skill_name}"',
        "scripts/preflight/__init__.py": "qualified",
        "scripts/eval/middleware_overhead.py": "module_path",
    }
    expression = expressions[caller]
    call = f"import importlib\nimportlib.import_module({expression})\n".encode()
    files = {caller: call, registry: source, target: b""}
    if caller == registry:
        files[caller] = source + call
    assert not checks.scan_files(files, list(files), rules=("M1",))
    del files[target]
    assert any(f.rule == "M1" and f.reason == "bounded dynamic import is not exported"
               for f in checks.scan_files(files, list(files), rules=("M1",)))
    files[caller] = call.replace(f"import_module({expression})".encode(), b"import_module(unreviewed)")
    assert any(f.rule == "M1" and f.reason == "unknown dynamic import"
               for f in checks.scan_files(files, list(files), rules=("M1",)))


def test_release_one_work_presence_is_package_scoped():
    path = "scripts/main.py"
    raw = (b"import scripts.work_loop\nfrom scripts import kusto_runner\n"
           b"import work\nfrom scripts.work import addon_health\n"
           b"import subprocess\nsubprocess.run(['python', 'scripts/work_loop.py'])\n")
    assert not checks.scan_files({path: raw}, [path])
    package = "scripts/work/__init__.py"
    guarded = b"try:\n    from scripts.work import missing\nexcept ImportError:\n    pass\n"
    assert not checks.scan_files({path: guarded}, [path])
    assert any(f.rule == "M1" for f in checks.scan_files(
        {path: b"from scripts.work import missing\n", package: b""}, [path, package]))


def test_file_selection_and_changed_bytes():
    raw = b"clean\n"
    pins = {"docs/a.md": (checks.hashlib.sha256(raw).hexdigest(), "100644")}
    assert not checks.scan_files({"docs/a.md": raw}, pins)
    assert any(f.rule == "M2" for f in checks.scan_files({"docs/a.md": b"changed\n"}, pins))
    assert any(f.rule == "M2" for f in checks.scan_files({"docs/a.md": raw, "docs/extra.md": raw}, pins))
    assert any(f.rule == "M2" for f in checks.scan_files({}, pins))


@pytest.mark.parametrize("result", ["failed", "skipped", None, ""])
def test_receipt_rejects_failed_skipped_and_incomplete(tmp_path, result):
    path = tmp_path / "receipt.json"
    valid = {"digest": "d", "nonce": "n", "tests_run": 2, "checks": {"M7": "passed", "M8": "passed"}}
    for data in ({}, {**valid, "checks": {}}, {**valid, "tests_run": 0}, {**valid, "nonce": "other"},
                 {**valid, "checks": {"M7": "passed", "M8": result}}, {**valid, "digest": "wrong"}):
        path.write_text(json.dumps(data))
        with pytest.raises(ValueError, match="receipt"):
            publisher.check_receipt(path, "d", "n")
    with pytest.raises(ValueError, match="receipt"):
        publisher.check_receipt(tmp_path / "missing.json", "d", "n")


def test_receipt_accepts_named_results_and_rejects_duplicates(tmp_path):
    path = tmp_path / "receipt.json"
    data = {"digest": "d", "nonce": "n", "tests_run": 2,
            "checks": [{"name": "M7", "result": "passed"}, {"name": "M8", "result": "passed"}]}
    path.write_text(json.dumps(data))
    publisher.check_receipt(path, "d", "n")
    publisher.use_nonce(tmp_path / "export", "n")
    with pytest.raises(ValueError, match="already used"):
        publisher.use_nonce(tmp_path / "export", "n")
    data["checks"][1]["name"] = "M7"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="receipt"):
        publisher.check_receipt(path, "d", "n")


def test_manifest_rejects_extra_changed_and_missing_export(tmp_path):
    export = tmp_path / "export"
    files = {"docs/a.md": b"clean\n"}
    entries = {"docs/a.md": (publisher.hashlib.sha256(files["docs/a.md"]).hexdigest(), "100644")}
    expected = publisher.export_manifest(files, entries, "d")
    publisher.export_files(export, files, entries)
    publisher.manifest_path(export).write_text(json.dumps({**expected, "export": str(export), "nonce": "a" * 64}))
    assert publisher.check_manifest(export, expected)
    (export / "docs/extra.md").write_text("extra\n")
    with pytest.raises(ValueError, match="exact"):
        publisher.verify_export(export, expected)
    (export / "docs/extra.md").unlink()
    (export / "docs/a.md").write_text("changed\n")
    with pytest.raises(ValueError, match="exact"):
        publisher.verify_export(export, expected)
    (export / "docs/a.md").write_bytes(files["docs/a.md"])
    (export / "docs/a.md").chmod(0o755)
    if (export / "docs/a.md").stat().st_mode & 0o100:
        with pytest.raises(ValueError, match="mode"):
            publisher.verify_export(export, expected)
    (export / "docs/a.md").unlink()
    with pytest.raises(ValueError, match="missing"):
        publisher.verify_export(export, expected)
    assert not (export / "docs/a.md").exists()
    publisher.manifest_path(export).write_text("{}")
    with pytest.raises(ValueError, match="manifest"):
        publisher.check_manifest(export, expected)


def test_staged_hook_uses_same_checks_and_generic_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTHA_LOCAL_DIR", str(tmp_path / "local"))
    scanner = module("test_hook_public_module", ROOT / ".githooks/privacy_scan.py")
    (tmp_path / "tools").mkdir()
    shutil.copy2(ROOT / "tools/public_checks.py", tmp_path / "tools/public_checks.py")
    (tmp_path / "config").mkdir()
    (tmp_path / "config/private_names.local.txt").write_text("Synthetic Private Name\n")
    (tmp_path / "public-files.txt").write_text("tests/example.py\n")
    fixtures = tmp_path / "tests/fixtures"
    fixtures.mkdir(parents=True)
    (fixtures / "cast.yaml").write_text("people:\n- Alex Example\n")
    (fixtures / "literal_allow.yaml").write_text("")
    for args in (("init", "-q"), ("add", "public-files.txt", "tests/fixtures")):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    (tmp_path / "public-files.txt").write_text("other.py\n")
    (fixtures / "cast.yaml").write_text("people:\n- Unlisted Person\n")
    (fixtures / "literal_allow.yaml").write_text('- date: "' + "2025" + '-04-17"\n')
    raw = ("notes = '''\nSynthetic Private Name\nname: Unlisted Person\n'''\n# " + "2025" + "-04-17\n").encode()
    findings = scanner._staged_public(tmp_path, [("tests/example.py", raw, "a" * 40)], None)
    assert {f.reason.split(":")[0] for f in findings} == {"M3", "M5", "M6"}
    assert all("Synthetic Private Name" not in f.render() for f in findings)
    (tmp_path / "config/private_names.local.txt").unlink()
    findings = scanner._staged_public(tmp_path, [("tests/example.py", raw, "a" * 40)], None)
    assert {f.reason.split(":")[0] for f in findings} == {"M5", "M6"}
    (tmp_path / ".daily-repository").touch()
    assert "fail closed" in scanner._staged_public(
        tmp_path, [("tests/example.py", raw, "a" * 40)], None,
    )[0].reason


def test_normalized_words_and_private_names_share_the_matcher():
    value = "Cá" + "nary/" + "Álias"
    for option in ("words", "private"):
        findings = scan(value, **{option: ["Canary Alias"]})
        assert any(f.rule == "M3" for f in findings)
        assert all(value not in f.render() for f in findings)


def test_typed_literals_are_exact_and_sensitive_filenames_are_opaque():
    date = "2025" + "-04-17"
    with pytest.raises(ValueError, match="invalid literal"):
        checks.literal_values('- date: "2025-*"\n')
    for value in ("docs/" + date + ".md", "docs/" + "laptop" + ".local/readme.md"):
        findings = scan("", path=value)
        assert any(f.rule == "M6" and f.line == 0 for f in findings)
        assert all(value not in f.render() for f in findings)
    amount = "$" + "12.34"
    assert scan(amount, literals={"id": {amount}})
    assert not scan(amount, literals=checks.literal_values(f'- amount: "{amount}"\n'))


def test_cli_lists_all_findings_without_git_or_private_lists(tmp_path):
    export = tmp_path / "export"
    export.mkdir()
    (export / "sample.md").write_text("date: " + "2025" + "-04-17\n" + "$" + "42,731.25\n")
    listing = tmp_path / "list"
    listing.write_text("sample.md\n")
    result = subprocess.run([sys.executable, str(ROOT / "tools/public_checks.py"),
                             "--root", str(export), "--list", str(listing)],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1 and not result.stderr
    assert "M6: 2" in result.stdout
    assert "M6 sample.md:1 date" in result.stdout and "M6 sample.md:2 money" in result.stdout
