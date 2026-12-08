"""Profile secrets are hidden in every outward-bound text, consistently (DECISIONS "§3.5.1 / §14 secrets in every
outward text").

Every whole-token occurrence of a profile secret (at least ``MIN_SECRET_TEXT`` characters, not written by the catalog
itself) is the marker in everything that leaves the host or is recorded: the Jev requests (state, history,
observation previews, progress lines, questions and labels), the stored Ballots and rounds, the trace,
``Decision.slots``, the redacted native document, feedback rows, the Escalator, the text LLM, the Filler,
``fallback_llm`` and the context hash. No clear copy stays beside a marker, so no reader of those learns which honest
value is the secret.

The requester is another reader, one who may have written the value (DECISIONS "§3.5.1 / §14 the requester sees no
hidden value"): what it sees (the outcome and rule, cards and menus, ``x_jev``, an LLM's reply) never depends on
whether a value it wrote equals a guessable secret. Only a secret beyond guessing (an API key) may move an outcome:
``Router.check`` refuses a copy of one (``C5.check.secret``) and a write carrying one is shown on a card first (cap
``secret_value``). Scripted answers are illustrative [I]: they drive the branches.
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
from tests.support import record_texts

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
    """Every record of a decision: the trace, the redacted native document (what adapters embed in message
    metadata), the feedback row and ``repr``. What the requester sees (the card, ``x_jev``) is :func:`_seen`'s."""
    doc = d.to_doc(redacted=True)
    texts = [canonical_str(d.trace.to_doc()), canonical_str(doc), repr(d), *record_texts(d).values()]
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
# The requester sees no hidden value: no outcome, card, menu or reply depends on a guessable secret
# --------------------------------------------------------------------------------------------------------------------

