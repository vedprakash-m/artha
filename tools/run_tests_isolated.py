#!/usr/bin/env python3
"""Run the test suite against a clean copy of the checkout (re-artha §11.7).

Why: the pre-existing suite reads and writes ``state/``, ``briefings/``,
``tmp/`` and ``backups/`` under the repository root.  Run in place it modifies
live Artha data (observed: test briefings appended to the real
archive, a test checkpoint left in ``state/``).  This runner copies exactly what
CI would see — tracked files plus untracked-but-not-ignored files, with their
current working-tree content — into a temporary workspace with empty data
directories, and runs pytest there.

Usage: python tools/run_tests_isolated.py [--synthetic-only] [pytest args...]

The synthetic-only mode copies no live State Files; public templates under
``templates/state/`` remain available as test inputs. Legacy state templates
are a fallback for older checkouts.

Local-only private Work evidence (not shared CI or release authority):
    python tools/run_tests_isolated.py --private-work --evidence ABSOLUTE_NEW_JSON
Only the reviewed synthetic producer selection is permitted; its output is suppressed.
Add --diagnose to record numbered failing cases and predefined categories only.
Private verification also excludes every State File before fingerprinting or copying.
This is a cooperative isolated test workspace, not an OS or host sandbox.
"""
from __future__ import annotations

import os
import hashlib
import json
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

MARKER = ".artha-test-workspace"
# The owner creates this file on a computer where the tests must not run.
TESTS_BLOCKED = Path.home() / ".artha-local" / "tests-not-allowed-here"
EMPTY_DIRS = ("state", "state/career", "briefings", "summaries", "tmp", "backups", "scratch")
# Never copied even when tracked: live data directories keep only legacy template fallbacks.
_DATA_PREFIXES = ("briefings/", "summaries/", "tmp/", "backups/", "output/")
_STATE_KEEP = ("state/.gitkeep",)
_SYNTHETIC_STATE_KEEP = ("state/.gitkeep",)
_LEGACY_TEMPLATES = ("state/templates/", "state/learned_procedures/")
PRIVATE_WORK_TEST = "tests/work/test_work_publication_producers.py"
# Reviewed same-package imports of the synthetic producer selection. No directory copy.
PRIVATE_WORK_FILES = (
    "scripts/work_loop.py", "scripts/work_bootstrap.py", "scripts/work_warm_start.py",
    "scripts/work_domain_writers.py", "scripts/work_reader.py", "scripts/work_notes.py",
    "scripts/schemas/briefing_block.py", "scripts/lib/workiq_circuit_breaker.py",
    "scripts/work/__init__.py", "scripts/work/helpers.py", "scripts/work/briefing.py",
    "scripts/work/health.py", "scripts/work/decisions.py", "scripts/work/discovery.py",
    "scripts/work/meetings.py", "scripts/work/career.py", "scripts/work/narrative.py",
    "scripts/work/reflect.py", "scripts/work/reflect_ingest.py", "scripts/work/ado_snapshot.py",
    "scripts/work/regenerate_reflections.py",
    "scripts/work/daily.py", "scripts/work/compaction_manifest.py",
    "scripts/work/reflection_key.py", "scripts/work/sweep.py", "scripts/work/scoring.py",
    "scripts/work/reconcile.py", PRIVATE_WORK_TEST,
)
_DIAGNOSTIC_ENV = "ARTHA_PRIVATE_WORK_DIAGNOSTICS"
_DIAGNOSTIC_SCHEMA = "artha.private-work-diagnostic.v1"
_DIAGNOSTIC_KINDS = frozenset({
    "assertion", "missing-file", "permission", "timeout", "import",
    "network-guard", "os-error", "other",
})
_DIAGNOSTIC_CATEGORIES = frozenset(
    f"{phase}-{kind}" for phase in ("setup", "call", "teardown") for kind in _DIAGNOSTIC_KINDS
)
_DIAGNOSTIC_LIMIT = 128 * 1024


