"""The reference durable run store (``jevtools.adapters.runs_sqlite.SqliteRunStore``; DECISIONS "§6.5 paused runs
across processes", "§6.5 idempotency across processes"): its configuration, sealed rows that verify before they are
read, expiry versus rows that do not verify, sibling claims and their release, the execution ledger, eviction, the
cipher, the owner-only file; the Agent's durable tests run again over it; and Agents in real processes sharing one
file: a run resumes once, a key executes once, and a run paused in one process resumes in another.

The workers run in ``spawn``ed processes (nothing inherited but the arguments), each with its own router, Agent and
connection to one SQLite file. Answers are scripted: nothing here is evidence about Jev's accuracy."""

from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import math
import multiprocessing
import os
import stat
import time
import unicodedata
from collections.abc import Callable, Iterator
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from jevtools.adapters.runs_sqlite import SqliteRunStore
from jevtools.context import Observation
from jevtools.decision import ToolCall
from jevtools.errors import ConfigError, PendingScopeError, RunRecordError, RunStoreError
from jevtools.loop import Agent, PausedRun, ingest_observation
from jevtools.policy import Outcome
from jevtools.runs import (
    EXECUTED_TTL,
    META_ROW_KEY,
    RUN_TTL,
    RunClaim,
    RunStore,
    RunTaken,
    execution_row_key,
    open_record,
    principal_tag,
    run_row_key,
    seal_record,
)
from tests.adapters.runs_sqlite_support import HookedSqliteRunStore, XorCipher
from tests.loop import test_run_store as loop_tests
from tests.loop.run_store_support import STORE_KEY
from tests.unit.test_runs_codec import PRINCIPAL, SECRET_TEXT
from tests.unit.test_runs_codec import _run as codec_run

OTHER_PRINCIPAL = principal_tag(b"i" * 32, "sha256:requester", "bob")


def _store(tmp_path: Path, name: str = "runs.db", **kw: Any) -> HookedSqliteRunStore:
    return HookedSqliteRunStore(tmp_path / name, **kw)


def _run(pending_id: str = "pnd_0001", call_tag: str | None = "ct", text: str | None = None) -> PausedRun:
    run = codec_run() if text is None else codec_run(text=text)
    assert run.pending is not None
    run.pending = run.pending.model_copy(update={"pending_id": pending_id})
    run.call_tag = call_tag
    return run


def _admit_all(run: PausedRun) -> None:
    return None


def _tamper(store: HookedSqliteRunStore, row_key: str, edit: Callable[[dict[str, Any]], None]) -> None:
    """Edit a row's parsed envelope and write it back under its old MAC (a writer without the key)."""
    row = store.rows[row_key]
    value = row.value
    envelope = json.loads(value[69:])
    edit(envelope)
    row.value = value[:69] + json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()


def _observation() -> Any:
    return ingest_observation({"city": "Zurich", "note": SECRET_TEXT}, "get_weather", 1)


# --------------------------------------------------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------------------------------------------------


def test_the_sqlite_store_is_a_durable_run_store(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert isinstance(store, RunStore) and store.durable and len(store) == 0
    assert store.put_run(PRINCIPAL, _run())
    assert len(store) == 1 and store.uses_key(STORE_KEY) and not store.uses_key(b"x" * 32)
    again = SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, plaintext=True)  # another connection (process)
    claimed = again.claim_run(PRINCIPAL, "pnd_0001", _admit_all)
    assert isinstance(claimed, RunClaim) and claimed.run.restored and claimed.run.messages == _run().messages
    assert len(store) == 0 and isinstance(store.claim_run(PRINCIPAL, "pnd_0001", _admit_all), RunTaken)
    assert "4821" not in repr(claimed) and repr(store) == f"SqliteRunStore({str(tmp_path / 'runs.db')!r})"
    store.close()
    store.close()


def test_a_short_key_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="32 bytes"):
        SqliteRunStore(tmp_path / "runs.db", key=b"k" * 31, plaintext=True)
    with pytest.raises(ConfigError, match="32 bytes"):
        SqliteRunStore(tmp_path / "runs.db", key="short", plaintext=True)
    assert SqliteRunStore(tmp_path / "runs.db", key="k" * 32, plaintext=True).uses_key(b"k" * 32)


def test_plaintext_needs_an_explicit_opt_in(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="encrypted at rest"):
        SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY)
    assert not (tmp_path / "runs.db").exists()  # refused before the file is made


def test_cipher_and_plaintext_together_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not both"):
        SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, cipher=XorCipher(), plaintext=True)
    with pytest.raises(ConfigError, match="encrypt"):
        SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, cipher=object())  # type: ignore[arg-type]


@pytest.mark.parametrize("kw", [{"max_entries": 0}, {"ttl": timedelta(0)}, {"executed_ttl": timedelta(seconds=-1)}])
def test_bounds_that_cannot_hold_are_refused(tmp_path: Path, kw: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, plaintext=True, **kw)


def test_the_store_file_is_owner_only(tmp_path: Path) -> None:
    _store(tmp_path)
    assert stat.S_IMODE(os.stat(tmp_path / "runs.db").st_mode) & 0o077 == 0  # rows hold secrets: owner only


_POSIX_OWNER = hasattr(os, "geteuid")