CLOSE_SCRIPT = {"tool": {"close_ticket": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "close_ticket.authorized": 0.97,
                "close_ticket.ticket": {SECRET_MARKER: 0.97}}  # fmt: skip
API_KEY = "sk-live-Q8vR2mXp7LtZ"


def _seen(d: Decision) -> dict[str, Any]:
    """What the requester sees of a decision, ids aside: the outcome and rule, the card or menu (text, options), the
    message text, ``x_jev`` and the executable calls."""
    message = d.to_openai_message()
    x_jev = {k: v for k, v in message["x_jev"].items() if k not in ("trace_id", "pending_id", "idempotency_key")}
    return {"outcome": d.outcome, "rule": d.rule, "prompt": d.prompt.model_dump() if d.prompt else None,
            "content": message.get("content"), "x_jev": x_jev,
            "calls": [(c.name, c.arguments) for c in d.tool_calls]}  # fmt: skip


def test_a_write_whose_slot_holds_a_guessable_secret_runs_as_if_nothing_were_hidden() -> None:
    """Review of the outward view: a card raised only because a value equals the profile's PIN told whoever wrote the
    value that it is the PIN (``Close ticket 7351`` came back as a card that named a hidden value, ``Close ticket
    1234`` executed). The decision is now the same for both: Jev and every record see the marker, the requester sees
    the outcome it would have had, and the executable call carries the real value."""
    seen = {}
    for number in (PIN, "1234"):
        router, sent = _router(CLOSE, {**CLOSE_SCRIPT, "close_ticket.ticket": {SECRET_MARKER: 0.97, number: 0.97}},
                               {"name": "Sam", "card_pin": PIN})  # fmt: skip
        request = f"Close ticket {number} please"
        d = router.decide(request)
        assert d.outcome is Outcome.EXECUTE and d.tool_calls[0].arguments == {"ticket": number}
        assert _clear(" ".join(sent), PIN) == [] and _clear(_records(d), PIN) == []
        assert ("hidden_value" in d.trace.policy_input["flags"]) is (number == PIN)
        assert "secret_value" not in (d.trace.outcome.get("caps") or [])
        for context in (router.context_for(request), None):
            report = verify(d.trace, catalog=router.catalog, context=context)
            assert report.ok, report.failures
        seen[number] = _seen(d)
    assert seen[PIN]["outcome"] == seen["1234"]["outcome"] and seen[PIN]["rule"] == seen["1234"]["rule"]


def test_a_write_whose_slot_holds_an_unguessable_secret_is_shown_on_a_card_and_the_click_runs_it() -> None:
    """A secret beyond guessing (an API key) may move an outcome: nobody finds it by trying values. A write that
    would send one outside a secret slot is shown on a card first, which shows it as the marker and says so."""
    script = {**CLOSE_SCRIPT, "close_ticket.ticket": {SECRET_MARKER: 0.97}}
    router, sent = _router(CLOSE, script, {"name": "Sam", "stripe_api_key": API_KEY})
    request = f"Close ticket {API_KEY} please"
    card = router.decide(request)
    assert card.outcome is Outcome.CONFIRM and "secret_value" in (card.trace.outcome.get("caps") or [])
    assert card.prompt is not None and _clear(card.prompt.text, API_KEY) == [] and SECRET_MARKER in card.prompt.text
    assert _clear(" ".join(sent), API_KEY) == [] and _clear(_records(card), API_KEY) == []
    assert _clear(canonical_str(_seen(card)), API_KEY) == []
    done = router.resume(card.pending, selection="ok")
    assert done.outcome is Outcome.EXECUTE and done.tool_calls[0].arguments == {"ticket": API_KEY}
    for context in (router.context_for(request), None):
        assert verify(card.trace, catalog=router.catalog, context=context).ok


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


def test_a_menu_shows_the_requester_its_own_values_never_the_marker() -> None:
    """Review: a proxy client sent ``Close ticket 1180 or 7351 or 9024 or 4410`` and the menu came back with
    ``‹secret›`` among its own numbers, naming the operator's PIN in one request. The menu, its options in
    ``x_jev`` and the actions show and bind the real values; Jev and the records still see the marker."""
    from jevtools.adapters.openai import complete

    guesses = ["1180", PIN, "9024", "4410"]
    script = {**CLOSE_SCRIPT, "close_ticket.ticket": {g: 0.25 for g in guesses} | {SECRET_MARKER: 0.25}}
    router, sent = _router(CLOSE, script, {"name": "Sam", "card_pin": PIN})
    doc = complete([{"role": "user", "content": "Close ticket " + " or ".join(guesses)}], router=router, tools=[CLOSE])
    message = doc["choices"][0]["message"]
    texts = [o["text"] for o in message["x_jev"]["options"]]
    assert PIN in texts and SECRET_MARKER not in canonical_str(message), message
    assert _clear(" ".join(sent), PIN) == []


def test_a_secret_at_a_mention_offset_is_not_hidden_in_the_span() -> None:
    """Review: the scrub replaced every number equal to a secret, a mention's span too, so ``["‹secret›", 291]``
    gave the CVV as ``291 - len("4410")``. Spans, steps, usage and other structure stay as they are."""
    message = "Hello there. " * 80
    message = message[: int(CVV) - len("Look up invoice ")] + "Look up invoice 4410"
    assert message.index("4410") == int(CVV)
    router, _ = _router(FIND, FIND_SCRIPT, {"name": "Sam", "card_cvv": CVV})
    d = router.decide(message)
    span = d.trace.bindings["invoice"]["prov"]["mention"]["span"]
    assert span == [int(CVV), int(CVV) + 4]
    for context in (router.context_for(message), None):
        report = verify(d.trace, catalog=router.catalog, context=context)
        assert report.ok, report.failures


def test_verify_with_the_context_reads_no_secret_into_usage_or_latency() -> None:
    """Review: ``usage.input_tokens`` or ``latency_ms`` equal to a three-digit CVV failed an honest trace. The scan
    skips the numbers of the trace's structure, as the router does, and still finds one anywhere else."""
    router, _ = _router(FIND, FIND_SCRIPT, {"name": "Sam", "card_cvv": CVV})
    request = "Look up invoice 4410"
    d = router.decide(request)
    context = router.context_for(request)

    def structure(doc: dict[str, Any]) -> None:
        call = doc["rounds"][0]["calls"][0]
        call["latency_ms"] = int(CVV)
        (call.get("usage") or call.setdefault("usage", {}))["input_tokens"] = int(CVV)

    report = verify(_forged_doc(d.trace, structure), catalog=router.catalog, context=context)
    assert "secrets" not in {c.name for c in report.failures}, report.failures
    report = verify(_forged_doc(d.trace, lambda doc: doc["bindings"]["invoice"].update(value=int(CVV))),
                    catalog=router.catalog, context=context)  # fmt: skip
    assert "secrets" in {c.name for c in report.failures}


def test_an_observation_step_equal_to_a_secret_is_left_alone() -> None:
    """Review: an ``Observation(step=737)`` beside a CVV ``737`` became ``step="‹secret›"`` and failed validation,
    so ``decide`` raised."""
    from jevtools.context import Observation

    obs = [Observation(step=int(CVV), tool="find_invoice", content={"status": "open", "ref": CVV},
                       arguments={"invoice": "1180"})]  # fmt: skip
    ctx = Context(now=NOW, user={"name": "Sam", "card_cvv": CVV}, observations=obs)
    sent: list[str] = []

    def record(req: DecisionRequest) -> Any:
        sent.append(canonical_str(req.to_wire()))
        return FIND_SCRIPT

    router = Router([FIND], backend=ScriptedBackend(record), context=ctx)
    d = router.decide("Look up invoice 4410")
    assert d.outcome is Outcome.EXECUTE
    observation = json.loads(sent[0])["state"]["observations"][0]
    assert observation["step"] == int(CVV)
    assert _clear(canonical_str({k: v for k, v in observation.items() if k != "step"}), CVV) == []


def test_a_text_at_its_limit_that_holds_a_secret_still_passes_preflight() -> None:
    """Review: the marker is longer than a PIN, so a 4,000-character note ending with the PIN went past
    ``accept_max`` after the scrub and ``Router.check`` raised ``BallotError``. The scrubbed text is cut back."""
    for with_pin in (True, False):
        body = ("x" * (4000 - 5)) + (f" {PIN}" if with_pin else " 1234")
        router, sent = _router(NOTE, {"post_note.authorized": 0.97}, {"name": "Sam", "card_pin": PIN})
        d = router.check(f"Post a note: {body}", {"name": "post_note", "arguments": {"text": body}}, verify=True)
        assert d.outcome is Outcome.CONFIRM, d.rule
        assert _clear(" ".join(sent), PIN) == []


def test_the_escalator_drafts_the_value_it_saw_as_the_marker() -> None:
    """Review: the Escalator read ``weather in ‹secret›, Illinois`` and drafted ``‹secret›, IL``; the call executed
    with the literal marker. A drafted value gets back the one hidden value the conversation holds; with two, the
    marker could stand for either and the draft is left out, never bound as the literal marker."""
    weather = {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get the current weather for a place.",
            "x-jev": {"risk": "read"},
            "parameters": {
                "type": "object",
                "required": ["location"],
                "properties": {
                    "location": {"type": "string", "description": "The city and state, such as 'San Francisco, CA'."}
                },
            },
        },
    }

    class Escalator:
        def escalate(self, messages: Any, tools: Any, decision: Any) -> dict[str, Any]:
            assert "Springfield" not in canonical_str(list(messages))
            return {"name": "get_weather", "arguments": {"location": f"{SECRET_MARKER}, IL"}}

        async def aescalate(self, messages: Any, tools: Any, decision: Any) -> dict[str, Any]:
            return self.escalate(messages, tools, decision)

    def script(req: DecisionRequest) -> Any:
        if "tool" in req.questions:
            return {"tool": "get_weather", "get_weather.location": "NONE_OF_THESE"}
        wire = req.questions["get_weather.location"].to_wire()
        labels = [o if isinstance(o, str) else o.get("label") for o in wire.get("options") or []] or list(
            wire.get("criteria") or {}
        )
        return {"get_weather.location": next((label for label in labels if "IL" in label), "NOT_STATED")}

    for profile, request, executes in (
        ({"name": "Sam", "wifi_password": "Springfield"}, "What's the weather in Springfield, Illinois?", True),
        ({"name": "Sam", "wifi_password": "Springfield", "door_code": "Shelbyville"},
         "Weather in Springfield or Shelbyville, Illinois?", False),
    ):  # fmt: skip
        ctx = Context(now=NOW, user=profile)
        router = Router([weather], backend=ScriptedBackend(script), escalator=Escalator(), context=ctx)
        d = router.decide(request)
        arguments = [c.arguments for c in d.tool_calls]
        assert SECRET_MARKER not in canonical_str(arguments), arguments
        assert (arguments == [{"location": "Springfield, IL"}]) is executes, (d.outcome, d.rule, arguments)


