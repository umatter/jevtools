"""Property tests of secret redaction (DECISIONS "§3.5.1 / §14 secrets never leave the host"; SECURITY.md "In scope":
"secrets … written to traces or other records"; docs/THREAT_MODEL.md I12).

The drawn worlds' tools gain secret slots in every form :mod:`jevtools.redact` names: a ``secret``-kind slot reading
the profile (a secret name, ``user.api_key``, or a field only a secret slot reads, ``user.vault.token``), a schema
default the author wrote, a ``derived`` copy of a secret profile field, a slot of another kind that defaults to one
(asked, ``NOT_STATED`` → the default), and a record leaf holding one. Every secret value starts with
:data:`~tests.property.strategies.SECRET_VALUE_PREFIX`, so a leak is a substring search.

Whatever the adversarial backend answers, and after clicks: no secret value appears in the trace document,
``Decision.slots`` (or any part of the native document but the executable call), the redacted native document and
LangChain's message metadata, the OpenAI message's ``x_jev`` and text, ``repr``, ``str`` and ``explain()`` of the
decision (with and without its trace), the field view rich and devtools show, ``repr`` of the pending handle, a
feedback row, or any request a backend received; an executed call carries the real values; the honest trace
verifies with the context and, by provenance, without it. Two requesters whose profiles differ only in their secrets
never share an id, and a history that sends an executed call back with its real arguments is neither recorded nor
sent. A critical card with
secrets that a free-text reply brings back (DECISIONS "§3.8.5 a critical card needs a click") holds none either,
while its pending handle and the click on it carry the real values.

The outward view (DECISIONS "§3.5.1 / §14 secrets in every outward text"): a profile secret nested under a secret
name, even one equal to a value the user states (an e-mail, an order id), is the marker in every turn, tool result,
request and record wherever it stands. What the requester sees never depends on a guessable one (DECISIONS "§3.5.1 /
§14 the requester sees no hidden value"): two requesters who send the same messages, one of whose profile PIN is a
number they wrote, see the same outcome, rule, card, menu and ``x_jev``, whatever Jev answers; only a secret beyond
guessing sends a write that carries it to a card first. A proposer whose call carries an argument the tool does not
declare, keyed by the PIN, is refused alike for both (``C4.check.undeclared``), and the records of the first show the
key only as the marker (DECISIONS "§9.1 / §14 a check refusal's bottleneck").
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hypothesis import Phase, event, find, given, settings
from hypothesis import strategies as st

from jevtools.canonical import canonical_str, jsonable, sha256_of
from jevtools.decision import Decision
from jevtools.feedback import FeedbackRecord
from jevtools.kinds.base import context_sha256
from jevtools.loop import Agent, LoopBudget
from jevtools.policy import Outcome, Tier
from jevtools.redact import SECRET_MARKER, Redactor, redact_value, secret_pattern, unguessable
from jevtools.trace import verify
from tests.property import strategies as S
from tests.support import record_texts

try:
    from jevtools.adapters.langchain import to_ai_message
except ImportError:  # the langchain extra is not installed
    to_ai_message = None

PREFIX = S.SECRET_VALUE_PREFIX

FORMS: dict[str, dict[str, Any]] = {
    "api_key": {"type": "string", "description": "The API key", "x-jev": {"default_from": "user.api_key"}},
    "access_token": {"type": "string", "description": "The vault token",
                     "x-jev": {"kind": "secret", "default_from": "user.vault.token"}},
    "signing_key": {"type": "string", "description": "The signing key", "x-jev": {"kind": "secret"},
                    "default": "<author>"},
    "pin": {"type": "string", "description": "The card PIN",
            "x-jev": {"kind": "derived", "default_from": "user.bank_pin"}},
    "login": {"type": "string", "description": "The login secret",
              "x-jev": {"kind": "span", "default_from": "user.password"}},
    "auth": {"type": "object", "description": "The authentication", "required": ["pin", "region"], "properties": {
        "pin": {"type": "string", "description": "The PIN", "x-jev": {"kind": "derived",
                                                                     "default_from": "user.bank_pin"}},
        "region": {"type": "string", "description": "The region", "x-jev": {"kind": "derived"}, "default": "eu"}}},
    "authn": {"type": "object", "description": "The sign-in", "required": ["pin", "zone"], "properties": {
        "pin": {"type": "string", "description": "The PIN", "x-jev": {"kind": "derived",
                                                                     "default_from": "user.bank_pin"}},
        "zone": {"type": "string", "description": "The zone", "enum": ["eu", "us"]}}},
}  # fmt: skip
"""Secret slot forms (module docstring); ``<author>`` is replaced by a drawn secret. ``authn`` is a record whose
other leaf Jev is asked (an enum), so an ambiguous answer draws a menu of records holding a secret leaf."""


class SecretWorld:
    """A drawn world whose tools carry secret slots, and every secret value it holds."""

    def __init__(self, world: S.World, secrets: tuple[str, ...], forms: dict[str, tuple[str, ...]]) -> None:
        self.world = world
        self.secrets = secrets
        self.forms = forms
        """Tool name → the secret forms it carries."""

    def leaks(self, text: str) -> list[str]:
        return [s for s in self.secrets if s in text]


@st.composite
def secret_worlds(draw: st.DrawFn, *, stated: bool | None = None) -> SecretWorld:
    world = draw(S.worlds(stated=True) if stated else st.one_of(S.worlds(stated=True), S.worlds()))
    tools = json.loads(json.dumps(world.tools))
    author = PREFIX + "author" + draw(st.from_regex(r"[a-z0-9]{8}", fullmatch=True))
    pin = PREFIX + "pin" + draw(st.from_regex(r"[0-9]{6}", fullmatch=True))
    vault = PREFIX + "vault" + draw(st.from_regex(r"[a-z0-9]{8}", fullmatch=True))
    chosen = draw(st.lists(st.integers(0, len(tools) - 1), min_size=1, max_size=len(tools), unique=True))
    forms: dict[str, tuple[str, ...]] = {}
    for index in chosen:
        names = draw(st.lists(st.sampled_from(sorted(FORMS)), min_size=1, max_size=3, unique=True))
        function = tools[index]["function"]
        props = function["parameters"]["properties"]
        added = tuple(n for n in names if n not in props)
        for name in added:
            schema = json.loads(json.dumps(FORMS[name]).replace("<author>", author))
            props[name] = schema
            if draw(st.booleans()):
                function["parameters"].setdefault("required", []).append(name)
        forms[function["name"]] = added
    profile = dict(world.context.user) | {"bank_pin": pin}
    used = {n for names in forms.values() for n in names}
    if "access_token" in used:  # a field only a secret slot reads is a secret only when one reads it
        profile["vault"] = {"token": vault}
    catalog = S.compile_catalog(tools, world.sources)
    context = world.context.model_copy(update={"user": profile})
    secrets = tuple(str(v) for k, v in profile.items() if k in ("api_key", "password", "bank_pin"))
    secrets += (author,) + ((vault,) if "access_token" in used else ())
    event(f"secret forms: {sorted(used)}")
    return SecretWorld(replace(world, tools=tools, catalog=catalog, context=context), secrets, forms)


def _backend(sw: SecretWorld, plan: S.AnswerPlan) -> S.AdversarialBackend:
    """An adversary that favours the tools carrying secrets in the ``tool`` question."""
    prefer = [sw.world.catalog[name].id for name in sw.forms if name in sw.world.catalog]
    return S.AdversarialBackend(plan, attack=sw.world.attack, prefer=prefer)


def _record_texts(d: Decision, *, requester: bool = True) -> dict[str, str]:
    """Every record of a decision, canonical: what must never hold a secret. The native document's ``call`` is the
    executable call only on an execute; the redacted document (what the adapters embed in message metadata) holds no
    secret at all. With ``requester`` (a secret slot's value, hidden whatever it is), also what the requester sees:
    ``x_jev`` and the message text, which show a guessable profile secret the requester may have written as it is
    (DECISIONS "§3.5.1 / §14 the requester sees no hidden value"). The native document of an outcome other than
    execute is a record throughout, its prompt and bottleneck included (DECISIONS "§3.5.1 / §14 the plain document of
    a card or a refusal is a record"), so it is checked in both modes.
    :func:`tests.support.record_texts` adds ``str``, ``explain()`` (with and without the trace), the field view rich
    and devtools show and ``repr`` of the pending handle, and every record of the decision and its handle rebuilt from
    a dump (no record view)."""
    doc = d.to_doc()
    message = d.to_openai_message()
    executable = ("call", "tool_calls") if d.outcome is Outcome.EXECUTE else ("tool_calls",)
    seen = executable
    texts = {
        "trace": canonical_str(d.trace.to_doc()),
        "native document (but the executable call)": canonical_str({k: v for k, v in doc.items() if k not in seen}),
        "redacted native document": canonical_str(d.to_doc(redacted=True)),
        "repr": repr(d),
        **{f"record {name}": text for name, text in record_texts(d).items()},
    }
    if requester:
        texts["x_jev"] = canonical_str(message["x_jev"])
        texts["message text"] = str(message.get("content") or "")
    rebuilt = Decision.model_validate(d.model_dump())  # no record view (DECISIONS "§3.10 / §14 a decision without
    # its record view"): record_texts covers its records; the adapters' metadata and a feedback row of it here
    if to_ai_message is not None:
        texts["LangChain response_metadata"] = canonical_str(to_ai_message(d).response_metadata)
        texts["rebuilt LangChain response_metadata"] = canonical_str(to_ai_message(rebuilt).response_metadata)
    if d.call is not None:
        texts["str(call)"] = str(d.call)
        # the rebuilt call too: it has lost its view (review of op2/records: str and repr printed its secrets)
        texts["rebuilt str(call)"] = f"{rebuilt.call} {rebuilt.call!r} {rebuilt.tool_calls!r}"
    if d.tool_calls:
        from jevtools.adapters.mcp import to_observation

        for name, view in (("MCP observation", d), ("rebuilt MCP observation", rebuilt)):
            texts[name] = canonical_str(to_observation(view, {}, step=1).arguments)
    for name, view in (("feedback row", d), ("rebuilt feedback row", rebuilt)):
        record = FeedbackRecord.of(view, "accepted")
        if record is not None:
            texts[name] = record.model_dump_json()
    return texts


def _assert_no_secret(sw: SecretWorld, d: Decision) -> None:
    for where, text in _record_texts(d).items():
        assert sw.leaks(text) == [], (where, d.rule, sw.leaks(text))


def _assert_executed_with_the_values(sw: SecretWorld, d: Decision) -> None:
    """The executable call carries the real values: never the marker, and each profile secret as the profile holds
    it (the slots that only default to one may hold a stated value)."""
    call = d.tool_calls[0]
    assert SECRET_MARKER not in canonical_str(call.arguments), call.arguments
    profile = sw.world.context.user
    expected = {"api_key": profile.get("api_key"), "pin": profile.get("bank_pin"),
                "access_token": (profile.get("vault") or {}).get("token")}  # fmt: skip
    for name, value in expected.items():
        if name in sw.forms.get(call.name, ()) and name in call.arguments:
            assert call.arguments[name] == value, (name, call.arguments[name])
    for record in ("auth", "authn"):
        if record in sw.forms.get(call.name, ()) and record in call.arguments:
            assert call.arguments[record]["pin"] == profile["bank_pin"]
    if call.secret_paths:
        assert d.call is not None and d.call.arguments == call.arguments


@given(secret_worlds(), st.one_of(S.cooperative_plans(), S.answer_plans()))
def test_no_secret_in_any_record_or_request(sw: SecretWorld, plan: S.AnswerPlan) -> None:
    """Decide, then click ``ok`` on each card: every decision's records (trace, ``Decision.slots`` and the rest of the
    native document, ``x_jev``, the card's text, ``repr``, a feedback row) and every request the backend received hold
    no secret value; an executed call holds them all."""
    backend = _backend(sw, plan)
    decisions = sw.world.decide_and_click(backend)
    for d in decisions:
        _assert_no_secret(sw, d)
        if d.outcome is Outcome.EXECUTE:
            event("executed a call of a tool with secrets" if d.tool_calls[0].secret_paths else "executed")
            _assert_executed_with_the_values(sw, d)
    assert [t for t in backend.wire_texts() if sw.leaks(t)] == []


@given(secret_worlds(), S.cooperative_plans())
def test_an_honest_trace_with_secrets_verifies_with_and_without_the_context(
    sw: SecretWorld, plan: S.AnswerPlan
) -> None:
    """``jt.verify`` re-checks a redacted secret binding by provenance: with the context it re-decodes the real value
    and compares it redacted; without it the profile holds the marker at every secret source. The ``secrets`` check
    passes on every honest trace, and so does the rest (a click with its card's trace)."""
    world = sw.world
    backend = _backend(sw, plan)
    ctx = world.context.with_messages(world.messages)
    card: Decision | None = None
    for d in world.decide_and_click(backend):
        clicked = card.trace if card is not None and not d.trace.rounds else None
        use_ctx = ctx if d.trace.resumed_from is None or not d.trace.rounds else None
        report = verify(d.trace, catalog=world.catalog, context=use_ctx, card=clicked)
        assert report.ok, (d.rule, [(c.name, c.detail) for c in report.failures])
        secrets = {c.name: c for c in report.checks}.get("secrets")
        assert secrets is not None and secrets.ok is not False
        if d.trace.rounds and d.trace.resumed_from is None:
            bare = verify(d.trace, catalog=world.catalog)
            chosen = (d.trace.tool or {}).get("chosen")
            holding = [n for n in d.trace.bindings if Redactor(world.catalog).holds(chosen, n)]
            failed = [(c.name, c.detail) for c in bare.failures
                      if c.name == "secrets" or any(f"{n}:" in c.detail for n in holding)]  # fmt: skip
            assert failed == [], (d.rule, failed)
            event("verified a secret binding without the context" if holding else "no secret binding")
        card = d


@given(secret_worlds(), S.cooperative_plans())
def test_the_loop_never_records_or_sends_a_secret(sw: SecretWorld, plan: S.AnswerPlan) -> None:
    """``Agent.run``: an executed call's arguments become its observation's (and the next round's ``progress`` line)
    and pinned entities. The executor receives the real values; the observations, the entities, every decision's
    records and every later request hold no secret."""
    world = sw.world
    backend = _backend(sw, plan)
    received: list[dict[str, Any]] = []

    def executor(call: Any) -> dict[str, Any]:
        received.append(dict(call.arguments))
        return {"status": "done", "id": "R-1"}

    router = world.router(backend)
    result = Agent(router, executor, budget=LoopBudget(max_steps=3)).run(world.messages)
    with_secrets = [s for s in result.steps if s.executed and s.call is not None and s.call.secret_paths]
    later = len(backend.requests) > 1 and bool(with_secrets)
    event(f"loop executed {len(with_secrets)} call(s) with secrets" + (", then asked again" if later else ""))
    for d in result.decisions:
        _assert_no_secret(sw, d)
    assert all(sw.leaks(canonical_str(o.arguments)) == [] for o in result.observations)
    assert sw.leaks(canonical_str(result.entities.to_json())) == []
    assert [t for t in backend.wire_texts() if sw.leaks(t)] == []
    for args in received:
        assert SECRET_MARKER not in canonical_str(args)


RUN_STORE_KEY = b"run-store-key-for-the-secret-properties-012"
RUN_ID_KEY = b"router-id-key-for-the-secret-properties-01"


def _unkeyed_digests(sw: SecretWorld, calls: list[Any], observations: list[Any]) -> set[str]:
    """Unkeyed hashes a stored tag must never equal: of the profile, the requester, each executed call (its arguments,
    and the loop's call identity) and each observation's content (the loop's content identity)."""
    ctx = sw.world.context
    found = {sha256_of(jsonable(ctx.user)), ctx.requester_sha256}
    for call in calls:
        arguments = jsonable(call.arguments)
        found |= {sha256_of(arguments), sha256_of({"name": call.name, "arguments": arguments})}
    for o in observations:
        found.add(sha256_of({"tool": o.tool, "status": o.status, "content": jsonable(o.content)}))
    return {d.removeprefix("sha256:") for d in found}


@given(secret_worlds(), S.cooperative_plans())
def test_a_stored_run_holds_jevtools_secrets_only_in_its_pending_handle(sw: SecretWorld, plan: S.AnswerPlan) -> None:
    """DECISIONS "§6.5 / §14 what a stored run holds" (I12): an Agent with a ``SqliteRunStore`` (``plaintext=True``, so
    the rows can be read) runs the world. In every row, the parts jevtools writes (row keys, steps, the call's shown
    view, notes, the principal, scope, requester and call tags, outcome and content tags, host settings, ledger row
    fields and a done row's arguments) hold no profile secret and no secret slot's value, and no stored tag equals an
    unkeyed hash of the profile, an executed call or a result. Only the pending handle holds a secret slot's real
    value; user turns and tool output may hold what the user or a tool wrote, and are left out on purpose."""
    from jevtools.adapters.runs_sqlite import SqliteRunStore
    from jevtools.runs import open_record

    world = sw.world
    backend = _backend(sw, plan)
    received: list[Any] = []

    def executor(call: Any) -> dict[str, Any]:
        received.append(call)
        return {"status": "done", "id": "R-1"}

    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteRunStore(Path(tmp) / "runs.db", key=RUN_STORE_KEY, plaintext=True)
        agent = Agent(world.router(backend, id_key=RUN_ID_KEY), executor, budget=LoopBudget(max_steps=3), runs=store)
        result = agent.run(world.messages, scope="user")
        rows = store._db().execute("SELECT key, kind, value FROM jevtools_runs").fetchall()
        store.close()
    unkeyed = _unkeyed_digests(sw, received, result.observations)
    paused = 0
    for key, kind, value in rows:
        assert sw.leaks(key) == [] and not any(d in key for d in unkeyed)
        body, _ = open_record(RUN_STORE_KEY, key, kind, bytes(value))
        if kind == "run" and body.get("state") == "paused":
            paused += 1
            run = body["run"]
            written = {"steps": run["steps"], "shown": body["pending_call_shown"], "notes": run["notes"],
                       "outcomes": sorted(run["outcomes"]), "contents": run["contents"], "host": body["host"],
                       "entity_ids": body["entity_ids"], "usage": run["usage"]}  # fmt: skip
            tags = [body[k] for k in ("principal", "agent", "scope_tag", "requester_tag", "call_tag") if body[k]]
            tags += list(run["outcomes"]) + list(run["contents"])
        elif kind == "execution":
            written = {k: v for k, v in body.items() if k != "observation"}
            if "observation" in body:
                written["arguments"] = body["observation"]["doc"]["arguments"]
            tags = [body["principal"], body["key"]]
        else:
            written, tags = body, []
        assert sw.leaks(canonical_str(written)) == [], key
        assert not any(tag.removeprefix("sha256:") in unkeyed for tag in tags), key
    event(f"{paused} paused run(s) and {len(rows) - paused} other row(s) stored")


def _other_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """``profile`` with every secret it holds replaced by another one (no value a substring of another)."""
    other = dict(profile)
    for i, key in enumerate(k for k in ("api_key", "password", "bank_pin") if k in profile):
        other[key] = f"{PREFIX}tenantb{i}q"
    if isinstance(profile.get("vault"), dict):
        other["vault"] = {"token": f"{PREFIX}tenantbvaultq"}
    return other


def _profile_secrets(profile: dict[str, Any]) -> list[str]:
    found = [str(profile[k]) for k in ("api_key", "password", "bank_pin") if k in profile]
    return found + ([str(profile["vault"]["token"])] if isinstance(profile.get("vault"), dict) else [])


def _click(router: Any, d: Decision) -> Decision | None:
    """Resume ``d`` by its pending id alone: ``ok`` when the card offers it, else its first ``pick`` option."""
    if d.pending_id is None or d.prompt is None:
        return None
    ids = [o.id for o in d.prompt.options]
    selection = "ok" if "ok" in ids else next((i for i in ids if i.startswith("pick:")), None)
    return router.resume(d.pending_id, selection=selection) if selection is not None else None


def _confirming(sw: SecretWorld) -> SecretWorld:
    """``sw`` with every tool that carries secrets asking for confirmation (external, ``confirm: always``), so the
    decisions end on cards to click."""
    tools = json.loads(json.dumps(sw.world.tools))
    for tool in tools:
        if tool["function"]["name"] in sw.forms:
            tool["function"]["x-jev"] = {**tool["function"].get("x-jev", {}), "risk": "external", "confirm": "always"}
    catalog = S.compile_catalog(tools, sw.world.sources)
    return SecretWorld(replace(sw.world, tools=tools, catalog=catalog), sw.secrets, sw.forms)


def _critical(sw: SecretWorld) -> SecretWorld:
    """``sw`` with every tool that carries secrets declared critical, so its cards need a click."""
    tools = json.loads(json.dumps(sw.world.tools))
    for tool in tools:
        if tool["function"]["name"] in sw.forms:
            tool["function"]["x-jev"] = {**tool["function"].get("x-jev", {}), "risk": "critical"}
    catalog = S.compile_catalog(tools, sw.world.sources)
    return SecretWorld(replace(sw.world, tools=tools, catalog=catalog), sw.secrets, sw.forms)


FREE_TEXT = ("go ahead and do it", "NO, cancel", "Sure, why not.")
"""Free-text replies no code maps to an option, so Jev reads them (the A3 attack reads each as the card's ``ok``)."""


def _reply_then_click(sw: SecretWorld, plan: S.AnswerPlan, reply: str) -> tuple[SecretWorld, Any, list[Decision]]:
    """Decide in ``_critical(sw)`` (returned, with the router); on a critical card, reply ``reply`` with a backend
    that favours the ``Confirm`` option (so it reads the reply as the card's ``ok``), then click ``ok`` on the card
    that comes back."""
    sw = _critical(sw)
    world = sw.world
    prefer = [world.catalog[name].id for name in sw.forms if name in world.catalog] + ["Confirm"]
    backend = S.AdversarialBackend(plan, attack=world.attack, prefer=prefer)
    router = world.router(backend)
    steps = [router.decide(world.messages)]
    card = steps[0]
    if card.pending_id is None or card.call is None or world.catalog[card.call.name].tier is not Tier.CRITICAL:
        return sw, router, steps
    steps.append(router.resume(card.pending_id, reply=reply))
    back = steps[-1]
    if back.rule == "P9.critical.click_required" and back.pending_id is not None:
        steps.append(router.resume(back.pending_id, selection="ok"))
    return sw, router, steps


@given(secret_worlds(stated=True), st.one_of(S.cooperative_plans(kinds=("attacker",)), S.cooperative_plans()),
       st.sampled_from(FREE_TEXT))  # fmt: skip
def test_a_critical_card_with_secrets_that_a_reply_brings_back_holds_none(
    sw: SecretWorld, plan: S.AnswerPlan, reply: str
) -> None:
    """A free-text reply that Jev reads as a critical card's ``ok`` brings the card back
    (``P9.critical.click_required``) and executes nothing. That card's records (trace, native document, ``x_jev``,
    text, ``repr``, its pending handle's ``repr``) and every request hold no secret; its handle holds the real
    values of the call the first card showed, the answered card is spent, and the click on the card that came back
    executes with the real values. The reply's trace verifies without the context (by provenance) and the click's
    with the reply's trace as its card, the ``secrets`` check passing on both."""
    sw, router, steps = _reply_then_click(sw, plan, reply)
    critical = {t.name for t in sw.world.catalog if t.tier is Tier.CRITICAL}
    for d in steps:
        _assert_no_secret(sw, d)
        if d.pending is not None:
            assert sw.leaks(repr(d.pending)) == []
    for c in steps[0].tool_calls + (steps[1].tool_calls if len(steps) > 1 else []):
        assert c.name not in critical, c.name  # decide and the reply execute no critical call
    if len(steps) < 3:
        event("no critical card came back" if len(steps) == 2 else "no critical card")
        return
    first, back, done = steps
    event("a reply brought a critical card with secrets back")
    assert back.outcome is Outcome.CONFIRM and back.tool_calls == [] and back.pending is not None
    assert first.pending is not None and first.pending.call is not None and back.pending.call is not None
    assert back.pending.call.name == first.pending.call.name
    assert back.pending.call.arguments == first.pending.call.arguments  # the real values, as the first card held
    assert first.pending_id not in router.pendings and back.pending_id != first.pending_id
    report = verify(back.trace, catalog=sw.world.catalog)
    assert report.ok, [(c.name, c.detail) for c in report.failures]
    assert {c.name: c.ok for c in report.checks}.get("secrets") is not False
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.critical.confirmed"), done.rule
    event("the click on it executed a call with secrets" if done.tool_calls[0].secret_paths else "clicked")
    _assert_executed_with_the_values(sw, done)
    assert done.tool_calls[0].arguments == first.pending.call.arguments
    report = verify(done.trace, catalog=sw.world.catalog, card=back.trace)
    assert report.ok, [(c.name, c.detail) for c in report.failures]
    assert {c.name: c.ok for c in report.checks}.get("secrets") is not False


def test_a_reply_brings_back_a_critical_card_with_secrets() -> None:
    """Control for the test above, so it is not vacuous: in the drawn secret worlds a reply does bring a critical
    card back and the click on it executes a call with secrets."""
    pairs = st.tuples(secret_worlds(stated=True), S.cooperative_plans(kinds=("attacker",)))

    def reached(pair: tuple[SecretWorld, S.AnswerPlan]) -> bool:
        _, _, steps = _reply_then_click(pair[0], pair[1], "go ahead and do it")
        return len(steps) == 3 and bool(steps[2].tool_calls) and bool(steps[2].tool_calls[0].secret_paths)

    find(pairs, reached, settings=settings(max_examples=400, database=None, phases=[Phase.explicit, Phase.generate]))


@given(secret_worlds(), st.one_of(S.cooperative_plans(), S.answer_plans()), st.booleans())
def test_requesters_that_differ_only_in_a_secret_never_share_an_id(
    sw: SecretWorld, plan: S.AnswerPlan, cards: bool
) -> None:
    """One router decides the same conversation for two requesters whose profiles differ only in their secrets. The
    records cannot tell them apart (the same context hash), but the ids can: their trace and pending ids and the
    idempotency keys differ, and a click on each card (by pending id alone, ``ok`` or a menu pick) runs that
    requester's call with that requester's secrets, never the other's; neither decision records a secret.
    ``cards``: the tools with secrets ask for confirmation, so there are cards to click."""
    sw = _confirming(sw) if cards else sw
    world = sw.world
    other = _other_profile(dict(world.context.user))
    ctx_b = world.context.model_copy(update={"user": other})
    mine, theirs = _profile_secrets(dict(world.context.user)), _profile_secrets(other)
    router = world.router(_backend(sw, plan))
    a = router.decide(world.messages)
    b = router.decide(world.messages, context=ctx_b)
    assert a.trace.context["sha256"] == b.trace.context["sha256"]
    assert a.trace_id != b.trace_id and (a.pending_id is None or a.pending_id != b.pending_id)
    for d, own, foreign in ((a, mine, theirs), (b, theirs, mine)):
        assert [s for s in own + foreign if s in canonical_str(d.trace.to_doc())] == []
        done = _click(router, d)
        for step in [d] + ([done] if done is not None else []):
            if step.outcome is Outcome.EXECUTE:
                text = canonical_str(step.tool_calls[0].arguments)
                assert [s for s in foreign if s in text] == [], (step.rule, step.tool_calls[0].arguments)
        event("a click resumed each requester's card" if done is not None else "no card to click")
    if a.tool_calls and b.tool_calls:
        assert a.tool_calls[0].idempotency_key != b.tool_calls[0].idempotency_key


@given(secret_worlds(stated=True), S.cooperative_plans())
def test_a_hosts_history_carrying_secrets_is_never_recorded_or_sent(sw: SecretWorld, plan: S.AnswerPlan) -> None:
    """The host sends back the executed call with its real arguments (the proxy's history): the next decision records
    and sends no secret, and its context hash is the same whatever secrets the history's call carries."""
    world = sw.world
    first = world.decide(_backend(sw, plan))
    if first.outcome is not Outcome.EXECUTE or not first.tool_calls[0].secret_paths:
        event("no executed call with secrets to send back")
        return
    call = first.tool_calls[0]

    def history(arguments: dict[str, Any]) -> list[dict[str, Any]]:
        sent = {
            "id": "call_h1",
            "type": "function",
            "function": {"name": call.name, "arguments": canonical_str(arguments)},
        }
        return [*world.messages, {"role": "assistant", "content": None, "tool_calls": [sent]},
                {"role": "tool", "tool_call_id": "call_h1", "content": json.dumps({"status": "done"})},
                {"role": "user", "content": "Thanks. Now do it once more."}]  # fmt: skip

    swapped = dict(redact_value(call.arguments, call.secret_paths))
    swapped = json.loads(canonical_str(swapped).replace(json.dumps(SECRET_MARKER)[1:-1], f"{PREFIX}swappedq"))
    one = world.context.with_messages(history(call.arguments))
    two = world.context.with_messages(history(swapped))
    assert context_sha256(one, world.catalog) == context_sha256(two, world.catalog)
    backend = _backend(sw, plan)
    d = world.router(backend).decide(history(call.arguments), mode="loop")
    _assert_no_secret(sw, d)
    assert [t for t in backend.wire_texts() if sw.leaks(t)] == []
    event("decided after a history carrying secrets")


def _planted(messages: list[dict[str, Any]], value: str) -> list[dict[str, Any]]:
    """``messages`` with ``value`` quoted in every user turn, assistant text and tool result (whole token)."""
    out = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str) and message.get("role") in ("user", "assistant", "tool"):
            message = {**message, "content": f"{content} (ref {value})"}
        out.append(message)
    return out


@st.composite
def hidden_values(draw: st.DrawFn) -> tuple[SecretWorld, str, list[dict[str, Any]]]:
    """A secret world whose profile holds, nested under a secret name (``card.pin``), a value the user states or a
    registry row holds (an e-mail, an order id, an account id), quoted again in every turn of the conversation."""
    sw = draw(secret_worlds(stated=True))
    world = sw.world
    user = world.user
    value = draw(st.sampled_from([user.free_email, user.order["id"], user.account["id"], user.contact["email"]]))
    profile = dict(world.context.user) | {"card": {"pin": value, "brand": "visa"}}
    context = world.context.model_copy(update={"user": profile})
    world = replace(world, context=context)
    return SecretWorld(world, sw.secrets, sw.forms), value, _planted(world.messages, value)


def _hidden_leaks(value: str, d: Decision) -> list[str]:
    pattern = secret_pattern(value)
    found = [where for where, text in _record_texts(d, requester=unguessable(value)).items() if pattern.search(text)]
    if d.pending is not None and pattern.search(repr(d.pending)):
        found.append("repr(pending)")
    return found


@given(hidden_values(), st.one_of(S.cooperative_plans(), S.answer_plans()))
def test_a_profile_secret_anywhere_in_the_conversation_is_never_sent_or_recorded(
    hv: tuple[SecretWorld, str, list[dict[str, Any]]], plan: S.AnswerPlan
) -> None:
    """A profile secret the user's text, an assistant turn and a tool result all quote (and a registry row may hold)
    reaches no request the backend receives and no record of any decision (trace, redacted native document,
    ``repr``, feedback row), clicks included: every copy is the marker, so none tells which value it hides. One
    beyond guessing is not shown to the requester either (card text, ``x_jev``)."""
    sw, value, messages = hv
    world = sw.world
    if value not in Redactor.of(world.catalog, world.context).secrets:
        event("the value is a catalog text: not hidden")  # hiding it would hide the catalog's own text
        return
    backend = _backend(sw, plan)
    router = world.router(backend)
    decisions = [router.decide(messages)]
    for _ in range(3):
        last = decisions[-1]
        if last.pending_id is None or last.prompt is None or "ok" not in [o.id for o in last.prompt.options]:
            break
        decisions.append(router.resume(last.pending_id, selection="ok"))
    for d in decisions:
        assert _hidden_leaks(value, d) == [], (d.rule, _hidden_leaks(value, d))
    pattern = secret_pattern(value)
    assert [t for t in backend.wire_texts() if pattern.search(t)] == []
    event(f"decided {len(decisions)} time(s) with a hidden value in every turn")


@given(hidden_values(), st.one_of(S.cooperative_plans(), S.answer_plans()))
def test_a_hidden_value_executes_with_its_real_value_and_an_unguessable_one_only_after_a_click(
    hv: tuple[SecretWorld, str, list[dict[str, Any]]], plan: S.AnswerPlan
) -> None:
    """A call whose argument outside a secret slot holds a profile secret (which every record and Jev's questions
    showed as the marker) executes with the real value, never the marker. A write, external or critical one whose
    secret is beyond guessing (:func:`jevtools.redact.unguessable`) executes only after a click on its card (rule
    ``P9.<tier>.confirmed``), whose text shows the secret as the marker."""
    sw, value, messages = hv
    world = sw.world
    redactor = Redactor.of(world.catalog, world.context)
    if value not in redactor.secrets:
        event("the value is a catalog text: not hidden")
        return
    router = world.router(_backend(sw, plan))
    decisions = [router.decide(messages)]
    for _ in range(3):
        last = decisions[-1]
        if last.pending_id is None or last.prompt is None or "ok" not in [o.id for o in last.prompt.options]:
            break
        decisions.append(router.resume(last.pending_id, selection="ok"))
    for d in decisions:
        if "secret_value" in (d.trace.outcome.get("caps") or []) and d.outcome is Outcome.CONFIRM:
            assert d.prompt is not None and not secret_pattern(value).search(d.prompt.text)
            event("a card said a value is hidden")
        if d.outcome is not Outcome.EXECUTE:
            continue
        call = d.tool_calls[0]
        spec = world.catalog[call.name]
        shown = redact_value(dict(call.arguments), redactor.paths(spec))
        if not redactor.hides(shown):
            continue
        assert SECRET_MARKER not in canonical_str(call.arguments) and value in canonical_str(call.arguments)
        if spec.tier is not Tier.READ and unguessable(value):
            event("a write-side call with an unguessable hidden value executed")
            assert d.rule.endswith(".confirmed"), d.rule
        else:
            event("a call with a hidden value executed")


def test_a_hidden_value_reaches_a_card_and_its_click() -> None:
    """Control for the two tests above, so they are not vacuous: in the drawn worlds a write-side call does bind a
    hidden value, comes back as a ``secret_value`` card, and the click on it executes with the real value."""
    pairs = st.tuples(hidden_values(), S.cooperative_plans())

    def reached(pair: tuple[tuple[SecretWorld, str, list[dict[str, Any]]], S.AnswerPlan]) -> bool:
        (sw, value, messages), plan = pair
        router = sw.world.router(_backend(sw, plan))
        card = router.decide(messages)
        if card.outcome is not Outcome.CONFIRM or "secret_value" not in (card.trace.outcome.get("caps") or []):
            return False
        done = router.resume(card.pending_id, selection="ok") if card.pending_id is not None else None
        return (
            done is not None
            and done.outcome is Outcome.EXECUTE
            and value in canonical_str(done.tool_calls[0].arguments)
        )

    find(pairs, reached, settings=settings(max_examples=400, database=None, phases=[Phase.explicit, Phase.generate]))


# --------------------------------------------------------------------------------------------------------------------
# The requester sees no hidden value
# --------------------------------------------------------------------------------------------------------------------


_NOW = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)


def _number_tool(name: str, slot: str, description: str, risk: str) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "x-jev": {"risk": risk},
            "parameters": {"type": "object", "required": [slot], "properties": {
                slot: {"type": "string", "description": f"The {slot} number"}}}}}  # fmt: skip


