"""Trace stores: where ``Router(trace_store=...)`` (SPEC §9.1) records every decision's trace, and where
``jevtools verify|explain <trace id> --store DIR`` reads them back.

A store is called once per decision the router returns, with the signed, redacted trace, **before** the decision's
card is remembered or any card is spent (DECISIONS "§3.9 / §9.1 the trace store is stored inside the flow, before the
card"). A store that raises fails the decision closed: the router raises
:class:`~jevtools.errors.TraceStoreError` and commits nothing.

- :class:`TraceStore`: the protocol the router calls (``put``; an ``async def aput`` is awaited by the async drivers
  when a store defines it).
- :class:`ReadableTraceStore`: a store that also reads (``get``).
- :class:`DirectoryTraceStore`: the reference store, one file per trace under
  ``<root>/<YYYY-MM-DD>/<trace_id>.<sha12>.json`` holding exactly ``trace.to_json()`` (so ``jevtools verify FILE``
  reads a stored file unchanged), written atomically, owner-only (directories 0700, files 0600), its root and day
  directories checked for ownership, symlinks refused.
- :func:`card_chain`: the cards a stored click answered, first card first, as ``jt.verify(card=...)`` takes them.

A stored trace holds the conversation and non-secret argument values (secrets are ``‹secret›``): keep the directory
private, on an encrypted disk, with a retention you choose (:meth:`DirectoryTraceStore.prune`).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, Protocol, runtime_checkable

from jevtools.canonical import canonical_str
from jevtools.errors import JevtoolsError
from jevtools.trace import MAX_CARD_CHAIN, Trace, signature_problem, trace_key_bytes

TRACE_ID = re.compile(r"tr_[0-9a-f]{8,64}")
"""What a trace id looks like (``tr_`` and 8-64 lowercase hex). A store refuses any other id, so an id is always a
safe file name."""
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_RECORD = re.compile(r"(tr_[0-9a-f]{8,64})\.([0-9a-f]{12})\.json")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_BINARY = getattr(os, "O_BINARY", 0)
_POSIX_OWNER = hasattr(os, "geteuid")


@runtime_checkable
class TraceStore(Protocol):
    """``Router(trace_store=...)`` (SPEC §9.1): called once per decision, with the signed, redacted trace, before the
    decision's card is remembered. Raising fails the decision closed (:class:`~jevtools.errors.TraceStoreError`).
    May also define ``async def aput(self, trace: Trace) -> str | None``, which the async drivers await instead of
    calling ``put`` (a put-only store is called on the event loop, as before)."""

    def put(self, trace: Trace) -> str | None:
        """Record ``trace``; ``"sha256:<hex>"`` of the stored bytes, or ``None``."""
        ...


@runtime_checkable
class ReadableTraceStore(TraceStore, Protocol):
    """A :class:`TraceStore` that reads back what it stored."""

    def get(self, trace_id: str) -> list[Trace]:
        """Every record stored under ``trace_id``, oldest first; ``[]`` when none."""
        ...


class StoredTrace(NamedTuple):
    """One stored record: the trace, the digest of the bytes read and where they were read from."""

    trace: Trace
    sha256: str
    """``"sha256:<hex>"`` recomputed from the bytes read."""
    location: str
    """The file path."""


def trace_digest(trace: Trace) -> str:
    """``"sha256:"`` and the hex SHA-256 of ``trace.to_json()``: what :meth:`DirectoryTraceStore.put` returns and
    ``sha256sum`` prints for the stored file."""
    return "sha256:" + hashlib.sha256(trace.to_json()).hexdigest()


CALL_MEASUREMENTS = ("latency_ms", "retries")
"""The fields of a round's call record that measure the transport, not the decision: no id or hash covers them, and a
card raised again from the same answers measures them anew (:func:`card_identity`)."""


def card_identity(trace: Trace) -> str:
    """The trace's canonical document without ``created_at``, ``signature`` and each call's measurements
    (:data:`CALL_MEASUREMENTS`): a card raised again (the same request sent again) gets the same ids from the same
    answers and is stored a second time under its id with another ``created_at`` (and so another signature) and its
    calls timed again, and is the same card (DECISIONS "§3.9 a card raised again is one card")."""
    doc = trace.to_doc()
    doc.pop("created_at", None)
    doc.pop("signature", None)
    for round_doc in doc.get("rounds") or ():
        for call in round_doc.get("calls") or ():
            for field in CALL_MEASUREMENTS:
                call.pop(field, None)
    return canonical_str(doc)


class TraceStoreUnsafe(JevtoolsError):
    """The trace store's directory or a file in it is not safe to use (a symlink, another owner, writable by group or
    others, a stored record under a name that holds other bytes). Messages name paths, never content."""


def _check_trace_id(trace_id: object) -> str:
    if not isinstance(trace_id, str) or not TRACE_ID.fullmatch(trace_id):
        raise ValueError("not a trace id (tr_ and 8-64 lowercase hex)")
    return trace_id


def _read_regular(path: Path) -> bytes | None:
    """The bytes of the regular file ``path`` (``None`` when it does not exist), opened without following a symlink.
    :class:`TraceStoreUnsafe` when it is a symlink, not a regular file or not readable (the error's type named, so a
    reader reports the file rather than stopping at it)."""
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK) or path.is_symlink():
            raise TraceStoreUnsafe(f"{path} is a symlink") from None
        raise TraceStoreUnsafe(f"{path} is not readable ({type(exc).__name__})") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise TraceStoreUnsafe(f"{path} is not a regular file")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as exc:
        raise TraceStoreUnsafe(f"{path} is not readable ({type(exc).__name__})") from None
    finally:
        os.close(fd)


class DirectoryTraceStore:
    """One file per trace under ``<root>/<YYYY-MM-DD>/<trace_id>.<sha12>.json`` (the day of ``created_at`` in UTC;
    ``sha12``: the first 12 hex of the file's SHA-256), holding exactly ``trace.to_json()``. A trace put twice is one
    file; a card raised again (same id, another ``created_at``) keeps both records. Writes are atomic (a temporary
    file, ``os.replace``), owner-only and, with ``fsync``, durable; workers may share the directory without locks.
    Retention is deleting a day directory (:meth:`prune`). Constructing the store touches nothing."""

    def __init__(self, root: str | os.PathLike[str], *, fsync: bool = True) -> None:
        self.root = Path(root)
        self.fsync = fsync
        self._checked = False
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"DirectoryTraceStore({str(self.root)!r})"

    # -- safety -------------------------------------------------------------------------------------------------

    def check(self, *, create: bool = False) -> list[str]:
        """Check the root (``create``: make it, mode 0700, parents as needed). Raises :class:`TraceStoreUnsafe` when
        it is a symlink, not a directory, not owned by this user or writable by group or others; returns warnings
        (readable by group or others). Owner checks are skipped where ``os.geteuid`` does not exist (Windows)."""
        if create:
            os.makedirs(self.root, mode=0o700, exist_ok=True)
        try:
            info = os.lstat(self.root)
        except FileNotFoundError:
            raise TraceStoreUnsafe(f"the trace store {self.root} does not exist") from None
        if stat.S_ISLNK(info.st_mode):
            raise TraceStoreUnsafe(f"the trace store {self.root} is a symlink")
        if not stat.S_ISDIR(info.st_mode):
            raise TraceStoreUnsafe(f"the trace store {self.root} is not a directory")
        warnings: list[str] = []
        if _POSIX_OWNER:
            if info.st_uid != os.geteuid():
                raise TraceStoreUnsafe(f"the trace store {self.root} is not owned by this user")
            if info.st_mode & 0o022:
                raise TraceStoreUnsafe(f"the trace store {self.root} is writable by group or others (chmod 700 it)")
            if info.st_mode & 0o055:
                warnings.append(f"the trace store {self.root} is readable by group or others; traces hold "
                                "conversation text (chmod 700 it)")  # fmt: skip
        return warnings

    def _day_dir(self, day: str) -> Path:
        path = self.root / day
        with contextlib.suppress(FileExistsError):
            os.mkdir(path, 0o700)
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise TraceStoreUnsafe(f"{path} is not a directory (a symlink?)")
        if _POSIX_OWNER and (info.st_uid != os.geteuid() or info.st_mode & 0o022):
            raise TraceStoreUnsafe(f"{path} is not owned by this user or is writable by group or others")
        return path

    # -- writing ------------------------------------------------------------------------------------------------

    def put(self, trace: Trace) -> str:
        """Store ``trace``; ``"sha256:<hex>"`` of the file. A malformed trace id is a :class:`ValueError`, an unsafe
        directory or an existing file under the content name with other bytes a :class:`TraceStoreUnsafe`; nothing is
        left behind when the write fails."""
        trace_id = _check_trace_id(trace.trace_id)
        data = trace.to_json()
        digest = hashlib.sha256(data).hexdigest()
        day = trace.created_at.astimezone(timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            if not self._checked:
                self.check(create=True)
                self._checked = True
        directory = self._day_dir(day)
        final = directory / f"{trace_id}.{digest[:12]}.json"
        existing = _read_regular(final)
        if existing is not None:
            if hashlib.sha256(existing).hexdigest() == digest:
                return "sha256:" + digest
            raise TraceStoreUnsafe(f"a stored record under {final.name} differs from the trace")
        tmp = directory / f".{trace_id}.{digest[:12]}.{secrets.token_hex(4)}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC | _BINARY, 0o600)
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
                if self.fsync:
                    os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, final)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        if self.fsync:
            _fsync_dir(directory)
        return "sha256:" + digest

    async def aput(self, trace: Trace) -> str:
        """:meth:`put` in a worker thread (what the router's async drivers await)."""
        return await asyncio.to_thread(self.put, trace)

    # -- reading ------------------------------------------------------------------------------------------------

    def records(self, trace_id: str) -> tuple[list[StoredTrace], list[str]]:
        """``(readable records, problems)`` under ``trace_id``, records oldest first (``created_at``, then digest).
        A record that is a symlink, not a regular file, does not parse, holds another trace id or whose name does
        not match its content is a problem naming the file, not an exception, so a planted file cannot hide the
        legitimate record but still fails a verification; so is a day directory the store cannot read (one pruned
        meanwhile is skipped). A missing root is ``([], [])``. Creates nothing."""
        trace_id = _check_trace_id(trace_id)
        found: list[StoredTrace] = []
        problems: list[str] = []
        try:
            days = sorted(os.listdir(self.root))
        except FileNotFoundError:
            return [], []
        for day in days:
            if not _DAY.fullmatch(day):
                continue
            directory = self.root / day
            try:
                info = os.lstat(directory)
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                    problems.append(f"{directory} is not a directory (a symlink?)")
                    continue
                names = sorted(os.listdir(directory))
            except FileNotFoundError:
                continue  # pruned meanwhile
            except OSError as exc:
                # one day the store cannot read does not hide the records of the others (the error's type named)
                problems.append(f"{directory} is not readable ({type(exc).__name__})")
                continue
            for name in names:
                if name.startswith("."):
                    continue  # a temporary file of a write in progress (or one that failed)
                match = _RECORD.fullmatch(name)
                if match is None:
                    if name.startswith(trace_id + "."):
                        problems.append(f"{directory / name} is not named <trace id>.<sha12>.json")
                    continue
                if match.group(1) != trace_id:
                    continue
                path = directory / name
                try:
                    data = _read_regular(path)
                except TraceStoreUnsafe as exc:
                    problems.append(str(exc))
                    continue
                if data is None:
                    continue  # removed meanwhile
                digest = hashlib.sha256(data).hexdigest()
                if not digest.startswith(match.group(2)):
                    problems.append(f"{path}: its name does not match its content")
                    continue
                try:
                    trace = Trace.from_doc(json.loads(data))
                except (ValueError, TypeError, RecursionError):
                    problems.append(f"{path} does not parse as a trace")
                    continue
                if trace.trace_id != trace_id:
                    problems.append(f"{path} holds another trace id")
                    continue
                found.append(StoredTrace(trace, "sha256:" + digest, str(path)))
        found.sort(key=lambda r: (r.trace.created_at, r.sha256))
        return found, problems

    def get(self, trace_id: str) -> list[Trace]:
        """Every record under ``trace_id``, oldest first; ``[]`` when none. Raises :class:`ValueError` when any record
        has a problem (:meth:`records`)."""
        found, problems = self.records(trace_id)
        if problems:
            raise ValueError("; ".join(problems))
        return [r.trace for r in found]

    # -- retention ----------------------------------------------------------------------------------------------

    def prune(self, older_than: timedelta, *, now: datetime | None = None) -> int:
        """Delete the day directories of days before ``now - older_than`` (UTC); the number deleted. A symlinked day
        directory is left alone."""
        current = now if now is not None else datetime.now(timezone.utc)
        cutoff: date = (current - older_than).astimezone(timezone.utc).date()
        removed = 0
        try:
            days = sorted(os.listdir(self.root))
        except FileNotFoundError:
            return 0
        for day in days:
            if not _DAY.fullmatch(day):
                continue
            try:
                when = date.fromisoformat(day)
            except ValueError:
                continue
            path = self.root / day
            if when >= cutoff or os.path.islink(path) or not path.is_dir():
                continue
            shutil.rmtree(path)
            removed += 1
        return removed


def _fsync_dir(path: Path) -> None:
    """Make a rename in ``path`` durable (POSIX; a no-op where a directory cannot be opened)."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


class CardChain(NamedTuple):
    """The cards a stored click answered (:func:`card_chain`)."""

    cards: list[Trace]
    """First card first: what ``jt.verify(card=...)`` takes."""
    used: list[StoredTrace]
    """The record used for each link (same order)."""
    problems: list[str]
    """Each one makes ``jevtools verify --store`` fail."""


def _is_click(trace: Trace) -> bool:
    """A click on a card: resumed, with no rounds of its own (the definition ``jt.verify`` uses)."""
    return not trace.rounds and trace.resumed_from is not None


def card_chain(
    store: DirectoryTraceStore, trace: Trace, *, key: bytes | str | None, limit: int = MAX_CARD_CHAIN
) -> CardChain:
    """Follow a click's cards in ``store``: while the current trace is a click (``resumed_from = "pnd_<d>"``, no
    rounds of its own), look up ``"tr_<d>"``. Store problems of the card's id are problems; with ``key``, a record
    failing its signature is dropped and reported; the rest are grouped by :func:`card_identity`. No record is a
    problem (``not in the store``), and so are records that really differ and a chain longer than ``limit``; each
    stops the chain. One group: its oldest record is the card, and the chain goes on from it."""
    secret = trace_key_bytes(key) if key is not None else None
    cards: list[Trace] = []
    used: list[StoredTrace] = []
    problems: list[str] = []
    seen: set[str] = set()
    current = trace
    while _is_click(current):
        if len(cards) >= limit:
            problems.append(f"card chain longer than {limit}")
            break
        pending = str(current.resumed_from)
        card_id = "tr_" + pending[4:] if pending.startswith("pnd_") else ""
        if not TRACE_ID.fullmatch(card_id):
            problems.append(f"{current.trace_id} resumed {pending[:80]!r}, which names no card")
            break
        if card_id in seen:
            problems.append(f"card chain loops at {card_id}")
            break
        seen.add(card_id)
        records, found = store.records(card_id)
        problems += found
        if secret is not None:
            kept: list[StoredTrace] = []
            for record in records:
                why = signature_problem(record.trace, secret)
                if why is None:
                    kept.append(record)
                else:
                    problems.append(f"card {card_id} record {record.sha256} fails its signature: {why}")
            records = kept
        groups: dict[str, list[StoredTrace]] = {}
        for record in records:
            groups.setdefault(card_identity(record.trace), []).append(record)
        if not groups:
            problems.append(f"card {card_id} is not in the store")
            break
        if len(groups) > 1:
            problems.append(f"card {card_id} has {len(groups)} records that differ")
            break
        record = next(iter(groups.values()))[0]
        cards.append(record.trace)
        used.append(record)
        current = record.trace
    cards.reverse()
    used.reverse()
    return CardChain(cards, used, problems)


__all__ = [
    "CALL_MEASUREMENTS",
    "TRACE_ID",
    "CardChain",
    "DirectoryTraceStore",
    "ReadableTraceStore",
    "StoredTrace",
    "TraceStore",
    "TraceStoreUnsafe",
    "card_chain",
    "card_identity",
    "trace_digest",
]
