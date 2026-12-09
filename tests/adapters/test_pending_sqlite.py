"""The reference shared pending store (``jevtools.adapters.pending_sqlite.SqlitePendingStore``; DECISIONS "§7.2.4
pending cards across processes"), and two workers in two real processes sharing it: concurrent replies to one card,
the reply turn sent again to the other worker, a kept handle the other worker answered, and a flood of cards that
must not evict a young mark.

The workers run in ``spawn``ed processes (nothing inherited but the arguments), each with its own router and its own
connection to one SQLite file. Answers are scripted: nothing here is evidence about Jev's accuracy."""

from __future__ import annotations

import multiprocessing
import os
import stat
import time
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from jevtools.adapters.pending import CONSUMED_STATE, SharedPendingStore, asked_key, consumed_key
from jevtools.adapters.pending_sqlite import SqlitePendingStore
from jevtools.decision import PENDING_TTL, Pending

# --------------------------------------------------------------------------------------------------------------------
# the store
# --------------------------------------------------------------------------------------------------------------------


def _handle(pending_id: str, **state: Any) -> Pending:
    return Pending.new(pending_id=pending_id, decision_id="dec_" + pending_id, ballot_sha256="0" * 64, state=state)


def test_the_sqlite_store_is_a_shared_pending_store(tmp_path: Path) -> None:
    clock = [datetime.now(timezone.utc)]
    store = SqlitePendingStore(tmp_path / "cards.db", ttl=timedelta(seconds=60), clock=lambda: clock[0])
    assert isinstance(store, SharedPendingStore)
    assert stat.S_IMODE(os.stat(tmp_path / "cards.db").st_mode) & 0o077 == 0  # handles hold secrets: owner only
    store.put("a", _handle("pnd_a"))
    assert store.get("a") == _handle("pnd_a").model_copy(update={"created_at": store.get("a").created_at,  # type: ignore[union-attr]
                                                                  "expires_at": store.get("a").expires_at})  # type: ignore[union-attr]  # fmt: skip
    assert "a" in store and len(store) == 1
    with store.atomic():
        assert store.take("a") is not None
        assert store.take("a") is None
    store.put("b", _handle("pnd_b"))
    store.delete("b")
    assert store.get("b") is None
    store.put("c", _handle("pnd_c"))
    store.put("m", _handle("pnd_m", **{CONSUMED_STATE: "token"}))
    clock[0] += timedelta(seconds=61)  # past the store's ttl: the card is gone, the mark is kept PENDING_TTL
    assert store.get("c") is None and store.get("m") is not None and len(store) == 0
    clock[0] += PENDING_TTL
    assert store.get("m") is None
    again = SqlitePendingStore(tmp_path / "cards.db")  # another connection (another process) sees the same entries
    store.put("d", _handle("pnd_d"))
    assert again.get("d") is not None


def test_the_sqlite_store_rolls_back_an_atomic_section_that_raises(tmp_path: Path) -> None:
    store = SqlitePendingStore(tmp_path / "cards.db")
    with pytest.raises(RuntimeError), store.atomic():
        store.put("a", _handle("pnd_a"))
        raise RuntimeError
    assert store.get("a") is None


def test_the_sqlite_store_evicts_the_oldest_cards_and_never_a_young_mark(tmp_path: Path) -> None:
    store = SqlitePendingStore(tmp_path / "cards.db", max_entries=4)
    for i in range(3):
        store.put(f"mark{i}", _handle(f"m{i}", **{CONSUMED_STATE: "t"}))
    for i in range(10):
        store.put(f"card{i}", _handle(f"c{i}"))
    assert all(store.get(f"mark{i}") is not None for i in range(3))
    assert store.get("card9") is not None and len(store) == 4  # max_entries bounds the cards; marks do not count
    assert all(store.get(f"card{i}") is None for i in range(6))
    for i in range(6):  # marks alone may hold the store past max_entries: none is evicted before its time
        store.put(f"more{i}", _handle(f"x{i}", **{CONSUMED_STATE: "t"}))
    assert all(store.get(f"more{i}") is not None for i in range(6))


# --------------------------------------------------------------------------------------------------------------------
# two workers in two processes
# --------------------------------------------------------------------------------------------------------------------

_W: dict[str, Any] = {}
"""The worker process's router, store and barrier (set by :func:`_init`)."""


class _SlowSqliteStore(SqlitePendingStore):
    """A store whose ``get`` takes 5 ms, as a network store's would: wide windows between a read and a write."""

    def get(self, key: str) -> Pending | None:
        found = super().get(key)
        time.sleep(0.005)
        return found


def _init(path: str, script: str, barrier: Any) -> None:
    from jevtools.demo.scenario import demo_router
    from tests.scenario import scripts
    from tests.unit.test_critical_click import MODEL, READ_AS_OK, LiveLike, reading

    store = _SlowSqliteStore(path)
    backend = LiveLike(scripts.R2 if script == "R2" else reading(READ_AS_OK), model=MODEL)
    _W.update(router=demo_router(backend, id_key=b"k" * 32, pending_store=store), store=store, barrier=barrier)


