"""Labels from confirm cards, for tuning a policy on an app's own traffic (spec §11.3).

Thresholds and calibration do not transfer between apps (BENCH "Does one calibration fit every bench?"), so they are
tuned on the app's own decisions. A confirm card labels its proposed call for free: the user **accepts** it (the call
was right), **edits** it or **cancels** it (executing it would have been wrong). In ``shadow`` mode every call the
policy would execute is shown as a card too, so the labels cover the execute band as well.

- :class:`FeedbackLog` appends one JSONL row per labelled card. A :class:`~jevtools.router.Router` given
  ``feedback=`` logs the outcome of each confirm card when it is resumed; an app can also log a label itself
  (``log.add(decision, "undone")`` when a user reverts an executed call).
- :meth:`FeedbackLog.report` turns the rows into an :class:`~jevtools.eval.EvalReport`, the input of
  :func:`jevtools.eval.tune`.
- :func:`check_policy` measures a policy on rows it was not tuned on (the newest ones): how many calls it would
  execute, how many of those were wrong, and whether the wrong-execution bound meets each tier's budget.
  ``jevtools tune --feedback LOG`` tunes on the older rows and checks on the newer ones before a policy is switched.
- **Signed rows** (DECISIONS "§11.3 feedback rows are signed by the host"). A log given a ``key`` writes each row with
  the ``principal`` that answered the card (``jevtools serve``: the bearer token's name), the ``trace_id`` of the
  card it served (the id its answer carried in ``x_jev``) and ``sig``, an HMAC-SHA256
  of the row's canonical document under the key (:func:`sign_row`). ``jevtools tune --feedback LOG --key-env VAR``
  certifies only from rows signed by that key (:func:`unsigned_rows`); a row a client or anyone without the key wrote
  or edited fails. Without a key a row is written as before (no ``principal``, ``trace_id`` or ``sig``).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict

from jevtools.canonical import canonical_json
from jevtools.confidence import Composition, prior_of
from jevtools.errors import ConfigError, UsageError
from jevtools.policy import Policy, Tier
from jevtools.policy import _clears as clears

if TYPE_CHECKING:  # jevtools.eval imports the router, which imports this module: eval is imported lazily
    from jevtools.decision import Decision
    from jevtools.eval.report import EvalRecord, EvalReport

Label = Literal["accepted", "edited", "cancelled", "undone"]
"""``accepted``: the proposed call was right. ``edited`` / ``cancelled``: the user changed or refused it before it
ran. ``undone``: the user reverted a call that had run. Only ``accepted`` counts as right."""
LABELS: tuple[str, ...] = ("accepted", "edited", "cancelled", "undone")

__all__ = [
    "LABELS",
    "SIGNATURE_PREFIX",
    "FeedbackLog",
    "FeedbackRecord",
    "Label",
    "TierCheck",
    "check_policy",
    "label_of",
    "replayed_rows",
    "sign_row",
    "split",
    "unsigned_rows",
]
SIGNATURE_PREFIX = "hmac-sha256:"
"""The scheme of a row signature (:func:`sign_row`)."""
UNSIGNED_EXCLUDED = frozenset({"principal", "trace_id", "sig"})
"""The fields only a log with a key writes."""


class FeedbackRecord(BaseModel):
    """One labelled decision: its call, confidence parts and the user's verdict."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_id: str
    at: datetime
    label: Label
    tool: str
    arguments: dict[str, Any]
    outcome: str
    rule: str
    tier: str
    composition: str
    C: float
    W: float
    PI: float
    L: float
    J: float | None = None
    shadow: bool = False
    """The card was shown only because the policy runs in shadow mode (the call would have executed)."""
    principal: str | None = None
    """Who answered the card (``jevtools serve``: the bearer token's name; ``None`` without tokens). Written, and
    covered by ``sig``, only by a log with a key."""
    trace_id: str | None = None
    """The trace id of the card (``Decision.trace_id``, which ``x_jev`` carries): binds the row to the decision the
    host served and recorded. Written, and covered by ``sig``, only by a log with a key."""
    sig: str | None = None
    """``hmac-sha256:<hex>`` over the row without ``sig`` (:func:`sign_row`); ``None`` for a row of a log without a
    key."""

    @property
    def right(self) -> bool:
        return self.label == "accepted"

    @classmethod
    def of(cls, decision: Decision, label: Label, *, at: datetime | None = None) -> FeedbackRecord | None:
        """The record of a decision with a call and a confidence record (``None`` otherwise: nothing to label)."""
        if label not in LABELS:
            raise UsageError(f"unknown feedback label {label!r}; expected one of {LABELS}")
        conf, call = decision.confidence, decision.call
        if conf is None or call is None:
            return None
        outcome = getattr(decision.trace, "outcome", None)
        caps = outcome.get("caps", []) if isinstance(outcome, Mapping) else []
        # the record view's arguments: a decision rebuilt from a dump takes them from its trace, else keeps none
        # (DECISIONS "§3.10 / §14 a decision without its record view")
        arguments = decision._record_arguments() or {}
        return cls(
            decision_id=decision.decision_id, at=at or datetime.now(timezone.utc), label=label, tool=call.name,
            arguments=arguments, outcome=str(decision.outcome), rule=decision.rule, tier=conf.tier,
            composition=conf.composition, C=conf.call, W=conf.W, PI=conf.PI, L=conf.L, J=conf.J,
            shadow="shadow" in caps,
        )  # fmt: skip

    def to_eval_record(self) -> EvalRecord:
        """The row as :func:`jevtools.eval.tune` reads it: right = ``call_match``, wrong if executed otherwise."""
        from jevtools.eval.report import EvalRecord

        return EvalRecord(
            case_id=self.decision_id, outcome=self.outcome, rule=self.rule,
            outcomes_ok=["execute", "confirm"] if self.right else ["clarify"], gold_tool=self.tool if self.right
            else None, tool=self.tool, arguments=self.arguments, tier=self.tier, composition=self.composition,
            C=self.C, W=self.W, PI=self.PI, L=self.L, J=self.J, call_match=self.right, correct=self.right,
            wrong_if_executed=not self.right,
        )  # fmt: skip