def _no_links(path: Path, *, allow_missing_leaf: bool = False) -> os.stat_result | None:
    leaf = None
    for parent in (path, *path.parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            if parent == path and allow_missing_leaf:
                continue
            raise
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("linked path refused")
        if parent == path:
            leaf = info
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("non-directory ancestor")
    return leaf


def _source_hash(root: Path, rel: str) -> str:
    relative = Path(rel)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("unsafe source path")
    path = root / relative
    info = _no_links(path, allow_missing_leaf=True)
    if info is None or not stat.S_ISREG(info.st_mode):
        raise ValueError("missing source")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _private_manifest(root: Path) -> dict[str, str]:
    public = [
        rel for rel in _git_files(root, _git_env())
        if _wanted(rel, synthetic_only=True, private_work=True)
    ]
    return {rel: _source_hash(root, rel) for rel in sorted(set(public) | set(PRIVATE_WORK_FILES))}


def _check_sources(root: Path, manifest: dict[str, str]) -> None:
    for rel, digest in manifest.items():
        if _source_hash(root, rel) != digest:
            raise ValueError("changed source")


def _build_private_workspace(root: Path, dest: Path, manifest: dict[str, str]) -> None:
    _check_sources(root, manifest)
    build_workspace(root, dest, synthetic_only=True, private_work=True)
    for rel in PRIVATE_WORK_FILES:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, target)
    _check_sources(root, manifest)
    _check_sources(dest, manifest)
    copied = {path.relative_to(dest).as_posix() for path in dest.rglob("*") if path.is_file()}
    if copied != set(manifest) | {MARKER}:
        raise ValueError("unfingerprinted copied source")


def _outside_sync(path: Path, root: Path) -> None:
    if not path.is_absolute() or ".." in path.parts or str(path).startswith("\\\\"):
        raise ValueError("unsafe local destination")
    resolved = path.resolve()
    if resolved.is_relative_to(root.resolve()):
        raise ValueError("destination inside checkout")
    # Cloud sync folder names are detection markers, not account identifiers.
    if any(part.casefold() == "cloudstorage" or part.casefold().startswith("onedrive")
           for part in resolved.parts):
        raise ValueError("synced evidence destination")
    for key, value in os.environ.items():
        if key.casefold() in {"onedrive", "onedriveconsumer", "onedrivecommercial"} and value:
            sync_root = Path(value)
            if not sync_root.is_absolute():
                raise ValueError("invalid sync root")
            if resolved.is_relative_to(sync_root.resolve()):
                raise ValueError("synced evidence destination")


def _evidence_path(path: Path, root: Path) -> Path:
    if path.suffix != ".json" or ":" in path.name:
        raise ValueError("unsafe evidence destination")
    _outside_sync(path, root)
    try:
        info = _no_links(path, allow_missing_leaf=True)
    except FileNotFoundError as exc:
        raise ValueError("missing evidence parent") from exc
    if info is not None:
        raise ValueError("unsafe evidence destination")
    resolved = path.resolve()
    return resolved


def _remove_workspace(workspace: Path) -> None:
    if os.name == "nt":
        name = str(workspace)
        if not name.startswith("\\\\?\\"):
            name = "\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name
        workspace = Path(name)

        def remove_read_only_file(function, path, error):
            exc = error[1]
            if function is not os.unlink or not isinstance(exc, PermissionError):
                raise exc
            info = os.lstat(path)
            if (not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or info.st_mode & stat.S_IWRITE):
                raise exc
            os.chmod(path, info.st_mode | stat.S_IWRITE)
            function(path)

        shutil.rmtree(workspace, onerror=remove_read_only_file)
    else:
        shutil.rmtree(workspace)


def _read_private_diagnostics(path: Path) -> list[dict[str, str]]:
    info = _no_links(path)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("invalid private diagnostic")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)):
            raise ValueError("changed private diagnostic")
        raw = stream.read(_DIAGNOSTIC_LIMIT + 1)
        finished = os.fstat(stream.fileno())
    if (len(raw) > _DIAGNOSTIC_LIMIT or finished.st_size != len(raw)
            or (opened.st_size, opened.st_mtime_ns) != (finished.st_size, finished.st_mtime_ns)):
        raise ValueError("invalid private diagnostic size")
    value = json.loads(raw.decode("utf-8"))
    if (not isinstance(value, dict) or set(value) != {"schema", "failures"}
            or value["schema"] != _DIAGNOSTIC_SCHEMA or not isinstance(value["failures"], list)):
        raise ValueError("invalid private diagnostic format")
    failures = value["failures"]
    for failure in failures:
        if not isinstance(failure, dict) or set(failure) != {"case", "category"}:
            raise ValueError("invalid private diagnostic entry")
        case, category = failure["case"], failure["category"]
        if not isinstance(case, str) or not isinstance(category, str):
            raise ValueError("invalid private diagnostic entry")
        valid_test = bool(re.fullmatch(r"CASE-[0-9]{4}", case)) and case != "CASE-0000"
        if not ((valid_test and category in _DIAGNOSTIC_CATEGORIES)
                or (case == "COLLECTION" and category == "collection-error")
                or (case == "SESSION" and category == "session-error")):
            raise ValueError("unapproved private diagnostic entry")
    return failures


