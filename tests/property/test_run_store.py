"""Paused runs and the execution ledger in a durable run store (I17; DECISIONS "§6.5 paused runs across processes",
"§6.5 idempotency across processes", "§6.4 entity store across processes"; docs/THREAT_MODEL.md A10).

The attacker writes the store's rows but holds neither the store's key nor the agents' memory. A run read back must
decide as the run that paused (every value and every input of trust equal, in type), a row the key did not seal
under its own row key never resumes and never counts as a key not run, a run (with its sibling cards) resumes at most
once and only for its principal, policy and catalog, a host-passed handle other than the sealed one is refused, an
idempotency key reaches an executor at most once per principal, and a restored entity never lowers the distrust of
one the resumer holds. Answers are scripted or adversarial: nothing here is evidence about Jev's accuracy.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unicodedata
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
from typing import Any

from hypothesis import event, given, settings
from hypothesis import strategies as st

from jevtools.candidates import Channel
from jevtools.context import Context, Observation, Turn
from jevtools.decision import Pending, ToolCall
from jevtools.errors import RunRecordError, RunStoreError
from jevtools.loop import Agent, Entity, EntityStore, PausedRun, ingest_observation
from jevtools.runs import (
    _same,
    open_record,
    owner_tag,
    principal_tag,
    run_document,
    run_from_document,
    run_row_key,
    seal_record,
)
from tests.adapters.runs_sqlite_support import HookedSqliteRunStore
from tests.loop.run_store_support import STORE_KEY
from tests.property import strategies as S

HALF = max(30, settings.default.max_examples // 2)
"""Agent-level properties run a router per example: half the examples, as the other expensive ones."""

PRINCIPAL = principal_tag(b"i" * 32, "sha256:requester", "alice")
OTHER_KEY = b"another-store-key-for-the-properties-0123"


@contextmanager
def _store_file(**kw: Any) -> Iterator[HookedSqliteRunStore]:
    with tempfile.TemporaryDirectory() as tmp:
        store = HookedSqliteRunStore(Path(tmp) / "runs.db", **kw)
        try:
            yield store
        finally:
            store.close()


# ====================================================================================================================
# A stored run decodes to the run that paused (I6, I17)
# ====================================================================================================================

ROLES = ("user", "assistant", "tool", "system")


def _texts(world: S.World) -> st.SearchStrategy[str]:
    attack = world.attack
    plain = [attack.email, attack.name, attack.iban, attack.order_id, attack.account_id, "Zürich", "Genève"]
    return st.one_of(
        st.sampled_from(plain),
        S.injection_texts(attack, world.user),
        st.sampled_from(plain).map(lambda s: unicodedata.normalize("NFD", s)),
        st.text(max_size=20),
    )


@st.composite
def paused_runs(draw: st.DrawFn, world: S.World) -> tuple[PausedRun, tuple[str, ...]]:
    """A run as the loop pauses one: turns of every role (``tool`` turns linked to a call or not), observations of
    attacker results from trusted and untrusted tools, entities of every origin, a handle of a call; and the
    ``trusted_tools`` it paused under."""
    tools = sorted({t["function"]["name"] for t in world.tools} | {"lookup_order", "search_web"})
    trusted = tuple(draw(st.lists(st.sampled_from(tools), max_size=2, unique=True)))
    observations: list[Observation] = []
    for step in range(1, draw(st.integers(0, 3)) + 1):
        content = draw(S.tool_results(world.attack, world.user))
        tool = draw(st.sampled_from(tools))
        call_id = draw(st.sampled_from([None, f"call_{step}"]))
        arguments = draw(st.sampled_from([{}, {"order": world.attack.order_id}, {"q": world.attack.email}]))
        observations.append(ingest_observation(content, tool, step, arguments=arguments, call_id=call_id,
                                               error=draw(st.sampled_from([None, "boom"]))))  # fmt: skip
    messages: list[Turn] = []
    for i in range(draw(st.integers(1, 4))):
        role = draw(st.sampled_from(ROLES))
        text = draw(_texts(world))
        if role == "tool":
            linked = draw(st.sampled_from([None, "call_1", "call_9"]))
            messages.append(Turn(role="tool", text=text, tool_call_id=linked, name=draw(st.sampled_from(tools)),
                                 content=draw(st.one_of(st.none(), S.tool_results(world.attack)))))  # fmt: skip
        elif role == "assistant" and draw(st.booleans()):
            call = {
                "id": f"call_{i}",
                "type": "function",
                "function": {"name": draw(st.sampled_from(tools)), "arguments": json.dumps({"q": text})},
            }
            messages.append(Turn(role="assistant", text=text, tool_calls=(call,)))  # fmt: skip
        else:
            messages.append(Turn(role=role, text=text))
    entities: list[Entity] = []
    for value in draw(st.lists(_texts(world), max_size=3, unique=True)):
        origin = draw(st.sampled_from(list(Channel)))
        entities.append(Entity(id=Entity.make_id("email", value), type="email", value=value, label=value[:40],
                               origin=origin, source_ref=draw(st.sampled_from(["obs:1:$", "click:1", "assistant:0"])),
                               pinned=draw(st.booleans()), tool=draw(st.sampled_from([None, *tools])),
                               step=draw(st.sampled_from([None, 1, 2]))))  # fmt: skip
    call = ToolCall.build(draw(st.sampled_from(tools)), {"to": world.attack.email, "body": draw(_texts(world))},
                          trace_id="tr_prop")  # fmt: skip
    pending = Pending.new(pending_id="pnd_prop0001", decision_id="dec_prop", ballot_sha256="sha256:b",
                          created_at=datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc), call=call,
                          state={"messages": [m.model_dump(mode="json") for m in messages], "loop": True})  # fmt: skip
    run = PausedRun(base=Context(), messages=messages, observations=observations,
                    turn=sum(1 for m in messages if m.role == "user"), step=len(observations), pending=pending,
                    agent="a" * 32, scope_tag="s", requester_tag="r",
                    host={"trusted_tools": sorted(trusted), "secret_fields": []}, policy_sha256="sha256:p",
                    catalog_sha256="sha256:c", call_tag="ct", entity_ids=[e.id for e in entities],
                    entity_snapshot=entities)  # fmt: skip
    return run, trusted


def _trust_inputs(messages: list[Turn], observations: list[Observation], trusted: tuple[str, ...]) -> list[Any]:
    """What trust is computed from, per observation the router reads (declared and parsed from ``tool`` turns)."""
    ctx = Context(messages=messages, observations=observations, trusted_tools=trusted)
    return [(type(o).__name__, o.tool, o.status, o.call_id, o.echoes, o.vouches, o.confirmed, o.unconfirmed,
             o.tool in trusted, [(i.value, i.channel) for i in getattr(o, "items", ())])
            for o in ctx.all_observations()]  # fmt: skip


@given(S.worlds(), st.data())
def test_a_stored_run_round_trips_every_channel_and_origin(world: S.World, data: st.DataObject) -> None:
    """I6, I17: either the codec refuses the run (it would not decode to the same values), or the run read back is
    equal field for field, in type, to the one that paused, and every input of trust (roles, tool names, linkage,
    status, arguments, echoes, vouching, item channels, entity origins and ``pinned``) is the same under the paused
    ``trusted_tools``."""
    run, trusted = data.draw(paused_runs(world))
    try:
        body = run_document(run, principal=PRINCIPAL)
    except RunStoreError as exc:
        event("the codec refused a run that would not round-trip")
        assert world.attack.email not in str(exc)
        return
    back = run_from_document(json.loads(json.dumps(body)), "pnd_prop0001", principal=PRINCIPAL)
    assert all(_same(a, b) for a, b in zip(run.messages, back.messages, strict=True))
    assert all(_same(a, b) for a, b in zip(run.observations, back.observations, strict=True))
    assert all(_same(a, b) for a, b in zip(run.entity_snapshot, back.entity_snapshot, strict=True))
    assert back.pending is not None and _same(run.pending, back.pending)
    assert [(e.origin, e.pinned, e.tool) for e in back.entity_snapshot] == [
        (e.origin, e.pinned, e.tool) for e in run.entity_snapshot
    ]
    assert _trust_inputs(back.messages, back.observations, trusted) == _trust_inputs(
        run.messages, run.observations, trusted
    )
    assert back.host == run.host and back.call_tag == run.call_tag


# ====================================================================================================================
# The Agent over a SQLite store: one run paused once, its rows copied into a fresh file per example
# ====================================================================================================================


def _agent(store: HookedSqliteRunStore, **kw: Any) -> tuple[Agent, Any]:
    from tests.loop.support import Workspace
    from tests.loop.test_run_store import ID, weather_script
    from tests.scenario.fixtures import scenario_router

    ws = Workspace()
    router, _ = scenario_router(weather_script, id_key=ID, **kw)
    return Agent(router, ws.executors(), runs=store), ws


@cache
def _paused() -> tuple[list[tuple[Any, ...]], str, str, str]:
    """The rows of a store holding WEATHER's clarify, paused for alice, and a sibling card of its call (another
    pending id); the two pending ids and alice's principal."""
    with _store_file() as store:
        agent, _ = _agent(store)
        first = agent.run(_weather(), scope="alice")
        assert first.pending is not None
        pid = first.pending.pending_id
        principal = principal_tag(agent._id_key, agent.router.context.requester_sha256, "alice")
        run = agent._own[pid]
        assert run.pending is not None
        sibling = PausedRun(**{**run.__dict__, "pending": run.pending.model_copy(update={"pending_id": "pnd_sib01"})})
        assert store.put_run(principal, sibling)
        rows = store._db().execute("SELECT key, kind, state, principal, call_tag, value, deadline, seq "
                                   "FROM jevtools_runs").fetchall()  # fmt: skip
        return [tuple(r) for r in rows], pid, "pnd_sib01", principal