def _turn(messages: list[dict[str, Any]], wait: bool = False) -> dict[str, Any]:
    """One ``decide_turn`` on this worker: its outcome, rule, card text, pending id and executed idempotency keys
    (``refused`` when the router refused the resume)."""
    from jevtools.adapters.pending import decide_turn

    router = _W["router"]
    resumed: list[str] = []
    real = router.resume

    def spy(pending: Any, **kwargs: Any) -> Any:
        resumed.append(pending.pending_id)
        return real(pending, **kwargs)

    router.resume = spy  # records whether this turn claimed a stored card and resumed it
    if wait:
        _W["barrier"].wait(timeout=30)
    try:
        d = decide_turn(router, messages, context=router.context, store=_W["store"])
    except KeyError:
        return {"refused": True, "resumed": bool(resumed), "executed": []}
    finally:
        del router.resume
    return {"outcome": d.outcome.value, "rule": d.rule, "text": d.prompt.text if d.prompt else None,
            "pending_id": d.pending_id, "pending": d.pending.model_dump_json() if d.pending else None,
            "resumed": bool(resumed), "executed": [c.idempotency_key for c in d.tool_calls]}  # fmt: skip


def _resume(pending_json: str, **kwargs: Any) -> dict[str, Any]:
    """``Router.resume`` of a kept handle on this worker (``as_id``: of its id, as a str, instead)."""
    router = _W["router"]
    pending = Pending.model_validate_json(pending_json)
    try:
        d = router.resume(pending.pending_id if kwargs.pop("as_id", False) else pending, **kwargs)
    except KeyError as exc:
        return {"refused": str(exc), "error": type(exc).__name__, "executed": []}
    return {"rule": d.rule, "pending_id": d.pending_id, "executed": [c.idempotency_key for c in d.tool_calls]}


def _flood(n: int) -> int:
    """Raise ``n`` cards of other conversations through the shared store; the number of marks left in it."""
    from jevtools.adapters.pending import remember

    router, store = _W["router"], _W["store"]
    from tests.scenario import scripts
    from tests.scenario.fixtures import scenario_messages

    card = router.decide(scenario_messages(scripts.R3_REQUEST))
    for i in range(n):
        handle = card.pending.model_copy(update={"pending_id": f"flood_{i}"})
        remember(store, [{"role": "user", "content": f"flood {i}"}], card.model_copy(update={"pending": handle}))
    return store.marks()  # type: ignore[no-any-return]


