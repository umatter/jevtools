"""The Ballot: the conformance boundary between planning and asking (spec §3.5.7).

A Ballot holds the exact state, the ordered questions with their options and decode entries, the per-tool
viability records, the split plan and the hashes. Everything from the Ballot onward is byte-identical across
implementations: :meth:`Ballot.to_requests` is the normative Ballot → JevRequest mapping.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from jevtools._version import SPEC_VERSION
from jevtools.candidates import LABEL_MAX, SENTINELS, Candidate, Channel, DecodesTo, make_label
from jevtools.canonical import canonical_json, canonical_str, jsonable, sha256_of
from jevtools.context import Mode
from jevtools.policy import Tier
from jevtools.qid import is_valid_qid, make_qid, opaque_ids
from jevtools.redact import SECRET_MARKER
from jevtools.redact import scrub as scrub_texts

if TYPE_CHECKING:
    from jevtools.validate import Limits

from jevtools.wire import (
    ChoiceQuestion,
    DecisionRequest,
    JSONContent,
    NoulCriteria,
    NoulQuestion,
    Question,
    ScoreQuestion,
)

Family = Literal[
    "tool", "authorized", "slot", "probe", "present", "rev", "date", "time", "accept", "mention", "more",
    "item", "member", "branch", "joint", "done_after", "bucket", "group", "reply", "segmentation", "verify",
    "unique", "count",
]  # fmt: skip
"""Question families (spec §3.5.3)."""
Primitive = Literal["choice", "noul", "score"]
IdMode = Literal["dotted", "opaque"]

FAMILY_ORDER: tuple[str, ...] = (
    "slot", "probe", "date", "time", "accept", "mention", "more", "item", "count", "member", "branch", "bucket",
    "group", "present", "rev", "verify", "unique",
)  # fmt: skip
"""Order of a slot's question families within the plan (§3.5.3 table order, probes after the slot question)."""


class BallotOption(BaseModel):
    """A real option of a Choice: the label Jev sees and the decode entry (value, channel, provenance)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    value: Any = None
    text: JSONContent | None = None
    """Option description sent as the criterion (``None`` allowed for self-explanatory enum members)."""
    channel: Channel | None = None
    """Provenance channel (``None`` for tool options and joint combinations, whose parts carry their own)."""
    prov: dict[str, Any] = Field(default_factory=dict)
    late: dict[str, Any] | None = None

    @classmethod
    def from_candidate(cls, candidate: Candidate) -> BallotOption:
        """The option of a labelled candidate (attributes such as balances stay behind: never sent to Jev).

        ``channel`` is the candidate's *effective* channel, the trust its value carries (a ``history`` value inherits
        its origin's), so the policy's caps and channel checks see a tool-output value that an assistant turn
        repeated as ``tool_output`` (§3.4.2). The channel it arrived through is kept in ``prov["via"]``.
        """
        channel = candidate.effective_channel
        prov = candidate.prov if channel is candidate.channel else {**candidate.prov, "via": candidate.channel.value}
        return cls(
            label=candidate.label,
            value=candidate.value,
            text=candidate.text,
            channel=channel,
            prov=prov,
            late=candidate.late,
        )


class SentinelSpec(BaseModel):
    """A sentinel option: its normative text and what it decodes to (``default`` carries the value or a late recipe)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decodes_to: DecodesTo
    text: JSONContent | None = None
    value: Any = None
    """For ``decodes_to == "default"``: the default value (when known at compile time)."""
    late: dict[str, Any] | None = None
    """For a late-bound default: ``{"default_from": "from_account.currency"}``."""
    channel: Channel | None = None
    """Channel of the default value (``author`` for schema defaults, ``registry`` for context defaults)."""
    display: str | None = None
    """Display form of the default."""
    secret: bool = False
    """The default is a secret profile field's (:mod:`jevtools.redact`): the document, and so the Ballot's hash and
    every stored Ballot, holds the marker in place of ``value``. Decoding the object binds the value; decoding a
    stored document binds the marker, as the trace's bindings hold it."""

    def to_doc(self) -> dict[str, Any]:
        """Ballot-document form: ``decodes_to`` and ``text`` always, the rest only when set (``secret``: the value is
        the marker)."""
        doc: dict[str, Any] = {"decodes_to": self.decodes_to, "text": self.text}
        for key in ("value", "late", "channel", "display"):
            value = getattr(self, key)
            if value is not None:
                doc[key] = SECRET_MARKER if key == "value" and self.secret else jsonable(value)
        if self.secret:
            doc["secret"] = True
        return doc


