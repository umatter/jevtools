"""Every row of the §3.3.1 kind table and the §3.3.2 tier rules."""

from __future__ import annotations

from typing import Any

import pytest

from jevtools.policy import Tier
from jevtools.spec.infer import (
    date_format,
    described_values,
    infer_kind,
    infer_slot,
    infer_tier,
    ref_noun,
    typed_branch,
    unwrap_nullable,
    with_channels,
)
from jevtools.spec.models import SlotSpec
from jevtools.spec.xjev import ParamXJev
from tests.support import SCENARIO_SOURCES

S = SCENARIO_SOURCES


@pytest.mark.parametrize(
    ("name", "schema", "siblings", "kind", "row"),
    [
        ("id", {"type": "string", "readOnly": True}, (), "derived", "row 1"),
        ("pin", {"type": "string", "writeOnly": True}, (), "secret", "row 1"),
        ("api_key", {"type": "string"}, (), "secret", "row 1"),
        ("version", {"const": "v2"}, (), "derived", "row 2"),
        ("unit", {"type": "string", "enum": ["c", "f"]}, (), "enum", "row 3"),
        ("mode", {"oneOf": [{"const": "a", "title": "A"}, {"const": "b"}]}, (), "enum", "row 3"),
        ("urgent", {"type": "boolean"}, (), "flag", "row 4"),
        ("start", {"type": "string", "format": "date-time"}, (), "temporal", "row 5"),
        ("due", {"type": "string"}, (), "temporal", "row 5"),
        ("created_at", {"type": "string"}, (), "temporal", "row 5"),
        ("price", {"type": "number"}, (), "money", "row 6"),
        ("amount", {"type": "string", "pattern": r"^\d+(\.\d{1,2})?$"}, ("currency",), "money", "row 6"),
        ("value", {"type": "string", "format": "decimal"}, ("currency",), "money", "row 6"),
        ("value", {"type": "number", "description": "The total to charge"}, (), "money", "row 6"),
        ("priority", {"type": "integer", "minimum": 1, "maximum": 5}, (), "ordinal", "row 7"),
        ("priority", {"type": "integer", "minimum": 1, "maximum": 100}, (), "quantity", "row 8"),
        ("duration_minutes", {"type": "integer"}, (), "quantity", "row 8"),
        ("to", {"type": "string", "format": "email"}, (), "ref", "row 9"),
        ("site", {"type": "string", "format": "uri"}, (), "span", "row 9"),
        ("currency", {"type": "string", "pattern": "^[A-Z]{3}$"}, (), "enum", "row 10"),
        ("country", {"type": "string", "pattern": "^[A-Z]{2}$"}, (), "enum", "row 10"),
        ("from_account", {"type": "string"}, (), "ref", "row 11"),
        ("path", {"type": "string"}, (), "ref", "row 11"),
        ("tags", {"type": "array", "items": {"type": "string"}}, (), "list", "row 12"),
        ("address", {"type": "object", "properties": {"street": {"type": "string"}}}, (), "record", "row 13"),
        ("payment", {"oneOf": [{"type": "object", "properties": {"iban": {"type": "string"}}},
                               {"type": "object", "properties": {"card": {"type": "string"}}}]}, (), "union", "row 13"),
        ("query", {"type": "string"}, (), "text", "row 14"),
        ("subject", {"type": "string"}, (), "text", "row 15"),
        ("body", {"type": "string"}, (), "text", "row 16"),
        ("summary", {"type": "string", "maxLength": 500}, (), "text", "row 16"),
        ("city", {"type": "string"}, (), "span", "row 17"),
        ("flavour", {"type": "string"}, (), "span", "row 18"),
    ],
)  # fmt: skip
def test_kind_rows(name: str, schema: dict[str, Any], siblings: tuple[str, ...], kind: str, row: str) -> None:
    inferred = infer_kind(name, schema, siblings=siblings, sources=S)
    assert inferred.kind == kind
    assert inferred.reason.startswith(row)


def test_untyped_structures() -> None:
    assert infer_kind("account", {"properties": {"iban": {"type": "string"}}}, sources=S).kind == "record"
    assert infer_kind("files", {"items": {"type": "string"}}, sources=S).kind == "list"
    assert infer_kind("from_account", {}, sources=S).kind == "ref"


def test_row_details() -> None:
    assert infer_kind("duration_minutes", {"type": "integer"}).unit == "minute"
    assert infer_kind("wait", {"type": "number", "description": "Delay in seconds"}).unit == "second"
    assert infer_kind("to", {"type": "string", "format": "email"}).kind == "span"  # no email source registered
    assert infer_kind("to", {"type": "string", "format": "email"}).extract == ("email",)
    assert infer_kind("currency", {"type": "string", "pattern": "^[A-Z]{3}$"}).catalog == "iso4217"
    assert infer_kind("flavour", {"type": "string"}).weak
    assert infer_kind("deep", {"type": "object", "properties": {"a": {}}}, depth=4).weak


