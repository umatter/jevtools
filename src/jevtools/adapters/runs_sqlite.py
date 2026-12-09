"""A run store several processes share: one SQLite file (DECISIONS "§6.5 paused runs across processes", "§6.5
idempotency across processes").

:class:`SqliteRunStore` is the reference durable :class:`~jevtools.runs.RunStore`, stdlib only. Give every
:class:`~jevtools.loop.Agent` of a deployment the same file, the same store key and the same ``Router(id_key=...)``,
and pass ``scope=`` (the user or session the run belongs to) to every ``run``, ``resume`` and ``execute``:

    runs = SqliteRunStore("runs.db", key=os.environb[b"JEV_RUN_KEY"], cipher=Fernet(fernet_key))
    agent = jt.Agent(jt.Router(tools, id_key=id_key), executors, runs=runs)

Every row is sealed by :func:`jevtools.runs.seal_record` (HMAC-SHA256 under the store's key over the exact stored
bytes, bound to the row key and kind) and checked before it is parsed; a row that does not verify raises
:class:`~jevtools.errors.RunRecordError` and is never treated as absent or expired. Each method is one ``BEGIN
IMMEDIATE`` transaction, which holds SQLite's write lock against every other connection, in this process or another,
until it commits; a section that raises is rolled back, so a claim whose admission refuses the run claims nothing.
One connection per thread, as :class:`~jevtools.adapters.pending_sqlite.SqlitePendingStore`. A SQLite failure (a
lock held past ``timeout``, a full disk) is a :class:`~jevtools.errors.RunStoreError`, which the Agent turns into
``loop.store_error`` and never into an execution.

What the rows hold (DECISIONS "§6.5 / §14 what a stored run holds"): a paused run keeps its card's handle (a secret
slot's real value among its options), the user's turns and the tool output the run read; a done ledger row keeps a
tool's full output for ``executed_ttl`` (7 days by default). A row past its deadline is deleted, its bytes overwritten
(``secure_delete``), by the next write to the store. SECURITY.md requires persisted handles to be encrypted at
rest, so the store takes a ``cipher=`` (anything with ``encrypt(bytes) -> bytes`` and ``decrypt(bytes) -> bytes``,
such as ``cryptography.fernet.Fernet``) or, explicitly, ``plaintext=True`` for a file kept on an encrypted disk. The
file is created readable by its owner only either way. The store logs nothing, and :meth:`SqliteRunStore.in_doubt`
returns row keys (keyed tags and ids) only.

The MAC proves a row authentic, not current: deleting a ``running``, ``done`` or tombstone row re-opens a key or a
run, and restoring an old paused row makes it resumable again. Keep the file writable by the agents' user only.
Expiry uses the store's clock: every process sharing the file must agree on the time.
"""

from __future__ import annotations

import hmac
import os
import secrets
import sqlite3
import stat
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

from jevtools.errors import ConfigError, RunRecordError, RunStoreError
from jevtools.loop import LoopObservation, PausedRun
from jevtools.marks import NEVER
from jevtools.runs import (
    EXECUTED_TTL,
    META_ROW_KEY,
    RUN_TTL,
    ExecutionEntry,
    RunCipher,
    RunClaim,
    RunTaken,
    done_document,
    execution_entry,
    execution_row_key,
    open_record,
    run_document,
    run_from_document,
    run_row_key,
    running_document,
    seal_record,
    tombstone_document,
)

