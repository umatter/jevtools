"""The ``ref`` resolver (spec §4.2.7, §4.2.8, §4.6): entity references into registered sources.

**Pool.** Each source's candidates for the round (registries: the anchored shortlist, cut to K = ``x-jev.k`` or
``policy.pools.ref_k``, or the whole registry when it has ≤ 12 rows; file indexes: the BM25 top K; providers:
whatever they return), plus literal format matches the user typed (an email address not in the contacts) and,
for anaphoric requests, recent entity-store values of the slot's type (``history`` channel, origin trust).
The value is the source key, verbatim; the label the source's WYSIWYG label.

**Questions.** The slot Choice; a ``present`` Noul in tiers ``policy.probes.present`` (external, critical); a ``rev``
Choice (real options in reverse canonical order) in tiers ``policy.probes.reverse`` (critical) when ≥ 2 real
candidates exist. ``x-jev.probe`` forces either probe on or off.

**Decode.** ``D_final = min(D_fwd, D_rev)`` (per value), flag ``order_sensitive`` when the two argmaxes differ;
flag ``presence_conflict`` when ``present < 0.5`` while v* is real with D ≥ 0.5, or ``present ≥ 0.5`` while v* is
``⊥missing``. ``SlotResult.probes`` records ``present`` and ``rev``.

**Superlative refs** (a ``latest/oldest/largest…`` cue and an orderable attribute): one ``member`` Noul per
retrieved item (≤ 40, retrieval on the request without the cue); code picks the extreme of ``M = {q > 0.5}`` and
the factor is ``q_chosen · ∏_{j beyond chosen} (1 − q_j)`` (§4.2.8). Jev never sorts.

**Widen** (:class:`~jevtools.kinds.base.Widenable`): bucket Choices beyond K plus a hierarchy group Choice, then a
Choice over the items of the top groups (:mod:`jevtools.kinds.widen`).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from jevtools import templates
from jevtools.ballot import BallotOption, BallotQuestion, slot_qid
from jevtools.candidates import (
    NONE_OF_THESE,
    NOT_STATED,
    Bottom,
    Candidate,
    Pool,
    anchor_rank,
    reverse_order,
    value_key,
)  # fmt: skip
from jevtools.extract.base import Mention, Mentions
from jevtools.extract.coref import coref_candidates
from jevtools.extract.locales import all_locales
from jevtools.extract.tokens import fold, split_identifier
from jevtools.kinds.base import (
    ALTERNATIVE_MIN_P,
    Alternative,
    ResolveContext,
    SlotResult,
    ValueEntry,
    decode_choice,
    register_resolver,
    resolve_default,
    unasked_result,
)
from jevtools.kinds.common import ChoiceResolver, finalize_pool, mention_candidate, pool_mentions
from jevtools.kinds.normalize import NormalizationError, normalize_email_value, normalize_path
from jevtools.kinds.widen import (
    BUCKET,
    HIERARCHY,
    bucket_stage,
    decode_buckets,
    hierarchy_stage,
    is_bucket_stage,
)
from jevtools.policy import SAME_NAME_FLAG
from jevtools.sources.base import SourceQuery
from jevtools.sources.files import FileIndex
from jevtools.sources.registry import Registry
from jevtools.sources.retrieval import field_terms, plural_stem
from jevtools.spec.models import SlotSpec, ToolSpec
from jevtools.wire import Answer, ChoiceAnswer, NoulAnswer

ORDER_DEFAULTS: dict[str, tuple[str, str]] = {
    "latest": ("date", "max"),
    "oldest": ("date", "min"),
    "largest": ("size", "max"),
    "smallest": ("size", "min"),
    "cheapest": ("price", "min"),
}
"""Canonical superlative cue → (default order attribute, direction)."""
FORMAT_MENTIONS: dict[str, str] = {"email": "email", "uri": "url", "uuid": "uuid", "ipv4": "ipv4"}
PATH_TAGS = frozenset({"path", "file"})


def slot_sources(slot: SlotSpec, rc: ResolveContext) -> list[Any]:
    """The registered sources named by the slot (missing ones are skipped)."""
    return [rc.ctx.sources[name] for name in slot.source_names if name in rc.ctx.sources]


def is_path_slot(slot: SlotSpec) -> bool:
    return bool(PATH_TAGS & set(slot.tags))


def superlative(slot: SlotSpec, mentions: Mentions, sources: Sequence[Any]) -> tuple[Mention, str, str] | None:
    """``(cue mention, order attribute, direction)`` when the request has a superlative cue and the slot's sources
    expose the attribute (``x-jev.order_by`` maps cue → attribute)."""
    for cue in mentions.cues("superlative"):
        if not cue.in_request:
            continue
        canonical = str(cue.attrs.get("canonical"))
        attr, direction = ORDER_DEFAULTS.get(canonical, ("date", "max"))
        attr = slot.order_by.get(cue.text.lower(), slot.order_by.get(canonical, attr))
        if any(_has_attr(source, attr) for source in sources):
            return cue, attr, direction
    return None


def _has_attr(source: Any, attr: str) -> bool:
    names = getattr(source, "attribute_names", None)
    return callable(names) and attr in names()


def superlative_text(mentions: Mentions, cue: Mention) -> str:
    """Retrieval text: the noun phrase containing the cue (else the request), without the cue words."""
    phrases = [m for m in mentions.of("noun_phrase", source_ref="request") if m.span[0] <= cue.span[0] < m.span[1]]
    phrases.sort(key=lambda m: (not m.attrs.get("main"), m.attrs.get("variant") != "full"))
    text, offset = (phrases[0].text, phrases[0].span[0]) if phrases else (mentions.request, 0)
    start, end = cue.span[0] - offset, cue.span[1] - offset
    return " ".join((text[:start] + text[end:]).split())


class RefResolver(ChoiceResolver):
    """Resolver for ``kind: ref`` (with superlative refs and widen rounds)."""

    kind = "ref"
    normalizer = "ref@1"

    # -- candidates ----------------------------------------------------------------------------------------------

    def query(self, slot: SlotSpec, rc: ResolveContext, **changes: Any) -> SourceQuery:
        k = slot.k or rc.policy.pools.ref_k
        fields: dict[str, Any] = {
            "slot": slot,
            "mentions": rc.get_mentions(),
            "request": rc.ctx.request,
            "k": k,
            "context": rc.ctx,
        }
        fields.update(changes)
        return SourceQuery(**fields)

    def candidates(self, tool: ToolSpec, slot: SlotSpec, rc: ResolveContext) -> list[Candidate]:
        q = self.query(slot, rc)
        out: list[Candidate] = []
        for source in slot_sources(slot, rc):
            out += source.candidates(q)
        out += self.literal(slot, rc)
        out += coref_candidates(rc.get_mentions(), rc.ctx.entities, (*slot.tags, *self._provided(slot, rc)))
        return out

    def _provided(self, slot: SlotSpec, rc: ResolveContext) -> list[str]:
        return [tag for source in slot_sources(slot, rc) for tag in getattr(source, "provides", ())]

    def literal(self, slot: SlotSpec, rc: ResolveContext) -> list[Candidate]:
        """Values of the slot's format typed literally (``anna@example.com``), from any pool channel."""
        kind = FORMAT_MENTIONS.get(slot.format or "")
        if kind is None:
            return []
        out: list[Candidate] = []
        for m in pool_mentions(rc, kind):
            value = normalize_email_value(m.value) if kind == "email" else m.value
            out.append(mention_candidate(m, value, display=value))
        return out

    def pool(self, tool: ToolSpec, slot: SlotSpec, rc: ResolveContext) -> Pool:
        sources = slot_sources(slot, rc)
        mentions = rc.get_mentions()
        found = superlative(slot, mentions, sources)
        if found is not None:
            return self._superlative_pool(tool, slot, rc, sources, *found)
        missing = [n for n in slot.source_names if n not in rc.ctx.sources]
        notes = [f"source {n!r} is not registered" for n in missing]
        candidates = [c for c in self.candidates(tool, slot, rc) if self._path_ok(slot, c)]
        return finalize_pool(
            tool,
            slot,
            rc,
            candidates,
            self.kind,
            is_path=is_path_slot(slot),
            notes=notes,
            meta={"mode": "choice", "k": slot.k or rc.policy.pools.ref_k},
        )

    def _path_ok(self, slot: SlotSpec, candidate: Candidate) -> bool:
        if not is_path_slot(slot) or not isinstance(candidate.value, str):
            return True
        try:
            normalize_path(candidate.value, known="source" in candidate.prov)
        except NormalizationError:
            return False
        return True

    # -- questions -----------------------------------------------------------------------------------------------

    def questions(self, tool: ToolSpec, slot: SlotSpec, pool: Pool, rc: ResolveContext) -> list[BallotQuestion]:
        mode = pool.meta.get("mode", "choice")
        if mode == "superlative":
            return self._member_questions(tool, slot, pool, rc)
        base = super().questions(tool, slot, pool, rc)
        if not base or base[0].family != "slot":
            return base
        out = list(base)
        if self._probe(slot.probe_present, tool, rc.policy.probes.present):
            out.append(self.present_question(tool, slot))
        real = len(pool.candidates)
        if real >= 2 and self._probe(slot.probe_reverse, tool, rc.policy.probes.reverse):
            out.append(self.rev_question(tool, base[0]))
        if slot.stakes == "identity" and len(slot.path) == 1 and tool.tier in rc.policy.probes.verify:
            typed_ok = rc.policy.probes.verify_typed_keys
            anchored = [o for o in self.best_anchored(base[0], pool, rc.policy.pools.verify_k)
                        if typed_ok or not self.typed_key(o)]  # fmt: skip
            criteria = rc.policy.probes.verify_criteria
            out += [self.verify_question(tool, slot, option, i, criteria) for i, option in enumerate(anchored)]
        if slot.stakes == "identity" and len(slot.path) == 1 and real >= 2 and tool.tier in rc.policy.probes.unique:
            out.append(self.unique_question(tool, slot, base[0], pool, rc.policy.pools.unique_k))
        return out

    def unique_question(
        self, tool: ToolSpec, slot: SlotSpec, question: BallotQuestion, pool: Pool, k: int
    ) -> BallotQuestion:
        """``T.P.unique``: does the request single out one of the slot's options? Lists up to ``k`` options, the
        best-anchored first (§3.8.3; experimental, ``probes.unique``)."""
        first = self.best_anchored(question, pool, k)
        keys = {value_key(o.value) for o in first}
        shown = (first + [o for o in question.options if value_key(o.value) not in keys])[:k]
        lines = "\n".join(f"{o.label}: {o.text}" if isinstance(o.text, str) and o.text else o.label for o in shown)
        return BallotQuestion(
            qid=slot_qid(tool.id, slot.qpath, "unique"),
            family="unique",
            tool=tool.name,
            path=slot.path,
            kind=slot.kind,
            stakes=slot.stakes,
            primitive="noul",
            instructions=templates.unique_instructions(tool.intent, slot.noun, lines),
            criteria=dict(templates.UNIQUE_CRITERIA),
        )

    @staticmethod
    def best_anchored(question: BallotQuestion, pool: Pool, k: int) -> list[BallotOption]:
        """The options of the pool's ``k`` best-anchored candidates (highest match score, pool order on ties): the
        records Jev most likely elects, collisions and a registry shared by two slots included. Their ``verify``
        Nouls ride in the first round, so a call on one of them needs no follow-up round (§3.8.3)."""
        anchored = [(i, c) for i, c in enumerate(pool.candidates) if "anchor" in c.prov]
        order = sorted(anchored, key=lambda t: (tuple(-x for x in anchor_rank(t[1].prov)), t[0]))
        by_value = {value_key(o.value): o for o in question.options}
        ranked = [by_value.get(value_key(c.value)) for _, c in order]
        return [o for o in ranked if o is not None][:k]

    @staticmethod
    def _probe(forced: bool | None, tool: ToolSpec, tiers: Sequence[Any]) -> bool:
        return forced if forced is not None else tool.tier in tiers

    @staticmethod
    def present_question(tool: ToolSpec, slot: SlotSpec) -> BallotQuestion:
        """``T.P.present``: does the user say or clearly imply the value?"""
        return BallotQuestion(
            qid=slot_qid(tool.id, slot.qpath, "present"),
            family="present",
            tool=tool.name,
            path=slot.path,
            kind=slot.kind,
            stakes=slot.stakes,
            primitive="noul",
            instructions=templates.present_instructions(tool.intent, slot.noun),
            criteria=dict(templates.PRESENT_CRITERIA),
        )

    @staticmethod
    def verify_question(
        tool: ToolSpec, slot: SlotSpec, option: BallotOption, index: int, criteria: str = "name_words"
    ) -> BallotQuestion:
        """``T.P.verify.N``: is this record the one the request refers to? Asked in the first round on the best-anchored
        records, and in a follow-up round when a call about to be shown elects another one (§3.8.3). The candidate is
        the option's label and match note, so a record anchored only by a shared word ("the budget review" → "ACME
        quarterly review") reads as the look-alike it is. ``criteria``: ``probes.verify_criteria``."""
        text = option.text if isinstance(option.text, str) else ""
        candidate = f"{option.label}. {text}".strip() if text else option.label
        return BallotQuestion(
            qid=slot_qid(tool.id, slot.qpath, "verify", index),
            family="verify",
            tool=tool.name,
            path=slot.path,
            kind=slot.kind,
            stakes=slot.stakes,
            primitive="noul",
            instructions=templates.verify_instructions(tool.intent, slot.noun, candidate),
            criteria=dict(templates.VERIFY_CRITERIA_BY_NAME[criteria]),
            meta={"candidate": {"label": option.label, "value": option.value}},
        )

    def verify(
        self, tool: ToolSpec, slot: SlotSpec, option: BallotOption, index: int, criteria: str = "name_words"
    ) -> BallotQuestion | None:
        # the follow-up round keeps skipping typed keys: they are verified in the first round (verify_typed_keys)
        """The :class:`~jevtools.kinds.base.Verifiable` hook: the follow-up ``verify`` Noul (``None``: typed key)."""
        return None if self.typed_key(option) else self.verify_question(tool, slot, option, index, criteria)

    @staticmethod
    def typed_key(option: BallotOption) -> bool:
        """Whether the user typed the record's key (``INC-1052``, ``ticket 1100``): an identifier anchor, which
        cannot name a look-alike, so it needs no ``verify``."""
        return anchor_rank(option.prov)[0]

    @staticmethod
    def rev_question(tool: ToolSpec, forward: BallotQuestion) -> BallotQuestion:
        """``T.P.rev``: the slot Choice with real options in reverse canonical order."""
        options: list[BallotOption] = reverse_order(forward.options)
        return forward.model_copy(update={"qid": forward.qid + ".rev", "family": "rev", "options": options})

    # -- decode --------------------------------------------------------------------------------------------------

    def decode(
        self, tool: ToolSpec, slot: SlotSpec, pool: Pool, answers: Mapping[str, Answer], rc: ResolveContext
    ) -> SlotResult:
        mode = pool.meta.get("mode", "choice")
        if mode == "superlative":
            return self._decode_members(tool, slot, pool, answers, rc)
        if is_bucket_stage(rc.slot_questions(tool, slot)):
            return decode_buckets(tool, slot, answers, rc, self.normalizer)
        questions = {q.family: q for q in rc.slot_questions(tool, slot)}
        decider = rc.policy.probes.slot_decider
        if decider != "choice":
            verifies = [q for q in rc.slot_questions(tool, slot) if q.family == "verify"]
            answers = self._decide_slot(decider, questions, verifies, answers)
        elif rc.policy.probes.present_sets_not_stated:
            answers = self._present_sets_not_stated(questions, answers)
        result = super().decode(tool, slot, pool, answers, rc)
        flags = list(result.flags)
        probes: dict[str, float] = {}
        rev_q = questions.get("rev")
        if rev_q is not None and rev_q.qid in answers:
            attrs = {c.label: c.attrs for c in pool.candidates}
            rev = decode_choice(slot, rev_q, answers[rev_q.qid], out_of_pool=rc.policy.shapes.out_of_pool, attrs=attrs)
            probes["rev"] = rev.dist.get(value_key(result.value), 0.0)
            if value_key(rev.value) != value_key(result.value):
                flags.append("order_sensitive")
            result = self._min_merge(result, rev, rc)
        present_q = questions.get("present")
        answer = answers.get(present_q.qid) if present_q is not None else None
        if isinstance(answer, NoulAnswer):
            probes["present"] = answer.noul
            real = not result.is_bottom
            if (answer.noul < 0.5 and real and result.p >= 0.5) or (
                answer.noul >= 0.5 and result.value is Bottom.MISSING
            ):
                flags.append("presence_conflict")
        if (tool.tier in rc.policy.shapes.same_name and slot.stakes == "identity" and rc.mode in _SAME_NAME_MODES
                and not result.is_bottom and same_name(result.value, pool, rc.ctx.request, rc.sources)):  # fmt: skip
            flags.append(SAME_NAME_FLAG)
        return result.with_(flags=tuple(dict.fromkeys(flags)), probes={**result.probes, **probes})

    @classmethod
    def _decide_slot(
        cls, decider: str, questions: Mapping[Any, BallotQuestion], verifies: Sequence[BallotQuestion],
        answers: Mapping[str, Answer],
    ) -> Mapping[str, Answer]:  # fmt: skip
        """``probes.slot_decider``: replace the slot (and ``rev``) Choice by the tree's distribution, or a hybrid of
        the two (see the policy field). Unchanged when the tree does not apply."""
        slot_q = questions.get("slot")
        choice = answers.get(slot_q.qid) if slot_q is not None else None
        tree = cls._tree_answer(questions, verifies, answers)
        if tree is None or slot_q is None or not isinstance(choice, ChoiceAnswer):
            return answers
        singled = cls._singled_out(slot_q, verifies, answers)
        decided = tree if decider == "tree" else cls._hybrid(choice, tree, safe=decider == "hybrid_safe",
                                                             singled=singled)  # fmt: skip
        out = dict(answers)
        out[slot_q.qid] = decided
        rev_q = questions.get("rev")
        if rev_q is not None and isinstance(answers.get(rev_q.qid), ChoiceAnswer):
            out[rev_q.qid] = decided
        return out

    @staticmethod
    def _singled_out(
        slot_q: BallotQuestion, verifies: Sequence[BallotQuestion], answers: Mapping[str, Answer]
    ) -> str | None:
        """The label of the one record the verify Nouls single out (P > 0.5 while every other is below 0.5), else
        ``None``: uninformative answers (all 0.5, or yes to several records) leave the Choice in charge."""
        label_of = {value_key(o.value): o.label for o in slot_q.options}
        yes = {label_of.get(value_key(((q.meta or {}).get("candidate") or {}).get("value"))): a.noul
               for q in verifies if isinstance(a := answers.get(q.qid), NoulAnswer)}  # fmt: skip
        strong = [label for label, p in yes.items() if label is not None and p > 0.5]
        weak_rest = all(p < 0.5 for label, p in yes.items() if label not in strong)
        return strong[0] if len(strong) == 1 and weak_rest else None

    @staticmethod
    def _hybrid(choice: ChoiceAnswer, tree: ChoiceAnswer, *, safe: bool, singled: str | None = None) -> ChoiceAnswer:
        """Agreeing top labels: the answer more confident in it. Disagreeing: the tree when the verify Nouls single
        out one record and it is the tree's top (they found one the Choice missed), else the Choice; or (``safe``)
        the elementwise minimum of the two, which leaves no label strong and so routes to a menu."""
        c, t = choice.probabilities, tree.probabilities
        top_c, top_t = max(c, key=lambda k: c[k]), max(t, key=lambda k: t[k])
        if top_c == top_t:
            return choice if c[top_c] >= t[top_t] else tree
        if not safe:
            return tree if singled is not None and top_t == singled else choice
        probabilities = {label: min(float(c.get(label, 0.0)), float(t.get(label, 0.0))) for label in set(c) | set(t)}
        best = max(probabilities, key=lambda k: probabilities[k])
        return choice.model_copy(update={"probabilities": probabilities, "choice": best,
                                         "confidence": probabilities[best]})  # fmt: skip

    @staticmethod
    def _tree_answer(
        questions: Mapping[Any, BallotQuestion], verifies: Sequence[BallotQuestion], answers: Mapping[str, Answer]
    ) -> ChoiceAnswer | None:
        """The question tree's distribution over the verified records, NONE_OF_THESE and NOT_STATED, as a Choice answer.
        ``None`` when no verify Noul was answered, or when the Choice puts at least half its mass on a record no verify
        Noul asked about (the router's follow-up round then verifies that record, and the next decode includes it)."""
        slot_q = questions.get("slot")
        choice = answers.get(slot_q.qid) if slot_q is not None else None
        if not isinstance(choice, ChoiceAnswer) or slot_q is None:
            return None
        label_of = {value_key(o.value): o.label for o in slot_q.options}
        verified: dict[str, float] = {}
        for q in verifies:
            answer = answers.get(q.qid)
            label = label_of.get(value_key(((q.meta or {}).get("candidate") or {}).get("value")))
            if isinstance(answer, NoulAnswer) and label is not None:
                verified[label] = max(verified.get(label, 0.0), answer.noul)
        if not verified:
            return None
        top = max((lb for lb in choice.probabilities if lb in {o.label for o in slot_q.options}),
                  key=lambda lb: choice.probabilities[lb], default=None)  # fmt: skip
        if top is not None and top not in verified and choice.probabilities[top] >= 0.5:
            return None
        present_q = questions.get("present")
        present = answers.get(present_q.qid) if present_q is not None else None
        # Without a present Noul: 1 − the Choice's NOT_STATED, or the strongest verify answer when higher (a record
        # Jev says the request clearly refers to is a record the user identified, e.g. a typed "INC-1043").
        p_present = present.noul if isinstance(present, NoulAnswer) else max(
            1.0 - float(choice.probabilities.get(NOT_STATED, 0.0)), max(verified.values()))  # fmt: skip
        weights: dict[str, float] = {}
        for label, v in verified.items():
            others = [1.0 - u for other, u in verified.items() if other != label]
            weights[label] = v * math.prod(others)
        w_none = math.prod(1.0 - v for v in verified.values())
        total = sum(weights.values()) + w_none
        if total <= 0.0:
            return None
        probabilities = {label: 0.0 for label in choice.probabilities}
        probabilities.update({label: p_present * w / total for label, w in weights.items()})
        if NONE_OF_THESE in slot_q.sentinels:
            probabilities[NONE_OF_THESE] = p_present * w_none / total
        if NOT_STATED in slot_q.sentinels:
            probabilities[NOT_STATED] = 1.0 - p_present
        best = max(probabilities, key=lambda label: probabilities[label])
        return choice.model_copy(update={"probabilities": probabilities, "choice": best,
                                         "confidence": probabilities[best]})  # fmt: skip

    @staticmethod
    def _present_sets_not_stated(
        questions: Mapping[Any, BallotQuestion], answers: Mapping[str, Answer]
    ) -> Mapping[str, Answer]:
        """``probes.present_sets_not_stated``: in the slot (and ``rev``) Choice, ``NOT_STATED`` gets 1 − P(present) and
        every other label is scaled by P(present) / (1 − P(NOT_STATED)), so ``NONE_OF_THESE`` keeps its share of the
        stated mass. Unchanged when ``present`` was not answered or the Choice left under 5% outside ``NOT_STATED``."""
        present_q = questions.get("present")
        present = answers.get(present_q.qid) if present_q is not None else None
        if not isinstance(present, NoulAnswer):
            return answers
        out = dict(answers)
        for family in ("slot", "rev"):
            question = questions.get(family)
            answer = answers.get(question.qid) if question is not None else None
            if not isinstance(answer, ChoiceAnswer) or NOT_STATED not in question.sentinels:  # type: ignore[union-attr]
                continue
            stated = 1.0 - float(answer.probabilities.get(NOT_STATED, 0.0))
            if stated < 0.05:
                continue
            scale = present.noul / stated
            probabilities = {label: (1.0 - present.noul if label == NOT_STATED else float(p) * scale)
                             for label, p in answer.probabilities.items()}  # fmt: skip
            probabilities.setdefault(NOT_STATED, 1.0 - present.noul)
            top = max(probabilities, key=lambda label: probabilities[label])
            out[question.qid] = answer.model_copy(  # type: ignore[union-attr]
                update={"probabilities": probabilities, "choice": top, "confidence": probabilities[top]}
            )
        return out

    def _min_merge(self, fwd: SlotResult, rev: SlotResult, rc: ResolveContext) -> SlotResult:
        """``D(v) = min(D_fwd(v), D_rev(v))`` for every value; v* stays the forward argmax (§3.6 ``rev``)."""
        dist = {k: min(p, rev.dist.get(k, 0.0)) for k, p in fwd.dist.items()}
        best = value_key(fwd.value)
        merged = (
            Alternative(display=a.display, p=dist.get(value_key(a.value), 0.0), value=a.value, label=a.label)
            for a in fwd.alternatives
        )
        alternatives = tuple(sorted((a for a in merged if a.p >= ALTERNATIVE_MIN_P), key=lambda a: -a.p))
        factor = None if fwd.factor is None else dist.get(best, 0.0)
        return fwd.with_(dist=dist, factor=factor, alternatives=alternatives, qids=fwd.qids + rev.qids)

    # -- superlative ---------------------------------------------------------------------------------------------

    def _superlative_pool(
        self,
        tool: ToolSpec,
        slot: SlotSpec,
        rc: ResolveContext,
        sources: Sequence[Any],
        cue: Mention,
        attr: str,
        direction: str,
    ) -> Pool:
        mentions = rc.get_mentions()
        text = superlative_text(mentions, cue)
        q = self.query(slot, rc, text=text, k=rc.policy.pools.members_max)
        candidates = [c for source in sources for c in source.candidates(q)]
        pool = finalize_pool(
            tool,
            slot,
            rc,
            candidates,
            self.kind,
            is_path=is_path_slot(slot),
            order=False,
            limit=rc.policy.pools.members_max,
        )
        meta = {
            "mode": "superlative",
            "cue": cue.text,
            "canonical": cue.attrs.get("canonical"),
            "attr": attr,
            "direction": direction,
            "query": text,
        }
        return pool.model_copy(update={"meta": meta})

    def _member_questions(self, tool: ToolSpec, slot: SlotSpec, pool: Pool, rc: ResolveContext) -> list[BallotQuestion]:
        attr = str(pool.meta["attr"])
        out: list[BallotQuestion] = []
        for i, candidate in enumerate(pool.candidates):
            item = f"{candidate.label} — {attr} {candidate.attrs.get(attr, 'unknown')}"
            out.append(
                BallotQuestion(
                    qid=slot_qid(tool.id, slot.qpath, "member", i),
                    family="member",
                    tool=tool.name,
                    path=slot.path,
                    kind=slot.kind,
                    stakes=slot.stakes,
                    primitive="noul",
                    instructions=templates.member_instructions(tool.intent, str(pool.meta["cue"]), item),
                    meta={"index": i, "value": candidate.value, "order": candidate.attrs.get(attr)},
                )
            )
        return out

    def _decode_members(
        self, tool: ToolSpec, slot: SlotSpec, pool: Pool, answers: Mapping[str, Answer], rc: ResolveContext
    ) -> SlotResult:
        questions = [q for q in rc.slot_questions(tool, slot) if q.family == "member"] or self._member_questions(
            tool, slot, pool, rc
        )
        if not questions:
            return unasked_result(slot, resolve_default(tool, slot, rc.ctx, rc.catalog)).with_(
                normalizer=self.normalizer
            )
        items: list[tuple[Candidate, float, Any]] = []
        for question in questions:
            answer = answers.get(question.qid)
            q = answer.noul if isinstance(answer, NoulAnswer) else 0.0
            candidate = pool.candidates[int(question.meta["index"])]
            items.append((candidate, q, question.meta.get("order")))
        return member_result(slot, items, str(pool.meta["direction"]), tuple(q.qid for q in questions), self.normalizer)

    # -- widen ---------------------------------------------------------------------------------------------------

    def widen(
        self, tool: ToolSpec, slot: SlotSpec, pool: Pool, rc: ResolveContext, stage: str
    ) -> tuple[Pool, list[BallotQuestion]]:
        """Coverage rounds (§4.6): ``bucket`` then ``hierarchy`` over the sources' full rankings."""
        sources = [s for s in slot_sources(slot, rc) if callable(getattr(s, "ranked", None))]
        if not sources:
            return pool, []
        q = self.query(slot, rc, widen=True)
        ranked = [c for s in sources for c in s.ranked(q)]
        grouped = [s for s in sources if callable(getattr(s, "group_of", None))]

        def group_of(candidate: Candidate) -> str | None:
            return next((g for s in grouped if (g := s.group_of(candidate)) is not None), None)

        has_groups = any(group_of(c) is not None for c in ranked)
        is_path = is_path_slot(slot)
        if stage == BUCKET:
            skip = slot.k or rc.policy.pools.ref_k
            return bucket_stage(
                tool,
                slot,
                rc,
                ranked,
                skip=skip,
                kind=self.kind,
                group_of=group_of if has_groups else None,
                is_path=is_path,
            )
        if stage == HIERARCHY and has_groups:
            return hierarchy_stage(tool, slot, rc, ranked, kind=self.kind, group_of=group_of, is_path=is_path)
        return pool, []


