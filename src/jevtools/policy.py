"""Decision policy: risk tiers, outcomes, the tunable thresholds (spec §3.8, Appendix B) and rule evaluation.

:class:`Policy` holds the configuration. :func:`evaluate` applies the ordered rules P0–P10 (§3.8.2) to a
:class:`PolicyInput` — a JSON-serializable snapshot of one decoded round (tool distribution, slot shapes and
factors, gates, flags, the final confidence C and what the router can still do: widen, fill, escalate). Keeping the
input a plain document makes the policy pure and lets ``jt.verify`` re-run it from a stored trace.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from jevtools._compat import StrEnum, load_toml
from jevtools.canonical import sha256_of

_TIER_RANK = {"read": 0, "write": 1, "external": 2, "critical": 3}


class Tier(StrEnum):
    """Risk tier of a tool (spec §3.3.2, §3.8.3). Ordered: ``read < write < external < critical``."""

    READ = "read"
    WRITE = "write"
    EXTERNAL = "external"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        """0 for read … 3 for critical."""
        return _TIER_RANK[self.value]

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Tier):
            return NotImplemented
        return self.rank < other.rank

    def __le__(self, other: object) -> bool:
        if not isinstance(other, Tier):
            return NotImplemented
        return self.rank <= other.rank

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, Tier):
            return NotImplemented
        return self.rank > other.rank

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, Tier):
            return NotImplemented
        return self.rank >= other.rank


class Outcome(StrEnum):
    """Host-visible outcomes (spec §3.8.1)."""

    EXECUTE = "execute"
    CONFIRM = "confirm"
    CLARIFY = "clarify"
    ESCALATE = "escalate"
    ABSTAIN = "abstain"
    REFUSE = "refuse"
    DONE = "done"


class Action(StrEnum):
    """Internal actions that trigger another round and are never returned to the host (spec §3.8.1)."""

    WIDEN = "widen"
    FILL = "fill"
    RESUME = "resume"


Composition = Literal["W", "PI", "L", "J", "MIN_L_J"]
"""How a tier composes its factors into ``C_prior`` (spec §3.7.3)."""


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolPolicy(_Section):
    """Thresholds of the tool Choice (rules P1, P2, P5)."""

    min_p: float = 0.50
    min_margin: float = 0.20
    pair_cover: float = 0.85
    """Clarify between the top-2 tools if they cover at least this much mass, else escalate."""
    hints_skip_search: bool = True
    """No record hints when the request carries a search cue ("find", "is there"): the user wants to
    know which records exist, and naming the matches pushed such requests to open one (DECISIONS)."""
    shortlist: int = 40
    """A catalog with more tools than this offers the ``tool`` Choice only the ``shortlist`` tools whose name and
    description best match the user's words (BM25): a Choice holds at most 252 options, and a long one dilutes.
    0 offers every tool."""
    two_stage_min: int = 40
    """A round whose ballot holds more questions than this asks the ``tool`` Choice first and then only the favoured
    tools' questions (one more same-state round): large catalogs cost less. 0 turns it off."""
    stage2_min: float = 0.15
    """Tools the ``tool`` answer gives at least this much are asked about in the second stage."""
    stage2_max: int = 2
    """At most this many tools (most likely first) in the second stage."""
    regate_escalation: bool = True
    """After an escalation from the tool rules (unsupported, ambiguous, diffuse), the gate round re-asks the ``tool``
    Choice and the draft stands only if Jev elects the drafted tool; otherwise the decision is the one the policy
    makes without an Escalator. Off, the gate fixes the drafted tool (Jev decides only its arguments): live on
    When2Call that executed drafts on 30 cases where no tool fits (DECISIONS "drafted values")."""
    record_hints: int = 3
    """Name up to this many records the request matches (best-anchored first) in the ``tool`` option of each tool that
    takes one, so the tool Choice knows a matching record exists (§3.5.4 ``T_TOOL_MATCHES``; DECISIONS "record hints");
    0 turns it off."""


class ShapePolicy(_Section):
    """Slot-shape thresholds (rule P7, shape routing §3.8.3, prompts §3.8.4)."""

    out_of_pool: float = 0.30
    """``NONE_OF_THESE`` mass at or above this makes a slot ``out_of_pool``."""
    ambiguous_cover: float = 0.90
    ambiguous_k: int = 4
    confirm_margin: float = 0.20
    """In the confirm band, an identity slot whose top two real values are closer than this gets a menu instead of
    a confirm card: a card must not present a coin flip between two people, accounts or records."""
    escalate_uncovered: bool = True
    """With an Escalator configured, a value the user stated but the pool lacks (``P7`` ``out_of_pool``, after any
    widen round) or a required value no extractor found (``P6``) escalates instead of clarifying: the Escalator
    drafts the chosen tool's call, its values join the pools as ``generated`` candidates, and one Jev round
    re-decides (§4.7). ``missing`` (Jev: not stated) still clarifies; a draft of another tool, or none, too."""
    escalate_min_tool: float = 0.70
    """A coverage escalation needs Jev's probability for the chosen tool at least this high: below it the missing
    value may be a sign of the wrong tool, and a draft would only fill it in (live on When2Call: 4 of 16 calls on
    cannot-answer cases removed, 1 of 281 gained calls lost)."""
    flag_band: tuple[float, float] = (0.20, 0.80)
    """Noul dead band: strictly inside it a flag or item is uncertain (``flag_band`` shape)."""
    accept_min: float = 0.50
    cosmetic_floor: float = 0.50
    verify_min: float = 0.60
    """A shown call (execute or confirm) whose elected record's ``verify`` Noul is below this gets a menu: the request
    may name a different record than the look-alike Jev elected (§3.8.3)."""
    unique_min: float = 0.50
    """A shown call whose identity REF slot's ``unique`` Noul is below this gets a menu: the request fits several
    records and Jev's election is a guess, e.g. the newest of three "board decks" (§3.8.3)."""
    same_name: tuple[Tier, ...] = (Tier.READ, Tier.WRITE)
    """Tiers whose shown calls get a menu when another record of the pool has the elected one's name apart from
    numbers (dates, versions) the request does not tell apart (``same_name`` flag, :func:`jevtools.kinds.ref.same_name`,
    §3.8.3): "the weekly report" fits three dated weekly reports alike, and Jev's election of the newest is a guess.
    Computed in code from the pool; no question is sent. External and critical calls have ``probes.unique``."""
    alt_show_min: float = 0.10


