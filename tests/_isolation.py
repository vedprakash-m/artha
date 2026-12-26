"""Hermetic test bootstrap (WP-00, re-artha §11.7).

Imported first by ``tests/conftest.py``.  Everything here runs before any
Artha module is imported so that module-level ``Path.home()`` /
``expanduser`` lookups, credential reads and network clients resolve to
isolated, inert values.

Guarantees
----------
* ``HOME`` (and the Windows equivalents) point at a per-session temp dir, so
  ``~/.artha-local``, ``~/.artha-tokens`` and friends are never the real ones.
* Python keyring uses the null backend, including in child environments.
* Credential-shaped environment variables are removed.
* Non-loopback sockets and DNS lookups raise :class:`NetworkAccessError`
  unless the running test is marked ``network``.
* Known WorkIQ CLI and npx invocations are refused. This is not a general
  subprocess network sandbox.
* Production data directories inside the checkout are snapshotted so a test
  that mutates them fails the session (:class:`ProtectedSnapshot`).
"""
from __future__ import annotations

import hashlib
import ipaddress
import ntpath
import os
import re
import socket
import tempfile
from pathlib import Path

def install_credential_guard() -> None:
    """Keep Python child credentials inert and refuse direct WorkIQ processes."""
    import subprocess
    original = subprocess.Popen
    if getattr(original, '_artha_credential_guard', False):
        return
    class IsolatedPopen(original):
        _artha_credential_guard = True
        def __init__(self, *args, **kwargs):
            command = args[0] if args else kwargs.get('args')
            if isinstance(command, (list, tuple)) and command:
                executable = os.fsdecode(kwargs.get('executable') or command[0])
                parts = [os.fsdecode(part).lower() for part in command]
                program = ntpath.basename(executable).lower()
                is_workiq = program in {
                    'workiq', 'workiq.cmd', 'workiq.exe',
                } or any(
                    part == '@microsoft/workiq' or part.startswith('@microsoft/workiq@')
                    for part in parts
                ) or (
                    program in {'npx', 'npx.cmd', 'npx.exe'}
                    and any(part == 'workiq' or part.startswith('workiq@') for part in parts)
                )
            elif isinstance(command, (str, bytes, os.PathLike)):
                overridden = kwargs.get('executable')
                is_workiq = bool(overridden and ntpath.basename(os.fsdecode(overridden)).lower() in {
                    'workiq', 'workiq.cmd', 'workiq.exe',
                }) or bool(re.search(
                    r"""(?i)(?:@microsoft/workiq(?=@|[\s"']|$)|(?:^|[\\/\s"'])workiq(?:\.cmd|\.exe)?(?=@|[\s"']|$))""",
                    os.fsdecode(command),
                ))
            else:
                is_workiq = False
            if is_workiq:
                raise NetworkAccessError("WorkIQ subprocess blocked in tests; mock the provider")
            environment = dict(os.environ if kwargs.get('env') is None else kwargs['env'])
            environment['PYTHON_KEYRING_BACKEND'] = NULL_KEYRING
            kwargs['env'] = environment
            super().__init__(*args, **kwargs)
    subprocess.Popen = IsolatedPopen


REAL_HOME_ENV = "ARTHA_TEST_REAL_HOME"
NULL_KEYRING = "keyring.backends.null.Keyring"
PROTECTED_ROOTS = ("state", "briefings", "summaries", "tmp", "backups", "config")
# Files this large are compared by size + mtime only (hashing 800 MB per run is wasteful).
_HASH_LIMIT = 5 * 1024 * 1024

_CREDENTIAL_RE = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY|CREDENTIAL|AGE_KEY)",
    re.IGNORECASE,
)
# Variables that look like credentials by name but are harmless configuration.
_CREDENTIAL_ALLOW = {"ARTHA_PLAID_ENVIRONMENT"}


class NetworkAccessError(socket.gaierror):
    """Raised when a hermetic test attempts a real network operation.

    A ``gaierror`` (an ``OSError``) so production code sees what an offline
    machine produces and exercises its own offline handling, rather than
    crashing on a foreign exception type.
    """

    def __init__(self, message: str):
        super().__init__(socket.EAI_NONAME, message)


def looks_like_credential_env(name: str) -> bool:
    return name not in _CREDENTIAL_ALLOW and bool(_CREDENTIAL_RE.search(name))


def is_loopback_host(host: object) -> bool:
    if host is None or host == "":
        return True
    if isinstance(host, bytes):
        host = host.decode("ascii", "ignore")
    text = str(host).strip("[]")
    if text.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Environment isolation