def test_a_text_llm_reply_that_copied_the_marker_gets_the_value_back() -> None:
    """The text LLM reads the outward view; a reply that copied the marker would show the requester which value
    they wrote is the secret. It gets the value back."""
    from jevtools.router import TextLLM

    class Echo(TextLLM):
        def complete(self, messages: Any) -> str:
            assert _clear(canonical_str(list(messages)), PIN) == []
            return f"You said {SECRET_MARKER}."

        async def acomplete(self, messages: Any) -> str:
            return self.complete(messages)

    script = {"tool": {"find_invoice": 0.02, "NO_TOOL": 0.97, "UNSUPPORTED": 0.01}}
    router, _ = _router(FIND, script, {"name": "Sam", "card_pin": PIN}, text_llm=Echo())
    d = router.decide(f"repeat after me: {PIN}")
    assert d.content == f"You said {PIN}."
    assert _clear(_records(d), PIN) == []


def test_the_langchain_text_llm_reads_the_outward_view() -> None:
    """Review: ``JevChatModel.text_llm`` got the raw messages, the PIN in clear."""
    pytest.importorskip("langchain_core")
    from langchain_core.messages import AIMessage, HumanMessage

    from jevtools.adapters.langchain import JevChatModel

    seen: list[str] = []

    class FakeLLM:
        def invoke(self, messages: Any) -> Any:
            seen.append(" ".join(str(m.content) for m in messages))
            return AIMessage(content=f"noted: {SECRET_MARKER}")

    router, _ = _router(FIND, {"tool": {"find_invoice": 0.02, "NO_TOOL": 0.97, "UNSUPPORTED": 0.01}},
                        {"name": "Sam", "card_pin": PIN})  # fmt: skip
    model = JevChatModel(router=router, text_llm=FakeLLM())
    out = model.invoke([HumanMessage(content=f"my card pin is {PIN}, tell me a joke")])
    assert seen and _clear(seen[0], PIN) == [] and SECRET_MARKER in seen[0]
    assert out.content == f"noted: {PIN}"


