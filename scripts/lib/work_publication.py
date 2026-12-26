"""Work producer publication adapter (WP-18 local Work protocol).

Before explicit enrollment every helper runs the caller's existing writer unchanged and
touches no native key, identity or credential. After enrollment each supported write is
computed from current bytes inside one ``WorkPrivacy`` transaction and staged through
``tx.publish``; nothing is written to a Work root before that publication.

A producer entry point opens ``session()``: it pins the current head, and a publication
whose transaction finds another writer's head refuses as stale input instead of
overwriting it. One enrolled session is active per process; it belongs to the context
that opened it (worker threads join only through an explicitly copied context), and any
other thread's session or bare write waits until it ends. Paths outside the canonical
``for_installation`` roots are refused.
Batch completion/discard uses the publication guard so joined workers cannot publish
outside staging or lose an update while the owner closes the batch.
"""
from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar

_REPO = Path(__file__).resolve().parents[2]
_factory: Callable[[], Any] | None = None
_active: _Session | None = None
_current: ContextVar[_Session | None] = ContextVar('work_publication_session', default=None)
_guard = threading.RLock()
_idle = threading.Condition(_guard)
F = TypeVar('F', bound=Callable[..., Any])


class WorkPublicationBlocked(RuntimeError):
    """An enrolled Work write cannot be published through the journaled boundary."""


def set_protocol_factory(factory: Callable[[], Any] | None) -> Callable[[], Any] | None:
    """Inject a synthetic protocol for tests; ``None`` restores the canonical factory."""
    global _factory
    previous, _factory = _factory, factory
    return previous


def protocol() -> Any:
    if _factory is not None:
        return _factory()
    from catchup_core.work_privacy import for_installation  # noqa: PLC0415
    return for_installation(_REPO)


def _probe() -> Any | None:
    """Return the enrolled protocol, or ``None`` for unchanged legacy behaviour."""
    own = _current.get()
    if own is not None:
        return own.protocol
    if _factory is None:
        from catchup_core.session_lock import default_installation_dir  # noqa: PLC0415
        try:
            os.lstat(default_installation_dir() / 'work-privacy')
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WorkPublicationBlocked('Work enrollment authority cannot be inspected; legacy write refused') from exc
    candidate = protocol()
    return candidate if candidate.is_enrolled() else None


def enrolled() -> bool:
    return _probe() is not None


def covers(path: Path) -> bool:
    """True when enrolled and ``path`` lies under a bound Work root (shared writers route only those)."""
    active = _probe()
    if active is None:
        return False
    try:
        _member(active, path)
    except WorkPublicationBlocked:
        return False
    return True


def staging_dir() -> Path:
    """Owner-private staging outside both Work roots, excluded from capture, escrow and sync."""
    active = _probe()
    if active is None:
        raise WorkPublicationBlocked('Work staging exists only for an enrolled installation')
    return Path(active.local) / 'work-staging'


def refuse_unmediated(what: str) -> None:
    """Refuse a write path the host cannot confine to staged publication."""
    if enrolled():
        raise WorkPublicationBlocked(f'{what} writes Work state outside journaled publication; refused')


@contextmanager
def _translated() -> Iterator[None]:
    from catchup_core.work_privacy import WorkPrivacyBlocked  # noqa: PLC0415
    try:
        yield
    except WorkPrivacyBlocked as exc:
        raise WorkPublicationBlocked(str(exc)) from exc


class _Session:
    def __init__(self, protocol: Any, ingest_bound: int | None = None):
        self.protocol = protocol
        self.ingest_bound = ingest_bound
        current = (
            protocol.current()
            if ingest_bound is None
            else protocol.current(ingest_bound=ingest_bound)
        )
        self.head = current['head']
        self.members = dict(current['members'])
        self.batch: dict[Path, bytes | None] | None = None


@contextmanager
def _enter(ingest_bound: int | None = None) -> Iterator[_Session | None]:
    """Join this context's session, or wait for the process to be idle and open one; ``None`` = legacy."""
    global _active
    own = _current.get()
    if own is not None:
        yield own
        return
    with _guard:
        while _active is not None:
            _idle.wait()
        active = _probe()
        if active is None:
            claimed = None
        else:
            with _translated():
                claimed = _active = _Session(active, ingest_bound)
    if claimed is None:
        yield None
        return
    token = _current.set(claimed)
    try:
        yield claimed
    finally:
        _current.reset(token)
        with _guard:
            _active = None
            _idle.notify_all()


@contextmanager
def session(*, ingest_bound: int | None = None) -> Iterator[None]:
    """Pin the current Work head for a producer run; reentrant within its context, serialized across threads."""
    with _enter(ingest_bound):
        yield


def in_session(function: F) -> F:
    @wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with session():
            return function(*args, **kwargs)
    return wrapper  # type: ignore[return-value]


@contextmanager
def batch() -> Iterator[None]:
    """Collect every write in the block into one generation, published only if the block succeeds."""
    with _enter() as active:
        with _guard:
            owner = active is not None and active.batch is None
            if owner:
                active.batch = {}
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            with _guard:
                if owner:
                    staged = dict(active.batch)
                    active.batch = None
                    if succeeded and staged:
                        _commit(active, lambda _read: staged)


def _member(active: Any, path: Path) -> tuple[str, Path]:
    target = Path(path).absolute()
    for alias, root in active.roots.items():
        try:
            relative = target.resolve().relative_to(root.resolve())
        except ValueError:
            continue
        if relative.parts:
            return alias + '/' + relative.as_posix(), target
    raise WorkPublicationBlocked('path is outside the bound Work roots')