MIN_KEY_BYTES = 32
"""The shortest store key :class:`SqliteRunStore` accepts."""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jevtools_runs (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    state TEXT NOT NULL,
    principal TEXT,
    call_tag TEXT,
    value BLOB NOT NULL,
    deadline REAL NOT NULL,
    seq INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS jevtools_runs_calls ON jevtools_runs (principal, call_tag, state);
CREATE INDEX IF NOT EXISTS jevtools_runs_paused ON jevtools_runs (state, seq);
CREATE INDEX IF NOT EXISTS jevtools_runs_deadline ON jevtools_runs (deadline)
"""
"""Section 4.4 of the design. ``kind``, ``state``, ``principal``, ``call_tag`` and ``deadline`` are indexes for
eviction and lookups only: the sealed ``value`` decides what a row is."""

_COLUMNS = "key, kind, state, principal, call_tag, value, deadline, seq"


class _Row(NamedTuple):
    key: str
    kind: str
    state: str
    principal: str | None
    call_tag: str | None
    value: bytes
    deadline: float
    seq: int


class _Claim(RunClaim):
    """A :class:`~jevtools.runs.RunClaim` that carries the rows its claim replaced (as stored, sealed), so
    :meth:`SqliteRunStore.release_run` puts back exactly those bytes and nothing outlives the claim object."""

    _saved: dict[str, _Row]

    def __repr__(self) -> str:
        return f"RunClaim(run={self.run!r}, token={self.token!r})"


def _failed(exc: sqlite3.Error) -> RunStoreError:
    return RunStoreError(f"the SQLite run store failed ({type(exc).__name__}: {exc})")


class SqliteRunStore:
    """A durable :class:`~jevtools.runs.RunStore` over one SQLite file, shared by every process and thread that opens
    it (one connection per thread). See the module docstring for what it guarantees and what it stores.

    ``key`` (at least 32 bytes; a ``str`` is UTF-8 encoded) seals every row and must be the store's own: an Agent
    refuses a store whose key is its router's ``id_key`` or ``trace_key``. Pass ``cipher=`` to encrypt every row at
    rest, or ``plaintext=True`` to store them in clear: SECURITY.md requires persisted handles to be encrypted at
    rest, so with ``plaintext=True`` the file must live on an encrypted disk, out of backups, and be deleted with the
    workers (it is created readable by its owner only either way). One of the two is required, and not both.

    Rows expire by the store's clock: a paused run ``ttl`` after it was put (24 hours), a claimed run's tombstone (and
    each sibling card's) no earlier than the paused row would have and at least ``ttl`` after the claim, a done key
    ``executed_ttl`` after it finished (7 days). A ``running`` key and the binding row never expire. Every write deletes
    the rows past their deadline, with their bytes overwritten. ``max_entries``
    bounds the paused runs: past it the oldest go first (their resume is then refused as unknown), never the run just
    put; tombstones, ledger rows and the binding are never evicted before their time. ``timeout`` is how long a
    connection waits for another's write lock before the call fails with :class:`~jevtools.errors.RunStoreError`."""

    durable = True

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        key: bytes | str,
        cipher: RunCipher | None = None,
        plaintext: bool = False,
        ttl: timedelta = RUN_TTL,
        executed_ttl: timedelta = EXECUTED_TTL,
        max_entries: int = 10_000,
        clock: Callable[[], datetime] | None = None,
        timeout: float = 30.0,
    ) -> None:
        raw = key.encode("utf-8") if isinstance(key, str) else bytes(key)
        if len(raw) < MIN_KEY_BYTES:
            raise ConfigError(f"the run store's key needs at least {MIN_KEY_BYTES} bytes")
        if cipher is not None and plaintext:
            raise ConfigError("pass cipher= or plaintext=True to SqliteRunStore, not both")
        if cipher is None and not plaintext:
            raise ConfigError("a run store's rows hold card handles, user turns and tool output, which SECURITY.md "
                              "requires encrypted at rest: pass cipher= (an object with encrypt/decrypt), or "
                              "plaintext=True with the file on an encrypted disk")  # fmt: skip
        if cipher is not None and not (callable(getattr(cipher, "encrypt", None))
                                       and callable(getattr(cipher, "decrypt", None))):  # fmt: skip
            raise ConfigError("cipher= needs encrypt(bytes) -> bytes and decrypt(bytes) -> bytes")
        if max_entries < 1:
            raise ConfigError("max_entries must be at least 1")
        if ttl <= timedelta(0) or executed_ttl <= timedelta(0):
            raise ConfigError("ttl and executed_ttl must be positive")
        self.path = Path(path)
        self.ttl = ttl
        self.executed_ttl = executed_ttl
        self.max_entries = max_entries
        self.timeout = timeout
        self._key = raw
        self._cipher = cipher
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._local = threading.local()
        _prepare_file(self.path)  # rows hold secrets: created owner-only, an open file refused
        with self._atomic() as db:
            for statement in _SCHEMA.split(";"):
                db.execute(statement)

    def __repr__(self) -> str:
        return f"SqliteRunStore({str(self.path)!r})"

    # -- connection and transactions ---------------------------------------------------------------------------------

    def _db(self) -> sqlite3.Connection:
        db: sqlite3.Connection | None = getattr(self._local, "db", None)
        if db is None:
            db = sqlite3.connect(self.path, timeout=self.timeout, isolation_level=None, check_same_thread=True)
            db.execute(f"PRAGMA busy_timeout = {int(self.timeout * 1000)}")
            db.execute("PRAGMA secure_delete = ON")  # a purged row's bytes (handles, tool output) are overwritten
            self._local.db = db
        return db

    @contextmanager
    def _atomic(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` … ``COMMIT``; a section that raises is rolled back, and a SQLite error anywhere is a
        :class:`~jevtools.errors.RunStoreError`."""
        try:
            db = self._db()
            if db.in_transaction:  # a nested section joins the outer one
                yield db
                return
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise _failed(exc) from None
        try:
            yield db
        except sqlite3.Error as exc:
            self._rollback(db)
            raise _failed(exc) from None
        except BaseException:
            self._rollback(db)
            raise
        try:
            db.execute("COMMIT")
        except sqlite3.Error as exc:
            self._rollback(db)
            raise _failed(exc) from None

    @staticmethod
    def _rollback(db: sqlite3.Connection) -> None:
        try:
            if db.in_transaction:
                db.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def _now(self) -> datetime:
        return self._clock()

    def _select(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[Any]:
        """One read statement outside a write transaction (a single statement reads one consistent state)."""
        try:
            return self._db().execute(sql, parameters).fetchall()
        except sqlite3.Error as exc:
            raise _failed(exc) from None

    # -- rows --------------------------------------------------------------------------------------------------------

    @staticmethod
    def _read(db: sqlite3.Connection, row_key: str) -> _Row | None:
        found = db.execute(f"SELECT {_COLUMNS} FROM jevtools_runs WHERE key = ?", (row_key,)).fetchone()
        return _Row(*found) if found is not None else None

    def _open_row(self, row: _Row, kind: str) -> tuple[dict[str, Any], datetime]:
        """Verify (before parsing) and open ``row`` as ``kind``: ``(body, expires_at)``, or
        :class:`~jevtools.errors.RunRecordError`."""
        return open_record(self._key, row.key, kind, row.value, cipher=self._cipher)

    def _open(self, db: sqlite3.Connection, row_key: str, kind: str) -> tuple[dict[str, Any], datetime] | None:
        row = self._read(db, row_key)
        return None if row is None else self._open_row(row, kind)

    def _put(
        self,
        db: sqlite3.Connection,
        row_key: str,
        kind: str,
        body: Mapping[str, Any],
        deadline: datetime,
        *,
        principal: str | None = None,
        call_tag: str | None = None,
    ) -> None:
        sealed = seal_record(self._key, row_key, kind, body, written_at=self._now(), expires_at=deadline,
                             cipher=self._cipher)  # fmt: skip
        db.execute(f"INSERT OR REPLACE INTO jevtools_runs ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, "
                   "(SELECT COALESCE(MAX(seq), 0) + 1 FROM jevtools_runs))",
                   (row_key, kind, str(body.get("state")), principal, call_tag, sealed,
                    deadline.timestamp()))  # fmt: skip

    @staticmethod
    def _purge(db: sqlite3.Connection, keep: str, now: datetime) -> None:
        """Delete the rows past their deadline (a done row's tool output, a paused run's handle, a tombstone), never
        ``keep``, a running row or the binding row (which do not expire). Runs in every write, so an expired row
        leaves the file at the next write, whatever ``max_entries`` (DECISIONS "§6.5 the SQLite run store")."""
        db.execute("DELETE FROM jevtools_runs WHERE deadline <= ? AND key != ? AND kind != 'meta' "
                   "AND state != 'running'", (now.timestamp(), keep))  # fmt: skip

    def _evict(self, db: sqlite3.Connection, keep: str, now: datetime) -> None:
        """Expired rows go (:meth:`_purge`); past ``max_entries`` the oldest paused runs go too (never ``keep``).
        Tombstones and ledger rows are never evicted before their time."""
        self._purge(db, keep, now)
        (paused,) = db.execute("SELECT COUNT(*) FROM jevtools_runs WHERE kind = 'run' AND state = 'paused'").fetchone()
        if paused > self.max_entries:
            oldest = ("SELECT key FROM jevtools_runs WHERE kind = 'run' AND state = 'paused' AND key != ? "
                      "ORDER BY seq LIMIT ?")  # fmt: skip
            db.execute(f"DELETE FROM jevtools_runs WHERE key IN ({oldest})", (keep, paused - self.max_entries))

    # -- the binding ---------------------------------------------------------------------------------------------------

    def uses_key(self, key: bytes | str) -> bool:
        """Whether ``key`` is this store's key (compared in constant time; a ``str`` as UTF-8): an Agent refuses a
        store sealed with its router's ``id_key`` or ``trace_key``."""
        raw = key.encode("utf-8") if isinstance(key, str) else bytes(key)
        return hmac.compare_digest(raw, self._key)

    def bind(self, id_key_tag: str) -> None:
        """Seal ``id_key_tag`` into the binding row on first use; :class:`~jevtools.errors.RunStoreError` when the
        store is bound to another (every Agent sharing a store needs the same ``Router(id_key=...)``)."""
        with self._atomic() as db:
            held = self._open(db, META_ROW_KEY, "meta")
            if held is None:
                self._put(db, META_ROW_KEY, "meta", {"state": "bound", "id_key_tag": id_key_tag}, NEVER)
                return
            if held[0].get("state") != "bound" or not hmac.compare_digest(str(held[0].get("id_key_tag", "")),
                                                                           id_key_tag):  # fmt: skip
                raise RunStoreError("the run store is bound to another id_key")

    # -- paused runs ---------------------------------------------------------------------------------------------------

    def put_run(self, principal: str, run: PausedRun) -> bool:
        """Seal ``run`` under ``run:<principal>:<pending_id>`` (replacing a paused row of that key), then evict past
        ``max_entries``. ``False`` when a live tombstone holds the key (the card was claimed before).
        :class:`~jevtools.errors.RunStoreError` when the run does not round-trip (nothing is written)."""
        body = run_document(run, principal=principal)
        row_key = run_row_key(principal, run.pending_id)
        now = self._now()
        with self._atomic() as db:
            held = self._open(db, row_key, "run")
            if held is not None and held[1] > now and held[0].get("state") == "claimed":
                return False
            self._put(db, row_key, "run", body, now + self.ttl, principal=principal, call_tag=run.call_tag)
            self._evict(db, row_key, now)
        return True

    def claim_run(
        self, principal: str, pending_id: str, admit: Callable[[PausedRun], None]
    ) -> RunClaim | RunTaken | None:
        """In one transaction: verify and decode the paused run, ``admit(run)`` (a raise rolls back: nothing is
        claimed), then replace it, and every live paused row of ``principal`` whose verified body carries its
        ``call_tag`` (its sibling cards), by a sealed tombstone. ``None`` when there is no row or it expired;
        :class:`~jevtools.runs.RunTaken` when a tombstone holds it; :class:`~jevtools.errors.RunRecordError` when it
        does not verify or decode."""
        row_key = run_row_key(principal, pending_id)
        with self._atomic() as db:
            row = self._read(db, row_key)
            if row is None:
                return None
            body, expires_at = self._open_row(row, "run")
            now = self._now()
            if expires_at <= now:
                return None
            if body.get("state") == "claimed":
                spent_by = body.get("spent_by")
                return RunTaken(pending_id, spent_by if isinstance(spent_by, str) else None)
            run = run_from_document(body, pending_id, principal=principal)
            admit(run)
            targets: list[tuple[_Row, str, str | None, datetime]] = [(row, pending_id, None, expires_at)]
            if run.call_tag is not None:
                targets += self._siblings(db, principal, row_key, run.call_tag, pending_id, now)
            token = secrets.token_hex(16)
            for target, claimed_id, spent_by, until in targets:
                tomb = tombstone_document(claimed_id, principal, token, now, spent_by=spent_by)
                self._put(db, target.key, "run", tomb, max(until, now + self.ttl), principal=principal)
            self._purge(db, row_key, now)
            claim = _Claim(run, token)
            claim._saved = {target.key: target for target, *_ in targets}
            return claim

    def _siblings(
        self, db: sqlite3.Connection, principal: str, row_key: str, tag: str, pending_id: str, now: datetime
    ) -> list[tuple[_Row, str, str | None, datetime]]:
        """The live paused rows of ``principal`` showing the call ``tag`` names. The search runs over the row keys
        (``run:<principal>:…``, bound by every row's MAC), not over the unauthenticated index columns, and a row
        counts only when its verified body carries the tag."""
        low, high = f"run:{principal}:", f"run:{principal};"  # ";" follows ":": every key with the prefix
        found: list[tuple[_Row, str, str | None, datetime]] = []
        rows = db.execute(f"SELECT {_COLUMNS} FROM jevtools_runs WHERE key > ? AND key < ? AND key != ?",
                          (low, high, row_key)).fetchall()  # fmt: skip
        for raw in rows:
            row = _Row(*raw)
            try:
                body, expires_at = self._open_row(row, "run")
            except RunRecordError:  # never resumes anyway: its claim raises
                continue
            sibling = body.get("pending_id")
            if expires_at <= now or body.get("state") != "paused" or body.get("call_tag") != tag:
                continue
            if isinstance(sibling, str):
                found.append((row, sibling, pending_id, expires_at))
        return found

    def release_run(self, principal: str, claim: RunClaim) -> None:
        """Put back the rows ``claim`` replaced, exactly as they were stored, where its own tombstone (matched by its
        token) still holds the key. Nothing for a claim this store did not make, or a key another claim holds."""
        saved: dict[str, _Row] = getattr(claim, "_saved", None) or {}
        if not saved:
            return
        with self._atomic() as db:
            for row_key, old in saved.items():
                row = self._read(db, row_key)
                if row is None:
                    continue
                try:
                    body, _ = self._open_row(row, "run")
                except RunRecordError:
                    continue
                if body.get("state") == "claimed" and body.get("token") == claim.token:
                    db.execute(f"INSERT OR REPLACE INTO jevtools_runs ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                               tuple(old))  # fmt: skip

    # -- the execution ledger ------------------------------------------------------------------------------------------

    def begin_execution(self, principal: str, key: str, token: str, tool: str) -> ExecutionEntry:
        """Claim ``key`` for ``token`` (``claimed``: the row is ``running``, and never expires) unless a row holds it:
        ``running`` (another caller holds it, or was interrupted: in doubt) or ``done`` (with its observation, until
        ``executed_ttl``). A row that does not verify raises :class:`~jevtools.errors.RunRecordError` and is never
        claimed over."""
        row_key = execution_row_key(principal, key)
        with self._atomic() as db:
            held = self._open(db, row_key, "execution")
            now = self._now()
            if held is not None:
                entry = execution_entry(held[0], principal=principal, key=key)
                if entry.state == "running" or held[1] > now:
                    return entry
            self._put(db, row_key, "execution", running_document(principal, key, token, tool, now), NEVER,
                      principal=principal)  # fmt: skip
            self._purge(db, row_key, now)
            return ExecutionEntry("claimed")

    def finish_execution(self, principal: str, key: str, token: str, observation: LoopObservation) -> None:
        """Record the key ``token`` claimed as done, with ``observation``, for ``executed_ttl``.
        :class:`~jevtools.errors.RunStoreError` (the row stays ``running``: in doubt) when the key is not this claim's
        or the observation would not replay as itself."""
        row_key = execution_row_key(principal, key)
        with self._atomic() as db:
            held = self._open(db, row_key, "execution")
            if held is None or held[0].get("state") != "running" or held[0].get("token") != token:
                raise RunStoreError(f"{row_key}: not this claim's running row")
            now = self._now()
            body = done_document(principal, key, token, str(held[0].get("tool")), observation, now)
            self._put(db, row_key, "execution", body, now + self.executed_ttl, principal=principal)
            self._purge(db, row_key, now)

    def abort_execution(self, principal: str, key: str, token: str) -> None:
        """Nothing: the executor may have run, so the row stays ``running`` and the key in doubt (:meth:`in_doubt`
        lists it; the host deletes the row after checking the side effect)."""
        return None

    def executed(self, principal: str, key: str) -> LoopObservation | None:
        """The observation of ``key`` when it is done for ``principal`` and not expired, else ``None``;
        :class:`~jevtools.errors.RunRecordError` when its row does not verify."""
        row_key = execution_row_key(principal, key)
        found = self._select(f"SELECT {_COLUMNS} FROM jevtools_runs WHERE key = ?", (row_key,))
        if not found:
            return None
        body, expires_at = self._open_row(_Row(*found[0]), "execution")
        entry = execution_entry(body, principal=principal, key=key)
        return entry.observation if entry.state == "done" and expires_at > self._now() else None

    # -- inspection ----------------------------------------------------------------------------------------------------

    def __len__(self) -> int:
        """The number of live paused runs."""
        (row,) = self._select("SELECT COUNT(*) FROM jevtools_runs WHERE kind = 'run' AND state = 'paused' "
                              "AND deadline > ?", (self._now().timestamp(),))  # fmt: skip
        return int(row[0])

    def in_doubt(self) -> list[str]:
        """The row keys (``exec:<principal tag>:<idempotency key>``) of the keys in doubt: ``running`` rows (running
        elsewhere, or interrupted while the executor may have run) and ledger rows that do not verify. Neither is
        ever executed again automatically; resolve one by checking the side effect and deleting its row."""
        rows = self._select(f"SELECT {_COLUMNS} FROM jevtools_runs WHERE key > 'exec:' AND key < 'exec;' ORDER BY seq")
        doubtful: list[str] = []
        for raw in rows:
            row = _Row(*raw)
            try:
                body, _ = self._open_row(row, "execution")
            except RunRecordError:
                doubtful.append(row.key)
                continue
            if body.get("state") != "done":
                doubtful.append(row.key)
        return doubtful

    def close(self) -> None:
        """Close this thread's connection (others close when their thread's store is collected)."""
        db: sqlite3.Connection | None = getattr(self._local, "db", None)
        if db is not None:
            db.close()
            self._local.db = None


__all__ = ["MIN_KEY_BYTES", "RunCipher", "SqliteRunStore"]


_POSIX_OWNER = hasattr(os, "geteuid")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


_SIDECARS = ("-journal", "-wal", "-shm")
"""SQLite's files beside the database: a rollback journal and a WAL hold row bytes too, and whoever can write the
WAL index (``-shm``) can corrupt what a reader sees."""


def _prepare_file(path: Path) -> None:
    """Create the store file owner-only (``O_EXCL``, a symlink not followed), or refuse
    (:class:`~jevtools.errors.ConfigError`) an existing one that is a symlink, not a regular file, another user's or
    open to group or others, as the decision log refuses its file; a ``-journal``, ``-wal`` or ``-shm`` file left
    beside it is held to the same rules (SQLite reuses a leftover one as it finds it). The store never chmods an
    operator's file."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | _NOFOLLOW | _CLOEXEC, 0o600))
            info = None
        except FileExistsError:  # created meanwhile (another process, or a symlink planted): check what is there
            info = os.lstat(path)
    if info is not None:
        _refuse_unsafe(path, info, "the run store")
    for suffix in _SIDECARS:
        sidecar = Path(f"{path}{suffix}")
        try:
            _refuse_unsafe(sidecar, os.lstat(sidecar), "the run store's SQLite file")
        except FileNotFoundError:
            continue


def _refuse_unsafe(path: Path, info: os.stat_result, what: str) -> None:
    problem = None
    if stat.S_ISLNK(info.st_mode):
        problem = "is a symlink"
    elif not stat.S_ISREG(info.st_mode):
        problem = "is not a regular file"
    elif _POSIX_OWNER and info.st_uid != os.geteuid():
        problem = "is not owned by this user"
    elif _POSIX_OWNER and info.st_mode & 0o077:
        problem = "is readable or writable by group or others"
    if problem is not None:
        raise ConfigError(f"{what} {path} {problem}: its rows hold card handles, user turns and tool output "
                          "(chmod 600 it, or choose another path)")  # fmt: skip
