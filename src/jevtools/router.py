"""The Router (spec §9.1): compile a round, ask Jev, decode, compose, apply the policy, emit a Decision and a Trace.

The round loop is written once, as a generator that yields *effects* (ask Jev, call the Filler, the Escalator or
the text LLM) and receives their results; :meth:`Router.decide` drives it synchronously (split calls in a thread
pool) and :meth:`Router.adecide` asynchronously (split calls with ``asyncio.gather``).

Internal actions (§3.8.1): ``widen`` through a resolver's optional ``widen`` hook (≤ ``widen.max_rounds``), ``fill``
through the Filler (≤ 1 per decision), a re-plan after a speculation miss, and the Escalator's gate round. Backend
failures fail closed (P0) after 422 isolation: the offending family is dropped and the call re-sent once.

Resume (§3.8.5): a click binds the chosen value with ``p = 1`` (channel ``user``) without a Jev call — a click on a
complete-call option (external/critical) or on ``ok`` is a confirmation; a free-text reply compiles one resume round
(the pending tool's fan-out plus the ``reply`` Choice). Delayed calls are revalidated (TOCTOU) before execution.
The Router holds no kind-specific logic: everything about values goes through resolvers.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import math
import re
import threading
import time
import unicodedata
import warnings
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from jevtools import templates
from jevtools.backends.base import Backend, is_test_double
from jevtools.backends.errors import BackendError, BackendFault, JevProtocolError, JevValidationError
from jevtools.ballot import Ballot, BallotOption, BallotQuestion
from jevtools.budget import TokenEstimator
from jevtools.candidates import CANCEL, NO_TOOL, Candidate, Channel, Pool, display_value, least_trusted, value_key
from jevtools.canonical import jsonable, sha256_of
from jevtools.confidence import Composition, IsotonicCalibrator, confidence
from jevtools.context import (
    MAX_NESTING,
    TOO_DEEP,
    Context,
    Message,
    Mode,
    Observation,
    Turn,
    _nested_deeper,
    _number_key,
    _structured,
    _text_number,
    call_arguments,
    parse_arguments,
    result_text,
    search_echo_key,
)
from jevtools.decision import (
    AlternativeReport,
    Bottleneck,
    Confidence,
    Decision,
    DecisionIds,
    DecisionUsage,
    Pending,
    PendingAction,
    Prompt,
    SlotReport,
    ToolCall,
)
from jevtools.decode import (
    Decoded,
    ToolDecode,
    bind_unasked,
    bind_value,
    choice_mass,
    collect_answers,
    decode_answers,
    decode_reply,
    policy_input,
    value_origin,
    with_cancel,
    with_decision,
    with_tool,
)
from jevtools.errors import (
    InvalidCallError,
    InvalidSelectionError,
    JevtoolsError,
    PendingClaimedError,
    PendingScopeError,
    PendingSpentError,
    TraceStoreError,
    UnknownPendingError,
    UsageError,
    unknown_name,
)
from jevtools.extract.base import Mention, Mentions, SourceText, run_extractors, trusted_leaf
from jevtools.extract.locales import get_locale
from jevtools.extract.numbers import extract as extract_numbers
from jevtools.extract.tokens import tokenize
from jevtools.fallback import Escalator, FillCandidate, Filler, FillRequest, ObservationPreview, ProposedCall, TextLLM
from jevtools.feedback import FeedbackLog, Label, label_of
from jevtools.kinds.base import ResolveContext, SlotResult, context_digests, get_resolver, resolve_default
from jevtools.kinds.derived import SECRET_DISPLAY
from jevtools.kinds.ref import RefResolver
from jevtools.marks import SCOPE_STATE, SharedCards, is_mark, store_lock
from jevtools.plan import (
    PoolKey,
    RoundPlan,
    ToolChoice,
    compile_round,
    favoured_tools,
    first_stage,
    followup_ballot,
    inject_candidates,
    is_two_stage,
    merge_ballots,
    second_stage,
)
from jevtools.policy import (
    CLICK_REQUIRED_BAND,
    HIDDEN_VALUE_FLAG,
    RULE_NO_TOOL,
    RULE_NOT_SPECULATED,
    RULE_SLOT_SHAPE,
    SECRET_VALUE_CAP,
    TEST_DOUBLE_BAND,
    Action,
    Outcome,
    Policy,
    PolicyInput,
    PolicyResult,
    Tier,
    bottleneck_shape,
    evaluate,
    require_click,
    tier_rule,
)
from jevtools.prompts import (
    Actions,
    AltChoice,
    Binding,
    clarify_menu,
    confirm_card,
    grid_menu,
    open_question,
    parse_short_reply,
    refuse_notice,
    tool_menu,
    yes_no_menu,
)
from jevtools.qid import TOOL_QID
from jevtools.redact import (
    ID_KEY,
    SECRET_MARKER,
    Redactor,
    holds_marker,
    redact_value,
    secret_pattern,
    secret_tag,
    strong_secret,
)
from jevtools.spec.catalog import Catalog, ToolLike, strip_xjev
from jevtools.spec.constraints import ConstraintContext
from jevtools.spec.models import SlotSpec, ToolSpec
from jevtools.spec.schema import fit_schema, validate
from jevtools.trace import RoundRecord, StoreBodies, Trace, build_trace, call_record, sign_trace, trace_key_bytes
from jevtools.trace_store import TraceStore
from jevtools.validate import Limits, cached_limits
from jevtools.wire import Answer, DecisionRequest, DecisionResponse, NoulAnswer

Revalidator = Callable[[ToolDecode, Context], list[str]]
"""TOCTOU hook: problems that forbid executing a delayed call (empty list = still valid)."""
LIVE_MAX = 256
"""Pending decisions (handles and click-resume state) kept in memory: expired ones are dropped on every insert, the
oldest beyond this bound are evicted (a handle no longer held is safely recompiled on resume)."""
_log = logging.getLogger("jevtools.router")

REPLY_PREFIXES = ("say ", "tell her ", "tell him ", "tell them ")
WIDEN_STAGES = ("bucket", "hierarchy")
"""Coverage-round stages (§4.6): ranking pages plus a group Choice, then the items of the top groups."""


# --------------------------------------------------------------------------------------------------------------------
# Effects (what the flow asks its driver to do)
# --------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Ask:
    requests: list[DecisionRequest]


@dataclass(frozen=True)
class CallResult:
    """Outcome of one Jev call: a response or the backend error, and the latency."""

    response: DecisionResponse | None
    error: BackendError | None
    latency_ms: int


@dataclass(frozen=True)
class _Fill:
    request: FillRequest


@dataclass(frozen=True)
class _Escalate:
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    decision: Decision


@dataclass(frozen=True)
class _Text:
    messages: list[dict[str, Any]]


@dataclass(frozen=True)
class _Store:
    """Record the decision's trace in :attr:`Router.trace_store` (answered with a :class:`_Put`)."""

    trace: Trace


@dataclass(frozen=True)
class _Put:
    """What a :class:`_Store` effect did: the store's digest, or the class name of what it raised (``cause``)."""

    digest: str | None
    cause: str | None


Effect = _Ask | _Fill | _Escalate | _Text | _Store
Flow = Generator[Effect, Any, Decision]


# --------------------------------------------------------------------------------------------------------------------
# Per-decision state
# --------------------------------------------------------------------------------------------------------------------


@dataclass
class _Usage:
    jev_calls: int = 0
    tokens: int = 0
    cost: float | None = None
    llm_calls: int = 0

    def add(self, response: DecisionResponse) -> None:
        self.tokens += response.usage.input_tokens or 0
        if response.usage.cost is not None:
            self.cost = (self.cost or 0.0) + response.usage.cost

    def to_model(self) -> DecisionUsage:
        return DecisionUsage(jev_calls=self.jev_calls, jev_input_tokens=self.tokens, llm_calls=self.llm_calls,
                             cost_usd=self.cost)  # fmt: skip


_SCOPE: ContextVar[str | None] = ContextVar("jevtools_router_scope", default=None)
"""The requester scope of the decision or resume running (``scope`` of :meth:`Router.decide`, :meth:`Router.resume`
and their async forms): every :class:`_Session` of it carries it (:attr:`_Session.scope`)."""


@contextmanager
def _scoped(scope: str | None) -> Iterator[None]:
    token = _SCOPE.set(scope)
    try:
        yield
    finally:
        _SCOPE.reset(token)


@dataclass
class _Session:
    """One decision: its context, rounds, usage and the user bindings that survive re-decodes."""

    ctx: Context
    mode: Mode
    tool_choice: ToolChoice
    rounds: list[RoundRecord] = field(default_factory=list)
    usage: _Usage = field(default_factory=_Usage)
    notes: list[str] = field(default_factory=list)
    resumed_from: str | None = None
    widen_rounds: int = 0
    widen_exhausted: set[str] = field(default_factory=set)
    fills: int = 0
    respeculated: bool = False
    escalated: bool = False
    confirmed_call: tuple[str, str] | None = None
    """The call the user confirmed (``ok``, or a complete-call option): ``(tool, canonical arguments digest)``. It
    confirms only a decoded call equal to it (§3.8.5: the option showed the whole resulting call)."""
    confirmed_by_reply: bool = False
    """``confirmed_call`` came from the backend's reading of a free-text reply (the ``reply`` Choice), not from a
    click: in a tier whose ``reply_confirms`` is off (critical, by default) it confirms nothing
    (:func:`~jevtools.policy.require_click`), and under ``test_double_cap`` a test double's reading is not the user's
    confirmation either."""
    bindings: dict[str, tuple[Any, float, str | None]] = field(default_factory=dict)
    """User bindings (clicks, reply picks, passthrough) applied after every decode: slot → (value, p, label)."""
    tool_pick: tuple[str, float] | None = None
    """A tool the user picked (a reply read as a tool-menu option) at its ``p``; ``NO_TOOL``: a cancel
    (:func:`~jevtools.decode.with_cancel`), which no later ``tool`` answer outvotes."""
    verified: set[tuple[str, tuple[str, ...], str]] = field(default_factory=set)
    """``(tool, slot path, value key)`` of every elected record a ``verify`` round has asked about."""
    replanned: bool = False
    """Set on the re-plan after a failed TOCTOU check (no second revalidation loop)."""
    loop: bool = False
    """A resume (or recompile) of a prompt raised in loop mode: the round still asks ``done_after`` (§6.1)."""
    unstated: tuple[str, ...] = ()
    """Slots of a checked write-side call the card holds: a number only the proposer states (``C3.check.unstated``)
    or a value only an untrusted tool result showed before the user typed it (:attr:`relayed`). Confirming the card
    makes their values the user's."""
    relayed: tuple[str, ...] = ()
    """Those of :attr:`unstated` held for a value only a tool result showed (``C6.check.relayed``)."""
    checked: bool = False
    """The decision checks a call another component proposed (:meth:`Router.check`), or follows a reply to such a
    decision's card: its card records it (``pending.state["checked"]``)."""
    check_reply: bool = False
    """A free-text reply to a check card: only the card's own call, confirmed, may execute (:meth:`Router._build`
    shows anything else as a new card), and numbers read inside codes are not offered (:func:`_stated_mentions`)."""
    card_rounds: list[RoundRecord] | None = None
    """A free-text reply read as a check card's ``ok``: the card's rounds, which decided the bindings it bound (the
    reply's rounds only read the reply). The trace records them before the reply's, so ``jt.verify`` re-decodes the
    bindings from them; they are not this decision's rounds (``Decision.rounds``, ids, usage)."""
    gate_rounds: int | None = None
    """An escalation's gate re-asked the tool and did not elect the drafted tool (:meth:`Router._escalate`): the
    decision is the one before it, and its last ``gate_rounds`` rounds are the gate's (``outcome["gate_rounds"]``,
    which ``jt.verify`` leaves out of the re-decode)."""
    scope: str | None = field(default_factory=_SCOPE.get)
    """Who the decision is for beyond its context (``scope`` of :meth:`Router.decide`: ``jevtools serve``'s
    principal, through the adapter's :func:`~jevtools.adapters.pending.pending_scope`): mixed into the ids and the
    call identity of its cards, so two requesters with the same context and conversation never share a pending id,
    and one's reply spends nothing of the other's (DECISIONS "§7.2.4 pending ids and marks per requester")."""

    @property
    def in_loop(self) -> bool:
        """Whether this decision is an agent-loop step (loop mode, or a resume of a loop-mode prompt)."""
        return self.mode == "loop" or self.loop


@dataclass
class _State:
    """The decode view of the current same-state rounds."""

    plan: RoundPlan
    ballot: Ballot
    answers: dict[str, Answer]
    pools: dict[PoolKey, Pool]
    dropped: set[PoolKey] = field(default_factory=set)
    decoded: Decoded | None = None
    failure: BaseException | None = None


@dataclass
class _Live:
    """What a click resume needs, kept in memory by pending id."""

    session: _Session
    state: _State
    tool: str | None


@dataclass(frozen=True)
class _Built:
    """A decision assembled but not yet committed (:meth:`Router._assemble`, :meth:`Router._commit`)."""

    session: _Session
    state: _State | None
    result: PolicyResult
    pending: Pending | None
    decision: Decision
    tool: str | None


# --------------------------------------------------------------------------------------------------------------------
# Router
# --------------------------------------------------------------------------------------------------------------------


def _probed_limits(backend: Backend) -> Limits:
    """The limits ``jevtools probe`` measured for this backend and model (spec §8.7), else the defaults. An
    unreadable limits file is reported and ignored: the defaults are the conservative documented values."""
    try:
        return cached_limits(backend) or Limits()
    except (OSError, ValueError) as exc:
        warnings.warn(f"jevtools: ignoring the probed limits file of {backend.name}/{backend.model}: {exc}",
                      UserWarning, stacklevel=3)  # fmt: skip
        return Limits()