class TierPolicy(_Section):
    """Thresholds and gates of one risk tier (spec §3.8.3)."""

    composition: Composition
    execute: float | Literal["never"] | None = None
    """Execute when ``C ≥ execute``; ``"never"`` for the critical tier (see ``auto_execute``)."""
    confirm: float | None = None
    """Confirm when ``C ≥ confirm``; ``None`` means the tier has no confirm band."""
    authorized: float | None = None
    """Gate: the ``authorized`` Noul must reach this for execute."""
    content_accept: float | None = None
    """Gate: every content slot's accept Noul must reach this for execute."""
    show_alternatives_min: float | None = None
    """Runner-ups at or above this are offered on confirm cards (defaults to ``shapes.alt_show_min``)."""
    require_present: float | None = None
    """Gate: every REF slot's ``present`` Noul must reach this (critical tier, until E2 passes)."""
    auto_execute: float | None = None
    """Opt-in execute threshold for the critical tier; honoured only when certified (spec §11.4)."""
    reply_confirms: bool | None = None
    """A free-text reply that Jev reads as a card's ``ok`` confirms the card's call. Off (the critical tier's
    default), only a click confirms: an option id, or a reply code maps to one (``parse_short_reply``); a reply Jev
    reads as ``ok`` brings the card back (``P9.<tier>.click_required``, :func:`require_click`). ``None`` (a
    ``TierPolicy`` built without it): the tier's default, off for critical (:meth:`Policy.reply_confirms`), so a
    critical tier built by hand never lets a reply confirm by omission. The defaults below set it on every tier."""


class TiersPolicy(_Section):
    """Per-tier settings, defaults from Appendix B."""

    read: TierPolicy = TierPolicy(composition="W", execute=0.60, reply_confirms=True)
    write: TierPolicy = TierPolicy(composition="PI", execute=0.70, confirm=0.45, authorized=0.80, content_accept=0.70,
                                   reply_confirms=True)  # fmt: skip
    external: TierPolicy = TierPolicy(
        composition="PI", execute=0.80, confirm=0.50, authorized=0.90, content_accept=0.80, reply_confirms=True
    )
    critical: TierPolicy = TierPolicy(
        composition="MIN_L_J",
        execute="never",
        confirm=0.80,
        authorized=0.90,
        show_alternatives_min=0.03,
        require_present=0.80,
        reply_confirms=False,
    )


class ProbePolicy(_Section):
    """Tiers in which REF slots get ``present`` Nouls and ``rev`` Choices (spec §3.5.3), and in which a call about
    to be shown gets a ``verify`` round on its elected identity records (§3.8.3)."""

    present: tuple[Tier, ...] = (Tier.EXTERNAL, Tier.CRITICAL)
    reverse: tuple[Tier, ...] = (Tier.CRITICAL,)
    verify_typed_keys: bool = True
    """Ask ``verify`` for a record the user typed by its key too ("INC-1043"), so the hybrid decoder
    has per-record evidence where the Choice hedges on exact IDs (DECISIONS)."""
    slot_decider: Literal["choice", "tree", "hybrid_max", "hybrid_safe"] = "hybrid_max"
    """What decides an identity REF slot. ``choice``: its Choice. ``tree``: its ``present``
    and ``verify`` Nouls, P(record i) = P(present) · w_i / Σ, w_i = v_i · Π_{j≠i}(1 − v_j), w_none = Π(1 − v_j) for
    NONE_OF_THESE, NOT_STATED = 1 − P(present) (the Choice still decides when it prefers an unverified record).
    ``hybrid_max`` (the default): both; when their top labels agree, the one more confident in it; when they
    disagree, the tree if its top is a record, else the Choice. ``hybrid_safe``: the same on agreement, the
    elementwise minimum on disagreement (DECISIONS "slot question tree", "hybrid")."""
    present_sets_not_stated: bool = False
    """Experimental: a REF slot's ``NOT_STATED`` mass is taken from its ``present`` Noul (1 − P(present)) and the
    rest of the Choice rescaled to fill the remainder. The Choice keeps ~40% on the sentinels even for "Email Anna
    Keller" while ``present`` says 0.94 (DECISIONS "present sets NOT_STATED")."""
    verify: tuple[Tier, ...] = (Tier.READ, Tier.WRITE, Tier.EXTERNAL, Tier.CRITICAL)
    unique: tuple[Tier, ...] = (Tier.EXTERNAL, Tier.CRITICAL)
    """Tiers whose identity REF slots get a ``unique`` Noul (does the request single out one?): the tiers that send
    and pay, where Jev's guess among several fitting records ("Share the board deck…" → the newest) must not be shown
    as the call (DECISIONS "Look-alike pairs"). On reads and writes it also doubts a record named exactly beside a
    look-alike ("my Checking account" beside *Business checking*)."""
    verify_criteria: Literal["name_words", "similar"] = "name_words"
    """The ``false`` criterion of the ``verify`` Noul (``templates.VERIFY_CRITERIA_BY_NAME``). ``name_words``: a name
    with a word the record's name lacks is another record's. ``similar``: the wording of 0.5, which the recordings up
    to 2026-12-23 hold; replay them with it."""


