"""Where the two 0.3 changes meet: a critical card that needs a click (DECISIONS "§3.8.5 a critical card needs a
click") on a tool with secret slots (DECISIONS "§3.5.1 / §14 secrets never leave the host").

A free-text reply Jev reads as the card's ``ok`` brings the card back under ``P9.critical.click_required``. That card
is a record like any other: its text, ``x_jev``, native document, trace and the ``repr`` of its pending handle hold
``‹secret›``, while the handle and the call the click executes hold the real values. The answered card is spent, the
ids of cards that differ only in a secret stay apart under the HMAC, and ``jt.verify`` passes the honest reply and
click (``secrets`` included) and fails a forged execute on the reply. Scripted answers are illustrative [I]; they
drive the branches, not Jev accuracy.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from jevtools.canonical import canonical_str
from jevtools.context import Context, Turn
from jevtools.decision import Decision
from jevtools.feedback import FeedbackLog
from jevtools.kinds.base import context_sha256
from jevtools.policy import CLICK_REQUIRED_BAND, Outcome
from jevtools.redact import SECRET_MARKER
from jevtools.router import Router
from jevtools.templates import CLICK_REQUIRED
from jevtools.trace import Trace, verify
from tests.support import record_texts
from tests.unit.test_critical_click import _forge_execute
from tests.unit.test_secret_redaction import (
    ANSWERS,
    CTX_A,
    CTX_B,
    KEYED,
    REAL,
    REDACTED,
    REQUEST,
    _leaks,
    _router,
    _tool,
    _trace_text,
)

REPLY = "hmm, NO wait, cancel that"
"""A refusal, which a wrong or adversarial Jev reads as the card's ``ok``."""
READ_AS_OK = {"Confirm": 0.95, "OTHER": 0.03, "CANCEL": 0.02}


def _script(req: Any) -> dict[str, Any]:
    out: dict[str, Any] = {**ANSWERS, **{q: 0.97 for q in req.questions if ".verify." in q}}  # Router.check's Nouls
    if "reply" in req.questions:
        out["reply"] = READ_AS_OK
    return out


def _critical_router(tool: dict[str, Any] | None = None, **kw: Any) -> tuple[Router, list[str]]:
    router, sent = _router(tool or _tool(risk="critical"), script=_script, **kw)
    router.backend.test_double = False  # type: ignore[attr-defined]  # stands in for a real Jev backend
    return router, sent


def _records(d: Decision) -> str:
    """Every record of a card: what must hold the marker, never a value."""
    assert d.trace is not None
    return " ".join([canonical_str(d.trace.to_doc()), canonical_str(d.to_doc()), canonical_str(d.to_openai_message()),
                     d.prompt.text if d.prompt is not None else "", repr(d), repr(d.pending),
                     *record_texts(d).values()])  # fmt: skip


def _checks(report: Any) -> dict[str, bool | None]:
    return {c.name: c.ok for c in report.checks}


def test_a_critical_card_with_secrets_comes_back_redacted(tmp_path: Path) -> None:
    router, sent = _critical_router(feedback=FeedbackLog(tmp_path / "f.jsonl", keep_arguments=True))
    d = router.decide(REQUEST)
    assert (d.outcome, d.rule) == (Outcome.CONFIRM, "P9.critical.confirm_band") and d.prompt is not None
    r = router.resume(d.pending_id or "", reply=REPLY)
    assert (r.outcome, r.rule) == (Outcome.CONFIRM, "P9.critical.click_required") and r.tool_calls == []
    assert r.trace is not None and r.trace.outcome["caps"][-1] == CLICK_REQUIRED_BAND
    assert r.prompt is not None and r.prompt.text.startswith(d.prompt.text)
    assert r.prompt.text.endswith(CLICK_REQUIRED.format(ok="Confirm", yes="yes"))
    assert SECRET_MARKER in r.prompt.text and _leaks(_records(r)) == [] and _leaks(_records(d)) == []
    assert r.to_doc()["call"]["arguments"] == REDACTED and r.trace.call == {"name": "post_update",
                                                                            "arguments": REDACTED}  # fmt: skip
    # the handle of the card that came back holds the real values of the call the first card showed
    assert r.pending is not None and r.pending.call is not None and r.pending.call.arguments == REAL
    assert r.pending.call.secret_paths and _leaks(repr(r.pending.call)) == []
    # the answered card is spent, by id and as a handle an adapter kept
    assert d.pending_id not in router.pendings and r.pending_id in router.pendings
    with pytest.raises(KeyError, match="unknown pending id"):
        router.resume(d.pending_id or "", selection="ok")
    assert d.pending is not None
    for kwargs in ({"selection": "ok"}, {"reply": REPLY}):
        with pytest.raises(KeyError, match="was answered") as raised:
            router.resume(d.pending, **kwargs)  # type: ignore[arg-type]
        assert _leaks(str(raised.value)) == []
    done = router.resume(r.pending_id or "", selection="ok")
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.critical.confirmed")
    assert done.tool_calls[0].arguments == REAL and done.call is not None and done.call.arguments == REAL
    assert _leaks(_trace_text(done)) == [] and _leaks(" ".join(sent)) == []
    assert _leaks((tmp_path / "f.jsonl").read_text()) == []