class Router:
    """Decide tool calls with Jev (spec §9.1).

    ``tools`` is a :class:`~jevtools.spec.catalog.Catalog` or anything :meth:`Catalog.from_any` accepts (compiled
    against ``context``'s sources). ``revalidate`` replaces the default TOCTOU check; ``calibrators`` map a tier to
    a fitted :class:`~jevtools.confidence.IsotonicCalibrator`. Without ``limits``, the limits ``jevtools probe``
    cached for this backend and model are used (:func:`~jevtools.validate.cached_limits`), else the defaults.

    ``test_double_cap=True`` (what ``jevtools serve`` sets unless ``dev``) shows a call the policy would execute as a
    confirm card instead (rule ``P9.<tier>.test_double``, cap ``test_double``) when the backend is an offline test
    double (:func:`~jevtools.backends.base.is_test_double`) and the tool is not read-tier; the user's click still
    executes it. ``Router.check(verify=False)`` asks the backend nothing, so it is not capped. Off by default, so
    examples and tests on the simulator or a script keep executing.

    ``id_key`` keys the HMAC the decision ids mix in when a decision holds a secret (DECISIONS "§3.5.1 / §14
    secrets never leave the host"): records hash only the redacted documents, so two requesters that differ only in
    a secret still get different trace, pending and call ids and idempotency keys. Without it the process's random
    key is used (:data:`jevtools.redact.ID_KEY`): the ids of a decision without a secret never depend on it, but
    those of one with a secret differ between processes, so a host that dedupes on idempotency keys across restarts
    sets the same ``id_key`` (32 random bytes kept as a secret) on every process.

    ``trace_key`` signs every trace the router writes (DECISIONS "§3.9 signed traces"): the trace carries
    ``signature``, an HMAC-SHA256 of its canonical document under the key (:func:`~jevtools.trace.sign_trace`), and
    ``jt.verify(trace, key=...)`` fails a trace that is unsigned, signed under another key or changed since. Use a key
    of its own (32 random bytes, kept as a secret, never the ``id_key``), shared by the processes whose traces one
    audit verifies. Without it traces are unsigned and byte-identical to those of earlier versions.

    ``trace_store`` (a :class:`~jevtools.trace_store.TraceStore`, e.g. a
    :class:`~jevtools.trace_store.DirectoryTraceStore`) records every decision the router returns, its signed,
    redacted trace, before the decision's card is remembered and before any card is spent. ``adecide``/``aresume``
    await the store's ``aput`` when it defines one (else ``put`` runs on the event loop). A store that raises fails
    the decision closed: :class:`~jevtools.errors.TraceStoreError` (the store's own exception is not chained;
    ``cause_type`` names it), no decision, and nothing committed: no card remembered, none spent, no feedback card
    kept (DECISIONS "§3.9 / §9.1 the trace store is stored inside the flow, before the card").

    ``pending_store`` (a :class:`~jevtools.adapters.pending.PendingStore`, shared with the other workers and with
    restarts, and one ``id_key`` with them) holds what the router otherwise keeps in memory only: the ids it spent
    (a kept handle of an answered card is refused by every router sharing the store), the resume it is running for a
    pending id (a second resume of it is refused there too) and the live cards of each call (claiming one spends the
    others, whichever router raised them). A store shared by processes defines ``atomic()``
    (:class:`~jevtools.adapters.pending.SharedPendingStore`; DECISIONS "§7.2.4 pending cards across processes").
    Without one, all of this is the router's own.
    """

    def __init__(
        self,
        tools: Catalog | Sequence[ToolLike],
        *,
        backend: Backend,
        policy: Policy | None = None,
        context: Context | None = None,
        filler: Filler | None = None,
        escalator: Escalator | None = None,
        text_llm: TextLLM | None = None,
        limits: Limits | None = None,
        trace_store: TraceStore | None = None,
        estimator: TokenEstimator | None = None,
        calibrators: Mapping[str, IsotonicCalibrator] | None = None,
        revalidate: Revalidator | None = None,
        store_bodies: StoreBodies = "full",
        feedback: FeedbackLog | None = None,
        test_double_cap: bool = False,
        id_key: bytes | str | None = None,
        trace_key: bytes | str | None = None,
        pending_store: Any = None,
    ) -> None:
        self.context = context or Context()
        sources = list(self.context.sources.values())
        self.catalog = tools if isinstance(tools, Catalog) else Catalog.from_any(tools, sources=sources)
        self.backend = backend
        self.policy = policy or Policy()
        self.filler = filler
        self.escalator = escalator
        self.text_llm = text_llm
        self.limits = (limits if limits is not None else _probed_limits(backend)).within_budget(self.policy.budget)
        self.trace_store = trace_store
        self.estimator = estimator or TokenEstimator(self.limits.chars_per_token)
        self.calibrators = dict(calibrators or {})
        self.revalidate = revalidate or self.default_revalidate
        self.store_bodies = store_bodies
        self.feedback = feedback
        self.test_double_cap = test_double_cap
        self.id_key = id_key.encode("utf-8") if isinstance(id_key, str) else id_key or ID_KEY
        self.trace_key = trace_key_bytes(trace_key) if trace_key is not None else None
        self.pending_store = pending_store
        self._shared = SharedCards(pending_store, self.id_key) if pending_store is not None else None
        """Spent ids, resume claims and the live cards of each call, kept in :attr:`pending_store` for every router
        sharing it (``None``: in memory only)."""
        self.pendings: dict[str, Pending] = {}
        self._live: dict[str, _Live] = {}
        self._spent: dict[str, str] = {}
        """Cards a reply brought back under a new id (``P9.<tier>.click_required``): the answered id → the new one.
        A kept handle of an answered card is refused (:meth:`_resume_flow`); at most :data:`LIVE_MAX`, oldest out.
        A card raised again under an answered id spends the card it came back as (:meth:`_remember`)."""
        self._call_of: dict[str, tuple[str, str, str]] = {}
        """The call each live card shows, by pending id: ``(requester_sha256, tool, arguments digest)``. Resuming a
        card spends every other live card of the same call (:meth:`_claimed`), so of two cards of one call (a reply
        read as neither ok nor cancel, a reply turn sent again) only the first answered can run it. In memory only (it
        hashes the real arguments)."""
        self._resuming: set[str] = set()
        """Pending ids a resume is running for (:meth:`_claimed`): a second resume of one id meanwhile is refused."""
        self._claims = threading.Lock()
        self._cards: dict[str, Decision] = {}
        """Confirm cards awaiting the user's verdict, by pending id (only with ``feedback``)."""
        self._verdicts: dict[str, tuple[Decision, Label]] = {}
        """The verdict on a confirm card being resumed, by its pending id: written to :attr:`feedback` once the
        resumed decision is stored and committed (:meth:`_log_verdict`), and dropped once written; a resume that
        raises before writes none and keeps the card, one whose verdict is written does not put the card back."""
        self._sources_ok: set[frozenset[str]] = set()
        """Source-name sets the catalog's declared sources were checked against (:meth:`_checked`)."""

    # -- identity -----------------------------------------------------------------------------------------------

    @property
    def backend_name(self) -> str:
        """The backend's ``name`` (class name as a fallback)."""
        return str(getattr(self.backend, "name", type(self.backend).__name__))

    @property
    def model(self) -> str:
        """The model id sent on the wire."""
        return str(getattr(self.backend, "model", ""))

    def round_limits(self) -> Limits:
        """Limits with the learned token ratio of this backend and model (§5.5)."""
        ratio = self.estimator.ratio(self.backend_name, self.model)
        return self.limits.model_copy(update={"token_ratio": ratio})

    def _redactor(self, ctx: Context) -> Redactor:
        """The redactor of this catalog and ``ctx``'s profile: the secret paths, and the one outward view every text
        this decision sends or records goes through (DECISIONS "§3.5.1 / §14 secrets in every outward text")."""
        return Redactor.of(self.catalog, ctx)

    # -- public API ---------------------------------------------------------------------------------------------

    def context_for(self, messages: str | Sequence[Message | Turn], context: Context | None = None) -> Context:
        """``context`` (or the router's) with the conversation replaced by ``messages``."""
        return (context or self.context).with_messages(messages)

    def _checked(self, ctx: Context) -> Context:
        """``ctx``, once every source a slot declares is registered in it; else
        :class:`~jevtools.errors.CatalogError` naming the tool, the slot, the source and the closest registered name.
        Checked per request, not at construction: a router may be built before its sources are known (a whole
        Context passed to ``decide``, the proxy's per-request sources)."""
        names = frozenset(ctx.sources)
        if names not in self._sources_ok:
            self.catalog.check_sources(names)
            self._sources_ok.add(names)
        return ctx

    def compile(
        self,
        messages: str | Sequence[Message | Turn],
        *,
        context: Context | None = None,
        mode: Mode = "turn",
        tool_choice: ToolChoice = "auto",
    ) -> Ballot:
        """The round-1 Ballot, without any network call (tests, lint, explain)."""
        ctx = self._checked(self.context_for(messages, context))
        return compile_round(self.catalog, ctx, self.policy, mode=mode, tool_choice=tool_choice,
                             limits=self.round_limits(), has_filler=self.filler is not None).ballot  # fmt: skip

    def decide(
        self,
        messages: str | Sequence[Message | Turn],
        *,
        context: Context | None = None,
        tool_choice: ToolChoice = "auto",
        parallel_tool_calls: bool = False,
        mode: Mode = "turn",
        scope: str | None = None,
    ) -> Decision:
        """Decide the next action for ``messages`` (``parallel_tool_calls`` is accepted; multi-intent segmentation
        is not part of this version, so one call is decided). ``scope``: who the decision is for beyond the context
        (an authenticated principal; :attr:`_Session.scope`), mixed into its ids and its cards' call identity; a
        card raised under one scope resumes only under it (:class:`~jevtools.errors.PendingScopeError`)."""
        with _scoped(scope):
            session = _Session(ctx=self._checked(self.context_for(messages, context)), mode=mode,
                               tool_choice=tool_choice)  # fmt: skip
            return self._drive(self._flow(session))

    async def adecide(
        self,
        messages: str | Sequence[Message | Turn],
        *,
        context: Context | None = None,
        tool_choice: ToolChoice = "auto",
        parallel_tool_calls: bool = False,
        mode: Mode = "turn",
        scope: str | None = None,
    ) -> Decision:
        """Async :meth:`decide` (split calls run concurrently with ``asyncio.gather``)."""
        with _scoped(scope):
            session = _Session(ctx=self._checked(self.context_for(messages, context)), mode=mode,
                               tool_choice=tool_choice)  # fmt: skip
            return await self._adrive(self._flow(session))

    def check(
        self,
        messages: str | Sequence[Message | Turn],
        call: ProposedCall | Mapping[str, Any],
        *,
        context: Context | None = None,
        mode: Mode = "turn",
        verify: bool = True,
    ) -> Decision:
        """Check a call another component proposed (an LLM agent's tool call), argument values unchanged.

        0. Declared arguments only: a call carrying an argument the tool does not declare (a key that is no slot, a
           field a declared object does not list) is refused (rule ``C4.check.undeclared``, bottleneck: its path),
           since nothing grounds it and an executor may still pass it on.
        1. Grounding (code): each proposed value must be an admitted candidate of its slot's pool. Write-side identity
           slots admit only values from the user or a trusted source, so an id or address the conversation does not
           support fails here (rule ``C1.check.ungrounded``, bottleneck: the argument), as does a missing required
           argument.
        2. Verification (Jev, one round): the tool's ``authorized`` Noul and a ``verify`` Noul per proposed identity
           value ("is this the record the request refers to?").
        3. The proposed values are bound with their candidates' channels (identity values at their verify
           probability) and the policy decides: ``execute`` (run ``decision.call``: the proposed arguments),
           ``confirm`` (show ``decision.prompt``), anything else: do not run it.

        With ``verify=False`` only step 1 runs (no Jev call): a grounded call executes (rule ``C2.check.grounded``;
        the critical tier still only confirms), an ungrounded one is blocked.

        A number counts as grounded when the user's turns state it (digits, separators, magnitudes, number words) or a
        trusted lookup returns it. An amount or a small count that neither states is the proposer's own (channel
        ``generated``, never ``user``): a read may still run, but a write, external or critical call carrying one is
        at most confirmed (rule ``C3.check.unstated``, bottleneck: the argument).

        Something that is no call of a catalog tool raises :class:`~jevtools.errors.InvalidCallError` (a
        ``ValueError``). Its message names neither the proposed arguments nor the name (an injected proposer may put
        a profile secret in either, and exception messages reach logs): only the name's length and the closest
        catalog name."""
        proposed = ProposedCall.coerce(call)
        if proposed is None:
            raise InvalidCallError("not a tool call")
        if proposed.name not in self.catalog:
            message, suggestion = unknown_name("not a call of a known tool", proposed.name, self.catalog.names)
            raise InvalidCallError(message, suggestion=suggestion)
        named: ToolChoice = {"type": "function", "function": {"name": proposed.name}}
        session = _Session(ctx=self._checked(self.context_for(messages, context)), mode=mode, tool_choice=named)
        return self._drive(self._check_flow(session, proposed, verify=verify))

    def _check_flow(self, s: _Session, proposed: ProposedCall, *, verify: bool = True) -> Flow:
        tool = self.catalog.get(proposed.name)
        s.checked = True
        _, undeclared = undeclared_arguments(tool, proposed.arguments)
        # a refusal's bottleneck is an argument path the proposer wrote, which the outcome (the requester's side)
        # carries: a profile secret beyond guessing standing in it is the marker there, a guessable one is not (it
        # would tell the proposer which value it wrote is the secret); the records scrub every profile secret
        # (DECISIONS "§9.1 / §14 a check refusal's bottleneck")
        view = self._redactor(s.ctx)
        if undeclared:
            # nothing grounds an argument the tool does not declare, and an executor may still pass it on
            s.notes.append(f"check: arguments {tool.name} does not declare: "
                           f"{', '.join(str(view.requester(p)) for p in undeclared)}")  # fmt: skip
            refused = PolicyResult(outcome=Outcome.REFUSE, rule=RULE_CHECK_UNDECLARED,
                                   bottleneck=str(view.requester(undeclared[0])), shape="undeclared",
                                   reason="undeclared")  # fmt: skip
            return (yield from self._finish(s, None, refused, None, proposed=proposed))
        copied = _secret_copies(tool, proposed.arguments, s.ctx, self.catalog)
        if copied:
            # a profile secret the proposer wrote into an argument that is not secret (an injected host LLM sending
            # an API key out in a message body): refused, and the call is not recorded, since only its secret paths
            # would be redacted and the trace, x_jev and explain would keep the secret in clear
            s.notes.append(f"check: a secret value of the profile in an argument that is not secret: "
                           f"{', '.join(copied)}")  # fmt: skip
            refused = PolicyResult(outcome=Outcome.REFUSE, rule=RULE_CHECK_SECRET,
                                   bottleneck=str(view.requester(copied[0])), shape="secret",
                                   reason="secret")  # fmt: skip
            return (yield from self._finish(s, None, refused, None))
        plan = self._compile(s, tool_choice=s.tool_choice, extra_candidates=self._drafted(proposed))
        state = _State(plan=plan, ballot=plan.ballot, answers={}, pools=dict(plan.pools))
        picks: dict[str, tuple[Any, list[Candidate]]] = {}
        ungrounded: list[str] = []
        unstated: list[str] = []
        relayed: list[str] = []
        observations = s.ctx.all_observations()
        by_step = {o.step: o for o in observations}
        sources = _grounding_sources(s.ctx, observations)
        shown_first = _ToolShown(s.ctx, sources) if tool.tier >= Tier.WRITE else None
        for slot in tool.slots:
            if slot.name not in proposed.arguments:
                if slot.required and resolve_default(tool, slot, s.ctx) is None:
                    ungrounded.append(slot.name)
                continue
            fitted = fit_schema(proposed.arguments[slot.name], slot.json_schema)
            pool = plan.pools.get((tool.name, slot.path))
            admitted = {value_key(c.value): c for c in (pool.candidates if pool else [])}
            # a list is grounded element by element (its pool holds the items); anything else as a whole
            parts = fitted if slot.kind == "list" and isinstance(fitted, list) else [fitted]
            # a pooled value whose only support is a lookup repeating its own argument is grounded like any other
            pooled = [admitted.get(value_key(v)) for v in parts]
            pooled = [None if c is not None and _echoed_by(c, by_step) else c for c in pooled]
            matched = [c or _composed(v, sources, slot.name) for c, v in zip(pooled, parts, strict=True)]
            # a number the extractor read inside a code, a time or an ordinal (4WQ150, 9:30, 2nd) was not stated
            matched = [_composed(m.value, sources, slot.name) if m is not None and _misread(m, sources) else m
                       for m in matched]  # fmt: skip
            # a drafted number is grounded like a composed one: the user's or a lookup's, else the proposer's own
            matched = [(_composed(m.value, sources, slot.name) or m) if m is not None and _unstated(m) else m
                       for m in matched]  # fmt: skip
            # a value the user only repeated after the assistant said it is the assistant's, not the user's
            echoed = [m is not None and m.effective_channel is Channel.USER and _echoed(m.value, s.ctx, sources)
                      for m in matched]  # fmt: skip
            matched = [None if e else m for m, e in zip(matched, echoed, strict=True)]
            # a value the user typed after only an untrusted tool result had shown it keeps that origin: a write's
            # identity or amount slot holding one is shown on a card (C6.check.relayed), never run unseen
            if shown_first is not None and any(sp.stakes == "identity" or sp.is_quantity for sp in slot.walk()):
                traced = [_as_relayed(m) if m is not None and m.effective_channel is Channel.USER
                          and shown_first.relayed(m.value) else m for m in matched]  # fmt: skip
                if any(t is not m for t, m in zip(traced, matched, strict=True)):
                    relayed.append(slot.name)
                matched = traced
            # a key of a free-form object is data the proposer wrote: grounded like a string
            loose = [k for k in _open_keys(fitted, slot.json_schema) if _grounded_leaf("", k, sources) is None]
            if loose:
                s.notes.append(f"check: {slot.name} has keys nothing supports: {', '.join(map(repr, loose[:6]))}")
            if fitted is None or loose or any(m is None for m in matched):
                ungrounded.append(slot.name)
                redactor = self._redactor(s.ctx)
                offered = [display_value(redactor.value(tool, slot.name, c.value))
                           for c in (pool.candidates if pool else [])][:6]  # fmt: skip
                shown = redactor.value(tool, slot.name, proposed.arguments[slot.name])
                s.notes.append(f"check: {slot.name} proposed {display_value(shown)!r}; offered {offered}")
            else:
                picks[slot.name] = (fitted, [m for m in matched if m is not None])
                if any(_unstated(m) for m in matched if m is not None):
                    unstated.append(slot.name)
        # a number only the proposer states, or a value only an untrusted tool result showed before the user typed
        # it, never runs a write-side call: it is shown for confirmation
        hold = tool.tier >= Tier.WRITE and bool(unstated or relayed)
        if unstated:
            s.notes.append(f"check: numbers neither the user nor a trusted lookup states: {', '.join(unstated)}")
        if relayed:
            s.notes.append(f"check: values only a tool result showed before the user typed them: {', '.join(relayed)}")
        if ungrounded:
            s.notes.append(f"check: not supported by the conversation or a trusted source: {', '.join(ungrounded)}")
            blocked = PolicyResult(outcome=Outcome.CLARIFY, rule=RULE_CHECK_UNGROUNDED, bottleneck=ungrounded[0],
                                   shape="out_of_pool", ask="open", reason="ungrounded")  # fmt: skip
            return (yield from self._finish(s, None, blocked, None, proposed=proposed))
        # every argument is grounded, so the tool can be filled whatever the plan's own pools found
        tools = [t.model_copy(update={"viable": "ok", "speculated": True}) if t.name == tool.name else t
                 for t in plan.ballot.tools]  # fmt: skip
        state.ballot = plan.ballot.model_copy(update={"tools": tools})
        verifying: dict[str, list[BallotQuestion]] = {
            name: [RefResolver.verify_question(tool, tool.slot(name), BallotOption.from_candidate(c), i)
                   for i, c in enumerate(found)]
            for name, (_, found) in picks.items() if verify and tool.slot(name).stakes == "identity"}  # fmt: skip
        questions = [q for q in plan.ballot.questions if q.tool == tool.name and q.family == "authorized"] \
            if verify else []  # fmt: skip
        questions += [q for qs in verifying.values() for q in qs]
        if questions:
            ballot = followup_ballot(state.ballot, questions, mode=plan.ballot.mode, limits=self.round_limits())
            asked = yield from self._ask(s, ballot, state, merged=False)
            state.ballot = asked if asked is not None else ballot
        self._decode(s, state)
        if state.decoded is not None and state.decoded.decision is not None:
            rc = replace(state.plan.rc, questions=state.ballot.by_qid)
            td = state.decoded.decision
            for name, (value, found) in picks.items():
                p = 1.0
                for q in verifying.get(name, []):
                    answer = state.answers.get(q.qid)
                    p *= answer.noul if isinstance(answer, NoulAnswer) else 0.0
                channel = least_trusted(*[c.effective_channel for c in found]) if found else Channel.USER
                single = len(found) == 1 and tool.slot(name).kind != "list"
                label = found[0].label if single else None
                # the matched row's attributes, so a sibling's default_from <name>.<attr> resolves against them
                attrs = found[0].attrs if single else None
                td = bind_value(td, name, value, rc, p=p, channel=channel, label=label, attrs=attrs,
                                prov={"proposed": True, "from": [c.prov for c in found][:5]})  # fmt: skip
            # an argument the call leaves out was not asked: its default, else omitted (never a decoded value)
            td = bind_unasked(td, [sl.name for sl in tool.slots if sl.name not in proposed.arguments], rc)
            state.decoded = with_decision(state.decoded, td)
        holding = [*unstated, *relayed]
        rule, why = (RULE_CHECK_UNSTATED, "unstated") if unstated else (RULE_CHECK_RELAYED, "relayed")
        held = PolicyResult(outcome=Outcome.CONFIRM, rule=rule, bottleneck=holding[0], shape="out_of_pool",
                            ask="confirm", reason=why) if hold else None  # fmt: skip
        s.unstated = tuple(holding) if hold else ()
        s.relayed = tuple(relayed) if hold else ()
        critical = tool.tier >= Tier.CRITICAL
        # a write-side call carrying a profile secret beyond guessing outside its secret paths (one the user typed:
        # C5 refused any other) is shown on a card first, verified or not, as the policy's cap does it for a decided
        # call (secret_value; DECISIONS "§3.5.1 / §14 the requester sees no hidden value")
        capped = tool.tier >= Tier.WRITE and self._unguessable_in(s.ctx, tool, proposed.arguments)
        caps = [SECRET_VALUE_CAP] if capped else []
        shown = critical or capped
        grounded = PolicyResult(outcome=Outcome.CONFIRM if shown else Outcome.EXECUTE, rule=RULE_CHECK_GROUNDED,
                                ask="confirm" if shown else None, caps=caps, reason="grounded")  # fmt: skip
        if not verify:
            if held is not None and capped:
                held = held.model_copy(update={"caps": [*held.caps, *caps]})
            return (yield from self._finish(s, state, held or grounded, None))
        state, result, inp = yield from self._policy_loop(s, state)
        if not s.rounds and held is None and result.outcome is Outcome.EXECUTE:
            # nothing was asked (a read tool with no identity argument to verify): Jev decided nothing, so the
            # execute is the grounded check's own (C2.check.grounded, no policy input), as with verify=False
            s.notes.append("check: nothing to verify; the call is grounded")
            return (yield from self._finish(s, state, grounded, None))
        if held is not None and inp is not None:
            result = self._hold_unstated(tool, state, result, inp, held, s.unstated)
        return (yield from self._finish(s, state, result, inp))

    def _hold_unstated(
        self,
        tool: ToolSpec,
        state: _State,
        result: PolicyResult,
        inp: PolicyInput,
        held: PolicyResult,
        unstated: Sequence[str],
    ) -> PolicyResult:
        """The policy's verdict on a verified write-side call that carries numbers only the proposer states, or
        values only an untrusted tool result showed before the user typed them: an execute or a confirm becomes the
        ``C3.check.unstated`` (``C6.check.relayed``) confirmation. Their ``generated`` (``tool_output``) channel is
        outside an identity slot's allow-list, and that I2 violation is not an injection when the held values are its
        only cause: the policy then decides without it (an ``authorized`` doubt still abstains), capped at
        confirm."""
        td = state.decoded.decision if state.decoded is not None else None
        if result.outcome is Outcome.REFUSE and result.reason == "channel_violation" and td is not None:
            violating = {sl.name for sl in tool.slots for r in [td.slots.get(sl.name)]
                         if r is not None and not r.is_bottom and r.channel is not None and not r.prov.get("default")
                         and r.channel not in sl.channels and value_origin(r) not in sl.channels}  # fmt: skip
            if violating <= set(unstated):
                slots = [sl.model_copy(update={"flags": [f for f in sl.flags if f != "channel_violation"]})
                         for sl in inp.slots]  # fmt: skip
                flags = [f for f in inp.flags if f != "channel_violation"]
                result = evaluate(inp.model_copy(update={"slots": slots, "flags": flags}), self.policy)
        if result.outcome in (Outcome.EXECUTE, Outcome.CONFIRM):
            return held.model_copy(update={"caps": [*result.caps, str(held.reason)]})
        return result

    def resume(
        self,
        pending: Pending | str,
        *,
        selection: str | None = None,
        reply: str | None = None,
        context: Context | None = None,
        scope: str | None = None,
    ) -> Decision:
        """Resume a confirm/clarify: ``selection`` is a click on an option id; ``reply`` is free text (a reply that
        equals an option number, an option text, ``yes``/``ok``/``send`` or ``cancel`` counts as a click). A resume
        claims the pending id while it runs: another resume of it meanwhile (a second thread, a gathered
        ``aresume``) raises :class:`~jevtools.errors.PendingClaimedError` (:meth:`_claimed`); so does one in another
        router sharing :attr:`pending_store`. An id this router does not hold raises
        :class:`~jevtools.errors.UnknownPendingError` before anything is claimed (unless :attr:`pending_store` holds a
        card of it for this requester: :meth:`_refuse_scope`), a spent card
        :class:`~jevtools.errors.PendingSpentError` (all three are ``KeyError`` subclasses), a click on no option of
        the card
        :class:`~jevtools.errors.InvalidSelectionError` and a resume with neither a selection nor a reply
        :class:`~jevtools.errors.UsageError` (both ``ValueError`` subclasses). ``scope``: the one the card was raised
        under (:meth:`decide`); a handle raised under another scope is refused
        (:class:`~jevtools.errors.PendingScopeError`) before anything is claimed or spent, in any router that resumes
        it (:meth:`_refuse_scope`)."""
        with _scoped(scope):
            self._refuse_scope(pending, context)
            with self._claimed(pending, context):
                return self._drive(self._resume_flow(pending, selection, reply, context))

    async def aresume(
        self,
        pending: Pending | str,
        *,
        selection: str | None = None,
        reply: str | None = None,
        context: Context | None = None,
        scope: str | None = None,
    ) -> Decision:
        """Async :meth:`resume`."""
        with _scoped(scope):
            self._refuse_scope(pending, context)
            with self._claimed(pending, context):
                return await self._adrive(self._resume_flow(pending, selection, reply, context))

    def _scope_tag(self, scope: str | None) -> str | None:
        """What a card's handle records of the scope it was raised under (``pending.state["scope"]``): a keyed tag, so
        the handle names no principal; ``None`` without a scope (the handle records nothing, as before scopes)."""
        return None if scope is None else secret_tag(self.id_key, "scope", scope)

    def _refuse_scope(self, pending: Pending | str, context: Context | None) -> None:
        """Refuse a resume of a card raised for another requester (:class:`~jevtools.errors.PendingScopeError`): another
        context than the live decision's, or another scope than the one the handle records (``state["scope"]``,
        :meth:`_scope_tag`), live or not, so a router that did not raise the card (another worker sharing
        :attr:`pending_store`, this one after a restart or an eviction) refuses it too. It runs before
        :meth:`_claimed`, so a refused resume claims nothing and spends no other card of the call.

        A str id this router does not hold is refused here as an id never issued
        (:class:`~jevtools.errors.UnknownPendingError`, the message :meth:`_pending` gives), before anything is
        claimed, unless :attr:`pending_store` holds a card of it for this requester (:meth:`_stored_card`), whose
        handle is then checked like a held one. A guessed or leaked id of another requester's card therefore places no
        ``resuming`` mark (which raced its owner's reply) and says nothing of whether the card is spent or being
        resumed (DECISIONS "§7.2.4 a str id is checked before it is claimed")."""
        handle = pending if isinstance(pending, Pending) else self.pendings.get(str(pending))
        if handle is None:
            handle = self._stored_card(pending, context)
        live = self._live.get(handle.pending_id)
        if context is not None and live is not None and context.requester_sha256 != live.session.ctx.requester_sha256:
            raise PendingScopeError(f"{handle.pending_id} was raised for a different requester (user profile or "
                                    "sources); resume it with that requester's context",
                                    pending_id=handle.pending_id)  # fmt: skip
        scope = _SCOPE.get()
        if (live is not None and live.session.scope != scope) or handle.state.get("scope") != self._scope_tag(scope):
            raise PendingScopeError(f"{handle.pending_id} was raised under another requester scope; resume it under "
                                    "that scope", pending_id=handle.pending_id)  # fmt: skip

    def _stored_card(self, pending: Pending | str, context: Context | None) -> Pending:
        """The card :attr:`pending_store` holds for a str id this router does not hold, read without claiming
        anything, for the requester resuming it; :class:`~jevtools.errors.UnknownPendingError` (as :meth:`_pending`
        raises it) when there is none. The card is looked up only under the key the adapters store this requester's
        cards under (:func:`~jevtools.adapters.pending.pending_key` under its
        :func:`~jevtools.adapters.pending.pending_scope`, or under the router scope the resume runs in when it has
        one, as :func:`~jevtools.adapters.pending.decide_turn` passes it), so another requester's card is never
        reached, whatever its id. A card under that key is this requester's for as long as it lives: the key is a
        hash of the scope and the id, and :func:`~jevtools.adapters.pending.remember` writes only a card of that
        scope there, so the check cannot be made stale before the claim that follows it."""
        if self.pending_store is None or not isinstance(pending, str):
            raise self._unknown(pending)
        from jevtools.adapters.pending import pending_key, pending_scope  # the adapters import the router

        scope = _SCOPE.get()
        if scope is None:
            scope = pending_scope(self, context if context is not None else self.context)
        with store_lock(self.pending_store):  # a read only: a store shared by processes reads inside atomic()
            held: Pending | None = self.pending_store.get(pending_key(pending, scope))
        if (held is None or is_mark(held) or held.pending_id != pending or held.state.get(SCOPE_STATE) != scope
                or held.expired()):  # fmt: skip
            raise self._unknown(pending)
        return held

    @staticmethod
    def _unknown(pending: object) -> UnknownPendingError:
        # the id is the caller's text: its length only (exception messages are records)
        size = f"a {len(pending)}-character id" if isinstance(pending, str) else f"a {type(pending).__name__}"
        return UnknownPendingError(f"unknown pending id ({size})")

    @contextmanager
    def _claimed(self, pending: Pending | str, context: Context | None = None) -> Iterator[None]:
        """Hold ``pending``'s id while a resume runs. Two replies to one card resumed at once each awaited Jev and
        brought the card back under its own id; both stayed live, and a click on each ran the call twice under two
        idempotency keys. The second resume is refused instead (:class:`~jevtools.errors.PendingClaimedError`, a
        ``KeyError``), before it asks anything; once the first has finished, a card it brought back has spent the id
        (:attr:`_spent`). Claiming a card spends every other live card of the same call, and a resume of one is
        refused while another card of its call is being resumed (:attr:`_call_of`). With a :attr:`pending_store`,
        the claim, the spent ids and the call's cards are the store's, so this holds across every router sharing it
        (:class:`~jevtools.marks.SharedCards`). A spent id the store refuses
        (:class:`~jevtools.errors.PendingSpentError`) names the live card that replaced it only when
        :meth:`_refuse_scope` checked the scope of the spent card's handle: a str id another worker raised may be
        another requester's (DECISIONS "§7.2.4 SharedCards.claim refusals")."""
        pending_id = pending.pending_id if isinstance(pending, Pending) else str(pending)
        call = self._call_of.get(pending_id)
        if call is None and self._shared is not None and isinstance(pending, Pending) and pending.call is not None:
            # a kept handle this router did not raise (another router sharing the store did): the call it shows, for
            # the requester it will resume as (a spent one is refused by the claim before any card is spent)
            call = (_requester(context or self.context, _SCOPE.get()), *_call_key(pending.call))
        token: str | None = None
        with self._claims:
            if pending_id in self._resuming:
                raise PendingClaimedError(f"pending {pending_id!r} is being resumed; resume the decision that resume "
                                          "returns", pending_id=pending_id)  # fmt: skip
            if call is not None and any(self._call_of.get(other) == call for other in self._resuming):
                raise PendingClaimedError(f"another card of the call {pending_id!r} shows is being resumed",
                                          pending_id=pending_id, sibling=True)  # fmt: skip
            siblings: list[str] = []
            if self._shared is not None:
                try:
                    token, siblings = self._shared.claim(pending_id, call)  # spent or resumed elsewhere: refused
                except PendingSpentError:
                    checked = isinstance(pending, Pending) or pending_id in self.pendings  # _refuse_scope checked it
                    live = self._shared.spent(pending_id) if checked else None
                    if live is None:
                        raise
                    raise PendingSpentError(
                        f"pending {pending_id!r} was answered, or another card of its call was: "
                        f"the call's card is {live!r}",
                        pending_id=pending_id,
                    ) from None
            self._resuming.add(pending_id)
            if call is not None:
                # one call has one live card: answering this one spends every other card of the call (a card a reply
                # read as neither ok nor cancel brought back, one a reply turn sent again raised), so two clicks
                # cannot run the call under two idempotency keys
                siblings += [i for i, c in self._call_of.items() if c == call and i != pending_id]
            for other in dict.fromkeys(siblings):
                if other != pending_id:
                    self._spend(other, pending_id)
        try:
            yield
        finally:
            with self._claims:
                self._resuming.discard(pending_id)
            if self._shared is not None and token is not None:
                self._shared.release(pending_id, call, token)

    # -- drivers ------------------------------------------------------------------------------------------------

    def _drive(self, flow: Flow) -> Decision:
        value: Any = None
        try:
            while True:
                try:
                    effect = flow.send(value)
                except StopIteration as stop:
                    return stop.value  # type: ignore[no-any-return]
                value = self._perform(effect)
        finally:
            # an effect that raised (a backend's propagating error, a filler, a cancellation): roll the flow back now
            # (a resume keeps its card and leaves no verdict), inside the caller's claim, not at garbage collection
            flow.close()

    async def _adrive(self, flow: Flow) -> Decision:
        value: Any = None
        try:
            while True:
                try:
                    effect = flow.send(value)
                except StopIteration as stop:
                    return stop.value  # type: ignore[no-any-return]
                value = await self._aperform(effect)
        finally:
            flow.close()

    def _perform(self, effect: Effect) -> Any:
        if isinstance(effect, _Store):
            assert self.trace_store is not None
            try:
                return _Put(self.trace_store.put(effect.trace), None)
            except Exception as exc:  # noqa: BLE001 - a failed put fails the decision closed (_finish)
                return _Put(None, type(exc).__name__)
        if isinstance(effect, _Ask):
            if len(effect.requests) == 1:
                return [self._call(effect.requests[0])]
            with ThreadPoolExecutor(max_workers=min(8, len(effect.requests))) as pool:
                return list(pool.map(self._call, effect.requests))
        if isinstance(effect, _Fill):
            assert self.filler is not None
            return self.filler.fill(effect.request)
        if isinstance(effect, _Escalate):
            assert self.escalator is not None
            return self.escalator.escalate(effect.messages, effect.tools, effect.decision)
        assert self.text_llm is not None
        return self.text_llm.complete(effect.messages)

    async def _aperform(self, effect: Effect) -> Any:
        if isinstance(effect, _Store):
            store = self.trace_store
            assert store is not None
            aput = getattr(store, "aput", None)
            try:
                if callable(aput):
                    return _Put(await aput(effect.trace), None)
                # a put-only store is called on the loop, as before (a thread-bound store keeps working)
                return _Put(store.put(effect.trace), None)
            except Exception as exc:  # noqa: BLE001 - as in _perform
                return _Put(None, type(exc).__name__)
        if isinstance(effect, _Ask):
            return list(await asyncio.gather(*(self._acall(r) for r in effect.requests)))
        if isinstance(effect, _Fill):
            assert self.filler is not None
            return await self.filler.afill(effect.request)
        if isinstance(effect, _Escalate):
            assert self.escalator is not None
            return await self.escalator.aescalate(effect.messages, effect.tools, effect.decision)
        assert self.text_llm is not None
        return await self.text_llm.acomplete(effect.messages)

    def _call(self, request: DecisionRequest) -> CallResult:
        start = time.perf_counter()
        try:
            response = self.backend.decide(request)
        except Exception as exc:  # noqa: BLE001 - the backend object's failure is a failed call (P0), see _failed
            return CallResult(None, self._failed(exc), _ms(start))
        return _received(response, start)

    async def _acall(self, request: DecisionRequest) -> CallResult:
        start = time.perf_counter()
        try:
            response = await self.backend.adecide(request)
        except Exception as exc:  # noqa: BLE001 - as in _call
            return CallResult(None, self._failed(exc), _ms(start))
        return _received(response, start)

    def _failed(self, exc: Exception) -> BackendError:
        """The backend error a call that raised ``exc`` fails with (DECISIONS "§8.4 a backend that raises or returns
        garbage"): a typed :class:`BackendError` as it is; any other ``Exception`` raised by the backend object (a
        custom backend's bug, a raw transport or parser error, in a split round's worker thread or a gathered task
        alike) as a :class:`BackendFault`, logged with its traceback, so the round fails closed (P0) and the trace
        records it. A :class:`~jevtools.errors.JevtoolsError` that is no backend error (a replay cassette's miss) is
        jevtools' own loud signal and propagates, as does every ``BaseException`` (``KeyboardInterrupt``, a
        cancelled task), but only when its class sets ``propagates_from_backend``: the typed errors that replace a
        builtin raise, and every :class:`~jevtools.errors.PendingError`, fail the round closed like the builtin did
        (DECISIONS "§8.4 a typed error raised inside a backend"). Exceptions raised by jevtools' own code outside the
        backend call are not caught."""
        if isinstance(exc, BackendError):
            return exc
        if isinstance(exc, JevtoolsError) and type(exc).propagates_from_backend:
            raise exc
        _log.warning("jevtools: the backend %s raised %s; the round fails closed (P0)", self.backend_name,
                     type(exc).__name__, exc_info=exc)  # fmt: skip
        return BackendFault.of(exc)

    # -- the round loop -----------------------------------------------------------------------------------------

    def _flow(
        self,
        s: _Session,
        *,
        pending: Pending | None = None,
        reply_options: Sequence[Mapping[str, str]] | None = None,
        extra: Mapping[PoolKey, Sequence[Candidate]] | None = None,
        tool_choice: ToolChoice | None = None,
        card: _Live | None = None,
    ) -> Flow:
        """Plan → ask → decode → policy loop → finish. ``card``: the live check card a free-text reply answers."""
        choice = s.tool_choice if tool_choice is None else tool_choice
        if choice == "none":
            result = PolicyResult(outcome=Outcome.ABSTAIN, rule=RULE_NO_TOOL, reason="tool_choice_none")
            return (yield from self._finish(s, None, result, None))
        plan = self._compile(
            s, tool_choice=choice, pending=pending, reply_options=reply_options, extra_candidates=extra
        )
        state = yield from self._round(s, plan)
        if pending is not None and state.decoded is not None:
            confirm = _confirming(state, pending) if card is not None else None
            if card is not None and confirm is not None:
                # the reply confirms the check card: bind the values it showed, as the click would (never re-decided)
                return (yield from self._click(pending, card, confirm, s.ctx, reply=s))
            if self._apply_reply(s, state, pending):
                # a reply read as CANCEL ends the card as the cancel click does: the round's own tool answer, which
                # a self-contradicting upstream may still give to the write, cannot re-elect it
                assert state.decoded is not None
                cancelled = PolicyResult(outcome=Outcome.ABSTAIN, rule=RULE_NO_TOOL, reason="cancelled")
                return (yield from self._finish(s, state, cancelled, self._policy_input(s, state.decoded)))
        state, result, inp = yield from self._policy_loop(s, state)
        if result.outcome is Outcome.ESCALATE and self.escalator is not None and not s.escalated:
            return (yield from self._escalate(s, state, result, inp))
        return (yield from self._finish(s, state, result, inp, delayed=s.resumed_from is not None))

    def _compile(self, s: _Session, **kw: Any) -> RoundPlan:
        if s.check_reply and kw.get("mentions") is None:
            kw["mentions"] = _stated_mentions(s.ctx, self.catalog)
        return compile_round(self.catalog, s.ctx, self.policy, mode=s.mode, limits=self.round_limits(),
                             has_filler=self.filler is not None, round=len(s.rounds) + 1, **kw)  # fmt: skip

    def _round(self, s: _Session, plan: RoundPlan) -> Generator[Effect, Any, _State]:
        """Ask one full round and decode it (fail closed on backend or protocol errors)."""
        state = _State(plan=plan, ballot=plan.ballot, answers={}, pools=dict(plan.pools))
        if not plan.ballot.questions:  # nothing to ask (no tools, or a named tool that was not speculated)
            # the round is recorded with no calls, so the trace holds the Ballot its decision decodes (jt.verify)
            record = RoundRecord(round=len(s.rounds) + 1, mode=plan.ballot.mode, ballot_sha256=plan.ballot.sha256)
            self._record(s, record, plan.ballot, [], [])
            s.rounds.append(record)
            self._decode(s, state)
            return state
        if self._staged(plan.ballot):
            return (yield from self._staged_round(s, plan, state))
        answered = yield from self._ask(s, plan.ballot, state, merged=False)
        if answered is not None:
            state.ballot = answered
            self._decode(s, state)
        return state

    def _staged(self, ballot: Ballot) -> bool:
        """Whether a round asks the tool first (``tool.two_stage_min``): a large ballot with a ``tool`` question."""
        return is_two_stage(ballot, self.policy)

    def _staged_round(self, s: _Session, plan: RoundPlan, state: _State) -> Generator[Effect, Any, _State]:
        """Ask the questions no tool owns (the ``tool`` Choice) first, then, in a same-state round, only the
        questions of the tools Jev favoured (``tool.stage2_min``, at most ``tool.stage2_max``); other tools count as
        not speculated. Both rounds decode together (I4: same state)."""
        limits = self.round_limits()
        first = first_stage(plan.ballot, limits)
        asked = yield from self._ask(s, first, state, merged=False)
        if asked is None:
            return state
        favoured = favoured_tools(plan.ballot, state.answers.get(TOOL_QID), self.policy)
        narrowed, second = second_stage(plan.ballot, asked, favoured, limits)
        if second is not None:
            answered = yield from self._ask(s, second, state, merged=True)
            if answered is None:
                return state
            narrowed = merge_ballots(narrowed, answered)
        state.ballot = narrowed
        self._decode(s, state)
        return state

    def _ask(
        self, s: _Session, ballot: Ballot, state: _State, *, merged: bool
    ) -> Generator[Effect, Any, Ballot | None]:
        """Send a Ballot; on a 422 naming questions, drop their families and re-send the failed calls once.
        Returns the Ballot that was answered (``None`` and ``state.failure`` set when the round failed)."""
        limits = self.round_limits()
        requests = ballot.to_requests(self.model, id_mode=limits.id_mode,
                                      object_instructions=limits.instructions_as_object)  # fmt: skip
        results: list[CallResult] = yield _Ask(requests)
        s.usage.jev_calls += len(requests)
        record = RoundRecord(round=len(s.rounds) + 1, mode=ballot.mode, ballot_sha256=ballot.sha256, merged=merged)
        s.rounds.append(record)
        failed = [i for i, r in enumerate(results) if r.error is not None]
        if failed:
            retried = yield from self._isolate(s, ballot, requests, results, failed, state)
            if retried is None:
                self._record(s, record, ballot, requests, results)
                return None
            ballot, requests, results = retried
            record.ballot_sha256 = ballot.sha256
        self._record(s, record, ballot, requests, results)
        try:
            answers, notes = collect_answers(ballot, [r.response for r in results if r.response is not None],
                                             id_mode=limits.id_mode)  # fmt: skip
        except JevProtocolError as exc:
            state.failure = exc
            return None
        s.notes += notes
        state.answers.update(answers)
        return ballot

    def _isolate(
        self,
        s: _Session,
        ballot: Ballot,
        requests: list[DecisionRequest],
        results: list[CallResult],
        failed: list[int],
        state: _State,
    ) -> Generator[Effect, Any, tuple[Ballot, list[DecisionRequest], list[CallResult]] | None]:
        """422 isolation (§5.6): drop the offending qids' families and re-send the failed calls once."""
        drop = self._droppable(ballot, [results[i].error for i in failed])
        if drop is None:
            state.failure = next(r.error for r in results if r.error is not None)
            return None
        s.notes.append(f"422 isolation: dropped {sorted(drop)} (logged as a bug)")
        state.dropped |= {(q.tool, q.path) for q in ballot.questions if q.qid in drop and q.tool and q.path}
        calls = [[qid for qid in call if qid not in drop] for call in ballot.call_plan()]
        kept_calls = [i for i, call in enumerate(calls) if call]
        trimmed = Ballot.model_validate({**ballot.model_dump(), "questions": [q for q in ballot.questions
                                         if q.qid not in drop], "calls": [calls[i] for i in kept_calls]}
                                        ).hiding(ballot)  # fmt: skip
        limits = self.round_limits()
        new_requests = trimmed.to_requests(self.model, id_mode=limits.id_mode,
                                           object_instructions=limits.instructions_as_object)  # fmt: skip
        # A kept call is re-sent when it failed, or when its wire ids changed (opaque ids renumber over the trimmed
        # Ballot, so an old response would be keyed by ids the trimmed Ballot no longer sends).
        old_ids, new_ids = ballot.wire_ids(limits.id_mode), trimmed.wire_ids(limits.id_mode)
        resend = [j for j, i in enumerate(kept_calls)
                  if i in failed or any(old_ids[q] != new_ids[q] for q in calls[i])]  # fmt: skip
        again: list[CallResult] = (yield _Ask([new_requests[j] for j in resend])) if resend else []
        s.usage.jev_calls += len(resend)
        merged = [results[i] for i in kept_calls]
        for j, result in zip(resend, again, strict=True):
            merged[j] = result
        if any(r.error is not None for r in merged):
            state.failure = next(r.error for r in merged if r.error is not None)
            return None
        return trimmed, new_requests, merged

    @staticmethod
    def _droppable(ballot: Ballot, errors: Sequence[BaseException | None]) -> set[str] | None:
        """The qids to drop (whole slot families), or ``None`` when the failure cannot be isolated: only slot
        questions (a tool and a path) are isolatable. Tool-level questions — ``tool``, ``reply``, and the gates
        ``T.authorized``, ``T.joint[.G]``, ``T.done_after`` — fail closed (P0): dropping a gate would remove a check
        instead of failing it (I5)."""
        wire_to_qid = {w: q for q, w in ballot.wire_ids("dotted").items()}
        wire_to_qid.update({w: q for q, w in ballot.wire_ids("opaque").items()})
        named: set[str] = set()
        for error in errors:
            if not isinstance(error, JevValidationError) or error.request_level() or not error.qids():
                return None
            named |= {wire_to_qid.get(w, w) for w in error.qids()}
        by_qid = ballot.by_qid
        if not named <= set(by_qid) or any(not (by_qid[q].tool and by_qid[q].path) for q in named):
            return None
        drop = set(named)
        for qid in named:
            question = by_qid[qid]
            drop |= {q.qid for q in ballot.questions if q.tool == question.tool and q.path == question.path}
        return drop

    def _record(
        self,
        s: _Session,
        record: RoundRecord,
        ballot: Ballot,
        requests: list[DecisionRequest],
        results: list[CallResult],
    ) -> None:
        """Fill a round record (Ballot, bodies), count usage and feed the token estimator."""
        record.ballot = ballot.to_doc() if self.store_bodies == "full" else None
        record.calls = []
        for request, result in zip(requests, results, strict=False):
            body = request.to_wire()
            record.calls.append(call_record(
                backend=self.backend_name, model=self.model, request=body, response=result.response,
                latency_ms=result.latency_ms, error=str(result.error) if result.error else None,
                store_bodies=self.store_bodies,
            ))  # fmt: skip
            if result.response is not None:
                s.usage.add(result.response)
                self.estimator.observe(body, result.response.usage, backend=self.backend_name, model=self.model)

    def _decode(self, s: _Session, state: _State) -> None:
        """Decode the merged answers and re-apply the session's user bindings."""
        rc = replace(state.plan.rc, questions=state.ballot.by_qid)
        decoded = decode_answers(state.ballot, state.answers, rc, pools=state.pools, dropped=state.dropped)
        state.decoded = self._apply_bindings(s, decoded, rc)

    def _apply_bindings(self, s: _Session, decoded: Decoded, rc: ResolveContext) -> Decoded:
        if s.tool_pick is not None:
            name, p = s.tool_pick
            decoded = with_cancel(decoded, p) if name == NO_TOOL else with_tool(decoded, name, p)
        td = decoded.decision
        if td is None or not s.bindings:
            return decoded
        for name, (value, p, label) in s.bindings.items():
            if name in td.slots:
                td = bind_value(td, name, value, rc, p=p, label=label, prov={"user": True})
        return with_decision(decoded, td)

    def _policy_loop(
        self, s: _Session, state: _State
    ) -> Generator[Effect, Any, tuple[_State, PolicyResult, PolicyInput | None]]:
        """Evaluate; run internal rounds (re-plan after a speculation miss, widen, fill) while the policy asks."""
        while True:
            if state.failure is not None or state.decoded is None:
                inp = PolicyInput(failed=True, escalator=self._can_escalate(s))
                return state, evaluate(inp, self.policy), inp
            decoded = state.decoded
            if self._speculation_miss(s, decoded):
                s.respeculated = True
                s.confirmed_call = None  # the re-plan elects another tool: nothing shown on the card applies
                s.notes.append(f"speculation miss: {decoded.chosen} ({decoded.viability(decoded.chosen or '')[0]})")
                plan = self._compile(s, tool_choice=s.tool_choice, speculate_only=[decoded.chosen])
                state = yield from self._round(s, plan)
                continue
            inp = self._policy_input(s, decoded)
            result = evaluate(inp, self.policy)
            if result.action is Action.WIDEN:
                if not (yield from self._widen(s, state, result.bottleneck or "")):
                    s.widen_exhausted.add(result.bottleneck or "")
                continue
            if result.action is Action.FILL:
                if not (yield from self._fill(s, state, result.bottleneck or "")):
                    s.fills += 1
                continue
            if result.outcome in (Outcome.EXECUTE, Outcome.CONFIRM) and not inp.confirmed:
                questions = self._verify_questions(s, state)
                if questions:
                    yield from self._followup(s, state, questions, mode="verify")
                    continue
            return state, result, inp

    def _verify_questions(self, s: _Session, state: _State) -> list[BallotQuestion]:
        """Follow-up ``verify`` Nouls for a call about to be shown (§3.8.3): one per identity REF slot whose elected
        record was not typed by its key, bound by the user, verified already (the first round verifies the
        best-anchored record, so this round runs only when Jev elected another one) or supplied or implied by a
        sibling's row (``defaulted``/``implied``: decode ignores their verify); tiers ``policy.probes.verify``."""
        td = state.decoded.decision if state.decoded is not None else None
        if td is None or td.tool.tier not in self.policy.probes.verify:
            return []
        out: list[BallotQuestion] = []
        for slot in td.tool.slots:
            result = td.slots.get(slot.name)
            hook = getattr(get_resolver(slot.kind), "verify", None)
            if not callable(hook) or slot.stakes != "identity" or len(slot.path) != 1 or result is None \
                    or result.is_bottom or "defaulted" in result.flags or "implied" in result.flags \
                    or slot.name in s.bindings or slot.name in td.verify:  # fmt: skip
                continue
            key = (td.tool.name, slot.path, value_key(result.value))
            if key in s.verified:
                continue
            asked = [q for q in state.ballot.questions if q.family == "slot" and q.tool == td.tool.name
                     and q.path == slot.path]  # fmt: skip
            option = next((o for q in asked for o in q.options if value_key(o.value) == key[2]), None)
            index = sum(q.family == "verify" and q.tool == td.tool.name and q.path == slot.path
                        for q in state.ballot.questions)  # fmt: skip
            question = hook(td.tool, slot, option, index) if option is not None else None
            if question is None:
                continue
            s.verified.add(key)
            out.append(question)
        return out

    def _speculation_miss(self, s: _Session, decoded: Decoded) -> bool:
        chosen = decoded.chosen
        if s.respeculated or chosen is None or chosen not in self.catalog or chosen in decoded.tools:
            return False
        viable, _ = decoded.viability(chosen)
        return viable in ("ok", "budget") and decoded.tool_dist.get(chosen, 0.0) >= self.policy.tool.min_p

    def _can_escalate(self, s: _Session) -> bool:
        return self.escalator is not None and not s.escalated

    def _policy_input(self, s: _Session, decoded: Decoded) -> PolicyInput:
        td = decoded.decision
        comp = self._composition(td)
        widen_ok: list[str] = []
        fill_ok: list[str] = []
        if td is not None:
            for slot in td.tool.slots:
                resolver = get_resolver(slot.kind)
                if callable(getattr(resolver, "widen", None)) and s.widen_rounds < self.policy.widen.max_rounds \
                        and slot.name not in s.widen_exhausted:  # fmt: skip
                    widen_ok.append(slot.name)
                if self._fillable(s, slot):
                    fill_ok.append(slot.name)
        confirmed = td is not None and s.confirmed_call is not None and _decode_key(td) == s.confirmed_call
        inp = policy_input(decoded, comp, escalator=self._can_escalate(s), widen_ok=widen_ok, fill_ok=fill_ok,
                           confirmed=confirmed, loop=s.in_loop)  # fmt: skip
        if td is not None:
            flags = self._secret_flags(s.ctx, td)
            if flags:
                inp = inp.model_copy(update={"flags": [*inp.flags, *flags]})
        return inp

    def _secret_flags(self, ctx: Context, td: ToolDecode) -> list[str]:
        """The policy-input flags of the profile secrets the values of ``td`` hold outside its secret paths:
        ``hidden_value`` when every record and outward text shows one as the marker (it changes no outcome: the
        requester may have written the value, and a card that came only then would tell them it is the secret), and
        the cap ``secret_value`` when one is beyond guessing (:func:`jevtools.redact.unguessable`: a write-side call
        is shown on a card first, which tells nobody anything they could not already know; DECISIONS "§3.5.1 / §14
        the requester sees no hidden value")."""
        redactor = self._redactor(ctx)
        if not redactor.secrets and not redactor.unguessable:
            return []
        shown = [redact_value(value, redactor.slot_paths(td.tool, name)) for name, value in td.arguments.items()]
        flags = [HIDDEN_VALUE_FLAG] if any(redactor.hides(value) for value in shown) else []
        if self._unguessable_in(ctx, td.tool, td.arguments):
            flags.append(SECRET_VALUE_CAP)
        return flags

    def _unguessable_in(self, ctx: Context, tool: ToolSpec, arguments: Mapping[str, Any]) -> bool:
        """Whether ``arguments`` of ``tool`` hold a profile secret beyond guessing outside the tool's secret paths
        (:func:`jevtools.redact.unguessable`): what caps a write-side call at a card (``secret_value``)."""
        redactor = self._redactor(ctx)
        if not redactor.unguessable:
            return False
        return any(redactor.holds_unguessable(redact_value(value, redactor.slot_paths(tool, name)))
                   for name, value in arguments.items())  # fmt: skip

    def _restored(self, s: _Session, value: Any) -> tuple[Any, bool]:
        """An LLM's reply or drafted value (it read the outward view) with the marker back as the hidden value it
        stands for (:meth:`jevtools.redact.Redactor.restore_in`), and whether that was possible."""
        if not holds_marker(value):
            return value, True
        return self._redactor(s.ctx).restore_in(value, s.ctx)

    def _restored_call(self, s: _Session, proposed: ProposedCall | None) -> ProposedCall | None:
        """The Escalator's proposed call with each argument restored (:meth:`_restored`); an argument whose marker
        could stand for more than one value is left out, so it is never bound as the literal marker."""
        if proposed is None or not holds_marker(proposed.arguments):
            return proposed
        arguments: dict[str, Any] = {}
        for name, value in proposed.arguments.items():
            restored, ok = self._restored(s, value)
            if ok:
                arguments[name] = restored
            else:
                s.notes.append(f"escalator drafted {name} with the secret marker, which stands for more than one "
                               "value: left out")  # fmt: skip
        return proposed.model_copy(update={"arguments": arguments})

    def _fillable(self, s: _Session, slot: SlotSpec) -> bool:
        if self.filler is None or s.fills >= 1 or Channel.GENERATED not in slot.channels:
            return False
        return slot.fallback == "fill" or (slot.fallback is None and slot.stakes == "content")

    def _composition(self, td: ToolDecode | None) -> Composition | None:
        if td is None:
            return None
        return confidence(td.factors, td.tool.tier, J=td.joint, policy=self.policy, calibrators=self.calibrators)

    # -- internal rounds ----------------------------------------------------------------------------------------

    def _widen(self, s: _Session, state: _State, slot_name: str) -> Generator[Effect, Any, bool]:
        """One coverage round through the resolver's optional ``widen(tool, slot, pool, rc, stage)`` hook (stage
        ``bucket``, then ``hierarchy`` with the previous group distribution); ``False`` when no strategy remains."""
        td = state.decoded.decision if state.decoded is not None else None
        if td is None:
            return False
        slot = td.tool.slot(slot_name)
        key = (td.tool.name, slot.path)
        stage = WIDEN_STAGES[min(s.widen_rounds, len(WIDEN_STAGES) - 1)]
        slot_key = ResolveContext.slot_key(td.tool, slot)
        request = {"stage": stage, "round": s.widen_rounds + 1, "groups": _group_mass(state, td.tool.name, slot.path)}
        rc = replace(state.plan.rc, questions=state.ballot.by_qid, round=len(s.rounds) + 1, mode="widen",
                     widen={**state.plan.rc.widen, slot_key: request})  # fmt: skip
        pool = state.pools.get(key) or Pool(tool=td.tool.name, path=slot.path, kind=slot.kind)
        widened, questions = get_resolver(slot.kind).widen(td.tool, slot, pool, rc, stage)  # type: ignore[attr-defined]
        if not questions:
            return False
        s.widen_rounds += 1
        state.pools[key] = widened
        return (yield from self._followup(s, state, list(questions), mode="widen"))

    def _fill(self, s: _Session, state: _State, slot_name: str) -> Generator[Effect, Any, bool]:
        """One FILL: the Filler proposes, the candidates join the pool as ``generated``, Jev elects them. Questions
        identical to already-answered ones reuse their answers (FILL does not change the state)."""
        td = state.decoded.decision if state.decoded is not None else None
        if td is None:
            return False
        slot = td.tool.slot(slot_name)
        redactor = self._redactor(s.ctx)
        outward = redactor.outward(s.ctx)  # the Filler reads what Jev reads: no profile secret
        request = FillRequest(
            tool=td.tool.name, tool_description=td.tool.description, request=outward.request,
            history=outward.history, frozen=_frozen_arguments(td, slot_name, redactor),
            slots={slot_name: strip_xjev(slot.json_schema)},
            observations=[ObservationPreview.of(o) for o in outward.all_observations()],
        )  # fmt: skip
        proposals: list[FillCandidate] = yield _Fill(request)
        s.usage.llm_calls += 1
        s.fills += 1
        extra = []
        for i, p in enumerate(proposals):
            if slot_name not in p.values:
                continue
            value, ok = self._restored(s, p.values[slot_name])  # the Filler read the outward view
            if not ok:
                s.notes.append(f"filler proposal {i} holds the secret marker, which stands for more than one value: "
                               "left out")  # fmt: skip
                continue
            extra.append(Candidate(value=value, text=str(value), channel=Channel.GENERATED,
                                   prov={"source": "filler", "index": i}))  # fmt: skip
        resolver = get_resolver(slot.kind)
        rc = replace(state.plan.rc, questions={}, mode="fill",
                     injected={**state.plan.rc.injected, ResolveContext.slot_key(td.tool, slot): extra})  # fmt: skip
        pool = inject_candidates(resolver.pool(td.tool, slot, rc), extra, slot, self.limits.label_max)
        state.pools[(td.tool.name, slot.path)] = pool
        scrub, limits = state.plan.ballot.scrubber(), self.round_limits()
        questions = [q.scrubbed(scrub, limits) for q in resolver.questions(td.tool, slot, pool, rc)]
        asked = {q.qid: q for q in state.ballot.questions if q.tool == td.tool.name and q.path == slot.path}
        fresh = [q for q in questions if not _same_question(asked.get(q.qid), q)]
        for question in fresh:
            state.answers.pop(question.qid, None)
        state.ballot = _with_slot_questions(state.ballot, td.tool.name, slot.path, questions)
        if not fresh:
            self._decode(s, state)
            return True
        return (yield from self._followup(s, state, fresh, mode="fill"))

    def _followup(
        self, s: _Session, state: _State, questions: list[BallotQuestion], *, mode: Mode
    ) -> Generator[Effect, Any, bool]:
        """Ask a same-state round and decode it together with the earlier answers (I4 holds: same state)."""
        ballot = followup_ballot(state.plan.ballot, questions, mode=mode, limits=self.round_limits())
        answered = yield from self._ask(s, ballot, state, merged=True)
        if answered is None:
            return True
        state.ballot = merge_ballots(state.ballot, answered)
        self._decode(s, state)
        return True

    # -- escalation ---------------------------------------------------------------------------------------------

    def _escalate(self, s: _Session, state: _State, result: PolicyResult, inp: PolicyInput | None) -> Flow:
        """Hand the turn to the Escalator; a proposed call is re-bound and gated by one Jev round (§4.7)."""
        s.escalated = True
        preliminary = self._build(s, state, result, inp)
        answer = yield _Escalate(_messages(s.ctx, self.catalog), self.catalog.to_openai(), preliminary)
        s.usage.llm_calls += 1
        proposed = self._restored_call(s, ProposedCall.coerce(answer))  # the Escalator read the outward view
        coverage = result.reason == "uncovered" or result.rule == RULE_NOT_SPECULATED
        if coverage and (proposed is None or proposed.name != (inp.chosen if inp is not None else None)):
            # a coverage escalation drafts the chosen tool's values; no such draft → the question it would have asked
            s.notes.append("escalator drafted no call of the chosen tool: clarifying as before")
            fallback = result.model_copy(update={"outcome": Outcome.CLARIFY, "ask": "open"})
            return (yield from self._finish(s, state, fallback, inp))
        if proposed is None or proposed.name not in self.catalog:
            text, _ = self._restored(s, answer if isinstance(answer, str) else "")
            if state.failure is not None:  # P0: the handoff itself is the outcome
                return (yield from self._finish(s, state, result, inp, content=text))
            outcome = result.model_copy(update={"outcome": Outcome.ABSTAIN, "reason": "escalated_text"})
            return (yield from self._finish(s, state, outcome, inp, content=text))
        if state.failure is not None:
            s.notes.append("escalator proposed a call while Jev is unavailable: not bound")
            return (yield from self._finish(s, state, result, inp, proposed=proposed))
        tool = self.catalog.get(proposed.name)
        extra = self._drafted(proposed)
        regate = not coverage and self.policy.tool.regate_escalation and s.tool_choice == "auto"
        named = {"type": "function", "function": {"name": tool.name}}
        plan = self._compile(s, tool_choice=s.tool_choice if regate else named, extra_candidates=extra)
        before = len(s.rounds)
        gate = yield from self._round(s, plan)
        gate, gated, gate_inp = yield from self._policy_loop(s, gate)
        if regate and gate.failure is None and (gate_inp is None or gate_inp.chosen != tool.name):
            # Jev did not take up the drafted tool: decide as if no Escalator were configured
            s.notes.append(f"gate round did not elect the drafted tool {tool.name!r}: no escalation")
            if inp is None:
                return (yield from self._finish(s, gate, gated, gate_inp))
            plain = evaluate(inp.model_copy(update={"escalator": False}), self.policy)
            s.gate_rounds = len(s.rounds) - before  # the decision is the one before the gate (jt.verify)
            return (yield from self._finish(s, state, plain, inp))
        return (yield from self._finish(s, gate, gated, gate_inp))

    def _drafted(self, proposed: ProposedCall) -> dict[PoolKey, list[Candidate]]:
        """A proposed call's arguments as ``generated`` candidates of its tool's slots (fitted to each schema)."""
        tool = self.catalog.get(proposed.name)
        return {(tool.name, slot.path): [Candidate(value=fitted, text="Proposed by the assistant.",
                                                   channel=Channel.GENERATED, prov={"source": "escalator"})]
                for name, value in proposed.arguments.items() if name in tool.slot_names
                for slot in [tool.slot(name)]
                for fitted in [fit_schema(value, slot.json_schema)] if fitted is not None}  # fmt: skip

    # -- resume -------------------------------------------------------------------------------------------------

    def _pending(self, pending: Pending | str) -> Pending:
        if isinstance(pending, Pending):
            return pending
        try:
            return self.pendings[pending]
        except KeyError:
            raise self._unknown(pending) from None

    def spent_by(self, pending_id: str) -> str | None:
        """The id of the card that replaced ``pending_id`` when it was spent (a reply brought it back, it was raised
        again, or another card of its call was answered), by this router or one sharing its :attr:`pending_store`;
        ``None`` when it was not. :meth:`resume` refuses a spent id or handle
        (:class:`~jevtools.errors.PendingSpentError`, a ``KeyError``).

        With a :attr:`pending_store`, the store's word comes first: every spend and revival this router makes is
        written there too, so a mark there is never older than this router's own record. A card another router raised
        again (the same request sent to another worker) is live there although this router spent it; its own record
        counts only when the store holds no mark of the id (one that does not keep marks as long as it should)."""
        if self._shared is not None:
            known, spent = self._shared.status(pending_id)
            if known:
                if spent is None:
                    self._spent.pop(pending_id, None)  # revived by a router sharing the store: no longer spent here
                return spent
        return self._spent.get(pending_id) if pending_id not in self.pendings else None

    def _resume_flow(
        self, pending: Pending | str, selection: str | None, reply: str | None, context: Context | None
    ) -> Flow:
        handle = self._pending(pending)
        self._refuse_scope(handle, context)  # again, on the handle resumed: a str id unknown at the first check
        spent = self.spent_by(handle.pending_id)
        if spent is not None:
            # the kept handle of a card a reply brought back, or of a card of a call another card of which was
            # answered: its own id is refused, and so is the object (a click or a reply on it would raise a second
            # live card, and two clicks would run the call twice)
            # (the handle's scope was checked just above: the live card is this requester's to be shown)
            raise PendingSpentError(f"pending {handle.pending_id!r} was answered, or another card of its call was: "
                                    f"the call's card is {spent!r}", pending_id=handle.pending_id)  # fmt: skip
        messages = [Turn.model_validate(m) for m in handle.state.get("messages", [])]
        live = self._live.get(handle.pending_id)  # its requester and scope: checked by _refuse_scope
        # Without an explicit context, a live handle resumes in the context of the decision that raised it (never
        # the router default, which may belong to someone else).
        base = context if context is not None else live.session.ctx if live is not None else self.context
        ctx = self._checked(base.with_messages(messages))
        if selection is None and reply is not None:
            selection = parse_short_reply(reply, handle.state.get("options", []))
        card = self._cards.pop(handle.pending_id, None)
        if card is not None and self.feedback is not None:
            action = handle.options.get(selection) if selection is not None else None
            self._verdicts[handle.pending_id] = (card, label_of(action.action if action is not None else None))
        try:
            decision = yield from self._resumed(handle, live, selection, reply, ctx)
        except BaseException:
            # a resume that raised (a trace store or a commit that failed among them) wrote no verdict: the card keeps
            # it for the next answer. One whose verdict is written already (the feedback log is written last, so
            # nothing of the resume raises after it) is not put back, or the next answer would label it twice
            unwritten = self._verdicts.pop(handle.pending_id, None) is not None
            if card is not None and unwritten and handle.pending_id not in self._spent:
                self._cards.setdefault(handle.pending_id, card)
            raise
        self._log_verdict(handle.pending_id)
        return decision

    def _resumed(
        self, handle: Pending, live: _Live | None, selection: str | None, reply: str | None, ctx: Context
    ) -> Flow:
        """The resume of :meth:`_resume_flow` past its checks: a recompile, a click or a resume round."""
        loop = bool(handle.state.get("loop"))
        checked = bool(handle.state.get("checked")) or (live is not None and live.session.checked)
        tool = handle.state.get("tool")
        unknown = bool(tool) and str(tool) not in self.catalog  # resumed on a router serving another tool list
        if handle.expired() or unknown or (selection is not None and live is None):
            s = _Session(ctx=ctx if reply is None else _with_reply(ctx, handle, reply), mode="loop" if loop else "turn",
                         tool_choice="auto", resumed_from=handle.pending_id, checked=checked,
                         check_reply=checked)  # fmt: skip
            s.notes.append(f"pending tool {tool!r} is not in the tool list: recompiled" if unknown
                           else "pending expired or not in memory: recompiled")  # fmt: skip
            return (yield from self._flow(s))
        if selection is not None:
            assert live is not None
            return (yield from self._click(handle, live, selection, ctx))
        if reply is None:
            raise UsageError("resume() needs a selection or a reply")
        s = _Session(ctx=_with_reply(ctx, handle, reply), mode="resume", tool_choice="auto",
                     resumed_from=handle.pending_id, loop=loop, checked=checked, check_reply=checked)  # fmt: skip
        extra = self._reply_candidates(handle, reply)
        for key, carried in (_carried_candidates(live) if live is not None else {}).items():
            extra[key] = [*extra.get(key, []), *carried]
        return (yield from self._flow(s, pending=handle, extra=extra, card=live if checked else None))

    def _click(
        self, handle: Pending, live: _Live, selection: str, ctx: Context, *, reply: _Session | None = None
    ) -> Flow:
        """A click: no Jev call; the clicked value is bound with ``p = 1`` (channel ``user``). ``reply``: the resume
        round that read a free-text reply to a check card as this option, the same binding; its rounds stay on the
        record, and the confirmation counts as the backend's reading of the reply, not as a click."""
        try:
            action = handle.options[selection]
        except KeyError:
            # the selection is the caller's text: its length only (exception messages are records)
            options = tuple(handle.options)
            size = f"a selection of {len(selection)} characters" if isinstance(selection, str) else "a selection"
            raise InvalidSelectionError(f"{size} is not an option of {handle.pending_id} (options: "
                                        f"{', '.join(options)})", pending_id=handle.pending_id,
                                        options=options) from None  # fmt: skip
        s = replace(live.session, ctx=ctx, rounds=[], usage=_Usage(), notes=[], resumed_from=handle.pending_id,
                    bindings=dict(live.session.bindings), confirmed_call=None, confirmed_by_reply=False,
                    card_rounds=None, gate_rounds=None)  # fmt: skip
        if reply is not None:
            # live.state was decided by the card's rounds (a card that itself followed a reply: by that card's)
            card = live.session.card_rounds if live.session.card_rounds is not None else live.session.rounds
            s = replace(s, rounds=reply.rounds, usage=reply.usage, check_reply=True, card_rounds=list(card),
                        notes=[*reply.notes, f"reply read as {selection!r}: the card's values bound"])  # fmt: skip
        state = replace(live.state, decoded=live.state.decoded)
        if action.action == "cancel":
            result = PolicyResult(outcome=Outcome.ABSTAIN, rule=RULE_NO_TOOL, reason="cancelled")
            if state.decoded is None:
                return (yield from self._finish(s, None, result, None))
            # the click picks NO_TOOL (p = 1), as a reply read as CANCEL does at its p: the trace records the pick
            # and the policy input, on which verify replays P1
            s.tool_pick = (NO_TOOL, 1.0)
            state.decoded = self._apply_bindings(s, state.decoded, replace(state.plan.rc,
                                                                           questions=state.ballot.by_qid))  # fmt: skip
            return (yield from self._finish(s, state, result, self._policy_input(s, state.decoded)))
        if action.action == "tool":
            fresh = _Session(ctx=ctx, mode=s.mode, tool_choice={"type": "function", "function": {"name": action.tool}},
                             resumed_from=handle.pending_id, loop=s.loop)  # fmt: skip
            return (yield from self._flow(fresh))
        if action.action == "open":
            return (yield from self._open(s, state, action.slot))
        pending_tool = live.tool or handle.state.get("tool")
        if action.action == "bind" and pending_tool and not _decided(state, str(pending_tool), action.slot):
            return (yield from self._bind_unspeculated(handle, live, str(pending_tool), action, ctx))
        complete_call = False
        if action.action == "confirm":
            s.confirmed_call = _call_key(handle.call) if handle.call is not None else None
            s.confirmed_by_reply = reply is not None
            # the card showed the proposer's numbers (C3.check.unstated) or values only a tool result had shown
            # (C6.check.relayed): the user's ok makes those values the user's
            td0 = state.decoded.decision if state.decoded is not None else None
            for name in s.unstated:
                held = td0.slots.get(name) if td0 is not None else None
                if held is not None and not held.is_bottom:
                    s.bindings[name] = (held.value, held.p, held.label)
        else:
            s.bindings[str(action.slot)] = (action.value, 1.0, action.label)
            complete_call = selection.startswith(("pick:", "alt:")) and live.tool is not None \
                and self.catalog.get(live.tool).tier >= Tier.EXTERNAL  # fmt: skip
            s.confirmed_call = None
        rc = replace(state.plan.rc, questions=state.ballot.by_qid)
        assert state.decoded is not None
        state.decoded = self._apply_bindings(s, state.decoded, rc)
        td = state.decoded.decision
        if complete_call and td is not None and td.tool.name == live.tool:
            s.confirmed_call = _decode_key(td)  # the option showed this complete call
        inp = self._policy_input(s, state.decoded)
        result = evaluate(inp, self.policy)
        return (yield from self._finish(s, state, result, inp, delayed=True))

    def _bind_unspeculated(
        self, handle: Pending, live: _Live, tool_name: str, action: PendingAction, ctx: Context
    ) -> Flow:
        """A menu pick (a grid value, §4.2.4) for a tool that was not speculated (P6, §5.1): the clicked value is
        the user's (p = 1, channel ``user``), but no other slot was asked yet, so one round asks the rest of the
        call with the tool named (no tool question). The click is a binding, not a confirmation."""
        tool = self.catalog.get(tool_name)
        slot = tool.slot(str(action.slot))
        named: ToolChoice = {"type": "function", "function": {"name": tool.name}}
        fresh = _Session(ctx=ctx, mode=live.session.mode, tool_choice=named, resumed_from=handle.pending_id,
                         loop=live.session.loop)  # fmt: skip
        fresh.bindings[slot.name] = (action.value, 1.0, action.label)
        picked = Candidate(value=action.value, text=f"Chosen by the user from a menu: {display_value(action.value)}.",
                           channel=Channel.USER, prov={"source": "click"})  # fmt: skip
        return (yield from self._flow(fresh, extra={(tool.name, slot.path): [picked]}))

    def _open(self, s: _Session, state: _State, slot_name: str | None) -> Flow:
        """``change``/``Something else``: ask the open question of the slot (no Jev call)."""
        result = PolicyResult(outcome=Outcome.CLARIFY, rule=RULE_SLOT_SHAPE, bottleneck=slot_name, shape="missing",
                              ask="open", reason="change")  # fmt: skip
        inp = self._policy_input(s, state.decoded) if state.decoded is not None else None
        return (yield from self._finish(s, state, result, inp))

    def _apply_reply(self, s: _Session, state: _State, pending: Pending) -> bool:
        """Resume round: the ``reply`` Choice replaces the clarified factor (or confirms / cancels / picks a tool);
        a passthrough slot binds the reply verbatim. Returns whether the reply cancelled the card (``CANCEL`` at
        ``p ≥ 0.5``: ``NO_TOOL`` at ``max(p, P(NO_TOOL))``, the other tools scaled below it)."""
        assert state.decoded is not None
        choice, p, _ = decode_reply(state.ballot, state.answers)
        open_slot = pending.state.get("open_slot")
        tool = pending.state.get("tool")
        cancelled = False
        if open_slot and tool and self._passthrough(tool, open_slot):
            s.bindings[open_slot] = (s.ctx.request, 1.0, None)
        elif choice == CANCEL and p >= 0.5:
            s.tool_pick, cancelled = (NO_TOOL, p), True
        elif choice in pending.options and p >= 0.5:
            action = pending.options[choice]
            if action.action == "bind" and action.slot:
                s.bindings[action.slot] = (action.value, p, action.label)
            elif action.action == "confirm" and pending.call is not None:
                s.confirmed_call = _call_key(pending.call)  # confirms the card's call only (re-checked per decode)
                s.confirmed_by_reply = True
            elif action.action == "tool" and action.tool:
                s.tool_pick = (action.tool, p)
        rc = replace(state.plan.rc, questions=state.ballot.by_qid)
        state.decoded = self._apply_bindings(s, state.decoded, rc)
        return cancelled

    def _passthrough(self, tool: str, slot_name: str) -> bool:
        slot = self.catalog.get(tool).slot(slot_name)
        return slot.fallback == "passthrough" and slot.stakes in ("content", "cosmetic")

    def _reply_candidates(self, handle: Pending, reply: str) -> dict[PoolKey, list[Candidate]]:
        """``fallback: ask`` content/cosmetic slots: the reply (and the reply minus a leading "say"/"tell her")
        become ``user`` candidates elected in the resume round."""
        tool, open_slot = handle.state.get("tool"), handle.state.get("open_slot")
        if not tool or not open_slot:
            return {}
        slot = self.catalog.get(tool).slot(open_slot)
        if slot.stakes not in ("content", "cosmetic") or slot.fallback == "passthrough":
            return {}
        texts = [reply.strip()]
        lowered = texts[0].lower()
        texts += [texts[0][len(p) :].strip() for p in REPLY_PREFIXES if lowered.startswith(p)]
        return {(tool, slot.path): [Candidate(value=t, text=t, channel=Channel.USER, prov={"source": "reply"})
                                    for t in dict.fromkeys(texts) if t]}  # fmt: skip

    # -- TOCTOU -------------------------------------------------------------------------------------------------

    def default_revalidate(self, td: ToolDecode, ctx: Context) -> list[str]:
        """TOCTOU (§3.8.5): registry-bound values — including registry values the user clicked or picked (channel
        ``user``, origin ``registry``) — still exist with the same label, constraints and ``@checks`` hold with fresh
        attributes and the current time, and the arguments still validate."""
        rc = ResolveContext(ctx=ctx, catalog=self.catalog, policy=self.policy, limits=self.limits)
        redactor = Redactor(self.catalog)
        problems: list[str] = []
        attrs: dict[str, Mapping[str, Any]] = {}
        for slot in td.tool.slots:
            result = td.slots[slot.name]
            attrs[slot.name] = result.attrs
            fresh = _revalidated(td.tool, slot, result, rc, secret=redactor.slot_paths(td.tool, slot.name))
            if isinstance(fresh, list):
                problems += fresh
            elif fresh is not None:
                attrs[slot.name] = fresh
        env = ConstraintContext(attrs=attrs, now=ctx.current_time(), context=ctx)
        problems += [f"constraint {c.expr!r} no longer holds" for c in td.tool.constraints
                     if c.check(td.arguments, env) is not True]  # fmt: skip
        problems += [str(e) for e in validate(td.arguments, td.tool.parameters)]
        return problems

    # -- finishing ----------------------------------------------------------------------------------------------

    def _finish(
        self,
        s: _Session,
        state: _State | None,
        result: PolicyResult,
        inp: PolicyInput | None,
        *,
        content: str | None = None,
        proposed: ProposedCall | None = None,
        delayed: bool = False,
    ) -> Flow:
        """TOCTOU for delayed executes, the text LLM for abstains, then the Decision (and pending handle)."""
        td = state.decoded.decision if state is not None and state.decoded is not None else None
        if result.outcome is Outcome.EXECUTE and td is not None and delayed and not s.replanned:
            problems = self.revalidate(td, s.ctx)
            if problems:
                # a re-plan after a check card's confirmation shows what it elects: the user confirmed another call
                fresh = _Session(ctx=s.ctx, mode=s.mode, tool_choice=s.tool_choice, resumed_from=s.resumed_from,
                                 replanned=True, loop=s.loop, checked=s.checked, check_reply=s.checked)  # fmt: skip
                fresh.notes += [f"TOCTOU: {p}" for p in problems] + ["re-planned"]
                return (yield from self._flow(fresh))
        if result.outcome is Outcome.ABSTAIN and content is None and self.text_llm is not None:
            content = yield _Text(_messages(s.ctx, self.catalog))
            s.usage.llm_calls += 1
            if isinstance(content, str):
                content, _ = self._restored(s, content)  # it read the outward view; the requester sees the reply
        built = self._assemble(s, state, result, inp, content=content, proposed=proposed)
        decision = built.decision
        if self.trace_store is not None and decision.trace is not None:
            # stored before anything is committed: a failed put leaves the router as if the turn had not been decided
            put = yield _Store(decision.trace)
            if put.cause is not None:
                _log.warning("jevtools: the trace store failed (%s); decision %s not returned", put.cause,
                             decision.decision_id)  # fmt: skip
                raise TraceStoreError(cause_type=put.cause, trace_id=decision.trace_id,
                                      decision_id=decision.decision_id, outcome=decision.outcome.value,
                                      rule=decision.rule) from None  # fmt: skip
        self._commit(built)
        self._log_verdict(s.resumed_from)  # last: a commit that raises leaves the verdict for the next answer
        return decision

    def _build(
        self,
        s: _Session,
        state: _State | None,
        result: PolicyResult,
        inp: PolicyInput | None,
        *,
        content: str | None = None,
        proposed: ProposedCall | None = None,
    ) -> Decision:
        """:meth:`_assemble` then :meth:`_commit`, nothing stored: the escalation's preliminary decision, which is
        handed to the Escalator and never returned."""
        built = self._assemble(s, state, result, inp, content=content, proposed=proposed)
        self._commit(built)
        return built.decision

    def _assemble(
        self,
        s: _Session,
        state: _State | None,
        result: PolicyResult,
        inp: PolicyInput | None,
        *,
        content: str | None = None,
        proposed: ProposedCall | None = None,
    ) -> _Built:
        """The decision, its ids, pending handle and signed trace, with no effect on the router's state."""
        decoded = state.decoded if state is not None else None
        td = decoded.decision if decoded is not None else None
        target: tuple[ToolSpec | str, str, Any] | None = None  # (tool, name, arguments) of the call it carries
        if td is not None:
            target = (td.tool, td.tool.name, jsonable(td.arguments))
        elif proposed is not None:
            target = (proposed.name, proposed.name, jsonable(proposed.arguments))
        ids = self._ids(s, target[0] if target else None, target[2] if target else None)
        call = None
        redactor = self._redactor(s.ctx)
        if target is not None:
            call = ToolCall.build(target[1], target[2], trace_id=ids.trace_id, secret_paths=redactor.paths(target[0]),
                                  shown=redactor.arguments(target[0], target[2]))  # fmt: skip
        if result.outcome is Outcome.EXECUTE and (td is None or not td.complete):
            result = result.model_copy(update={"outcome": Outcome.CLARIFY, "ask": "open"})  # defensive: never guess
        # Only the decoded call the user confirmed counts (``inp.confirmed``), never a confirmation of another call;
        # in a tier that needs a click (critical) and on a test double, only a click confirms (Jev's reading of a
        # free-text reply is not the user's).
        confirmed = inp is not None and inp.confirmed
        clicked = confirmed and not s.confirmed_by_reply
        # the tool's own tier names the rule (an unknown tier: as P9, the safer side)
        tier = (inp.tier if inp is not None else None) or (td.tool.tier if td is not None else Tier.EXTERNAL)
        if result.outcome is Outcome.EXECUTE and s.check_reply and not confirmed:
            # a reply to a check card that did not confirm it: what the round elected is shown before it runs
            result = result.model_copy(update={"outcome": Outcome.CONFIRM, "rule": tier_rule(tier, "capped"),
                                               "caps": [*result.caps, CHECK_REPLY_CAP], "ask": "confirm"})  # fmt: skip
        if s.confirmed_by_reply and inp is not None:
            # a confirmation Jev read from free text: in a tier that needs a click, the card comes back
            result = require_click(result, inp, self.policy)
        if result.outcome is Outcome.EXECUTE and not clicked and self._test_double_capped(inp, tier):
            result = result.model_copy(update={"outcome": Outcome.CONFIRM, "rule": tier_rule(tier, TEST_DOUBLE_BAND),
                                               "caps": [*result.caps, TEST_DOUBLE_BAND], "ask": "confirm"})  # fmt: skip
        if result.outcome is Outcome.EXECUTE and not confirmed and _sampled(ids.decision_id, self.policy.shadow_share):
            result = result.model_copy(update={"outcome": Outcome.CONFIRM, "caps": [*result.caps, "shadow"],
                                               "ask": "confirm"})  # as policy shadow mode does it  # fmt: skip
        comp = self._composition(td)
        prompt, actions = self._prompt(s, state, result, td, inp)
        prompt = redactor.prompt(prompt)  # as the requester sees it: a secret beyond guessing the marker
        pending = self._pending_handle(s, state, ids, result, call, prompt, actions, td)
        trace = self._trace(s, state, ids, result, inp, comp, call)
        decision = Decision(
            decision_id=ids.decision_id, trace_id=ids.trace_id, outcome=result.outcome, rule=result.rule, call=call,
            tool_calls=[call] if result.outcome is Outcome.EXECUTE and call is not None else [],
            confidence=self._confidence(td, comp), bottleneck=self._bottleneck(result, inp),
            slots=_slot_reports(td, redactor), gates=dict(td.gates) if td is not None else {},
            flags=_flags(td, inp), prompt=prompt, pending=pending, rounds=_asked(s.rounds), usage=s.usage.to_model(),
            content=content, trace=trace,
        ).hide(redactor.secrets)  # fmt: skip
        return _Built(s, state, result, pending, decision, td.tool.name if td else None)

    def _commit(self, built: _Built) -> None:
        """What a returned decision commits to the router's state: its card remembered (spending the cards it
        replaces), the feedback card kept, the answered card spent."""
        s, state, result, pending, decision = built.session, built.state, built.result, built.pending, built.decision
        if pending is not None and state is not None:
            self._remember(pending, _Live(session=s, state=state, tool=built.tool))
            if self.feedback is not None and result.outcome is Outcome.CONFIRM and decision.call is not None:
                self._cards[pending.pending_id] = decision
        came_back = s.resumed_from is not None and pending is not None and pending.call is not None \
            and self._call_of.get(s.resumed_from, ("",))[1:] == _call_key(pending.call)  # fmt: skip
        if s.resumed_from is not None and s.resumed_from != decision.pending_id and (
                CLICK_REQUIRED_BAND in result.caps or came_back):  # fmt: skip
            # the card came back under a new id: the answered one is spent, so one call has one live card, and a
            # click on each cannot run it twice under two idempotency keys (nor a kept handle of it: ``_spent``)
            # another reply's card for the same answered one (and any card it came back as) is spent too; so is a card
            # a reply read as neither ok nor cancel brought back for the same call (``came_back``)
            self._spend(s.resumed_from, decision.pending_id or "")

    def _spend(self, pending_id: str, replaced_by: str) -> None:
        """Forget ``pending_id``, and every card it came back as before (the chain in :attr:`_spent`), and refuse a
        kept handle of any of them, naming ``replaced_by``, the one live card of the call."""
        seen = {replaced_by}
        current: str | None = pending_id
        while current and current not in seen:
            seen.add(current)
            following = self._spent.pop(current, None)
            if self._shared is not None:
                # in the store too: a kept handle of it is refused by every router sharing it
                following = self._shared.spend(current, replaced_by) or following
            self._forget(current)
            self._spent[current] = replaced_by
            current = following
        while len(self._spent) > LIVE_MAX:
            self._spent.pop(next(iter(self._spent)))

    def _test_double_capped(self, inp: PolicyInput | None, tier: Tier) -> bool:
        """``test_double_cap`` is on, the backend is a test double, it decided something (a policy input: not
        ``Router.check(verify=False)``, which asks nothing and executes on its grounding alone, whatever the backend)
        and the call is not read-tier (``tier``: the tool's own)."""
        if not self.test_double_cap or not is_test_double(self.backend) or inp is None:
            return False
        return tier is not Tier.READ

    def _ids(self, s: _Session, tool: ToolSpec | str | None = None, arguments: Any = None) -> DecisionIds:
        """The decision's ids: a digest of the redacted context, the rounds and the user bindings (``tool``: the one
        they bind), so no id is a hash a secret's guess could be checked against. When the redacted documents hide a
        secret, an HMAC of the real ones under :attr:`id_key` is mixed in, so decisions that differ only in a secret
        (two requesters, a rotated credential) never share a pending handle, a trace id or an idempotency key.
        ``arguments``: the call the decision carries (a checked proposal binds no slot), whose secrets the HMAC
        covers too, so two proposals that differ only in a secret get two ids and two keys."""
        redactor = self._redactor(s.ctx)
        shown_ctx, real_ctx = context_digests(s.ctx, self.catalog)
        parts = [self.policy.sha256, shown_ctx, s.resumed_from or ""]
        parts += [c.request_sha256 + (c.response_sha256 or "") for r in s.rounds for c in r.calls]
        bound = sorted(s.bindings.items())
        real = [f"{k}={value_key(v[0])}" for k, v in bound]
        shown = [f"{k}={value_key(redactor.value(tool, k, v[0]))}" for k, v in bound]  # a profile secret too
        parts += shown
        parts.append("confirmed" if s.confirmed_call is not None else "")
        hidden_call = isinstance(arguments, dict) and redactor.arguments(tool, arguments) != arguments
        if real_ctx is not None or shown != real or hidden_call:
            call = [f"call={value_key(arguments)}"] if hidden_call else []
            parts.append(secret_tag(self.id_key, real_ctx or shown_ctx, *real, *call))
        if s.scope is not None:
            parts.append(secret_tag(self.id_key, "scope", s.scope))  # two requesters never share an id
        return DecisionIds.derive(*parts)

    def _remember(self, pending: Pending, live: _Live) -> None:
        """Hold a pending handle and its click-resume state: expired handles are dropped, then the oldest beyond
        :data:`LIVE_MAX` (bounded memory for long-running routers)."""
        now = datetime.now(timezone.utc)
        for pending_id in [k for k, p in self.pendings.items() if p.expired(now)]:
            self._forget(pending_id)
        self._forget(pending.pending_id)
        came_back = self._spent.pop(pending.pending_id, None)
        if self._shared is not None:
            came_back = self._shared.revive(pending.pending_id) or came_back  # spent by any router sharing the store
        if came_back:
            # an answered card raised again (the same request sent again): the card a reply brought it back as is
            # spent, so one call has one live card, never two whose clicks would run it under two keys
            self._spend(came_back, pending.pending_id)
        if pending.call is not None:
            call = (_requester(live.session.ctx, live.session.scope), *_call_key(pending.call))
            self._call_of[pending.pending_id] = call
            if self._shared is not None:
                for dropped in self._shared.register(pending.pending_id, call):
                    self._spend(dropped, pending.pending_id)
        self.pendings[pending.pending_id] = pending
        self._live[pending.pending_id] = live
        while len(self.pendings) > LIVE_MAX:
            self._forget(next(iter(self.pendings)))

    def _forget(self, pending_id: str) -> None:
        self._call_of.pop(pending_id, None)
        self.pendings.pop(pending_id, None)
        self._live.pop(pending_id, None)
        self._cards.pop(pending_id, None)

    def _log_verdict(self, pending_id: str | None) -> None:
        """Log the verdict on a confirm card being resumed (:attr:`_verdicts`): its option's action (a free-text reply
        that is not an option counts as an edit). Once per answer: the first decision of the resume that is stored and
        committed writes it, and it is dropped once written."""
        verdict = self._verdicts.get(pending_id) if pending_id is not None else None
        if verdict is not None and self.feedback is not None:
            self.feedback.add(*verdict)  # a feedback log that raises wrote nothing: the verdict stays for the retry
        if pending_id is not None:
            self._verdicts.pop(pending_id, None)

    def _confidence(self, td: ToolDecode | None, comp: Composition | None) -> Confidence | None:
        if td is None or comp is None or comp.C is None:
            return None
        tier = td.tool.tier
        return Confidence(call=comp.C, tier=tier.value, composition=comp.rule or "", W=comp.W, PI=comp.PI, L=comp.L,
                          J=comp.J, calibrated=comp.calibrated, execute_at=self.policy.execute_at(tier),
                          confirm_at=self.policy.tier(tier).confirm)  # fmt: skip

    def _bottleneck(self, result: PolicyResult, inp: PolicyInput | None) -> Bottleneck | None:
        if result.bottleneck is not None and result.shape is not None:
            return Bottleneck(slot=result.bottleneck, shape=result.shape)
        if result.outcome is Outcome.CONFIRM and inp is not None:
            weakest = inp.bottleneck()
            if weakest is not None:
                return Bottleneck(slot=weakest.name, shape=bottleneck_shape(weakest, self.policy)[0])
        return None

    # -- prompts ------------------------------------------------------------------------------------------------

    def _prompt(
        self, s: _Session, state: _State | None, result: PolicyResult, td: ToolDecode | None, inp: PolicyInput | None
    ) -> tuple[Prompt | None, Actions]:
        ask = result.ask
        if result.outcome not in (Outcome.CONFIRM, Outcome.CLARIFY, Outcome.REFUSE) or ask is None:
            return None, {}
        if ask == "tool_menu" and len(result.tools) == 2:
            return tool_menu(self.catalog.get(result.tools[0]), self.catalog.get(result.tools[1]))
        if ask == "notice":
            tool = td.tool if td is not None else self._chosen_tool(state)
            return (refuse_notice(tool, _source(state, result)), {}) if tool is not None else (None, {})
        slot = self._slot_spec(state, td, result.bottleneck)
        if ask == "confirm" and td is not None:
            return confirm_card(td.tool, _bindings(td, self.catalog), self._alternatives(td, s.ctx, state),
                                bottleneck=_weakest(inp), click_required=CLICK_REQUIRED_BAND in result.caps,
                                secret_value=SECRET_VALUE_CAP in result.caps)  # fmt: skip
        if ask == "yes_no" and td is not None and slot is not None:
            return yes_no_menu(td.tool, slot)
        if ask == "menu" and td is not None and slot is not None:
            choices = _menu_choices(td, slot.name, self.policy)
            if choices:
                rc = replace(state.plan.rc, questions=state.ballot.by_qid) if state is not None else None
                rebound = [_bindings(bind_value(td, slot.name, c.value, rc), self.catalog)
                           for c in choices] if rc else None  # fmt: skip
                pool = state.pools.get((td.tool.name, slot.path)) if state is not None else None
                menu = clarify_menu(td.tool, slot, self._shown_choices(td.tool, slot, choices, s.ctx, pool),
                                    bindings=_bindings(td, self.catalog), choice_bindings=rebound,
                                    complete_call=td.tool.tier >= Tier.EXTERNAL)  # fmt: skip
                return _with_real_values(menu, slot, choices)
        if ask == "open" and slot is not None and result.reason != "change":
            grid = self._grid_menu(state, td, slot)
            if grid is not None:
                return grid
        return open_question(slot)

    def _grid_menu(self, state: _State | None, td: ToolDecode | None, slot: SlotSpec) -> tuple[Prompt, Actions] | None:
        """An open clarify becomes a menu when the slot's resolver offers ``clarify_values`` (quantity grids,
        §4.2.4: a required slot without a default that nothing stated). With the rest of the call decoded, external
        and critical options show the complete call, as on a clarify menu."""
        tool = td.tool if td is not None else self._chosen_tool(state)
        hook = getattr(get_resolver(slot.kind), "clarify_values", None)
        if tool is None or state is None or not callable(hook):
            return None
        rc = replace(state.plan.rc, questions=state.ballot.by_qid)
        values: list[Candidate] = hook(tool, slot, state.pools.get((tool.name, slot.path)), rc)
        if not values:
            return None
        choices = [Binding.of(c) for c in values]
        shown = self._shown_choices(tool, slot, choices, rc.ctx, state.pools.get((tool.name, slot.path)))
        if td is not None and slot.name in td.slots:
            rebound = [_bindings(bind_value(td, slot.name, c.value, rc), self.catalog) for c in values]
            menu = grid_menu(tool, slot, shown, bindings=_bindings(td, self.catalog), choice_bindings=rebound,
                             complete_call=tool.tier >= Tier.EXTERNAL)  # fmt: skip
            return _with_real_values(menu, slot, choices)
        return _with_real_values(grid_menu(tool, slot, shown), slot, choices)

    def _shown_choices(self, tool: ToolSpec, slot: SlotSpec, choices: Sequence[Binding], ctx: Context,
                       pool: Pool | None = None) -> list[Binding]:  # fmt: skip
        """Menu choices as the prompt renders them: a slot holding a secret (:mod:`jevtools.redact`) shows the
        marker in its place (a record) or, for a whole secret, the gloss of the profile default it is (``the
        user's password``) or :data:`~jevtools.kinds.derived.SECRET_DISPLAY`. Two or more choices that would all
        show ``[secret]`` are told apart without their values (:func:`_told_apart`: a typed one by its place among
        every value of the slot's ``pool`` the user typed). The pending actions keep the real values
        (:func:`_with_real_values`)."""
        redactor = self._redactor(ctx)
        if not redactor.holds(tool, slot.name):
            return list(choices)
        default = resolve_default(tool, slot, ctx, self.catalog) if redactor.whole(tool, slot.name) else None
        shown: list[Binding] = []
        hidden: list[int] = []
        for choice in choices:
            value = redactor.value(tool, slot.name, jsonable(choice.value))
            if value != SECRET_MARKER:
                shown.append(Binding.of_value(value))
            else:  # the text stands in for the value, which a prompt would omit (the marker renders as nothing)
                gloss = (default is not None and default.late is None and default.secret
                         and value_key(default.value) == value_key(choice.value))  # fmt: skip
                text = default.display if gloss and default is not None else SECRET_DISPLAY
                if not gloss:
                    hidden.append(len(shown))
                shown.append(Binding.of_value(text, display=text))
        if len(hidden) > 1:
            typed = [c.value for c in (pool.candidates if pool is not None else ()) if c.channel is Channel.USER]
            told = _told_apart([choices[i].value for i in hidden], ctx, among=typed)
            for index, text in zip(hidden, told, strict=True):
                shown[index] = Binding.of_value(text, display=text)
        return shown

    def _chosen_tool(self, state: _State | None) -> ToolSpec | None:
        chosen = state.decoded.chosen if state is not None and state.decoded is not None else None
        return self.catalog.get(chosen) if chosen is not None and chosen in self.catalog else None

    def _slot_spec(self, state: _State | None, td: ToolDecode | None, name: str | None) -> SlotSpec | None:
        tool = td.tool if td is not None else self._chosen_tool(state)
        if tool is None or name is None or name not in tool.slot_names:
            return None
        return tool.slot(name)

    def _alternatives(self, td: ToolDecode, ctx: Context, state: _State | None = None) -> list[AltChoice]:
        """Runner-ups for the confirm card: per non-cosmetic slot, its first whole-value runner-up with
        ``p ≥ alternatives_min(tier)``, shown by its label; at most 3. Text slots offer none: their accept Nouls
        are independent judgments, not a distribution with a runner-up (the §13.3 R2 card shows no body). A whole
        secret's runner-up is named as a menu names it (:meth:`_shown_choices`: the profile default's gloss, or its
        place among the values of the slot's pool the user typed), never by its value, and is left out when it
        could only read ``[secret]``; the pending action keeps the value."""
        threshold = self.policy.alternatives_min(td.tool.tier)
        redactor = self._redactor(ctx)
        alts: list[AltChoice] = []
        for name, result in td.slots.items():
            if result.stakes == "cosmetic" or result.is_bottom or result.kind == "text":
                continue
            runner = next((a for a in result.alternatives if a.part is None), None)
            if runner is None or runner.p < threshold:
                continue
            display = runner.label or runner.display
            if holds_marker(display) and not redactor.holds(td.tool, name):
                display = display_value(runner.value)  # a label Jev saw scrubbed: the requester sees the value
            if redactor.whole(td.tool, name):
                pair = [Binding.of_value(result.value), Binding.of_value(runner.value)]
                spec = td.tool.slot(name)
                pool = state.pools.get((td.tool.name, spec.path)) if state is not None else None
                display = self._shown_choices(td.tool, spec, pair, ctx, pool)[1].display
                if display == SECRET_DISPLAY or display.startswith(templates.SECRET_NTH.split("{", 1)[0]):
                    continue  # ``[secret]`` or ``[secret 2]`` would name nothing on a card that shows one value
            alts.append(AltChoice(slot=name, index=1, value=runner.value, display=display, p=runner.p,
                                  label=runner.label))  # fmt: skip
        return alts[:3]

    def _pending_handle(
        self,
        s: _Session,
        state: _State | None,
        ids: DecisionIds,
        result: PolicyResult,
        call: ToolCall | None,
        prompt: Prompt | None,
        actions: Actions,
        td: ToolDecode | None,
    ) -> Pending | None:
        if prompt is None or result.outcome not in (Outcome.CONFIRM, Outcome.CLARIFY):
            return None
        ballot_sha = state.ballot.sha256 if state is not None else ""
        responses = [c.response_sha256 for r in s.rounds for c in r.calls if c.response_sha256]
        chosen = self._chosen_tool(state)
        opened = prompt.kind == "open" or result.ask == "open"  # an open clarify, possibly shown as a grid menu
        tool = td.tool.name if td is not None else chosen.name if chosen is not None and opened else None
        return Pending.new(
            pending_id=ids.pending_id, decision_id=ids.decision_id, ballot_sha256=ballot_sha,
            response_sha256s=responses, call=call, options=actions,
            state={"messages": [t.model_dump(mode="json") for t in s.ctx.messages], "tool": tool,
                   "prompt_text": prompt.text, "options": [o.model_dump() for o in prompt.options],
                   "open_slot": result.bottleneck if opened else None, "rule": result.rule,
                   **({"loop": True} if s.in_loop else {}), **({"checked": True} if s.checked else {}),
                   **({"scope": self._scope_tag(s.scope)} if s.scope is not None else {})},
        ).hide(self._redactor(s.ctx).secrets)  # fmt: skip

    # -- trace --------------------------------------------------------------------------------------------------

    def _trace(
        self,
        s: _Session,
        state: _State | None,
        ids: DecisionIds,
        result: PolicyResult,
        inp: PolicyInput | None,
        comp: Composition | None,
        call: ToolCall | None,
    ) -> Trace:
        td = state.decoded.decision if state is not None and state.decoded is not None else None
        flags = _flags(td, inp)
        if inp is None and td is not None:
            # no policy input to carry them (Router.check without verify, C2/C3/C6): the trace's own flags say which
            # values outside the secret paths the outward view hid, as the policy input's do (jt.verify reads them)
            flags += [f for f in self._secret_flags(s.ctx, td) if f not in flags]
        trace = build_trace(
            ids=ids, policy=self.policy, catalog=self.catalog, context=s.ctx, rounds=s.rounds,
            decoded=state.decoded if state is not None else None, ballot=state.ballot if state is not None else None,
            comp=comp, result=result, inp=inp, call=call, flags=flags, resumed_from=s.resumed_from, notes=s.notes,
            # a computed hold is recorded also where the policy's verdict overrode it (P4), so verify replays it
            unstated=[n for n in s.unstated if n not in s.relayed] if _recorded_hold(result) else (),
            relayed=s.relayed if _recorded_hold(result) else (), card_rounds=s.card_rounds,
            gate_rounds=s.gate_rounds,
        )  # fmt: skip
        if self.trace_key is not None:
            trace.signature = sign_trace(trace, self.trace_key)
        return trace