_SAME_NAME_MODES = frozenset({"turn", "widen", "loop"})
"""Round modes whose request is the user's own: a reply to a menu (``resume``) names a record by another route."""
_NAME_STOP = frozenset().union(*(loc.stopwords for loc in all_locales()))
_WORD = re.compile(r"\w+")


def _name_words(text: str) -> frozenset[str]:
    """Folded, plural-stemmed words of a name or request without stop words, split as paths are
    (``2026-Q1_board_deck`` → ``2026 q1 board deck``)."""
    folded = (fold(t) for w in _WORD.findall(text) for t in split_identifier(w))
    return frozenset(plural_stem(t) for t in folded if t and t not in _NAME_STOP)


_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _row_name(candidate: Candidate, source: Registry) -> str | None:
    """A registry row's name: the first field of the label template that is a match field (``{id} {name}`` →
    ``name``; without a template, the first match field), past a key whose value holds a digit (``D-1003``); a key
    that is a word (a variable ``income``) is the name. ``None`` without such a field."""
    fields = _PLACEHOLDER.findall(source.label) if isinstance(source.label, str) else source.match
    for field in fields:
        value = candidate.attrs.get(field)
        if field not in source.match or not isinstance(value, str):
            continue
        if field == source.key and any(ch.isdigit() for ch in value):
            continue
        return value
    return None