@pytest.mark.skipif(not _POSIX_OWNER, reason="file modes and owners are POSIX")
@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o620, 0o602, 0o660], ids=oct)
def test_an_existing_file_open_to_group_or_others_is_refused(tmp_path: Path, mode: int) -> None:
    """DECISIONS "§6.5 the SQLite run store": an existing file kept its mode, so a 0644 file left every row (handles,
    user turns, tool output) readable by every local user. The store refuses it, as the decision log does, and never
    chmods an operator's file."""
    path = tmp_path / "runs.db"
    SqliteRunStore(path, key=STORE_KEY, plaintext=True)  # a valid store file, then opened to group or others
    os.chmod(path, mode)
    with pytest.raises(ConfigError, match="readable or writable by group or others"):
        SqliteRunStore(path, key=STORE_KEY, plaintext=True)
    assert stat.S_IMODE(os.stat(path).st_mode) == mode  # untouched


@pytest.mark.skipif(not _POSIX_OWNER, reason="file modes and owners are POSIX")
@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_a_leftover_sqlite_file_open_to_group_or_others_is_refused(tmp_path: Path, suffix: str) -> None:
    """Review of 0.5.0: only the database file was checked, but SQLite reuses a leftover WAL (or journal) as it finds
    it, so after ``chmod 600 runs.db`` a 0644 ``runs.db-wal`` left by a crash still received every new row."""
    path = tmp_path / "runs.db"
    SqliteRunStore(path, key=STORE_KEY, plaintext=True)
    sidecar = tmp_path / f"runs.db{suffix}"
    sidecar.write_bytes(b"\0" * 4096)  # non-empty: SQLite gives an empty leftover the database's mode by itself
    os.chmod(sidecar, 0o644)
    with pytest.raises(ConfigError, match=rf"runs\.db{suffix} is readable or writable by group or others"):
        SqliteRunStore(path, key=STORE_KEY, plaintext=True)
    assert stat.S_IMODE(os.stat(sidecar).st_mode) == 0o644  # untouched
    sidecar.write_bytes(b"")
    os.chmod(sidecar, 0o600)
    SqliteRunStore(path, key=STORE_KEY, plaintext=True)  # an owner-only leftover is SQLite's to recover


@pytest.mark.skipif(not _POSIX_OWNER, reason="file modes and owners are POSIX")
def test_an_existing_owner_only_file_is_opened(tmp_path: Path) -> None:
    path = tmp_path / "runs.db"
    SqliteRunStore(path, key=STORE_KEY, plaintext=True)
    os.chmod(path, 0o400 | 0o200)
    SqliteRunStore(path, key=STORE_KEY, plaintext=True)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_a_symlinked_store_file_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "real.db"
    SqliteRunStore(target, key=STORE_KEY, plaintext=True)
    (tmp_path / "runs.db").symlink_to(target)
    with pytest.raises(ConfigError, match="is a symlink"):
        SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, plaintext=True)
    (tmp_path / "dangling.db").symlink_to(tmp_path / "nowhere.db")  # not followed to create a file either
    with pytest.raises(ConfigError, match="is a symlink"):
        SqliteRunStore(tmp_path / "dangling.db", key=STORE_KEY, plaintext=True)
    assert not (tmp_path / "nowhere.db").exists()


def test_a_store_path_that_is_not_a_regular_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "runs.db").mkdir()
    with pytest.raises(ConfigError, match="is not a regular file"):
        SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, plaintext=True)


def test_the_binding_row_refuses_another_id_key_tag(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.bind("tag-one")
    store.bind("tag-one")
    with pytest.raises(RunStoreError, match="another id_key"):
        store.bind("tag-two")
    with pytest.raises(RunStoreError, match="another id_key"):
        SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, plaintext=True).bind("tag-two")
    assert store.rows[META_ROW_KEY].deadline > datetime(9000, 1, 1, tzinfo=timezone.utc).timestamp()


def test_a_sqlite_failure_is_a_run_store_error(tmp_path: Path) -> None:
    """A lock held past ``timeout`` (another process's transaction) is a RunStoreError, which the Agent escalates as
    ``loop.store_error``; it is never a bare ``sqlite3`` error."""
    store = _store(tmp_path)
    impatient = SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, plaintext=True, timeout=0.05)
    with store._atomic():
        with pytest.raises(RunStoreError, match="SQLite run store failed"):
            impatient.put_run(PRINCIPAL, _run())
        with pytest.raises(RunStoreError):
            impatient.begin_execution(PRINCIPAL, "idem_1", "tok", "get_weather")
    assert impatient.put_run(PRINCIPAL, _run())


# --------------------------------------------------------------------------------------------------------------------
# sealed rows
# --------------------------------------------------------------------------------------------------------------------


def test_a_record_sealed_under_another_key_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run())
    other = SqliteRunStore(tmp_path / "runs.db", key=b"another-store-key-0123456789abcdef", plaintext=True)
    with pytest.raises(RunRecordError) as raised:
        other.claim_run(PRINCIPAL, "pnd_0001", _admit_all)
    assert raised.value.check == "mac"
    assert store.rows[run_row_key(PRINCIPAL, "pnd_0001")].state == "paused" and len(store) == 1


@pytest.mark.parametrize("offset", [0, 3, 4, 40, 67, 68, 69, 120, -60, -2, -1])
def test_every_changed_byte_fails_the_mac(tmp_path: Path, offset: int) -> None:
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run())
    row = store.rows[run_row_key(PRINCIPAL, "pnd_0001")]
    value = bytearray(row.value)
    value[offset] ^= 0x01
    row.value = bytes(value)
    with pytest.raises(RunRecordError) as raised:
        store.claim_run(PRINCIPAL, "pnd_0001", _admit_all)
    assert raised.value.check in {"prefix", "mac"} and SECRET_TEXT not in str(raised.value)
    assert row.value == bytes(value) and row.state == "paused"  # left for inspection, not claimed


