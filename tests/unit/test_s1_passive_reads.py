"""S1 passive views and argument boundaries."""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


def test_t10_deadlines_and_malformed_item_do_not_hide_good_items():
    import items_view

    expected = {
        "": "",
        "bad": "",
        -2: "2d overdue",
        0: "due today",
        7: "7d",
        30: "30d",
        90: "90d",
        91: "due ",
    }
    for value, label in expected.items():
        text = value if isinstance(value, str) else (date.today() + timedelta(days=value)).isoformat()
        assert label in items_view._deadline_label(items_view._days_until(text), text)
    assert "due " in items_view._deadline_label(91)

    content = "\n".join(
        f"- id: OI-{index:03}\n  status: open\n  priority: P0\n"
        f"  description: Synthetic {index}\n  deadline: {value}\n"
        for index, value in enumerate(("", "not-a-date", *(
            (date.today() + timedelta(days=days)).isoformat() for days in (-2, 0, 7, 30, 90, 91)
        )), 1)
    )
    content += "\n- id: OI-999\n  status: open\n  priority: P0\n  description: [broken\n"
    items = items_view._parse_items(content)
    assert len(items) == 9
    for formatter in (items_view._format_standard, items_view._format_digest):
        output = formatter(items)
        assert "OI-008" in output
        assert "OI-999" in output and "malformed" in output.lower()
        assert "Synthetic 8" in output


def test_t09_items_never_write_metrics(tmp_path, monkeypatch, capsys):
    import items_view

    items = tmp_path / "items.md"
    items.write_text("- id: OI-001\n  status: open\n  priority: P0\n  description: Synthetic\n")
    metrics = tmp_path / "metrics.jsonl"
    monkeypatch.setattr(items_view, "_ITEMS_FILE", items)
    monkeypatch.setattr(items_view, "_OPERATION_METRICS", metrics, raising=False)
    monkeypatch.setattr(sys, "argv", ["items_view.py"])
    assert items_view.main() == 0
    assert "OI-001" in capsys.readouterr().out
    assert not metrics.exists()