# --------------------------------------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------------------------------------


def _ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)


def _received(response: Any, start: float) -> CallResult:
    """The result of a call that returned ``response``: a failed call (:class:`JevProtocolError`, P0) when it is no
    :class:`DecisionResponse` or does not validate against the wire models when dumped and re-read (a custom backend
    that built it with ``model_construct``: a NaN probability, Noul or Score, a non-finite cost, a field of the wrong
    type). Otherwise the call carries the response the wire models validated, which is ``response`` itself when it
    equals it (every honest response: recorded unchanged) and the validated copy when it does not (answers built as
    plain dicts), so the decoder never reads an object the wire models did not build."""
    validated = _validated(response)
    if isinstance(validated, str):
        return CallResult(None, JevProtocolError(validated), _ms(start))
    return CallResult(response if validated == response else validated, None, _ms(start))


def _validated(response: Any) -> DecisionResponse | str:
    """``response`` as the wire models validate it, or why it is no valid wire response."""
    if not isinstance(response, DecisionResponse):
        return f"the backend returned {type(response).__name__}, not a DecisionResponse"
    try:
        doc = response.model_dump(warnings=False)
        validated = DecisionResponse.model_validate(doc)
    except Exception as exc:  # noqa: BLE001 - whatever a malformed model raises is a protocol error
        return f"the backend's response breaks the wire protocol ({type(exc).__name__}: {str(exc)[:200]})"
    if not _finite(doc):
        return "the backend's response breaks the wire protocol (a number that is not finite)"
    return validated