def label_of(action: str | None) -> Label:
    """The label of a confirm card's resume: ``confirm`` → accepted, ``cancel`` → cancelled, anything else (a
    changed value, another tool, a free-text reply) → edited."""
    if action == "confirm":
        return "accepted"
    if action == "cancel":
        return "cancelled"
    return "edited"


def _key_bytes(key: bytes | str) -> bytes:
    raw = key.encode("utf-8") if isinstance(key, str) else bytes(key)
    if not raw:
        raise ConfigError("a feedback key must not be empty")
    return raw


def sign_row(record: FeedbackRecord, key: bytes | str) -> str:
    """The signature of ``record`` under ``key``: ``hmac-sha256:`` and the hex HMAC-SHA256 of the canonical JSON of
    the row without ``sig`` (every other field, ``principal`` and ``trace_id`` included, even when ``None``)."""
    doc = record.model_dump(mode="json", exclude={"sig"})
    return SIGNATURE_PREFIX + hmac.new(_key_bytes(key), canonical_json(doc), hashlib.sha256).hexdigest()


def unsigned_rows(records: Iterable[FeedbackRecord], key: bytes | str) -> list[FeedbackRecord]:
    """The rows not signed by ``key``: no ``sig``, another key's, or a row changed since it was signed (compared in
    constant time)."""
    raw = _key_bytes(key)
    return [r for r in records if r.sig is None or not hmac.compare_digest(r.sig.encode(), sign_row(r, raw).encode())]


def replayed_rows(records: Iterable[FeedbackRecord]) -> list[FeedbackRecord]:
    """The signed rows that repeat an earlier row's signature: copies of a genuine row, which whoever can write the
    log can append without the key (each row is signed on its own). Unsigned rows are :func:`unsigned_rows`'
    business."""
    seen: set[str] = set()
    repeats: list[FeedbackRecord] = []
    for record in records:
        if record.sig is None:
            continue
        if record.sig in seen:
            repeats.append(record)
        seen.add(record.sig)
    return repeats