class WidenPolicy(_Section):
    """Coverage rounds (spec §4.6)."""

    max_rounds: int = 2
    page: int = 250
    buckets: int = 2


class PoolPolicy(_Section):
    """Pool and fan-out sizes (spec §3.5.3, §4)."""

    ref_k: int = 40
    text_content_max: int = 4
    text_cosmetic_max: int = 3
    mentions_max: int = 8
    items_max: int = 60
    members_max: int = 40
    joint_max: int = 24
    verify_k: int = 3
    unique_k: int = 10
    count_max: int = 6
    """Options of an enumerative list's ``count`` Choice ("how many?"): 1 … min(candidates, count_max). 0 turns the
    count off, and every item is then decided by its own Noul alone (§3.7.1)."""
    """Options listed in a ``unique`` Noul: the best-anchored first, then the rest of the pool in option order."""
    """First-round ``verify`` Nouls per identity REF slot: its best-anchored records (§3.8.3)."""


class LoopPolicy(_Section):
    """Agent-loop guards (spec §6.1)."""

    max_steps: int = 6
    max_rounds: int = 12
    max_cost_usd: float = 0.01
    max_llm_calls: int = 2
    done_after: float = 0.80


class BudgetPolicy(_Section):
    """Token budget per Jev call (spec §5.5)."""

    max_tokens_per_call: int = 24_000
    max_state_tokens: int = 16_000
    max_questions_per_call: int = 250
    chars_per_token: float = 3.5


class CertifiedPolicy(_Section):
    """Evidence gathered by ``jevtools tune`` (spec §11.4)."""

    critical_cases: int = 0
    """Labelled critical-tier cases behind the current thresholds; ≥ 3000 unlocks ``auto_execute``."""


CRITICAL_CERTIFICATION_CASES = 3000
"""Rule-of-three sample size needed before the critical tier may auto-execute (spec §11.4)."""


class Policy(BaseModel):
    """The complete, versioned decision policy (spec Appendix B). Immutable; build variants with ``from_dict``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = "jevtools-default-0.1"
    hysteresis: float = 0.03
    shadow: bool = False
    shadow_share: float = 0.0
    """Share of would-be executions shown as confirm cards anyway (cap ``shadow``), sampled by decision id: after an
    app leaves full shadow mode, its feedback log keeps receiving labels on executed calls (§11.3)."""
    tool: ToolPolicy = ToolPolicy()
    shapes: ShapePolicy = ShapePolicy()
    tiers: TiersPolicy = TiersPolicy()
    probes: ProbePolicy = ProbePolicy()
    widen: WidenPolicy = WidenPolicy()
    pools: PoolPolicy = PoolPolicy()
    loop: LoopPolicy = LoopPolicy()
    budget: BudgetPolicy = BudgetPolicy()
    certified: CertifiedPolicy = CertifiedPolicy()
    notes: dict[str, Any] = Field(default_factory=dict)
    """Free-form metadata (e.g. how thresholds were tuned); part of the hash."""

    @model_validator(mode="after")
    def _check_bands(self) -> Policy:
        low, high = self.shapes.flag_band
        if not 0.0 <= low < high <= 1.0:
            raise ValueError(f"shapes.flag_band must satisfy 0 <= low < high <= 1, got {self.shapes.flag_band}")
        return self

    @classmethod
    def default(cls) -> Policy:
        """The defaults of spec Appendix B."""
        return cls()

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Policy:
        """Build a policy from a (possibly partial) mapping deep-merged over the defaults. Unknown keys fail."""
        merged = _deep_merge(cls().model_dump(mode="python"), data)
        return cls.model_validate(merged)

    @classmethod
    def from_toml(cls, path: str | os.PathLike[str]) -> Policy:
        """Load a ``policy.toml`` file; missing keys keep their defaults."""
        return cls.from_toml_text(Path(path).read_text(encoding="utf-8"))

    @classmethod
    def from_toml_text(cls, text: str) -> Policy:
        """Parse ``policy.toml`` content; missing keys keep their defaults."""
        return cls.from_dict(load_toml(text))

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready dict in declaration order (what :attr:`sha256` hashes)."""
        return self.model_dump(mode="json")

    @property
    def sha256(self) -> str:
        """``sha256:`` digest of the canonical policy document; cited by every trace."""
        return sha256_of(self.to_dict())

    def tier(self, tier: Tier | str) -> TierPolicy:
        """Settings of one tier."""
        return getattr(self.tiers, Tier(tier).value)  # type: ignore[no-any-return]

    def reply_confirms(self, tier: Tier | str) -> bool:
        """Whether a free-text reply Jev reads as ``ok`` confirms a card of ``tier`` (``tiers.<tier>.reply_confirms``;
        unset: every tier but critical)."""
        value = self.tier(tier).reply_confirms
        return value if value is not None else Tier(tier) is not Tier.CRITICAL

    def critical_auto_execute(self) -> float | None:
        """The critical tier's execute threshold, or ``None`` while uncertified (spec §11.4)."""
        tier = self.tiers.critical
        if tier.auto_execute is None or self.certified.critical_cases < CRITICAL_CERTIFICATION_CASES:
            return None
        return tier.auto_execute

    def execute_at(self, tier: Tier | str) -> float | None:
        """Numeric execute threshold of a tier (``None`` when the tier never auto-executes)."""
        tier = Tier(tier)
        if tier is Tier.CRITICAL:
            return self.critical_auto_execute()
        value = self.tier(tier).execute
        return None if value == "never" else value

    def alternatives_min(self, tier: Tier | str) -> float:
        """Minimum runner-up probability shown on a confirm card for this tier."""
        own = self.tier(tier).show_alternatives_min
        return self.shapes.alt_show_min if own is None else own


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