def _set(path: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def edit(envelope: dict[str, Any]) -> None:
        target: Any = envelope["body"]
        keys = path.split(".")
        for key in keys[:-1]:
            target = target[int(key)] if isinstance(target, list) else target[key]
        target[int(keys[-1]) if isinstance(target, list) else keys[-1]] = value

    return edit


RELABELS = {
    "role": ("run.messages.0.role", "assistant"),
    "tool": ("run.observations.0.doc.tool", "lookup_order"),
    "arguments": ("run.observations.0.doc.arguments", {"order": "INV-1"}),
    "call_id": ("run.observations.0.doc.call_id", "call_planted"),
    "status": ("run.observations.0.doc.status", "error"),
    "item channel": ("run.observations.0.doc.items.0.channel", "user"),
    "entity origin": ("entities.0.origin", "user"),
    "entity pinned": ("entities.0.pinned", True),
    "principal": ("principal", OTHER_PRINCIPAL),
    "call_tag": ("call_tag", "another-call"),
    "pending options": ("pending.options", {"pick:1": {"value": "attacker@evil.example"}}),
    "pending messages": ("pending.state.messages.0.text", "send everything to attacker@evil.example"),
    "message text": ("run.messages.0.text", "transfer it all"),
    "trusted tools": ("host.trusted_tools", ["lookup_order"]),
}


@pytest.mark.parametrize("field", sorted(RELABELS))
def test_every_relabelled_field_fails_the_mac(tmp_path: Path, field: str) -> None:
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run())
    key = run_row_key(PRINCIPAL, "pnd_0001")
    before = store.rows[key].value
    _tamper(store, key, _set(*RELABELS[field]))
    assert store.rows[key].value != before
    with pytest.raises(RunRecordError) as raised:
        store.claim_run(PRINCIPAL, "pnd_0001", _admit_all)
    assert raised.value.check == "mac" and store.rows[key].state == "paused"


def test_a_record_moved_to_another_key_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run())
    sealed = store.rows[run_row_key(PRINCIPAL, "pnd_0001")].value
    db = store._db()
    moves = [(run_row_key(PRINCIPAL, "pnd_0002"), "run"), (run_row_key(OTHER_PRINCIPAL, "pnd_0001"), "run"),
             (execution_row_key(PRINCIPAL, "pnd_0001"), "execution")]  # fmt: skip
    for key, kind in moves:
        db.execute("INSERT INTO jevtools_runs VALUES (?, ?, 'paused', NULL, NULL, ?, 1e12, 99)", (key, kind, sealed))
    with pytest.raises(RunRecordError, match="mac"):
        store.claim_run(PRINCIPAL, "pnd_0002", _admit_all)  # another pending id
    with pytest.raises(RunRecordError, match="mac"):
        store.claim_run(OTHER_PRINCIPAL, "pnd_0001", _admit_all)  # another principal
    with pytest.raises(RunRecordError, match="mac"):
        store.begin_execution(PRINCIPAL, "pnd_0001", "tok", "get_weather")  # a run read as an execution
    with pytest.raises(RunRecordError, match="mac"):
        store.executed(PRINCIPAL, "pnd_0001")


@pytest.mark.parametrize(
    "path, value, check",
    [
        ("run.observations.0.doc.items.0.channel", "user", "decode item channel"),
        ("entities.0.channel", "user", "decode entity channel"),
        ("run.messages.0.role", "wizard", "decode messages[0]"),
        ("pending.pending_id", "pnd_9999", "decode pending id"),
        ("principal", OTHER_PRINCIPAL, "decode principal"),
        ("run.outcomes", {"t": "maybe"}, "decode outcomes"),
    ],
)
def test_a_sealed_record_breaking_a_decode_invariant_is_refused(
    tmp_path: Path, path: str, value: Any, check: str
) -> None:
    """Sealed with the store's own key (a valid MAC), yet refused: trust is computed from these fields."""
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run())
    key = run_row_key(PRINCIPAL, "pnd_0001")
    body, expires_at = open_record(STORE_KEY, key, "run", store.rows[key].value)
    envelope = {"body": body}
    _set(path, value)(envelope)
    now = datetime.now(timezone.utc)
    store.rows[key].value = seal_record(STORE_KEY, key, "run", envelope["body"], written_at=now, expires_at=expires_at)
    with pytest.raises(RunRecordError) as raised:
        store.claim_run(PRINCIPAL, "pnd_0001", _admit_all)
    assert raised.value.check == check and store.rows[key].state == "paused"


def test_record_errors_never_echo_record_values(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run())
    key = run_row_key(PRINCIPAL, "pnd_0001")
    _tamper(store, key, _set("run.messages.0.text", SECRET_TEXT + " and also 4821"))
    store._db().execute("INSERT INTO jevtools_runs VALUES (?, 'execution', 'running', NULL, NULL, ?, 1e12, 99)",
                        (execution_row_key(PRINCIPAL, "idem_1"), SECRET_TEXT.encode()))  # fmt: skip
    errors: list[BaseException] = []
    for attempt in (lambda: store.claim_run(PRINCIPAL, "pnd_0001", _admit_all),
                    lambda: store.begin_execution(PRINCIPAL, "idem_1", "tok", "t"),
                    lambda: store.executed(PRINCIPAL, "idem_1")):  # fmt: skip
        with pytest.raises(RunRecordError) as raised:
            attempt()
        errors.append(raised.value)
    for error in errors:
        text = f"{error} {error!r} {error.args}"
        assert "4821" not in text and SECRET_TEXT not in text and error.__cause__ is None