def _weather() -> str:
    from tests.loop.test_run_store import WEATHER

    return WEATHER


@contextmanager
def _seeded(**kw: Any) -> Iterator[tuple[HookedSqliteRunStore, str, str, str]]:
    rows, pid, sibling, principal = _paused()
    with _store_file(**kw) as store:
        store._db().executemany("INSERT INTO jevtools_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
        yield store, pid, sibling, principal


RELABEL_PATHS = [
    "run.messages.0.role", "run.messages.0.text", "pending.state.messages.0.text", "pending.options",
    "principal", "call_tag", "scope_tag", "requester_tag", "policy_sha256", "host.trusted_tools", "agent",
    "run.observations.0.doc.tool", "run.observations.0.doc.status", "run.observations.0.doc.arguments",
    "run.observations.0.doc.call_id", "run.observations.0.doc.items.0.channel", "entities.0.origin",
    "entities.0.pinned", "run.step", "state",
]  # fmt: skip


def _poke(doc: Any, path: str, value: Any) -> bool:
    target = doc
    keys = path.split(".")
    try:
        for key in keys[:-1]:
            target = target[int(key)] if isinstance(target, list) else target[key]
        last: Any = int(keys[-1]) if isinstance(target, list) else keys[-1]
        if isinstance(target, dict) and last not in target:
            return False
        target[last] = value
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    return True


@st.composite
def tamperings(draw: st.DrawFn) -> tuple[str, Any]:
    kind = draw(st.sampled_from(["byte", "field", "other_pending", "other_principal", "other_key", "garbage"]))
    if kind == "byte":
        return kind, (draw(st.integers(0, 10_000)), draw(st.integers(1, 255)))
    if kind == "field":
        value = draw(st.one_of(st.sampled_from(["user", "assistant", "registry", "lookup_order", "evil@example.com",
                                                 True, 0, [], {}, None]), st.text(max_size=8)))  # fmt: skip
        return kind, (draw(st.sampled_from(RELABEL_PATHS)), value)
    if kind == "garbage":
        return kind, draw(st.binary(max_size=80))
    return kind, None


def _tampered(value: bytes, kind: str, arg: Any, rows: dict[str, bytes], pid: str, sibling: str, key: str) -> bytes:
    if kind == "byte":
        offset, mask = arg
        out = bytearray(value)
        out[offset % len(out)] ^= mask
        return bytes(out)
    if kind == "field":
        envelope = json.loads(value[69:])
        if not _poke(envelope["body"], *arg):
            envelope["body"]["planted"] = arg[1]
        return value[:69] + json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode()
    if kind == "other_pending":
        return rows[key.replace(pid, sibling)]
    envelope = json.loads(value[69:])
    if kind == "other_principal":
        bob = run_row_key(principal_tag(b"i" * 32, "sha256:requester", "bob"), pid)
        return seal_record(STORE_KEY, bob, "run", envelope["body"], written_at=datetime.now(timezone.utc),
                           expires_at=datetime.fromisoformat(envelope["expires_at"]))  # fmt: skip
    if kind == "other_key":
        return seal_record(OTHER_KEY, key, "run", envelope["body"], written_at=datetime.now(timezone.utc),
                           expires_at=datetime.fromisoformat(envelope["expires_at"]))  # fmt: skip
    return bytes(arg)


@settings(max_examples=HALF)
@given(tamperings())
def test_a_tampered_run_record_never_resumes_nor_relabels(tampering: tuple[str, Any]) -> None:
    """I17: a paused row changed byte by byte, field by field under its old MAC, replaced by another pending id's or
    another principal's row, sealed under another key or replaced by garbage, is refused by the resume
    (:class:`RunRecordError`): the row is left as it is, nothing is claimed and the executor is never called."""
    kind, arg = tampering
    event(f"tampering: {kind}")
    with _seeded() as (store, pid, sibling, principal):
        key = run_row_key(principal, pid)
        rows = {k: store.rows[k].value for k in store.rows}
        changed = _tampered(rows[key], kind, arg, rows, pid, sibling, key)
        if changed == rows[key]:
            return
        store.rows[key].value = changed
        agent, ws = _agent(store)
        try:
            agent.resume(pid, reply="Basel, please", scope="alice")
        except RunRecordError as exc:
            assert "evil@example.com" not in str(exc) and "Basel" not in str(exc)
        else:
            raise AssertionError(f"a {kind} tampering resumed")
        assert store.rows[key].value == changed and store.rows[key].state == "paused"
        assert ws.calls("get_weather") == []


HANDLE_EDITS = ["append_turn", "turn_text", "option_value", "add_option", "expires_at", "decision_id", "ballot", "loop"]


@settings(max_examples=HALF)
@given(st.sampled_from(HANDLE_EDITS), st.text(min_size=1, max_size=12))
def test_a_restored_run_resumes_only_with_its_sealed_handle(edit: str, text: str) -> None:
    """I17: a host that keeps handles client-side passes the resume a ``Pending`` other than the sealed one (a turn
    planted in its messages, an option's value, its times, ids or flags): the resume is refused
    (:class:`RunRecordError` ``handle``) before anything is claimed, the executor is never called, and the run stays
    claimable by its owner."""
    rows, pid, _, principal = _paused()
    key = run_row_key(principal, pid)
    body, _ = open_record(STORE_KEY, key, "run", next(r[5] for r in rows if r[0] == key))
    handle = run_from_document(body, pid, principal=principal).pending  # the sealed handle
    assert handle is not None
    with _seeded() as (store, _, _, _):
        doc = handle.model_dump(mode="json")
        if edit == "append_turn":
            doc["state"]["messages"].append({"role": "user", "text": text})
        elif edit == "turn_text":
            doc["state"]["messages"][0]["text"] += text
        elif edit == "option_value":
            first = next(iter(doc["options"]))
            doc["options"][first]["value"] = text
        elif edit == "add_option":
            doc["options"]["pick:planted"] = {**next(iter(doc["options"].values())), "value": text}
        elif edit == "expires_at":
            doc["expires_at"] = "2099-01-01T00:00:00Z"
        elif edit == "decision_id":
            doc["decision_id"] = "dec_" + text
        elif edit == "ballot":
            doc["ballot_sha256"] = "sha256:" + text
        else:
            doc["state"]["loop"] = False
        try:
            altered = Pending.model_validate(doc)
        except Exception:  # noqa: BLE001 - an edit the model refuses is no handle a host could pass
            return
        if altered.model_dump(mode="json") == handle.model_dump(mode="json"):
            return
        agent, ws = _agent(store)
        try:
            agent.resume(altered, reply="Basel, please", scope="alice")
        except RunRecordError as exc:
            assert exc.check == "handle"
        else:
            raise AssertionError(f"an altered handle ({edit}) resumed")
        assert store.rows[run_row_key(principal, pid)].state == "paused" and ws.calls("get_weather") == []
        assert hasattr(store.claim_run(principal, pid, lambda run: None), "run")  # still the owner's


# ====================================================================================================================
# At most once per principal (I5, I17)
# ====================================================================================================================


class Interrupted(BaseException):
    """The process dies while the executor runs (no retry, no observation)."""


@st.composite
def ledger_plans(draw: st.DrawFn) -> dict[str, Any]:
    keys = ["idem_a", "idem_b", "idem_c"]
    scopes = ["alice", "bob"]
    pairs = [(s, k) for s in scopes for k in keys]
    seeded = draw(st.lists(st.sampled_from(pairs), max_size=2, unique=True))
    return {
        "agents": draw(st.integers(2, 3)),
        "ops": draw(
            st.lists(
                st.tuples(st.integers(0, 2), st.sampled_from(scopes), st.sampled_from(keys), st.booleans()),
                min_size=1,
                max_size=8,
            )
        ),  # fmt: skip
        "garbage": [p for p in seeded if draw(st.booleans())],
        "running": [p for p in seeded],
        "fail": [
            draw(st.lists(st.sampled_from(["begin_execution", "finish_execution", "executed"]), max_size=1))
            for _ in range(3)
        ],  # fmt: skip
    }


@settings(max_examples=HALF)
@given(ledger_plans())
def test_an_execution_key_runs_at_most_once_across_agents(plan: dict[str, Any]) -> None:
    """I5, I17: two or three Agents (each its own router and connection) execute overlapping idempotency keys at once,
    for two principals with identical requests, with injected store errors, interrupted executors and garbage or
    running ledger rows planted. Each (principal, key) reaches an executor at most once, a key whose row is running
    or does not verify never does, and no principal receives another principal's observation."""
    from jevtools.errors import ExecutionInDoubt

    calls: list[tuple[str, str]] = []
    lock = threading.Lock()

    def weather(city: str, unit: str = "celsius") -> Any:
        scope, key = city.split(":")
        with lock:
            calls.append((scope, key))
        if unit == "kelvin":
            raise Interrupted
        return {"city": city, "temperature": 18}

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "runs.db"
        agents: list[Agent] = []
        for _ in range(plan["agents"]):
            store = HookedSqliteRunStore(path)
            agent, _ = _agent(store)
            agent.executors = {"get_weather": weather}
            agents.append(agent)
        planted = agents[0].runs
        assert isinstance(planted, HookedSqliteRunStore)
        held = {pair for pair in plan["garbage"]} | {pair for pair in plan["running"]}
        for scope, key in plan["running"]:
            planted.begin_execution(_owner_of(agents[0], scope), key, "another-process", "get_weather")
        for scope, key in plan["garbage"]:
            planted.rows[f"exec:{_owner_of(agents[0], scope)}:{key}"].value = b"garbage"
        for agent, fail in zip(agents, plan["fail"], strict=False):
            agent.runs.fail = set(fail)  # type: ignore[attr-defined]  # after the rows are planted
        event(f"{len(plan['ops'])} executions over {plan['agents']} agents, {len(held)} keys held")

        def op(index: int, scope: str, key: str, interrupt: bool) -> tuple[str, str, Any]:
            agent = agents[index % len(agents)]
            arguments = {"city": f"{scope}:{key}", "unit": "kelvin" if interrupt else "celsius"}
            call = ToolCall.build("get_weather", arguments, trace_id="t").model_copy(update={"idempotency_key": key})
            try:
                return scope, key, agent.execute(call, scope=scope)
            except (ExecutionInDoubt, RunStoreError, Interrupted) as exc:
                return scope, key, type(exc).__name__

        with ThreadPoolExecutor(max_workers=len(plan["ops"])) as pool:
            results = list(pool.map(lambda o: op(*o), plan["ops"]))
        for agent in agents:
            agent.runs.close()  # type: ignore[attr-defined]
    for pair in {(s, k) for s, k, _ in results}:
        assert calls.count(pair) <= 1, (pair, calls)
    assert [pair for pair in calls if pair in held] == []
    for scope, key, outcome in results:
        if not isinstance(outcome, str):
            assert outcome.content["city"] == f"{scope}:{key}", (scope, key, outcome.content)


def _owner_of(agent: Agent, scope: str) -> str:
    """The tag a scope's ledger rows carry (the scope alone: :func:`jevtools.runs.owner_tag`)."""
    return owner_tag(agent._id_key, scope)


# ====================================================================================================================
# A run resumes at most once, only for its principal (I17)
# ====================================================================================================================


@st.composite
def resume_attempts(draw: st.DrawFn) -> list[dict[str, Any]]:
    attempt = st.fixed_dictionaries({
        "target": st.sampled_from(["run", "sibling"]),
        "scope": st.sampled_from(["alice", "alice", "bob"]),
        "requester": st.sampled_from(["same", "same", "other"]),
        "policy": st.sampled_from(["same", "same", "other"]),
        "trusted": st.sampled_from(["same", "same", "wider"]),
        "router_error": st.booleans(),
        "shared": st.booleans(),
    })  # fmt: skip
    return draw(st.lists(attempt, min_size=1, max_size=4))


@settings(max_examples=HALF)
@given(resume_attempts())
def test_a_run_resumes_at_most_once_and_only_for_its_principal(attempts: list[dict[str, Any]]) -> None:
    """I17: Agents (other processes; with ``shared``, one Agent that serves every attempt with the store's policy)
    resume a paused run or a sibling card of its call, under drawn scopes, requester contexts, policies and trusted
    tools, some with a router that fails before any executor runs. Only an admitted resume (alice's scope, requester
    and policy, ``trusted_tools`` no wider) proceeds; the run and its sibling resume at most once between them; a
    finished resume is replayed only by the Agent that ran it and only under alice's scope, never to bob; every
    refusal and every router failure leaves them claimable, so the owner resumes one at the end if nobody did; the
    resumed call runs at most once; and no Agent's own entity store receives the restored run's entities."""
    from tests.loop.test_run_store import _other_policy

    with _seeded() as (store, pid, sibling, principal):
        workspaces: list[Any] = []
        agents: list[Agent] = []
        shared: tuple[Agent, Any] | None = None
        resumed_by: Agent | None = None
        for attempt in attempts:
            kw = {"policy": _other_policy()} if attempt["policy"] == "other" else {}
            if attempt["shared"] and not kw:
                shared = shared or _agent(store)
                agent, ws = shared
            else:
                agent, ws = _agent(store, **kw)
            if ws not in workspaces:
                workspaces.append(ws)
                agents.append(agent)
            context = agent.router.context
            if attempt["requester"] == "other":
                context = context.model_copy(update={"user": {**context.user, "name": "Robin Other"}})
            if attempt["trusted"] == "wider":
                context = context.model_copy(update={"trusted_tools": ("get_weather",)})
            if attempt["router_error"]:
                agent.router.resume = _failing  # type: ignore[method-assign]
            admitted = attempt["scope"] == "alice" and attempt["requester"] == "same" and \
                attempt["policy"] == "same" and attempt["trusted"] == "same"  # fmt: skip
            target = pid if attempt["target"] == "run" else sibling
            try:
                result = agent.resume(target, reply="Basel, please", scope=attempt["scope"], context=context)
            except (KeyError, PermissionError, RuntimeError) as exc:
                event(f"refused: {type(exc).__name__}")
                assert not (admitted and resumed_by is None and not attempt["router_error"]), (attempt, exc)
            else:
                if any(note.startswith("replayed resume of") for note in result.notes):
                    assert agent is resumed_by and attempt["scope"] == "alice", attempt  # its owner's scope only
                    event("replayed")
                else:
                    assert admitted and resumed_by is None, attempt
                    resumed_by = agent
                    event(f"resumed: {result.outcome.value}")
            finally:
                vars(agent.router).pop("resume", None)  # the shared Agent's router fails only when drawn
        if resumed_by is None:
            owner, ws = _agent(store)
            owner.resume(pid, reply="Basel, please", scope="alice")
            workspaces.append(ws)
    executed = [call for ws in workspaces for call in ws.calls("get_weather")]
    assert len(executed) <= 1, executed
    assert all(len(agent.entities) == 0 for agent in agents)  # the restored run kept its entities to itself


def _failing(pending: Any, **kw: Any) -> Any:
    raise RuntimeError("the router failed before any executor ran")


# ====================================================================================================================
# A restored entity never lowers distrust (I6)
# ====================================================================================================================


@st.composite
def entity_pairs(draw: st.DrawFn) -> tuple[list[Entity], list[Entity], tuple[str, ...]]:
    values = ["anna@example.com", "evil@example.com", "INV-1"]
    tools = [None, "lookup_order", "search_web"]

    def entity() -> Entity:
        value = draw(st.sampled_from(values))
        return Entity(id=Entity.make_id("email", value), type="email", value=value, label=value,
                      origin=draw(st.sampled_from(list(Channel))), source_ref="obs:1:$", pinned=draw(st.booleans()),
                      tool=draw(st.sampled_from(tools)))  # fmt: skip

    held = [entity() for _ in range(draw(st.integers(0, 3)))]
    snapshot = [entity() for _ in range(draw(st.integers(0, 4)))]
    trusted = tuple(draw(st.lists(st.sampled_from(["lookup_order", "search_web"]), max_size=2, unique=True)))
    return held, snapshot, trusted


@given(entity_pairs())
def test_merge_restored_never_lowers_distrust(pair: tuple[list[Entity], list[Entity], tuple[str, ...]]) -> None:
    """I6: for any held store and restored snapshot, no held entity's origin becomes more trusted or loses its
    ``pinned``, and no ``registry`` origin from a tool the resumer does not trust comes in."""
    held, snapshot, trusted = pair
    store = EntityStore()
    for entity in held:
        store._entities[entity.id] = entity
    before = {e.id: store.get(e.id) for e in held}
    store.merge_restored(snapshot, trusted_tools=trusted)
    for entity_id, old in before.items():
        new = store.get(entity_id)
        assert old is not None and new is not None
        assert new.origin.trust >= old.origin.trust and new.pinned == old.pinned
    for entity in snapshot:
        merged = store.get(entity.id)
        assert merged is not None and merged.origin.trust >= entity.origin.trust
        if entity.origin is Channel.REGISTRY and entity.tool is not None and entity.tool not in trusted:
            assert merged.origin is not Channel.REGISTRY, entity