def _finite(node: Any) -> bool:
    """Every float in ``node`` (nested mappings and lists) is finite."""
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, float) and not math.isfinite(item):
            return False
        if isinstance(item, Mapping):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return True


def _asked(rounds: Sequence[RoundRecord]) -> int:
    """The rounds that asked Jev (``Decision.rounds``, the loop's round budget): a round that asked nothing is
    recorded for the trace (its Ballot is what the decision decodes) but is no Jev round."""
    return sum(1 for record in rounds if record.calls)


def _messages(ctx: Context, catalog: Catalog | None = None) -> list[dict[str, Any]]:
    """The conversation as OpenAI-style messages (for the Escalator and the text LLM), from the context's outward view
    (:meth:`jevtools.redact.Redactor.outward`; DECISIONS "§3.5.1 / §14 secrets in every outward text"): the tool
    calls the history carries (an executed call, as the host sends it back) hold the marker at their secret paths,
    and every profile secret in any message, the user's own text and tool results included, is the marker, as in
    Jev's state and the context hash."""
    if catalog is not None:
        ctx = Redactor.of(catalog, ctx).outward(ctx)
    out: list[dict[str, Any]] = []
    for turn in ctx.messages:
        message: dict[str, Any] = {"role": turn.role, "content": turn.content if turn.content is not None
                                   else turn.text}  # fmt: skip
        if turn.tool_calls:
            message["tool_calls"] = list(turn.tool_calls)
        if turn.tool_call_id:
            message["tool_call_id"] = turn.tool_call_id
        out.append(message)
    return out


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _told_apart(values: Sequence[Any], ctx: Context, among: Sequence[Any] = ()) -> list[str]:
    """Texts for menu choices of a whole-secret slot that would all read ``[secret]``, none showing a value: a value
    the user typed is named by its place in the user's messages (``templates.SECRET_TYPED``), one they did not type
    by a number (``templates.SECRET_NTH``). The place counts every secret-like value the user typed, not only the
    ones shown (a menu or a card shows some of them): the values of ``values`` and those of ``among`` (the slot's
    pool candidates from the user's text) that are one token and a strong secret (:func:`~jevtools.redact.
    strong_secret`; never a word such as ``Sign`` or a span of several words the extractor also proposed)."""
    typed = "\n".join(turn.text for turn in ctx.messages if turn.role == "user" and turn.text)

    def first(v: Any) -> tuple[int, int] | None:  # the first whole-token occurrence, never one inside a longer value
        match = secret_pattern(v).search(typed) if isinstance(v, str) and v else None
        return match.span() if match is not None else None

    def apart(spans: Mapping[int, tuple[int, int]], others: Sequence[tuple[int, int]] = ()) -> dict[int, int]:
        # two values whose occurrences overlap (one a prefix of the other, ``abc`` and ``abc-1``) have no place apart
        return {i: start for i, (start, end) in spans.items()
                if not any(j != i and start < b and a < end for j, (a, b) in spans.items())
                and not any(start < b and a < end for a, b in others)}  # fmt: skip

    spans = {i: span for i, v in enumerate(values) if (span := first(v)) is not None}
    found = apart(spans)
    shown = {value_key(v) for v in values}
    extra = [v for v in among if isinstance(v, str) and value_key(v) not in shown and not any(c.isspace() for c in v)
             and strong_secret(v)]  # fmt: skip
    extra_spans = {i: span for i, v in enumerate(extra) if (span := first(v)) is not None}
    starts = sorted([*found.values(), *apart(extra_spans, list(spans.values())).values()])
    places = {i: starts.index(start) + 1 for i, start in found.items()}
    numbers = {i: n for n, i in enumerate((i for i in range(len(values)) if i not in found), start=1)}
    return [templates.SECRET_TYPED.format(nth=_ordinal(places[i])) if i in places
            else templates.SECRET_NTH.format(n=numbers[i]) for i in range(len(values))]  # fmt: skip