class BallotQuestion(BaseModel):
    """One question with its decode map (spec §3.5.7).

    ``primitive`` is ``choice`` (``options`` + ``sentinels``), ``noul`` (optional ``criteria`` ``{"true", "false"}``)
    or ``score`` (``levels``). ``meta`` holds resolver-private decode information (anchor text, list part, reading
    names…); it is part of the Ballot, so decoding needs nothing else.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    qid: str
    family: Family
    tool: str | None = None
    """Tool name (``None`` for ``tool``/``reply``/``segmentation``)."""
    path: tuple[str, ...] = ()
    """Slot path (empty for tool-level questions)."""
    kind: str | None = None
    stakes: str | None = None
    primitive: Primitive
    instructions: JSONContent
    options: list[BallotOption] = Field(default_factory=list)
    sentinels: dict[str, SentinelSpec] = Field(default_factory=dict)
    criteria: dict[str, JSONContent] | None = None
    """Noul criteria ``{"true": …, "false": …}`` (``None`` → sent without criteria)."""
    levels: list[JSONContent] | None = None
    """Score levels, lowest first."""
    meta: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_shape(self) -> BallotQuestion:
        if self.primitive == "choice":
            if self.criteria is not None or self.levels is not None:
                raise ValueError(f"{self.qid}: a choice has options and sentinels, not criteria/levels")
            unknown = set(self.sentinels) - SENTINELS
            if unknown:
                raise ValueError(f"{self.qid}: unknown sentinel label(s) {sorted(unknown)}")
        elif self.options or self.sentinels:
            raise ValueError(f"{self.qid}: only choices have options and sentinels")
        if self.primitive == "score" and not self.levels:
            raise ValueError(f"{self.qid}: a score needs levels")
        if self.primitive != "score" and self.levels is not None:
            raise ValueError(f"{self.qid}: only scores have levels")
        if self.primitive != "noul" and self.criteria is not None:
            raise ValueError(f"{self.qid}: only nouls have criteria")
        return self

    @property
    def criteria_null(self) -> bool:
        """``True`` when the wire question carries no ``criteria`` (a Noul without criteria)."""
        return self.primitive == "noul" and self.criteria is None

    @property
    def labels(self) -> list[str]:
        """Choice labels in wire order: options, then sentinels."""
        return [o.label for o in self.options] + list(self.sentinels)

    def decode_label(self, label: str) -> BallotOption | SentinelSpec | None:
        """The decode entry of a label (``None`` for labels this question did not send)."""
        if label in self.sentinels:
            return self.sentinels[label]
        for option in self.options:
            if option.label == label:
                return option
        return None

    def to_wire(self, *, object_instructions: bool = True) -> Question:
        """The wire question (normative: option criteria first, then sentinel texts).

        ``object_instructions=False`` (a backend that rejects JSON-object instructions, §8.7) flattens
        ``{"question", <key>: <value>}`` to ``question + "\n<Key>: " + canonical JSON of value``.
        """
        instructions = self.instructions if object_instructions else flatten_instructions(self.instructions)
        if self.primitive == "choice":
            criteria: dict[str, JSONContent | None] = {o.label: o.text for o in self.options}
            criteria.update({label: s.text for label, s in self.sentinels.items()})
            return ChoiceQuestion(instructions=instructions, criteria=criteria)
        if self.primitive == "noul":
            noul = NoulCriteria(**self.criteria) if self.criteria is not None else None
            return NoulQuestion(instructions=instructions, criteria=noul)
        assert self.levels is not None
        return ScoreQuestion(instructions=instructions, criteria=list(self.levels))

    def to_doc(self) -> dict[str, Any]:
        """Ballot-document form in normative key order."""
        doc: dict[str, Any] = {
            "qid": self.qid,
            "family": self.family,
            "tool": self.tool,
            "path": list(self.path),
            "kind": self.kind,
            "stakes": self.stakes,
            "primitive": self.primitive,
            "instructions": self.instructions,
            "criteria_null": self.criteria_null,
            "options": [jsonable(o) for o in self.options],
            "sentinels": {label: s.to_doc() for label, s in self.sentinels.items()},
        }
        if self.criteria is not None:
            doc["criteria"] = self.criteria
        if self.levels is not None:
            doc["levels"] = self.levels
        doc["meta"] = jsonable(self.meta)
        return doc

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> BallotQuestion:
        """Inverse of :meth:`to_doc`."""
        return cls.model_validate({k: v for k, v in doc.items() if k != "criteria_null"})

    def scrubbed(self, scrub: Callable[[Any], Any] | None, limits: Limits | None = None) -> BallotQuestion:
        """This question as it goes on the wire with the profile secrets hidden (``scrub``:
        :meth:`jevtools.redact.Redactor.scrub`; DECISIONS "§3.5.1 / §14 secrets in every outward text"): its
        instructions, criteria, levels, option labels and texts and sentinel texts. A label the scrub changed is
        made unique again (``‹secret› (2)``), so every answer still names one option. The decode entries (values,
        provenance, ``meta``) keep the real values: the Ballot document scrubs them (:meth:`Ballot.hide`).

        The marker may be longer than the secret it replaces, so a text the scrub changed is cut back to ``limits``
        (an option's or a sentinel's text to ``desc_max``, an accept question's candidate to ``accept_max``, the
        rest of the instructions to ``instr_max``): the question still passes preflight, and whether a value was
        hidden never changes what is asked, only how its text reads."""
        if scrub is None:
            return self
        label_max = limits.label_max if limits is not None else LABEL_MAX
        labels = [o.label for o in self.options]
        shown = [scrub(label) for label in labels]
        options: list[BallotOption] = []
        taken = [label for label, new in zip(labels, shown, strict=True) if label == new]
        for n, (option, new) in enumerate(zip(self.options, shown, strict=True), start=1):
            if new != option.label:
                slot = self.path[-1] if self.path else "option"
                new = make_label(new, slot=slot, n=n, label_max=label_max, taken=taken)
                taken.append(new)
            text = _fit(scrub(option.text), option.text, limits.desc_max if limits is not None else None)
            options.append(option.model_copy(update={"label": new, "text": text}))
        sentinels = {k: s.model_copy(update={"text": _fit(scrub(s.text), s.text, limits.desc_max if limits else None)})
                     for k, s in self.sentinels.items()}  # fmt: skip
        update = {"instructions": _fit_instructions(scrub(self.instructions), self.instructions, limits),
                  "options": options, "sentinels": sentinels, "criteria": scrub(self.criteria),
                  "levels": scrub(self.levels)}  # fmt: skip
        new_question = self.model_copy(update=update)
        return self if new_question == self else new_question


def _length(value: Any) -> int:
    """A text's length as preflight measures it (``validate._text_length``)."""
    return len(value) if isinstance(value, str) else len(canonical_str(value))