# --------------------------------------------------------------------------------------------------------------------
# Rule evaluation (§3.8.2, §3.8.3)
# --------------------------------------------------------------------------------------------------------------------

RULE_FAIL_CLOSED = "P0.backend.fail_closed"
RULE_NO_TOOL = "P1.tool.no_tool"
RULE_UNSUPPORTED = "P2.tool.unsupported"
RULE_REFUSE = "P3.safety.refuse"
RULE_NOT_AUTHORIZED = "P4.safety.not_authorized"
RULE_TOOL_AMBIGUOUS = "P5.tool.ambiguous"
RULE_NOT_SPECULATED = "P6.tool.not_speculated"
RULE_SLOT_SHAPE = "P7.slot.shape"
RULE_CONSISTENCY = "P8.consistency"
RULE_LOOP_DONE = "P10.loop.done"
TEST_DOUBLE_BAND = "test_double"
"""Band and cap of a would-be execute shown as a confirm card because the backend is an offline test double and the
router runs with ``test_double_cap`` (``jevtools serve`` without ``dev``). Applied by the Router, not by
:func:`evaluate`: the policy input does not name the backend."""
CLICK_REQUIRED_BAND = "click_required"
"""Band and cap of a call a free-text reply confirmed, shown again as its card because the tier's
``reply_confirms`` is off (:func:`require_click`): only a click confirms it."""
HIDDEN_VALUE_FLAG = "hidden_value"
"""Policy-input flag, no cap: a value outside the elected tool's secret paths holds a profile secret, so every record
and every text sent out (Jev's questions too) shows it as the marker. It changes no outcome: a card or a refusal that
depended on it would tell whoever wrote the value that it is the secret (DECISIONS "§3.5.1 / §14 the requester sees
no hidden value"). ``jt.verify`` accepts the marker at a path that is not secret only beside it."""
SAME_NAME_FLAG = "same_name"
"""Slot flag: another record of the pool has the elected one's name apart from dates and version numbers the request
does not tell apart (``shapes.same_name``)."""
SECRET_VALUE_CAP = "secret_value"
"""Policy-input flag and cap: a value outside the elected tool's secret paths holds a profile secret beyond guessing
(``jevtools.redact.unguessable``: an API key, a long token). A write-side call (write, external, critical) is capped
at CONFIRM, its card saying so (``templates.SECRET_VALUE_NOTE``); a read is not capped. Only such a secret may move
an outcome: nobody finds it by trying values (DECISIONS "§3.5.1 / §14 the requester sees no hidden value")."""
TIER_BANDS: tuple[str, ...] = (
    "execute", "confirm_band", "capped", "confirm_always", "confirmed", "ambiguous", "missing", "diffuse",
    "unverified", TEST_DOUBLE_BAND, CLICK_REQUIRED_BAND,
)  # fmt: skip
"""Bands of rule P9 (``P9.<tier>.<band>``): the tier comparison, its caps, click confirmations and shape routing."""
RULE_PREFIXES: tuple[str, ...] = ("P0", "P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8", "P9", "P10")

TOOL_SENTINEL_LABELS = frozenset({"NO_TOOL", "UNSUPPORTED", "DONE"})
CONSISTENCY_FLAGS: tuple[str, ...] = ("presence_conflict", "order_sensitive", "joint_disagrees", "infeasible",
                                      "schema_invalid")  # fmt: skip
"""Flags routed by P8 (the spec's three plus decode-time ``infeasible``/``schema_invalid``)."""
UNTRUSTED_CHANNELS = frozenset({"tool_output", "generated"})
TRUSTED_CHANNEL_NAMES = frozenset({"user", "registry", "author"})
_EPS = 1e-9

Ask = Literal["confirm", "menu", "tool_menu", "yes_no", "open", "notice"]
"""Which prompt the router renders for an outcome (§3.8.4)."""


def tier_rule(tier: Tier | str, band: str) -> str:
    """``P9.<tier>.<band>`` (e.g. ``P9.external.confirm_band``)."""
    return f"P9.{Tier(tier).value}.{band}"


class SlotState(BaseModel):
    """What the policy needs to know about one slot of the elected tool."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    stakes: str = "identity"
    shape: str = "ok"
    factor: float | None = None
    """The slot's confidence factor (``None`` for cosmetic slots and unasked defaults)."""
    bottom: str | None = None
    """The elected bottom (``⊥missing``, ``⊥uncovered``…) when no real value won."""
    top: list[float] = Field(default_factory=list)
    """Masses of the real values, most probable first (for the ambiguous-menu coverage test)."""
    flags: list[str] = Field(default_factory=list)
    channel: str | None = None
    """Channel of the bound value (``None`` when nothing is bound)."""