def pytest_configure(config) -> None:
    """Register only when explicitly loaded by the private diagnostic runner."""
    destination = os.environ.get(_DIAGNOSTIC_ENV)
    if not destination:
        return
    import pytest

    class PrivateDiagnostics:
        def __init__(self) -> None:
            self.cases = {}
            self.failures = []

        @pytest.hookimpl(trylast=True)
        def pytest_collection_modifyitems(self, items) -> None:
            if len(items) > 9999:
                raise pytest.UsageError("private diagnostic case limit exceeded")
            def source_order(entry):
                index, item = entry
                location = getattr(item, "location", None)
                nodeid = getattr(item, "nodeid", "")
                if isinstance(location, tuple) and len(location) >= 2 and isinstance(location[0], str) and isinstance(location[1], int):
                    return (0, location[0], location[1], str(nodeid), index)
                return (1, "", index, str(nodeid), index)
            ordered = sorted(enumerate(items), key=source_order)
            self.cases = {item: f"CASE-{index:04d}" for index, (_, item) in enumerate(ordered, 1)}

        def pytest_collectreport(self, report) -> None:
            if report.failed:
                self.failures.append({"case": "COLLECTION", "category": "collection-error"})

        @pytest.hookimpl(hookwrapper=True)
        def pytest_runtest_makereport(self, item, call):
            outcome = yield
            if not outcome.get_result().failed:
                return
            case = self.cases.get(item)
            if case is None or call.when not in {"setup", "call", "teardown"}:
                self.failures.append({"case": "SESSION", "category": "session-error"})
                return
            error = call.excinfo.value if call.excinfo is not None else None
            isolation = sys.modules.get("_isolation")
            network_guard = getattr(isolation, "NetworkAccessError", None)
            if isinstance(network_guard, type) and isinstance(error, network_guard):
                kind = "network-guard"
            elif isinstance(error, (AssertionError, pytest.fail.Exception)):
                kind = "assertion"
            elif isinstance(error, FileNotFoundError):
                kind = "missing-file"
            elif isinstance(error, PermissionError):
                kind = "permission"
            elif isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
                kind = "timeout"
            elif isinstance(error, ImportError):
                kind = "import"
            elif isinstance(error, OSError):
                kind = "os-error"
            else:
                kind = "other"
            self.failures.append({"case": case, "category": f"{call.when}-{kind}"})

        def pytest_internalerror(self) -> None:
            self.failures.append({"case": "SESSION", "category": "session-error"})

        @pytest.hookimpl(trylast=True)
        def pytest_sessionfinish(self, session) -> None:
            if session.exitstatus and not self.failures:
                self.failures.append({"case": "SESSION", "category": "session-error"})
            self.failures.sort(key=lambda entry: (0, int(entry["case"][5:]))
                               if re.fullmatch(r"CASE-[0-9]{4}", entry["case"]) else (1, 0))
            with Path(destination).open("x", encoding="utf-8") as stream:
                json.dump({"schema": _DIAGNOSTIC_SCHEMA, "failures": self.failures}, stream)

    config.pluginmanager.register(PrivateDiagnostics(), "artha-private-work-diagnostics")