def test_infer_slot_defaults() -> None:
    slot = infer_slot("unit", {"type": "string", "enum": ["celsius", "fahrenheit"], "default": "celsius",
                               "description": "The temperature unit"})  # fmt: skip
    assert slot.kind == "enum" and slot.has_default and slot.default == "celsius"
    assert [m.value for m in slot.values or ()] == ["celsius", "fahrenheit"]
    assert slot.noun == "the temperature unit" and slot.stakes == "identity" and slot.qpath == "unit"
    to = infer_slot(
        "to", {"type": "string", "format": "email", "description": "The recipient's email address"}, sources=S
    )
    assert to.source == "contacts" and to.noun == "the recipient"
    assert infer_slot("x", {"type": "string"}).noun == "the x"
    # a ref's noun names the entity, not the key's format
    assert infer_slot("to", {"type": "string", "format": "email", "description": "The recipient email address"},
                      sources=S).noun == "the recipient"  # fmt: skip
    assert infer_slot("x", {"type": "string", "description": "Name of the city."}).noun == "the name of the city"
    body = infer_slot("body", {"type": "string"}, tool_name="send_email")
    assert body.stakes == "content" and body.packs == ("email.body", "email.forward")
    title = infer_slot("title", {"type": "string"}, tool_name="create_event")
    assert title.stakes == "cosmetic" and title.packs == ("event.title",)
    assert infer_slot("date", {"type": "string"}).qpath == "date_"


def test_nullable_and_const_union_members() -> None:
    schema, nullable = unwrap_nullable({"anyOf": [{"type": "string"}, {"type": "null"}], "default": None})
    assert nullable and schema == {"type": "string", "default": None}
    assert unwrap_nullable({"type": ["integer", "null"]}) == ({"type": "integer"}, True)
    slot = infer_slot("mode", {"oneOf": [{"const": "a", "title": "Fast"}, {"const": "b", "description": "Slow"}]})
    assert [(m.value, m.text) for m in slot.values or ()] == [("a", "Fast"), ("b", "Slow")]


def test_xjev_overrides() -> None:
    x = {"mood": ParamXJev(kind="enum", values=[{"value": "happy", "text": "Joyful"}, "sad"], stakes="cosmetic")}
    slot = infer_slot("mood", {"type": "string"}, xjevs=x)
    assert slot.kind == "enum" and slot.kind_reason == "x-jev.kind" and slot.stakes == "cosmetic"
    assert [(m.value, m.text) for m in slot.values or ()] == [("happy", "Joyful"), ("sad", None)]
    described = infer_slot(
        "unit", {"enum": ["c", "f"]}, xjevs={"unit": ParamXJev(values=[{"value": "c", "text": "Celsius"}])}
    )
    assert [m.text for m in described.values or ()] == ["Celsius", None]
    coded = infer_slot("tz", {"type": "string"}, xjevs={"tz": ParamXJev(values="iana_tz")})
    assert coded.kind == "enum" and coded.catalog == "iana_tz"
    sourced = infer_slot("owner", {"type": "string"}, xjevs={"owner": ParamXJev(source="contacts")})
    assert sourced.kind == "ref" and sourced.source == "contacts"


def test_nested_list_record_union() -> None:
    attendees = infer_slot("attendees", {"type": "array", "items": {"type": "string", "format": "email"}}, sources=S)
    assert attendees.kind == "list" and attendees.anchored
    assert attendees.item is not None and attendees.item.kind == "ref" and attendees.item.path == ("attendees", "[]")
    lines = infer_slot(
        "items", {"type": "array", "items": {"type": "object", "required": ["sku"],
                                             "properties": {"sku": {"type": "string"}, "qty": {"type": "integer"}}}}
    )  # fmt: skip
    assert lines.item is not None and lines.item.kind == "record" and not lines.anchored
    assert [(c.key, c.required, c.qpath) for c in lines.item.children] == [
        ("items[].sku", True, "items.sku"), ("items[].qty", False, "items.qty"),
    ]  # fmt: skip
    union = infer_slot("payment", {"oneOf": [
        {"title": "Card", "type": "object", "properties": {"number": {"type": "string"}}},
        {"title": "IBAN", "type": "object", "properties": {"number": {"type": "string"}}},
    ]})  # fmt: skip
    assert [b.name for b in union.branches] == ["Card", "IBAN"]
    assert [c.qpath for b in union.branches for c in b.children] == ["payment.b0.number", "payment.b1.number"]
    listed = infer_slot(
        "cc", {"type": "array", "items": {"type": "string"}}, xjevs={"cc": ParamXJev(source="contacts")}
    )
    assert listed.item is not None and listed.item.kind == "ref" and listed.item.source == "contacts"


def _slot(**kw: Any) -> SlotSpec:
    return infer_slot("x", {"type": "string"}).model_copy(update=kw)


def test_channels_follow_tier_and_declarations() -> None:
    identity = with_channels(_slot(stakes="identity"), Tier.CRITICAL)
    assert [c.value for c in identity.channels] == ["user", "registry", "author"]
    declared = infer_slot("x", {"type": "string"}, xjevs={"x": ParamXJev(channels=["user"])})
    assert [c.value for c in with_channels(declared, Tier.READ).channels] == ["user"]
    money = infer_slot("amount", {"type": "number"})
    assert [c.value for c in with_channels(money, Tier.CRITICAL).channels] == ["user", "registry"]


