"""A durable run store for the loop tests: rows in a dict, sealed with :mod:`jevtools.runs`' codec.

``SealedRunStore`` is a test double of the store the SQLite adapter will be (same rows, same semantics: principal-keyed
row keys, a MAC checked before parsing, tombstones for claimed runs and their sibling cards, release by claim token,
an execution ledger whose running rows stay in doubt). It lets the Agent's durable paths be tested without SQLite,
and ``fail`` injects store failures by method name. Two Agents over two routers sharing one instance stand for two
processes: neither router holds the other's live card state.
"""

from __future__ import annotations

import hmac
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from jevtools.errors import RunRecordError, RunStoreError
from jevtools.loop import LoopObservation, PausedRun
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

STORE_KEY = b"run-store-key-for-the-loop-tests-0123456789"
NEVER = timedelta(days=36500)


@dataclass
class Row:
    kind: str
    state: str  # index only: the sealed body decides
    principal: str | None
    call_tag: str | None
    value: bytes
    deadline: datetime


class SealedRunStore:
    """A durable :class:`~jevtools.runs.RunStore` over a dict (see the module docstring)."""

    durable = True

    def __init__(
        self,
        key: bytes = STORE_KEY,
        *,
        cipher: RunCipher | None = None,
        ttl: timedelta = RUN_TTL,
        executed_ttl: timedelta = EXECUTED_TTL,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._key = key
        self._cipher = cipher
        self.ttl, self.executed_ttl = ttl, executed_ttl
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.rows: dict[str, Row] = {}
        self._saved: dict[str, dict[str, Row]] = {}
        self._lock = threading.RLock()
        self.fail: set[str] = set()
        """Names of methods that raise ``RunStoreError`` (injected failures)."""

    # -- helpers ----------------------------------------------------------------------------------------------------

    def _check(self, name: str) -> None:
        if name in self.fail:
            raise RunStoreError(f"injected {name} failure")

    def _seal(self, row_key: str, kind: str, body: dict[str, Any], deadline: datetime) -> bytes:
        return seal_record(self._key, row_key, kind, body, written_at=self.clock(), expires_at=deadline,
                           cipher=self._cipher)  # fmt: skip

    def _open(self, row_key: str, kind: str) -> tuple[dict[str, Any], bool] | None:
        """``(body, expired)`` of a row (verified first; an unverifiable row raises, never expires), else ``None``."""
        row = self.rows.get(row_key)
        if row is None:
            return None
        body, expires_at = open_record(self._key, row_key, kind, row.value, cipher=self._cipher)
        return body, expires_at <= self.clock()

    def uses_key(self, key: bytes) -> bool:
        return hmac.compare_digest(key, self._key)

    def __len__(self) -> int:
        return sum(1 for r in self.rows.values() if r.kind == "run" and r.state == "paused")

    def in_doubt(self) -> list[str]:
        return [k for k, r in self.rows.items() if r.kind == "execution" and r.state == "running"]

    # -- protocol ---------------------------------------------------------------------------------------------------

    def bind(self, id_key_tag: str) -> None:
        self._check("bind")
        with self._lock:
            held = self._open(META_ROW_KEY, "meta")
            if held is None:
                now = self.clock()
                body = {"state": "bound", "id_key_tag": id_key_tag}
                sealed = self._seal(META_ROW_KEY, "meta", body, now + NEVER)
                self.rows[META_ROW_KEY] = Row("meta", "bound", None, None, sealed, now + NEVER)
                return
            if not hmac.compare_digest(str(held[0].get("id_key_tag", "")), id_key_tag):
                raise RunStoreError("the run store is bound to another id_key")

    def put_run(self, principal: str, run: PausedRun) -> bool:
        self._check("put_run")
        body = run_document(run, principal=principal)
        row_key = run_row_key(principal, run.pending_id)
        with self._lock:
            held = self._open(row_key, "run")
            if held is not None and held[0].get("state") == "claimed" and not held[1]:
                return False
            deadline = self.clock() + self.ttl
            self.rows[row_key] = Row("run", "paused", principal, run.call_tag,
                                     self._seal(row_key, "run", body, deadline), deadline)  # fmt: skip
        return True

    def claim_run(
        self, principal: str, pending_id: str, admit: Callable[[PausedRun], None]
    ) -> RunClaim | RunTaken | None:
        self._check("claim_run")
        row_key = run_row_key(principal, pending_id)
        with self._lock:
            held = self._open(row_key, "run")
            if held is None or held[1]:
                return None
            body = held[0]
            if body.get("state") == "claimed":
                return RunTaken(pending_id, body.get("spent_by"))
            run = run_from_document(body, pending_id, principal=principal)
            admit(run)
            token, now = secrets.token_hex(16), self.clock()
            saved = {row_key: self.rows[row_key]}
            siblings: list[tuple[str, str]] = []
            if run.call_tag is not None:
                for key, row in list(self.rows.items()):
                    if key == row_key or row.kind != "run" or row.state != "paused" or row.principal != principal:
                        continue
                    if row.call_tag != run.call_tag:
                        continue
                    try:
                        sibling = self._open(key, "run")
                    except RunRecordError:
                        continue
                    if sibling is None or sibling[1] or sibling[0].get("call_tag") != run.call_tag:
                        continue
                    siblings.append((key, str(sibling[0]["pending_id"])))
            for key, claimed_id, spent_by in [(row_key, pending_id, None), *((k, i, pending_id) for k, i in siblings)]:
                old = self.rows[key]
                saved[key] = old
                deadline = max(old.deadline, now + self.ttl)
                tomb = tombstone_document(claimed_id, principal, token, now, spent_by=spent_by)
                sealed = self._seal(key, "run", tomb, deadline)
                self.rows[key] = Row("run", "claimed", principal, None, sealed, deadline)
            self._saved[token] = saved
            return RunClaim(run, token)

    def release_run(self, principal: str, claim: RunClaim) -> None:
        self._check("release_run")
        with self._lock:
            for key, old in self._saved.pop(claim.token, {}).items():
                try:
                    held = self._open(key, "run")
                except RunRecordError:
                    continue
                if held is not None and held[0].get("state") == "claimed" and held[0].get("token") == claim.token:
                    self.rows[key] = old

    def begin_execution(self, principal: str, key: str, token: str, tool: str) -> ExecutionEntry:
        self._check("begin_execution")
        row_key = execution_row_key(principal, key)
        with self._lock:
            held = self._open(row_key, "execution")  # a row that does not verify raises: in doubt
            if held is not None:
                entry = execution_entry(held[0], principal=principal, key=key)
                if entry.state == "running" or not held[1]:
                    return entry
            now = self.clock()
            body = running_document(principal, key, token, tool, now)
            self.rows[row_key] = Row("execution", "running", principal, None,
                                     self._seal(row_key, "execution", body, now + NEVER), now + NEVER)  # fmt: skip
            return ExecutionEntry("claimed")

    def finish_execution(self, principal: str, key: str, token: str, observation: LoopObservation) -> None:
        self._check("finish_execution")
        row_key = execution_row_key(principal, key)
        with self._lock:
            held = self._open(row_key, "execution")
            if held is None or held[0].get("state") != "running" or held[0].get("token") != token:
                raise RunStoreError(f"{row_key}: not this claim's")
            now = self.clock()
            body = done_document(principal, key, token, str(held[0].get("tool")), observation, now)
            deadline = now + self.executed_ttl
            self.rows[row_key] = Row("execution", "done", principal, None,
                                     self._seal(row_key, "execution", body, deadline), deadline)  # fmt: skip

    def abort_execution(self, principal: str, key: str, token: str) -> None:
        self._check("abort_execution")  # durable: the row stays running (the executor may have run)

    def executed(self, principal: str, key: str) -> LoopObservation | None:
        self._check("executed")
        row_key = execution_row_key(principal, key)
        with self._lock:
            held = self._open(row_key, "execution")
        if held is None:
            return None
        entry = execution_entry(held[0], principal=principal, key=key)
        return entry.observation if entry.state == "done" and not held[1] else None