def _fit(shown: Any, real: Any, limit: int | None) -> Any:
    """``shown`` (``real`` scrubbed) cut back to ``limit`` when the scrub made it longer than that: a string from its
    end, a JSON text by its longest string. A text the scrub left alone is returned as it is."""
    if limit is None or shown == real or _length(shown) <= limit:
        return shown
    if isinstance(shown, str):
        return shown[:limit]
    if isinstance(shown, dict):
        out = dict(shown)
        for _ in range(len(out)):
            excess = _length(out) - limit
            longest = max((k for k, v in out.items() if isinstance(v, str)), key=lambda k: len(out[k]), default=None)
            if excess <= 0 or longest is None:
                break
            out[longest] = out[longest][: max(0, len(out[longest]) - excess)]
        return out
    return shown


def _fit_instructions(shown: Any, real: Any, limits: Limits | None) -> Any:
    """Instructions ``shown`` (``real`` scrubbed) within ``limits``: an accept question's ``candidate`` within
    ``accept_max``, the rest within ``instr_max`` (:func:`jevtools.validate.check_question`)."""
    if limits is None or shown == real:
        return shown
    if isinstance(shown, dict) and isinstance(real, dict) and "candidate" in shown:
        candidate = _fit(shown["candidate"], real.get("candidate"), limits.accept_max)
        rest = _fit({k: v for k, v in shown.items() if k != "candidate"},
                    {k: v for k, v in real.items() if k != "candidate"}, limits.instr_max)  # fmt: skip
        return {k: (candidate if k == "candidate" else rest[k]) for k in shown}
    return _fit(shown, real, limits.instr_max)