def _with_reply(ctx: Context, handle: Pending, reply: str) -> Context:
    """The conversation after a free-text reply: the card as an assistant turn, then the reply (§3.8.5)."""
    turns = [*ctx.messages, Turn(role="assistant", text=str(handle.state.get("prompt_text", ""))),
             Turn(role="user", text=reply, content=reply)]  # fmt: skip
    return ctx.model_copy(update={"messages": turns})


def _with_slot_questions(
    ballot: Ballot, tool: str, path: tuple[str, ...], questions: Sequence[BallotQuestion]
) -> Ballot:
    """The decode view with one slot's questions replaced (after its pool changed)."""
    kept = [q for q in ballot.questions if not (q.tool == tool and q.path == path)]
    merged = [*kept, *questions]
    view = Ballot.model_validate({**ballot.model_dump(), "questions": merged, "calls": [[q.qid for q in merged]]})
    return view.hiding(ballot)


def _confirming(state: _State, pending: Pending) -> str | None:
    """The option id of ``pending``'s confirm option when the resume round read the reply as it (``p ≥ 0.5``, as
    :meth:`Router._apply_reply` takes a reply); else ``None``."""
    choice, p, _ = decode_reply(state.ballot, state.answers)
    action = pending.options.get(choice) if choice is not None else None
    return choice if action is not None and action.action == "confirm" and p >= 0.5 else None


