"""``jevtools.trace_store``: the reference :class:`DirectoryTraceStore` (one file per trace, exact ``to_json()`` bytes,
atomic, owner-only, symlinks refused) and :func:`card_chain` (the cards a stored click answered). Scripted answers
only (the §13 walk-through)."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from jevtools.demo import scripts
from jevtools.demo.scenario import scenario_context, scenario_messages, scenario_router
from jevtools.trace import Trace, signature_problem, verify
from jevtools.trace_store import (
    TRACE_ID,
    DirectoryTraceStore,
    ReadableTraceStore,
    TraceStore,
    TraceStoreUnsafe,
    card_chain,
    card_identity,
    trace_digest,
)

KEY = "trace-key-0123456789abcdef-0001"
POSIX = pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX owner and mode bits")


def card_and_click(**kw: Any) -> tuple[Any, Trace, Trace]:
    """The R2 confirm card and the ``ok`` click on it (the router, the card's trace, the click's trace)."""
    router, _ = scenario_router(scripts.R2, **kw)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    click = router.resume(card.pending_id or "", selection="ok")
    assert card.trace is not None and click.trace is not None and not click.trace.rounds
    return router, card.trace, click.trace


def files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


@pytest.fixture
def traces() -> tuple[Any, Trace, Trace]:
    return card_and_click()


def test_the_store_satisfies_the_protocols(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "t")
    assert isinstance(store, TraceStore) and isinstance(store, ReadableTraceStore)
    assert not (tmp_path / "t").exists()  # constructing it touches nothing
    assert TRACE_ID.fullmatch("tr_0123456789abcdef")


def test_directory_store_writes_the_exact_trace_bytes(tmp_path: Path, traces: Any) -> None:
    _, card, _ = traces
    store = DirectoryTraceStore(tmp_path / "t")
    store.put(card)
    [path] = files(tmp_path / "t")
    assert path.read_bytes() == card.to_json()
    assert path.name == f"{card.trace_id}.{hashlib.sha256(card.to_json()).hexdigest()[:12]}.json"


def test_directory_store_put_returns_the_sha256_of_the_file(tmp_path: Path, traces: Any) -> None:
    _, card, _ = traces
    store = DirectoryTraceStore(tmp_path / "t", fsync=False)
    digest = store.put(card)
    [path] = files(tmp_path / "t")
    assert digest == "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() == trace_digest(card)
    [record], problems = store.records(card.trace_id)
    assert problems == [] and record.sha256 == digest and record.location == str(path)


def test_directory_store_roundtrip_keeps_a_signature_valid(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "t")
    router, card, click = card_and_click(trace_key=KEY, trace_store=store)
    [stored] = store.get(card.trace_id)
    assert stored.signature is not None and signature_problem(stored, KEY) is None
    assert stored.to_json() == card.to_json()
    assert [t.trace_id for t in store.get(click.trace_id)] == [click.trace_id]


@POSIX
def test_directory_store_files_and_directories_are_owner_only(tmp_path: Path, traces: Any) -> None:
    _, card, _ = traces
    root = tmp_path / "t"
    DirectoryTraceStore(root).put(card)
    [path] = files(root)
    assert root.stat().st_mode & 0o777 == 0o700
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600


def test_directory_store_putting_one_trace_twice_keeps_one_record(tmp_path: Path, traces: Any) -> None:
    _, card, _ = traces
    store = DirectoryTraceStore(tmp_path / "t")
    assert store.put(card) == store.put(card)
    assert len(files(tmp_path / "t")) == 1 and len(store.get(card.trace_id)) == 1


def test_directory_store_keeps_both_records_of_a_re_raised_card_oldest_first(tmp_path: Path, traces: Any) -> None:
    _, card, _ = traces
    later = card.model_copy(update={"created_at": card.created_at + timedelta(seconds=30)})
    store = DirectoryTraceStore(tmp_path / "t")
    store.put(later)
    store.put(card)
    got = store.get(card.trace_id)
    assert [t.created_at for t in got] == [card.created_at, later.created_at]
    assert card_identity(got[0]) == card_identity(got[1])


@pytest.mark.parametrize("bad", ["../x", "tr_ZZ", "tr_" + "a" * 65, "dec_0123456789abcdef", "tr_0123456789ABCDEF"])
def test_directory_store_refuses_a_malformed_trace_id(tmp_path: Path, traces: Any, bad: str) -> None:
    _, card, _ = traces
    store = DirectoryTraceStore(tmp_path / "t")
    with pytest.raises(ValueError, match="not a trace id"):
        store.put(card.model_copy(update={"trace_id": bad}))
    with pytest.raises(ValueError, match="not a trace id"):
        store.records(bad)
    assert not (tmp_path / "t").exists() and not (tmp_path / "x").exists()


def test_directory_store_unknown_id_or_missing_root_is_empty_and_creates_nothing(tmp_path: Path, traces: Any) -> None:
    _, card, _ = traces
    missing = DirectoryTraceStore(tmp_path / "missing")
    assert missing.records(card.trace_id) == ([], []) and missing.get(card.trace_id) == []
    assert not (tmp_path / "missing").exists()
    store = DirectoryTraceStore(tmp_path / "t")
    store.put(card)
    assert store.records("tr_" + "0" * 16) == ([], [])


def test_directory_store_leaves_no_temp_file_when_the_write_fails(
    tmp_path: Path, traces: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, card, _ = traces
    store = DirectoryTraceStore(tmp_path / "t")

    def refuse(src: Any, dst: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError, match="disk full"):
        store.put(card)
    assert files(tmp_path / "t") == []


def test_directory_store_ignores_temp_files(tmp_path: Path, traces: Any) -> None:
    _, card, _ = traces
    store = DirectoryTraceStore(tmp_path / "t")
    store.put(card)
    [path] = files(tmp_path / "t")
    (path.parent / f".{path.name}.0011aabb.tmp").write_bytes(b"partial")
    found, problems = store.records(card.trace_id)
    assert problems == [] and len(found) == 1


@POSIX
def test_directory_store_reports_a_symlinked_or_unparsable_or_misnamed_record_as_a_problem(
    tmp_path: Path, traces: Any
) -> None:
    _, card, click = traces
    store = DirectoryTraceStore(tmp_path / "t")
    store.put(card)
    [path] = files(tmp_path / "t")
    day = path.parent
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_bytes(click.to_json())
    (day / f"{card.trace_id}.{'a' * 12}.json").symlink_to(elsewhere)
    junk = b"{not json"
    (day / f"{card.trace_id}.{hashlib.sha256(junk).hexdigest()[:12]}.json").write_bytes(junk)
    (day / f"{card.trace_id}.{'b' * 12}.json").write_bytes(card.to_json())  # the name is not its content's
    other = click.to_json()
    (day / f"{card.trace_id}.{hashlib.sha256(other).hexdigest()[:12]}.json").write_bytes(other)  # another id inside
    found, problems = store.records(card.trace_id)
    assert [r.location for r in found] == [str(path)]  # the planted files never hide the record
    joined = "\n".join(problems)
    assert len(problems) == 4 and "symlink" in joined and "does not parse" in joined
    assert "does not match its content" in joined and "another trace id" in joined
    assert "Anna" not in joined  # problems name files, never content
    with pytest.raises(ValueError):
        store.get(card.trace_id)


@POSIX
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a mode-000 file")
def test_directory_store_reports_an_unreadable_record_as_a_problem(tmp_path: Path, traces: Any) -> None:
    """Review of op/integrate: ``_read_regular`` re-raised every ``OSError`` but a symlink's, so one record file the
    store cannot read (mode 000) made ``records``, ``get`` and ``jevtools explain|verify --store`` raise
    ``PermissionError``, hiding every other record, though DECISIONS says the store reports an unreadable record. It is
    a problem naming the file now (never its content), and the legitimate record is still listed."""
    import io

    from jevtools.cli import main

    _, card, click = traces
    root = tmp_path / "t"
    store = DirectoryTraceStore(root)
    store.put(card)
    [path] = files(root)
    planted = path.parent / f"{card.trace_id}.{'c' * 12}.json"
    planted.write_bytes(click.to_json())
    planted.chmod(0)
    try:
        found, problems = store.records(card.trace_id)
        assert [r.location for r in found] == [str(path)]
        assert problems == [f"{planted} is not readable (PermissionError)"]
        with pytest.raises(ValueError, match="not readable"):
            store.get(card.trace_id)
        out, err = io.StringIO(), io.StringIO()
        assert main(["explain", card.trace_id, "--store", str(root)], out=out, err=err) == 1
        assert f"FAIL   store   {planted} is not readable" in out.getvalue() and "RECORD sha256:" in out.getvalue()
        assert "PermissionError: [Errno" not in out.getvalue() + err.getvalue()
    finally:
        planted.chmod(0o600)


@POSIX
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a mode-000 directory")
def test_directory_store_reports_an_unreadable_day_directory_as_a_problem(tmp_path: Path, traces: Any) -> None:
    """Review of op/integrate-r1: the unreadable-record fix covered record files only. ``records`` still listed each
    day directory unguarded, so one the store cannot read (mode 000, an I/O error) made ``records``, ``get``,
    ``card_chain`` and ``jevtools explain|verify --store`` raise ``PermissionError`` and list none of the id's records
    in the other days. It is a problem naming the directory now, and the other records are still listed."""
    import io

    from jevtools.cli import main

    _, card, click = traces
    root = tmp_path / "t"
    store = DirectoryTraceStore(root)
    store.put(card)
    store.put(card.model_copy(update={"created_at": card.created_at - timedelta(days=1)}))
    older, newer = sorted(root.iterdir())
    os.chmod(older, 0)
    try:
        found, problems = store.records(card.trace_id)
        assert [Path(r.location).parent for r in found] == [newer]
        assert problems == [f"{older} is not readable (PermissionError)"]
        with pytest.raises(ValueError, match="not readable"):
            store.get(card.trace_id)
        assert card_chain(store, click, key=None).problems == [f"{older} is not readable (PermissionError)"]
        out, err = io.StringIO(), io.StringIO()
        assert main(["explain", card.trace_id, "--store", str(root)], out=out, err=err) == 1
        assert f"FAIL   store   {older} is not readable" in out.getvalue() and "RECORD sha256:" in out.getvalue()
        assert "PermissionError: [Errno" not in out.getvalue() + err.getvalue()
    finally:
        os.chmod(older, 0o700)


def test_directory_store_reports_a_day_directory_pruned_meanwhile_as_gone(
    tmp_path: Path, traces: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A day directory pruned between listing the root and reading it (``FileNotFoundError``) holds no record any
    more: it is skipped, as a record file removed meanwhile is, and the other records are listed."""
    _, card, _ = traces
    root = tmp_path / "t"
    store = DirectoryTraceStore(root)
    store.put(card)
    listdir = os.listdir

    def pruned(path: Any) -> list[str]:
        names = listdir(path)
        return [*names, "2000-01-01"] if Path(path) == root else names

    monkeypatch.setattr(os, "listdir", pruned)
    found, problems = store.records(card.trace_id)
    assert len(found) == 1 and problems == []