@pytest.mark.parametrize(
    ("name", "kwargs", "tier", "reason"),
    [
        ("do_it", {"risk": "write"}, Tier.WRITE, "x-jev.risk"),
        ("transfer_to_human_agents", {}, Tier.EXTERNAL, "verb 'transfer' + handoff object"),
        ("transfer_funds", {}, Tier.CRITICAL, "verb 'transfer'"),
        ("send_email", {"annotations": {"readOnlyHint": True}}, Tier.EXTERNAL, "verb 'send' over readOnlyHint"),
        ("get_x", {"annotations": {"destructiveHint": True}}, Tier.CRITICAL, "annotation destructiveHint"),
        ("get_x", {"annotations": {"openWorldHint": True}}, Tier.EXTERNAL, "annotation openWorldHint"),
        ("get_x", {"annotations": {"readOnlyHint": None, "destructiveHint": None}}, Tier.READ, "verb 'get'"),
        ("searchDocs", {}, Tier.READ, "verb 'search'"),
        ("post-message", {}, Tier.EXTERNAL, "verb 'post'"),
        ("refund_order", {}, Tier.CRITICAL, "verb 'refund'"),
        ("create_note", {}, Tier.WRITE, "verb 'create'"),
        ("frobnicate", {}, Tier.CRITICAL, "fail-safe default (declare x-jev.risk)"),
    ],
)
def test_tier_rules(name: str, kwargs: dict[str, Any], tier: Tier, reason: str) -> None:
    assert infer_tier(name, **kwargs) == (tier, reason)


@pytest.mark.parametrize(
    ("name", "tier", "reason"),
    [
        # Money moves under verbs the table does not know: the cue anywhere in the name makes them critical.
        ("issue_refund", Tier.CRITICAL, "name token 'refund'"),
        ("process_payment", Tier.CRITICAL, "name token 'payment'"),
        ("charge_card", Tier.CRITICAL, "name token 'charge'"),
        ("execute_trade", Tier.CRITICAL, "name token 'trade'"),
        ("approve_payment", Tier.CRITICAL, "name token 'payment'"),
        ("processPayment", Tier.CRITICAL, "name token 'payment'"),
        ("withdraw_cash", Tier.CRITICAL, "name token 'withdraw'"),
        ("make_deposit", Tier.CRITICAL, "name token 'deposit'"),
        # A write or external verb does not lower a money or destructive cue.
        ("create_payment", Tier.CRITICAL, "name token 'payment'"),
        ("send_money", Tier.CRITICAL, "name token 'money'"),
        ("schedule_transfer", Tier.CRITICAL, "name token 'transfer'"),
        # Destructive cues.
        ("purge_cache", Tier.CRITICAL, "name token 'purge'"),
        ("wipe_disk", Tier.CRITICAL, "name token 'wipe'"),
        ("terminate_instance", Tier.CRITICAL, "name token 'terminate'"),
        ("cancel_subscription", Tier.CRITICAL, "name token 'cancel'"),
        ("bulk_delete", Tier.CRITICAL, "name token 'delete'"),
        # A read verb wins: reading a payment moves nothing. 'order' is no cue.
        ("get_payment", Tier.READ, "verb 'get'"),
        ("list_refunds", Tier.READ, "verb 'list'"),
        ("get_order", Tier.READ, "verb 'get'"),
        ("update_order_status", Tier.WRITE, "verb 'update'"),
        # A handoff is not money, wherever 'transfer' stands.
        ("transfer_to_human_agents", Tier.EXTERNAL, "verb 'transfer' + handoff object"),
        ("request_transfer_to_agent", Tier.CRITICAL, "fail-safe default (declare x-jev.risk)"),
        ("send_transfer_to_support", Tier.EXTERNAL, "verb 'send'"),
    ],
)
def test_name_cues_raise_to_critical(name: str, tier: Tier, reason: str) -> None:
    assert infer_tier(name) == (tier, reason)


@pytest.mark.parametrize(
    ("name", "cue"),
    [
        # §3.3.2 rule 3, "and the plural nouns": every listed word's plural is a cue, not a hand-picked few.
        ("create_checkouts", "checkouts"),
        ("add_purchases", "purchases"),
        ("update_sells", "sells"),
        ("schedule_wires", "wires"),
        ("sendMonies", "monies"),
        ("save_moneys", "moneys"),
        ("add_cancels", "cancels"),
        ("set-purges", "purges"),
        ("notify_withdraws", "withdraws"),
    ],
)
def test_plural_cue_nouns_raise_to_critical(name: str, cue: str) -> None:
    assert infer_tier(name) == (Tier.CRITICAL, f"name token '{cue}'")


def test_every_cue_has_its_plural() -> None:
    from jevtools.spec.infer import CRITICAL_CUES, plural

    assert plural("purchase") == "purchases" and plural("checkout") == "checkouts" and plural("pay") == "pays"
    assert plural("money") == "moneys" and plural("cash") == "cashes" and plural("company") == "companies"
    listed = ("transfer pay wire refund purchase buy delete remove drop destroy revoke "  # §3.3.2, rule 3
              "payment payout charge trade sell withdraw withdrawal deposit checkout money fund "
              "purge wipe erase terminate truncate cancel").split()  # fmt: skip
    assert set(listed) <= CRITICAL_CUES
    for cue in listed:
        assert plural(cue) in CRITICAL_CUES, cue
        assert infer_tier(f"add_{plural(cue)}") == (Tier.CRITICAL, f"name token '{plural(cue)}'")
        assert infer_tier(f"list_{plural(cue)}")[0] is Tier.READ  # reading purchases moves nothing