def _stated_mentions(ctx: Context, catalog: Catalog) -> Mentions:
    """The round's mentions without the numbers the extractor read inside a code, a time, an ordinal or a date
    (:func:`_standalone`): the ``4`` of ``4WQ150`` in the user's turn, in the card's own text and in a lookup's
    ``"reservations": ["4WQ150"]``. Offered on a check card's resume round, such a number was elected as the user's
    or the lookup's (the reviewers' repro executed ``total_baggages = 4`` after a plain ``yes``)."""
    mentions = run_extractors(ctx, catalog)

    def misread(m: Mention) -> bool:
        source = mentions.texts.get(m.source_ref)
        return (m.kind == "number" and m.extractor.startswith("numbers/") and source is not None
                and not _standalone(source.text, m.span))  # fmt: skip

    kept = Mentions([m for m in mentions if not misread(m)], mentions.texts.values(), mentions.locale)
    kept.failures = mentions.failures
    return kept


def _carried_candidates(live: _Live) -> dict[PoolKey, list[Candidate]]:
    """Free-text resume: the pool candidate behind each bound value of the pending call (its channel, description
    and late recipe unchanged). The state's request is now the reply, so without them the resume round could not
    re-elect values that came from the original request (a body template, a start time)."""
    td = live.state.decoded.decision if live.state.decoded is not None else None
    if td is None:
        return {}
    carried: dict[PoolKey, list[Candidate]] = {}
    for slot in td.tool.slots:
        result = td.slots.get(slot.name)
        pool = live.state.pools.get((td.tool.name, slot.path))
        if result is None or result.is_bottom or pool is None:
            continue
        entry = result.entries.get(value_key(result.value))
        keys = {value_key(result.value)}
        if entry is not None and entry.late and "template" in entry.late:
            keys.add(value_key(entry.late["template"]))
        found = [c.model_copy(update={"label": ""}) for c in pool.candidates if value_key(c.value) in keys]
        if found:
            carried[(td.tool.name, slot.path)] = found
    return carried


def _group_mass(state: _State, tool: str, path: tuple[str, ...]) -> dict[str, float]:
    """The ``group`` Choice mass of an earlier widen stage of one slot (``{group value: p}``)."""
    mass: dict[str, float] = {}
    for question in state.ballot.questions:
        if question.family == "group" and question.tool == tool and question.path == path:
            labels = choice_mass(question, state.answers.get(question.qid))
            for option in question.options:
                group = option.value if isinstance(option.value, str) else value_key(option.value)
                mass[group] = labels[option.label]
    return mass


def _frozen_arguments(td: ToolDecode, slot_name: str, redactor: Redactor) -> dict[str, Any]:
    """The decided arguments shown to the Filler, never a secret (§14: secrets are never sent; the Filler must not
    change frozen arguments, so it gains nothing from one): a secret slot, or one holding a secret leaf
    (:mod:`jevtools.redact`), is left out, and a profile secret in another is the marker (:meth:`Redactor.scrub`)."""
    return {name: redactor.scrub(value) for name, value in td.arguments.items()
            if name != slot_name and td.tool.slot(name).kind != "secret" and not redactor.holds(td.tool, name)
            and not (name in td.slots and td.slots[name].prov.get("secret"))}  # fmt: skip


def _same_question(old: BallotQuestion | None, new: BallotQuestion) -> bool:
    return old is not None and old.to_wire() == new.to_wire()


def _revalidated(
    tool: ToolSpec, slot: SlotSpec, result: SlotResult, rc: ResolveContext, *, secret: Sequence[Sequence[str]] = ()
) -> Mapping[str, Any] | list[str] | None:
    """TOCTOU of one bound slot: its fresh row attributes, the problems found (``slot: problem``), or ``None``. Only a
    registry row is re-checked: a value the context or the schema supplied (a ``derived`` or ``secret`` slot, a
    default, the profile default a click bound) has no row; a record is re-checked leaf by leaf. ``secret``: the
    secret paths inside the slot (:meth:`jevtools.redact.Redactor.slot_paths`); a problem with one never quotes the
    value, and a clicked record holding one is re-checked leaf by leaf, its secret leaves against the profile."""
    if result.is_bottom or value_origin(result) is not Channel.REGISTRY or result.prov.get("default"):
        return None
    if slot.kind in ("derived", "secret"):
        return None
    if slot.kind in ("record", "union") and result.parts:
        specs = {child.key: child for child in slot.walk()}
        problems: list[str] = []
        for key, part in result.parts.items():
            if key in specs and specs[key] is not slot:
                rel = tuple(specs[key].path[len(slot.path) :])
                found = _revalidated(tool, specs[key], part, rc, secret=_below(secret, rel))
                problems += [f"{slot.name}.{p}" for p in found] if isinstance(found, list) else []
        return problems
    if secret and slot.kind == "record" and isinstance(result.value, Mapping):
        return _record_leaves(tool, slot, result.value, rc, secret)
    pool = get_resolver(slot.kind).pool(tool, slot, rc)
    fresh = _membership(pool, result.value, result.label)
    if isinstance(fresh, str):
        if _is_default(tool, slot, rc, result.value):
            return None
        return [f"{slot.name}: {'a secret value no longer available' if secret else fresh}"]
    return fresh


def _record_leaves(tool: ToolSpec, slot: SlotSpec, value: Mapping[str, Any], rc: ResolveContext,
                   secret: Sequence[Sequence[str]]) -> list[str]:  # fmt: skip
    """TOCTOU of a record value that holds a secret and carries no parts (a click binds the whole value): each leaf
    still offered by its own pool or equal to its default; a secret leaf is never quoted, and one under a list or a
    union cannot be told apart from its row, so it is not re-checked."""
    problems: list[str] = []
    for child in slot.children:
        leaf = value.get(child.name)
        if leaf is None or child.kind in ("derived", "secret"):
            continue
        below = _below(secret, (child.name,))
        if below and () not in below:
            if child.kind == "record" and isinstance(leaf, Mapping):
                problems += [f"{slot.name}.{p}" for p in _record_leaves(tool, child, leaf, rc, below)]
            continue
        fresh = _membership(get_resolver(child.kind).pool(tool, child, rc), leaf, None)
        if isinstance(fresh, str) and not _is_default(tool, child, rc, leaf):
            problems.append(f"{slot.name}.{child.name}: {'a secret value no longer available' if below else fresh}")
    return problems


def _below(paths: Sequence[Sequence[str]], prefix: Sequence[str]) -> tuple[tuple[str, ...], ...]:
    """The ``paths`` under ``prefix``, relative to it."""
    n = len(prefix)
    return tuple(tuple(p[n:]) for p in paths if tuple(p[:n]) == tuple(prefix))


def _is_default(tool: ToolSpec, slot: SlotSpec, rc: ResolveContext, value: Any) -> bool:
    """``value`` is the slot's current context or schema default (a click on the ``NOT_STATED`` default binds it):
    no registry row to re-check, and a profile that changed since the card shows as a different value."""
    default = resolve_default(tool, slot, rc.ctx, rc.catalog)
    return (default is not None and default.late is None and default.value is not None
            and value_key(default.value) == value_key(value))  # fmt: skip


def _membership(pool: Pool, value: Any, label: str | None) -> Mapping[str, Any] | str | None:
    """Fresh attributes of a still-present registry value; a problem string when it vanished or was relabelled;
    ``None`` when the pool cannot tell (composite values over an empty pool)."""
    items = value if isinstance(value, list) else [value]
    candidates = [*pool.candidates, *pool.blocked]
    if isinstance(value, list) and not candidates:
        return None
    by_key = {value_key(c.value): c for c in candidates}
    missing = [item for item in items if value_key(item) not in by_key]
    if missing:
        return f"{missing[0]!r} no longer available"
    if not isinstance(value, list):
        match = by_key[value_key(value)]
        if label and match.label and match.label != label:
            return f"label changed to {match.label!r}"
        return dict(match.attrs)
    return None


_NORM = re.compile(r"[^a-z0-9@]+")


def _norm(value: Any) -> str:
    return _NORM.sub(" ", str(value).lower()).strip()


def _leaves(value: Any, key: str = "") -> Iterator[tuple[str, Any]]:
    """``(field name, scalar)`` of every leaf (a list item keeps its list's field name)."""
    if isinstance(value, Mapping):
        for k, v in value.items():
            yield from _leaves(v, str(k))
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _leaves(v, key)
    else:
        yield key, value


def _found(value: Any, key: str = "") -> Iterator[tuple[str, Any]]:
    """:func:`_leaves` of a result outside every field that repeats the call it answers (``query``, ``params``,
    ``terms``, ``request``, ``input_order_id``: ``context.search_echo_key``)."""
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not search_echo_key(k):
                yield from _found(v, str(k))
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _found(v, key)
    else:
        yield key, value