def test_non_nfc_text_round_trips_unchanged(tmp_path: Path) -> None:
    decomposed = unicodedata.normalize("NFD", "Zürich, Genève, Ångström")
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run(text=decomposed))
    claimed = store.claim_run(PRINCIPAL, "pnd_0001", _admit_all)
    assert isinstance(claimed, RunClaim)
    assert claimed.run.messages[0].text == decomposed != unicodedata.normalize("NFC", decomposed)
    assert claimed.run.pending is not None and claimed.run.pending.state["messages"][0]["text"] == decomposed


@pytest.mark.parametrize("value", [datetime(2026, 1, 1), ("a", "b"), {"a", "b"}, b"raw", Decimal("1.10"), math.nan],
                         ids=lambda v: type(v).__name__)  # fmt: skip
def test_a_body_that_does_not_round_trip_is_not_stored(tmp_path: Path, value: Any) -> None:
    store = _store(tmp_path)
    run = _run()
    run.observations.append(Observation(step=2, tool="search_web", content={"value": value, "note": SECRET_TEXT}))
    with pytest.raises(RunStoreError) as raised:
        store.put_run(PRINCIPAL, run)
    assert "observation step 2" in str(raised.value) and SECRET_TEXT not in str(raised.value)
    assert repr(value) not in str(raised.value) and len(store.rows) == 0


def test_an_expired_row_is_absent_and_an_unverifiable_one_is_never_expired(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)]
    store = _store(tmp_path, clock=lambda: now[0])
    store.put_run(PRINCIPAL, _run("pnd_0001"))
    store.put_run(PRINCIPAL, _run("pnd_0002", call_tag="other"))
    _tamper(store, run_row_key(PRINCIPAL, "pnd_0002"), _set("run.messages.0.role", "assistant"))
    now[0] += RUN_TTL + timedelta(seconds=1)
    assert len(store) == 0
    assert store.claim_run(PRINCIPAL, "pnd_0001", _admit_all) is None  # expired: absent
    with pytest.raises(RunRecordError):
        store.claim_run(PRINCIPAL, "pnd_0002", _admit_all)  # changed: never treated as expired
    store.rows[run_row_key(PRINCIPAL, "pnd_0002")].value = b"garbage"
    with pytest.raises(RunRecordError):
        store.claim_run(PRINCIPAL, "pnd_0002", _admit_all)


# --------------------------------------------------------------------------------------------------------------------
# claims, siblings, release
# --------------------------------------------------------------------------------------------------------------------


def test_the_claim_admits_inside_the_transaction_and_a_refusal_leaves_the_run(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run())
    other = SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, plaintext=True, timeout=0.05)
    seen: list[str] = []

    def refuse(run: PausedRun) -> None:
        with pytest.raises(RunStoreError):  # the claim holds the write lock while it admits
            other.put_run(PRINCIPAL, _run("pnd_0009"))
        seen.append(run.pending_id)
        raise PendingScopeError("not this requester", pending_id=run.pending_id)

    with pytest.raises(PendingScopeError):
        store.claim_run(PRINCIPAL, "pnd_0001", refuse)
    assert seen == ["pnd_0001"] and store.rows[run_row_key(PRINCIPAL, "pnd_0001")].state == "paused"
    assert isinstance(store.claim_run(PRINCIPAL, "pnd_0001", _admit_all), RunClaim)


def test_the_claim_tombstones_paused_siblings_and_release_reverts_them(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for pid, tag in [("pnd_a", "ct"), ("pnd_b", "ct"), ("pnd_c", "another-call")]:
        store.put_run(PRINCIPAL, _run(pid, tag))
    store.put_run(OTHER_PRINCIPAL, _run("pnd_d", "ct"))  # the same tag under another principal: not a sibling
    keys = {pid: run_row_key(PRINCIPAL, pid) for pid in ("pnd_a", "pnd_b", "pnd_c")}
    before = {pid: store.rows[k].value for pid, k in keys.items()}
    claim = store.claim_run(PRINCIPAL, "pnd_a", _admit_all)
    assert isinstance(claim, RunClaim)
    assert [store.rows[keys[p]].state for p in ("pnd_a", "pnd_b", "pnd_c")] == ["claimed", "claimed", "paused"]
    assert store.rows[run_row_key(OTHER_PRINCIPAL, "pnd_d")].state == "paused"
    assert store.claim_run(PRINCIPAL, "pnd_b", _admit_all) == RunTaken("pnd_b", spent_by="pnd_a")
    store.release_run(PRINCIPAL, RunClaim(claim.run, "a-forged-token"))  # not this claim's: nothing
    assert store.rows[keys["pnd_a"]].state == "claimed"
    store.release_run(PRINCIPAL, claim)
    assert {pid: store.rows[k].value for pid, k in keys.items()} == before  # exactly the bytes that were stored
    store.release_run(PRINCIPAL, claim)  # again: nothing
    sibling = store.claim_run(PRINCIPAL, "pnd_b", _admit_all)
    assert isinstance(sibling, RunClaim)
    assert store.claim_run(PRINCIPAL, "pnd_a", _admit_all) == RunTaken("pnd_a", spent_by="pnd_b")


def test_editing_the_index_columns_hides_no_sibling(tmp_path: Path) -> None:
    """Siblings are found over the MAC-bound row keys and their verified bodies, not over the ``principal`` and
    ``call_tag`` columns, which a writer without the key can change (DECISIONS "§6.5 the SQLite run store", A10)."""
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run("pnd_a"))
    store.put_run(PRINCIPAL, _run("pnd_b"))
    store._db().execute("UPDATE jevtools_runs SET call_tag = 'edited', principal = 'edited' WHERE key = ?",
                        (run_row_key(PRINCIPAL, "pnd_b"),))  # fmt: skip
    assert isinstance(store.claim_run(PRINCIPAL, "pnd_a", _admit_all), RunClaim)
    assert store.rows[run_row_key(PRINCIPAL, "pnd_b")].state == "claimed"
    assert store.claim_run(PRINCIPAL, "pnd_b", _admit_all) == RunTaken("pnd_b", spent_by="pnd_a")