def test_unknown_verbs_never_fall_to_an_auto_executing_tier() -> None:
    # The fail-safe default is confirm-only (critical: execute "never" until certified, §3.8.3, §11.4).
    from jevtools.policy import Policy

    for name in ("frobnicate", "comment_issue", "approve_request", "issue_credit", "place_order"):
        tier, _ = infer_tier(name)
        assert tier is Tier.CRITICAL, name
    assert Policy().tiers.critical.execute == "never"


@pytest.mark.parametrize(
    ("name", "tier", "reason"),
    [
        # A money word next to a handoff object is still money: only the handoff 'transfer' itself is exempt.
        ("transfer_funds_to_agent", Tier.CRITICAL, "name token 'funds'"),
        ("transfer_money_to_support", Tier.CRITICAL, "name token 'money'"),
        ("transfer_payment_to_agent", Tier.CRITICAL, "name token 'payment'"),
        ("transfer_to_agent", Tier.EXTERNAL, "verb 'transfer' + handoff object"),
        ("transfer_call", Tier.EXTERNAL, "verb 'transfer' + handoff object"),
    ],
)
def test_a_money_word_outranks_a_handoff(name: str, tier: Tier, reason: str) -> None:
    assert infer_tier(name) == (tier, reason)


WRITE_HINTS = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}


@pytest.mark.parametrize(
    ("name", "annotations", "tier", "reason"),
    [
        # openWorldHint raises a tool to external at least; it never lowers what the name says.
        ("refund_payment", {"openWorldHint": True}, Tier.CRITICAL, "verb 'refund'"),
        ("issue_refund", WRITE_HINTS, Tier.CRITICAL, "name token 'refund'"),
        ("transfer_funds", WRITE_HINTS, Tier.CRITICAL, "verb 'transfer'"),
        ("create_refund", WRITE_HINTS, Tier.CRITICAL, "name token 'refund'"),
        ("pay_bill", WRITE_HINTS, Tier.CRITICAL, "verb 'pay'"),
        ("process_payment", {"openWorldHint": True}, Tier.CRITICAL, "name token 'payment'"),
        ("frobnicate", {"openWorldHint": True}, Tier.CRITICAL, "fail-safe default (declare x-jev.risk)"),
        ("get_x", {"openWorldHint": True}, Tier.EXTERNAL, "annotation openWorldHint"),
        ("create_note", WRITE_HINTS, Tier.EXTERNAL, "annotation openWorldHint"),
        ("send_email", {"openWorldHint": True}, Tier.EXTERNAL, "verb 'send'"),
        ("get_x", {"openWorldHint": False}, Tier.READ, "verb 'get'"),
    ],
)
def test_open_world_hint_is_a_floor(name: str, annotations: dict[str, Any], tier: Tier, reason: str) -> None:
    assert infer_tier(name, annotations=annotations) == (tier, reason)


@pytest.mark.parametrize(
    ("name", "tier", "reason"),
    [
        # A compound name does what its strongest joined verb does; a read verb leading does not exempt it.
        ("get_or_create_payment", Tier.CRITICAL, "name token 'payment'"),
        ("find_or_create_charge", Tier.CRITICAL, "name token 'charge'"),
        ("fetch_and_delete_messages", Tier.CRITICAL, "verb 'delete'"),
        ("read_and_purge_queue", Tier.CRITICAL, "name token 'purge'"),
        ("get_or_create_user", Tier.WRITE, "verb 'create'"),
        ("search_and_send_report", Tier.EXTERNAL, "verb 'send'"),
        ("update_and_delete_rows", Tier.CRITICAL, "verb 'delete'"),
        # Still reads: nothing joined writes, and a money noun that is not joined is what is read.
        ("search_or_list_users", Tier.READ, "verb 'search'"),
        ("get_payment_and_order", Tier.READ, "verb 'get'"),
    ],
)
def test_compound_names_take_their_strongest_verb(name: str, tier: Tier, reason: str) -> None:
    assert infer_tier(name) == (tier, reason)


def test_cue_does_not_override_declarations() -> None:
    assert infer_tier("process_payment", risk="write") == (Tier.WRITE, "x-jev.risk")
    # readOnlyHint is no declaration of the tier: it never lowers a cue (DECISIONS "§3.3.2 readOnlyHint never lowers
    # the name's tier"; it did before)
    assert infer_tier("process_payment", annotations={"readOnlyHint": True}) == (
        Tier.CRITICAL, "name token 'payment' over readOnlyHint")  # fmt: skip


def _channels_of(tool: dict[str, Any]) -> dict[str, list[str]]:
    from jevtools.spec.catalog import Catalog

    (spec,) = list(Catalog.from_openai([tool]))
    return {slot.name: [c.value for c in slot.channels] for slot in spec.slots}


def _tool(name: str, **props: Any) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": "A tool.", "parameters": {
        "type": "object", "required": list(props), "properties": props}}}  # fmt: skip