@pytest.fixture
def workers(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[tuple[Any, Any, Path]]:
    """Two single-process pools over one SQLite file, each with its own router (``request.param``: the script)."""
    script = getattr(request, "param", "R3")
    path = tmp_path / "cards.db"
    SqlitePendingStore(path)  # create the file and schema once
    spawn = multiprocessing.get_context("spawn")
    barrier = spawn.Barrier(2)
    pools = [ProcessPoolExecutor(1, mp_context=spawn, initializer=_init, initargs=(str(path), script, barrier))
             for _ in range(2)]  # fmt: skip
    try:
        yield pools[0], pools[1], path
    finally:
        for pool in pools:
            pool.shutdown(cancel_futures=True)


def _shown(text: str, reply: str) -> list[dict[str, Any]]:
    from tests.scenario import scripts

    return [{"role": "user", "content": scripts.R3_REQUEST}, {"role": "assistant", "content": text},
            {"role": "user", "content": reply}]  # fmt: skip


@pytest.mark.parametrize("workers", ["R2"], indirect=True)
def test_two_processes_replying_to_one_card_at_once_resume_it_once(workers: tuple[Any, Any, Path]) -> None:
    """Both workers answer the same card at the same moment (a barrier, and a store whose reads are slow): exactly one
    claims and resumes it, the other finds it claimed and compiles a fresh turn, and the call runs at most once. Which
    worker wins is up to the race: worker A raised the card and holds its live session, so its click executes; worker
    B has none, so its click recompiles the call (a card again, never an execution; the sixth review found the test
    asserting one execution flaky for this reason)."""
    from tests.scenario import scripts
    from tests.scenario.fixtures import scenario_messages

    a, b, _ = workers
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = a.submit(_turn, history).result()
    assert card["outcome"] == "confirm"
    yes = [*history, {"role": "assistant", "content": card["text"]}, {"role": "user", "content": "yes"}]
    results = [f.result() for f in [a.submit(_turn, yes, True), b.submit(_turn, yes, True)]]
    executed = [key for r in results for key in r["executed"]]
    assert [r["resumed"] for r in results].count(True) == 1, results
    assert len(executed) == (1 if results[0]["resumed"] else 0), results
    assert not results[1]["executed"], results  # B never runs the call: it either lost the claim or recompiled


@pytest.mark.parametrize("first", [0, 1])
def test_a_reply_turn_sent_again_to_the_other_process_executes_once(workers: tuple[Any, Any, Path], first: int) -> None:
    """The fifth review's race in two processes: the reply turn brings the card back on worker A, the same reply turn
    sent to worker B raises a second card of the call, and "yes" to each, on its own worker, executes once."""
    from tests.scenario import scripts

    a, b, _ = workers
    d = a.submit(_turn, [{"role": "user", "content": scripts.R3_REQUEST}]).result()
    shown = _shown(d["text"], "sure, go ahead")
    came_back = a.submit(_turn, shown).result()
    again = b.submit(_turn, shown).result()
    assert came_back["rule"] == "P9.critical.click_required" and again["pending_id"] != came_back["pending_id"]
    replies = [(a, came_back), (b, again)]
    if first:
        replies.reverse()
    results = [pool.submit(_turn, [*shown, {"role": "assistant", "content": card["text"]},
                                   {"role": "user", "content": "yes"}]).result() for pool, card in replies]  # fmt: skip
    assert sum(len(r["executed"]) for r in results) == 1, results


def test_a_kept_handle_answered_in_the_other_process_is_refused(workers: tuple[Any, Any, Path]) -> None:
    """Worker A answers the card with a free-text "yes" (it comes back under a new id); worker B is handed the kept
    ``Pending`` of the answered card and is asked to click it: refused, by the spent mark in the shared store."""
    from tests.scenario import scripts

    a, b, _ = workers
    d = a.submit(_turn, [{"role": "user", "content": scripts.R3_REQUEST}]).result()
    came_back = a.submit(_turn, _shown(d["text"], "sure, go ahead")).result()
    assert came_back["rule"] == "P9.critical.click_required"
    for kwargs in ({"selection": "ok"}, {"reply": "yes go ahead please"}):
        refused = b.submit(_resume, d["pending"], **kwargs).result()
        assert "was answered" in refused.get("refused", ""), refused
    done = a.submit(_resume, came_back["pending"], selection="ok").result()
    assert len(done["executed"]) == 1


def test_a_claim_refused_by_another_router_is_typed(workers: tuple[Any, Any, Path]) -> None:
    """The refusal of the other process's spent mark is a :class:`~jevtools.errors.PendingSpentError` (a
    ``KeyError``). For a kept handle, whose scope the resuming router checked, it names the card that replaced it
    (DECISIONS "§7.2.4 SharedCards.claim refusals"). A bare id the router never held, whose card the reply consumed
    from the store, is refused before any claim as an unknown id: it says nothing of the card, spent or not
    (DECISIONS "§7.2.4 a str id is checked before it is claimed")."""
    from tests.scenario import scripts

    a, b, _ = workers
    d = a.submit(_turn, [{"role": "user", "content": scripts.R3_REQUEST}]).result()
    came_back = a.submit(_turn, _shown(d["text"], "sure, go ahead")).result()
    assert came_back["rule"] == "P9.critical.click_required" and came_back["pending_id"]
    handle = b.submit(_resume, d["pending"], selection="ok").result()
    assert handle["error"] == "PendingSpentError" and came_back["pending_id"] in handle["refused"], handle
    bare = b.submit(_resume, d["pending"], selection="ok", as_id=True).result()
    assert bare["error"] == "UnknownPendingError" and "unknown pending id" in bare["refused"], bare
    assert came_back["pending_id"] not in bare["refused"]


def test_another_processs_flood_of_cards_never_evicts_a_young_mark(tmp_path: Path) -> None:
    """Worker A consumes a card (its marks go into the store); worker B, with a small ``max_entries``, floods the
    store with cards of other conversations. Every mark stays, so a late twin of A's card is still refused."""
    from jevtools.adapters import pending as P
    from tests.scenario import scripts
    from tests.scenario.fixtures import scenario_messages, scenario_router

    path = tmp_path / "cards.db"
    store = SqlitePendingStore(path, max_entries=6)
    router, _ = scenario_router(scripts.R2)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.pending is not None
    one = [{"role": "user", "content": "one"}]
    P.remember(store, one, card, scope="me", mark=P.ask_mark(store, one, "me"))
    mark = P.ask_mark(store, one, "me")  # a twin's turn starts deciding
    reply = [*one, {"role": "assistant", "content": card.to_openai_message()["content"]},
             {"role": "user", "content": "yes"}]  # fmt: skip
    assert P._match(router, reply, "auto", store, None, "me") is not None
    marks = store.marks()
    spawn = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(1, mp_context=spawn, initializer=_init_small, initargs=(str(path),)) as pool:
        assert pool.submit(_flood, 20).result() >= marks
    assert asked_key(one, "me") in store and consumed_key(card.pending_id or "", "me") in store
    twin = card.model_copy(update={"pending": card.pending.model_copy(update={"pending_id": "pnd_twin"})})
    assert P.remember(store, one, twin, scope="me", mark=mark) == []


def _init_small(path: str) -> None:
    from jevtools.demo.scenario import demo_router
    from tests.scenario import scripts
    from tests.unit.test_critical_click import MODEL, LiveLike

    store = SqlitePendingStore(path, max_entries=6)
    _W.update(router=demo_router(LiveLike(scripts.R3, model=MODEL)), store=store)