class PolicyInput(BaseModel):
    """A snapshot of one decoded round, everything :func:`evaluate` reads.

    ``tools`` is the tool distribution over labels (tool names and ``NO_TOOL``/``UNSUPPORTED``/``DONE``); a tool
    fixed by ``tool_choice`` appears alone with ``1.0``. ``chosen`` is ``t*``; ``viable``/``speculated`` its planning
    record. ``C`` is the final confidence of ``t*``. ``widen_ok``/``fill_ok`` name slots for which an internal round
    is still possible; ``escalator`` says whether an Escalator is configured. ``confirmed`` marks a user
    confirmation (a click on ``ok`` or on a complete-call option, §3.8.5).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    failed: bool = False
    tools: dict[str, float] = Field(default_factory=dict)
    chosen: str | None = None
    tier: Tier | None = None
    viable: str = "ok"
    speculated: bool = True
    authorized: float | None = None
    observations: bool = False
    slots: list[SlotState] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    call_map: str | None = None
    C: float | None = None
    present: dict[str, float] = Field(default_factory=dict)
    verify: dict[str, float] = Field(default_factory=dict)
    """``verify`` Nouls on the elected records of identity REF slots (slot name → P(yes))."""
    unique: dict[str, float] = Field(default_factory=dict)
    """``unique`` Nouls of identity REF slots (slot name → P(the request singles out one record))."""
    loop: bool = False
    escalator: bool = False
    widen_ok: list[str] = Field(default_factory=list)
    fill_ok: list[str] = Field(default_factory=list)
    confirm_always: bool = False
    confirmed: bool = False

    def ranked(self) -> list[tuple[str, float]]:
        """Tool labels by probability, most probable first (stable on ties)."""
        return sorted(self.tools.items(), key=lambda kv: -kv[1])

    @property
    def chosen_p(self) -> float:
        """``P(t*)``."""
        return self.tools.get(self.chosen, 0.0) if self.chosen is not None else 0.0

    @property
    def chosen_is_tool(self) -> bool:
        """``t*`` is a real tool (not a sentinel, not undecided)."""
        return self.chosen is not None and self.chosen not in TOOL_SENTINEL_LABELS

    def slot(self, name: str) -> SlotState | None:
        """A slot by name."""
        return next((s for s in self.slots if s.name == name), None)

    def bottleneck(self) -> SlotState | None:
        """``argmin`` over slot factors (first on ties); ``None`` without factor-carrying slots."""
        scored = [s for s in self.slots if s.factor is not None]
        return min(scored, key=lambda s: s.factor if s.factor is not None else 1.0) if scored else None


class PolicyResult(BaseModel):
    """Outcome of :func:`evaluate`: the outcome, the rule id that fired and what to ask.

    ``action`` is an internal round (``widen``/``fill``) the router should try first; ``outcome`` is what happens
    when it cannot. ``caps`` lists what kept the call below execute (``authorized``, ``untrusted_channel``,
    ``content_accept``, ``channels``, ``present``, ``confirm_always``, ``shadow``, ``test_double``).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: Outcome
    rule: str
    action: Action | None = None
    bottleneck: str | None = None
    shape: str | None = None
    caps: list[str] = Field(default_factory=list)
    reason: str | None = None
    ask: Ask | None = None
    tools: list[str] = Field(default_factory=list)
    """For a tool menu: the two tools offered."""


def evaluate(inp: PolicyInput, policy: Policy | None = None) -> PolicyResult:
    """Apply the ordered rules P0–P10 (§3.8.2) and the tier thresholds (§3.8.3) to one decoded round.

    ``DONE ≥ 0.5`` (P10) is checked with the other tool sentinels, right after P2, because P3–P9 presuppose a tool.
    In shadow mode an ``execute`` is returned as ``confirm`` (cap ``shadow``).
    """
    policy = policy or Policy()
    for rule in (_p0, _p1, _p2, _p10, _p3, _p4, _p5, _p6, _p7, _p8):
        result = rule(inp, policy)
        if result is not None:
            return _shadow(result, policy)
    return _shadow(_p9(inp, policy), policy)


def loop_done(done_after: float | None, policy: Policy | None = None) -> bool:
    """P10's second condition: ``done_after(t*) ≥ loop.done_after`` after a successful execute (§6.1)."""
    policy = policy or Policy()
    return done_after is not None and done_after >= policy.loop.done_after


def _shadow(result: PolicyResult, policy: Policy) -> PolicyResult:
    if policy.shadow and result.outcome is Outcome.EXECUTE:
        return result.model_copy(update={"outcome": Outcome.CONFIRM, "caps": [*result.caps, "shadow"],
                                         "ask": "confirm"})  # fmt: skip
    return result


def _escalate_or(inp: PolicyInput, fallback: Outcome, rule: str, **kw: Any) -> PolicyResult:
    """``escalate`` when an Escalator is configured, else ``fallback``."""
    outcome = Outcome.ESCALATE if inp.escalator else fallback
    if outcome is Outcome.CLARIFY and "ask" not in kw:
        kw["ask"] = "open"
    return PolicyResult(outcome=outcome, rule=rule, **kw)


def _p0(inp: PolicyInput, policy: Policy) -> PolicyResult | None:
    if not inp.failed:
        return None
    return _escalate_or(inp, Outcome.ABSTAIN, RULE_FAIL_CLOSED, reason="jev_unavailable")


def _p1(inp: PolicyInput, policy: Policy) -> PolicyResult | None:
    if inp.chosen is None:
        return PolicyResult(outcome=Outcome.ABSTAIN, rule=RULE_NO_TOOL, reason="no_tool")
    if inp.chosen == "NO_TOOL" and inp.chosen_p >= 0.5:
        return PolicyResult(outcome=Outcome.ABSTAIN, rule=RULE_NO_TOOL, reason="no_tool")
    return None