# ---------------------------------------------------------------------------

_installed_home: Path | None = None


def isolate_environment() -> Path:
    """Redirect HOME, local dir, keyring and credentials. Idempotent."""
    global _installed_home
    if _installed_home is not None:
        return _installed_home

    os.environ.setdefault(REAL_HOME_ENV, os.path.expanduser("~"))
    home = Path(tempfile.mkdtemp(prefix="artha-test-home-")).resolve()
    for var in ("HOME", "USERPROFILE"):
        os.environ[var] = str(home)
    local_dir = home / ".artha-local"
    # Native Windows producers must create the protected DACL; mode bits are not equivalent.
    if os.name != "nt":
        local_dir.mkdir(mode=0o700, exist_ok=True)
        local_dir.chmod(0o700)
    os.environ["ARTHA_LOCAL_DIR"] = str(local_dir)
    os.environ["PYTHON_KEYRING_BACKEND"] = NULL_KEYRING
    os.environ["ARTHA_NO_REEXEC"] = "1"
    os.environ["ARTHA_TEST_MODE"] = "1"
    for name in [n for n in os.environ if looks_like_credential_env(n)]:
        del os.environ[name]
    _installed_home = home
    return home


# ---------------------------------------------------------------------------
# Network guard
# ---------------------------------------------------------------------------

_network_allowed = False
_guard_installed = False


def set_network_allowed(allowed: bool) -> None:
    global _network_allowed
    _network_allowed = allowed


def _address_host(address: object) -> object:
    if isinstance(address, tuple) and address:
        return address[0]
    return address


def install_network_guard() -> None:
    global _guard_installed
    if _guard_installed:
        return
    _guard_installed = True

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo
    real_gethostbyname = socket.gethostbyname

    def _check(host: object) -> None:
        if _network_allowed or is_loopback_host(host):
            return
        raise NetworkAccessError(f"real network access blocked in tests: {host!r}")

    def connect(self, address):  # type: ignore[no-untyped-def]
        if self.family != getattr(socket, "AF_UNIX", object()):
            _check(_address_host(address))
        return real_connect(self, address)

    def connect_ex(self, address):  # type: ignore[no-untyped-def]
        if self.family != getattr(socket, "AF_UNIX", object()):
            _check(_address_host(address))
        return real_connect_ex(self, address)

    def getaddrinfo(host, *args, **kwargs):  # type: ignore[no-untyped-def]
        _check(host)
        return real_getaddrinfo(host, *args, **kwargs)

    def gethostbyname(host):  # type: ignore[no-untyped-def]
        _check(host)
        return real_gethostbyname(host)

    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]
    socket.getaddrinfo = getaddrinfo  # type: ignore[assignment]
    socket.gethostbyname = gethostbyname  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# In-place run guard
# ---------------------------------------------------------------------------

