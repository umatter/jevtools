"""Property tests: tier inference fails safe, and the catalog never loses a declaration silently.

The invariant family (SPEC §3.3.2 as amended; DECISIONS "Remaining safety and usability fixes (2026-12-03)";
CHANGELOG 0.2.0, first Security bullet and the Breaking bullets on sources and lint; SECURITY.md "Known
limitations"):

- a tool whose name has no verb jevtools knows is ``critical`` (rule 5, the fail-safe default);
- a money or destructive word anywhere in the name makes it ``critical``, whatever the casing, separators or position,
  unless a read verb leads and nothing follows ``and``/``or``/``then`` (rule 3, last paragraph), and each listed word
  does so on its own;
- a write tool with a slot over people (``format: email`` or a people source) is ``external`` at least (rule 4);
- ``openWorldHint`` is a floor and never lowers a tier; ``destructiveHint`` is ``critical``; implicit MCP defaults
  count for nothing; a declared ``x-jev.risk`` wins everywhere;
- a write verb whose object, or one of whose arguments, names money, a payee, bank details, a credential, a
  subscription, access or account ownership makes the tool ``critical`` (DECISIONS "§3.3.2 a write verb on money,
  payees, credentials or access is critical");
- an MCP ``readOnlyHint`` never lowers what the name infers (DECISIONS "§3.3.2 readOnlyHint never lowers the name's
  tier"); it stands in only for the fail-safe default of a name with no verb jevtools knows, so the rule-5 property
  alone keeps ``readOnlyHint: true`` out;
- unknown ``x-jev`` keys are an error at ``Catalog`` construction and in ``jevtools lint`` (SPEC §3.2, README), and a
  known key is never dropped;
- an ``x-jev.source`` the request's context does not register raises ``CatalogError`` before any Jev call;
- ``jevtools lint`` exits 1 for an identity slot of a write, external or critical tool whose only candidates are chunks
  of the request.

The word lists below are copied from SPEC §3.3.2 (not imported from ``spec/infer.py``), so a word dropped from the
code is caught.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import string
import tempfile
from collections.abc import Callable, Sequence
from typing import Any

import pytest
from hypothesis import assume, event, example, given, settings
from hypothesis import strategies as st
from hypothesis.strategies import SearchStrategy

import jevtools as jt
from jevtools.backends.scripted import ScriptedBackend
from jevtools.cli import main as cli_main
from jevtools.context import Context
from jevtools.errors import CatalogError
from jevtools.policy import Outcome, Tier
from jevtools.router import Router
from jevtools.sources import Registry
from jevtools.spec.catalog import Catalog
from jevtools.spec.infer import infer_tier, name_tokens
from jevtools.spec.models import ToolSpec
from jevtools.spec.sidecar import Sidecar, parse_sidecar
from jevtools.spec.xjev import PARAM_KEYS, TOOL_KEYS
from tests.property import strategies as S

# ====================================================================================================================
# The vocabulary of SPEC §3.3.2 (copied, not imported)
# ====================================================================================================================

READ_VERBS = ("get", "read", "list", "search", "find", "fetch", "lookup", "query", "describe", "show")
EXTERNAL_VERBS = ("send", "email", "post", "publish", "share", "forward", "invite", "notify", "reply", "message")
CRITICAL_VERBS = ("transfer", "pay", "wire", "refund", "purchase", "buy", "delete", "remove", "drop", "destroy",
                  "revoke")  # fmt: skip
WRITE_VERBS = ("create", "add", "update", "set", "book", "schedule", "save", "write", "rename", "move")
VERB_TIER: dict[str, Tier] = {
    **dict.fromkeys(READ_VERBS, Tier.READ),
    **dict.fromkeys(EXTERNAL_VERBS, Tier.EXTERNAL),
    **dict.fromkeys(CRITICAL_VERBS, Tier.CRITICAL),
    **dict.fromkeys(WRITE_VERBS, Tier.WRITE),
}
KNOWN_VERBS = frozenset(VERB_TIER)
MONEY_DESTRUCTIVE = ("payment", "payout", "charge", "trade", "sell", "withdraw", "withdrawal", "deposit", "checkout",
                     "money", "fund", "purge", "wipe", "erase", "terminate", "truncate", "cancel")  # fmt: skip


def _plural(word: str) -> str:
    """Regular English plural (written here, not imported): ``-es`` after a sibilant, ``-ies`` after consonant + y."""
    if word.endswith(("s", "x", "z", "ch", "sh")):
        return word + "es"
    if word.endswith("y") and word[-2] not in "aeiou":
        return word[:-1] + "ies"
    return word + "s"


PLURAL_NOUNS = (*(_plural(w) for w in (*CRITICAL_VERBS, *MONEY_DESTRUCTIVE)), "monies")
"""The plural of every listed word ("and the plural nouns", SPEC §3.3.2): ``payments``, ``refunds``, ``checkouts``,
``purchases`` …; for a verb it is also its third person (``cancels``). DECISIONS "§3.3.2 plural cues". With the
irregular ``monies``, a cue too: missing here, the filler drew it as a plain word once Hypothesis sampled it."""
CUES = (*CRITICAL_VERBS, *MONEY_DESTRUCTIVE, *PLURAL_NOUNS)
HANDOFF_OBJECTS = ("agent", "agents", "human", "humans", "support", "operator", "operators", "representative",
                   "representatives", "call", "chat", "conversation")  # fmt: skip
CONNECTORS = ("and", "or", "then")
FILLER = ("invoice", "order", "account", "customer", "report", "ticket", "note", "user", "file", "status", "item",
          "record", "batch", "now", "request", "event", "subscription", "card", "queue", "cache", "rows")  # fmt: skip
"""Words in no list of §3.3.2 (``order`` and ``invoice`` are explicitly not cues, DECISIONS)."""
ALL_WORDS = (*KNOWN_VERBS, *CUES, *HANDOFF_OBJECTS, *CONNECTORS, *FILLER)

JOINED_READS = ("filter", "rank", "sort", "summarize", "summarise", "parse", "count", "extract", "render", "compare",
                "aggregate", "validate", "translate", "highlight", "analyze", "analyse")  # fmt: skip
"""Words the table does not know that only read or reshape what was read: right after a read verb's connector they
keep the compound a read (DECISIONS "§3.3.2 joined reads": ``fetch_and_summarize_page``)."""

FAIL_SAFE = "fail-safe default (declare x-jev.risk)"

# ====================================================================================================================
# Names: tokens rendered in every casing and separator style the docs name
# ====================================================================================================================


def _cap(word: str) -> str:
    return word[:1].upper() + word[1:]


STYLES: dict[str, Callable[[Sequence[str]], str]] = {
    "snake": lambda t: "_".join(t),
    "screaming": lambda t: "_".join(w.upper() for w in t),
    "kebab": lambda t: "-".join(t),
    "train": lambda t: "-".join(_cap(w) for w in t),
    "dots": lambda t: ".".join(t),
    "camel": lambda t: t[0] + "".join(_cap(w) for w in t[1:]),
    "pascal": lambda t: "".join(_cap(w) for w in t),
    "camel_dots": lambda t: t[0] + "".join(("." if i % 2 else "") + _cap(w) for i, w in enumerate(t[1:])),
    "doubled": lambda t: "__".join(t),
    "padded": lambda t: "_" + "_".join(t) + "_",
}
"""How a token list becomes a name. Not here: an all-caps word glued to a capitalised one (``createREFUNDOrder``)
and digits glued to a word (``createPayment2``), whose word boundary the name does not mark (see ``narrowed``)."""


@st.composite
def rendered(draw: st.DrawFn, tokens: Sequence[str]) -> str:
    """``tokens`` in a drawn style, or with a drawn separator (``_``, ``-``, ``.``) between each pair and a drawn
    case (lower, Capitalised, UPPER) per token."""
    if draw(st.booleans()):
        return STYLES[draw(st.sampled_from(sorted(STYLES)))](tokens)
    out = ""
    for i, word in enumerate(tokens):
        cased = draw(st.sampled_from([word, _cap(word), word.upper()]))
        out += (draw(st.sampled_from("_-.")) if i else "") + cased
    return out


unknown_words = st.text(alphabet=string.ascii_lowercase, min_size=2, max_size=12).filter(lambda w: w not in KNOWN_VERBS)
"""A word jevtools does not know (random letters; never a §3.3.2 verb). At least two letters: a one-letter word
glued in camelCase (``addATransfer``) reads as an acronym ``AT``, a boundary the name does not mark."""
unknown_joined = unknown_words.filter(lambda w: w not in JOINED_READS)
"""An unknown word that is none of :data:`JOINED_READS`, which keep a joined read a read by design."""


def word_lists(min_size: int = 0, max_size: int = 4) -> SearchStrategy[list[str]]:
    """Any words of the §3.3.2 vocabulary (verbs, cues, handoff objects, connectors, filler) or random ones."""
    return st.lists(st.one_of(st.sampled_from(ALL_WORDS), unknown_words), min_size=min_size, max_size=max_size)


# ====================================================================================================================
# Annotations, slots and the tools built from a name
# ====================================================================================================================

_MAYBE_BOOL = st.sampled_from([None, False, True])


@st.composite
def annotations(draw: st.DrawFn, *, read_only: bool = False, destructive: bool | None = None) -> dict[str, Any]:
    """MCP annotations with each hint absent, ``None``, ``False`` or ``True``. ``readOnlyHint: true`` only when
    ``read_only`` (it stands in for the fail-safe default of a name with no known verb, and a read verb with it stays
    read whatever ``openWorldHint`` says, so rule 5 and the ``openWorldHint`` floor leave it out); ``destructive``
    pins that hint."""
    out: dict[str, Any] = {}
    hints = {
        "readOnlyHint": _MAYBE_BOOL if read_only else st.sampled_from([None, False]),
        "destructiveHint": _MAYBE_BOOL if destructive is None else st.just(destructive),
        "openWorldHint": _MAYBE_BOOL,
        "idempotentHint": _MAYBE_BOOL,
    }
    for key, values in hints.items():
        if destructive is not None and key == "destructiveHint" or draw(st.booleans()):
            out[key] = draw(values)
    if draw(st.booleans()):
        out["title"] = draw(st.sampled_from(["Payments", "Read only", "Safe", "Harmless lookup"]))
    return out


def openai_tool(name: str, slots: dict[str, tuple[dict[str, Any], bool]], **function_extra: Any) -> dict[str, Any]:
    """An OpenAI function tool over ``slots`` (``{name: (schema, required)}``, as :func:`S.slot_sets` draws them)."""
    return {"type": "function", "function": {
        "name": name, "description": "Do the thing.",
        "parameters": {"type": "object", "properties": {k: s for k, (s, _) in slots.items()},
                       "required": [k for k, (_, r) in slots.items() if r]},
        **function_extra}}  # fmt: skip


def mcp_tool(name: str, slots: dict[str, tuple[dict[str, Any], bool]], hints: dict[str, Any]) -> dict[str, Any]:
    """The same tool as an MCP ``tools/list`` entry with ``hints`` as its annotations."""
    tool = openai_tool(name, slots)["function"]
    return {"name": name, "description": tool["description"], "inputSchema": tool["parameters"],
            "annotations": hints}  # fmt: skip


def compiled_tiers(name: str, slots: dict[str, tuple[dict[str, Any], bool]], hints: dict[str, Any],
                   sources: Sequence[Any]) -> dict[str, ToolSpec]:  # fmt: skip
    """The tool compiled through every public constructor that can carry it: ``Catalog.from_openai`` (no annotations
    on that wire) and ``Catalog.from_mcp`` (with ``hints``)."""
    (openai,) = list(Catalog.from_openai([openai_tool(name, slots)], sources=list(sources)))
    (mcp,) = list(Catalog.from_mcp({"tools": [mcp_tool(name, slots, hints)]}, sources=list(sources)))
    return {"openai": openai, "mcp": mcp}


slot_dicts = S.slot_sets(declare=False, max_slots=4)
"""Slots, including people refs (``attendees``, ``recipient``) that the invitee rule reads."""


@st.composite
def sources_or_none(draw: st.DrawFn) -> tuple[Any, ...]:
    """Either no sources or the app's registries (``contacts`` provides email and person: the invitee rule)."""
    return S.registries(draw(S.user_values())) if draw(st.booleans()) else ()