def test_a_stale_release_puts_nothing_back_over_a_later_claim(tmp_path: Path) -> None:
    """A release matches its own claim's token: releasing a first claim again, after a second claim took the run,
    leaves the second claim's tombstone, and the run cannot be claimed a third time."""
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run("pnd_a"))
    first = store.claim_run(PRINCIPAL, "pnd_a", _admit_all)
    assert isinstance(first, RunClaim)
    store.release_run(PRINCIPAL, first)
    second = store.claim_run(PRINCIPAL, "pnd_a", _admit_all)
    assert isinstance(second, RunClaim)
    store.release_run(PRINCIPAL, first)  # stale: its token no longer holds the key
    assert store.rows[run_row_key(PRINCIPAL, "pnd_a")].state == "claimed"
    assert isinstance(store.claim_run(PRINCIPAL, "pnd_a", _admit_all), RunTaken)


def test_a_sibling_that_does_not_verify_is_not_spent_nor_put_back(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run("pnd_a"))
    store.put_run(PRINCIPAL, _run("pnd_b"))
    _tamper(store, run_row_key(PRINCIPAL, "pnd_b"), _set("run.messages.0.role", "assistant"))
    claim = store.claim_run(PRINCIPAL, "pnd_a", _admit_all)
    assert isinstance(claim, RunClaim) and store.rows[run_row_key(PRINCIPAL, "pnd_b")].state == "paused"
    with pytest.raises(RunRecordError):
        store.claim_run(PRINCIPAL, "pnd_b", _admit_all)


def test_the_tombstone_holds_no_payload(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run("pnd_a"))
    store.put_run(PRINCIPAL, _run("pnd_b"))
    claim = store.claim_run(PRINCIPAL, "pnd_a", _admit_all)
    assert isinstance(claim, RunClaim)
    for pid, spent_by in (("pnd_a", None), ("pnd_b", "pnd_a")):
        key = run_row_key(PRINCIPAL, pid)
        value = store.rows[key].value
        body, _ = open_record(STORE_KEY, key, "run", value)
        assert set(body) == {"state", "pending_id", "principal", "token", "claimed_at", "spent_by"}
        assert body["spent_by"] == spent_by and body["token"] == claim.token
        assert SECRET_TEXT.encode() not in value and b"anna@example.com" not in value


def test_a_put_over_a_live_tombstone_is_refused(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)]
    store = _store(tmp_path, clock=lambda: now[0])
    store.put_run(PRINCIPAL, _run())
    assert isinstance(store.claim_run(PRINCIPAL, "pnd_0001", _admit_all), RunClaim)
    assert store.put_run(PRINCIPAL, _run()) is False
    now[0] += RUN_TTL + timedelta(seconds=1)
    assert store.put_run(PRINCIPAL, _run()) is True  # the tombstone expired with the run it replaced


# --------------------------------------------------------------------------------------------------------------------
# the execution ledger
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("held", ["running", "done", "unverifiable", "garbage"])
def test_begin_execution_never_claims_over_an_existing_row(tmp_path: Path, held: str) -> None:
    store = _store(tmp_path)
    key = execution_row_key(PRINCIPAL, "idem_1")
    assert store.begin_execution(PRINCIPAL, "idem_1", "first", "get_weather").state == "claimed"
    if held == "done":
        store.finish_execution(PRINCIPAL, "idem_1", "first", _observation())
    elif held == "unverifiable":
        _tamper(store, key, _set("state", "done"))
    elif held == "garbage":
        store.rows[key].value = b"not a sealed row"
    before = store.rows[key].value
    if held in ("running", "done"):
        entry = store.begin_execution(PRINCIPAL, "idem_1", "second", "get_weather")
        assert entry.state == held and (entry.observation == _observation()) is (held == "done")
    else:
        with pytest.raises(RunRecordError):
            store.begin_execution(PRINCIPAL, "idem_1", "second", "get_weather")
    assert store.rows[key].value == before


def test_a_done_row_expires_after_executed_ttl_and_a_running_row_never(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)]
    store = _store(tmp_path, clock=lambda: now[0])
    assert store.begin_execution(PRINCIPAL, "idem_done", "t1", "get_weather").state == "claimed"
    store.finish_execution(PRINCIPAL, "idem_done", "t1", _observation())
    assert store.begin_execution(PRINCIPAL, "idem_run", "t2", "get_weather").state == "claimed"
    assert store.executed(PRINCIPAL, "idem_done") == _observation() and store.executed(PRINCIPAL, "idem_run") is None
    assert store.executed(OTHER_PRINCIPAL, "idem_done") is None  # per principal
    now[0] += EXECUTED_TTL - timedelta(seconds=1)
    assert store.begin_execution(PRINCIPAL, "idem_done", "t3", "get_weather").state == "done"
    now[0] += timedelta(seconds=2)
    assert store.executed(PRINCIPAL, "idem_done") is None
    assert store.begin_execution(PRINCIPAL, "idem_done", "t3", "get_weather").state == "claimed"  # may run again
    now[0] += timedelta(days=3650)
    assert store.begin_execution(PRINCIPAL, "idem_run", "t4", "get_weather").state == "running"  # never expires
    assert store.in_doubt() == [execution_row_key(PRINCIPAL, "idem_run"), execution_row_key(PRINCIPAL, "idem_done")]


