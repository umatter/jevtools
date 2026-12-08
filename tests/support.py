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
    whatever scrub the proxy hands it."""
    from jevtools.canonical import canonical_str
    from jevtools.redact import Redactor
    from jevtools.serve.records import DecisionLog, decision_record

    blind = DecisionLog("off").scrubber(Redactor.of((), None))
    return {
        "decision_log": canonical_str(decision_record(d, stored={}, store=True, scrub=blind)),
        "trace": canonical_str(d.trace.to_doc()) if d.trace is not None else "",
        "redacted_doc": canonical_str(d.to_doc(redacted=True)),
        "repr": repr(d),
        "str": str(d),
        "rich_repr": repr(list(d.__rich_repr__())),
        "explain": d.explain(),
        "explain_without_trace": d.model_copy(update={"trace": None}).explain(),
        "pending": repr(d.pending),
    }