WORKSPACE_MARKER = ".artha-test-workspace"
_HERMETIC_DIRS = ("tests/dev/", "tests/catchup_core/")
_TEMPLATE_PREFIXES = ("state/templates/", "state/learned_procedures/")
_LEGACY_STARTER_SHA256 = {
    "state/learned_procedures/README.md": "2508cf1aaa10265347bf81d1be3e84cca4eaacb9600ea24e4e2f5f4a18a76405",
    "state/templates/boundary.md": "4b3331250083f45c7f26e229eb51a58d83912c98b88e889e24ce4a753e06b0e1",
    "state/templates/business.md": "e28380eedf206d44ae9819588111dcfaf1c17bbee97827655c12591a53b9da65",
    "state/templates/calendar.md": "44c67f9fabfbda7f1963be62a29db7a3fa023595f2e189720fbf3b88c691ff49",
    "state/templates/career_search.md": "d4bab944f3bd38d3a3c4f1b57ddede62d7d8c33a4f47374108a78167ad3086bb",
    "state/templates/caregiving.md": "309a7dd35c459fe10069aaf79b92b5f6c3c4dc6b99de42f1e38cdface08e61db",
    "state/templates/comms.md": "90e2d8f836c105be24041d1a101df35991df49ca83e497d1332c96b034aea93b",
    "state/templates/community.md": "1fdcb98b9f2ba8073b9ad51ea9f1e5027119302f92fd93ff5ac5508207c8e8fb",
    "state/templates/decisions.md": "597ef44e23aa0c0bff006a249f0e18383fe6032b8e418c846df30e1480648391",
    "state/templates/digital.md": "89de0ff09b84104986a71b0412d75b28dab83aa119e74f1c8fd905fa500f1fe5",
    "state/templates/employment.md": "0d4a36c9a805850bd2e3f7398bcbeff4e7903914b318fd84d112921e62d9e479",
    "state/templates/goals.md": "e3a214a2e9efd5fc876319847f0dc3c124cc292c7949f0b62c084fd102bec374",
    "state/templates/health-check.md": "ae6897b2f7500734ffac047f484f8c66631695aeb20f9eb03a4839f4bef570dc",
    "state/templates/home.md": "c9f67d1862be44ce1c70ac02eefa586b2d27f2c4b4414cd6a5f900d183d7811d",
    "state/templates/kids.md": "82c4e94cf0a88684be3d0d07183b55c5f8c7775156a56fed6fd95f008ae3b48c",
    "state/templates/learning.md": "6a964310e16f39e9dc17d20057dbfa414e496cf7ec92d9004f207fb06da30cf0",
    "state/templates/memory.md": "7390a2a3f034889913977280f64436066ff57dc8b8bfb565f7e3129f6420f775",
    "state/templates/open_items.md": "03ee1ef03076c747f61129e36624079bbe0b22a31bee49a34958e217936aabb8",
    "state/templates/pets.md": "37c9c3d78b98199e7e2b126e3c5da530574d6b7df1c30970e0c52866c5f12ff8",
    "state/templates/pr_manager.md": "03cd3685bf0da3c0e9c7d2812031e5cc9be1e90447fe6977570cec729b095ac4",
    "state/templates/self_model.md": "4fe3e30dba91c6083e2b65c40d742e4e80df36c7669c353f9c566f039fd4f097",
    "state/templates/shopping.md": "f56038db336e03b185f6cc148188ac51a6933a96cc963c772477c996c61ef4b7",
    "state/templates/social.md": "32ecdea2c36945228d35fa8c27b12f6db387baa7d3bb1fb54cb753daa76580c4",
    "state/templates/travel.md": "301e04446a8670dcacaeb96957e8ab3fedd2c833e9728a33781ad86300d75de3",
    "state/templates/wellness.md": "775c735747b6207177b08fdb52deabffafd077a01c2d92d17a039f19fe31ea90",
    "state/templates/work-calendar.md": "ce821dd780a386f5bd35ddc9e06f44fa2301baf50fcc589336541b1eaeda80a0",
    "state/templates/work-comms.md": "c7d7005c4e693dab77a124dcd0bf1c0d36a1b3e28571260b8dfa736cf7c0ce1b",
    "state/templates/work-incidents.md": "4ca147d88c4377f26884d81b0f46bbc595fcacc5ab3729e62c38312bd74e0c70",
    "state/templates/work-notes.md": "4e91ebfb38479a43a7b4b5dfe48f15c147f3e97fb661f34cb08672d9e4fda327",
    "state/templates/work-people.md": "3dd91e8934a6e53f22ab213e44fb5f3468f67f79e01c5f6d17b188428526032e",
    "state/templates/work-products.md": "e364d9ffa8a34def650b2753cc5abe283fab40f61fb3d88320ab88759f3bf5e6",
    "state/templates/work-projects.md": "b23ff30ee2910735fd02e24f95f673a94794850bd49d442edea1ae9673edbaf7",
}


def _verified_legacy_starter(root: Path, path: Path, posix: str) -> bool:
    expected = _LEGACY_STARTER_SHA256.get(posix)
    if (not expected or path.absolute() != (root / posix).absolute()
            or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1):
        return False
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() == expected
    except OSError:
        return False


def live_data_present(root: Path) -> bool:
    """True when ``root`` holds live Artha data (anything beyond committed templates)."""
    root = Path(root)
    for rel in ("state", "briefings", "summaries", "tmp", "backups"):
        base = root / rel
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.name in (".gitkeep", ".DS_Store"):
                continue
            posix = path.relative_to(root).as_posix()
            if posix.startswith(_TEMPLATE_PREFIXES):
                if _verified_legacy_starter(root, path, posix):
                    continue
            return True
    return False


def inplace_run_allowed(root: Path, selected: list[str], environ: dict[str, str] | None = None) -> bool:
    """May this session run against ``root``?

    Allowed when: the root is an isolated workspace (marker), the owner opted in,
    only self-isolating suites are selected, or the checkout holds no live data
    (a CI checkout).  Everything else is refused: the legacy suite writes to the
    production data directories under the repository root.
    """
    environ = os.environ if environ is None else environ
    if (Path(root) / WORKSPACE_MARKER).exists() or environ.get("ARTHA_ALLOW_INPLACE_TESTS") == "1":
        return True
    if selected and all(s.replace("\\", "/").startswith(_HERMETIC_DIRS) for s in selected):
        return True
    return not live_data_present(root)