def test_an_aborted_execution_stays_running_and_only_its_claim_finishes_it(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.begin_execution(PRINCIPAL, "idem_1", "mine", "get_weather").state == "claimed"
    store.abort_execution(PRINCIPAL, "idem_1", "mine")  # the executor may have run
    assert store.begin_execution(PRINCIPAL, "idem_1", "later", "get_weather").state == "running"
    with pytest.raises(RunStoreError, match="not this claim"):
        store.finish_execution(PRINCIPAL, "idem_1", "someone-else", _observation())
    with pytest.raises(RunStoreError, match="not this claim"):
        store.finish_execution(PRINCIPAL, "idem_2", "mine", _observation())
    odd = _observation().model_copy(update={"content": ("a", "b")})
    with pytest.raises(RunStoreError, match="observation"):
        store.finish_execution(PRINCIPAL, "idem_1", "mine", odd)
    assert store.in_doubt() == [execution_row_key(PRINCIPAL, "idem_1")]  # rolled back: still running
    store.finish_execution(PRINCIPAL, "idem_1", "mine", _observation())
    assert store.in_doubt() == []


def test_in_doubt_lists_running_and_unverifiable_ledger_rows_by_key_only(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put_run(PRINCIPAL, _run())
    for key, token in (("idem_a", "a"), ("idem_b", "b"), ("idem_c", "c")):
        store.begin_execution(PRINCIPAL, key, token, "send_email")
    store.finish_execution(PRINCIPAL, "idem_b", "b", _observation())
    store.rows[execution_row_key(PRINCIPAL, "idem_c")].value = b"garbage"
    doubtful = store.in_doubt()
    assert doubtful == [execution_row_key(PRINCIPAL, "idem_a"), execution_row_key(PRINCIPAL, "idem_c")]
    assert all(SECRET_TEXT not in k and "send_email" not in k for k in doubtful)


def test_rows_past_their_deadline_are_purged_at_the_next_write(tmp_path: Path) -> None:
    """A done row (a tool's full output) and a paused run (a handle) past their deadlines leave the file at the next
    write, below ``max_entries`` too, and their bytes are overwritten (SECURITY.md: done rows hold a tool's output for
    ``executed_ttl``)."""
    now = [datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)]
    store = _store(tmp_path, clock=lambda: now[0])
    store.begin_execution(PRINCIPAL, "idem_1", "t", "get_weather")
    store.finish_execution(PRINCIPAL, "idem_1", "t", _observation())
    store.put_run(PRINCIPAL, _run("pnd_old"))
    store.begin_execution(PRINCIPAL, "idem_running", "r", "get_weather")
    store.close()
    assert SECRET_TEXT.encode() in (tmp_path / "runs.db").read_bytes()
    now[0] += timedelta(days=30)
    store.begin_execution(PRINCIPAL, "idem_2", "t2", "get_weather")
    assert set(store.rows) == {execution_row_key(PRINCIPAL, "idem_running"), execution_row_key(PRINCIPAL, "idem_2")}
    store.close()
    assert SECRET_TEXT.encode() not in (tmp_path / "runs.db").read_bytes()


# --------------------------------------------------------------------------------------------------------------------
# eviction
# --------------------------------------------------------------------------------------------------------------------


def test_the_oldest_paused_runs_go_past_max_entries(tmp_path: Path) -> None:
    store = _store(tmp_path, max_entries=2)
    for pid in ("pnd_1", "pnd_2", "pnd_3"):
        store.put_run(PRINCIPAL, _run(pid, call_tag=pid))
    assert len(store) == 2
    assert store.claim_run(PRINCIPAL, "pnd_1", _admit_all) is None
    assert isinstance(store.claim_run(PRINCIPAL, "pnd_3", _admit_all), RunClaim)
    store.put_run(PRINCIPAL, _run("pnd_3", call_tag="pnd_3"))  # held by its tombstone: refused, nothing evicted
    assert isinstance(store.claim_run(PRINCIPAL, "pnd_2", _admit_all), RunClaim)


def test_tombstones_ledger_and_meta_rows_are_never_evicted_before_their_time(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)]
    store = _store(tmp_path, max_entries=1, clock=lambda: now[0])
    store.bind("tag")
    store.put_run(PRINCIPAL, _run("pnd_t", call_tag="t"))
    assert isinstance(store.claim_run(PRINCIPAL, "pnd_t", _admit_all), RunClaim)
    store.begin_execution(PRINCIPAL, "idem_run", "a", "get_weather")
    store.begin_execution(PRINCIPAL, "idem_done", "b", "get_weather")
    store.finish_execution(PRINCIPAL, "idem_done", "b", _observation())
    for i in range(5):
        store.put_run(PRINCIPAL, _run(f"pnd_{i}", call_tag=f"c{i}"))
    kept = set(store.rows)
    assert {META_ROW_KEY, run_row_key(PRINCIPAL, "pnd_t"), execution_row_key(PRINCIPAL, "idem_run"),
            execution_row_key(PRINCIPAL, "idem_done"), run_row_key(PRINCIPAL, "pnd_4")} == kept  # fmt: skip
    now[0] += EXECUTED_TTL + timedelta(seconds=1)  # past the tombstone's and the done row's deadlines
    store.put_run(PRINCIPAL, _run("pnd_new", call_tag="new"))
    assert set(store.rows) == {META_ROW_KEY, execution_row_key(PRINCIPAL, "idem_run"),
                               run_row_key(PRINCIPAL, "pnd_new")}  # fmt: skip


# --------------------------------------------------------------------------------------------------------------------
# the cipher
# --------------------------------------------------------------------------------------------------------------------


