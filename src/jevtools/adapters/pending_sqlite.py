"""A pending store that several processes share: one SQLite file (spec §7.2.4; DECISIONS "§7.2.4 pending cards across
processes").

:class:`SqlitePendingStore` is the reference :class:`~jevtools.adapters.pending.SharedPendingStore`, stdlib only: run
``jevtools serve``'s app under several workers on one host with ``create_app(store=SqlitePendingStore(path))`` (and
one ``[serve] id_key_env``), or give it to every :class:`~jevtools.router.Router` as ``pending_store``. Its
``atomic()`` is a ``BEGIN IMMEDIATE`` transaction, which holds SQLite's write lock against every other connection, in
this process or another, until it commits; a section that raises is rolled back. A connection that finds the lock
held waits for it (up to ``timeout``), blocking its thread, and with it an event loop that called the adapters there,
as the adapters' in-process lock already does; the sections are short (a few reads and writes). Workers on several
hosts need a store their hosts share (a database server, Redis) implementing the same protocol.

Handles hold a secret slot's real value (SECURITY.md): the file is created readable by its owner only, and holds the
handles in clear. Keep it on an encrypted disk, out of backups, and delete it with the workers.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jevtools.canonical import canonical_str
from jevtools.decision import PENDING_TTL, Pending
from jevtools.marks import CONSUMED_STATE, SCOPE_STATE

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jevtools_pending (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    deadline REAL NOT NULL,
    mark INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    card TEXT
);
CREATE INDEX IF NOT EXISTS jevtools_pending_cards ON jevtools_pending (mark, seq);
CREATE INDEX IF NOT EXISTS jevtools_pending_deadline ON jevtools_pending (deadline)
"""


class SqlitePendingStore:
    """A :class:`~jevtools.adapters.pending.SharedPendingStore` over one SQLite file, shared by every process and
    thread that opens it (one connection per thread).

    Entries expire as :class:`~jevtools.adapters.pending.InMemoryPendingStore`'s do: a card at the earlier of its
    ``expires_at`` and ``put`` + ``ttl``, a mark (:data:`~jevtools.marks.CONSUMED_STATE`) at the later of its
    ``expires_at`` and ``put`` + :data:`~jevtools.decision.PENDING_TTL`. ``max_entries`` bounds the keys holding a
    card: past it the oldest cards go, never a key of the card just put. Marks do not count against it and are never
    evicted before their time (expired entries are deleted once the table holds more than ``max_entries`` rows).
    ``timeout`` is how long a connection waits for another's write lock before it raises
    (``sqlite3.OperationalError``: database is locked)."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        ttl: timedelta = PENDING_TTL,
        max_entries: int = 10_000,
        clock: Callable[[], datetime] | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.path = Path(path)
        self.ttl = ttl
        self.max_entries = max_entries
        self.timeout = timeout
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._local = threading.local()
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))  # handles hold secrets: owner only
        with self._write():
            for statement in _SCHEMA.split(";"):
                self._db().execute(statement)

    # -- connection and transactions ------------------------------------------------------------------------------

    def _db(self) -> sqlite3.Connection:
        db: sqlite3.Connection | None = getattr(self._local, "db", None)
        if db is None:
            db = sqlite3.connect(self.path, timeout=self.timeout, isolation_level=None, check_same_thread=True)
            db.execute(f"PRAGMA busy_timeout = {int(self.timeout * 1000)}")
            self._local.db = db
        return db

    @contextmanager
    def atomic(self) -> Iterator[None]:
        """``BEGIN IMMEDIATE`` … ``COMMIT``: the store is held against every other connection until the section ends;
        a section that raises is rolled back. Re-entrant within a thread (a nested section joins the outer one)."""
        db = self._db()
        if db.in_transaction:
            yield
            return
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")

    _write = atomic

    def _now(self) -> float:
        return self._clock().timestamp()

    # -- PendingStore ---------------------------------------------------------------------------------------------

    def get(self, key: str) -> Pending | None:
        """The handle stored under ``key``, or ``None`` (unknown or expired)."""
        row = self._db().execute("SELECT value, deadline FROM jevtools_pending WHERE key = ?", (key,)).fetchone()
        if row is None or self._now() >= row[1]:
            return None
        return Pending.model_validate_json(row[0])

    def put(self, key: str, pending: Pending) -> None:
        """Store ``pending`` under ``key`` (replacing any previous entry), then evict cards past ``max_entries``."""
        now = self._clock()
        mark = CONSUMED_STATE in pending.state
        deadline = max(pending.expires_at, now + PENDING_TTL) if mark else min(pending.expires_at, now + self.ttl)
        card = None if mark else canonical_str([pending.state.get(SCOPE_STATE), pending.pending_id])
        with self._write():
            db = self._db()
            db.execute("INSERT OR REPLACE INTO jevtools_pending (key, value, deadline, mark, seq, card) VALUES "
                       "(?, ?, ?, ?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM jevtools_pending), ?)",
                       (key, pending.model_dump_json(), deadline.timestamp(), int(mark), card))  # fmt: skip
            (total,) = db.execute("SELECT COUNT(*) FROM jevtools_pending").fetchone()
            if total > self.max_entries:  # expired entries, marks included, whatever holds the store past its bound
                db.execute("DELETE FROM jevtools_pending WHERE deadline <= ? AND key != ?", (now.timestamp(), key))
            (cards,) = db.execute("SELECT COUNT(*) FROM jevtools_pending WHERE mark = 0").fetchone()
            if cards > self.max_entries:  # the oldest cards, never a key of the card just put; marks never
                oldest = ("SELECT key FROM jevtools_pending WHERE mark = 0 AND key != ? AND card IS NOT ? "
                          "ORDER BY seq LIMIT ?")  # fmt: skip
                db.execute(f"DELETE FROM jevtools_pending WHERE key IN ({oldest})",
                           (key, card, cards - self.max_entries))  # fmt: skip

    def delete(self, key: str) -> None:
        """Forget ``key`` (no error when absent)."""
        with self._write():
            self._db().execute("DELETE FROM jevtools_pending WHERE key = ?", (key,))

    def take(self, key: str) -> Pending | None:
        """Atomically remove and return the handle stored under ``key`` (``None`` when unknown or expired)."""
        with self._write():
            found = self.get(key)
            self._db().execute("DELETE FROM jevtools_pending WHERE key = ?", (key,))
            return found

    # -- inspection -----------------------------------------------------------------------------------------------

    def __len__(self) -> int:
        """The number of keys holding a live card (marks are not counted)."""
        row = self._db().execute("SELECT COUNT(*) FROM jevtools_pending WHERE mark = 0 AND deadline > ?",
                                 (self._now(),)).fetchone()  # fmt: skip
        return int(row[0])

    def marks(self) -> int:
        """The number of live marks held."""
        row = self._db().execute("SELECT COUNT(*) FROM jevtools_pending WHERE mark = 1 AND deadline > ?",
                                 (self._now(),)).fetchone()  # fmt: skip
        return int(row[0])

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.get(key) is not None

    def close(self) -> None:
        """Close this thread's connection (others close when their thread's store is collected)."""
        db: sqlite3.Connection | None = getattr(self._local, "db", None)
        if db is not None:
            db.close()
            self._local.db = None


__all__ = ["SqlitePendingStore"]