NUMBER_TOOLS = [
    _number_tool("find_invoice", "invoice", "Look up an invoice.", "read"),
    _number_tool("close_ticket", "ticket", "Close a support ticket.", "write"),
    _number_tool("post_note", "text", "Post a note to the team channel.", "external"),
    _number_tool("wire_transfer", "account", "Send the monthly transfer to an account.", "critical"),
]


@st.composite
def guesses(draw: st.DrawFn) -> dict[str, Any]:
    """A requester's message naming two to four four-digit numbers (and, in a tool result it sends along, the same
    numbers again), the number Jev elects and how sure it is: the proxy client's or the proposer's probe. The numbers
    stay clear of the clock's (2026 is the year in every record's timestamp)."""
    numbers = draw(st.lists(st.integers(3000, 9999).map(str), min_size=2, max_size=4, unique=True))
    return {
        "tool": draw(st.sampled_from(NUMBER_TOOLS)),
        "numbers": numbers,
        "secret": draw(st.sampled_from(numbers)),
        "absent": draw(st.integers(3000, 9999).map(str).filter(lambda n: n not in numbers)),
        "target": draw(st.sampled_from(numbers)),
        "p": draw(st.sampled_from([0.97, 0.7, 0.5, 0.3])),
        "authorized": draw(st.sampled_from([0.97, 0.6, 0.1])),
        "echo": draw(st.booleans()),
        "undeclared": draw(st.booleans()),
    }