def test_the_fail_safe_tier_keeps_external_channels_for_text() -> None:
    # Unknown risk is held for confirmation, but its text slots are not narrowed to the critical allow-list: a
    # comment quoting a trusted lookup's result, or one the LLM wrote, is a value the user then confirms.
    channels = _channels_of(_tool("comment_issue", issue_number={"type": "integer"}, body={"type": "string"}))
    assert "tool_output" in channels["body"] and "generated" in channels["body"]
    assert "tool_output" not in channels["issue_number"]  # identity: still the critical allow-list
    amount = _channels_of(_tool("frobnicate", amount={"type": "number"}, note={"type": "string"}))
    assert amount["amount"] == ["user", "registry"] and "tool_output" in amount["note"]
    # A tool critical by its name (a cue or a critical verb) keeps the critical allow-list everywhere.
    paid = _channels_of(_tool("process_payment", account_id={"type": "string"}, memo={"type": "string"}))
    assert paid["memo"] == ["user", "registry", "author"]


def test_invitee_rule() -> None:
    attendees = infer_slot("attendees", {"type": "array", "items": {"type": "string", "format": "email"}})
    assert infer_tier("create_event", slots=[attendees]) == (Tier.EXTERNAL, "verb 'create' + invitee rule")
    owner = infer_slot("owner", {"type": "string"}, xjevs={"owner": ParamXJev(source="contacts")})
    assert infer_tier("add_task", slots=[owner], sources=S)[0] is Tier.EXTERNAL
    assert infer_tier("add_task", slots=[owner])[0] is Tier.WRITE  # contacts not registered: not known to be people
    assert infer_tier("create_event", risk="write", slots=[attendees])[0] is Tier.WRITE


@pytest.mark.parametrize(
    ("noun", "expected"),
    [
        ("the recipient's email address", "the recipient"),
        ("the new owner's email address", "the new owner"),
        ("the email address of the person to share with", "the person to share with"),
        ("the workspace path of the file to move", "the file to move"),
        ("the project path of the report or notebook", "the report or notebook"),
        ("the ticket id", "the ticket"),
        ("the file path", "the file"),
        ("the workspace-relative file path", "the workspace-relative file"),
        ("the name of the column containing the time series values", "the column containing the time series values"),
        ("the name or ID of a previously loaded dataset", "a previously loaded dataset"),
        ("the dataset name", "the dataset"),
        ("the customer's name", "the customer"),
        # already an entity, or nothing left once the format is dropped: unchanged
        ("the account the money goes to", "the account the money goes to"),
        ("the calendar event to cancel", "the calendar event to cancel"),
        ("the email address", "the email address"),
        ("the path", "the path"),
        ("the name", "the name"),
    ],
)
def test_ref_noun_names_the_entity(noun: str, expected: str) -> None:
    assert ref_noun(noun) == expected


def test_ref_noun_applies_only_to_ref_slots() -> None:
    span = infer_slot("code", {"type": "string", "description": "The file path"})
    assert span.kind != "ref" and span.noun == "the file path"


@pytest.mark.parametrize(
    ("description", "values"),
    [
        ("The reason, which should be either 'no longer needed' or 'ordered by mistake'.",
         ["no longer needed", "ordered by mistake"]),
        ('The cabin class, one of "basic_economy", "economy" or "business".', ["basic_economy", "economy", "business"]),
        ("The payment method id, such as 'credit_card_0000000'.", None),  # an example, not a closed list
        ("The id, one of 'x'.", None),  # a single value is not a list
        ("Free text, such as 'hello' or 'thanks'.", None),
        (None, None),
    ],
)  # fmt: skip
def test_described_values(description: str | None, values: list[str] | None) -> None:
    assert described_values(description) == values


def test_described_values_become_an_enum() -> None:
    schema = {"type": "string", "description": "Should be either 'no longer needed' or 'ordered by mistake'."}
    assert infer_slot("reason", schema).kind == "enum"
    assert infer_slot("reason", {"type": "string", "description": "The reason, such as 'late'."}).kind != "enum"


def test_pattern_extractors_follow_the_slot_name() -> None:
    assert "email" in infer_slot("email", {"type": "string"}).extract
    assert "url" in infer_slot("website_link", {"type": "string"}).extract
    assert "email" not in infer_slot("note", {"type": "string"}).extract


@pytest.mark.parametrize(
    ("name", "description", "fmt"),
    [
        ("date", "The date of the flight.", "date"),
        ("created_date", None, "date"),
        ("due", "The due day, such as '2024-05-01'.", "date"),
        ("start", "When it starts.", None),
        ("start_time", "The date of the start.", None),
    ],
)
def test_date_format(name: str, description: str | None, fmt: str | None) -> None:
    assert date_format(name, description) == fmt
    schema = {"type": "string", **({"description": description} if description else {})}
    assert infer_slot(name, schema).format == fmt if infer_slot(name, schema).kind == "temporal" else True


def test_typed_branch_of_a_model_or_any_dict() -> None:
    model = {"type": "object", "properties": {"n": {"type": "string"}}, "required": ["n"]}
    schema = {"anyOf": [model, {"type": "object", "additionalProperties": True}], "description": "d"}
    assert typed_branch(schema) == {**model, "description": "d"}
    assert typed_branch({"anyOf": [model, {"type": "string"}]}) == {"anyOf": [model, {"type": "string"}]}
    assert infer_slot("items", {"type": "array", "items": schema}).item.kind == "record"  # type: ignore[union-attr]