class ToolViability(BaseModel):
    """Per-tool planning record (spec §3.5.7 ``tools``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    tier: Tier
    viable: str
    """``ok``, ``empty:<slot>``, ``channel_blocked:<slot>`` or ``budget``."""
    speculated: bool


class Ballot(BaseModel):
    """The conformance-boundary document of one round (spec §3.5.7)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    spec: str = SPEC_VERSION
    catalog_sha256: str
    context_sha256: str
    policy_version: str
    mode: Mode = "turn"
    state: JSONContent
    tools: list[ToolViability] = Field(default_factory=list)
    questions: list[BallotQuestion] = Field(default_factory=list)
    calls: list[list[str]] = Field(default_factory=list)
    """Split plan: qids per Jev call (all calls share the state). Left empty at construction → one call with every
    question."""

    _hidden: frozenset[str] = PrivateAttr(default=frozenset())
    """The profile secrets the planner hid (:meth:`hide`): never dumped, so a document holds none of them."""

    def hide(self, secrets: Iterable[str]) -> Ballot:
        """Hide ``secrets`` (the profile secrets :meth:`jevtools.redact.Redactor.scrub` hides) in this Ballot's
        document, and so in its hash and every stored copy: the decode entries' values, provenance and ``meta`` that
        the questions keep real for decoding (DECISIONS "§3.5.1 / §14 secrets in every outward text"). The wire
        texts are scrubbed when the questions are built (:meth:`BallotQuestion.scrubbed`). Returns ``self``."""
        self._hidden = frozenset(secrets)
        return self

    def hiding(self, base: Ballot) -> Ballot:
        """This Ballot hiding what ``base`` hides (a Ballot derived from it). Returns ``self``."""
        return self.hide(base._hidden)

    def scrubber(self) -> Callable[[Any], Any] | None:
        """The scrub of the profile secrets this Ballot hides (``None`` without any), for questions added to it."""
        hidden = self._hidden
        return (lambda value: scrub_texts(value, hidden)) if hidden else None

    @model_validator(mode="before")
    @classmethod
    def _default_plan(cls, data: Any) -> Any:
        if isinstance(data, Mapping) and not data.get("calls"):
            questions = data.get("questions") or []
            qids = [q.qid if isinstance(q, BallotQuestion) else q["qid"] for q in questions]
            data = {**data, "calls": [qids] if qids else []}
        return data

    @model_validator(mode="after")
    def _check_ids(self) -> Ballot:
        qids = [q.qid for q in self.questions]
        if len(set(qids)) != len(qids):
            duplicates = sorted({q for q in qids if qids.count(q) > 1})
            raise ValueError(f"duplicate question ids: {duplicates}")
        if self.calls:
            planned = [qid for call in self.calls for qid in call]
            if sorted(planned) != sorted(qids):
                raise ValueError("calls must list every question exactly once")
        return self

    @property
    def by_qid(self) -> dict[str, BallotQuestion]:
        """Questions keyed by qid."""
        return {q.qid: q for q in self.questions}

    def question(self, qid: str) -> BallotQuestion:
        """The question ``qid`` (``KeyError`` if absent)."""
        for q in self.questions:
            if q.qid == qid:
                return q
        raise KeyError(qid)

    def questions_for(self, tool: str, path: Iterable[str] | None = None) -> list[BallotQuestion]:
        """Questions of one tool (optionally of one slot path), in ballot order."""
        wanted = tuple(path) if path is not None else None
        return [q for q in self.questions if q.tool == tool and (wanted is None or q.path == wanted)]

    def call_plan(self) -> list[list[str]]:
        """The split plan (a single call unless the planner split the questions)."""
        return [list(call) for call in self.calls]

    def wire_ids(self, id_mode: IdMode = "dotted") -> dict[str, str]:
        """``qid → id sent on the wire`` (identity in dotted mode, ``q0001…`` in opaque mode)."""
        qids = [q.qid for q in self.questions]
        return {qid: qid for qid in qids} if id_mode == "dotted" else opaque_ids(qids)

    def to_requests(
        self, model: str, *, id_mode: IdMode = "dotted", object_instructions: bool = True
    ) -> list[DecisionRequest]:
        """Normative Ballot → JevRequest (spec §3.5.7): one request per planned call, questions in call order.

        ``id_mode`` and ``object_instructions`` come from the probed :class:`~jevtools.validate.Limits`.
        """
        ids = self.wire_ids(id_mode)
        by_qid = self.by_qid
        return [
            DecisionRequest(
                model=model,
                state=self.state,
                questions={ids[qid]: by_qid[qid].to_wire(object_instructions=object_instructions) for qid in call},
            )
            for call in self.call_plan()
        ]

    def request_bytes(self, model: str, *, id_mode: IdMode = "dotted", object_instructions: bool = True) -> list[bytes]:
        """Canonical JSON of every request (what golden fixtures compare)."""
        requests = self.to_requests(model, id_mode=id_mode, object_instructions=object_instructions)
        return [canonical_json(r.to_wire()) for r in requests]

    def _body(self) -> dict[str, Any]:
        return {
            "spec": self.spec,
            "catalog_sha256": self.catalog_sha256,
            "context_sha256": self.context_sha256,
            "policy_version": self.policy_version,
            "mode": self.mode,
            "state": jsonable(self.state),
            "tools": [jsonable(t) for t in self.tools],
            "questions": [scrub_texts(q.to_doc(), self._hidden, doc=True) for q in self.questions],
            "calls": self.call_plan(),
        }

    @property
    def sha256(self) -> str:
        """``ballot_sha256``: digest of the document without its own hash field."""
        return sha256_of(self._body())

    def to_doc(self) -> dict[str, Any]:
        """The Ballot document in normative key order (``ballot_sha256`` second)."""
        body = self._body()
        return {"spec": body.pop("spec"), "ballot_sha256": self.sha256, **body}

    def to_json(self) -> bytes:
        """Canonical JSON of :meth:`to_doc`."""
        return canonical_json(self.to_doc())

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> Ballot:
        """Load a stored Ballot document; a ``ballot_sha256`` that does not match its content is rejected."""
        data = {k: v for k, v in doc.items() if k != "ballot_sha256"}
        data["questions"] = [BallotQuestion.from_doc(q) for q in data.get("questions", [])]
        ballot = cls.model_validate(data)
        stored = doc.get("ballot_sha256")
        if stored is not None and stored != ballot.sha256:
            raise ValueError(f"ballot_sha256 mismatch: stored {stored}, computed {ballot.sha256}")
        return ballot