# ---------------------------------------------------------------------------
# Protected production-path snapshot
# ---------------------------------------------------------------------------

def _fingerprint(path: Path) -> tuple[int, int, str]:
    stat = path.stat()
    digest = ""
    if stat.st_size <= _HASH_LIMIT:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return (stat.st_size, stat.st_mtime_ns, digest)


class ProtectedSnapshot:
    """Fingerprint of production directories, to detect a test touching them."""

    def __init__(self, root: Path, rels: list[str], entries: dict[str, tuple[int, int, str]]):
        self.root = root
        self.rels = rels
        self.entries = entries

    @classmethod
    def take(cls, root: Path, rels: list[str] | tuple[str, ...]) -> "ProtectedSnapshot":
        root = Path(root)
        return cls(root, list(rels), cls._scan(root, list(rels)))

    @staticmethod
    def _scan(root: Path, rels: list[str]) -> dict[str, tuple[int, int, str]]:
        entries: dict[str, tuple[int, int, str]] = {}
        for rel in rels:
            base = root / rel
            if not base.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for name in filenames:
                    if name == ".DS_Store" or name.endswith(".pyc"):
                        continue
                    path = Path(dirpath) / name
                    try:
                        entries[path.relative_to(root).as_posix()] = _fingerprint(path)
                    except OSError:
                        continue
        return entries

    @staticmethod
    def _stat_scan(root: Path, rels: list[str]) -> dict[str, tuple[int, int]]:
        found: dict[str, tuple[int, int]] = {}
        for rel in rels:
            base = root / rel
            if not base.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for name in filenames:
                    if name == ".DS_Store" or name.endswith(".pyc"):
                        continue
                    path = Path(dirpath) / name
                    try:
                        info = path.stat()
                    except OSError:
                        continue
                    found[path.relative_to(root).as_posix()] = (info.st_size, info.st_mtime_ns)
        return found

    def stat_marker(self) -> dict[str, tuple[int, int]]:
        """Cheap size + mtime picture of the protected paths, for a check after every test module."""
        return self._stat_scan(self.root, self.rels)

    def stat_diff(self, before: dict[str, tuple[int, int]]) -> dict[str, list[str]]:
        now = self._stat_scan(self.root, self.rels)
        return {"modified": sorted(p for p in set(now) & set(before) if now[p] != before[p]),
                "deleted": sorted(set(before) - set(now)), "added": sorted(set(now) - set(before))}

    def diff(self) -> dict[str, list[str]]:
        now = self._scan(self.root, self.rels)
        before = self.entries
        added = sorted(set(now) - set(before))
        deleted = sorted(set(before) - set(now))
        modified = sorted(
            p for p in set(now) & set(before)
            if now[p][0] != before[p][0]
            or (now[p][2] and before[p][2] and now[p][2] != before[p][2])
            or (not now[p][2] and now[p][1] != before[p][1])
        )
        return {"modified": modified, "deleted": deleted, "added": added}


_AUDIT_HOOK_INSTALLED = False
_IS_WINDOWS = os.name == "nt"


def _strip_extended_path_prefix(path: str) -> str:
    if not _IS_WINDOWS:
        return path
    upper = path.upper()
    if upper.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if upper.startswith("\\\\?\\"):
        return path[4:]
    return path


def _normalize_allowed_roots(roots: tuple[object, ...]) -> tuple[str, ...]:
    return tuple(os.fspath(root) for root in roots)


def _same_file_path(path: str, targets: tuple[Path, ...]) -> bool:
    candidate = path
    for target in targets:
        target_text = os.fspath(target)
        textual_candidate = _strip_extended_path_prefix(candidate)
        textual_target = _strip_extended_path_prefix(target_text)
        if os.path.normpath(textual_candidate) == os.path.normpath(textual_target):
            return True
        try:
            if (os.path.exists(candidate) and os.path.exists(target_text)
                    and os.path.samefile(candidate, target_text)):
                return True
        except (OSError, ValueError):
            continue
    return False


def _resolve_real_path(path: str) -> str:
    try:
        return os.path.realpath(path)
    except OSError:
        return os.path.abspath(path)