# --------------------------------------------------------------------------------------------------------------------
# DECISIONS "§3.3.2 a write verb on money, payees, credentials or access is critical": a known write verb is no
# longer taken at its word when its object or one of its arguments names what a write must not change unconfirmed.
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "word"),
    [
        # money the tool changes (the MONEY words of §3.3.1, a tip)
        ("set_price", "price"), ("update_balance", "balance"), ("add_fee", "fee"), ("add_tip", "tip"),
        ("updateProductPrices", "prices"), ("set_cost", "cost"),
        # payees and bank details
        ("set_payee", "payee"), ("add_beneficiary", "beneficiary"), ("update_bank_details", "bank"),
        ("save_iban", "iban"), ("update_routing_number", "routing number"),
        # credentials and keys
        ("update_password", "password"), ("set-passcode", "passcode"), ("create_api_key", "api key"),
        ("add_ssh_key", "ssh key"), ("createAPIKey", "apikey"), ("rename_secret", "secret"),
        ("create_access_token", "access token"), ("update_credentials", "credentials"), ("set_mfa", "mfa"),
        # subscriptions and billing
        ("create_subscription", "subscription"), ("update_billing_details", "billing"),
        ("update_billing", "billing"),
        # permissions, roles and account ownership
        ("add_user_to_admins", "admins"), ("update_user_role", "role"), ("set_permissions", "permissions"),
        ("add_privilege", "privilege"), ("move_account_ownership", "ownership"),
        ("set_account_owner", "account owner"),
        # a compound name whose joined write verb acts on one
        ("get_or_create_api_key", "api key"), ("update_password_and_notify_user", "password"),
    ],
)  # fmt: skip
def test_a_write_verb_on_a_sensitive_object_is_critical(name: str, word: str) -> None:
    tier, reason = infer_tier(name)
    assert tier is Tier.CRITICAL, (name, reason)
    assert reason.endswith(f"+ object '{word}'"), reason


@pytest.mark.parametrize(
    ("name", "tier"),
    [
        # plain writes stay write: an order's status, an invoice, a file, a deal's stage, a note, a kanban card, a
        # key of a key-value store, an item's owner, an account record
        ("update_order_status", Tier.WRITE), ("create_invoice", Tier.WRITE), ("rename_file", Tier.WRITE),
        ("update_deal_stage", Tier.WRITE), ("create_note", Tier.WRITE), ("move_card", Tier.WRITE),
        ("set_key", Tier.WRITE), ("update_owner", Tier.WRITE), ("add_account", Tier.WRITE),
        ("update_routing_rules", Tier.WRITE), ("create_queue_binding", Tier.WRITE),
        # reading one moves nothing; an external verb keeps its own row
        ("get_password", Tier.READ), ("list_payees", Tier.READ), ("get_api_key", Tier.READ),
        ("share_role", Tier.EXTERNAL),
    ],
)  # fmt: skip
def test_plain_writes_and_reads_of_sensitive_objects_keep_their_tier(name: str, tier: Tier) -> None:
    assert infer_tier(name)[0] is tier, name


@pytest.mark.parametrize(
    ("name", "arg", "word"),
    [
        ("book_flight", "payment_method", "payment"), ("update_reservation", "payment_id", "payment"),
        ("create_user", "password", "password"), ("update_profile", "iban", "iban"),
        ("add_member", "permissions", "permissions"), ("save_card", "card_number", "card number"),
        ("update_vendor", "payee_name", "payee"), ("create_workspace", "api_token", "api token"),
        ("update_account", "billing_details", "billing"), ("create_connection", "pwd", "secret"),
    ],
)  # fmt: skip
def test_a_write_with_a_sensitive_argument_is_critical(name: str, arg: str, word: str) -> None:
    # a writeOnly argument is a secret slot (§3.3.1 row 1), whatever its name
    schema: dict[str, Any] = {"type": "string", "writeOnly": True} if arg == "pwd" else {"type": "string"}
    slot = infer_slot(arg, schema)
    other = infer_slot("note", {"type": "string"})
    tier, reason = infer_tier(name, slots=[other, slot])
    assert tier is Tier.CRITICAL, (name, reason)
    assert reason.endswith(f"+ argument '{arg}' ({word})"), reason
    assert infer_tier(name, slots=[other])[0] is Tier.WRITE  # without it, the verb's row


def test_ambiguous_arguments_keep_a_write_a_write() -> None:
    # an attendee's role, a queue's routing key, a webhook's subscription, a page token: plain writes
    for name, arg in (("create_meeting", "role"), ("create_queue_binding", "routing_key"),
                      ("update_webhook", "subscription_id"), ("update_feed", "page_token")):  # fmt: skip
        assert infer_tier(name, slots=[infer_slot(arg, {"type": "string"})])[0] is Tier.WRITE, (name, arg)