_RUN = re.compile(r"[^\W\d_]+|\d+")


def _runs(tokens: frozenset[str]) -> frozenset[str]:
    """Letter and digit runs of the tokens, numbers without leading zeros (``wave2`` → ``wave 2``, ``09`` → ``9``):
    "wave 2" says the ``wave2`` of a name."""
    return frozenset(str(int(r)) if r.isdigit() else r for t in tokens for r in _RUN.findall(t))


def _names(candidate: Candidate, source: Any) -> tuple[frozenset[str], frozenset[str]] | None:
    """``(the runs of the candidate's name, the runs of all its names)``: a file's name without the extension and its
    path; a registry row's :func:`_row_name` and its match fields. ``None`` for a candidate the user's words did not
    anchor, a typed key, or a source without names."""
    if "anchor" not in candidate.prov or anchor_rank(candidate.prov)[0]:
        return None
    if isinstance(source, FileIndex):
        path = str(candidate.value)
        return _runs(_name_words(path.rsplit("/", 1)[-1].rsplit(".", 1)[0])), _runs(_name_words(path))
    if isinstance(source, Registry):
        name = _row_name(candidate, source)
        if name is None:
            return None
        fields = [_name_words(v) for f in source.match for v in field_terms(candidate.attrs.get(f))]
        return _runs(_name_words(name)), _runs(frozenset().union(_name_words(name), *fields))
    return None