def verify_private_work(root: Path, evidence: Path, args: list[str], *, diagnose: bool = False) -> int:
    """Run only synthetic private tests; never persist or echo pytest output."""
    workspace = None
    record = None
    try:
        evidence = _evidence_path(evidence, root)
        args = args or [PRIVATE_WORK_TEST, "-q", "--tb=short"]
        normalized = [Path(arg).as_posix() for arg in args]
        allowed = {PRIVATE_WORK_TEST, "-q", "--tb=short"}
        if normalized.count(PRIVATE_WORK_TEST) != 1 or any(arg not in allowed for arg in normalized):
            raise ValueError("unreviewed pytest arguments")
        manifest = _private_manifest(root)
        executable = Path(sys.executable)
        command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider"]
        if diagnose:
            command.extend(["-p", "tools.run_tests_isolated"])
        command.extend(args)
        record = {
            "schema": "artha.private-work-verification.v1",
            "scope": "local-synthetic-only",
            "isolation": "cooperative-test-workspace-not-host-sandbox",
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "sources": manifest,
            "private_sources": list(PRIVATE_WORK_FILES),
            "pytest_args": args,
            "command": [executable.name, *command[1:]],
            "runtime": {
                "python_version": sys.version,
                "implementation": platform.python_implementation(),
                "executable_name": executable.name,
                "executable_sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
                "system": platform.system(), "release": platform.release(),
                "version": platform.version(), "machine": platform.machine(),
            },
            "outcome": "refused",
            "returncode": None,
        }
        workspace_parent = Path(tempfile.gettempdir())
        _outside_sync(workspace_parent, root)
        info = _no_links(workspace_parent)
        if info is None or not stat.S_ISDIR(info.st_mode):
            raise ValueError("invalid private workspace parent")
        workspace = Path(tempfile.mkdtemp(prefix="artha-private-", dir=workspace_parent))
        _outside_sync(workspace, root)
        _no_links(workspace)
        dest = workspace / "checkout"
        _build_private_workspace(root, dest, manifest)
        env = _test_env(workspace)
        # Environment-supplied pytest options would invalidate the exact selection.
        env.pop("PYTEST_ADDOPTS", None)
        env.pop("PYTEST_PLUGINS", None)
        env.pop(_DIAGNOSTIC_ENV, None)
        diagnostic = None
        if diagnose:
            diagnostic_root = Path(tempfile.mkdtemp(
                prefix="artha-private-diagnostics-", dir=Path(env["TEMP"]),
            ))
            _no_links(diagnostic_root)
            diagnostic = diagnostic_root / "diagnostics.json"
            env[_DIAGNOSTIC_ENV] = str(diagnostic)
        result = subprocess.run(
            command, cwd=str(dest), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        record["returncode"] = result.returncode
        _check_sources(root, manifest)
        _check_sources(dest, manifest)
        if diagnose:
            assert diagnostic is not None
            failures = _read_private_diagnostics(diagnostic)
            if (result.returncode == 0) != (not failures):
                raise ValueError("inconsistent private diagnostic")
            record["diagnostics"] = failures
        record["outcome"] = "passed" if result.returncode == 0 else "failed"
        exit_code = result.returncode
    except (OSError, ValueError, RuntimeError):
        exit_code = 2
        print("private Work verification refused; no test output disclosed", file=sys.stderr)
    finally:
        if workspace is not None:
            try:
                _remove_workspace(workspace)
            except OSError:
                exit_code = 2
                if record is not None:
                    record["outcome"] = "cleanup-failed"
                print("private Work workspace cleanup failed; private source may remain in owned workspace",
                      file=sys.stderr)
    if record is not None:
        try:
            record["verification_exitcode"] = exit_code
            record["finished_utc"] = datetime.now(timezone.utc).isoformat()
            _evidence_path(evidence, root)
            with evidence.open("x", encoding="utf-8") as stream:
                json.dump(record, stream, sort_keys=True, indent=2)
                stream.write("\n")
        except (OSError, ValueError):
            print("private Work evidence destination refused", file=sys.stderr)
            return 2
    return exit_code


def _git_files(root: Path, env: dict[str, str]) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-co", "--exclude-standard", "-z"],
        cwd=str(root), capture_output=True, env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {result.stderr.decode(errors='replace').strip()}")
    return [p for p in result.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def _synthetic_path_parts(rel: str) -> tuple[str, ...] | None:
    if PureWindowsPath(rel).drive or PureWindowsPath(rel).root:
        return None
    parts = []
    for component in rel.replace("\\", "/").split("/"):
        component = component.casefold()
        component = component.rstrip(" ")
        if component in ("", "."):
            continue
        if component == "..":
            if not parts:
                return None
            parts.pop()
            continue
        component = component.rstrip(".").rstrip(" ")
        if component in ("", "."):
            continue
        if component == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(component)
    return tuple(parts)


def _wanted(rel: str, *, synthetic_only: bool = False, private_work: bool = False,
            root: Path | None = None) -> bool:
    if private_work:
        parts = _synthetic_path_parts(rel)
        if parts is None or (parts and parts[0] == "state"):
            return False
    if synthetic_only:
        parts = _synthetic_path_parts(rel)
        normalized = "/".join(parts) if parts is not None else None
        allowed_state = normalized is not None and any(
            normalized == prefix.rstrip("/") or normalized.startswith(prefix)
            for prefix in _SYNTHETIC_STATE_KEEP
        )
        if root is not None and normalized is not None and normalized.startswith("state/templates/"):
            allowed_state = not (root / "templates" / "state" / normalized.removeprefix("state/templates/")).exists()
        if parts is None or (parts and parts[0] == "state" and not allowed_state):
            return False
    if rel.startswith(_DATA_PREFIXES):
        return rel.endswith(".gitkeep")
    if rel.startswith("state/"):
        if root is not None and rel.startswith(_LEGACY_TEMPLATES):
            if rel.startswith("state/templates/"):
                return not (root / "templates" / "state" / rel.removeprefix("state/templates/")).exists()
            return not (root / "templates" / "learned_procedures" / rel.removeprefix("state/learned_procedures/")).exists()
        return rel.startswith(_STATE_KEEP)
    return not rel.startswith((".git/", ".venv/", ".archive/"))


def build_workspace(
    root: Path, dest: Path, env: dict[str, str] | None = None, *, synthetic_only: bool = False,
    private_work: bool = False,
) -> int:
    env = env or _git_env()
    dest.mkdir(parents=True, exist_ok=True)
    pairs: list[tuple[Path, Path]] = []
    for rel in _git_files(root, env):
        if not _wanted(rel, synthetic_only=synthetic_only, private_work=private_work, root=root):
            continue
        src = root / rel
        if synthetic_only:
            info = _no_links(src, allow_missing_leaf=True)
            if info is None or not stat.S_ISREG(info.st_mode):
                continue
        elif not src.is_file():
            continue
        pairs.append((src, dest / rel))
    for parent in sorted({target.parent for _, target in pairs}):
        parent.mkdir(parents=True, exist_ok=True)
    if pairs:
        workers = min(16, max(4, (os.cpu_count() or 2) * 2))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for _ in pool.map(lambda pair: shutil.copy2(pair[0], pair[1]), pairs):
                pass
    for name in EMPTY_DIRS:
        if private_work and name.startswith("state/"):
            continue
        (dest / name).mkdir(exist_ok=True)
    (dest / "briefings" / "career").mkdir(parents=True, exist_ok=True)
    (dest / MARKER).write_text("isolated test workspace — safe to delete\n")
    return len(pairs)


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    clt = Path("/Library/Developer/CommandLineTools")
    if sys.platform == "darwin" and (clt / "usr/bin/git").exists():
        env.setdefault("DEVELOPER_DIR", str(clt))
    return env


def _test_env(dest: Path) -> dict[str, str]:
    env = _git_env()
    env["ARTHA_NO_REEXEC"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    test_temp = dest / ("t" if os.name == "nt" else ".pytest-tmp")
    test_temp.mkdir(parents=True, exist_ok=True)
    for key in ("TMP", "TEMP", "TMPDIR"):
        env[key] = str(test_temp)
    return env


def normalize_coverage_xml(report: Path, checkout: Path, origin: Path) -> int:
    tree = ET.parse(report)
    sources = tree.findall("./sources/source")
    if not sources:
        raise ValueError(f"coverage XML has no sources: {report}")
    windows = PureWindowsPath(str(checkout)).is_absolute()
    source_root = (PureWindowsPath(str(checkout.resolve())) if os.name == "nt"
                   else PureWindowsPath(str(checkout)) if windows else checkout.resolve())
    replacements = []
    for source in sources:
        if not source.text or not source.text.strip():
            raise ValueError(f"coverage XML has an empty source: {report}")
        path = PureWindowsPath(source.text) if windows else Path(source.text)
        if not path.is_absolute():
            path = source_root / path
        if windows and os.name == "nt":
            path = PureWindowsPath(str(Path(path).resolve()))
        elif not windows:
            path = path.resolve()
        relative = path.relative_to(source_root)
        if ".." in relative.parts:
            raise ValueError(f"coverage source escapes checkout: {source.text}")
        replacements.append((source, (origin / Path(*relative.parts)).as_posix()))
    for source, replacement in replacements:
        source.text = replacement
    tree.write(report, encoding="utf-8", xml_declaration=True)
    return len(replacements)


_LOCAL_WORK_SUFFIXES = {".py", ".yaml", ".yml", ".json", ".md", ".sql"}
_LOCAL_WORK_CONFIG = {
    "config/reflect-protocol.md",
    "config/work_connector_policy.yaml",
    "config/kb_service_scope.yaml",
}


def _copy_local_work_overlay(root: Path, dest: Path) -> int:
    """Copy local-only Work scripts and tests into an isolated disposable workspace."""
    copied = 0
    for rel_dir in ("config", "scripts", "tests/lib", "tests/work"):
        base = root / rel_dir
        if not base.is_dir() or base.is_symlink():
            continue
        for src in sorted(base.rglob("*")):
            if src.is_symlink() or not src.is_file():
                continue
            if any(part in {"__pycache__", ".pytest_cache"} for part in src.parts):
                continue
            if src.suffix.lower() not in _LOCAL_WORK_SUFFIXES:
                continue
            rel = src.relative_to(root)
            if rel.parts[0] == "config" and rel.as_posix() not in _LOCAL_WORK_CONFIG:
                continue
            if rel.as_posix() == "tests/work/_pytest_results.txt":
                continue
            target = dest / rel
            if target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
            copied += 1
    return copied


def _strip_collection_noise(args: list[str]) -> list[str]:
    """Keep target paths and selection/split flags when exporting node IDs."""
    out: list[str] = []
    skip_next = False
    value_flags = {"-n", "--numprocesses", "--cov", "--cov-report", "--cov-config",
                   "--cov-fail-under", "--tb", "--durations", "--maxfail", "-o"}
    for idx, arg in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if arg in {"-q", "--quiet", "-v", "--verbose", "--cov-branch", "--cov-append"}:
            continue
        if arg in value_flags:
            skip_next = True
            continue
        if any(arg.startswith(p) for p in ("--cov=", "--cov-report=", "--cov-config=",
                                           "--cov-fail-under=", "--tb=", "--durations=",
                                           "-n", "--numprocesses=")):
            continue
        out.append(arg)
    return out


def _export_nodeids(dest: Path, env: dict[str, str], args: list[str], out_path: Path) -> None:
    """Record selected test node IDs from the isolated workspace before cleanup."""
    collect_args = _strip_collection_noise(args)
    res = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--collect-only", "-q", *collect_args],
        cwd=str(dest), env=env, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    nodeids = [
        line.strip() for line in res.stdout.splitlines()
        if "::" in line and not line.lstrip().startswith(("[", "=", "-", "<"))
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(nodeids) + ("\n" if nodeids else ""), encoding="utf-8")


def _export_coverage(dest: Path, env: dict[str, str], out_path: Path) -> None:
    """Combine any shard .coverage.* files inside ``dest`` and copy out before cleanup."""
    cov_file = dest / ".coverage"
    if not cov_file.is_file() or list(dest.glob(".coverage.*")):
        subprocess.run(
            [sys.executable, "-m", "coverage", "combine", "--keep"],
            cwd=str(dest), env=env, check=False, capture_output=True,
        )
    if not cov_file.is_file():
        raise FileNotFoundError(f"coverage data file was not produced in {dest}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cov_file, out_path)


def _xml_reports(args: list[str], checkout: Path) -> list[Path]:
    reports = []
    for index, arg in enumerate(args):
        if arg == "--cov-report" and index + 1 < len(args):
            value = args[index + 1]
        elif arg.startswith("--cov-report="):
            value = arg.split("=", 1)[1]
        else:
            continue
        if value == "xml" or value.startswith("xml:"):
            path = Path(value[4:] if value.startswith("xml:") else "coverage.xml")
            reports.append(path if path.is_absolute() else checkout / path)
    return list(dict.fromkeys(reports))


def main(argv: list[str]) -> int:
    if TESTS_BLOCKED.exists():
        print(f"Artha tests are blocked on this computer ({TESTS_BLOCKED}). "
              "Run them on GitHub or another computer. Only the owner removes this block.", file=sys.stderr)
        return 3
    root = Path(__file__).resolve().parent.parent
    if "--diagnose" in argv and "--private-work" not in argv:
        print("--diagnose requires --private-work", file=sys.stderr)
        return 2
    if "--private-work" in argv and "--synthetic-only" in argv:
        print("--private-work and --synthetic-only cannot be combined", file=sys.stderr)
        return 2
    if "--private-work" in argv:
        if "--local-work" in argv:
            print("--private-work and --local-work cannot be combined", file=sys.stderr)
            return 2
        if len(argv) < 3 or argv[:2] != ["--private-work", "--evidence"]:
            print("usage: --private-work --evidence ABSOLUTE_NEW_JSON [--diagnose] [reviewed pytest args]",
                  file=sys.stderr)
            return 2
        if argv[3:].count("--diagnose") > 1:
            print("--diagnose may be supplied only once", file=sys.stderr)
            return 2
        if "--diagnose" in argv[3:]:
            return verify_private_work(root, Path(argv[2]),
                                       [arg for arg in argv[3:] if arg != "--diagnose"], diagnose=True)
        return verify_private_work(root, Path(argv[2]), argv[3:])

    synthetic_only = False
    local_work = False
    export_cov: Path | None = None
    export_nodes: Path | None = None
    args: list[str] = []
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--synthetic-only":
            if synthetic_only or local_work:
                print("usage: [--synthetic-only] [pytest args...]", file=sys.stderr)
                return 2
            synthetic_only = True
        elif arg == "--local-work":
            if local_work or synthetic_only or "--evidence" in argv:
                print("--local-work cannot be combined with --synthetic-only or --evidence", file=sys.stderr)
                return 2
            local_work = True
        elif arg == "--export-coverage":
            if idx + 1 >= len(argv):
                print("--export-coverage requires a path", file=sys.stderr)
                return 2
            export_cov = Path(argv[idx + 1]).resolve()
            idx += 1
        elif arg == "--export-nodeids":
            if idx + 1 >= len(argv):
                print("--export-nodeids requires a path", file=sys.stderr)
                return 2
            export_nodes = Path(argv[idx + 1]).resolve()
            idx += 1
        else:
            args = argv[idx:]
            break
        idx += 1

    if local_work:
        if os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"} or os.environ.get("GITHUB_ACTIONS"):
            print("ERROR: --local-work is local-only and refuses CI environments", file=sys.stderr)
            return 2
        if not (root / "tests" / "work").is_dir():
            print("ERROR: tests/work/ is not present on this machine", file=sys.stderr)
            return 2

    workspace = Path(tempfile.mkdtemp(prefix="" if os.name == "nt" else "artha-ws-"))
    dest = workspace / "checkout"
    try:
        copied = build_workspace(root, dest, synthetic_only=synthetic_only)
        if local_work:
            copied += _copy_local_work_overlay(root, dest)
        (dest / "state" / "career").mkdir(parents=True, exist_ok=True)
        mode = " local-work" if local_work else (" synthetic-only" if synthetic_only else "")
        print(f"isolated{mode} workspace: {dest} ({copied} files)", file=sys.stderr)
        if not args:
            args = ["tests/work", "tests/lib", "-n", "auto", "-q", "--tb=short"] if local_work else [
                "tests", "-q", "--tb=short"
            ]
        env = _test_env(workspace)
        reports = _xml_reports(args, dest)
        before = {path: path.stat() if path.exists() else None for path in reports}
        if export_nodes is not None:
            _export_nodeids(dest, env, args, export_nodes)
        if os.name == "nt":
            boundary = args.index("--") if "--" in args else len(args)
            if not any(arg == "--basetemp" or arg.startswith("--basetemp=") for arg in args[:boundary]):
                args = [*args[:boundary], f"--basetemp={env['TMP']}", *args[boundary:]]
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *args],
            cwd=str(dest), env=env,
        )
        for report in reports:
            if report.exists() and report.stat() != before[report]:
                normalize_coverage_xml(report, dest, root)
        if export_cov is not None:
            _export_coverage(dest, env, export_cov)
        if "--store-durations" in args and (dest / ".test_durations").is_file():
            shutil.copy2(dest / ".test_durations", root / ".test_durations")
        return result.returncode
    finally:
        _remove_workspace(workspace)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
