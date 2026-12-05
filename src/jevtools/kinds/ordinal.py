"""The ``ordinal`` resolver (spec §4.2.3): a Score over author-described levels, for genuinely graded values.

Levels come from the enum members (with their descriptions) or from the integer bounds. Decoding (§3.6 score
row): exact — ``v = argmax level``, ``f = P(v)``; ``x-jev.tolerant`` — ``v = round(score)``, ``f = P(v)``. An expected
level is never used as an exact number (the ``jev`` package's ``ge/le → Score`` mapping is not adopted).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jevtools import templates
from jevtools.ballot import BallotQuestion, slot_qid
from jevtools.candidates import Candidate, Channel, Pool, display_value, value_key
from jevtools.kinds.base import (
    SUM_TOLERANCE,
    ResolveContext,
    SlotResult,
    ValueEntry,
    _no_answer,
    register_resolver,
    resolve_default,
    unasked_result,
)
from jevtools.kinds.common import finalize_pool
from jevtools.spec.models import SlotSpec, ToolSpec
from jevtools.wire import Answer, ScoreAnswer

MAX_LEVELS = 11


def levels_of(slot: SlotSpec) -> list[tuple[Any, str | None]]:
    """``(value, description)`` per level, lowest first: enum members, else the integers between the bounds."""
    if slot.values:
        return [(m.value, m.text) for m in slot.values]
    schema = slot.json_schema
    low = schema.get("minimum", schema.get("exclusiveMinimum"))
    high = schema.get("maximum", schema.get("exclusiveMaximum"))
    if not isinstance(low, int) or not isinstance(high, int):
        return []
    low += 0 if "minimum" in schema else 1
    high -= 0 if "maximum" in schema else 1
    levels: list[tuple[Any, str | None]] = [(v, None) for v in range(low, high + 1)]
    return levels[:MAX_LEVELS]


def stored_levels(tool: ToolSpec, slot: SlotSpec, question: BallotQuestion, rc: ResolveContext) -> list[Candidate]:
    """The level candidates a stored Score question asked about, for decoding without the round's pool: the pool
    :class:`OrdinalResolver` builds for the slot from the catalog and ``rc`` (:func:`levels_of`, less the levels a
    unary constraint drops), or a leading part of it, provided the stored question asked exactly those levels, in that
    order (its ``meta["values"]`` and its level texts). Otherwise none, so the slot is ``⊥missing``. A stored question
    cannot relabel, reorder or drop a level before another it keeps: that shifts every index after it, so Jev's ``1``
    (meaning ``2``) would read as ``3``. A leading part is what a router whose ``Limits.max_real_options`` is below
    the level count asked (``finalize_pool`` cuts the pool to its first levels, so no index shifts); ``decode`` holds
    Jev's answer to it (an answer about a level past the stored ones fails closed). A pool that differs from the
    rebuilt one (a round's injected values) does not decode without its pools (fail closed)."""
    resolver = OrdinalResolver()
    pool = resolver.pool(tool, slot, rc)
    expected = resolver.questions(tool, slot, pool, rc)
    values = question.meta.get("values")
    if not expected or not isinstance(values, list) or not values or len(values) > len(pool.candidates):
        return []
    kept = pool.candidates[: len(values)]
    if list(question.levels or []) != list(expected[0].levels or [])[: len(values)]:
        return []
    if [value_key(v) for v in values] != [value_key(c.value) for c in kept]:
        return []
    return list(kept)


def _beyond(answer: ScoreAnswer, n: int) -> bool:
    """The answer gives a probability or a legend entry for a level index outside ``0 .. n-1``: it answered a Score
    with more levels than the ``n`` the stored question asks."""
    return any(not 0 <= int(k) < n for k in (*answer.probabilities, *answer.legend))


class OrdinalResolver:
    """Resolver for ``kind: ordinal``."""

    kind = "ordinal"
    normalizer = "enum@1"

    def pool(self, tool: ToolSpec, slot: SlotSpec, rc: ResolveContext) -> Pool:
        levels = [
            Candidate(value=v, text=t, channel=Channel.AUTHOR, prov={"level": i})
            for i, (v, t) in enumerate(levels_of(slot))
        ]
        return finalize_pool(tool, slot, rc, levels, self.kind, closed=True, order=False)

    def questions(self, tool: ToolSpec, slot: SlotSpec, pool: Pool, rc: ResolveContext) -> list[BallotQuestion]:
        if not pool.candidates:
            return []
        levels: list[Any] = [f"{c.label}: {c.text}" if c.text else c.label for c in pool.candidates]
        ask = templates.slot_instructions(tool.intent, templates.slot_ask(slot.noun, slot.ask))
        return [
            BallotQuestion(
                qid=slot_qid(tool.id, slot.qpath),
                family="slot",
                tool=tool.name,
                path=slot.path,
                kind=slot.kind,
                stakes=slot.stakes,
                primitive="score",
                instructions=ask,
                levels=levels,
                meta={"values": [c.value for c in pool.candidates]},
            )
        ]

    def decode(
        self, tool: ToolSpec, slot: SlotSpec, pool: Pool, answers: Mapping[str, Answer], rc: ResolveContext
    ) -> SlotResult:
        qid = slot_qid(tool.id, slot.qpath)
        question = rc.question(qid) or next(iter(self.questions(tool, slot, pool, rc)), None)
        if question is None:  # not asked: the default, omitted when optional, else missing (as for a Choice)
            return unasked_result(slot, resolve_default(tool, slot, rc.ctx, rc.catalog)).with_(
                normalizer=self.normalizer
            )
        # an empty pool (a stored Ballot decoded on its own, DECISIONS §4.2.10): the levels the question asked about
        candidates = list(pool.candidates) or stored_levels(tool, slot, question, rc)
        values = [c.value for c in candidates]
        answer = answers.get(qid)
        # decoded from the stored question: Jev's answer must be about its levels (a stored question cut after the
        # answer was given, with levels Jev weighed dropped, would elect a value Jev did not choose)
        cut = not pool.candidates and isinstance(answer, ScoreAnswer) and _beyond(answer, len(values))
        if not isinstance(answer, ScoreAnswer) or not values or cut:
            # fail closed (I5): ⊥missing with factor 0, never a value of its own
            note = "score answer about levels the stored question does not ask" if cut else "no score answer"
            return _no_answer(slot.path, slot.kind, slot.stakes, (qid,), note).with_(normalizer=self.normalizer)
        probs = {int(k): float(p) for k, p in answer.probabilities.items() if 0 <= int(k) < len(values)}
        total = sum(probs.values())
        if total > 1.0 + SUM_TOLERANCE:  # no distribution: fail closed, as a Choice does (decode_choice)
            note = f"probabilities sum to {total:.4f}, not a distribution"
            return _no_answer(slot.path, slot.kind, slot.stakes, (qid,), note).with_(normalizer=self.normalizer)
        if slot.tolerant:
            index = min(max(round(answer.score), 0), len(values) - 1)
        else:
            index = max(range(len(values)), key=lambda i: (probs.get(i, 0.0), -i))
        dist = {value_key(v): probs.get(i, 0.0) for i, v in enumerate(values)}
        entries = {
            value_key(c.value): ValueEntry(
                display=display_value(c.value),
                label=c.label,
                channel=c.channel,
                prov=c.prov,
                p=dist[value_key(c.value)],
            )
            for c in candidates
        }
        value = values[index]
        p = probs.get(index, 0.0)
        return SlotResult(
            path=slot.path,
            kind=slot.kind,
            stakes=slot.stakes,
            dist=dist,
            values={value_key(v): v for v in values},
            value=value,
            shape="ok",
            factor=None if slot.stakes == "cosmetic" else p,
            display=display_value(value),
            label=candidates[index].label,
            channel=Channel.AUTHOR,
            qids=(qid,),
            normalizer=self.normalizer,
            entries=entries,
            notes=(f"score {answer.score:.4f}",),
        )


register_resolver("ordinal", OrdinalResolver())

__all__ = ["OrdinalResolver", "levels_of", "stored_levels"]