def _is_allowed_auxiliary_path(
    path: str, xml_targets: tuple[Path, ...], separator: str,
) -> bool:
    normalized = os.path.normcase(_strip_extended_path_prefix(path))
    if (_same_file_path(path, xml_targets)
            or os.path.basename(normalized).startswith(".coverage")):
        return True
    parts = normalized.split(separator)
    return ".pytest_cache" in parts or "__pycache__" in parts


def _resolved_path_within_roots(path: str, roots: tuple[str, ...]) -> bool:
    exact = os.path.normpath(_strip_extended_path_prefix(path))
    candidate = Path(path)
    for root in roots:
        root_text = os.path.normpath(_strip_extended_path_prefix(str(root)))
        if exact == root_text or exact.startswith(root_text + os.sep):
            return True
        for current in (candidate, *candidate.parents):
            try:
                if os.path.samefile(current, root):
                    return True
            except (OSError, ValueError):
                continue
    return False


def install_write_audit_hook(
    allowed_roots: tuple[Path, ...] = (),
    *,
    allow_coverage_xml: tuple[Path, ...] = (),
) -> None:
    """Enforce in-process write containment via ``sys.addaudithook``.

    Intercepts Python I/O (``open`` in write/append/create/update modes,
    ``os.rename``/``os.replace``, ``os.mkdir``/``os.makedirs``) and raises
    ``PermissionError`` if the resolved target escapes allowed temporary or
    isolated workspace roots. Stdlib audit hooks do not confine arbitrary
    native binaries or child interpreters that do not install the hook.
    """
    global _AUDIT_HOOK_INSTALLED
    if _AUDIT_HOOK_INSTALLED:
        return
    _AUDIT_HOOK_INSTALLED = True

    import sys

    roots: list[Path] = []
    for base in (
        Path(tempfile.gettempdir()),
        *(Path(os.environ[k]) for k in ("TMPDIR", "TMP", "TEMP") if os.environ.get(k)),
        *allowed_roots,
    ):
        try:
            resolved = base.resolve()
        except OSError:
            resolved = base
        if resolved not in roots:
            roots.append(resolved)

    xml_targets = tuple(p.resolve() for p in allow_coverage_xml)
    _pathmod = os.path
    _sep = os.sep

    root_paths = _normalize_allowed_roots(tuple(roots))

    def _allowed_path(raw: object, cwd: str) -> bool:
        if isinstance(raw, int):
            return True
        if not isinstance(raw, (str, bytes, os.PathLike)):
            return True
        try:
            text = os.fsdecode(raw)
        except (TypeError, ValueError):
            return True
        # Device nodes only: /dev/shm is a writable filesystem and may hold the temp root.
        if (not text or text in {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"}
                or text.startswith("/dev/fd/") or text.upper() in {"NUL", "CON", "PRN"}):
            return True
        # logging.FileHandler makes os.devnull absolute: "\\.\nul" on Windows.
        device = text.replace("/", "\\").upper()
        if device.startswith(("\\\\.\\", "\\\\?\\")) and device[4:] in {"NUL", "CON", "PRN"}:
            return True
        joined = text if _pathmod.isabs(text) else _pathmod.join(cwd, text)
        resolved_path = _resolve_real_path(joined)
        if _is_allowed_auxiliary_path(resolved_path, xml_targets, _sep):
            return True
        return _resolved_path_within_roots(resolved_path, root_paths)

    def _audit_hook(event: str, args: tuple) -> None:
        cwd = os.getcwd()
        if event == "open" and len(args) >= 2:
            mode = str(args[1] or "")
            if any(ch in mode for ch in ("w", "a", "x", "+")) and not _allowed_path(args[0], cwd):
                raise PermissionError(f"Refusing write outside test workspace (open): {args[0]}")
        elif event == "os.rename" and len(args) >= 2:
            if len(args) >= 4 and (args[2] is not None or args[3] is not None):
                if not (_allowed_path(args[0], cwd) and _allowed_path(args[1], cwd)):
                    raise PermissionError(f"Refusing dir_fd rename outside test workspace: {args[:2]}")
            if not _allowed_path(args[0], cwd) or not _allowed_path(args[1], cwd):
                raise PermissionError(f"Refusing rename/replace outside test workspace: {args[:2]}")
        elif event in ("os.mkdir", "os.makedirs") and len(args) >= 1:
            if not _allowed_path(args[0], cwd):
                raise PermissionError(f"Refusing mkdir outside test workspace: {args[0]}")

    sys.addaudithook(_audit_hook)