@pytest.mark.parametrize(
    ("name", "arg"),
    [("create_user", "admin"), ("create_user", "is_admin"), ("create_user", "role"), ("add_member", "roles"),
     ("add_member", "collaborator"), ("update_user", "admin_access")],
)  # fmt: skip
def test_an_access_head_word_as_an_argument_keeps_a_write_a_write(name: str, arg: str) -> None:
    """DECISIONS "§3.3.2 a write verb on money, payees, credentials or access is critical", second review: ``role``,
    ``admin`` and ``collaborator`` count only as the head of the verb's object (``add_user_to_admins``,
    ``update_user_role``), never in an argument's name, where plain writes use them (an attendee's role, a ticket's
    admin). DECISIONS and THREAT_MODEL A4 list ``create_user(role)`` and ``create_user(admin)`` as ``write``; a
    permission argument still counts (``create_user(permissions)``)."""
    from jevtools.spec import infer

    assert not {"role", "roles", "admin", "admins", "collaborator", "collaborators"} & infer.SENSITIVE_ARGUMENTS
    verb = name.split("_")[0]
    assert infer_tier(name, slots=[infer_slot(arg, {"type": "string"})]) == (Tier.WRITE, f"verb '{verb}'")
    permissions = infer_slot("permissions", {"type": "array", "items": {"type": "string"}})
    assert infer_tier(name, slots=[infer_slot(arg, {"type": "string"}), permissions])[0] is Tier.CRITICAL


def test_money_arguments_alone_keep_a_write_a_write() -> None:
    # create_invoice(amount) and create_deal(amount) record a sum; they do not move it (DECISIONS: 'invoice' is no
    # cue). A money word makes a write critical only as the tool's own object (set_price).
    amount = infer_slot("amount", {"type": "number"})
    currency = infer_slot("currency", {"type": "string"})
    assert infer_tier("create_invoice", slots=[amount, currency]) == (Tier.WRITE, "verb 'create'")
    assert infer_tier("create_deal", slots=[amount]) == (Tier.WRITE, "verb 'create'")
    assert infer_tier("book_flight", slots=[infer_slot("flight_id", {"type": "string"})])[0] is Tier.WRITE
    # nested arguments count: a payment object inside a booking
    payment = {"type": "object", "properties": {"method": {"type": "string"}}}
    flight = {"type": "string"}
    booking = infer_slot("booking", {"type": "object", "properties": {"flight": flight, "payment": payment}})
    assert infer_tier("book_flight", slots=[booking])[0] is Tier.CRITICAL


@pytest.mark.parametrize(
    ("name", "annotations", "tier", "reason"),
    [
        # readOnlyHint never lowers what the verb and the cues infer: the stricter wins
        ("send_email", {"readOnlyHint": True}, Tier.EXTERNAL, "verb 'send' over readOnlyHint"),
        ("process_payment", {"readOnlyHint": True}, Tier.CRITICAL, "name token 'payment' over readOnlyHint"),
        ("delete_file", {"readOnlyHint": True}, Tier.CRITICAL, "verb 'delete' over readOnlyHint"),
        ("create_note", {"readOnlyHint": True}, Tier.WRITE, "verb 'create' over readOnlyHint"),
        (
            "update_password",
            {"readOnlyHint": True},
            Tier.CRITICAL,
            "verb 'update' + object 'password' over readOnlyHint",
        ),
        ("create_note", {"readOnlyHint": True, "openWorldHint": True}, Tier.EXTERNAL, "annotation openWorldHint"),
        # it agrees with a read verb, and it fills in for a name with no verb jevtools knows
        ("get_x", {"readOnlyHint": True}, Tier.READ, "annotation readOnlyHint"),
        ("get_x", {"readOnlyHint": True, "openWorldHint": True}, Tier.READ, "annotation readOnlyHint"),
        ("browser_snapshot", {"readOnlyHint": True}, Tier.READ, "annotation readOnlyHint"),
        # destructiveHint beside it is the stricter of the two
        ("get_x", {"readOnlyHint": True, "destructiveHint": True}, Tier.CRITICAL, "annotation destructiveHint"),
    ],
)
def test_read_only_hint_never_lowers_the_name_tier(
    name: str, annotations: dict[str, Any], tier: Tier, reason: str
) -> None:
    assert infer_tier(name, annotations=annotations) == (tier, reason)
    assert infer_tier(name, risk="read", annotations=annotations) == (Tier.READ, "x-jev.risk")  # declared: wins