def test_directory_store_put_refuses_an_existing_file_with_other_bytes(tmp_path: Path, traces: Any) -> None:
    _, card, _ = traces
    store = DirectoryTraceStore(tmp_path / "t")
    store.put(card)
    [path] = files(tmp_path / "t")
    path.write_bytes(b"something else")
    with pytest.raises(TraceStoreUnsafe, match="differs from the trace"):
        store.put(card)


@POSIX
def test_directory_store_check_refuses_a_symlinked_foreign_or_group_writable_root(
    tmp_path: Path, traces: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, card, _ = traces
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(TraceStoreUnsafe, match="symlink"):
        DirectoryTraceStore(tmp_path / "link").check()
    with pytest.raises(TraceStoreUnsafe, match="symlink"):
        DirectoryTraceStore(tmp_path / "link").put(card)
    open_dir = tmp_path / "open"
    open_dir.mkdir()
    open_dir.chmod(0o770)
    with pytest.raises(TraceStoreUnsafe, match="writable by group or others"):
        DirectoryTraceStore(open_dir).check()
    readable = tmp_path / "readable"
    readable.mkdir()
    readable.chmod(0o750)
    assert DirectoryTraceStore(readable).check() != []  # a warning, not a refusal
    (tmp_path / "file").write_text("x")
    with pytest.raises(TraceStoreUnsafe, match="not a directory"):
        DirectoryTraceStore(tmp_path / "file").check()
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    with pytest.raises(TraceStoreUnsafe, match="not owned"):
        DirectoryTraceStore(real).check()


def test_directory_store_day_directory_comes_from_created_at_in_utc(tmp_path: Path, traces: Any) -> None:
    _, card, _ = traces
    late = datetime(2026, 9, 24, 23, 30, tzinfo=timezone(timedelta(hours=-2)))  # 2026-09-25 01:30 UTC
    store = DirectoryTraceStore(tmp_path / "t")
    store.put(card.model_copy(update={"created_at": late}))
    [path] = files(tmp_path / "t")
    assert path.parent.name == "2026-09-25"


def test_directory_store_prune_removes_only_days_before_the_cutoff(tmp_path: Path, traces: Any) -> None:
    _, card, _ = traces
    store = DirectoryTraceStore(tmp_path / "t")
    for day in (1, 2, 3):
        store.put(card.model_copy(update={"created_at": datetime(2026, 9, day, 12, tzinfo=timezone.utc)}))
    removed = store.prune(timedelta(days=1), now=datetime(2026, 9, 3, 8, tzinfo=timezone.utc))
    assert removed == 1 and sorted(p.name for p in (tmp_path / "t").iterdir()) == ["2026-09-02", "2026-09-03"]


# --------------------------------------------------------------------------------------------------------------------
# card_chain
# --------------------------------------------------------------------------------------------------------------------


def test_card_chain_follows_clicks_first_card_first(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "t")
    router, card, click = card_and_click(trace_store=store)
    chain = card_chain(store, click, key=None)
    assert chain.problems == [] and [c.trace_id for c in chain.cards] == [card.trace_id]
    assert chain.used[0].sha256 == trace_digest(card)
    context = scenario_context(scripts.R2_REQUEST, history=True)
    report = verify(click, catalog=router.catalog, context=context, card=chain.cards)
    assert report.ok and any(c.name == "redecode" and c.ok for c in report.checks)
    assert card_chain(store, card, key=None) == ([], [], [])  # a card with rounds is no click


def test_card_chain_treats_records_differing_only_in_created_at_and_signature_as_one_card(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "t")
    _, card, click = card_and_click(trace_store=store, trace_key=KEY)
    from jevtools.trace import sign_trace

    again = card.model_copy(update={"created_at": card.created_at + timedelta(minutes=2), "signature": None})
    again.signature = sign_trace(again, KEY)
    store.put(again)
    assert len(store.get(card.trace_id)) == 2
    chain = card_chain(store, click, key=KEY)
    assert chain.problems == [] and chain.cards[0].created_at == card.created_at  # the oldest is used


def test_card_chain_reports_a_missing_card(tmp_path: Path, traces: Any) -> None:
    _, card, click = traces
    store = DirectoryTraceStore(tmp_path / "t")
    store.put(click)
    chain = card_chain(store, click, key=None)
    assert chain.cards == [] and chain.problems == [f"card {card.trace_id} is not in the store"]


def test_card_chain_reports_records_that_really_differ(tmp_path: Path, traces: Any) -> None:
    _, card, click = traces
    store = DirectoryTraceStore(tmp_path / "t")
    store.put(card)
    planted = Trace.from_doc({**json.loads(card.to_json()), "notes": ["planted"]})
    store.put(planted)
    chain = card_chain(store, click, key=None)
    assert chain.cards == [] and chain.problems == [f"card {card.trace_id} has 2 records that differ"]


def test_card_chain_with_a_key_drops_and_reports_a_record_failing_its_signature(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "t")
    _, card, click = card_and_click(trace_store=store, trace_key=KEY)
    planted = Trace.from_doc({**json.loads(card.to_json()), "notes": ["planted"], "signature": None})
    digest = store.put(planted)
    chain = card_chain(store, click, key=KEY)
    assert [c.to_json() for c in chain.cards] == [card.to_json()]
    [problem] = chain.problems
    assert problem.startswith(f"card {card.trace_id} record {digest} fails its signature")


def test_card_chain_stops_at_the_limit(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "t")
    _, _, click = card_and_click(trace_store=store)
    chain = card_chain(store, click, key=None, limit=0)
    assert chain.cards == [] and chain.problems == ["card chain longer than 0"]


def test_card_chain_refuses_a_resumed_from_that_names_no_card(tmp_path: Path, traces: Any) -> None:
    _, _, click = traces
    forged = click.model_copy(update={"resumed_from": "pnd_../../etc"})
    chain = card_chain(DirectoryTraceStore(tmp_path / "t"), forged, key=None)
    assert chain.cards == [] and "names no card" in chain.problems[0]
