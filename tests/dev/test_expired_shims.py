"""Expired imports must point at their real modules."""
from pathlib import Path
import ast
import subprocess
import sys


def test_expired_shim_files_are_absent():
    root = Path(__file__).resolve().parents[2]
    for name in ("metrics", "context_scrubber", "context_classifier", "metrics_writer",
                 "metrics_digest", "agent_heartbeat", "signal_scorer"):
        assert not (root / "scripts" / "lib" / f"{name}.py").exists()
    assert not (root / "scripts" / "vault_guard.py").exists()


def test_real_modules_expose_expired_shim_names():
    from lib import agent_health, context_guard, metrics_analysis, metrics_collection
    import vault

    assert agent_health.AgentHeartbeat and agent_health.HealthAlert
    assert context_guard.ContextScrubber and context_guard.ContextTier
    assert metrics_analysis.run_digest and metrics_analysis.partition_signals
    assert metrics_collection.CatchUpMetrics and metrics_collection.write_invocation_trace
    assert vault.check_file_readable and vault.check_all_sensitive


def test_no_expired_imports_in_scripts():
    root = Path(__file__).resolve().parents[2]
    names = {"vault_guard", "metrics", "context_scrubber", "context_classifier", "metrics_writer",
             "metrics_digest", "agent_heartbeat", "signal_scorer"}
    for path in (root / "scripts").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                parts = node.module.split(".")
                assert not (parts[0] in names or (parts[0] == "lib" and parts[-1] in names)), path
                if node.module == "lib":
                    assert not (names & {alias.name for alias in node.names}), path
            elif isinstance(node, ast.Import):
                assert not any(alias.name in names or alias.name.startswith("lib.") and
                               alias.name.split(".")[-1] in names for alias in node.names), path
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "import_module":
                if node.args and isinstance(node.args[0], ast.Constant):
                    value = str(node.args[0].value)
                    assert value not in names and not (value.startswith("lib.") and value.split(".")[-1] in names), path


def test_signal_scorer_calibration_smoke(tmp_path):
    root = Path(__file__).resolve().parents[2]
    script = root / "scripts" / "eval" / "signal_scorer_calibration.py"
    (tmp_path / "briefings").mkdir()
    (tmp_path / "briefings" / "2026-12-01.md").write_text(
        "---\ndate: 2026-12-01\n---\n- Synthetic signal\n", encoding="utf-8")
    command = ("import runpy, sys; from pathlib import Path; "
               "module=runpy.run_path(sys.argv[1]); result=module['run_calibration'](Path(sys.argv[2])); "
               "assert result['total_signals_extracted'] == 1")
    result = subprocess.run([sys.executable, "-X", "utf8", "-c", command, str(script), str(tmp_path)],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