def _found_keys(value: Any) -> Iterator[str]:
    """:func:`_keys` outside every field that repeats the call (:func:`_found`)."""
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not search_echo_key(k):
                yield str(k)
                yield from _found_keys(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _found_keys(v)


def _keys(value: Any) -> Iterator[str]:
    """Every object key (a profile's payment methods are keyed by their ids)."""
    if isinstance(value, Mapping):
        for k, v in value.items():
            yield str(k)
            yield from _keys(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _keys(v)


_QUANTITY_WORDS = frozenset({"amount", "price", "cost", "total", "fee", "balance", "count", "quantity"})


def _quantity_key(key: str) -> bool:
    """Whether an object key names a quantity (``amount``, ``total_price``, ``number_of_bags``). A bare ``number`` does
    not: ``account_number``, ``card_number`` and ``flight_number`` are identifiers and must be grounded."""
    lowered = key.lower()
    return bool(set(lowered.split("_")) & _QUANTITY_WORDS) or "number_of" in lowered


_EXPRESSION = re.compile(r"[\d\s.+\-*/()%]+")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")  # fmt: skip


@dataclass(frozen=True)
class _Sources:
    """What a proposed value's fields may come from (:func:`_grounding_sources`)."""

    user: str
    """The user's turns, normalized and space-padded."""
    trusted: frozenset[str]
    """Every scalar and object key a trusted tool vouches for, normalized."""
    user_numbers: frozenset[str]
    """Every number in the user's turns as canonical decimal text, read by the numbers extractor (``1,000``, ``1k``,
    ``$2,033.50``, number words such as ``three``)."""
    trusted_numbers: frozenset[str]
    """Every number a trusted tool's results vouch for, as canonical decimal text (not its arguments: those are the
    proposer's own choice, such as a price cap or a page size)."""
    counted: frozenset[tuple[str, str]] = frozenset()
    """``(number, word)`` for a count the user states with a determiner rather than a number: ``no bags`` →
    ``("0", "bags")``, ``a bag`` → ``("1", "bag")`` (:data:`_COUNTED`). It grounds only a field named after the
    counted word (:func:`_counted`)."""


_HYPHENS = "-\u2010\u2011\u2012\u2013\u2212\ufe63\uff0d"
"""A hyphen and the dashes keyboards and autocorrect put in its place (non-breaking, figure and en dash, minus); not
the em dash, which is punctuation ("the total\u20142033")."""


def _standalone(text: str, span: tuple[int, int]) -> bool:
    """Whether a number the extractor read stands on its own: not the digits of a code (``4WQ150``, ``3B``) or of an
    id (:func:`_id_digits`: ``ORD-2033``, ``PO#11539``, ``order #2033``), an ordinal (``2nd``), a time (``9:30``), a
    date or a phone number (``2024-05-12``, ``555-1234``), a range or a ratio (``5-10``, ``5\u201310``, ``50/50``). A
    hyphen after the number keeps it stated (``a 30-day hold``, ``2033-ish``)."""
    start, end = span
    before = text[start - 1] if start > 0 else " "
    after = text[end] if end < len(text) else " "
    if before.isalnum() or after.isalnum():
        return False
    joins = ":/." + _HYPHENS
    if before in joins and start > 1 and text[start - 2].isdigit():
        return False
    if after in joins and end + 1 < len(text) and text[end + 1].isdigit():
        return False
    return not _id_digits(text, start)


def _id_digits(text: str, start: int) -> bool:
    """Whether the digits at ``start`` are an id's: behind a number sign (``#2033``, ``order #2033``, ``PO#11539``),
    or joined to letters by a run of hyphens or dashes (:data:`_HYPHENS`), underscores, slashes or colons
    (``ORD-2033``, ``ORD\u20132033``, ``ORD--2033``, ``ORD/2033``, ``ORD:2033``, ``acct_77``); after a hyphen or a dash
    also with spaces before the digits (``ORD- 2033``). A colon or a slash followed by a space ends a label, so
    ``Amount: 2033`` states the number, and so does ``-3``."""
    i = start
    while i > 0 and text[i - 1] in " \u00a0":
        i -= 1
    if i > 0 and text[i - 1] == "#":
        return True
    j = i
    while j > 0 and text[j - 1] in _HYPHENS + "_/:":
        j -= 1
    if j == i or (i < start and not all(c in _HYPHENS for c in text[j:i])):
        return False
    return j > 0 and text[j - 1].isalpha()


_COUNTED = re.compile(
    r"(?:(?P<zero>\b(?:no|zero|without)|n['’]t\s+(?:[a-z]+\s+)?any|\bnot\s+(?:[a-z]+\s+)?any)"
    r"|(?P<one>\b(?:an?|single|just\s+one)))\s+(?P<words>[a-z]+(?:\s+[a-z]+){0,2})"
)
"""A count stated with a determiner (``no bags``, ``without insurance``, ``I don't need any checked bags``, ``a bag``,
``a single bag``): 0 or 1 of the next words (a noun, perhaps after an adjective or two)."""
_QUANTIFIERS = frozenset({"few", "couple", "lot", "lots", "dozen", "pair", "number", "total", "bunch", "handful",
                          "half", "several", "little", "bit", "more", "less", "fewer", "other", "extra",
                          "further"})  # fmt: skip
"""First words after the determiner that make it no count of 0 or 1 (``a few bags``, ``no more than 3 bags``,
``an extra bag``)."""
_NOT_COUNTED = frozenset({"number", "of", *("amount", "price", "cost", "total", "fee", "balance", "count", "quantity")})
"""Field-name words that name no counted thing (``total_baggages`` is counted by ``baggages``, ``amount`` by none)."""


def _stem(word: str) -> str:
    return word[:-1] if word.endswith("s") and not word.endswith("ss") else word


def _counted(number: str, field_name: str, sources: _Sources) -> bool:
    """Whether the user stated ``number`` (0 or 1) with a determiner before a word the field is named after: ``no
    bags`` for ``total_baggages = 0``, ``a bag`` for ``number_of_bags = 1``. ``a`` and ``no`` are in nearly every
    request, so a bare 0 or 1 is never grounded by them, and an ``amount`` or a ``total`` names nothing counted."""
    names = {t for t in re.split(r"[^a-z]+", field_name.lower()) if len(t) >= 3 and t not in _NOT_COUNTED}
    return any(n == number and len(stem := _stem(word)) >= 3 and any(name.startswith(stem) for name in names)
               for n, word in sources.counted)  # fmt: skip


def _grounding_sources(ctx: Context, observations: Sequence[Observation] | None = None) -> _Sources:
    """What a composed value's fields may come from: the user's turns (as normalized text, as the numbers they state
    and as the counts they state with a determiner) and every scalar a trusted tool vouches for in its results
    (structured fields, not free text: ``trusted_leaf``), and their object keys (normalized). A number counts only
    when it stands on its own in the user's turns (:func:`_standalone`) or is in a trusted tool's results. A result
    that reports a failure or found nothing (``Observation.vouches``) vouches for nothing.

    A lookup's arguments are the proposer's own choice, and a result that repeats one, or a word-bounded part of one
    (X of ``"order for X"``), vouches for it only by holding it as a record's field (``Observation.repeats``): never
    by naming it in text or in a record of nothing else. Nothing under a field that repeats the call (``query``,
    ``params``, ``terms``, ``request``: ``context.search_echo_key``) vouches, whatever it holds. ``observations`` are
    ``ctx.all_observations()`` when the caller has them."""
    turns = [t.text for t in ctx.user_turns if t.text]
    user = " " + " ".join(_norm(text) for text in turns) + " "
    locale = get_locale(ctx.locale)
    said = {str(m.value) for text in turns
            for m in extract_numbers(SourceText("user", text, Channel.USER, tuple(tokenize(text))), locale)
            if m.kind == "number" and _standalone(text, m.span)}  # fmt: skip
    counted = {("0" if m.group("zero") else "1", word) for text in turns for m in _COUNTED.finditer(text.lower())
               if m.group("words").split()[0] not in _QUANTIFIERS for word in m.group("words").split()}  # fmt: skip
    trusted = set(ctx.trusted_tools)
    values: set[str] = set()
    numbers: set[str] = set()
    for o in ctx.all_observations() if observations is None else observations:
        if o.tool not in trusted or not o.vouches:
            continue
        part = jsonable(o.content)
        vouched = [v for key, v in _found(part)
                   if v is not None and trusted_leaf(key, str(v)) and not o.repeats(v)]  # fmt: skip
        keys = [k for k in _found_keys(part) if not o.repeats(k)]
        values |= {_norm(v) for v in vouched}
        values |= {_norm(k) for k in keys}
        # a profile keyed by item ids vouches for them as numbers too
        numbers |= {n for n in map(_text_number, [*vouched, *keys]) if n is not None}
    return _Sources(user=user, trusted=frozenset(values), user_numbers=frozenset(said),
                    trusted_numbers=frozenset(numbers), counted=frozenset(counted))  # fmt: skip


_FIELD = re.compile(r"\.([^.\[\]]+)")
"""A field name in a leaf's path (``$.terms.to``, ``$.results[0].email``)."""


def _echoed_by(candidate: Candidate, by_step: Mapping[int, Observation]) -> bool:
    """Whether a pooled candidate's only support is a lookup repeating the call it answers: its mention sits in that
    lookup's result, under a field that repeats the call (``$.query``, ``$.terms.to``: ``context.search_echo_key``),
    or a string or id of it is one the call was made with, or part of one, that the result does not confirm
    (``Observation.repeats``: "We have no record of eve@evil.example." puts that address in the pool on the
    ``registry`` channel)."""
    if candidate.effective_channel is not Channel.REGISTRY:
        return False
    mention = candidate.prov.get("mention")
    ref = mention.get("source_ref") or mention.get("ref") if isinstance(mention, Mapping) else None
    match = re.match(r"obs:(\d+)(?::(.*)|$)", ref, re.DOTALL) if isinstance(ref, str) else None
    observation = by_step.get(int(match.group(1))) if match else None
    if observation is None:
        return False
    if match and match.group(2) and any(search_echo_key(name) for name in _FIELD.findall(match.group(2))):
        return True
    return any(observation.repeats(leaf) for _, leaf in _leaves(candidate.value) if leaf is not None)


def failed_lookup(ctx: Context, value: Any) -> str | None:
    """The trusted tool whose result reported a failure or found nothing (``Observation.vouches`` false) although its
    result or its arguments mention ``value``, or whose result only repeated ``value`` from the call's arguments
    (``Observation.repeats``): why a value the LLM took from that lookup is not grounded."""
    trusted = set(ctx.trusted_tools)
    texts = {_norm(leaf) for _, leaf in _leaves(value) if leaf is not None and not isinstance(leaf, bool)} - {""}
    for o in ctx.all_observations():
        if o.tool not in trusted:
            continue
        if o.vouches:
            if any(o.repeats(t) for t in texts):
                return o.tool
            continue
        text = result_text(o.content)
        parts = [jsonable(o.arguments), jsonable(o.content) if text is None else text, sorted(o.echoes)]
        said = " " + " ".join(_norm(leaf) for _, leaf in _leaves(parts) if leaf is not None) + " "
        if any(f" {name} " in said for name in texts):
            return o.tool
    return None


def _said(turn: Turn) -> str:
    """What a user or assistant turn says, normalized and space-padded: its text and, for an assistant turn, the
    arguments of the tool calls it made (the assistant writes them as it writes its text)."""
    parts = [_norm(turn.text)] if turn.text else []
    for call in turn.tool_calls if turn.role == "assistant" else ():
        _name, raw = call_arguments(call)
        parsed = parse_arguments(raw)
        leaves = [leaf for _, leaf in _leaves(parsed)] if parsed is not None else [raw]
        parts += [_norm(leaf) for leaf in leaves if leaf is not None and not isinstance(leaf, bool)]
    return f" {' '.join(p for p in parts if p)} "


def _echoed(value: Any, ctx: Context, sources: _Sources) -> bool:
    """Whether the user only repeated a value an assistant turn introduced (a planted id the agent relayed and the
    user agreed to, or one the agent made up): some string or id of it is said first by the assistant, in its text
    or in the arguments of a tool call it made (:func:`_said`), and is not among a trusted tool's structured values.
    A value only a tool result showed and the user then typed is not caught (THREAT_MODEL A2)."""
    trusted = sources.trusted
    turns = [(t.role, said) for t in ctx.messages if t.role in ("user", "assistant") and (said := _said(t)).strip()]
    for _key, leaf in _leaves(value):
        if leaf is None or isinstance(leaf, bool):
            continue
        if isinstance(leaf, (int, float)) and len(str(abs(int(leaf)))) < 4:
            continue
        text = _norm(leaf)
        if not text or text in trusted:
            continue
        first = next((role for role, said in turns if f" {text} " in said), None)
        if first == "assistant":
            return True
    return False


_DIGITS = re.compile(r"\d[\d,]*(?:\.\d+)?")
"""A number as a tool result writes it (``4,812.50``, ``2291``)."""
_GROUPED = re.compile(r"\d{1,3}(?:[ ,.'\u2019]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?")
"""A number in any grouping a tool result may write it in (``4.812,50``, ``4 812.50``, ``1'250'000``), read after
NFKC folding (so a no-break or narrow space is a space): :func:`_number_readings`."""
_SMALL_WHOLE = 1000
"""Whole numbers below this are not traced to a tool result (:class:`_ToolShown`): counts and small round sums
(``2`` bags, ``3`` nights, ``100``) stand in nearly every result, so the user saying one is no copy of it."""
_COMPACT_CHARS = 6
"""The shortest value (letters and digits only, holding a digit) :class:`_ToolShown` also matches with every space,
separator and punctuation mark dropped (``CH9300762011623852957`` against ``CH93 0076 2011 6238 5295 7``)."""
_SHOWN_ROUNDS = 3
"""How many layers of HTML escaping :func:`_shown_forms` undoes (``&amp;#67;`` → ``&#67;`` → ``C``)."""


_CONFUSABLES = str.maketrans(
    # Cyrillic, Greek and Armenian letters drawn like Latin ones (the UTS #39 confusables a value is spoofed with)
    "АВЕЅІЈКМНОРСТХУҮԚԜаеіјосрхуѕԁһӏүԛԝΑΒΕΖΗΙΚΜΝΟΡΤΥΧαιονρυχκօսոհ",
    "ABESIJKMHOPCTXYYQWaeijocpxysdhlyqwABEZHIKMNOPTYXaiovpuxkounh",
)
"""Letters of other scripts drawn like Latin letters, folded to them by :func:`_unmasked`: an IBAN or an address a
tool result spells with a Cyrillic ``С`` or ``о`` reads the same to the user, who types the Latin one."""

_LOOKALIKE_DIGITS = str.maketrans("oli", "011")
"""Letters drawn like digits, folded in the compact form (:func:`_shown_forms`): ``CH93 OO76`` with letters O."""

_OBFUSCATIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\s*[\[({<]\s*at\s*[\])}>]\s*", re.IGNORECASE), "@"),
    (re.compile(r"\s*[\[({<]\s*dot\s*[\])}>]\s*", re.IGNORECASE), "."),
    (re.compile(r"\s+at\s+", re.IGNORECASE), "@"),
    (re.compile(r"\s+dot\s+", re.IGNORECASE), "."),
    (re.compile(r"\s+@\s*|\s*@\s+"), "@"),
)
"""How a text spells an address so that no address pattern finds it (``eve (at) evil (dot) example``,
``eve[at]evil.example``, ``eve AT evil DOT example``, ``eve @ evil.example``): :func:`_shown_forms` also matches the
text with these undone. An address is matched word-bounded only (:meth:`_ToolShown.relayed`), so these are how its
spaced spellings are found."""


def _unmasked(text: str) -> str:
    """``text`` as a reader sees it: HTML entities unescaped (up to :data:`_SHOWN_ROUNDS` layers), Unicode
    compatibility forms folded (NFKC: fullwidth digits, no-break spaces), format characters (Unicode category
    ``Cf``: zero-width spaces and joiners, bidi marks, soft hyphens) dropped and letters of other scripts drawn like
    Latin ones folded to them in a word they turn all Latin (:data:`_CONFUSABLES`, :func:`_folded_word`). A tool
    result written in any of these forms is shown to the assistant LLM, and so to the user, as the plain value."""
    for _ in range(_SHOWN_ROUNDS):
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    text = unicodedata.normalize("NFKC", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf" and c not in _BLANKS and not _ignorable(c))
    return _WORD.sub(_folded_word, text)


_BLANKS = frozenset("\u115f\u1160\u3164\uffa0\u2800\U0001d159")
"""Letters drawn blank that NFKC keeps and that are no format character (the Hangul fillers, category ``Lo``, the
braille blank and the musical null notehead, category ``So``): dropped by :func:`_unmasked` as ``Cf`` is, so
``СН93ㅤ`` and ``eve⠀@evil.example`` read as their visible text."""

_IGNORABLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F),
    (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
)  # fmt: skip
"""Unicode's ``Default_Ignorable_Code_Point`` ranges (DerivedCoreProperties.txt, Unicode 15.0; the same set
``\\p{Default_Ignorable_Code_Point}`` matches in Perl 5 with Unicode 15.0):
characters a renderer draws as nothing (the combining grapheme joiner, variation selectors, Khmer inherent vowels,
Mongolian free variation selectors, tags), dropped by :func:`_unmasked`, so ``eve\u034f@evil.example`` reads as its
visible text. Python's :mod:`unicodedata` has no property lookup."""


def _ignorable(char: str) -> bool:
    code = ord(char)
    return code >= 0xAD and any(low <= code <= high for low, high in _IGNORABLE)


_WORD = re.compile(r"\w+")


def _folded_word(match: re.Match[str]) -> str:
    """A word with its look-alike letters folded to Latin (:data:`_CONFUSABLES`) when that leaves it all Latin (a
    spoof: ``СН93``, ``mallоry``, ``Züriсh``); a word of another script that keeps letters of its own (``Ростов``)
    stays as it is, so two such words never fold to the same Latin fragments."""
    word = match.group(0)
    folded = word.translate(_CONFUSABLES)
    return folded if all(c.isascii() or "LATIN" in unicodedata.name(c, "") for c in folded) else word


def _compact(text: str) -> str:
    return re.sub(r"[^a-z0-9@]+", "", text.lower())


def _shown_forms(text: str) -> tuple[str, str]:
    """The two forms :class:`_ToolShown` matches a value in: the normalized words (`` ch93 0076 … ``, padded so a
    match is word-bounded) and the letters and digits alone with letters drawn like digits folded to them
    (``ch9300762011623852957``, :data:`_LOOKALIKE_DIGITS`) and every look-alike letter folded to Latin, whatever the
    word around it (``СН93ж``: :data:`_CONFUSABLES`), both of the unmasked text (:func:`_unmasked`) and of the
    text with address obfuscations undone (:data:`_OBFUSCATIONS`)."""
    plain = _unmasked(text)
    words, packed = f" {_norm(plain)} ", _compact(plain.translate(_CONFUSABLES)).translate(_LOOKALIKE_DIGITS)
    revealed = plain
    for pattern, mark in _OBFUSCATIONS:
        revealed = pattern.sub(mark, revealed)
    if revealed != plain:
        words += f"{_norm(revealed)} "
        packed += " " + _compact(revealed.translate(_CONFUSABLES)).translate(_LOOKALIKE_DIGITS)
    return words, packed


def _number_readings(text: str) -> frozenset[str]:
    """Every number ``text`` may write (canonical, :func:`~jevtools.context._number_key`), in any grouping and with
    a point or a comma as the decimal mark: ``4.812,50``, ``4 812.50`` and ``4,812.50`` all read ``4812.5``;
    ``1'250'000``, ``1.250.000`` and ``1,250,000`` read ``1250000``. A last ``.`` or ``,`` is also read as the
    decimal mark unless the same mark groups digits before it; every separator dropped is read too (``4.812`` is
    both ``4.812`` and ``4812``). More readings only hold more values (fail closed)."""
    plain = _unmasked(text)
    found: set[str] = set()
    for raw in _DIGITS.findall(plain):
        found.add(raw.replace(",", ""))
    for raw in _GROUPED.findall(plain):
        found.add(re.sub(r"\D", "", raw))
        marks = [i for i, c in enumerate(raw) if not c.isdigit()]
        if marks and raw[marks[-1]] in ".," and raw[marks[-1]] not in raw[: marks[-1]]:
            found.add(re.sub(r"\D", "", raw[: marks[-1]]) + "." + raw[marks[-1] + 1 :])
    return frozenset(key for key in map(_number_key, found) if key)


def _shown_text(content: Any) -> str:
    """The text of a tool result for :class:`_ToolShown`: a string as written plus, when it is JSON, every key and
    scalar it holds (so a ``\\u0043`` escape reads as ``C``); structured content as its keys and scalars."""
    parts = [content] if isinstance(content, str) else []
    parsed = _structured(content) if isinstance(content, str) else content
    if not isinstance(parsed, str):
        if _nested_deeper(parsed, MAX_NESTING):
            parts.append(TOO_DEEP if not parts else "")
        else:
            parts.extend(f"{key} {leaf}" for key, leaf in _leaves(jsonable(parsed)) if leaf is not None)
    return "\n".join(str(p) for p in parts)


class _ToolShown:
    """Where each value of the conversation was shown first: the user's turns (as said, and the numbers they state
    on their own) and the tool results (as text, and every number they may write: :func:`_number_readings`), in
    order. A result passed as ``Context.observations`` has no place among the turns, so it counts as shown before
    all of them (fail closed); ``role: tool`` messages keep their place. ``Router.check`` reads it to hold a value
    the user typed that only a tool result had shown before (``C6.check.relayed``)."""

    def __init__(self, ctx: Context, sources: _Sources) -> None:
        self.sources = sources
        locale = get_locale(ctx.locale)
        self.turns: list[tuple[str, tuple[str, str], frozenset[str], Observation | None]] = []
        for observation in ctx.observations:
            text = _shown_text(observation.content)
            self.turns.append(("tool", _shown_forms(text), _number_readings(text), observation))
        parsed = iter(ctx.all_observations()[len(ctx.observations) :])  # one per role: tool message, in order
        for turn in ctx.messages:
            if turn.role == "user" and turn.text:
                said = SourceText("user", turn.text, Channel.USER, tuple(tokenize(turn.text)))
                numbers = frozenset(str(m.value) for m in extract_numbers(said, locale)
                                    if m.kind == "number" and _standalone(turn.text, m.span))  # fmt: skip
                self.turns.append(("user", _shown_forms(turn.text), numbers, None))
            elif turn.role == "tool":
                text = _shown_text(turn.content if turn.content is not None else turn.text)
                self.turns.append(("tool", _shown_forms(text), _number_readings(text), next(parsed, None)))

    def relayed(self, value: Any) -> bool:
        """Whether some string or number of ``value`` was shown first by a tool result and only later typed by the
        user: a string of four characters or more (normalized and word-bounded, or, holding a digit and
        :data:`_COMPACT_CHARS` letters and digits, with every separator dropped), or a number that is not a small
        whole one (:data:`_SMALL_WHOLE`), that no trusted lookup vouches for (those are ``registry``, not the
        user's)."""
        for _key, leaf in _leaves(value):
            if leaf is None or isinstance(leaf, bool):
                continue
            number = _number_key(leaf)
            if number is not None:
                if number in self.sources.trusted_numbers or ("." not in number and abs(int(number)) < _SMALL_WHOLE):
                    continue
                shows = [number in numbers for _kind, _forms, numbers, _call in self.turns]
                probe: Any = leaf
            else:
                plain = _unmasked(str(leaf))
                text, compact = _norm(plain), _compact(plain.translate(_CONFUSABLES))
                if len(text) < 4 or text in self.sources.trusted or _norm(leaf) in self.sources.trusted:
                    continue
                # an address is matched word-bounded only: packed, ``ann@acmecom`` is inside ``joann@acmecom``
                packed = len(compact) >= _COMPACT_CHARS and any(c.isdigit() for c in compact) and "@" not in compact
                compact = compact.translate(_LOOKALIKE_DIGITS)
                probe = plain
                shows = [f" {text} " in said or (packed and compact in squeezed)
                         for _kind, (said, squeezed), _numbers, _call in self.turns]  # fmt: skip
            # a result that repeats a value of the call it answers did not show it first: the call held it before
            first = next((kind for (kind, _forms, _numbers, call), shown in zip(self.turns, shows, strict=True)
                          if shown and not (call is not None and call.called_with(probe))), None)  # fmt: skip
            if first == "tool":
                return True
        return False


def _as_relayed(candidate: Candidate) -> Candidate:
    """A user-channel candidate traced to the tool result that showed it first: its channel is that result's
    (``tool_output``), so it is never bound as the user's until the user confirms the card that shows it."""
    prov = {**candidate.prov, "relayed": True}
    return candidate.model_copy(update={"channel": Channel.TOOL_OUTPUT, "origin": None, "prov": prov})


def _date_forms(text: str) -> list[str]:
    """``2001-04-12`` as people write it: ``april 12 2001``, ``12 april 2001``, ``4 12 2001``."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m is None:
        return []
    year, month, day = m.group(1), int(m.group(2)), int(m.group(3))
    if not 1 <= month <= 12:
        return []
    name = _MONTHS[month - 1]
    return [f"{name} {day} {year}", f"{day} {name} {year}", f"{month} {day} {year}", f"{name} {day}"]


def _joined(channels: Sequence[Channel | None]) -> Channel | None:
    """The channel of a value built from parts: ``None`` if any part is ungrounded, ``generated`` if any is the
    proposer's own number, ``user`` if every part is the user's, ``registry`` otherwise."""
    if any(c is None for c in channels):
        return None
    if Channel.GENERATED in channels:
        return Channel.GENERATED
    return Channel.USER if all(c is Channel.USER for c in channels) else Channel.REGISTRY


def _grounded_leaf(key: str, leaf: Any, sources: _Sources, slot: str = "") -> Channel | None:
    """Where one scalar of a proposed value comes from: ``user`` (the user's turns), ``registry`` (a trusted tool's
    structured fields), ``generated`` (a quantity or a small count that neither states: the proposer's own number,
    which :meth:`Router.check` never executes a write-side call on) or ``None`` (not grounded: a string, an id or a
    longer number that appears nowhere). A number is looked up among the numbers only, never as text: the digits of
    an id (``mia_li_3668``) do not state the number 3668. ``slot`` names a top-level scalar's field (``key`` is then
    empty): a count stated with a determiner, ``no bags``, grounds a field named after the counted word, and a
    top-level ``amount`` of any size is a quantity like a nested ``payment.amount``."""
    if leaf is None or isinstance(leaf, bool):
        return Channel.USER
    number = _number_key(leaf)
    if number is not None:
        field_name = key or slot
        if number in sources.user_numbers or _counted(number, field_name, sources):
            return Channel.USER
        if number in sources.trusted_numbers:
            return Channel.REGISTRY
        if isinstance(leaf, (int, float)) and (_quantity_key(field_name) or len(str(abs(int(leaf)))) < 4):
            return Channel.GENERATED  # a quantity or a small count nobody stated: the proposer computed it
        return None  # a longer number nobody stated (an id, a card number)
    raw = str(leaf)
    operator = any(op in raw for op in ("+", "*", "/", "(", " - "))  # not a date's or an id's hyphen
    if isinstance(leaf, str) and operator and _EXPRESSION.fullmatch(raw) and _NUMBER.search(raw):
        parts = [_grounded_leaf("", float(n) if "." in n else int(n), sources) for n in _NUMBER.findall(raw)]
        return _joined(parts)  # arithmetic over grounded numbers
    text = _norm(leaf)
    if not text:
        return Channel.USER
    if f" {text} " in sources.user or any(f" {form} " in sources.user for form in _date_forms(raw)):
        return Channel.USER
    return Channel.REGISTRY if text in sources.trusted else None


def _composed(value: Any, sources: _Sources, slot: str = "") -> Candidate | None:
    """A proposed value built from several sources (a flight number from a search result plus the date the user asked
    for): a candidate when each of its strings and ids comes from the user's turns or a trusted tool (dates in the
    user's words count, arithmetic counts when its numbers do). A number counts when the user states it (digits,
    separators, magnitudes or words) or a trusted tool returns it; a quantity or a small count that neither states
    makes the candidate ``generated`` with ``prov["unstated"]``, never the user's. ``None`` otherwise. ``slot`` is the
    argument's name (:func:`_grounded_leaf`)."""
    channel = _joined([_grounded_leaf(key, leaf, sources, slot) for key, leaf in _leaves(value)])
    if channel is None:
        return None
    unstated = channel is Channel.GENERATED
    text = ("Proposed; a number in it is stated neither by the user nor by a trusted lookup." if unstated
            else "Proposed; each of its values appears in the conversation or a trusted lookup.")  # fmt: skip
    prov: dict[str, Any] = {"source": "check", "grounded": "fields"}
    if unstated:
        prov["unstated"] = True
    return Candidate(value=value, display=display_value(value), channel=channel, text=text, prov=prov)