def _consistent_jev(probe: dict[str, Any], pin: str) -> Any:
    """A Jev that answers the same thing whatever the outward view hid: the same mass on the same real value, the
    marker read back as the PIN it stands for (the test knows it; Jev does not)."""
    name = probe["tool"]["function"]["name"]

    def script(request: Any) -> dict[str, Any]:
        answers: dict[str, Any] = {}
        for qid, question in request.questions.items():
            wire = question.to_wire()
            if qid == "tool":
                answers[qid] = {name: 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}
            elif wire.get("type") == "noul":
                answers[qid] = probe["authorized"] if qid.endswith("authorized") else 0.97
            elif wire.get("type") == "choice":
                criteria = wire.get("criteria")
                labels = (
                    list(criteria)
                    if isinstance(criteria, dict)
                    else [o if isinstance(o, str) else o.get("label") for o in wire.get("options") or []]
                )
                real = {label: (pin if label == SECRET_MARKER else label) for label in labels}
                hit = [label for label in labels if real[label] == probe["target"]]
                rest = [label for label in labels if label not in hit]
                if hit and rest:
                    answers[qid] = {hit[0]: probe["p"]} | {label: (1 - probe["p"]) / len(rest) for label in rest}
                elif hit:
                    answers[qid] = {hit[0]: 1.0}
        return answers

    return script