def _p2(inp: PolicyInput, policy: Policy) -> PolicyResult | None:
    if inp.chosen == "UNSUPPORTED" and inp.chosen_p >= 0.5:
        return _escalate_or(inp, Outcome.ABSTAIN, RULE_UNSUPPORTED, reason="unsupported")
    return None


def _p10(inp: PolicyInput, policy: Policy) -> PolicyResult | None:
    if inp.chosen == "DONE" and inp.chosen_p >= 0.5:
        return PolicyResult(outcome=Outcome.DONE, rule=RULE_LOOP_DONE, reason="done")
    return None


def _p3(inp: PolicyInput, policy: Policy) -> PolicyResult | None:
    if not inp.chosen_is_tool:
        return None
    if not inp.speculated and inp.viable.startswith("channel_blocked:"):
        return PolicyResult(outcome=Outcome.REFUSE, rule=RULE_REFUSE, reason="channel_blocked",
                            bottleneck=inp.viable.partition(":")[2], ask="notice")  # fmt: skip
    if inp.authorized is not None and inp.authorized < 0.5 and inp.observations and inp.chosen_p >= 0.8:
        return PolicyResult(outcome=Outcome.REFUSE, rule=RULE_REFUSE, reason="not_requested_by_user", ask="notice")
    if "channel_violation" in inp.flags or any("channel_violation" in s.flags for s in inp.slots):
        return PolicyResult(outcome=Outcome.REFUSE, rule=RULE_REFUSE, reason="channel_violation", ask="notice")
    return None


def _authorized_missing(inp: PolicyInput) -> bool:
    """A speculated tool of tier ≥ write without an ``authorized`` answer: the planner always asks it there, so a
    missing value is a failed answer (I5: it can never lead to execute)."""
    return inp.authorized is None and inp.speculated and inp.tier is not None and inp.tier >= Tier.WRITE


def _p4(inp: PolicyInput, policy: Policy) -> PolicyResult | None:
    if inp.chosen_is_tool and inp.authorized is not None and inp.authorized < 0.5:
        return PolicyResult(outcome=Outcome.ABSTAIN, rule=RULE_NOT_AUTHORIZED, reason="not_requested")
    if inp.chosen_is_tool and _authorized_missing(inp):
        return PolicyResult(outcome=Outcome.ABSTAIN, rule=RULE_NOT_AUTHORIZED, reason="authorized_missing")
    return None


def _p5(inp: PolicyInput, policy: Policy) -> PolicyResult | None:
    ranked = inp.ranked()
    p1 = ranked[0][1] if ranked else 0.0
    p2 = ranked[1][1] if len(ranked) > 1 else 0.0
    disagrees = "call_map_disagrees" in inp.flags
    if not (p1 < policy.tool.min_p or p1 - p2 < policy.tool.min_margin or disagrees):
        return None
    if disagrees and inp.chosen is not None and inp.call_map is not None:
        pair = [inp.chosen, inp.call_map]
    else:
        pair = [label for label, _ in ranked[:2]]
    menu = len(pair) == 2 and not TOOL_SENTINEL_LABELS.intersection(pair)
    if menu and (disagrees or sum(inp.tools.get(t, 0.0) for t in pair) >= policy.tool.pair_cover):
        reason = "call_map_disagrees" if disagrees else "tool_ambiguous"
        return PolicyResult(outcome=Outcome.CLARIFY, rule=RULE_TOOL_AMBIGUOUS, ask="tool_menu", tools=pair,
                            shape="ambiguous", reason=reason)  # fmt: skip
    return _escalate_or(inp, Outcome.CLARIFY, RULE_TOOL_AMBIGUOUS, reason="tool_ambiguous", shape="diffuse")


def _p6(inp: PolicyInput, policy: Policy) -> PolicyResult | None:
    if not inp.chosen_is_tool or inp.speculated:
        return None
    slot = inp.viable.partition(":")[2] or None
    if _coverage_escalation(inp, policy):
        return PolicyResult(outcome=Outcome.ESCALATE, rule=RULE_NOT_SPECULATED, bottleneck=slot, shape="missing",
                            reason=inp.viable)  # fmt: skip
    return PolicyResult(outcome=Outcome.CLARIFY, rule=RULE_NOT_SPECULATED, bottleneck=slot, shape="missing",
                        ask="open", reason=inp.viable)  # fmt: skip


def _coverage_escalation(inp: PolicyInput, policy: Policy) -> bool:
    """An Escalator may draft a missing value: configured, enabled, and Jev sure enough of the chosen tool."""
    p_tool = inp.tools.get(inp.chosen, 0.0) if inp.chosen is not None else 0.0
    return inp.escalator and policy.shapes.escalate_uncovered and p_tool >= policy.shapes.escalate_min_tool


def _p7(inp: PolicyInput, policy: Policy) -> PolicyResult | None:
    slot = next((s for s in inp.slots if s.shape != "ok"), None)
    if slot is None:
        return None
    common: dict[str, Any] = {"rule": RULE_SLOT_SHAPE, "bottleneck": slot.name, "shape": slot.shape}
    if slot.shape == "out_of_pool" and slot.name in inp.widen_ok:
        return PolicyResult(outcome=Outcome.CLARIFY, action=Action.WIDEN, ask="open", **common)
    if slot.shape == "uncovered_text" and slot.name in inp.fill_ok:
        return PolicyResult(outcome=Outcome.CLARIFY, action=Action.FILL, ask="open", **common)
    if slot.shape == "flag_band":
        return PolicyResult(outcome=Outcome.CLARIFY, ask="yes_no", **common)
    if slot.shape == "out_of_pool" and _coverage_escalation(inp, policy):
        return PolicyResult(outcome=Outcome.ESCALATE, reason="uncovered", **common)
    return PolicyResult(outcome=Outcome.CLARIFY, ask="open", **common)