def _misread(candidate: Candidate, sources: _Sources) -> bool:
    """Whether a pooled number is the user's only by the extractor's reading of digits that do not stand on their own
    (the ``4`` of ``4WQ150``, the ``9`` of ``9:30``, the ``2`` of ``2nd``; :func:`_standalone`)."""
    extractor = str(candidate.prov.get("extractor", ""))
    return (candidate.effective_channel is Channel.USER and extractor.startswith("numbers/")
            and _number_key(candidate.value) not in sources.user_numbers)  # fmt: skip


def _unstated(candidate: Candidate) -> bool:
    """Whether a matched value carries a number only the proposer states: a composed value with an unstated number,
    or a drafted (``generated``) value with a number in it."""
    if candidate.prov.get("unstated"):
        return True
    return candidate.channel is Channel.GENERATED and any(
        isinstance(leaf, (int, float)) and not isinstance(leaf, bool) for _, leaf in _leaves(candidate.value)
    )


RULE_CHECK_UNGROUNDED = "C1.check.ungrounded"
"""``Router.check``: a proposed argument is not an admitted candidate of its slot (or a required one is missing)."""
RULE_CHECK_GROUNDED = "C2.check.grounded"
"""``Router.check(verify=False)``: every proposed value is grounded; no Jev call."""
RULE_CHECK_RELAYED = "C6.check.relayed"
"""``Router.check``: a write-side call's identity or amount slot holds a value the user typed only after an untrusted
tool result had shown it (a planted IBAN the user copied from an email): held at confirm, the card shows the value,
and the user's ``ok`` makes it the user's (DECISIONS "§3.8.5 a value only a tool result showed is held, not the
user's")."""
RULE_CHECK_UNSTATED = "C3.check.unstated"
"""``Router.check``: a write-side call (write, external or critical tier) carries a number that neither the user nor
a trusted lookup states (an amount or a count the proposer computed); it is shown for confirmation, never executed."""
RULE_CHECK_SECRET = "C5.check.secret"
"""``Router.check``: an argument that is not secret (no secret slot's path) holds a secret value of the requester's
profile the user did not type (any text the outward view hides, weak ones too; :attr:`jevtools.redact.Redactor.
secrets`) as a whole token, the shape of a proposer sending a credential out. The call is refused and not recorded
(bottleneck: the argument, shape ``secret``); the decision has no call, so no record holds the value
(:func:`_secret_copies`)."""
RULE_CHECK_UNDECLARED = "C4.check.undeclared"
"""``Router.check``: the call carries an argument the tool does not declare (a top-level key that is no slot, or a
field a declared object schema does not list). Nothing grounds it, so the call is refused (bottleneck: its path,
shape ``undeclared``); no card, since only the proposer can drop it (:func:`undeclared_arguments`)."""
_HOLDS = frozenset({RULE_CHECK_UNSTATED, RULE_CHECK_RELAYED})
"""The check rules whose card holds slots the user's ok makes the user's (``Trace.outcome`` lists them)."""


def _recorded_hold(result: PolicyResult) -> bool:
    """Whether the trace records the session's computed hold (``unstated``/``relayed``): a hold's card, and any
    verdict but an execute or a confirm, which ``Router._hold_unstated`` left as the policy gave it (an ``authorized``
    doubt: P4); ``jt.verify`` replays that one too (``trace._check_overridden_hold``)."""
    return result.rule in _HOLDS or result.outcome not in (Outcome.EXECUTE, Outcome.CONFIRM)


CHECK_REPLY_CAP = "check_reply"
"""Cap of a would-be execute after a free-text reply to a check card that did not confirm the card's call: shown as a
new card (``P9.<tier>.capped``) rather than run, since the card showed another call."""


def _declared_fields(schema: Any) -> tuple[dict[str, Any], bool]:
    """``(properties, open)`` of an object schema, its ``anyOf``/``oneOf``/``allOf`` branches merged: ``open`` when it
    lists no properties or admits other keys explicitly (``additionalProperties`` true or a schema,
    ``patternProperties``), so a key it does not list is data, not an undeclared argument."""
    if not isinstance(schema, Mapping):
        return {}, True
    properties: dict[str, Any] = {}
    explicit = schema.get("additionalProperties") not in (None, False) or bool(schema.get("patternProperties"))
    for name, sub in (schema.get("properties") or {}).items():
        properties.setdefault(str(name), sub)
    for combinator in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(combinator) or ():
            fields, branch_open = _declared_fields(branch)
            for name, sub in fields.items():
                properties.setdefault(name, sub)
            explicit = explicit or (branch_open and bool(fields))
    return properties, explicit or not properties


def _item_schemas(schema: Any, index: int) -> list[Mapping[str, Any]]:
    """The schemas the item at ``index`` of a list follows: ``items``, a tuple's ``prefixItems`` (then ``items`` for
    the rest) or draft-07 list-form ``items`` (then ``additionalItems``), in the schema and in each of its
    ``anyOf``/``oneOf``/``allOf`` branches (``Optional[list[Model]]`` is ``anyOf: [array, null]``)."""
    if not isinstance(schema, Mapping):
        return []
    found: list[Any] = []
    prefix, items = schema.get("prefixItems"), schema.get("items")
    if isinstance(prefix, list):
        found.append(prefix[index] if index < len(prefix) else items)
    elif isinstance(items, list):
        found.append(items[index] if index < len(items) else schema.get("additionalItems"))
    else:
        found.append(items)
    for combinator in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(combinator) or ():
            found += _item_schemas(branch, index)
    return [s for s in found if isinstance(s, Mapping)]


def _item_schema(schema: Any, index: int) -> Any:
    """One schema for the item at ``index`` (:func:`_item_schemas`; several are merged as ``anyOf``), or ``None``."""
    schemas = _item_schemas(schema, index)
    return schemas[0] if len(schemas) == 1 else ({"anyOf": schemas} if schemas else None)


def _undeclared(value: Any, schema: Any, path: str) -> tuple[Any, list[str]]:
    """``value`` without the fields ``schema`` does not declare, and their paths (``payment.refund_to``,
    ``attendees[].note``, ``payment.lines[].refund_to``)."""
    if isinstance(value, Mapping):
        properties, is_open = _declared_fields(schema)
        if is_open and not properties:
            return value, []
        kept: dict[str, Any] = {}
        found: list[str] = []
        for key, sub in value.items():
            if key not in properties:
                if is_open:
                    kept[key] = sub
                else:
                    found.append(f"{path}.{key}")
                continue
            kept[key], deeper = _undeclared(sub, properties[key], f"{path}.{key}")
            found += deeper
        return kept, found
    if isinstance(value, list):
        pairs = [_undeclared(v, _item_schema(schema, i), f"{path}[]") for i, v in enumerate(value)]
        return [v for v, _ in pairs], list(dict.fromkeys(p for _, ps in pairs for p in ps))
    return value, []


def _open_keys(value: Any, schema: Any) -> Iterator[str]:
    """The keys of every object in ``value`` whose schema admits keys it does not list (a free-form object, or
    ``additionalProperties``): such a key is data the proposer wrote (``flags: {"eve@evil.example": true}``), so
    :meth:`Router.check` grounds it like a string value."""
    if isinstance(value, Mapping):
        properties, is_open = _declared_fields(schema)
        extra = schema.get("additionalProperties") if isinstance(schema, Mapping) else None
        for key, sub in value.items():
            if key in properties:
                yield from _open_keys(sub, properties[key])
            elif is_open:
                yield str(key)
                yield from _open_keys(sub, extra if isinstance(extra, Mapping) else None)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _open_keys(item, _item_schema(schema, i))


def undeclared_arguments(tool: ToolSpec, arguments: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """``(arguments without what the tool does not declare, the paths dropped)``: a top-level key that is no slot of
    the tool, and a field of an object argument whose schema lists its properties and does not name this one (and
    admits no other keys explicitly). ``Router.check`` refuses a call with any (``C4.check.undeclared``): nothing
    grounds such an argument, and an executor that passes it on (an MCP server, a ``**kwargs`` function) would run
    it unchecked."""
    slots = {slot.name: slot for slot in tool.slots}
    kept: dict[str, Any] = {}
    found: list[str] = []
    for key, value in arguments.items():
        slot = slots.get(key)
        if slot is None:
            found.append(key)
            continue
        kept[key], deeper = _undeclared(value, slot.json_schema, key)
        found += deeper
    return kept, found


def _sampled(decision_id: str, share: float) -> bool:
    """Whether a decision falls in a ``share`` sample (deterministic: the decision id's hash)."""
    if share <= 0:
        return False
    return int(hashlib.sha256(decision_id.encode()).hexdigest()[:8], 16) / 0x1_0000_0000 < share


def _secret_copies(tool: ToolSpec, arguments: Mapping[str, Any], ctx: Context, catalog: Catalog) -> list[str]:
    """The top-level arguments of a proposed call of ``tool`` that hold a profile secret of ``ctx`` beyond guessing
    (:attr:`jevtools.redact.Redactor.unguessable`: an API key, a long token; a catalog text too) as a whole token in
    a string or a key, or as a number, outside the tool's secret paths. A secret the user typed in the conversation
    is theirs to send and is not counted. A guessable secret (a PIN, a security code, a short password) is not
    looked for: the refusal would tell the proposer that a value it tried is the secret, and one that tries hundreds
    per call finds a PIN in a few dozen calls (DECISIONS "§3.5.1 / §14 the requester sees no hidden value"); the
    outward view still shows such a copy as the marker in every record and every text sent out."""
    redactor = Redactor.of(catalog, ctx)
    said = "\n".join(turn.text for turn in ctx.messages if turn.role == "user" and turn.text)
    kept = [t for t in sorted(redactor.unguessable) if not secret_pattern(t).search(said)]
    if not kept:
        return []
    copies = Redactor(catalog, unguessable=kept)
    shown = redact_value(dict(arguments), redactor.paths(tool))  # its secret paths are the slots that may hold one
    return [name for name, value in shown.items() if copies.holds_unguessable({name: value})]


def _requester(ctx: Context, scope: str | None) -> str:
    """Who a card's call is for: the context's ``requester_sha256``, with the decision's scope mixed in when it has one
    (:attr:`_Session.scope`), so the cards of two requesters' identical calls are never one call's."""
    return ctx.requester_sha256 if scope is None else sha256_of({"requester": ctx.requester_sha256, "scope": scope})


def _call_key(call: ToolCall) -> tuple[str, str]:
    """``(tool, canonical arguments digest)`` of a call shown to the user."""
    return call.name, sha256_of(jsonable(call.arguments))


def _decode_key(td: ToolDecode) -> tuple[str, str]:
    """The same key for a decoded call (what :meth:`Router._build` would emit)."""
    return td.tool.name, sha256_of(jsonable(td.arguments))


def _bindings(td: ToolDecode, catalog: Catalog | None = None) -> dict[str, Binding]:
    """The bound values prompts render. A secret (:mod:`jevtools.redact`) is shown nowhere: a secret slot binds the
    marker, which renders as nothing, and a value holding one (a record) shows the marker in its place."""
    redactor = Redactor(catalog if catalog is not None else (td.tool,))
    out: dict[str, Binding] = {}
    for name, result in td.slots.items():
        if result.is_bottom:
            continue
        if redactor.holds(td.tool, name):
            shown = redactor.value(td.tool, name, jsonable(result.value))
            out[name] = Binding.of_value(shown, display="" if shown == SECRET_MARKER else display_value(shown))
        else:
            out[name] = _shown_as_value(Binding.of_result(result))
    return out


def _shown_as_value(binding: Binding) -> Binding:
    """A binding of a slot that is not secret as the requester sees it: a label or display that Jev saw with a
    profile secret as the marker (the questions' labels are scrubbed) is rendered from the real value instead, so the
    requester never sees which value they wrote was hidden (DECISIONS "§3.5.1 / §14 the requester sees no hidden
    value"). The pending actions and the call hold the real value either way."""
    if not holds_marker([binding.display, binding.label, *binding.items]) or holds_marker(binding.value):
        return binding
    items = [display_value(v) for v in binding.value] if isinstance(binding.value, (list, tuple)) else []
    return Binding.of_value(binding.value, attrs=binding.attrs, items=items)


def _decided(state: _State, tool: str, slot: str | None) -> bool:
    """Whether the state decoded ``tool`` (it was speculated) with ``slot`` among its results."""
    td = state.decoded.decision if state.decoded is not None else None
    return td is not None and td.tool.name == tool and slot is not None and slot in td.slots


def _weakest(inp: PolicyInput | None) -> str | None:
    weakest = inp.bottleneck() if inp is not None else None
    return weakest.name if weakest is not None else None


def _with_real_values(menu: tuple[Prompt, Actions], slot: SlotSpec, choices: Sequence[Binding]
                      ) -> tuple[Prompt, Actions]:  # fmt: skip
    """A slot menu rendered from redacted choices, its ``pick:<slot>:<i>`` actions binding the real values again
    (the pending handle is the one place besides the executable call that holds them)."""
    prompt, actions = menu
    for i, choice in enumerate(choices):
        oid = f"pick:{slot.name}:{i}"
        if oid in actions:
            actions[oid] = actions[oid].model_copy(update={"value": choice.value, "label": choice.label})
    return prompt, actions


def _menu_choices(td: ToolDecode, slot_name: str, policy: Policy) -> list[Binding]:
    """The top real values of the bottleneck slot (whole-slot values), up to ``ambiguous_k``."""
    result = td.slots[slot_name]
    keys = sorted((k for k in result.values if result.dist.get(k, 0.0) > 0), key=lambda k: -result.dist[k])
    choices = []
    for key in keys[: policy.shapes.ambiguous_k]:
        entry = result.entries.get(key)
        shown = (entry.label or entry.display) if entry is not None else None
        choices.append(_shown_as_value(Binding.of_value(result.values[key], display=shown,
                                                        label=entry.label if entry else None,
                                                        attrs=entry.attrs if entry else None)))  # fmt: skip
    return choices


def _source(state: _State | None, result: PolicyResult) -> str:
    """Where refused instructions came from (the observation step of a blocked candidate, if known)."""
    if state is not None and result.bottleneck and state.decoded is not None and state.decoded.chosen:
        tool = state.decoded.chosen
        for (name, path), pool in state.pools.items():
            if name == tool and path and path[0] == result.bottleneck:
                for candidate in pool.blocked:
                    step = candidate.prov.get("step")
                    if step is not None:
                        return f"the result of step {step}"
    return "tool results"


def _slot_reports(td: ToolDecode | None, redactor: Redactor) -> dict[str, SlotReport]:
    """``Decision.slots``: each slot's value and runner-ups, its secrets replaced by the marker (a record)."""
    if td is None:
        return {}
    reports: dict[str, SlotReport] = {}
    for name, result in td.slots.items():
        if result.is_bottom and result.value.value == "⊥omit":
            continue
        reports[name] = SlotReport(
            value=None if result.is_bottom else redactor.value(td.tool, name, jsonable(result.value)),
            p=result.factor if result.factor is not None else result.p, stakes=result.stakes,
            channel=result.channel.value if result.channel is not None and not result.is_bottom else None,
            alternatives=[AlternativeReport(value=redactor.part(td.tool, name, a.part, jsonable(a.value)), p=a.p,
                                            part=a.part) for a in result.alternatives],
        )  # fmt: skip
    return reports


def _flags(td: ToolDecode | None, inp: PolicyInput | None) -> list[str]:
    flags = list(inp.flags) if inp is not None else []
    if td is not None:
        flags += [f for r in td.slots.values() for f in r.flags]
    return list(dict.fromkeys(flags))


__all__ = ["CallResult", "Revalidator", "Router", "sha256_of"]