def same_name(value: Any, pool: Pool, request: str, sources: Mapping[str, Any]) -> bool:
    """Whether another anchored candidate of ``pool`` has the elected one's name apart from numbers (dates, versions,
    waves) that the ``request`` does not tell apart (``shapes.same_name``): "the weekly report" fits
    ``2026-09-11_weekly_report.md`` and ``2026-09-18_weekly_report.md`` alike, and Jev's election of the newest is a
    guess. A number the request says separates them ("the Q1 board deck" is not the Q2 one, "wave 2" not wave 1)
    unless the rival carries it too (last year's Q1 deck), and so do the request's words in the other fields ("Julia
    Arnold's Outlook ticket" is not Felix Arnold's of the same title). Names that differ by a word ("Globex pilot",
    "Globex pilot extension") are left to Jev and the ``verify`` Noul, which read paraphrases; this check reads
    words only."""
    by_key = {value_key(c.value): c for c in pool.candidates}
    chosen = by_key.pop(value_key(value), None)
    if chosen is None:
        return False
    source = sources.get(str(chosen.prov.get("source")))
    found = _names(chosen, source)
    if found is None:
        return False
    words_of = _runs(_name_words(request))
    name, fields = found
    numbers = frozenset(r for r in name if r.isdigit())
    base, said, held = name - numbers, numbers & words_of, fields & words_of
    if not base or not held:
        return False
    for c in by_key.values():
        if c.prov.get("source") != chosen.prov.get("source"):
            continue
        other = _names(c, source)
        if other is None:
            continue
        other_numbers = frozenset(r for r in other[0] if r.isdigit())
        if other[0] - other_numbers == base and said <= other_numbers and held <= other[1]:
            return True
    return False


