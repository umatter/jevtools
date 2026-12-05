"""Property tests of secret redaction (DECISIONS "§3.5.1 / §14 secrets never leave the host"; SECURITY.md "In scope":
"secrets … written to traces or other records"; docs/THREAT_MODEL.md I12).

The drawn worlds' tools gain secret slots in every form :mod:`jevtools.redact` names: a ``secret``-kind slot reading
the profile (a secret name, ``user.api_key``, or a field only a secret slot reads, ``user.vault.token``), a schema
default the author wrote, a ``derived`` copy of a secret profile field, a slot of another kind that defaults to one
(asked, ``NOT_STATED`` → the default), and a record leaf holding one. Every secret value starts with
:data:`~tests.property.strategies.SECRET_VALUE_PREFIX`, so a leak is a substring search.

Whatever the adversarial backend answers, and after clicks: no secret value appears in the trace document,
``Decision.slots`` (or any part of the native document but the executable call), the OpenAI message's ``x_jev`` and
text, ``repr(decision)``, a feedback row, or any request a backend received; an executed call carries the real
values; the honest trace verifies with the context and, by provenance, without it.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from hypothesis import event, given
from hypothesis import strategies as st

from jevtools.canonical import canonical_str
from jevtools.decision import Decision
from jevtools.feedback import FeedbackRecord
from jevtools.loop import Agent, LoopBudget
from jevtools.policy import Outcome
from jevtools.redact import SECRET_MARKER, Redactor
from jevtools.trace import verify
from tests.property import strategies as S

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
}  # fmt: skip
"""Secret slot forms (module docstring); ``<author>`` is replaced by a drawn secret."""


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
def secret_worlds(draw: st.DrawFn) -> SecretWorld:
    world = draw(st.one_of(S.worlds(stated=True), S.worlds()))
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


def _record_texts(d: Decision) -> dict[str, str]:
    """Every record of a decision, canonical: what must never hold a secret."""
    doc = d.to_doc()
    message = d.to_openai_message()
    texts = {
        "trace": canonical_str(d.trace.to_doc()),
        "native document (but the executable call)": canonical_str({k: v for k, v in doc.items()
                                                                    if k not in ("call", "tool_calls")}),
        "x_jev": canonical_str(message["x_jev"]),
        "message text": str(message.get("content") or ""),
        "repr": repr(d),
    }  # fmt: skip
    if d.call is not None:
        texts["str(call)"] = str(d.call)
    record = FeedbackRecord.of(d, "accepted")
    if record is not None:
        texts["feedback row"] = record.model_dump_json()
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
    if "auth" in sw.forms.get(call.name, ()) and "auth" in call.arguments:
        assert call.arguments["auth"]["pin"] == profile["bank_pin"]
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
