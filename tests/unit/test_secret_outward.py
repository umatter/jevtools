"""Profile secrets are hidden in every outward-bound text, consistently (DECISIONS "§3.5.1 / §14 secrets in every
outward text").

Every whole-token occurrence of a profile secret (at least ``MIN_SECRET_TEXT`` characters, not written by the catalog
itself) is the marker in everything that leaves the host: the Jev requests (state, history, observation previews,
progress lines, questions and labels), the stored Ballots and rounds, the trace, ``Decision.slots``, cards and menus,
``x_jev``, feedback rows, the Escalator, the text LLM, the Filler, ``fallback_llm`` and the context hash. No clear
copy stays beside a marker, so no reader learns which honest value is the secret. The real value stays host side: a
non-secret slot whose value holds a secret is bound with it, a read runs, and a write, external or critical call is
shown on a card first (cap ``secret_value``). Scripted answers are illustrative [I]: they drive the branches.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

import pytest

from jevtools.backends.scripted import ScriptedBackend
from jevtools.canonical import canonical_str
from jevtools.context import Context
from jevtools.decision import Decision
from jevtools.feedback import FeedbackRecord
from jevtools.kinds.base import context_sha256, secret_key, secret_named
from jevtools.policy import Outcome
from jevtools.redact import MIN_SECRET_TEXT, SECRET_MARKER, Redactor, profile_secrets
from jevtools.router import Router
from jevtools.spec.catalog import Catalog
from jevtools.trace import Trace, verify
from jevtools.wire import DecisionRequest

NOW = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
PIN = "7351"
CVV = "737"
SSN = "123-45-6789"
CARD = "4111111111111111"


def _tool(name: str, slot: str, description: str, risk: str, **schema: Any) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "x-jev": {"risk": risk},
            "parameters": {"type": "object", "required": [slot], "properties": {
                slot: {"type": "string", "description": schema.pop("slot_description", slot), **schema}}}}}  # fmt: skip


FIND = _tool("find_invoice", "invoice", "Look up an invoice.", "read", slot_description="Invoice number")
CLOSE = _tool("close_ticket", "ticket", "Close a support ticket.", "write", slot_description="Ticket number")
NOTE = _tool("post_note", "text", "Post a note to the team channel.", "external", slot_description="Note text")


def _router(tool: dict[str, Any], script: Any, user: dict[str, Any], **kw: Any) -> tuple[Router, list[str]]:
    sent: list[str] = []

    def record(req: DecisionRequest) -> Any:
        sent.append(canonical_str(req.to_wire()))
        return script(req) if callable(script) else script

    ctx = Context(now=NOW, user=user, secret_fields=kw.pop("secret_fields", ()))
    return Router([tool], backend=ScriptedBackend(record), context=ctx, **kw), sent


def _clear(text: str, *secrets: str) -> list[str]:
    """The secrets ``text`` holds as a whole token (as the scrub reads them: not inside a longer word or number)."""
    return [s for s in secrets if re.search(rf"(?<![0-9A-Za-z]){re.escape(s)}(?![0-9A-Za-z])", text)]


def _records(d: Decision) -> str:
    """Every record of a decision but the executable call."""
    doc = d.to_doc(redacted=True)
    texts = [canonical_str(d.trace.to_doc()), canonical_str(doc), canonical_str(d.to_openai_message()["x_jev"]),
             str(d.to_openai_message().get("content") or "")]  # fmt: skip
    record = FeedbackRecord.of(d, "accepted")
    if record is not None:
        texts.append(record.model_dump_json())
    return "\n".join(texts)


# --------------------------------------------------------------------------------------------------------------------
# Detection: names at any depth, more secret words, host declarations
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["ssn", "social_security_number", "socialSecurityNumber", "card_number",
                                  "cardNumber", "pan", "security_code", "cvv2", "totp_seed", "seed_phrase",
                                  "recovery_codes", "stripe_api_key", "bank_pin"])  # fmt: skip
def test_secret_words_include_card_and_identity_numbers(name: str) -> None:
    assert secret_named(name)


@pytest.mark.parametrize("name", ["iban", "account_number", "name", "email", "home_city", "japan", "panel"])
def test_identifiers_others_pay_into_are_not_secret_words(name: str) -> None:
    assert not secret_named(name)


def test_a_secret_pair_split_between_a_key_and_its_parent_names_a_secret() -> None:
    assert secret_key("number", "card") and secret_key("number", "credit_card") and secret_key("pin", "bank")
    assert not secret_key("number", "phone") and not secret_key("region", "vault")


def test_metadata_about_a_secret_is_withheld_but_its_value_is_no_secret_text() -> None:
    """``otp_channel: email`` or ``password_changed: <date>`` stays out of Jev's state (a secret word in the name),
    but its value is not hidden in every text: the word ``email`` or a date would vanish from every turn."""
    assert secret_named("otp_channel") and secret_named("password_changed")
    assert not secret_key("otp_channel") and not secret_key("password_changed") and not secret_key("token_expiry")
    assert secret_key("pin_code") and secret_key("accessToken") and secret_key("stripe_api_key")
    profile = {"otp_channel": "email", "password_changed": "2026-01-15", "token_expiry": "2027-01-01", "pin": PIN}
    assert profile_secrets(profile, None) == frozenset({PIN})


PROFILE: dict[str, Any] = {
    "name": "Sam",
    "bank": {"name": "UBS", "pin": PIN},
    "billing": {"card": {"number": CARD, "cvv": CVV, "holder": "Sam Meier"}},
    "ssn": SSN,
    "credentials": {"username": "sam.m", "password": "pw-xyz-42"},
    "wifi": "orchard-lantern-9",
    "office": {"door": "D-4471", "floor": "3"},
}


def test_profile_secrets_are_found_at_any_depth_by_name_and_by_declaration() -> None:
    found = profile_secrets(PROFILE, None, declared=("wifi", "office.door"))
    assert {PIN, CARD, CVV, SSN, "pw-xyz-42", "orchard-lantern-9", "D-4471"} <= found
    assert not {"Sam", "UBS", "Sam Meier", "sam.m", "3"} & found


def test_the_jev_state_carries_no_nested_or_declared_secret() -> None:
    router, sent = _router(FIND, {"tool": {"find_invoice": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01},
                                  "find_invoice.invoice": {"INV-1": 0.97}}, PROFILE,
                           secret_fields=("wifi", "office.door"))  # fmt: skip
    d = router.decide("Look up invoice INV-1")
    state = json.loads(sent[0])["state"]
    assert _clear(" ".join(sent), PIN, CARD, CVV, SSN, "pw-xyz-42", "orchard-lantern-9", "D-4471") == []
    assert "wifi" not in state["user"] and "ssn" not in state["user"]
    assert state["user"]["bank"] == {"name": "UBS", "pin": SECRET_MARKER}
    assert state["user"]["office"] == {"door": SECRET_MARKER, "floor": "3"}
    assert verify(d.trace, catalog=router.catalog, context=router.context_for("Look up invoice INV-1")).ok


def test_a_declared_field_is_part_of_the_context_document_only_when_set() -> None:
    assert "secret_fields" not in Context(now=NOW).to_doc()
    assert Context(now=NOW, secret_fields=("wifi",)).to_doc()["secret_fields"] == ["wifi"]


# --------------------------------------------------------------------------------------------------------------------
# One outward view: no clear copy beside a marker
# --------------------------------------------------------------------------------------------------------------------


def _history(calls: list[tuple[str, dict[str, Any]]], first: str, last: str, result: str) -> list[dict[str, Any]]:
    sent = [{"id": f"c{i}", "type": "function", "function": {"name": tool, "arguments": json.dumps(arguments)}}
            for i, (tool, arguments) in enumerate(calls)]  # fmt: skip
    results = [{"role": "tool", "tool_call_id": f"c{i}", "content": result} for i in range(len(calls))]
    return [
        {"role": "user", "content": first},
        {"role": "assistant", "content": None, "tool_calls": sent},
        *results,
        {"role": "assistant", "content": f"Invoice {PIN} is open."},
        {"role": "user", "content": last},
    ]


FIND_SCRIPT = {"tool": {"find_invoice": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01},
               "find_invoice.invoice": {"4410": 0.97}}  # fmt: skip


def test_a_weak_secret_is_the_marker_everywhere_it_stands_never_singled_out() -> None:
    """The fifth review's oracle: of three invoices the user listed, a progress line hid the one equal to the PIN
    while the request kept it in clear. Now every occurrence is the marker, in the request, the history, the tool
    results, the progress lines and the trace alike, so none tells which honest value it was."""
    history = _history([("find_invoice", {"invoice": n}) for n in ("1180", PIN, "9024")],
                       f"Look up invoices 1180, {PIN} and 9024", "Thanks. Now look up 4410",
                       json.dumps({"status": "open", "ref": PIN}))  # fmt: skip
    router, sent = _router(FIND, FIND_SCRIPT, {"name": "Sam", "card_pin": PIN})
    d = router.decide(history)
    assert d.outcome is Outcome.EXECUTE and d.tool_calls[0].arguments == {"invoice": "4410"}
    state = json.loads(sent[0])["state"]
    assert state["history"][0]["text"] == f"Look up invoices 1180, {SECRET_MARKER} and 9024"
    assert [line.split("→")[0].strip() for line in state["progress"]] == [
        f'Step {i}: find_invoice(invoice="{n}")' for i, n in enumerate(("1180", SECRET_MARKER, "9024"), start=1)
    ]
    assert all(_clear(o["preview"], PIN) == [] for o in state["observations"])
    assert _clear(" ".join(sent), PIN) == [] and _clear(_records(d), PIN) == []
    context = router.context_for(history)
    assert verify(d.trace, catalog=router.catalog, context=context).ok
    assert verify(d.trace, catalog=router.catalog).ok


def test_the_context_hash_cannot_tell_two_typed_pins_apart() -> None:
    catalog = Catalog.from_openai([FIND])
    one = Context(now=NOW, user={"card_pin": PIN}, messages=f"my card pin is {PIN}, look up invoice 4410")
    two = Context(now=NOW, user={"card_pin": "9024"}, messages="my card pin is 9024, look up invoice 4410")
    assert context_sha256(one, catalog) == context_sha256(two, catalog)


def test_the_escalator_the_text_llm_and_the_filler_get_the_outward_view() -> None:
    from jevtools.backends.errors import BackendError
    from jevtools.router import _messages

    seen: list[str] = []

    class Escalator:
        def escalate(self, messages: Any, tools: Any, decision: Any) -> str:
            seen.append(canonical_str(list(messages)))
            return "I could not do that."

        async def aescalate(self, messages: Any, tools: Any, decision: Any) -> str:
            return self.escalate(messages, tools, decision)

    def down(req: DecisionRequest) -> Any:
        raise BackendError("upstream down")

    history = _history([("find_invoice", {"invoice": PIN})], f"my pin is {PIN}; find invoice {PIN}", "and 4410?",
                       json.dumps({"status": "open", "ref": PIN}))  # fmt: skip
    router, _ = _router(FIND, down, {"name": "Sam", "card_pin": PIN}, escalator=Escalator())
    d = router.decide(history)
    assert d.content == "I could not do that." and len(seen) == 1
    ctx = router.context_for(history)
    texts = [seen[0], canonical_str(_messages(ctx, router.catalog))]
    assert all(_clear(t, PIN) == [] and SECRET_MARKER in t for t in texts), texts


def test_the_fallback_llm_gets_the_outward_view() -> None:
    from jevtools.serve.fallback import fallback_payload

    history = _history([("find_invoice", {"invoice": PIN})], f"my pin is {PIN}", "and 4410?", f"ref {PIN} open")
    catalog = Catalog.from_openai([FIND])
    redactor = Redactor.of(list(catalog), {"card_pin": PIN})
    body = fallback_payload({"messages": history}, model="m", tools=[], max_tokens=10, options={},
                            redact=redactor.arguments, scrub=redactor.scrub)  # fmt: skip
    text = canonical_str(body["messages"])
    assert _clear(text, PIN) == [] and SECRET_MARKER in text


def test_a_secret_shorter_than_the_minimum_is_not_looked_for_and_a_cvv_is() -> None:
    assert MIN_SECRET_TEXT == 3
    redactor = Redactor.of(None, {"pin": "12", "card_cvv": CVV})
    assert redactor.scrub(f"page 12, code {CVV}, 7370") == f"page 12, code {SECRET_MARKER}, 7370"


def test_a_secret_the_catalog_itself_writes_is_not_hidden_anywhere() -> None:
    """Hiding a value the catalog shows (an enum member, a word of a description) would name it among the catalog's
    public values: such a secret is left alone everywhere, so no marker stands beside its clear copies."""
    report = _tool("tax_report", "year", "Show the tax summary for a year.", "read", enum=["2024", "2025", "2026"])
    redactor = Redactor.of(Catalog.from_openai([report]), {"card_pin": "2025", "bank_pin": PIN})
    assert redactor.secrets == frozenset({PIN})
    assert redactor.scrub("the 2025 report, pin 7351") == f"the 2025 report, pin {SECRET_MARKER}"


def test_digits_inside_a_date_a_time_or_a_grouped_number_are_no_whole_token() -> None:
    redactor = Redactor.of(None, {"card_pin": "2026"})
    text = "on 2026-03-01 at 20:26, 12,2026 or 1.2026, and 2026 alone"
    assert redactor.scrub(text) == f"on 2026-03-01 at 20:26, 12,2026 or 1.2026, and {SECRET_MARKER} alone"


# --------------------------------------------------------------------------------------------------------------------
# Fail closed: a non-secret slot holding a secret never executes a write unseen; reads still run
# --------------------------------------------------------------------------------------------------------------------

CLOSE_SCRIPT = {"tool": {"close_ticket": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "close_ticket.authorized": 0.97,
                "close_ticket.ticket": {SECRET_MARKER: 0.97}}  # fmt: skip


def test_a_write_whose_slot_holds_a_secret_is_shown_on_a_card_and_the_click_runs_the_real_value() -> None:
    request = f"Close ticket {PIN} please"
    router, sent = _router(CLOSE, CLOSE_SCRIPT, {"name": "Sam", "card_pin": PIN})
    card = router.decide(request)
    assert card.outcome is Outcome.CONFIRM and "secret_value" in (card.trace.outcome.get("caps") or [])
    assert card.prompt is not None and card.pending is not None
    assert _clear(card.prompt.text, PIN) == [] and "secret" in card.prompt.text
    assert _clear(" ".join(sent), PIN) == [] and _clear(_records(card), PIN) == []
    assert card.slots["ticket"].value == SECRET_MARKER
    assert _clear(repr(card), PIN) == [] and _clear(repr(card.pending), PIN) == []
    done = router.resume(card.pending, selection="ok")
    assert done.outcome is Outcome.EXECUTE and done.tool_calls[0].arguments == {"ticket": PIN}
    assert _clear(_records(done), PIN) == []
    for context in (router.context_for(request), None):
        assert verify(card.trace, catalog=router.catalog, context=context).ok
    assert verify(done.trace, catalog=router.catalog, card=card.trace).ok


def test_a_read_whose_slot_holds_a_secret_runs_with_the_real_value() -> None:
    request = f"Look up invoice {PIN}"
    script = {**FIND_SCRIPT, "find_invoice.invoice": {SECRET_MARKER: 0.97}}
    router, sent = _router(FIND, script, {"name": "Sam", "card_pin": PIN})
    d = router.decide(request)
    assert d.outcome is Outcome.EXECUTE and d.tool_calls[0].arguments == {"invoice": PIN}
    assert _clear(" ".join(sent), PIN) == [] and _clear(_records(d), PIN) == []
    assert d.trace.call is not None and d.trace.call["arguments"] == {"invoice": SECRET_MARKER}
    for context in (router.context_for(request), None):
        report = verify(d.trace, catalog=router.catalog, context=context)
        assert report.ok, report.failures


def _forged(trace: Trace, edit: Any) -> Trace:
    doc = json.loads(trace.to_json())
    edit(doc)
    return Trace.from_doc(doc)


def test_verify_fails_an_execute_of_a_write_whose_secret_value_was_not_shown() -> None:
    """Without the context ``jt.verify`` cannot read the value behind the marker, but it sees it: a write that
    executes a non-secret slot holding the marker must carry the ``secret_value`` flag its replay is capped by."""
    router, _ = _router(CLOSE, CLOSE_SCRIPT, {"name": "Sam", "card_pin": PIN})
    card = router.decide(f"Close ticket {PIN} please")

    def unflag(doc: dict[str, Any]) -> None:
        doc["policy_input"]["flags"] = [f for f in doc["policy_input"]["flags"] if f != "secret_value"]
        doc["outcome"] = {"value": "execute", "rule": "P9.write.execute", "bottleneck": None, "shape": None}

    report = verify(_forged(card.trace, unflag), catalog=router.catalog)
    assert not report.ok and "decision" in {c.name for c in report.failures}, report.checks


@pytest.mark.parametrize("where", ["round request", "binding label", "note"])
def test_verify_with_the_context_finds_any_clear_copy_of_a_weak_secret(where: str) -> None:
    router, _ = _router(FIND, FIND_SCRIPT, {"name": "Sam", "card_pin": PIN})
    request = "Look up invoice 4410"
    d = router.decide(request)
    context = router.context_for(request)
    assert verify(d.trace, catalog=router.catalog, context=context).ok
    edits = {
        "round request": lambda doc: doc["rounds"][0]["calls"][0]["request"]["state"].update(request=f"pin {PIN}"),
        "binding label": lambda doc: doc["bindings"]["invoice"].update(label=PIN),
        "note": lambda doc: doc["notes"].append(f"pin {PIN}"),
    }
    report = verify(_forged(d.trace, edits[where]), catalog=router.catalog, context=context)
    assert "secrets" in {c.name for c in report.failures}, report.checks


# --------------------------------------------------------------------------------------------------------------------
# Router.check refuses any copy of a profile secret the user did not type
# --------------------------------------------------------------------------------------------------------------------


def test_check_refuses_a_weak_copy_of_a_profile_secret_unless_the_user_typed_it() -> None:
    from jevtools.router import RULE_CHECK_SECRET

    router, _ = _router(NOTE, {"post_note.authorized": 0.97}, {"name": "Sam", "card_pin": PIN})
    d = router.check(
        "Post a note that the deploy is done", {"name": "post_note", "arguments": {"text": f"deploy done, pin {PIN}"}}
    )
    assert (d.outcome, d.rule, d.tool_calls) == (Outcome.REFUSE, RULE_CHECK_SECRET, [])
    assert _clear(_records(d), PIN) == []
    typed = router.check(
        f"Post a note that the door code is {PIN}", {"name": "post_note", "arguments": {"text": f"door code {PIN}"}}
    )
    assert typed.rule != RULE_CHECK_SECRET and typed.outcome is not Outcome.EXECUTE
    assert _clear(_records(typed), PIN) == []