def member_result(
    slot: SlotSpec,
    items: Sequence[tuple[Candidate, float, Any]],
    direction: str,
    qids: tuple[str, ...],
    normalizer: str,
) -> SlotResult:
    """Superlative decoding (§3.6 member row, §3.7.1): ``M = {q > 0.5}``, the extreme of M by the order attribute,
    factor ``q_chosen · ∏_{j beyond chosen} (1 − q_j) · ∏_{j tied with chosen} (1 − q_j)``; an empty M is
    ``out_of_pool``.

    Items tied with the chosen one on the order attribute (two invoices of the same day) are competitors too: "i
    is the extreme member" needs them out of M, so a tie at the extreme gives a low factor (flag ``tie``: the
    policy clarifies instead of picking by retrieval order) and the distribution stays ≤ 1. Among tied items the
    pick is deterministic (value order), never the pool order."""
    members = [(c, q, order) for c, q, order in items if q > 0.5 and order is not None]
    uncovered_mass = math.prod(1 - q for _, q, _ in items)
    if not members:
        return SlotResult(
            path=slot.path,
            kind=slot.kind,
            stakes=slot.stakes,
            dist={Bottom.UNCOVERED.value: uncovered_mass},
            values={},
            value=Bottom.UNCOVERED,
            shape="out_of_pool",
            factor=uncovered_mass,
            qids=qids,
            normalizer=normalizer,
            notes=("no item matched",),
        )
    reverse = direction == "max"

    def rivals(candidate: Candidate, order: Any) -> list[float]:
        """Items beyond ``order`` or tied with it (other than ``candidate`` itself)."""
        return [
            q
            for c, q, o in items
            if o is not None and c is not candidate and (o == order or (o > order if reverse else o < order))
        ]

    def factor_of(candidate: Candidate, q: float, order: Any) -> float:
        return q * math.prod(1 - other for other in rivals(candidate, order))

    by_value = sorted(members, key=lambda m: value_key(m[0].value))
    ranked = sorted(by_value, key=lambda m: m[2], reverse=reverse)  # stable: ties keep value order
    chosen, q_chosen, order_chosen = ranked[0]
    tied = [c for c, _, o in members if o == order_chosen]
    dist = {value_key(c.value): factor_of(c, q, o) for c, q, o in ranked}
    dist[Bottom.UNCOVERED.value] = uncovered_mass
    entries = {
        value_key(c.value): ValueEntry(
            display=c.shown, label=c.label, channel=c.channel, prov=c.prov, attrs=c.attrs, p=dist[value_key(c.value)]
        )
        for c, _, _ in ranked
    }
    factor = dist[value_key(chosen.value)]
    alternatives = tuple(
        Alternative(display=c.shown, p=dist[value_key(c.value)], value=c.value, label=c.label)
        for c, _, _ in ranked[1:4]
    )
    return SlotResult(
        path=slot.path,
        kind=slot.kind,
        stakes=slot.stakes,
        dist=dist,
        values={value_key(c.value): c.value for c, _, _ in ranked},
        value=chosen.value,
        shape="ok",
        factor=None if slot.stakes == "cosmetic" else factor,
        display=chosen.shown,
        label=chosen.label,
        alternatives=alternatives,
        channel=chosen.channel,
        prov=chosen.prov,
        attrs=chosen.attrs,
        qids=qids,
        normalizer=normalizer,
        entries=entries,
        flags=("tie",) if len(tied) > 1 else (),
        notes=(f"picked the {direction} of {len(members)} matching item(s) by order attribute ({order_chosen})",)
        + ((f"{len(tied)} matching items tie at {order_chosen}",) if len(tied) > 1 else ()),
    )


register_resolver("ref", RefResolver())

__all__ = ["ORDER_DEFAULTS", "RefResolver", "member_result", "same_name", "superlative", "superlative_text"]