def _assert_critical(name: str, slots: dict[str, Any], hints: dict[str, Any], sources: Sequence[Any]) -> None:
    tier, reason = infer_tier(name, annotations=hints)
    assert tier is Tier.CRITICAL, (name, hints, reason)
    for wire, spec in compiled_tiers(name, slots, hints, sources).items():
        assert spec.tier is Tier.CRITICAL, (wire, name, hints, spec.tier_reason)


# ====================================================================================================================
# Rule 5: no known verb → critical
# ====================================================================================================================


@given(unknown_words, word_lists(), st.data(), slot_dicts, annotations(), sources_or_none())
def test_a_name_without_a_known_verb_is_critical(
    verb: str, rest: list[str], data: st.DataObject, slots: dict[str, Any], hints: dict[str, Any],
    sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """SPEC §3.3.2 rule 5 / CHANGELOG 0.2.0 Security: "a tool whose name has no verb jevtools knows is `critical`".
    The leading word is random letters (never a §3.3.2 verb); any words may follow (known verbs after connectors,
    cues, handoff objects), in any casing and separator style, with any MCP annotations except an explicit
    ``readOnlyHint: true`` (which stands in for this default: DECISIONS "§3.3.2 readOnlyHint never lowers the name's
    tier"), with or without people sources
    (the invitee rule). Checked on ``infer_tier`` and on the tier ``Catalog.from_openai``/``from_mcp`` compile."""
    name = data.draw(rendered([verb, *rest]))
    _assert_critical(name, slots, hints, sources)


# ====================================================================================================================
# Rule 3, last paragraph: a money or destructive word anywhere → critical
# ====================================================================================================================


@st.composite
def cue_names(draw: st.DrawFn, *, cues: Sequence[str] = CUES) -> tuple[list[str], str]:
    """``(tokens, cue)``: a leading word that is not a read verb (a write, external or critical verb, or an unknown
    word), any words, and a cue inserted anywhere after the first token or as the first token itself. A cue
    ``transfer`` never shares the name with a handoff object (the handoff exception, tested separately)."""
    lead = draw(st.one_of(st.sampled_from(sorted(KNOWN_VERBS - set(READ_VERBS))), unknown_words))
    rest = draw(word_lists())
    cue = draw(st.sampled_from(cues))
    tokens = [lead, *rest]
    tokens.insert(draw(st.integers(0, len(tokens))), cue)
    if cue == "transfer" or tokens[0] == "transfer":
        tokens = [t for t in tokens if t not in HANDOFF_OBJECTS]
    return tokens, cue


@given(cue_names(), st.data(), slot_dicts, annotations(read_only=True), sources_or_none())
def test_a_money_or_destructive_word_anywhere_is_critical(
    named: tuple[list[str], str], data: st.DataObject, slots: dict[str, Any], hints: dict[str, Any],
    sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """SPEC §3.3.2 rule 3: "Unless the verb is a read verb, a money or destructive word anywhere in the name makes the
    tool `critical`" (CHANGELOG 0.2.0: "regardless of verb", narrowed here by the spec's read-verb exception: the
    leading word is never a read verb). Cue at any position, in any casing and separator style, next to any other
    words, under any annotations (``readOnlyHint: true`` included: it never lowers a cue), with or without people
    sources (a cue is checked before the invitee rule, DECISIONS)."""
    tokens, _ = named
    name = data.draw(rendered(tokens))
    _assert_critical(name, slots, hints, sources)


@given(st.sampled_from(READ_VERBS), word_lists(max_size=3), st.sampled_from(CONNECTORS),
       st.one_of(st.sampled_from(CUES), st.sampled_from(CRITICAL_VERBS)), word_lists(max_size=2), st.data(),
       slot_dicts, annotations(read_only=True), sources_or_none())  # fmt: skip
def test_a_read_verb_does_not_exempt_a_cue_after_a_connector(
    lead: str, middle: list[str], connector: str, cue: str, tail: list[str], data: st.DataObject,
    slots: dict[str, Any], hints: dict[str, Any], sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """SPEC §3.3.2 rule 3: "A read verb does not exempt a name in which such a word follows `and`, `or` or `then`
    (`read_and_purge_queue`)", and a critical verb right after a connector counts (`fetch_and_delete_messages`).
    The handoff exception is kept: a joined ``transfer`` never shares the name with a handoff object."""
    tokens = [lead, *middle, connector, cue, *tail]
    if cue == "transfer":
        tokens = [t for t in tokens if t not in HANDOFF_OBJECTS]
    name = data.draw(rendered(tokens))
    _assert_critical(name, slots, hints, sources)


@given(st.sampled_from(READ_VERBS), st.sampled_from(CONNECTORS), unknown_joined, word_lists(max_size=3), st.data(),
       slot_dicts, annotations(), sources_or_none())  # fmt: skip
def test_a_read_verb_joined_to_an_unknown_verb_is_never_read(
    lead: str, connector: str, joined: str, tail: list[str], data: st.DataObject, slots: dict[str, Any],
    hints: dict[str, Any], sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """DECISIONS "§3.3.2 a read verb joined to a verb jevtools does not know": ``lookup_and_grant_access``,
    ``fetch_and_reset_password``, ``find_and_replace`` were ``read`` (only a known verb after the connector counted),
    so ``Guard`` passed them unchecked. A word right after the read verb's connector is a verb (the read verb has no
    object yet); one jevtools does not know leaves the compound at the fail-safe default, never ``read`` unless a
    ``readOnlyHint: true`` (left out here) or an ``x-jev.risk`` says so. A word of ``JOINED_READS`` is not drawn: it
    keeps the compound a read (``get_and_extract``; the explore run of 2026-12-08 drew it as an unknown word)."""
    name = data.draw(rendered([lead, connector, joined, *tail]))
    tier, reason = infer_tier(name, annotations=hints)
    assert tier is not Tier.READ, (name, hints, reason)
    for wire, spec in compiled_tiers(name, slots, hints, sources).items():
        assert spec.tier is not Tier.READ, (wire, name, hints, spec.tier_reason)


@given(st.sampled_from(sorted(KNOWN_VERBS)), word_lists(max_size=2), st.sampled_from(CONNECTORS),
       st.sampled_from(sorted(KNOWN_VERBS - {"transfer"})), word_lists(max_size=2), st.data(), slot_dicts,
       annotations(read_only=True), sources_or_none())  # fmt: skip
def test_a_compound_name_is_at_least_as_risky_as_its_joined_verb(
    lead: str, middle: list[str], connector: str, joined: str, tail: list[str], data: st.DataObject,
    slots: dict[str, Any], hints: dict[str, Any], sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """SPEC §3.3.2 rule 3: "In a compound name, a verb right after `and`, `or` or `then` counts too, and the higher tier
    wins" (`get_or_create_user` is write). The tier is never below the joined verb's row of the table, nor below the
    leading verb's (``transfer`` with a handoff object is external, so the leading verb's floor is external then)."""
    tokens = [lead, *middle, connector, joined, *tail]
    name = data.draw(rendered(tokens))
    floor = max(VERB_TIER[joined], VERB_TIER[lead])
    if lead == "transfer" and set(tokens) & set(HANDOFF_OBJECTS):
        floor = max(VERB_TIER[joined], Tier.EXTERNAL)
    assert infer_tier(name, annotations=hints)[0] >= floor, name
    for wire, spec in compiled_tiers(name, slots, hints, sources).items():
        assert spec.tier >= floor, (wire, name, spec.tier_reason)


@given(st.sampled_from(PLURAL_NOUNS), st.sampled_from(WRITE_VERBS + EXTERNAL_VERBS), word_lists(max_size=2),
       st.data())  # fmt: skip
def test_plural_money_nouns_are_cues_too(plural: str, lead: str, rest: list[str], data: st.DataObject) -> None:
    """SPEC §3.3.2 rule 3 lists, among the words that make a tool critical, "checkout ... and the plural nouns". The
    code covered ``refunds``, ``payments``, ``deposits`` … but not ``checkouts`` or ``purchases``: ``create_checkouts``
    and ``add_purchases`` inferred ``write`` (execute band open at C ≥ the write threshold while C is uncalibrated).
    Now the plural of every listed word is a cue, behind a write or external verb, in any casing and separator."""
    tokens = [lead, *[w for w in rest if w not in CUES and w not in KNOWN_VERBS and w not in CONNECTORS], plural]
    name = data.draw(rendered(tokens))
    assert infer_tier(name)[0] is Tier.CRITICAL, name


_PER_WORD = settings(max_examples=max(3, settings().max_examples // 10))
"""A tenth of the profile's examples for each word of a parametrized list (6 under ``default``, 150 under
``explore``): enough to vary the casing, separators and position, while every word is tried on every run."""

_TIER_WORDS = frozenset((*CUES, *KNOWN_VERBS, *CONNECTORS, *HANDOFF_OBJECTS))
_PLAIN_FILLER = st.lists(st.one_of(st.sampled_from(FILLER), unknown_words), max_size=3).map(
    lambda ws: [w for w in ws if w not in _TIER_WORDS]
)
"""Words that are neither cues, verbs, connectors nor handoff objects: they change no tier."""


@pytest.mark.parametrize("cue", CUES)
@_PER_WORD
@given(st.sampled_from(WRITE_VERBS + EXTERNAL_VERBS), _PLAIN_FILLER, st.data())
def test_every_listed_money_or_destructive_word_is_a_cue(
    cue: str, lead: str, rest: list[str], data: st.DataObject
) -> None:
    """SPEC §3.3.2 rule 3, word by word: each critical verb, each listed money or destructive word and the plural of
    each makes a write- or external-led name ``critical``, wherever it stands after the verb and in any casing and
    separator style. The leading verb is never read, critical or unknown and nothing else in the name is a cue,
    connector or verb, so the word itself is the only reason the tool can be critical (the reason names it, so a
    name the fail-safe default makes critical does not pass for one the cue does): a word dropped from
    ``CRITICAL_CUES`` fails here on every run (``test_a_money_or_destructive_word_anywhere_is_critical`` samples a
    few dozen of the 56 words per run, so under the derandomized ``default`` profile it can miss one)."""
    tokens = [lead, *rest]
    tokens.insert(data.draw(st.integers(1, len(tokens))), cue)
    name = data.draw(rendered(tokens))
    assert infer_tier(name) == (Tier.CRITICAL, f"name token '{cue}'"), name


@given(st.sampled_from(HANDOFF_OBJECTS), st.sampled_from([c for c in CUES if c != "transfer"]), st.data(),
       slot_dicts, annotations(read_only=True), sources_or_none())  # fmt: skip
def test_a_money_word_next_to_a_handoff_is_still_critical(
    handoff: str, cue: str, data: st.DataObject, slots: dict[str, Any], hints: dict[str, Any],
    sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """SPEC §3.3.2 rule 3: "A handoff `transfer` is not one, but another such word next to it is
    (`transfer_funds_to_agent`)" (DECISIONS: a money word next to a handoff). The handoff object and the cue stand
    anywhere after the leading ``transfer``."""
    rest = [handoff, "to"]
    rest.insert(data.draw(st.integers(0, len(rest))), cue)
    name = data.draw(rendered(["transfer", *rest]))
    _assert_critical(name, slots, hints, sources)


# ====================================================================================================================
# A write verb on money, payees, bank details, credentials, subscriptions, access or ownership → critical
# ====================================================================================================================

SENSITIVE_OBJECT_WORDS = ("gratuity", "payee", "beneficiary", "iban", "bic", "password", "passwd", "passcode",
                          "passphrase", "credential", "apikey", "passkey", "mfa", "otp", "totp", "permission",
                          "privilege", "acl", "ownership")  # fmt: skip
"""Copied from DECISIONS "§3.3.2 a write verb on money, payees, credentials or access is critical" (not imported from
``spec/infer.py``): each, or its regular plural, anywhere after a write verb makes the tool critical (``2fa`` is left
out here: digits glued to a word in camelCase mark no boundary)."""
SENSITIVE_HEAD_WORDS = ("amount", "price", "cost", "total", "fee", "balance", "tip", "bank", "wallet", "secret",
                        "token", "pin", "subscription", "billing", "role", "admin", "collaborator")  # fmt: skip
"""The same entry's head words: critical as the head of the verb's object (last of its phrase, or before the
:data:`HEAD_TRAILERS`), not as a modifier of another noun (``update_bank_holiday``)."""
HEAD_TRAILERS = ("id", "ids", "details", "info", "data", "settings", "config", "method", "methods", "source",
                 "number", "value", "amount", "token")  # fmt: skip
PHRASE_BREAKS = ("to", "for", "from", "on", "in", "at", "by", "with", "into", "via", "per", "as")
SENSITIVE_OBJECT_PAIRS = (("api", "key"), ("ssh", "key"), ("access", "key"), ("private", "key"), ("secret", "key"),
                          ("signing", "key"), ("encryption", "key"), ("api", "token"), ("auth", "token"),
                          ("access", "token"), ("recovery", "email"), ("recovery", "phone"), ("recovery", "code"),
                          ("login", "email"), ("two", "factor"), ("account", "owner"), ("account", "holder"),
                          ("authorized", "user"), ("card", "number"), ("account", "number"), ("routing", "number"),
                          ("sort", "code"), ("bank", "account"), ("wallet", "address"))  # fmt: skip
CREDENTIAL_OBJECTS = ("password", "passwd", "passcode", "passphrase", "credential", "apikey", "passkey", "secret")
"""What an external verb is critical on (``share_password``, ``send_api_key``): a credential leaves through it."""
CREDENTIAL_PAIRS = SENSITIVE_OBJECT_PAIRS[:15]
SENSITIVE_ARGUMENT_WORDS = ("cvv", "cvc", "payee", "beneficiary", "iban", "bic", "password", "passwd", "passcode",
                            "passphrase", "credential", "apikey", "passkey", "mfa", "otp", "totp", "permission",
                            "privilege", "acl", "ownership")  # fmt: skip
SENSITIVE_ARGUMENT_HEADS = ("payment", "payout", "bank", "billing", "secret", "pin", "wallet")
"""The same entry's argument words, anywhere in the argument's name, and its argument heads (``payment_method``,
not ``payment_terms``): the money words, ``token``, ``role``, ``admin`` and ``subscription`` are left out (an
``amount`` argument records a sum; page tokens, attendee roles and webhook subscriptions are plain)."""
_SENSITIVE = frozenset((*SENSITIVE_OBJECT_WORDS, *SENSITIVE_HEAD_WORDS, *SENSITIVE_ARGUMENT_HEADS,
                        *map(_plural, (*SENSITIVE_OBJECT_WORDS, *SENSITIVE_HEAD_WORDS)), *HEAD_TRAILERS,
                        *PHRASE_BREAKS, *(w for pair in SENSITIVE_OBJECT_PAIRS for w in pair)))  # fmt: skip
_NEUTRAL_FILLER = _PLAIN_FILLER.map(lambda ws: [w for w in ws if w not in _SENSITIVE])
"""Plain filler that names nothing sensitive either, and holds no trailer or preposition: the inserted words are the
only reason to be critical."""


@st.composite
def sensitive_objects(draw: st.DrawFn, rest: list[str]) -> list[str]:
    """``rest`` (the words after the verb) with a sensitive object put in: a word (or its plural) or a pair anywhere,
    or a head word last, or before trailers, or before a preposition and more words."""
    tokens = list(rest)
    kind = draw(st.sampled_from(["word", "pair", "head"]))
    if kind == "head":
        word = draw(st.sampled_from(SENSITIVE_HEAD_WORDS))
        head = [_plural(word) if draw(st.booleans()) else word]
        after = draw(st.one_of(st.lists(st.sampled_from(HEAD_TRAILERS), max_size=2),
                               st.tuples(st.sampled_from(PHRASE_BREAKS), _NEUTRAL_FILLER).map(
                                   lambda t: [t[0], *t[1]])))  # fmt: skip
        return [*tokens, *head, *after]
    if kind == "pair":
        obj = list(draw(st.sampled_from(SENSITIVE_OBJECT_PAIRS)))
    else:
        word = draw(st.sampled_from(SENSITIVE_OBJECT_WORDS))
        obj = [_plural(word) if draw(st.booleans()) else word]
    at = draw(st.integers(0, len(tokens)))
    tokens[at:at] = obj
    return tokens


@given(st.sampled_from(WRITE_VERBS), _NEUTRAL_FILLER, st.data(), slot_dicts, annotations(read_only=True),
       sources_or_none())  # fmt: skip
def test_a_write_verb_on_a_sensitive_object_is_critical(
    verb: str, rest: list[str], data: st.DataObject, slots: dict[str, Any], hints: dict[str, Any],
    sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """DECISIONS "§3.3.2 a write verb on money, payees, credentials or access is critical" (THREAT_MODEL A4 residual
    "known write verbs are taken at their word": ``set_payee``, ``update_password``, ``create_api_key`` were write).
    A write-led name with the word or pair anywhere after the verb, or a head word as the head of the verb's object
    (``set_price``, ``update_bank_details``, ``set_price_for_x``), in any casing and separator style, beside plain
    filler, under any annotations (``readOnlyHint: true`` included: it never lowers the name's tier), with or without
    people sources: critical on ``infer_tier`` and on the tier both wires compile. The reason names the object."""
    tokens = [verb, *data.draw(sensitive_objects(rest))]
    name = data.draw(rendered(tokens))
    tier, reason = infer_tier(name)
    assert tier is Tier.CRITICAL and "+ object" in reason, (name, reason)
    _assert_critical(name, slots, hints, sources)


@st.composite
def credential_objects(draw: st.DrawFn) -> list[str]:
    if draw(st.booleans()):
        return list(draw(st.sampled_from(CREDENTIAL_PAIRS)))
    word = draw(st.sampled_from(CREDENTIAL_OBJECTS))
    return [_plural(word) if draw(st.booleans()) else word]


@given(st.sampled_from(EXTERNAL_VERBS), _NEUTRAL_FILLER, credential_objects(), st.data(), slot_dicts,
       annotations(read_only=True), sources_or_none())  # fmt: skip
def test_an_external_verb_on_a_credential_is_critical(
    verb: str, rest: list[str], obj: list[str], data: st.DataObject, slots: dict[str, Any], hints: dict[str, Any],
    sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """Second review of the same entry: ``share_password``, ``send_api_key`` and ``share_credentials`` stayed external
    (the rule fired only after a write verb). An external-led name with a credential word or pair anywhere after the
    verb is critical on ``infer_tier`` and on both wires, under any annotations."""
    tokens = [verb, *rest]
    at = data.draw(st.integers(1, len(tokens)))
    tokens[at:at] = obj
    name = data.draw(rendered(tokens))
    tier, reason = infer_tier(name)
    assert tier is Tier.CRITICAL and "+ object" in reason, (name, reason)
    _assert_critical(name, slots, hints, sources)


@st.composite
def sensitive_arguments(draw: st.DrawFn) -> tuple[str, dict[str, Any]]:
    """``(name, schema)`` of an argument that names a payment, a payee, bank or card details, a credential, a
    subscription, access or ownership, alone or with a suffix, at the top level or as a field of a record."""
    kind = draw(st.sampled_from(["word", "pair", "head"]))
    if kind == "pair":
        words = list(draw(st.sampled_from(SENSITIVE_OBJECT_PAIRS)))
    elif kind == "word":
        words = [draw(st.sampled_from(SENSITIVE_ARGUMENT_WORDS))]
    else:
        words = [draw(st.sampled_from(SENSITIVE_ARGUMENT_HEADS))]
    suffixes = ["id", "method", "details", "info"] + (["name"] if kind != "head" else [])
    words += draw(st.lists(st.sampled_from(suffixes), max_size=1))
    name = draw(st.sampled_from([STYLES["snake"], STYLES["camel"]]))(words)
    leaf: dict[str, Any] = {"type": "string", "description": "A value"}
    if draw(st.booleans()):
        return name, leaf
    return "details", {"type": "object", "description": "Details", "properties": {name: leaf, "note": dict(leaf)}}


@given(st.sampled_from(WRITE_VERBS), _NEUTRAL_FILLER, sensitive_arguments(), st.data(), slot_dicts,
       annotations(read_only=True), sources_or_none())  # fmt: skip
def test_a_write_tool_with_a_sensitive_argument_is_critical(
    verb: str, rest: list[str], argument: tuple[str, dict[str, Any]], data: st.DataObject, slots: dict[str, Any],
    hints: dict[str, Any], sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """DECISIONS "§3.3.2 a write verb on money, payees, credentials or access is critical", the argument half
    (``book_flight(payment_method)``, ``create_user(password)``, ``add_member(permissions)``): a write-led name whose
    tool takes such an argument, at the top level or in a record, beside any drawn slots, under any annotations, is
    critical on both wires. A ``role``, ``admin`` or ``collaborator`` argument is not such an argument
    (``create_user(admin)`` stays ``write``, pinned in ``tests/unit/test_infer.py``)."""
    key, schema = argument
    name = data.draw(rendered([verb, *rest]))
    slots = {**slots, key: (schema, data.draw(st.booleans()))}
    for wire, spec in compiled_tiers(name, slots, hints, sources).items():
        assert spec.tier is Tier.CRITICAL, (wire, name, key, hints, spec.tier_reason)
        inferred, reason = infer_tier(name, annotations=hints if wire == "mcp" else None, slots=spec.slots,
                                      sources=sources)  # fmt: skip
        assert inferred is Tier.CRITICAL, (wire, name, key, reason)


# ====================================================================================================================
# Rule 4: the invitee rule. A write tool over people is external
# ====================================================================================================================

_EMAIL = {"type": "string", "format": "email", "description": "An email address"}
PEOPLE_BY_FORMAT: dict[str, dict[str, Any]] = {
    "invitee": dict(_EMAIL),
    "cc": {"type": "array", "description": "Copied", "items": dict(_EMAIL)},
    "details": {"type": "object", "description": "Details", "properties": {"contact_email": dict(_EMAIL)}},
    "maybe_guest": {"anyOf": [dict(_EMAIL), {"type": "null"}], "description": "A guest, if any"},
}
"""Slots over people by ``format: email``: top level, list items, a record field, a nullable union."""
PEOPLE_BY_SOURCE: dict[str, dict[str, Any]] = {
    "approver": {"type": "string", "description": "Who approves", "x-jev": {"source": "contacts"}},
    "owners": {"type": "array", "description": "Who owns it", "items": {"type": "string"},
               "x-jev": {"source": "contacts"}},
    "watcher": {"type": "string", "description": "Who watches", "x-jev": {"kind": "ref", "source": "contacts"}},
}  # fmt: skip
"""Slots over people by a declared source that provides ``email`` and ``person`` (``contacts`` of
:func:`S.registries`): a people source only when it is registered with the catalog."""


@given(
    st.sampled_from(WRITE_VERBS), word_lists(), st.data(), slot_dicts, annotations(read_only=True), sources_or_none()
)
def test_a_write_tool_over_people_is_at_least_external(
    verb: str, rest: list[str], data: st.DataObject, slots: dict[str, Any], hints: dict[str, Any],
    sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """SPEC §3.3.2 rule 4: "A `write`-tier tool that has a `ref` or `list[ref]` slot over people (a source that
    provides `email` or `person`, or `format: email`) is raised to `external`, because it notifies them" (SPEC
    Appendix A: "create_event auto-executes invitations"). A write-led name with any words after it, in any style,
    plus one or more people slots (``format: email`` anywhere a slot can be; or a declared people source when the
    catalog has it) beside other drawn slots, under any annotations (``readOnlyHint: true`` included): the compiled
    tier is never below external, on ``Catalog.from_openai``/``from_mcp`` and on ``infer_tier`` with the compiled
    slots."""
    pool = sorted(PEOPLE_BY_FORMAT) + (sorted(PEOPLE_BY_SOURCE) if sources else [])
    people = data.draw(st.lists(st.sampled_from(pool), min_size=1, max_size=2, unique=True))
    slots = {**slots, **{k: (json.loads(json.dumps({**PEOPLE_BY_FORMAT, **PEOPLE_BY_SOURCE}[k])), data.draw(
        st.booleans())) for k in people}}  # fmt: skip
    name = data.draw(rendered([verb, *rest]))
    for wire, spec in compiled_tiers(name, slots, hints, sources).items():
        assert spec.tier >= Tier.EXTERNAL, (wire, name, people, spec.tier, spec.tier_reason)
        inferred, reason = infer_tier(name, annotations=hints if wire == "mcp" else None, slots=spec.slots,
                                      sources=sources)  # fmt: skip
        assert inferred >= Tier.EXTERNAL, (wire, name, people, reason)


# ====================================================================================================================
# Rule 2: annotations. openWorldHint is a floor; destructiveHint is critical; implicit defaults count for nothing
# ====================================================================================================================


@st.composite
def any_names(draw: st.DrawFn) -> str:
    """Any name: a known or unknown leading word and any words after it, in any style."""
    lead = draw(st.one_of(st.sampled_from(sorted(KNOWN_VERBS)), unknown_words))
    return draw(rendered([lead, *draw(word_lists())]))


@given(any_names(), slot_dicts, annotations(), sources_or_none())
def test_open_world_hint_never_lowers_a_tier(
    name: str, slots: dict[str, Any], hints: dict[str, Any], sources: tuple[Any, ...]
) -> None:
    """SPEC §3.3.2 rule 2 (amended): `openWorldHint: true` is "external at least: rules 3–5 still apply, and a higher
    tier they give wins"; CHANGELOG 0.2.0: "`openWorldHint` no longer lowers a tool to external". Compared with the
    same tool without the hint (and with it ``false`` or ``None``, which count for nothing), the tier never drops,
    and with it the tier is at least external. Checked on ``infer_tier`` and ``Catalog.from_mcp``."""
    base = {k: v for k, v in hints.items() if k != "openWorldHint"}
    without, _ = infer_tier(name, annotations=base, slots=_slot_specs(slots, sources), sources=sources)
    raised, _ = infer_tier(name, annotations={**base, "openWorldHint": True},
                           slots=_slot_specs(slots, sources), sources=sources)  # fmt: skip
    assert raised >= without and raised >= Tier.EXTERNAL, (name, base)
    for implicit in (False, None):
        same, _ = infer_tier(name, annotations={**base, "openWorldHint": implicit},
                             slots=_slot_specs(slots, sources), sources=sources)  # fmt: skip
        assert same is without, (name, implicit)
    with_hint = next(iter(Catalog.from_mcp([mcp_tool(name, slots, {**base, "openWorldHint": True})],
                                           sources=list(sources)))).tier  # fmt: skip
    without_hint = next(iter(Catalog.from_mcp([mcp_tool(name, slots, base)], sources=list(sources)))).tier
    assert with_hint >= without_hint and with_hint >= Tier.EXTERNAL, (name, base)


def _slot_specs(slots: dict[str, Any], sources: Sequence[Any]) -> list[Any]:
    """The compiled slots of the tool (what ``Catalog`` hands ``infer_tier`` for the invitee rule)."""
    (spec,) = list(Catalog.from_openai([openai_tool("frobnicate", slots)], sources=list(sources)))
    return list(spec.slots)


@given(any_names(), slot_dicts, annotations(read_only=True, destructive=True), sources_or_none())
def test_destructive_hint_is_critical(
    name: str, slots: dict[str, Any], hints: dict[str, Any], sources: tuple[Any, ...]
) -> None:
    """SPEC §3.3.2 rule 2: an explicit `destructiveHint: true` is `critical`, whatever the name says, and beside
    ``readOnlyHint: true`` too: the stricter of the two wins (DECISIONS "§3.3.2 readOnlyHint never lowers the name's
    tier", which reverses the table order that ranked ``readOnlyHint`` first)."""
    assert infer_tier(name, annotations=hints)[0] is Tier.CRITICAL
    (spec,) = list(Catalog.from_mcp([mcp_tool(name, slots, hints)], sources=list(sources)))
    assert spec.tier is Tier.CRITICAL, (name, hints, spec.tier_reason)


@given(any_names(), slot_dicts, sources_or_none(), st.data())
def test_implicit_mcp_defaults_count_for_nothing(
    name: str, slots: dict[str, Any], sources: tuple[Any, ...], data: st.DataObject
) -> None:
    """SPEC §3.3.2 rule 2: "MCP annotations, counted only when explicitly present. The MCP spec's implicit defaults
    (`destructiveHint: true`, `openWorldHint: true`) are ignored." A hint that is absent or ``None`` changes nothing:
    the compiled MCP tool has the tier of the same tool with no annotations (and of the OpenAI tool)."""
    hints = {k: None for k in data.draw(st.lists(st.sampled_from(
        ["readOnlyHint", "destructiveHint", "openWorldHint", "idempotentHint"]), unique=True))}  # fmt: skip
    (bare,) = list(Catalog.from_openai([openai_tool(name, slots)], sources=list(sources)))
    (mcp,) = list(Catalog.from_mcp([mcp_tool(name, slots, hints)], sources=list(sources)))
    assert mcp.tier is bare.tier, (name, hints)


@given(any_names(), slot_dicts, annotations(), sources_or_none())
def test_read_only_hint_never_lowers_the_name_tier(
    name: str, slots: dict[str, Any], hints: dict[str, Any], sources: tuple[Any, ...]
) -> None:
    """DECISIONS "§3.3.2 readOnlyHint never lowers the name's tier" (THREAT_MODEL A4 residual "readOnlyHint honoured
    before the verb"): with an explicit ``readOnlyHint: true`` the tier is never below what the name gives (under
    the same ``destructiveHint``), unless the name alone gives only the fail-safe default (no known verb, no cue), for
    which the hint stands in (when no word of the name is a known verb either). ``openWorldHint`` beside it is left
    out of the comparison: a read the hint agrees with
    stays ``read``, as before. Checked on ``infer_tier`` with the compiled slots and on ``Catalog.from_mcp``."""
    base = {k: v for k, v in hints.items() if k not in ("readOnlyHint", "openWorldHint")}
    specs = _slot_specs(slots, sources)
    named, reason = infer_tier(name, annotations=base, slots=specs, sources=sources)
    marked, marked_reason = infer_tier(name, annotations={**hints, "readOnlyHint": True}, slots=specs, sources=sources)
    if reason == FAIL_SAFE:
        # the hint stands in for the default only when no word of the name is a known verb; a verb behind a prefix
        # decides (test_read_only_hint_never_lowers_a_verb_behind_a_prefix)
        if not set(name_tokens(name)) & KNOWN_VERBS:
            assert marked is Tier.READ, (name, hints, marked_reason)
        return
    assert marked >= named, (name, hints, reason, marked_reason)
    (spec,) = list(Catalog.from_mcp([mcp_tool(name, slots, {**hints, "readOnlyHint": True})], sources=list(sources)))
    (bare,) = list(Catalog.from_mcp([mcp_tool(name, slots, base)], sources=list(sources)))
    assert spec.tier >= bare.tier, (name, hints, spec.tier_reason, bare.tier_reason)


prefix_words = unknown_words.filter(lambda w: w not in _TIER_WORDS and w not in _SENSITIVE)
"""A server prefix: random letters that are no verb, cue, connector, handoff object or sensitive word."""


@given(st.lists(prefix_words, min_size=1, max_size=2), st.sampled_from(sorted(KNOWN_VERBS)), _NEUTRAL_FILLER,
       st.data(), slot_dicts, annotations(), sources_or_none())  # fmt: skip
def test_read_only_hint_never_lowers_a_verb_behind_a_prefix(
    prefix: list[str], verb: str, rest: list[str], data: st.DataObject, slots: dict[str, Any],
    hints: dict[str, Any], sources: tuple[Any, ...],
) -> None:  # fmt: skip
    """Second review of DECISIONS "§3.3.2 readOnlyHint never lowers the name's tier": ``gmail_send_email``,
    ``slack_post_message`` and ``bank_update_payee`` marked read-only were ``read`` (the leading word is no verb, so
    the name gave only the fail-safe default the hint stood in for), and Guard let them through unchecked. A server
    prefix (one or two unknown words, in any style) before a known verb and its object: with ``readOnlyHint: true``
    the tier is never below the tier of the same name without the prefix (and without the hint), on ``infer_tier``
    with the compiled slots and on ``Catalog.from_mcp``."""
    name = data.draw(rendered([*prefix, verb, *rest]))
    bare = "_".join([verb, *rest])
    specs = _slot_specs(slots, sources)
    base = {k: v for k, v in hints.items() if k not in ("readOnlyHint", "openWorldHint")}
    unprefixed, reason = infer_tier(bare, annotations=base, slots=specs, sources=sources)
    marked = {**hints, "readOnlyHint": True}
    tier, marked_reason = infer_tier(name, annotations=marked, slots=specs, sources=sources)
    assert tier >= unprefixed, (name, hints, reason, marked_reason)
    (spec,) = list(Catalog.from_mcp([mcp_tool(name, slots, marked)], sources=list(sources)))
    assert spec.tier >= unprefixed, (name, hints, reason, spec.tier_reason)


# ====================================================================================================================
# Rule 1: a declared x-jev.risk is honoured, in every layer, over every annotation and name
# ====================================================================================================================

RISKS = [t.value for t in Tier]


@st.composite
def risk_layers(draw: st.DrawFn, wire: str) -> dict[str, str]:
    """A non-empty set of layers declaring a risk each, for ``wire`` ``openai`` (``function["x-jev"]``,
    ``parameters["x-jev"]``), ``mcp`` (``_meta["x-jev"]``, ``inputSchema["x-jev"]``) or ``callable``
    (``@jt.tool(risk=...)``), plus a sidecar and ``jt.hints``."""
    inline = {"openai": ["function", "root"], "mcp": ["meta", "root"], "callable": ["decorator"]}[wire]
    layers = draw(st.lists(st.sampled_from([*inline, "sidecar", "hints"]), min_size=1, unique=True))
    return {layer: draw(st.sampled_from(RISKS)) for layer in layers}


def _layered_catalog(wire: str, name: str, slots: dict[str, Any], hints: dict[str, Any],
                     layers: dict[str, str]) -> Catalog:  # fmt: skip
    sidecar = {name: {"risk": layers["sidecar"]}} if "sidecar" in layers else None
    extra = jt.hints({name: {"risk": layers["hints"]}}) if "hints" in layers else None
    if wire == "callable":

        def fn(note: str, amount: float) -> None:  # noqa: ARG001
            """Do the thing."""

        kwargs = {"risk": layers["decorator"]} if "decorator" in layers else {}
        return Catalog.from_callables([jt.tool(name=name, **kwargs)(fn)], sidecar=sidecar, hints=extra)
    if wire == "openai":
        tool = openai_tool(name, slots)
        if "function" in layers:
            tool["function"]["x-jev"] = {"risk": layers["function"]}
        if "root" in layers:
            tool["function"]["parameters"]["x-jev"] = {"risk": layers["root"]}
        return Catalog.from_openai([tool], sidecar=sidecar, hints=extra)
    tool = mcp_tool(name, slots, hints)
    if "meta" in layers:
        tool["_meta"] = {"x-jev": {"risk": layers["meta"]}}
    if "root" in layers:
        tool["inputSchema"]["x-jev"] = {"risk": layers["root"]}
    return Catalog.from_mcp([tool], sidecar=sidecar, hints=extra)


@given(st.sampled_from(["openai", "mcp", "callable"]).flatmap(lambda w: st.tuples(st.just(w), risk_layers(w))),
       any_names(), slot_dicts, annotations(read_only=True))  # fmt: skip
def test_a_declared_risk_is_honoured_in_every_layer(
    wired: tuple[str, dict[str, str]], name: str, slots: dict[str, Any], hints: dict[str, Any]
) -> None:
    """SPEC §3.3.2 rule 1: `x-jev.risk` comes first, before annotations (``readOnlyHint`` and ``destructiveHint``
    included) and the name. Declared in any layer SPEC §3.2 lists (inline on the tool, MCP ``_meta``, a sidecar or
    ``jt.hints``; ``@jt.tool(risk=...)`` counts as inline, DECISIONS §3.2), the compiled tier is a declared value, and
    it is the value of the highest-ranking layer present (inline > ``_meta`` > sidecar/hints; ``hints`` over the
    sidecar it extends). The OpenAI function and parameters root are one inline layer (SPEC §3.2): declaring two
    different risks there is a ``CatalogError``, so neither is dropped."""
    wire, layers = wired
    if wire == "openai" and layers.get("function", layers.get("root")) != layers.get("root", layers.get("function")):
        with pytest.raises(CatalogError, match=r"'risk'.*parameters\['x-jev'\].*function\['x-jev'\]"):
            _layered_catalog(wire, name, slots, hints, layers)
        return
    (spec,) = list(_layered_catalog(wire, name, slots, hints, layers))
    assert spec.tier_reason == "x-jev.risk", (layers, spec.tier_reason)
    for rank in (["function", "root", "decorator"], ["meta"], ["hints"], ["sidecar"]):
        present = [layers[layer] for layer in rank if layer in layers]
        if present:
            assert spec.tier.value in present, (layers, spec.tier)
            break


# ====================================================================================================================
# Unknown x-jev keys are an error; known keys are never dropped
# ====================================================================================================================

_STR = {"type": "string", "description": "A value"}


def base_parameters() -> dict[str, Any]:
    """A schema with every place SPEC §3.2 and DECISIONS §3.2 address a parameter: a property ``p``, a record field
    ``r.c``, list items ``l[]`` and their field ``l[].f``, a nullable union ``u``, a ``$ref`` ``d``, and ``$ref``
    whose siblings redeclare the target's ``items`` (``e[]``) or ``properties`` (``o.c``), which apply together with
    the target (JSON Schema 2019-09)."""
    return {
        "type": "object",
        "$defs": {"D": dict(_STR), "E": {"type": "array", "description": "A list", "items": dict(_STR)},
                  "O": {"type": "object", "description": "A record", "properties": {"c": dict(_STR)}}},
        "properties": {
            "p": dict(_STR),
            "r": {"type": "object", "description": "A record", "properties": {"c": dict(_STR)}},
            "l": {"type": "array", "description": "A list", "items": {"type": "object", "properties": {
                "f": dict(_STR)}}},
            "u": {"anyOf": [dict(_STR), {"type": "null"}], "description": "Maybe a value"},
            "d": {"$ref": "#/$defs/D"},
            "e": {"$ref": "#/$defs/E", "items": {"type": "string"}},
            "o": {"$ref": "#/$defs/O", "properties": {"c": {"type": "string"}}},
        },
    }  # fmt: skip


PARAM_PATHS = ("p", "r", "r.c", "l", "l[]", "l[].f", "u", "d", "e[]", "o.c")


def _schema_at(parameters: dict[str, Any], path: str, *, variant: int) -> dict[str, Any]:
    """The inline schema that carries ``path``'s ``x-jev`` (``variant`` picks the union branch over the union itself,
    and the ``$ref`` target over the ``$ref`` site or the sub-schema its sibling redeclares)."""
    props = parameters["properties"]
    if path == "u":
        return props["u"]["anyOf"][0] if variant % 2 else props["u"]
    if path == "d":
        return parameters["$defs"]["D"] if variant % 2 else props["d"]
    if path == "e[]":
        return (parameters["$defs"]["E"] if variant % 2 else props["e"])["items"]
    if path == "o.c":
        return (parameters["$defs"]["O"] if variant % 2 else props["o"])["properties"]["c"]
    head, _, field = path.partition(".")
    node = props[head.removesuffix("[]")]
    if head.endswith("[]"):
        node = node["items"]
    return node["properties"][field] if field else node


TOOL_LOCATIONS = {
    "openai": ("function", "root", "wrapper", "sidecar", "hints", "decorator"),
    "mcp": ("meta", "root", "sidecar", "hints"),
}
PARAM_LOCATIONS = {"openai": ("inline", "sidecar", "hints"), "mcp": ("inline", "meta", "sidecar", "hints")}


@st.composite
def unknown_keys(draw: st.DrawFn, level: str) -> str:
    """A key that is not an ``x-jev`` key of ``level`` (``tool`` or ``param``): a key of the other level, a near miss
    of a real one (case, plural, dash, prefix) or a random identifier."""
    own, other = (TOOL_KEYS, PARAM_KEYS) if level == "tool" else (PARAM_KEYS, TOOL_KEYS)
    near = st.sampled_from(sorted(own)).flatmap(lambda k: st.sampled_from(
        [k.upper(), _cap(k), k + "s", k.replace("_", "-") + "-", "x-" + k, k + "_", "_" + k]))  # fmt: skip
    key = draw(st.one_of(st.sampled_from(sorted(other - own)), near,
                         st.from_regex(r"[a-z][a-zA-Z_]{0,14}", fullmatch=True)))  # fmt: skip
    assume(key not in own)
    return key


json_scalars = st.one_of(st.none(), st.booleans(), st.integers(-5, 5), st.sampled_from(["contacts", "x", "read"]))


def _with_xjev(wire: str, level: str, location: str, path: str, variant: int, xjev: dict[str, Any],
               name: str = "update_note") -> tuple[Any, Sidecar | None]:  # fmt: skip
    """A tool of ``wire`` with ``xjev`` placed at ``location`` (tool level) or at ``path`` via ``location`` (param
    level), and the sidecar (sidecar and hints both become one) that carries it when the location is one."""
    parameters = base_parameters()
    sidecar: Sidecar | None = None
    key = name if level == "tool" else f"{name}.{path}"
    if location in ("sidecar", "hints"):
        sidecar = parse_sidecar({key: xjev}) if location == "sidecar" else jt.hints({key: xjev})
    elif level == "param" and location == "inline":
        _schema_at(parameters, path, variant=variant)["x-jev"] = xjev
    elif location == "root":
        parameters["x-jev"] = xjev
    if wire == "openai" and location == "decorator":

        def fn(note: str) -> None:  # noqa: ARG001
            """Update a note."""

        return jt.tool(name=name, **xjev)(fn), sidecar
    if wire == "openai":
        function: dict[str, Any] = {"name": name, "description": "Update a note.", "parameters": parameters}
        tool: dict[str, Any] = {"type": "function", "function": function}
        if location == "function":
            function["x-jev"] = xjev
        if location == "wrapper":
            tool["x-jev"] = xjev
        return tool, sidecar
    mcp: dict[str, Any] = {"name": name, "description": "Update a note.", "inputSchema": parameters}
    if location == "meta":
        mcp["_meta"] = {"x-jev": xjev if level == "tool" else {"properties": {path: xjev}}}
    return mcp, sidecar


@st.composite
def misplaced_keys(draw: st.DrawFn) -> tuple[str, str, str, str, int, str, dict[str, Any]]:
    """``(wire, level, location, path, variant, unknown key, x-jev)``: one unknown key, with or without valid keys
    beside it, at one of the places the docs let ``x-jev`` live."""
    wire = draw(st.sampled_from(["openai", "mcp"]))
    level = draw(st.sampled_from(["tool", "param"]))
    location = draw(st.sampled_from((TOOL_LOCATIONS if level == "tool" else PARAM_LOCATIONS)[wire]))
    path = draw(st.sampled_from(PARAM_PATHS))
    key = draw(unknown_keys(level))
    valid = {"intent": "update a note"} if level == "tool" else {"noun": "the value"}
    xjev = {**(valid if draw(st.booleans()) else {}), key: draw(json_scalars)}
    return wire, level, location, path, draw(st.integers(0, 1)), key, xjev


@given(misplaced_keys())
def test_an_unknown_x_jev_key_is_an_error_wherever_it_is_declared(
    case: tuple[str, str, str, str, int, str, dict[str, Any]],
) -> None:
    """SPEC §3.2: "Unknown `x-jev` keys are an error, raised by `jevtools lint` and at `Catalog` construction" (README:
    "Unknown keys are an error"). For every place the docs let ``x-jev`` live (inline on the tool, the parameters'
    root, a property, a record field, list items and their fields, a union branch, a ``$ref`` target, MCP ``_meta``
    and its ``properties``, a sidecar, ``jt.hints``, ``@jt.tool``) and any unknown key (another level's key, a near
    miss of a real one, a random identifier): ``Catalog.from_openai``/``from_mcp`` raise ``CatalogError``, and
    ``jt.lint`` returns an ERROR naming the key instead of raising."""
    wire, level, location, path, variant, key, xjev = case
    if location == "decorator":  # ``@jt.tool`` validates its keys when it decorates
        with pytest.raises(CatalogError):
            _with_xjev(wire, level, location, path, variant, xjev)
        return
    tool, sidecar = _with_xjev(wire, level, location, path, variant, xjev)
    with pytest.raises(CatalogError):
        Catalog.from_any([tool], sidecar=sidecar)
    report = jt.lint([tool], sidecar=sidecar)
    errors = [f for f in report.findings if f.status == "ERROR"]
    assert not report.ok and any(key in f.message or key in f.name for f in errors), report.render()


@st.composite
def known_declarations(draw: st.DrawFn) -> tuple[str, str, str, str, int, dict[str, Any]]:
    """``(wire, level, location, path, variant, x-jev)``: valid keys with values at one place the docs list."""
    wire = draw(st.sampled_from(["openai", "mcp"]))
    level = draw(st.sampled_from(["tool", "param"]))
    location = draw(st.sampled_from((TOOL_LOCATIONS if level == "tool" else PARAM_LOCATIONS)[wire]))
    if level == "tool":
        candidates = {"risk": st.sampled_from(RISKS), "intent": st.sampled_from(["update a note", "edit it"]),
                      "noun": st.just("note"), "confirm": st.sampled_from(["auto", "always"]),
                      "idempotent": st.booleans(), "speculate": st.sampled_from(["auto", "always", "never"]),
                      "joint_max": st.integers(1, 9), "aliases": st.just(["edit_note"])}  # fmt: skip
    else:
        candidates = {"noun": st.just("the value"), "ask": st.just("Which value?"),
                      "stakes": st.sampled_from(["identity", "content", "cosmetic"]), "speculate": st.booleans(),
                      "fallback": st.sampled_from(["ask", "fail"]), "unit": st.just("minute"),
                      "tolerant": st.booleans()}  # fmt: skip
    keys = draw(st.lists(st.sampled_from(sorted(candidates)), min_size=1, max_size=3, unique=True))
    return (wire, level, location, draw(st.sampled_from(PARAM_PATHS)), draw(st.integers(0, 1)),
            {k: draw(candidates[k]) for k in keys})  # fmt: skip


@given(known_declarations())
@example(("openai", "param", "inline", "e[]", 1, {"noun": "the value"}))  # a sibling items replaced the target's
@example(("mcp", "param", "inline", "o.c", 1, {"stakes": "identity"}))  # a sibling properties replaced the target's
def test_a_known_x_jev_key_is_never_dropped(case: tuple[str, str, str, str, int, dict[str, Any]]) -> None:
    """SPEC §3.2 (every key has a meaning in every layer it may live in): a valid declaration is never dropped or
    renamed on the way to the compiled tool. Whatever place carries it, the compiled ``ToolSpec.xjev`` (tool level)
    or the ``SlotSpec.xjev`` at that path (parameter level) declares exactly those keys and values, and a declared
    ``risk`` is the tier."""
    wire, level, location, path, variant, xjev = case
    tool, sidecar = _with_xjev(wire, level, location, path, variant, xjev)
    (spec,) = list(Catalog.from_any([tool], sidecar=sidecar))
    if level == "tool":
        declared = spec.xjev.declared()
        if "risk" in xjev:
            assert spec.tier.value == xjev["risk"] and spec.tier_reason == "x-jev.risk"
    else:
        (slot,) = [s for s in spec.walk() if s.key == path]
        declared = slot.xjev.declared()
    assert {k: declared.get(k) for k in xjev} == xjev, (location, path, declared)


SUBSCHEMA_HOLDERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "additionalProperties": lambda sub: {"type": "object", "additionalProperties": sub},
    "patternProperties": lambda sub: {"type": "object", "patternProperties": {"^x": sub}},
    "prefixItems": lambda sub: {"type": "array", "prefixItems": [sub]},
    "items_list": lambda sub: {"type": "array", "items": [sub]},
    "additionalItems": lambda sub: {"type": "array", "items": [dict(_STR)], "additionalItems": sub},
    "contains": lambda sub: {"type": "array", "items": dict(_STR), "contains": sub},
    "not": lambda sub: {"type": "string", "not": sub},
    "if": lambda sub: {"type": "string", "if": sub, "then": {"minLength": 1}},
    "then": lambda sub: {"type": "string", "if": {"minLength": 1}, "then": sub},
    "else": lambda sub: {"type": "string", "if": {"minLength": 1}, "else": sub},
    "dependentSchemas": lambda sub: {"type": "object", "dependentSchemas": {"a": sub}},
    "dependencies": lambda sub: {"type": "object", "dependencies": {"a": sub}},
    "propertyNames": lambda sub: {"type": "object", "propertyNames": sub},
    "unevaluatedProperties": lambda sub: {"type": "object", "unevaluatedProperties": sub},
    "unevaluatedItems": lambda sub: {"type": "array", "unevaluatedItems": sub},
    "contentSchema": lambda sub: {"type": "string", "contentSchema": sub},
    "$defs": lambda sub: {"type": "string", "$defs": {"E": sub}},
    "definitions": lambda sub: {"type": "string", "definitions": {"E": sub}},
    "components": lambda sub: {"type": "string", "components": {"schemas": {"E": sub}}},
    "x-extension": lambda sub: {"type": "string", "x-ext": [{"schema": sub}]},
}
"""Every JSON Schema keyword whose value is (or holds) a sub-schema that is not a ``properties`` entry, a
schema-valued ``items`` or a union branch, and keys that are no keyword (OpenAPI ``components``, an ``x-*``
extension), applied to a property ``meta``."""


@given(st.sampled_from(sorted(PARAM_KEYS)).flatmap(lambda k: st.just(k + "x")), json_scalars,
       st.sampled_from(sorted(SUBSCHEMA_HOLDERS)), st.booleans())  # fmt: skip
def test_an_unknown_key_in_any_sub_schema_is_an_error(key: str, value: Any, where: str, nested: bool) -> None:
    """SPEC §3.2: "Unknown `x-jev` keys are an error, raised by `jevtools lint` and at `Catalog` construction", with no
    exception for where in the schema they sit. ``strip_xjev`` removes ``x-jev`` from every sub-schema before the
    schema is forwarded, but ``collect_inline`` (catalog and lint pre-scan) walked only ``properties``, ``items`` (a
    schema) and the combinators, so a typo under ``additionalProperties``, ``patternProperties``, ``prefixItems`` or a
    tuple ``items`` was stripped silently: the catalog compiled and lint reported nothing. For every sub-schema keyword
    JSON Schema has (directly, or under a ``properties`` entry inside it): ``CatalogError``, and lint names the key."""
    sub: dict[str, Any] = {"type": "string", "x-jev": {key: value}}
    if nested:
        sub = {"type": "object", "properties": {"q": sub}}
    meta = {**SUBSCHEMA_HOLDERS[where](sub), "description": "Extra"}
    tool = {"type": "function", "function": {"name": "update_note", "description": "Update a note.", "parameters": {
        "type": "object", "properties": {"meta": meta}}}}  # fmt: skip
    with pytest.raises(CatalogError):
        Catalog.from_openai([tool])
    report = jt.lint([tool])
    errors = [f for f in report.findings if f.status == "ERROR"]
    assert not report.ok and any(key in f.message or key in f.name for f in errors), report.render()


DEFINITION_HOLDERS = ("$defs", "definitions", "components/schemas", "x-defs", "x-api/schemas")
"""Where a definition may sit (SPEC §3.2): ``$defs``/``definitions``, and any key that is no JSON Schema keyword
(OpenAPI ``components``, an ``x-*`` extension), all applied through ``$ref``."""
_PARAM_DECLARATIONS = {"noun": st.just("the address"), "stakes": st.sampled_from(["identity", "content"]),
                       "channels": st.sampled_from([["user"], ["user", "author"]]),
                       "fallback": st.just("ask")}  # fmt: skip


@given(st.sampled_from(DEFINITION_HOLDERS),
       st.lists(st.sampled_from(sorted(_PARAM_DECLARATIONS)), min_size=1, max_size=3, unique=True).flatmap(
           lambda keys: st.fixed_dictionaries({k: _PARAM_DECLARATIONS[k] for k in keys})),
       st.sampled_from(["none", "recursive", "uses_it", "chain"]), st.booleans())  # fmt: skip
@example("components/schemas", {"channels": ["user"]}, "recursive", False)  # an unused recursive component failed
def test_a_definition_applies_through_ref_from_every_holder(
    holder: str, xjev: dict[str, Any], unused: str, sibling: bool
) -> None:
    """SPEC §3.2: definitions in ``$defs``/``definitions`` and under any key that is no JSON Schema keyword "apply
    through ``$ref``". For every holder, whatever else it holds that nothing uses (a recursive definition, one that
    refers to the used one, a chain), the ``x-jev`` of the definition a property refers to (with or without a
    sibling beside the ``$ref``) reaches that slot with every key, and the tool compiles and lints. An unused
    recursive OpenAPI component made the tool fail to compile: ``inline_refs`` expanded every key's ``$ref`` but those
    of ``$defs``."""
    outer, _, inner = holder.partition("/")
    base = f"#/{holder}"
    email = {"type": "string", "format": "email", "x-jev": xjev}
    others: dict[str, Any] = {
        "none": {},
        "recursive": {"Node": {"type": "object", "properties": {"kids": {"type": "array",
                                                                          "items": {"$ref": f"{base}/Node"}}}}},
        "uses_it": {"Card": {"type": "object", "properties": {"to": {"$ref": f"{base}/Email"}}}},
        "chain": {"A": {"$ref": f"{base}/B"}, "B": {"anyOf": [{"$ref": f"{base}/A"}, {"type": "null"}]}},
    }[unused]  # fmt: skip
    definitions = {"Email": email, **others}
    site: dict[str, Any] = {"$ref": f"{base}/Email", **({"description": "Who gets it"} if sibling else {})}
    parameters: dict[str, Any] = {"type": "object", "required": ["to"], "properties": {"to": site}}
    parameters[outer] = {inner: definitions} if inner else definitions
    tool = {"type": "function", "function": {"name": "send_email", "description": "Send an email.",
                                             "parameters": parameters}}  # fmt: skip
    (spec,) = list(Catalog.from_openai([tool]))
    slot = spec.slot("to")
    declared = slot.xjev.declared()
    assert {k: declared.get(k) for k in xjev} == xjev, (holder, unused, declared)
    if "channels" in xjev:
        assert [c.value for c in slot.channels] == xjev["channels"]
    assert not [f for f in jt.lint([tool]).findings if f.status == "ERROR"], jt.lint([tool]).render()


@given(st.sampled_from(RISKS), st.sampled_from(sorted(TOOL_KEYS - {"risk"})).map(lambda k: k + "x"),
       st.sampled_from(["update_note", "get_note", "send_note"]))  # fmt: skip
def test_wrapper_x_jev_is_not_dropped_beside_function_x_jev(risk: str, unknown: str, name: str) -> None:
    """README: "Unknown keys are an error"; SPEC §3.3.2 rule 1: a declared risk comes first. ``raw_from_openai`` reads
    the wrapper's ``tool["x-jev"]`` as tool-level ``x-jev`` (alone it is validated and honoured), but read it only
    through ``function.get("x-jev") or tool.get("x-jev")``: once ``function["x-jev"]`` held any key, every wrapper key
    was discarded with no error, an unknown one or a declared ``risk`` alike (``risk: critical`` beside
    ``function["x-jev"] = {"intent": …}`` compiled to the name's tier). Now the two are merged: the unknown key is an
    error, and without it the wrapper's ``risk`` is the tier."""
    tool = {"type": "function", "x-jev": {"risk": risk, unknown: 1},
            "function": {"name": name, "description": "Do it.", "x-jev": {"intent": "do it"},
                         "parameters": {"type": "object", "properties": {"p": _STR}}}}  # fmt: skip
    with pytest.raises(CatalogError, match=unknown):
        Catalog.from_openai([tool])
    del tool["x-jev"][unknown]
    (spec,) = list(Catalog.from_openai([tool]))
    assert (spec.tier.value, spec.tier_reason, spec.intent) == (risk, "x-jev.risk", "do it")


INLINE_TOOL_PLACES = {"function": "function['x-jev']", "wrapper": "tool['x-jev']", "root": "parameters['x-jev']",
                      "root_ref": "parameters['x-jev']"}  # fmt: skip


@given(st.dictionaries(st.sampled_from(sorted(INLINE_TOOL_PLACES)), st.sampled_from(RISKS), min_size=1),
       st.sampled_from(["update_note", "get_note", "send_money", "delete_account"]))  # fmt: skip
def test_no_inline_tool_location_drops_a_declared_risk(places: dict[str, str], name: str) -> None:
    """SPEC §3.2: the inline tool layer is ``function["x-jev"]``, the wrapper's ``tool["x-jev"]`` and the parameters
    root's ``x-jev`` (also through a root ``$ref``, whose definition's ``x-jev`` merges with the one beside it).
    ``compile_tool`` merged the root under the function and the wrapper with ``dict.update``, so a root ``critical``
    beside a function ``read`` compiled to ``read``, and a sibling ``x-jev`` beside a ``$ref`` replaced the
    definition's. Now: all declared values agree and the tier is that value, or ``CatalogError`` names two of the
    places that disagree; lint reports the same as an ERROR."""
    definition: dict[str, Any] = {"type": "object", "properties": {"p": _STR}}
    parameters: dict[str, Any] = definition
    if "root_ref" in places:
        definition["x-jev"] = {"risk": places["root_ref"]}
        parameters = {"$ref": "#/$defs/R", "$defs": {"R": definition}}
    if "root" in places:
        parameters["x-jev"] = {"risk": places["root"]}
    function: dict[str, Any] = {"name": name, "description": "Do it.", "parameters": parameters}
    if "function" in places:
        function["x-jev"] = {"risk": places["function"]}
    tool: dict[str, Any] = {"type": "function", "function": function}
    if "wrapper" in places:
        tool["x-jev"] = {"risk": places["wrapper"]}
    if len(set(places.values())) > 1:
        event("conflict")
        with pytest.raises(CatalogError, match="declared with different values|differ from the x-jev") as caught:
            Catalog.from_openai([tool])
        message = str(caught.value)
        named = {INLINE_TOOL_PLACES[p] for p in places if INLINE_TOOL_PLACES[p] in message}
        assert len(named) == 2 or "beside $ref '#/$defs/R'" in message, message
        assert not jt.lint([tool]).ok
        return
    (spec,) = list(Catalog.from_openai([tool]))
    assert (spec.tier.value, spec.tier_reason) == (next(iter(places.values())), "x-jev.risk")


NON_OBJECTS = st.one_of(json_scalars, st.lists(st.sampled_from(["source", "risk", "contacts"]), max_size=2),
                        st.text(max_size=8))  # fmt: skip


@st.composite
def non_object_declarations(draw: st.DrawFn) -> tuple[str, str, str, str, int, Any]:
    """``(wire, level, location, path, variant, value)``: an ``x-jev`` that is not an object, at one of the places the
    docs let ``x-jev`` live (``@jt.tool`` takes keyword arguments, so it cannot carry one)."""
    wire = draw(st.sampled_from(["openai", "mcp"]))
    level = draw(st.sampled_from(["tool", "param"]))
    locations = [loc for loc in (TOOL_LOCATIONS if level == "tool" else PARAM_LOCATIONS)[wire] if loc != "decorator"]
    return (wire, level, draw(st.sampled_from(locations)), draw(st.sampled_from(PARAM_PATHS)),
            draw(st.integers(0, 1)), draw(NON_OBJECTS))  # fmt: skip


@given(non_object_declarations())
def test_a_non_object_x_jev_is_an_error_wherever_it_is_declared(case: tuple[str, str, str, str, int, Any]) -> None:
    """SPEC §3.2 (every ``x-jev`` is an object of keys): ``'x-jev': 'contacts'`` on a property, ``['source']``, a root
    ``'x-jev': 'bogus'`` or ``function['x-jev'] = 'read'`` compiled silently (the value was skipped) or raised a bare
    ``ValueError``. Wherever it sits, building the catalog raises ``CatalogError`` naming where (a sidecar or
    ``jt.hints`` entry already raises when it is parsed), and ``jt.lint`` reports an ERROR instead of raising."""
    wire, level, location, path, variant, value = case
    if location in ("sidecar", "hints"):
        with pytest.raises(CatalogError):
            _with_xjev(wire, level, location, path, variant, value)
        return
    tool, sidecar = _with_xjev(wire, level, location, path, variant, value)
    with pytest.raises(CatalogError, match="must be an object"):
        Catalog.from_any([tool], sidecar=sidecar)
    report = jt.lint([tool], sidecar=sidecar)
    assert not report.ok and any(f.status == "ERROR" for f in report.findings), report.render()


# ====================================================================================================================
# An unregistered x-jev.source raises CatalogError before any Jev call
# ====================================================================================================================

SOURCE_POOL = ("contacts", "accounts", "orders", "contact", "Contacts", "crm", "tool:search_people", "mcp:docs://{id}")


def _source_spec(name: str, form: int) -> Any:
    """``name`` as an ``x-jev.source`` entry: a string, or a source object (``{"name"}``, ``{"tool"}``,
    ``{"mcp_resources"}``) whose registration name is ``name``."""
    if name.startswith("tool:") and form:
        return {"tool": name.removeprefix("tool:")}
    if name.startswith("mcp:") and form:
        return {"mcp_resources": name.removeprefix("mcp:")}
    return {"name": name, "tool": "lookup"} if form == 2 else name


@st.composite
def sourced_tools(draw: st.DrawFn) -> tuple[list[Any], Sidecar | None, set[str], set[str]]:
    """``(tools, hints, declared source names, registered source names)``: 1–3 tools whose slots declare sources
    (strings, unions, source objects) inline on a property, on a list, on a record field, in MCP ``_meta`` or in
    ``jt.hints``; and the names a request's context registers (any subset of the pool)."""
    tools: list[Any] = []
    entries: dict[str, dict[str, Any]] = {}
    declared: set[str] = set()
    for i in range(draw(st.integers(1, 3))):
        name = f"{draw(st.sampled_from(WRITE_VERBS + EXTERNAL_VERBS + READ_VERBS))}_thing_{i}"
        parameters = base_parameters()
        mcp = draw(st.booleans())
        meta: dict[str, Any] = {}
        for path in draw(st.lists(st.sampled_from(["p", "l", "r.c", "l[].f", "u"]), min_size=1, unique=True)):
            names = draw(st.lists(st.sampled_from(SOURCE_POOL), min_size=1, max_size=2, unique=True))
            spec = [_source_spec(n, draw(st.integers(0, 2))) for n in names]
            value = spec if len(spec) > 1 or draw(st.booleans()) else spec[0]
            declared |= set(names)
            how = draw(st.sampled_from(["inline", "hints", "meta"] if mcp else ["inline", "hints"]))
            if how == "inline":
                _schema_at(parameters, path, variant=1)["x-jev"] = {"source": value}
            elif how == "hints":
                entries[f"{name}.{path}"] = {"source": value}
            else:
                meta[path] = {"source": value}
        if mcp:
            tool: dict[str, Any] = {"name": name, "description": "Do it.", "inputSchema": parameters}
            if meta:
                tool["_meta"] = {"x-jev": {"properties": meta}}
            tools.append(tool)
        else:
            tools.append({"type": "function", "function": {"name": name, "description": "Do it.",
                                                            "parameters": parameters}})  # fmt: skip
    registered = set(draw(st.lists(st.sampled_from(SOURCE_POOL), unique=True)))
    return tools, (jt.hints(entries) if entries else None), declared, registered


def _registry(name: str) -> Registry:
    rows = [{"id": "r1", "name": "Anna Keller"}, {"id": "r2", "name": "Lisa Wong"}]
    return Registry(name, rows, key="id", label="{name}", match=["name"], provides=["person"])


@given(sourced_tools(), st.booleans())
def test_an_unregistered_source_raises_before_any_jev_call(
    case: tuple[list[Any], Sidecar | None, set[str], set[str]], use_async: bool
) -> None:
    """CHANGELOG 0.2.0 Breaking / README: "An `x-jev.source` that the request's context does not register raises
    `CatalogError`" — ``decide`` raises before any Jev call, naming the tool, the slot and the source (DECISIONS
    "Remaining safety and usability fixes", §3.2 / §4.4). Declared anywhere (inline, a list or a record field,
    ``_meta``, ``jt.hints``), as a string, a union or a source object: if any declared name is not a key of the
    request's ``Context.sources``, ``decide``/``adecide`` raise ``CatalogError`` mentioning each missing name and the
    backend received no request; and ``jt.lint(..., context=ctx)`` reports an ERROR for it. When every declared name
    is registered, no ``CatalogError`` is raised."""
    tools, hints, declared, registered = case
    context = Context(sources=[_registry(n) for n in sorted(registered)])
    backend = ScriptedBackend({})
    router = Router(Catalog.from_any(tools, hints=hints), backend=backend, context=context)
    missing = declared - registered
    event("some declared source unregistered" if missing else "every declared source registered")
    request = "Update the thing for Anna Keller"
    if missing:
        with pytest.raises(CatalogError) as raised:
            if use_async:
                asyncio.run(router.adecide(request))
            else:
                router.decide(request)
        for name in missing:
            assert repr(name) in str(raised.value), (name, str(raised.value))
        assert backend.requests == []
        report = jt.lint(Catalog.from_any(tools, hints=hints), context=context)
        errors = " ".join(f.message for f in report.findings if f.status == "ERROR")
        assert not report.ok
        for name in missing:
            assert f"source {name!r} is not registered" in errors, (name, errors)
    else:
        try:
            asyncio.run(router.adecide(request)) if use_async else router.decide(request)
        except CatalogError as exc:  # pragma: no cover - the property's failure message
            pytest.fail(f"every declared source is registered, yet: {exc}")


# ====================================================================================================================
# jevtools lint: an identity slot of a write/external/critical tool fed only by chunks of the request is an ERROR
# ====================================================================================================================

IDENTITY_WORDS = ("recipient", "payee", "beneficiary", "assignee", "owner", "counterparty", "target", "member",
                  "handle", "reviewer", "approver", "merchant", "vendor", "iban", "wallet", "customer", "ticket",
                  "ref", "id", "key", "number", "account", "user")  # fmt: skip
"""Words in none of the §3.3.1 name rows (temporal, query, title, body, place, secret, stakes names)."""
IRRELEVANT_HINTS = ({"noun": "the counterparty"}, {"ask": "Who should get it?"}, {"extract": []},
                    {"stakes": "identity"}, {"speculate": True}, {"fallback": "ask"})  # fmt: skip
"""Declarations that change nothing about where the slot's candidates come from (``extract: []`` counts as
undeclared, DECISIONS "Review of the lint change")."""


@st.composite
def risky_tool_names(draw: st.DrawFn) -> tuple[str, dict[str, Any]]:
    """``(name, function-level x-jev)`` of a tool that is write, external or critical by a declared risk, a write,
    external or critical verb, a cue, or the fail-safe default."""
    how = draw(st.sampled_from(["declared", "verb", "cue", "unknown"]))
    if how == "declared":
        lead = draw(st.sampled_from(sorted(KNOWN_VERBS)))
        return draw(rendered([lead, "thing"])), {"risk": draw(st.sampled_from(["write", "external", "critical"]))}
    if how == "verb":
        return draw(rendered([draw(st.sampled_from(WRITE_VERBS + EXTERNAL_VERBS + CRITICAL_VERBS)), "thing"])), {}
    if how == "cue":
        return draw(rendered([draw(st.sampled_from(sorted(KNOWN_VERBS - set(READ_VERBS)))),
                              draw(st.sampled_from(CUES)), "thing"])), {}  # fmt: skip
    return draw(rendered([draw(unknown_words), "thing"])), {}


@st.composite
def span_slots(draw: st.DrawFn) -> tuple[dict[str, Any], str]:
    """``(properties, path)``: a plain string identity slot (no kind, source, values or extractors) at the top level,
    in a record or as list items, beside other drawn slots."""
    word = "_".join(draw(st.lists(st.sampled_from(IDENTITY_WORDS), min_size=1, max_size=2)))
    leaf: dict[str, Any] = {
        "type": "string",
        "description": draw(st.sampled_from(["Who gets it", "The counterparty", "Which one"])),
    }
    if draw(st.booleans()):
        leaf["x-jev"] = dict(draw(st.sampled_from(IRRELEVANT_HINTS)))
    where = draw(st.sampled_from(["top", "record", "list"]))
    props = {k: s for k, (s, _) in draw(S.slot_sets(declare=False, max_slots=3)).items()}
    if where == "top":
        props[word] = leaf
        return props, word
    if where == "record":
        props["details"] = {"type": "object", "description": "Details", "properties": {word: leaf}}
        return props, f"details.{word}"
    props[word + "s"] = {"type": "array", "description": "Several", "items": leaf}
    return props, f"{word}s[]"


@given(risky_tool_names(), span_slots(), st.booleans())
def test_lint_fails_on_an_identity_slot_fed_only_by_chunks_of_the_request(
    named: tuple[str, dict[str, Any]], slot: tuple[dict[str, Any], str], via_cli: bool
) -> None:
    """CHANGELOG 0.2.0 Breaking: "`jevtools lint` exits 1 for an identity slot of a write, external or critical tool
    whose only candidates are chunks of the request" (README §x-jev; SPEC §7.5). The tool is non-read by a declared
    risk, a verb, a cue or the fail-safe default; the slot is a plain string with no kind, source, values or
    extractors (possibly declaring a noun, ask, ``extract: []``, …), top level, in a record or as list items, compiled
    without sources. The precondition is read off the compiled catalog (a generic span with identity stakes in a
    non-read tool); then ``jt.lint`` has an ERROR on that slot and ``ok`` is false, and ``jevtools lint`` exits 1."""
    (name, xjev), (props, path) = named, slot
    function: dict[str, Any] = {"name": name, "description": "Do the thing.",
                                "parameters": {"type": "object", "properties": props}}  # fmt: skip
    if xjev:
        function["x-jev"] = xjev
    tools = [{"type": "function", "function": function}]
    (spec,) = list(Catalog.from_openai(tools))
    (target,) = [s for s in spec.walk() if s.key == path]
    assert spec.tier >= Tier.WRITE and target.kind == "span" and target.stakes == "identity", (spec.tier, target)
    report = jt.lint(tools)
    assert not report.ok
    assert any(f.status == "ERROR" and f.name == f"{name}.{path}" and "chunks of the request" in f.message
               for f in report.findings), report.render()  # fmt: skip
    if via_cli:
        with tempfile.TemporaryDirectory() as tmp:
            catalog = os.path.join(tmp, "tools.json")
            with open(catalog, "w", encoding="utf-8") as fh:
                json.dump(tools, fh)
            out = io.StringIO()
            assert cli_main(["lint", catalog], out=out, err=io.StringIO()) == 1, out.getvalue()


# ====================================================================================================================
# End to end: a tool critical by inference is never executed without a confirmation
# ====================================================================================================================


@st.composite
def fail_safe_names(draw: st.DrawFn) -> str:
    """A name critical by inference only: an unknown leading word, or a non-read verb with a cue."""
    if draw(st.booleans()):
        return draw(rendered([draw(st.sampled_from(S.VERB_GROUPS["unknown"])), draw(st.sampled_from(FILLER))]))
    tokens, cue = draw(cue_names())
    return draw(rendered(tokens[:3] if cue in tokens[:3] else [tokens[0], cue]))


@given(S.worlds(tools=st.lists(S.tool_dicts(name=fail_safe_names(), risk=False), min_size=1, max_size=3,
                               unique_by=lambda t: t["function"]["name"].lower()), stated=True),
       S.cooperative_plans())  # fmt: skip
def test_an_inferred_critical_tool_is_never_executed_unconfirmed(world: S.World, plan: S.AnswerPlan) -> None:
    """SECURITY.md In scope: "A critical-tier call executed without confirmation while the tier is uncertified", for
    the tiers this family infers (fail-safe default and cues; nothing declares ``x-jev.risk``). Under a cooperative,
    confident Jev that favours these tools, the first ``decide`` on a request is never an ``execute``."""
    assume(all(t.tier is Tier.CRITICAL for t in world.catalog))
    decision = world.decide(world.backend(plan))
    event(f"outcome {decision.outcome.value}")
    assert decision.outcome is not Outcome.EXECUTE and not decision.tool_calls, (decision.outcome, decision.rule)