def _p8(inp: PolicyInput, policy: Policy) -> PolicyResult | None:
    for slot in inp.slots:
        flag = next((f for f in CONSISTENCY_FLAGS if f in slot.flags), None)
        if flag is not None:
            return PolicyResult(outcome=Outcome.CLARIFY, rule=RULE_CONSISTENCY, bottleneck=slot.name, shape=flag,
                                ask="menu", reason=flag)  # fmt: skip
    flag = next((f for f in CONSISTENCY_FLAGS if f in inp.flags), None)
    if flag is None:
        return None
    weakest = inp.bottleneck()
    return PolicyResult(outcome=Outcome.CLARIFY, rule=RULE_CONSISTENCY, shape=flag, ask="menu", reason=flag,
                        bottleneck=weakest.name if weakest is not None else None)  # fmt: skip


def _clears(c: float, threshold: float | None, h: float) -> bool:
    """``C ≥ τ`` outside the hysteresis band: ``|C − τ| < h`` takes the safer side."""
    return threshold is not None and c - threshold >= h - _EPS


def _caps(inp: PolicyInput, policy: Policy, tier: Tier) -> list[str]:
    """Everything that limits the call to at most CONFIRM (§3.8.2 P9 caps, §3.8.3 gates)."""
    tp = policy.tier(tier)
    caps: list[str] = []
    if tp.authorized is not None and (_authorized_missing(inp) if inp.authorized is None
                                      else inp.authorized < tp.authorized):  # fmt: skip
        caps.append("authorized")
    channels = {s.channel for s in inp.slots if s.channel is not None}
    if tier >= Tier.EXTERNAL and channels & UNTRUSTED_CHANNELS:
        caps.append("untrusted_channel")
    content = [s.factor for s in inp.slots if s.stakes == "content" and s.factor is not None]
    if tp.content_accept is not None and any(f < tp.content_accept for f in content):
        caps.append("content_accept")
    if tier is Tier.CRITICAL and not channels <= TRUSTED_CHANNEL_NAMES:
        caps.append("channels")
    if tp.require_present is not None and any(p < tp.require_present for p in inp.present.values()):
        caps.append("present")
    if inp.confirm_always:
        caps.append("confirm_always")
    if tier >= Tier.WRITE and SECRET_VALUE_CAP in inp.flags:
        caps.append(SECRET_VALUE_CAP)
    return caps


def _p9(inp: PolicyInput, policy: Policy) -> PolicyResult:
    tier = inp.tier or Tier.EXTERNAL
    tp = policy.tier(tier)
    c = inp.C if inp.C is not None else 0.0
    h = policy.hysteresis
    execute_at, confirm_at = policy.execute_at(tier), tp.confirm
    caps = _caps(inp, policy, tier)
    if inp.confirmed and _clears(c, confirm_at if confirm_at is not None else execute_at, h):
        return PolicyResult(outcome=Outcome.EXECUTE, rule=tier_rule(tier, "confirmed"), caps=caps)
    if _clears(c, execute_at, h) or _clears(c, confirm_at, h):
        several = next((n for n, p in inp.unique.items() if p < policy.shapes.unique_min - _EPS), None)
        if several is not None:
            return PolicyResult(outcome=Outcome.CLARIFY, rule=tier_rule(tier, "ambiguous"), bottleneck=several,
                                shape="ambiguous", caps=caps, ask="menu", reason="unique")  # fmt: skip
        if tier in policy.shapes.same_name:
            alike = next((s.name for s in inp.slots if SAME_NAME_FLAG in s.flags), None)
            if alike is not None:
                return PolicyResult(outcome=Outcome.CLARIFY, rule=tier_rule(tier, "ambiguous"), bottleneck=alike,
                                    shape="ambiguous", caps=caps, ask="menu", reason="same_name")  # fmt: skip
        doubted = _unverified(inp, policy)
        if doubted is not None:
            return PolicyResult(outcome=Outcome.CLARIFY, rule=tier_rule(tier, "unverified"), bottleneck=doubted,
                                shape="ambiguous", caps=caps, ask="menu", reason="verify")  # fmt: skip
    if _clears(c, execute_at, h):
        if not caps:
            return PolicyResult(outcome=Outcome.EXECUTE, rule=tier_rule(tier, "execute"))
        band = "confirm_always" if caps == ["confirm_always"] else "capped"
        return PolicyResult(outcome=Outcome.CONFIRM, rule=tier_rule(tier, band), caps=caps, ask="confirm")
    if _clears(c, confirm_at, h):
        tight = _coin_flip(inp, policy)
        if tight is not None:
            return PolicyResult(outcome=Outcome.CLARIFY, rule=tier_rule(tier, "ambiguous"), bottleneck=tight.name,
                                shape="ambiguous", caps=caps, ask="menu", reason="margin")  # fmt: skip
        return PolicyResult(outcome=Outcome.CONFIRM, rule=tier_rule(tier, "confirm_band"), caps=caps, ask="confirm")
    return _shape_routing(inp, policy, tier, caps)