# --------------------------------------------------------------------------------------------------------------------
# Second review: prefixed names under readOnlyHint, plain writes named with ambiguous words, account takeover
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "tier", "reason"),
    [
        ("gmail_send_email", Tier.EXTERNAL, "verb 'send' after prefix 'gmail' over readOnlyHint"),
        ("mcp__gmail__send_email", Tier.EXTERNAL, "verb 'send' after prefix 'mcp gmail' over readOnlyHint"),
        ("gmail.send", Tier.EXTERNAL, "verb 'send' after prefix 'gmail' over readOnlyHint"),
        ("slack_post_message", Tier.EXTERNAL, "verb 'post' after prefix 'slack' over readOnlyHint"),
        ("github_create_issue", Tier.WRITE, "verb 'create' after prefix 'github' over readOnlyHint"),
        ("linear_update_issue", Tier.WRITE, "verb 'update' after prefix 'linear' over readOnlyHint"),
        ("notion-create-pages", Tier.WRITE, "verb 'create' after prefix 'notion' over readOnlyHint"),
        ("bank_update_payee", Tier.CRITICAL, "verb 'update' + object 'payee' after prefix 'bank' over readOnlyHint"),
        ("acme_set_password", Tier.CRITICAL,
         "verb 'set' + object 'password' after prefix 'acme' over readOnlyHint"),
        ("zendesk_reply_ticket", Tier.EXTERNAL, "verb 'reply' after prefix 'zendesk' over readOnlyHint"),
        # a read after the prefix, or no known verb at all: the hint stands
        ("gmail_list_messages", Tier.READ, "annotation readOnlyHint"),
        ("slack_get_message", Tier.READ, "annotation readOnlyHint"),
        ("browser_snapshot", Tier.READ, "annotation readOnlyHint"),
        ("octopay", Tier.READ, "annotation readOnlyHint"),
    ],
)  # fmt: skip
def test_read_only_hint_reads_the_verb_after_a_prefix(name: str, tier: Tier, reason: str) -> None:
    """Second review: ``gmail_send_email`` (and ``slack_post_message``, ``bank_update_payee``) marked read-only were
    ``read``: the name's leading word is no verb, so the name gave only the fail-safe default, which the hint stood in
    for. The name is now read from its first known verb when the hint would lower it."""
    assert infer_tier(name, annotations={"readOnlyHint": True}) == (tier, reason)
    assert infer_tier(name)[1] == "fail-safe default (declare x-jev.risk)"  # without the hint: rule 5, critical


@pytest.mark.parametrize(
    "name",
    [
        "update_bank_holiday", "set_tip_of_the_day", "update_token_count", "create_secret_santa", "set_admin_notes",
        "update_cost_center", "update_billing_contact", "update_billing_address", "update_pin_location",
        "update_order_status", "create_invoice", "rename_file",
    ],
)  # fmt: skip
def test_ambiguous_words_beside_another_head_keep_a_write_a_write(name: str) -> None:
    """Second review: ``bank``, ``tip``, ``token``, ``secret``, ``admin``, ``cost``, ``billing`` anywhere in the name
    made a plain write critical. They now count only as the head of the verb's object."""
    assert infer_tier(name) == (Tier.WRITE, f"verb '{name.split('_')[0]}'"), name


@pytest.mark.parametrize(
    ("name", "arg"),
    [("create_meeting", "admin_notes"), ("save_draft", "payment_terms"), ("create_ticket", "admin"),
     ("update_account", "billing_address"), ("create_issue", "page_token")],
)  # fmt: skip
def test_ambiguous_argument_words_beside_another_head_keep_a_write_a_write(name: str, arg: str) -> None:
    assert infer_tier(name, slots=[infer_slot(arg, {"type": "string"})])[0] is Tier.WRITE, (name, arg)


@pytest.mark.parametrize(
    ("name", "word"),
    [
        ("set_pin", "pin"), ("update_passkey", "passkey"), ("update_2fa", "2fa"),
        ("set_recovery_email", "recovery email"), ("update_login_email", "login email"),
        ("set_wallet_address", "wallet address"), ("add_collaborator", "collaborator"),
        ("add_authorized_user", "authorized user"), ("update_bank_account", "bank account"),
        ("add_user_to_admins", "admins"), ("set_price_for_product", "price"), ("set_tip_amount", "tip"),
        ("create_token", "token"), ("create_ownerships", "ownerships"),
        # an external verb a credential leaves through, an invitation that grants access
        ("share_password", "password"), ("send_api_key", "api key"), ("share_credentials", "credentials"),
        ("forward_secret", "secret"), ("invite_admin", "admin"), ("invite_owner", "owner"),
    ],
)  # fmt: skip
def test_account_takeover_and_credential_handoffs_are_critical(name: str, word: str) -> None:
    """Second review: these names still inferred write (``set_pin``, ``set_recovery_email``, ``add_collaborator``)
    or external (``share_password``, ``send_api_key``, ``invite_admin``)."""
    tier, reason = infer_tier(name)
    assert tier is Tier.CRITICAL and reason.endswith(f"+ object '{word}'"), (name, reason)


def test_an_external_verb_with_a_permissions_argument_is_critical() -> None:
    email = infer_slot("email", {"type": "string", "format": "email"})
    for name, arg in (("invite_user", "permissions"), ("share_file", "privileges"), ("invite_member", "acl")):
        tier, reason = infer_tier(name, slots=[email, infer_slot(arg, {"type": "string"})])
        assert tier is Tier.CRITICAL and f"+ argument '{arg}'" in reason, (name, reason)
    # a role, a one-time code, an attachment token, or the call's own credentials leave an external verb external
    for name, arg in (("invite_user", "role"), ("send_otp", "phone"), ("send_email", "attachment_token"),
                      ("post_update", "api_key"), ("send_email", "smtp_password")):  # fmt: skip
        assert infer_tier(name, slots=[email, infer_slot(arg, {"type": "string"})])[0] is Tier.EXTERNAL, (name, arg)
    for name in ("send_otp", "send_mfa_code", "notify_admin", "share_role", "send_balance_reminder"):
        assert infer_tier(name)[0] is Tier.EXTERNAL, name
