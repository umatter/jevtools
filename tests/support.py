"""Test helpers shared across test packages (import as ``tests.support``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.scenario.fixtures import SCENARIO_NOW

FIXTURES = Path(__file__).parent / "fixtures"
SCENARIO_SOURCES: list[dict[str, Any]] = [
    {"name": "contacts", "provides": ["email", "person"]},
    {"name": "accounts", "provides": ["account_id"]},
    {"name": "files", "provides": ["path", "file"]},
]
"""Source descriptors (name + provides) of the scenario registries, enough for catalog inference."""


def load_fixture(name: str) -> Any:
    """Parse a JSON file from ``tests/fixtures``."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


__all__ = ["FIXTURES", "SCENARIO_NOW", "SCENARIO_SOURCES", "load_fixture", "record_texts"]


def fixed_gate_policy() -> Any:
    """The default policy with ``tool.regate_escalation`` off: an escalation's gate round fixes the drafted tool."""
    from jevtools.policy import Policy

    policy = Policy()
    return policy.model_copy(update={"tool": policy.tool.model_copy(update={"regate_escalation": False})})


def record_texts(d: Any) -> dict[str, str]:
    """Every record of a decision, by name: the trace document, ``to_doc(redacted=True)``, ``repr``, ``str``, the
    field view rich and devtools show (``repr(list(d.__rich_repr__()))``: every field, so the prompt, the handoff
    text and the pending handle stay in the leak tests although ``repr`` is one line), ``explain()``, ``explain()``
    of the decision without its trace, ``repr`` of the pending handle, and the decision log's record of it
    (``jevtools serve``'s line) built with a scrub that knows no profile secret: the line must hold none on its own,
    whatever scrub the proxy hands it.

    The same records of the decision rebuilt from a dump (``Decision.model_validate(d.model_dump())``: a JSON queue,
    LangGraph state), with and without its trace, which has lost its record view, and ``repr`` of the pending handle
    rebuilt alone (a shared pending store keeps cards as JSON) and of its call, are under ``rebuilt …`` (DECISIONS
    "§3.10 / §14 a decision without its record view"); so is the rebuilt document of an outcome other than execute (a
    record too). Each view's records include ``str`` and ``repr`` of its calls."""
    from jevtools.canonical import canonical_str
    from jevtools.decision import Decision, Pending
    from jevtools.policy import Outcome
    from jevtools.redact import Redactor
    from jevtools.serve.records import DecisionLog, decision_record

    blind = DecisionLog("off").scrubber(Redactor.of((), None))

    def records(view: Any) -> dict[str, str]:
        return {
            "decision_log": canonical_str(decision_record(view, stored={}, store=True, scrub=blind)),
            "redacted_doc": canonical_str(view.to_doc(redacted=True)),
            "repr": repr(view),
            "str": str(view),
            "rich_repr": repr(list(view.__rich_repr__())),
            "explain": view.explain(),
            "pending": repr(view.pending),
            # the calls themselves (str and repr are log forms; a rebuilt call fails closed, review of op2/records)
            "call": f"{view.call} {view.call!r}",
            "tool_calls": repr(view.tool_calls),
            "pending call": f"{view.pending.call} {view.pending.call!r}" if view.pending is not None else "",
        }

    texts = {
        **records(d),
        "trace": canonical_str(d.trace.to_doc()) if d.trace is not None else "",
        "explain_without_trace": d.model_copy(update={"trace": None}).explain(),
    }
    rebuilt = Decision.model_validate(d.model_dump())
    for name, view in (("rebuilt", rebuilt), ("rebuilt without trace", rebuilt.model_copy(update={"trace": None}))):
        texts.update({f"{name} {key}": text for key, text in records(view).items()})
        if view.outcome is not Outcome.EXECUTE:
            texts[f"{name} doc"] = canonical_str(view.to_doc())
    if d.pending is not None:
        handle = Pending.model_validate(d.pending.model_dump())
        texts["rebuilt pending"] = repr(handle)
        texts["rebuilt pending call"] = f"{handle.call} {handle.call!r}"
    return texts