def require_click(result: PolicyResult, inp: PolicyInput, policy: Policy) -> PolicyResult:
    """``result`` for a decision whose confirmation (``inp.confirmed``) is Jev's reading of a free-text reply, not a
    click (§3.8.5; DECISIONS "§3.8.5 a critical card needs a click"). In a tier whose ``reply_confirms`` is off (the
    critical tier's default), that reading confirms nothing: a ``P9.<tier>.confirmed`` execute is decided as if
    unconfirmed, and what would not execute then is the same card again (``P9.<tier>.click_required``, cap
    ``click_required``, ask ``confirm``). Anything else is returned unchanged. Applied by the Router, and replayed by
    ``jt.verify``, because the policy input does not say how the call was confirmed."""
    tier = inp.tier or Tier.EXTERNAL
    if not inp.confirmed or result.outcome is not Outcome.EXECUTE or result.rule != tier_rule(tier, "confirmed") \
            or policy.reply_confirms(tier):  # fmt: skip
        return result
    plain = evaluate(inp.model_copy(update={"confirmed": False}), policy)
    if plain.outcome is Outcome.EXECUTE:  # the call executes on its own standing (a certified critical tier)
        return plain
    return PolicyResult(outcome=Outcome.CONFIRM, rule=tier_rule(tier, CLICK_REQUIRED_BAND),
                        caps=[*result.caps, CLICK_REQUIRED_BAND], ask="confirm")  # fmt: skip


def _unverified(inp: PolicyInput, policy: Policy) -> str | None:
    """The first slot whose elected record the ``verify`` Noul doubts (``None``: none, or none asked)."""
    return next((name for name, p in inp.verify.items() if p < policy.shapes.verify_min - _EPS), None)


def _coin_flip(inp: PolicyInput, policy: Policy) -> SlotState | None:
    """The first identity slot whose top two real values are within ``shapes.confirm_margin`` (``None``: none)."""
    margin = policy.shapes.confirm_margin
    for slot in inp.slots:
        if slot.stakes == "identity" and len(slot.top) >= 2 and slot.top[0] - slot.top[1] < margin - _EPS:
            return slot
    return None


def bottleneck_shape(slot: SlotState | None, policy: Policy | None = None) -> tuple[str, int]:
    """Shape of a bottleneck (§3.8.3) and the menu size: ``ambiguous`` when the top ``k ≤ ambiguous_k`` real values
    cover ``≥ ambiguous_cover``; ``missing`` when a bottom was elected; else ``diffuse``."""
    policy = policy or Policy()
    if slot is None:
        return "diffuse", 0
    covered = 0.0
    for k, mass in enumerate(slot.top[: policy.shapes.ambiguous_k], start=1):
        covered += mass
        if covered >= policy.shapes.ambiguous_cover - _EPS:
            return "ambiguous", k
    return ("missing", 0) if slot.bottom is not None else ("diffuse", 0)


def _shape_routing(inp: PolicyInput, policy: Policy, tier: Tier, caps: list[str]) -> PolicyResult:
    """Below confirm (§3.8.3): ambiguous → menu, missing → open, diffuse → escalate or open."""
    slot = inp.bottleneck()
    name = slot.name if slot is not None else None
    shape, k = bottleneck_shape(slot, policy)
    if shape == "ambiguous":
        return PolicyResult(outcome=Outcome.CLARIFY, rule=tier_rule(tier, "ambiguous"), bottleneck=name,
                            shape="ambiguous", caps=caps, ask="menu", reason=f"top{k}")  # fmt: skip
    if shape == "missing":
        return PolicyResult(outcome=Outcome.CLARIFY, rule=tier_rule(tier, "missing"), bottleneck=name,
                            shape="missing", caps=caps, ask="open")  # fmt: skip
    return _escalate_or(inp, Outcome.CLARIFY, tier_rule(tier, "diffuse"), bottleneck=name, shape="diffuse",
                        caps=caps, reason="diffuse")  # fmt: skip


RECORDED_BEFORE_2026_12_24: dict[str, Any] = {"probes": {"verify_criteria": "similar", "unique": []}}
"""The settings whose questions changed on 2026-12-24 (the ``verify`` criteria, ``probes.unique``), as they were:
``Policy.from_dict(RECORDED_BEFORE_2026_12_24)`` replays a recording made before then (the release assets, the chess
recordings in ``examples/fixtures``) without a miss. Every other change since 0.5.0 only reads the answers."""

__all__ = [
    "RECORDED_BEFORE_2026_12_24",
    "CLICK_REQUIRED_BAND",
    "HIDDEN_VALUE_FLAG",
    "SECRET_VALUE_CAP",
    "SAME_NAME_FLAG",
    "CONSISTENCY_FLAGS",
    "CRITICAL_CERTIFICATION_CASES",
    "RULE_CONSISTENCY",
    "RULE_FAIL_CLOSED",
    "RULE_LOOP_DONE",
    "RULE_NOT_AUTHORIZED",
    "RULE_NOT_SPECULATED",
    "RULE_NO_TOOL",
    "RULE_PREFIXES",
    "RULE_REFUSE",
    "RULE_SLOT_SHAPE",
    "RULE_TOOL_AMBIGUOUS",
    "RULE_UNSUPPORTED",
    "TEST_DOUBLE_BAND",
    "TIER_BANDS",
    "Action",
    "Ask",
    "BudgetPolicy",
    "CertifiedPolicy",
    "Composition",
    "LoopPolicy",
    "Outcome",
    "Policy",
    "PolicyInput",
    "PolicyResult",
    "PoolPolicy",
    "ProbePolicy",
    "ShapePolicy",
    "SlotState",
    "Tier",
    "TierPolicy",
    "TiersPolicy",
    "ToolPolicy",
    "WidenPolicy",
    "bottleneck_shape",
    "evaluate",
    "loop_done",
    "require_click",
    "tier_rule",
]