class FeedbackLog:
    """An append-only JSONL file of :class:`FeedbackRecord` rows (thread-safe within a process). With ``key`` (the
    host's feedback key: 32 random bytes kept as a secret, its own, never a trace or id key) every row carries its
    ``principal``, the card's ``trace_id`` and a signature (:func:`sign_row`)."""

    def __init__(self, path: str | os.PathLike[str], *, keep_arguments: bool = False,
                 key: bytes | str | None = None) -> None:  # fmt: skip
        self.path = Path(path)
        self.keep_arguments = keep_arguments
        """Store each call's arguments (personal data in most apps; tuning does not need them), its secrets replaced by
        the marker (:attr:`~jevtools.decision.ToolCall.redacted_arguments`)."""
        self.key = _key_bytes(key) if key is not None else None
        self._lock = threading.Lock()

    def add(self, decision: Decision, label: Label, *, at: datetime | None = None,
            principal: str | None = None) -> FeedbackRecord | None:  # fmt: skip
        """Append the label of ``decision`` (ignored, returning ``None``, when it has no call to label). With a key
        the row records ``principal`` and the card's ``trace_id`` and is signed; without one neither is written."""
        record = FeedbackRecord.of(decision, label, at=at)
        if record is None:
            return None
        if not self.keep_arguments:
            record = record.model_copy(update={"arguments": {}})
        if self.key is not None:
            record = record.model_copy(update={"principal": principal, "trace_id": decision.trace_id})
            record = record.model_copy(update={"sig": sign_row(record, self.key)})
            line = record.model_dump_json() + "\n"
        else:
            line = record.model_dump_json(exclude=set(UNSIGNED_EXCLUDED)) + "\n"  # the row as before signing existed
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return record

    def records(self) -> list[FeedbackRecord]:
        """Every row, oldest first."""
        if not self.path.exists():
            return []
        rows = [FeedbackRecord.model_validate(json.loads(line))
                for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]  # fmt: skip
        return sorted(rows, key=lambda r: r.at)

    def report(self, records: Iterable[FeedbackRecord] | None = None) -> EvalReport:
        """The rows (default: all) as an :class:`EvalReport` for :func:`jevtools.eval.tune`. Its ``meta`` says whether
        the log's key signed every row, unchanged and once (``authenticated``; always ``False`` for a log without a
        key): :func:`~jevtools.eval.tune` certifies the critical tier from a feedback report only then, unless the
        caller passes ``certify=True`` for a log it audited (DECISIONS "§11.3 feedback rows are signed by the
        host")."""
        from jevtools.eval.report import EvalReport

        rows = list(self.records() if records is None else records)
        authenticated = self.key is not None and not unsigned_rows(rows, self.key) and not replayed_rows(rows)
        meta = {"source": "feedback", "log": str(self.path), "rows": len(rows), "authenticated": authenticated}
        return EvalReport(meta=meta, records=[r.to_eval_record() for r in rows])


def split(records: Sequence[FeedbackRecord], check: float = 0.2) -> tuple[list[FeedbackRecord], list[FeedbackRecord]]:
    """``(fit, check)``: the oldest rows to tune on and the newest ``check`` share to test the tuned policy on."""
    rows = sorted(records, key=lambda r: r.at)
    cut = len(rows) - max(1, round(len(rows) * check)) if rows else 0
    return rows[:cut], rows[cut:]


@dataclass(frozen=True)
class TierCheck:
    """A policy measured on labelled rows of one tier."""

    tier: str
    n: int
    executed: int
    wrong: int
    upper: float | None
    """One-sided 95% Clopper–Pearson upper bound of the wrong-execution rate among the executed rows."""
    alpha: float
    threshold: float | None

    @property
    def automation(self) -> float:
        return self.executed / self.n if self.n else 0.0

    @property
    def ok(self) -> bool:
        """Whether the wrong-execution bound meets the tier's budget (true when nothing would execute)."""
        return self.upper is None or self.upper <= self.alpha

    @property
    def status(self) -> Literal["ok", "unproven", "over"]:
        """``ok``: the bound meets the budget; ``unproven``: the observed rate does, but too few rows to show it;
        ``over``: the observed rate exceeds the budget."""
        if self.ok:
            return "ok"
        return "unproven" if self.wrong / self.executed <= self.alpha else "over"


def check_policy(records: Sequence[FeedbackRecord], policy: Policy,
                 alphas: Mapping[str, float] | None = None) -> dict[str, TierCheck]:  # fmt: skip
    """Per tier: which rows ``policy`` would execute (its composition, execute threshold and hysteresis, re-applied to
    each row's W/Π/L/J, as the runtime policy tests them) and how many of those the user did not accept."""
    from jevtools.eval.stats import clopper_pearson_upper
    from jevtools.eval.tuning import DEFAULT_ALPHAS

    budget = {**DEFAULT_ALPHAS, **dict(alphas or {})}
    out: dict[str, TierCheck] = {}
    for tier in Tier:
        rows = [r for r in records if r.tier == tier.value]
        if not rows:
            continue
        settings = getattr(policy.tiers, tier.value)
        threshold = settings.execute if isinstance(settings.execute, (int, float)) else None
        scores = [prior_of(Composition(W=r.W, PI=r.PI, L=r.L, J=r.J), settings.composition) for r in rows]
        executed = [r for r, score in zip(rows, scores, strict=True)
                    if threshold is not None and clears(score, threshold, policy.hysteresis)]  # fmt: skip
        wrong = sum(not r.right for r in executed)
        upper = clopper_pearson_upper(wrong, len(executed), 0.95) if executed else None
        out[tier.value] = TierCheck(tier=tier.value, n=len(rows), executed=len(executed), wrong=wrong, upper=upper,
                                    alpha=budget[tier.value], threshold=threshold)  # fmt: skip
    return out