@pytest.mark.parametrize(("script", "args"), [
    ("items_view.py", []),
    ("items_view.py", ["--quick"]),
    ("items_view.py", ["--format", "flash"]),
    ("items_view.py", ["--format", "digest"]),
    ("pipeline.py", ["--list"]),
    ("pipeline.py", ["--dry-run"]),
    ("pipeline.py", ["--health"]),
    ("preflight.py", ["--read-only"]),
    ("preflight.py", ["--read-only", "--advisory", "--json"]),
    ("handoff.py", ["verify"]),
    ("handoff.py", ["verify", "--passive"]),
    ("handoff.py", ["verify", "--read-only"]),
    ("lib/local_paths.py", ["--read-eligible", "--input", "synthetic.jsonl"]),
    ("stale_banner.py", ["--coverage-line"]),
])
def test_t09_passive_commands_no_writes_or_sockets(fixture_root, tmp_path, script, args):
    root = tmp_path / "fixture"
    (root / "state").mkdir(parents=True)
    (root / "config").mkdir()
    (root / "config" / "user_profile.yaml").write_text("{}\n")
    (root / "state" / "open_items.md").write_text(
        "- id: OI-001\n  status: open\n  priority: P0\n  description: Synthetic\n"
    )
    (root / "synthetic.jsonl").write_text("{}\n")
    launcher = tmp_path / "launcher.py"
    launcher.write_text("""
import os, runpy, sys
from pathlib import Path
script, root, *args = sys.argv[1:]
root = Path(root)
sys.path.insert(0, str(Path(script).parent if Path(script).parent.name != 'lib' else Path(script).parent.parent))
def audit(event, data):
    if event in {'open', 'os.mkdir', 'os.remove', 'os.rmdir', 'os.rename', 'os.link',
                 'os.symlink', 'os.chmod', 'os.truncate', 'os.utime', 'socket.__new__',
                 'socket.connect', 'socket.getaddrinfo', 'subprocess.Popen'}:
        if event == 'open':
            flags = data[2]
            if not (data[1] and any(x in data[1] for x in 'wax+') or
                    isinstance(flags, int) and flags & (1 | 2 | 8 | 64 | 256 | 512 | 1024)):
                return
        raise RuntimeError('PASSIVE EFFECT ' + event)
sys.addaudithook(audit)
if Path(script).name == 'items_view.py':
    import items_view
    items_view._ITEMS_FILE = root / 'state' / 'open_items.md'
if Path(script).name == 'preflight.py':
    import preflight
    preflight.ARTHA_DIR = str(root)
if Path(script).name == 'handoff.py':
    args += ['--root', str(root)]
if Path(script).name == 'stale_banner.py':
    args = ['--coverage', str(root / 'coverage.json'), '--health-check', str(root / 'health.md'), *args]
if 'synthetic.jsonl' in args:
    args[args.index('synthetic.jsonl')] = str(root / 'synthetic.jsonl')
sys.argv = [script, *args]
if Path(script).name == 'items_view.py':
    raise SystemExit(items_view.main())
runpy.run_path(script, run_name='__main__')
""")
    env = {**os.environ, "ARTHA_NO_REEXEC": "1", "ARTHA_LOCAL_DIR": str(root / "local"),
           "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
           "LOCALAPPDATA": str(tmp_path / "localapp")}
    result = subprocess.run(
        [sys.executable, str(launcher), str(fixture_root / "scripts" / script), str(root), *args],
        cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert "PASSIVE EFFECT" not in result.stderr
    assert result.returncode in (0, 1, 3, 20) or (
        script == "pipeline.py" and result.returncode == 2 and "registry not found" in result.stderr
    )
    assert result.stdout.strip() or result.stderr.strip()


@pytest.mark.parametrize(("script", "args"), [
    ("items_view.py", ["--form", "flash"]),
    ("items_view.py", ["--format", "flash", "--format", "digest"]),
    ("items_view.py", ["--quick", "--quick"]),
    ("items_view.py", ["--quick", "--format", "digest"]),
    ("pipeline.py", ["--sou", "gmail"]),
    ("pipeline.py", ["--source", "gmail", "--source", "calendar"]),
    ("pipeline.py", ["--since", "a", "--since", "b"]),
    ("pipeline.py", ["--health", "--connected"]),
    ("pipeline.py", ["--begin-publication", "--finish-publication"]),
    ("pipeline.py", ["--begin-publication", "--publication-target", "../outside.md"]),
    ("pipeline.py", ["--begin-publication", "--publication-target", "state/../outside.md"]),
    ("pipeline.py", ["--output", "../outside.jsonl"]),
    ("pipeline.py", ["--unknown"]),
    ("preflight.py", ["--read-on"]),
    ("preflight.py", ["--read-only", "--read-only"]),
    ("preflight.py", ["--read-only", "--fix"]),
    ("preflight.py", ["--connected", "--read-only"]),
    ("handoff.py", ["ver"]),
    ("handoff.py", ["verify", "--roo", "missing"]),
    ("handoff.py", ["verify", "--root", "a", "--root", "b"]),
    ("handoff.py", ["verify", "--passive", "--read-only"]),
    ("handoff.py", ["verify", "--owner-confirmed"]),
    ("handoff.py", ["seal", "--passive"]),
    ("local_paths.py", ["--read-elig"]),
    ("local_paths.py", ["--read-eligible", "--input", "a", "--input", "b"]),
])
def test_t15_strict_arguments_before_effects(fixture_root, tmp_path, script, args):
    if script == "local_paths.py":
        path = fixture_root / "scripts" / "lib" / script
    else:
        path = fixture_root / "scripts" / script
    if script == "pipeline.py" and args == ["--source", "gmail", "--source", "calendar"]:
        import pipeline

        assert pipeline._parse_args(args).sources == ["gmail", "calendar"]
        return
    env = {**os.environ, "ARTHA_NO_REEXEC": "1", "ARTHA_LOCAL_DIR": str(tmp_path / "local"),
           "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
           "LOCALAPPDATA": str(tmp_path / "localapp"),
           "PYTHONUTF8": "1"}
    result = subprocess.run(
        [sys.executable, "-B", str(path), *args], cwd=tmp_path, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert not (tmp_path / "local").exists()