def test_the_fallback_llm_answer_gets_the_value_back() -> None:
    from jevtools.serve.app import _restored_answer

    redactor = Redactor.of(None, {"card_pin": PIN})
    messages = [{"role": "user", "content": f"repeat {PIN}"}]
    answer = {"choices": [{"message": {"role": "assistant", "content": f"{SECRET_MARKER} it is"}}]}
    restored = _restored_answer(answer, redactor, messages, marked=False)
    assert restored["choices"][0]["message"]["content"] == f"{PIN} it is"
    kept = _restored_answer(answer, redactor, messages, marked=True)  # the marker could stand for another value
    assert kept["choices"][0]["message"]["content"] == f"{SECRET_MARKER} it is"


def _forged(trace: Trace, edit: Any) -> Trace:
    doc = json.loads(trace.to_json())
    edit(doc)
    return Trace.from_doc(doc)


def _forged_doc(trace: Trace, edit: Any) -> Trace:
    return _forged(trace, edit)


def test_verify_fails_a_marker_outside_the_secret_paths_without_the_hidden_value_flag() -> None:
    """Without the context ``jt.verify`` cannot read the value behind the marker, but it sees it: a non-secret slot
    holding the marker must carry the ``hidden_value`` flag the router sets."""
    router, _ = _router(CLOSE, CLOSE_SCRIPT, {"name": "Sam", "card_pin": PIN})
    d = router.decide(f"Close ticket {PIN} please")
    assert d.outcome is Outcome.EXECUTE

    def unflag(doc: dict[str, Any]) -> None:
        doc["policy_input"]["flags"] = [f for f in doc["policy_input"]["flags"] if f != "hidden_value"]

    report = verify(_forged(d.trace, unflag), catalog=router.catalog)
    assert not report.ok and {"decision", "secrets"} & {c.name for c in report.failures}, report.checks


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
# Router.check: a refusal only for a secret beyond guessing
# --------------------------------------------------------------------------------------------------------------------