def flatten_instructions(instructions: JSONContent) -> JSONContent:
    """Text form of object instructions: ``question`` then one ``<Key>: <canonical JSON>`` line per other key."""
    if not isinstance(instructions, dict) or not isinstance(instructions.get("question"), str):
        return instructions
    lines = [instructions["question"]]
    lines += [
        f"{key[:1].upper()}{key[1:]}: {canonical_str(value)}"
        for key, value in instructions.items()
        if key != "question"
    ]
    return "\n".join(lines)


def slot_qid(tool_id: str, qpath: str, *suffix: str | int, seg: int | None = None) -> str:
    """``[s<seg>.]<tool_id>.<qpath>[.<suffix>…]``: ids of slot-level families (``.present``, ``.accept.0``, ``.m1``)."""
    return make_qid(tool_id, qpath, *suffix, seg=seg)


def tool_qid(tool_id: str, family: str, *suffix: str | int, seg: int | None = None) -> str:
    """``<tool_id>.authorized``, ``<tool_id>.joint[.G]``, ``<tool_id>.done_after``."""
    return make_qid(tool_id, family, *suffix, seg=seg)


__all__ = [
    "FAMILY_ORDER",
    "Ballot",
    "BallotOption",
    "BallotQuestion",
    "Family",
    "IdMode",
    "Primitive",
    "SentinelSpec",
    "ToolViability",
    "flatten_instructions",
    "is_valid_qid",
    "slot_qid",
    "tool_qid",
]
