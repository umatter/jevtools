"""``SqliteRunStore`` with the test hooks of the loop tests' dict-backed double (``tests/loop/run_store_support.py``):
``fail`` injects a :class:`~jevtools.errors.RunStoreError` by method name, and ``rows`` reads and edits the stored rows
the way the double's ``rows`` dict does (``store.rows[key].state``, ``row.value = ...``, ``store.rows.clear()``). With
both, every durable test of ``tests/loop/test_run_store.py`` also runs against the SQLite store."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from typing import Any

from jevtools.adapters.runs_sqlite import SqliteRunStore
from jevtools.errors import RunStoreError
from jevtools.loop import LoopObservation, PausedRun
from jevtools.runs import EXECUTED_TTL, RUN_TTL, ExecutionEntry, RunCipher, RunClaim, RunTaken
from tests.loop.run_store_support import STORE_KEY


class XorCipher:
    """A toy cipher (XOR with a repeated key): secrecy enough to show every row is wrapped, nothing more."""

    def __init__(self, key: bytes = b"toy-cipher-key") -> None:
        self.key = key
        self.calls = 0

    def _xor(self, data: bytes) -> bytes:
        return bytes(b ^ self.key[i % len(self.key)] for i, b in enumerate(data))

    def encrypt(self, data: bytes) -> bytes:
        self.calls += 1
        return b"xor:" + self._xor(data)

    def decrypt(self, token: bytes) -> bytes:
        if not token.startswith(b"xor:"):
            raise ValueError("not a token of this cipher")
        return self._xor(token[4:])


class RowView:
    """One stored row: ``state`` (the index column) and ``value`` (the sealed bytes; assigning writes them back)."""

    def __init__(self, store: SqliteRunStore, key: str) -> None:
        self._store, self.key = store, key

    def _column(self, name: str) -> Any:
        found = self._store._db().execute(f"SELECT {name} FROM jevtools_runs WHERE key = ?", (self.key,)).fetchone()
        if found is None:
            raise KeyError(self.key)
        return found[0]

    @property
    def state(self) -> str:
        return str(self._column("state"))

    @property
    def kind(self) -> str:
        return str(self._column("kind"))

    @property
    def deadline(self) -> float:
        return float(self._column("deadline"))

    @property
    def value(self) -> bytes:
        return bytes(self._column("value"))

    @value.setter
    def value(self, new: bytes) -> None:
        self._store._db().execute("UPDATE jevtools_runs SET value = ? WHERE key = ?", (new, self.key))


class Rows:
    """The store's rows as a mapping of row key to :class:`RowView` (iteration, ``[key]``, ``values()``, ``clear()``,
    ``del``)."""

    def __init__(self, store: SqliteRunStore) -> None:
        self._store = store

    def keys(self) -> list[str]:
        return [k for (k,) in self._store._db().execute("SELECT key FROM jevtools_runs ORDER BY seq").fetchall()]

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self.keys())

    def __contains__(self, key: object) -> bool:
        return key in self.keys()

    def __getitem__(self, key: str) -> RowView:
        if key not in self:
            raise KeyError(key)
        return RowView(self._store, key)

    def __delitem__(self, key: str) -> None:
        self._store._db().execute("DELETE FROM jevtools_runs WHERE key = ?", (key,))

    def values(self) -> list[RowView]:
        return [RowView(self._store, k) for k in self.keys()]

    def items(self) -> list[tuple[str, RowView]]:
        return [(k, RowView(self._store, k)) for k in self.keys()]

    def clear(self) -> None:
        self._store._db().execute("DELETE FROM jevtools_runs")


class HookedSqliteRunStore(SqliteRunStore):
    """:class:`SqliteRunStore` plus ``fail`` (method names that raise :class:`RunStoreError`) and ``rows``. Built like
    the double: ``HookedSqliteRunStore(path, key, cipher=..., ttl=..., executed_ttl=..., clock=...)``; without a
    cipher it stores plaintext rows."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        key: bytes = STORE_KEY,
        *,
        cipher: RunCipher | None = None,
        ttl: timedelta = RUN_TTL,
        executed_ttl: timedelta = EXECUTED_TTL,
        clock: Callable[[], datetime] | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(path, key=key, cipher=cipher, plaintext=cipher is None, ttl=ttl, executed_ttl=executed_ttl,
                         clock=clock, **kw)  # fmt: skip
        self.fail: set[str] = set()
        self.rows = Rows(self)

    def _check(self, name: str) -> None:
        if name in self.fail:
            raise RunStoreError(f"injected {name} failure")

    def bind(self, id_key_tag: str) -> None:
        self._check("bind")
        super().bind(id_key_tag)

    def put_run(self, principal: str, run: PausedRun) -> bool:
        self._check("put_run")
        return super().put_run(principal, run)

    def claim_run(
        self, principal: str, pending_id: str, admit: Callable[[PausedRun], None]
    ) -> RunClaim | RunTaken | None:
        self._check("claim_run")
        return super().claim_run(principal, pending_id, admit)

    def release_run(self, principal: str, claim: RunClaim) -> None:
        self._check("release_run")
        super().release_run(principal, claim)

    def begin_execution(self, principal: str, key: str, token: str, tool: str) -> ExecutionEntry:
        self._check("begin_execution")
        return super().begin_execution(principal, key, token, tool)

    def finish_execution(self, principal: str, key: str, token: str, observation: LoopObservation) -> None:
        self._check("finish_execution")
        super().finish_execution(principal, key, token, observation)

    def abort_execution(self, principal: str, key: str, token: str) -> None:
        self._check("abort_execution")
        super().abort_execution(principal, key, token)

    def executed(self, principal: str, key: str) -> LoopObservation | None:
        self._check("executed")
        return super().executed(principal, key)