def _read(active: _Session, path: Path, bound: int | None = None) -> bytes | None:
    if active.batch is not None and Path(path).absolute() in active.batch:
        raw = active.batch[Path(path).absolute()]
        if raw is not None and bound is not None and len(raw) > bound:
            raise WorkPublicationBlocked(f"Work producer input exceeds {bound} byte limit")
        return raw
    from catchup_core.work_privacy import _MAX_MEMBER_BYTES, _read as read_member  # noqa: PLC0415
    from catchup_core.quarantine_fs_windows import QuarantineFilesystemError  # noqa: PLC0415
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        return read_member(
            path,
            _MAX_MEMBER_BYTES if bound is None else min(bound, _MAX_MEMBER_BYTES),
        )
    except (OSError, QuarantineFilesystemError) as exc:
        raise WorkPublicationBlocked('Work producer input could not be read safely') from exc


def encode(text: str) -> bytes:
    """Bytes a text-mode legacy writer produces on this platform."""
    # Normalize first: text that already contains CRLF would otherwise become CR CR LF on Windows.
    return text.replace('\r\n', '\n').replace('\n', os.linesep).encode('utf-8')


def read_bytes(path: Path) -> bytes | None:
    """Read one member through the pinned Work session."""
    with _enter() as active:
        if active is None:
            try:
                return Path(path).read_bytes()
            except FileNotFoundError:
                return None
        result = None

        def build(bound_read: Callable[[Path], bytes | None]) -> dict[Path, bytes | None]:
            nonlocal result
            result = bound_read(Path(path))
            return {}

        _commit(active, build)
        return result


def read_bytes_bounded(path: Path, bound: int) -> bytes | None:
    """Read a member only when its pinned size fits ``bound`` bytes."""
    own = _current.get()
    active = own.protocol if own is not None else _probe()
    if active is not None:
        _, target = _member(active, path)
        staged = (
            own.batch.get(target)
            if own is not None and own.batch is not None
            and target in own.batch
            else None
        )
        if staged is not None:
            if len(staged) > bound:
                raise WorkPublicationBlocked(
                    f"Work producer input exceeds {bound} byte limit"
                )
        else:
            try:
                info = target.lstat()
            except FileNotFoundError:
                return None
            if info.st_size > bound:
                raise WorkPublicationBlocked(
                    f"Work producer input exceeds {bound} byte limit"
                )
    with _enter() as active:
        if active is None:
            try:
                with Path(path).open("rb") as stream:
                    return stream.read(bound + 1)
            except FileNotFoundError:
                return None
        result = None

        def build(bound_read: Callable[[Path], bytes | None]) -> dict[Path, bytes | None]:
            nonlocal result
            name, target = _member(active.protocol, Path(path))
            expected = active.members.get(name)
            if expected is None:
                result = None
                return {}
            if not isinstance(expected.get("size"), int) or expected["size"] > bound:
                raise WorkPublicationBlocked(
                    f"Work producer input exceeds {bound} byte limit"
                )
            result = bound_read(target)
            return {}

        _commit(active, build, read_bound=bound + 1)
        return result


def decode(raw: bytes) -> str:
    return raw.decode('utf-8').replace('\r\n', '\n')


def _commit(
    active: _Session,
    build: Callable[[Callable[[Path], bytes | None]], Mapping[Path, bytes | None]],
    *,
    read_bound: int | None = None,
) -> None:
    transaction = (
        active.protocol.transaction()
        if active.ingest_bound is None
        else active.protocol.transaction(ingest_bound=active.ingest_bound)
    )
    with _guard, _translated(), transaction as tx:
        if tx.pinned['head'] != active.head:
            raise WorkPublicationBlocked('Work state changed under this producer; stale input refused')
        changes = {}
        def bound_read(path: Path) -> bytes | None:
            name, target = _member(active.protocol, path)
            raw = (
                _read(active, target)
                if read_bound is None
                else _read(active, target, read_bound)
            )
            if active.batch is None or target not in active.batch:
                expected = tx.pinned['members'].get(name)
                actual = None if raw is None else {'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
                if actual != expected:
                    raise WorkPublicationBlocked('Work member changed under this producer; stale input refused')
            return raw

        for path, raw in build(bound_read).items():
            name, target = _member(active.protocol, path)
            if active.batch is not None:
                active.batch[target] = raw
                continue
            changes[name] = raw
        if not changes:
            return
        active.head = tx.publish(changes)['head']


def publish(changes: Mapping[Path, bytes | None], *, legacy: Callable[[], None]) -> None:
    """Publish exact staged bytes (``None`` deletes) as one generation."""
    with _enter() as active:
        if active is None:
            legacy()
            return
        _commit(active, lambda _read: changes)


def update_bytes(path: Path, compute: Callable[[bytes | None], bytes | None], *,
                 legacy: Callable[[], None]) -> None:
    """Read-modify-write computed from current bytes inside the transaction; ``None`` keeps the file."""
    def build(read: Callable[[Path], bytes | None]) -> dict[Path, bytes | None]:
        updated = compute(read(Path(path)))
        return {} if updated is None else {Path(path): updated}
    with _enter() as active:
        if active is None:
            legacy()
            return
        _commit(active, build)


def publish_text(path: Path, text: str, *, legacy: Callable[[], None]) -> None:
    publish({Path(path): encode(text)}, legacy=legacy)


def append_text(path: Path, text: str, *, legacy: Callable[[], None]) -> None:
    update_bytes(path, lambda current: (current or b'') + encode(text), legacy=legacy)


def update_text(path: Path, compute: Callable[[str | None], str | None], *, legacy: Callable[[], None]) -> None:
    def adapt(current: bytes | None) -> bytes | None:
        updated = compute(None if current is None else decode(current))
        return None if updated is None else encode(updated)
    update_bytes(path, adapt, legacy=legacy)
