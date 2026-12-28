import shutil
import subprocess
import sys
from pathlib import Path


def test_spec_drift_checks_the_checkout_without_git(tmp_path):
    source = Path(__file__).resolve().parents[2] / "tools/check_spec_drift.py"
    tool = tmp_path / "tools" / source.name
    tool.parent.mkdir()
    shutil.copyfile(source, tool)
    command = [sys.executable, str(tool)]

    absent = subprocess.run(command, capture_output=True, text=True, check=True)
    assert absent.stdout.strip() == "Canonical specs not present; skipped."

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "present.py").write_text(
        'def available(): pass\nclass AvailableClass: pass\n'
        'parser.add_argument("--available")\n'
        'for action in ("check", "read"):\n'
        '    parser.add_argument(f"--{action}-archive")\n'
        '# def missing(): pass\n',
        encoding="utf-8",
    )
    specs = tmp_path / "specs"
    specs.mkdir()
    (specs / "artha-prd.md").write_text(
        "# Current\n"
        "`scripts/present.py`, `available()`, `AvailableClass` and `--available`.\n"
        "`tools/present.py`, `missing()`, `MissingClass` and `--missing`.\n"
        "`scripts/work/addon_sample.py` and `scripts/missing.py`.\n"
        "## Retired route\n\n> **Status: retired.**\n"
        "`scripts/retired.py` and `--retired`.\n"
        "## Not built\n\n> **Status: not built.**\n"
        "`scripts/unbuilt.py`.\n"
        "## History\n`--historic`.\n"
        "## More current details\n"
        "Use `--check-archive` and `shutil.copy2()`.\n"
        "There is no `scripts/previous.py`.\n"
        "The file `scripts/addon_sample.py` is optional; `scripts/sample.py` is required.\n",
        encoding="utf-8",
    )
    result = subprocess.run(command, cwd=tool.parent, capture_output=True, text=True)
    assert result.returncode == 1
    assert set(result.stdout.splitlines()) == {
        "specs/artha-prd.md:3: tools/present.py",
        "specs/artha-prd.md:3: missing()",
        "specs/artha-prd.md:3: MissingClass",
        "specs/artha-prd.md:3: --missing",
        "specs/artha-prd.md:4: scripts/missing.py",
        "specs/artha-prd.md:18: scripts/sample.py",
    }