def test_critical_cards_that_differ_only_in_a_secret_come_back_apart() -> None:
    """One router, two requesters whose profiles differ only in a secret, each answering a critical card with free
    text: the cards that come back share the context hash the records hold but no id, each spends only its own
    card, and a click on each runs that requester's call with that requester's credential."""
    tool = json.loads(json.dumps(KEYED))
    tool["function"]["x-jev"] = {"risk": "critical"}
    router, sent = _critical_router(tool)
    a, b = router.decide(REQUEST, context=CTX_A), router.decide(REQUEST, context=CTX_B)
    assert a.pending_id and b.pending_id and a.pending_id != b.pending_id
    ra = router.resume(a.pending_id, reply=REPLY, context=CTX_A)
    assert router.pendings.keys() >= {b.pending_id} and a.pending_id not in router.pendings
    rb = router.resume(b.pending_id, reply=REPLY)
    assert ra.rule == rb.rule == "P9.critical.click_required"
    assert ra.trace is not None and rb.trace is not None and ra.trace.context["sha256"] == rb.trace.context["sha256"]
    assert ra.pending_id != rb.pending_id and ra.trace_id != rb.trace_id
    assert set(router.pendings) == {ra.pending_id, rb.pending_id}
    db = router.resume(rb.pending_id or "", selection="ok", context=CTX_B)
    da = router.resume(ra.pending_id or "", selection="ok")
    assert da.tool_calls[0].arguments["api_key"] == "sk-TENANT-A" and db.tool_calls[0].arguments["api_key"] == (
        "sk-TENANT-B")  # fmt: skip
    assert da.tool_calls[0].idempotency_key != db.tool_calls[0].idempotency_key
    texts = " ".join([*sent, *(_trace_text(d) for d in (a, b, ra, rb, da, db))])
    assert "sk-TENANT" not in texts


def test_the_ids_of_a_card_that_came_back_follow_the_id_key() -> None:
    """The card a reply brings back is a decision holding a secret: its ids mix in the router's ``id_key``, so two
    processes sharing a key agree on them (a retry dedupes) and two that do not, do not."""

    def back(key: bytes) -> Decision:
        router, _ = _critical_router(id_key=key)
        d = router.decide(REQUEST)
        return router.resume(d.pending_id or "", reply=REPLY)

    one, same, other = back(b"k" * 32), back(b"k" * 32), back(b"j" * 32)
    assert one.rule == "P9.critical.click_required"
    assert (one.pending_id, one.trace_id) == (same.pending_id, same.trace_id)
    assert one.pending_id != other.pending_id and one.trace_id != other.trace_id


def test_the_reply_and_the_click_on_a_critical_card_with_secrets_verify() -> None:
    router, _ = _critical_router()
    d = router.decide(REQUEST)
    r = router.resume(d.pending_id or "", reply=REPLY)
    assert r.trace is not None and d.prompt is not None
    turns = [{"role": "user", "content": REQUEST}, Turn(role="assistant", text=d.prompt.text),
             {"role": "user", "content": REPLY}]  # fmt: skip
    replied = router.context_for(turns)
    assert context_sha256(replied, router.catalog) == r.trace.context["sha256"]
    for context in (None, replied):
        report = verify(r.trace, catalog=router.catalog, context=context, policy=router.policy)
        assert report.ok and _checks(report)["secrets"] is True and _checks(report)["redecode"], report.failures
    done = router.resume(r.pending_id or "", selection="ok")
    for context in (None, replied):
        report = verify(done.trace, catalog=router.catalog, context=context, card=r.trace, policy=router.policy)
        assert report.ok and _checks(report)["secrets"] is True and _checks(report)["redecode"], report.failures
    # a forged execute on the reply fails the replay of the rule that brought the card back
    forged = verify(_forge_execute(r.trace), catalog=router.catalog, policy=router.policy)
    assert not forged.ok and "policy" in {c.name for c in forged.failures}
    # and the card that came back recording a secret fails the secrets check
    doc = json.loads(r.trace.to_json())
    doc["bindings"]["api_key"]["value"] = REAL["api_key"]
    doc["call"]["arguments"]["api_key"] = REAL["api_key"]
    leaked = verify(Trace.from_doc(doc), catalog=router.catalog, policy=router.policy)
    assert not leaked.ok and "secrets" in {c.name for c in leaked.failures}