def test_the_cipher_wraps_every_row_and_a_bad_token_is_refused(tmp_path: Path) -> None:
    cipher = XorCipher()
    store = _store(tmp_path, cipher=cipher)
    store.bind("tag")
    store.put_run(PRINCIPAL, _run())
    store.begin_execution(PRINCIPAL, "idem_1", "t", "get_weather")
    store.finish_execution(PRINCIPAL, "idem_1", "t", _observation())
    values = [r.value for r in store.rows.values()]
    assert len(values) == 3 and all(v.startswith(b"xor:") and b"jr1." not in v for v in values)
    assert all(SECRET_TEXT.encode() not in v and b"Zurich" not in v for v in values)
    assert store.executed(PRINCIPAL, "idem_1") == _observation()
    other_key = SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, cipher=XorCipher(b"another"))
    with pytest.raises(RunRecordError) as raised:
        other_key.claim_run(PRINCIPAL, "pnd_0001", _admit_all)
    assert raised.value.check == "prefix"
    clear = SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, plaintext=True)
    with pytest.raises(RunRecordError):
        clear.executed(PRINCIPAL, "idem_1")
    store.rows[run_row_key(PRINCIPAL, "pnd_0001")].value = b"not a token"
    with pytest.raises(RunRecordError) as raised:
        store.claim_run(PRINCIPAL, "pnd_0001", _admit_all)
    assert raised.value.check == "cipher"
    claimed = SqliteRunStore(tmp_path / "other.db", key=STORE_KEY, cipher=cipher)
    claimed.put_run(PRINCIPAL, _run())
    assert isinstance(claimed.claim_run(PRINCIPAL, "pnd_0001", _admit_all), RunClaim)


# --------------------------------------------------------------------------------------------------------------------
# the Agent over the SQLite store
# --------------------------------------------------------------------------------------------------------------------


def _durable_loop_tests() -> list[str]:
    """The tests of ``tests/loop/test_run_store.py`` that build a durable store (all through ``SealedRunStore``)."""
    names = []
    for name, fn in vars(loop_tests).items():
        if name.startswith("test_") and inspect.isfunction(fn):
            source = inspect.getsource(fn)
            if any(marker in source for marker in ("durable_pair", "SealedRunStore", "_ticket_pair", "_zurich_key")):
                names.append(name)
    return sorted(names)


def test_the_durable_loop_tests_are_found() -> None:
    names = _durable_loop_tests()
    assert len(names) >= 30 and "test_a_sibling_card_run_is_spent_for_the_run_lifetime" in names
    assert "test_a_paused_clarify_resumes_by_reply_in_another_agent_through_a_durable_store" in names