def test_check_gives_a_guessable_copy_the_outcome_of_any_other_value() -> None:
    """Review: a proposer behind ``Guard`` posted ``deploy done 0000 0001 …`` in chunks; the chunk holding the PIN
    was refused (``C5.check.secret``), any other was allowed, and bisection found the PIN in 24 calls. A guessable
    secret's copy now gets the outcome any other value gets; the records still show it as the marker."""
    from jevtools.guard import Guard

    guard = Guard([NOTE], context=Context(now=NOW, user={"name": "Sam", "card_pin": PIN}))
    messages = [{"role": "user", "content": "Post a note to the team that the deploy is done"}]
    verdicts = []
    for start in (7000, 7300, 7350):
        text = "deploy done " + " ".join(f"{i:04d}" for i in range(start, start + 50))
        call = {
            "id": "c1",
            "type": "function",
            "function": {"name": "post_note", "arguments": json.dumps({"text": text})},
        }
        verdict = guard.check(messages, call)
        verdicts.append((verdict.allowed, verdict.decision.rule if verdict.decision else None))
        if verdict.decision is not None:
            assert _clear(_records(verdict.decision), PIN) == []
    assert len(set(verdicts)) == 1, verdicts


def test_check_refuses_an_unguessable_copy_of_a_profile_secret_unless_the_user_typed_it() -> None:
    from jevtools.router import RULE_CHECK_SECRET

    router, _ = _router(NOTE, {"post_note.authorized": 0.97}, {"name": "Sam", "stripe_api_key": API_KEY})
    d = router.check(
        "Post a note that the deploy is done", {"name": "post_note", "arguments": {"text": f"deploy done, {API_KEY}"}}
    )
    assert (d.outcome, d.rule, d.tool_calls) == (Outcome.REFUSE, RULE_CHECK_SECRET, [])
    assert _clear(_records(d), API_KEY) == []
    typed = router.check(f"Post a note that the key is {API_KEY}",
                         {"name": "post_note", "arguments": {"text": f"key {API_KEY}"}})  # fmt: skip
    assert typed.rule != RULE_CHECK_SECRET and typed.outcome is not Outcome.EXECUTE
    assert _clear(_records(typed), API_KEY) == []


def test_a_secret_in_the_catalog_text_still_counts_for_the_refusal() -> None:
    """Review: a secret the catalog writes is not hidden (it is public text), but it also escaped ``C5`` and the
    cap. The refusal and the cap read every profile secret beyond guessing, catalog texts included."""
    from jevtools.router import RULE_CHECK_SECRET

    status = _tool("lookup_status", "code", f"Look up a status code such as {API_KEY}.", "read")
    ctx = Context(now=NOW, user={"name": "Sam", "stripe_api_key": API_KEY})
    router = Router([NOTE, status], backend=ScriptedBackend({"post_note.authorized": 0.97}), context=ctx)
    assert Redactor.of(router.catalog, ctx).secrets == frozenset()
    d = router.check("Post a note", {"name": "post_note", "arguments": {"text": f"key {API_KEY}"}})
    assert d.rule == RULE_CHECK_SECRET


@pytest.mark.parametrize("text, expected", [
    (PIN, False), (CVV, False), (CARD, False), ("hunter2pw", False), ("orchard-lantern-9", True),
    (API_KEY, True), ("correcthorsebatterystaple", True), ("0123456789abcdef0123", True),
])  # fmt: skip
def test_only_a_long_secret_of_varied_characters_is_beyond_guessing(text: str, expected: bool) -> None:
    from jevtools.redact import unguessable

    assert unguessable(text) is expected


@pytest.mark.parametrize("name", ["passcode", "pincode", "door_code", "access_code", "gate_code", "alarm_code",
                                  "security_answer", "secret_answer"])  # fmt: skip
def test_codes_and_security_answers_are_secret_values(name: str) -> None:
    """Review: ``passcode``, ``pincode``, ``door_code``, ``access_code`` and ``security_answer`` were no secret
    names."""
    assert secret_named(name) and secret_key(name)


def test_a_nested_name_with_a_secret_word_is_kept_out_of_the_state_like_a_top_level_one() -> None:
    """Review: a top-level ``secret_answer`` was withheld while ``account.secret_answer`` was sent in clear. A nested
    key with a secret word is the marker in Jev's state, as a top-level one is left out; only a secret value's
    name makes its value hidden in every text."""
    profile = {"name": "Sam", "account": {"secret_answer": "Fluffy99", "passcode": "4471", "otp_channel": "email",
                                          "region": "EU"}}  # fmt: skip
    redactor = Redactor.of(None, profile)
    shown = redactor.outward_user(profile)
    assert shown["account"] == {"secret_answer": SECRET_MARKER, "passcode": SECRET_MARKER,
                                "otp_channel": SECRET_MARKER, "region": "EU"}  # fmt: skip
    assert redactor.secrets == frozenset({"Fluffy99", "4471"})