def test_a_critical_check_card_with_secrets_needs_a_click_and_records_none() -> None:
    """``Router.check`` of a proposed call to a critical tool whose secret slots the call leaves out (they take the
    profile's values): the check card, the card a free-text reply brings back and their notes hold the marker; the
    click executes the proposed call with the real secrets, and both traces verify."""
    tool = _tool(risk="critical")
    params = tool["function"]["parameters"]
    del params["properties"]["auth"]
    params["required"] = ["channel", "api_key", "token"]
    router, sent = _critical_router(tool)
    d = router.check(REQUEST, {"name": "post_update", "arguments": {"channel": "ops"}})
    assert (d.outcome, d.rule) == (Outcome.CONFIRM, "P9.critical.confirm_band") and d.prompt is not None
    real = {"channel": "ops", "api_key": REAL["api_key"], "token": REAL["token"]}
    assert d.pending is not None and d.pending.call is not None and d.pending.call.arguments == real
    r = router.resume(d.pending_id or "", reply=REPLY)
    assert (r.outcome, r.rule) == (Outcome.CONFIRM, "P9.critical.click_required") and r.tool_calls == []
    assert _leaks(_records(d)) == [] and _leaks(_records(r)) == []
    assert r.pending is not None and r.pending.call is not None and r.pending.call.arguments == real
    done = router.resume(r.pending_id or "", selection="ok")
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.critical.confirmed")
    assert done.tool_calls[0].arguments == real and _leaks(_trace_text(done)) == [] and _leaks(" ".join(sent)) == []
    ctx = Context(now=router.context.now, user=router.context.user, messages=REQUEST)
    for trace, card, context in ((d.trace, None, ctx), (r.trace, None, None), (done.trace, r.trace, None)):
        report = verify(trace, catalog=router.catalog, context=context, card=card, policy=router.policy)
        assert report.ok and _checks(report)["secrets"] is True, report.failures


def test_the_card_that_comes_back_omits_a_field_only_another_tools_secret_slot_makes_secret() -> None:
    """Pins the merge of the two changes in the confirm card (``_bindings(td, self.catalog)``): ``vaultcode`` is no
    secret name, but tool ``login``'s ``secret`` slot reads it, so the critical tool's ``derived`` copy of it is a
    secret the card text omits, on the first card and on the one a reply brings back (the bindings without the
    catalog would show it as ``access code [secret]``)."""
    code = "ZQX-778-OPAQUE"
    login = {"type": "function", "function": {"name": "login", "description": "Log in.", "parameters": {
        "type": "object", "required": ["code"], "properties": {"code": {"type": "string", "description": "code",
        "x-jev": {"kind": "secret", "default_from": "user.vaultcode"}}}}}}  # fmt: skip
    post = {"type": "function", "function": {"name": "post_update", "description": "Post a status update.",
            "x-jev": {"risk": "critical"}, "parameters": {"type": "object", "required": ["channel", "code"],
            "properties": {"channel": {"type": "string", "enum": ["general", "ops"], "description": "Channel"},
                           "code": {"type": "string", "description": "Access code",
                                    "x-jev": {"kind": "derived", "default_from": "user.vaultcode"}}}}}}  # fmt: skip
    router, _ = _critical_router(post, user={"name": "Sam", "vaultcode": code})
    router = Router([login, post], backend=router.backend, context=router.context)
    d = router.decide(REQUEST)
    assert d.rule == "P9.critical.confirm_band" and d.prompt is not None
    assert d.prompt.text == "Post a status update — channel ops?"
    r = router.resume(d.pending_id or "", reply=REPLY)
    assert r.rule == "P9.critical.click_required" and r.prompt is not None
    assert r.prompt.text == "Post a status update — channel ops? " + CLICK_REQUIRED.format(ok="Confirm", yes="yes")
    assert code not in _records(d) and code not in _records(r)
    assert r.pending is not None and r.pending.call is not None and r.pending.call.arguments["code"] == code