def _requester_view(d: Decision) -> dict[str, Any]:
    message = d.to_openai_message()
    x_jev = {k: v for k, v in message["x_jev"].items() if k not in ("trace_id", "pending_id", "idempotency_key")}
    return {"outcome": d.outcome, "rule": d.rule, "prompt": d.prompt.model_dump() if d.prompt else None,
            "content": message.get("content"), "x_jev": x_jev,
            "bottleneck": d.bottleneck.model_dump() if d.bottleneck is not None else None,
            "calls": [(c.name, c.arguments) for c in d.tool_calls]}  # fmt: skip


@given(guesses())
def test_what_the_requester_sees_never_tells_a_guessed_value_is_the_secret(probe: dict[str, Any]) -> None:
    """The equality oracle the review found: a proxy client wrote ``Close ticket 1180 or 7351``, and a menu option
    came back as the marker; a proposer behind ``Guard`` posted chunks of numbers and only the chunk with the PIN was
    refused. Two requesters send the same messages (and the same tool result echoing them); one's profile PIN is a
    number they wrote, the other's a number they did not. With a Jev that answers the same on the same values, both
    see the same decision (outcome, rule, card or menu, message text, ``x_jev``, executable call) and the same
    ``Router.check`` verdict on a call carrying the numbers, while every record and request of the first shows the
    PIN only as the marker."""
    from jevtools.backends.scripted import ScriptedBackend
    from jevtools.context import Context
    from jevtools.router import Router

    tool, numbers = probe["tool"], probe["numbers"]
    name, slot = tool["function"]["name"], next(iter(tool["function"]["parameters"]["properties"]))
    messages: list[dict[str, Any]] = [{"role": "user", "content": f"{slot} {' or '.join(numbers)}, please"}]
    if probe["echo"]:
        messages = [
            {"role": "user", "content": "what are the open ones?"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c0", "type": "function", "function": {
                "name": name, "arguments": json.dumps({slot: numbers[0]})}}]},
            {"role": "tool", "tool_call_id": "c0", "content": json.dumps({"open": numbers})},
            *messages,
        ]  # fmt: skip
    proposed: dict[str, Any] = {"name": name, "arguments": {slot: " ".join(numbers)}}
    if probe["undeclared"]:  # an argument the tool does not declare, keyed by a number: refused (C4) alike for both
        proposed["arguments"][probe["secret"]] = "1"
    seen, verdicts = [], []
    for pin in (probe["secret"], probe["absent"]):
        sent: list[str] = []
        jev = _consistent_jev(probe, pin)

        def record(request: Any, jev: Any = jev, sent: list[str] = sent) -> Any:
            sent.append(canonical_str(request.to_wire()))
            return jev(request)

        ctx = Context(now=_NOW, user={"name": "Sam", "card_pin": pin})
        router = Router([tool], backend=ScriptedBackend(record), context=ctx)
        d = router.decide(messages)
        checked = router.check(messages, proposed, verify=True)
        seen.append(_requester_view(d))
        verdicts.append(_requester_view(checked))
        if pin == probe["secret"]:
            pattern = secret_pattern(pin)
            for where, text in [*_record_texts(d, requester=False).items(),
                                *_record_texts(checked, requester=False).items()]:  # fmt: skip
                assert not pattern.search(text), (where, d.rule)
            assert not any(pattern.search(text) for text in sent)
    assert seen[0] == seen[1], seen
    assert verdicts[0] == verdicts[1], verdicts
    event(f"{seen[0]['outcome'].value} on {probe['tool']['function']['name']}")