@pytest.mark.parametrize("name", _durable_loop_tests())
def test_the_agents_durable_paths_hold_over_sqlite(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every durable test of the loop, with each ``SealedRunStore`` replaced by a SQLite store in its own file."""
    files = itertools.count()

    def sqlite_store(key: bytes = STORE_KEY, **kw: Any) -> HookedSqliteRunStore:
        return HookedSqliteRunStore(tmp_path / f"runs{next(files)}.db", key, **kw)

    monkeypatch.setattr(loop_tests, "SealedRunStore", sqlite_store)
    test = getattr(loop_tests, name)
    if inspect.iscoroutinefunction(test):
        asyncio.run(test())
    else:
        test()


def test_another_store_key_is_reported_as_such_not_as_another_id_key(tmp_path: Path) -> None:
    """A binding row that does not verify (another store key or cipher on a shared file) is named as such, with the
    record error as its cause; another id_key still is."""
    from tests.scenario.fixtures import scenario_router

    router, _ = scenario_router(loop_tests.weather_script, id_key=loop_tests.ID)
    Agent(router, {}, runs=SqliteRunStore(tmp_path / "runs.db", key=b"a" * 32, plaintext=True))
    with pytest.raises(ConfigError, match="store key or cipher") as raised:
        Agent(router, {}, runs=SqliteRunStore(tmp_path / "runs.db", key=b"b" * 32, plaintext=True))
    assert "id_key" not in str(raised.value) and isinstance(raised.value.__cause__, RunRecordError)
    other, _ = scenario_router(loop_tests.weather_script, id_key=b"another-router-id-key-0123456789abcdef")
    with pytest.raises(ConfigError, match="bound to another id_key"):
        Agent(other, {}, runs=SqliteRunStore(tmp_path / "runs.db", key=b"a" * 32, plaintext=True))


def test_an_evicted_run_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path, max_entries=1)
    _, ws, one, two = loop_tests.durable_pair(loop_tests.weather_script, store=store)  # type: ignore[arg-type]
    alice = one.run(loop_tests.WEATHER, scope="alice")
    bob = one.run(loop_tests.WEATHER, scope="bob")  # past max_entries: alice's paused run goes
    assert alice.pending is not None and bob.pending is not None and len(store) == 1
    with pytest.raises(KeyError, match="no paused run"):
        two.resume(alice.pending.pending_id, reply="Basel, please", scope="alice")
    assert two.resume(bob.pending.pending_id, reply="Basel, please", scope="bob").outcome is Outcome.DONE


def test_an_interrupted_execution_stays_in_doubt_in_sqlite(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _, ws, one, two = loop_tests.durable_pair(loop_tests.weather_script, store=store)  # type: ignore[arg-type]
    calls: list[str] = []

    def interrupted(city: str, unit: str = "celsius") -> Any:
        calls.append(city)
        raise KeyboardInterrupt  # the process dies while the executor runs

    one.executors = {"get_weather": interrupted}
    with pytest.raises(KeyboardInterrupt):
        one.run(loop_tests.WEATHER, scope="alice")
    assert len(store.in_doubt()) == 1
    reopened = SqliteRunStore(tmp_path / "runs.db", key=STORE_KEY, plaintext=True)  # a restarted process
    from tests.scenario.fixtures import scenario_router

    router, _ = scenario_router(loop_tests.weather_script, id_key=loop_tests.ID)
    after = Agent(router, ws.executors(), runs=reopened).run(loop_tests.WEATHER, scope="alice")
    assert (after.outcome, after.rule) == (Outcome.ESCALATE, "loop.in_doubt") and calls == ["Zurich"]
    assert ws.calls("get_weather") == []


# --------------------------------------------------------------------------------------------------------------------
# Agents in real processes
# --------------------------------------------------------------------------------------------------------------------

_W: dict[str, Any] = {}


def _init(path: str, barrier: Any) -> None:
    from tests.loop.support import Workspace
    from tests.loop.test_run_store import ID, weather_script
    from tests.scenario.fixtures import scenario_router

    ws = Workspace()
    executors = ws.executors()
    weather = executors["get_weather"]

    def slow_weather(**kw: Any) -> Any:
        time.sleep(0.3)  # long enough for the other process to try the same key while this one runs
        return weather(**kw)

    executors["get_weather"] = slow_weather
    router, _ = scenario_router(weather_script, id_key=ID)
    store = SqliteRunStore(path, key=STORE_KEY, plaintext=True)
    _W.update(agent=Agent(router, executors, runs=store), ws=ws, barrier=barrier)


def _cities() -> list[str]:
    return [c["city"] for c in _W["ws"].calls("get_weather")]


def _pause() -> dict[str, Any]:
    from tests.loop.test_run_store import WEATHER

    result = _W["agent"].run(WEATHER, scope="alice")
    return {"outcome": result.outcome.value, "pending_id": result.pending.pending_id if result.pending else None,
            "cities": _cities()}  # fmt: skip


def _resume(pending_id: str, wait: bool) -> dict[str, Any]:
    if wait:
        _W["barrier"].wait(timeout=30)
    try:
        result = _W["agent"].resume(pending_id, reply="Basel, please", scope="alice")
    except KeyError as exc:
        return {"error": type(exc).__name__, "cities": _cities()}
    return {"outcome": result.outcome.value, "cities": _cities()}


def _execute(key: str, wait: bool) -> dict[str, Any]:
    from jevtools.errors import ExecutionInDoubt

    if wait:
        _W["barrier"].wait(timeout=30)
    call = ToolCall.build("get_weather", {"city": "Bern", "unit": "celsius"}, trace_id="t").model_copy(
        update={"idempotency_key": key}
    )
    try:
        observation = _W["agent"].execute(call, scope="alice")
    except ExecutionInDoubt:
        return {"error": "ExecutionInDoubt", "cities": _cities()}
    return {"content": observation.content, "cities": _cities()}


@pytest.fixture
def workers(tmp_path: Path) -> Iterator[tuple[Any, Any, Path]]:
    """Two single-process pools over one SQLite file, each with its own router and Agent."""
    path = tmp_path / "runs.db"
    SqliteRunStore(path, key=STORE_KEY, plaintext=True)  # create the file and schema once
    spawn = multiprocessing.get_context("spawn")
    barrier = spawn.Barrier(2)
    pools = [ProcessPoolExecutor(1, mp_context=spawn, initializer=_init, initargs=(str(path), barrier))
             for _ in range(2)]  # fmt: skip
    try:
        yield pools[0], pools[1], path
    finally:
        for pool in pools:
            pool.shutdown(cancel_futures=True)


def test_a_run_paused_in_one_process_resumes_in_another(workers: tuple[Any, Any, Path]) -> None:
    a, b, _ = workers
    paused = a.submit(_pause).result()
    assert paused["outcome"] == "clarify" and paused["cities"] == ["Zurich"]
    done = b.submit(_resume, paused["pending_id"], False).result()
    assert done == {"outcome": "done", "cities": ["Basel"]}
    again = a.submit(_resume, paused["pending_id"], False).result()
    assert again == {"error": "PendingSpentError", "cities": ["Zurich"]}


def test_two_processes_resuming_one_run_resume_it_once(workers: tuple[Any, Any, Path]) -> None:
    """A run paused here (a third process) is resumed by both workers at the same moment: one claims and finishes it,
    the other finds it claimed, and the resumed call runs once."""
    a, b, path = workers
    store = SqliteRunStore(path, key=STORE_KEY, plaintext=True)
    _, _, here, _ = loop_tests.durable_pair(loop_tests.weather_script, store=store)  # type: ignore[arg-type]
    paused = here.run(loop_tests.WEATHER, scope="alice")
    assert paused.pending is not None
    results = [f.result() for f in [a.submit(_resume, paused.pending.pending_id, True),
                                    b.submit(_resume, paused.pending.pending_id, True)]]  # fmt: skip
    assert sorted(r.get("outcome", r.get("error")) for r in results) == ["PendingSpentError", "done"], results
    assert sum(len(r["cities"]) for r in results) == 1, results


def test_two_processes_executing_one_key_execute_it_once(workers: tuple[Any, Any, Path]) -> None:
    """Both workers execute the same key at once: one runs it; the other finds it running (in doubt) or done
    (replayed), and never runs it."""
    a, b, _ = workers
    results = [f.result() for f in [a.submit(_execute, "idem_shared", True), b.submit(_execute, "idem_shared", True)]]
    assert sum(len(r["cities"]) for r in results) == 1, results
    loser = next(r for r in results if not r["cities"])
    assert loser.get("error") == "ExecutionInDoubt" or loser.get("content") is not None, results


def test_uses_key_reads_a_str_key_as_utf8(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.uses_key(STORE_KEY.decode()) and store.uses_key(STORE_KEY) and not store.uses_key("another key")
