"""``Decision.explain()``, ``Trace.explain()`` and the shared renderer ``jevtools.explain`` (spec §3.9, §3.10;
DECISIONS "§3.9 / §7.5 explain", "§3.10 / §14 explain is a record").

Scripted answers drive the branches; nothing here is evidence about Jev's accuracy."""

from __future__ import annotations

import ast
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from jevtools import cli
from jevtools import explain as explain_module
from jevtools.backends.scripted import ScriptedBackend
from jevtools.context import Context
from jevtools.decision import Decision, DecisionUsage, Pending, PendingAction, Prompt, PromptOption
from jevtools.explain import explain_trace, trace_of
from jevtools.policy import Outcome, Policy
from jevtools.redact import SECRET_MARKER
from jevtools.router import Router
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_messages, scenario_router
from tests.support import FIXTURES

EXPLAIN = FIXTURES / "explain"
SRC = Path(__file__).resolve().parents[2] / "src" / "jevtools" / "explain.py"
NOW = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)

CASES: dict[str, tuple[Any, str, bool]] = {
    "R1": (scripts.R1, scripts.R1_REQUEST, False),
    "R2": (scripts.R2, scripts.R2_REQUEST, True),
    "R2_no_history": (scripts.R2_NO_HISTORY, scripts.R2_REQUEST, False),
    "R3": (scripts.R3, scripts.R3_REQUEST, False),
    "R7": (scripts.R7, scripts.R7_REQUEST, False),
}
"""The scenario decisions whose ``jevtools explain`` text was captured before the renderer moved out of cli.py."""


def _decide(name: str) -> Decision:
    script, request, history = CASES[name]
    router, _ = scenario_router(script)
    return router.decide(scenario_messages(request, history=history))


def _created(text: str) -> str:
    """The text with its creation time (the trace's wall clock) replaced, as the stored expectations have it."""
    return re.sub(r"^Created [0-9TZ:-]+  ", "Created <created>  ", text, count=1, flags=re.MULTILINE)


def _ids(text: str) -> str:
    """The text with its hash-derived ids (decision, trace, idempotency key) masked. They hash the rounds' bodies,
    whose float sums Python 3.12 changed (CLAUDE.md "Golden fixtures depend on the Python version"): R1's differ
    between 3.11 and 3.12, and ``tests/golden`` pins them already."""
    return re.sub(r"\b(dec|tr|idem)_[0-9a-f]{16}\b", r"\1_<id>", text)


def test_cli_explain_is_the_shared_renderer() -> None:
    assert cli.explain is explain_module.explain_trace
    assert cli.explain is explain_trace


@pytest.mark.parametrize("name", sorted(CASES))
def test_explain_trace_of_a_p_rule_trace_is_unchanged(name: str) -> None:
    """Byte for byte what ``cli.explain`` printed before the move (the stored texts were captured from it, on Python
    3.12), but for the creation time and the hash-derived ids: without a policy, and with one of another version (the
    line naming the policy to give). Review of op/integrate: R1 compared its ids too and failed on 3.10 and 3.11."""
    d = _decide(name)
    expected = (EXPLAIN / f"{name}.txt").read_text(encoding="utf-8")
    assert _ids(_created(explain_trace(d.trace))) + "\n" == _ids(expected)
    other = Policy().model_copy(update={"version": "other-1"})
    expected = (EXPLAIN / f"{name}.other.txt").read_text(encoding="utf-8")
    assert _ids(_created(explain_trace(d.trace, other))) + "\n" == _ids(expected)


def test_trace_explain_is_what_the_cli_prints() -> None:
    d = _decide("R2")
    assert d.trace.explain() == cli.explain(d.trace)
    assert d.trace.explain(Policy()) == cli.explain(d.trace, Policy())


def test_explain_trace_reads_the_shapes_load_trace_reads(tmp_path: Path) -> None:
    """A trace, a bare trace document and a ``{"decision", "trace"}`` wrapper (what ``jevtools explain`` reads, as
    ``test_cli.py`` writes it) give one text, through :func:`jevtools.explain.trace_of` in both."""
    d = _decide("R2")
    doc = d.trace.to_doc()
    wrapped = {"decision": d.to_doc(), "trace": doc}
    expected = explain_trace(d.trace)
    assert explain_trace(doc) == explain_trace(wrapped) == expected
    assert trace_of(wrapped).trace_id == d.trace_id
    path = tmp_path / "d.json"
    path.write_text(__import__("json").dumps(wrapped), encoding="utf-8")
    assert cli.explain(cli.load_trace(path)) == expected
    with pytest.raises(TypeError):
        trace_of(5)  # type: ignore[arg-type]


def test_decision_explain_starts_with_the_trace_explanation() -> None:
    """With the policy the trace names, the account opens with exactly ``jevtools explain --policy``; the tail names
    the prompt by kind, its option ids and the pending id."""
    d = _decide("R2")
    assert d.outcome is Outcome.CONFIRM
    text = d.explain(Policy())
    head = cli.explain(d.trace, Policy())
    assert text.startswith(head + "\n\nPrompt (confirm): ")
    tail = text[len(head) :]
    assert "  options: ok" in tail and f"Pending: {d.pending_id} (expires " in tail
    assert "Usage:" not in tail  # the trace's rounds say it


def test_decision_explain_labels_a_menu_by_prompt_kind() -> None:
    d = _decide("R2_no_history")
    assert d.outcome is Outcome.CLARIFY
    text = d.explain()
    assert "Prompt (menu): Which recipient did you mean?" in text
    assert "  options: pick:to:0, pick:to:1" in text


def test_decision_explain_uses_the_recorded_thresholds_without_a_matching_policy() -> None:
    """Without a policy, or with one of another version, the thresholds line is the decision's own record (as
    decided); with the trace's policy it is the CLI's line, hysteresis and all."""
    d = _decide("R2_no_history")
    recorded = "thresholds (external, as decided): execute ≥ 0.8, confirm ≥ 0.5"
    assert recorded in d.explain()
    assert recorded in d.explain(Policy().model_copy(update={"version": "other-1"}))
    matching = d.explain(Policy())
    assert recorded not in matching
    assert "thresholds (external): execute ≥ 0.8, confirm ≥ 0.5, hysteresis 0.03" in matching
    critical = _decide("R3").explain()
    assert "thresholds (critical, as decided): execute ≥ never, confirm ≥ 0.8" in critical


def test_decision_explain_without_a_trace() -> None:
    d = _decide("R2_no_history").model_copy(update={"trace": None})
    text = d.explain()
    lines = text.splitlines()
    assert lines[0] == f"Decision {d.decision_id}  (trace {d.trace_id}, jevtools/0.1)"
    assert lines[1].startswith("No trace attached: explained from the decision alone")
    assert "Outcome: clarify  —  rule P9.external.ambiguous" in text
    assert "  the call confidence was compared with the tier thresholds" in text
    assert "  bottleneck to, shape ambiguous" in text
    assert "Call: send_email(to='anna.keller@acme.com', subject='Running 10 minutes late'," in text
    assert "Slots:" in text and '  to = "anna.keller@acme.com"  p=0.47  stakes=identity  channel=registry' in text
    assert '      alternatives: "anna.rossi@gmail.com" 0.41' in text
    assert "Confidence: tier external uses PI → C = 0.3901" in text and "(calibrated)" not in text
    assert "  thresholds (external, as decided): execute ≥ 0.8, confirm ≥ 0.5" in text
    assert "Usage: 1 round(s), 1 Jev call(s), 1923 input tokens, 0 LLM call(s)" in text
    assert "Prompt (menu): Which recipient did you mean?" in text


def test_decision_explain_without_a_trace_marks_a_given_policy_unchecked() -> None:
    d = _decide("R2_no_history").model_copy(update={"trace": None})
    text = d.explain(Policy())
    assert "  thresholds (external, as decided): execute ≥ 0.8, confirm ≥ 0.5" in text
    assert "  policy jevtools-default-0.1: execute ≥ 0.8, confirm ≥ 0.5 (not checked against the decision)" in text
    assert "(not checked against the decision)" not in d.explain()


def test_decision_explain_of_a_minimal_decision() -> None:
    """A hand-built abstain: no call, no confidence, no trace, no prompt."""
    d = Decision(decision_id="dec_0", trace_id="tr_0", outcome=Outcome.ABSTAIN, rule="P1.tool.no_tool")
    text = d.explain()
    assert "Outcome: abstain  —  rule P1.tool.no_tool" in text and "the tool Choice says no tool is needed" in text
    assert "Call:" not in text and "Confidence:" not in text and "Prompt" not in text
    assert text.endswith("Usage: 1 round(s), 0 Jev call(s), 0 input tokens, 0 LLM call(s)")
    costly = d.model_copy(update={"usage": DecisionUsage(jev_calls=2, jev_input_tokens=812, cost_usd=0.000123)})
    usage = "Usage: 1 round(s), 2 Jev call(s), 812 input tokens, 0 LLM call(s), cost $0.000123"
    assert costly.explain().endswith(usage)


@pytest.mark.parametrize("trace", [object(), {"trace_id": 3}, {}], ids=["object", "bad-field", "empty"])
def test_decision_explain_with_an_unreadable_trace_falls_back(trace: Any) -> None:
    d = _decide("R2_no_history").model_copy(update={"trace": trace})
    text = d.explain()
    assert text.splitlines()[1].startswith("No readable trace attached: explained from the decision alone")
    assert "Outcome: clarify  —  rule P9.external.ambiguous" in text
    assert repr(d).startswith("Decision(outcome='clarify'")  # repr never raises on it either


def test_explain_names_the_check_rules() -> None:
    """A checked call gets a line saying what its rule means (C4 here, through ``Router.check``)."""
    router, _ = scenario_router(scripts.R1)
    d = router.check(scripts.R1_REQUEST, {"name": "get_weather", "arguments": {"city": "Zurich", "colour": "red"}})
    assert d.rule == "C4.check.undeclared"
    for text in (d.explain(), cli.explain(d.trace), d.model_copy(update={"trace": None}).explain()):
        assert "  the call carries an argument the tool does not declare: refuse" in text
    assert set(explain_module.RULE_TEXT) >= {f"C{i}" for i in range(1, 7)} | {f"P{i}" for i in range(11)}


def test_explain_never_prints_the_handoff_text() -> None:
    d = _decide("R7").model_copy(update={"content": "Why did the chicken cross the road? (handoff text)"})
    for text in (d.explain(), d.model_copy(update={"trace": None}).explain()):
        assert "chicken" not in text and "Handoff text: 50 character(s)" in text


def _pin_card(pin: str, tokens: int) -> Decision:
    """A hand-built card whose prompt shows a hidden profile secret (``pin``), as a router hides it."""
    pending = Pending.new(pending_id="pnd_1", decision_id="dec_1", ballot_sha256="sha256:b", created_at=NOW,
                          options={"ok": PendingAction(action="confirm")})  # fmt: skip
    return Decision(
        decision_id="dec_1", trace_id="tr_1", outcome=Outcome.CONFIRM, rule="P9.write.confirm_band",
        prompt=Prompt(kind="confirm", text=f"Close ticket {pin}?", options=[PromptOption(id="ok", text="Close it")]),
        pending=pending, usage=DecisionUsage(jev_calls=1, jev_input_tokens=tokens),
    ).hide([pin])  # fmt: skip


def test_explain_does_not_scrub_computed_numbers() -> None:
    """Each value fragment is scrubbed, not the whole text: a count that happens to equal the hidden PIN is printed,
    while the PIN in the prompt is the marker."""
    text = _pin_card("1111", 1111).explain()
    assert f"Prompt (confirm): Close ticket {SECRET_MARKER}?" in text
    assert "1111 input tokens" in text
    assert "Pending: pnd_1 (expires 2026-09-24T12:15:00Z)" in text


def test_a_multi_line_prompt_is_indented() -> None:
    d = _pin_card("9999", 1).model_copy(update={"prompt": Prompt(kind="notice", text="line one\nline two")})
    assert "Prompt (notice): line one\n  line two" in d.explain()


def test_explain_module_imports_only_leaf_modules() -> None:
    """explain.py can be imported by decision.py and trace.py: at module level it imports only the standard library
    and three jevtools leaf modules; ``jevtools.decision``/``jevtools.trace`` only under ``TYPE_CHECKING`` or inside a
    function."""
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    top: set[str] = set()
    guarded: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module not in (None, "__future__"):
            top.add(str(node.module))
        elif isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            guarded |= {str(n.module) for n in ast.walk(node) if isinstance(n, ast.ImportFrom)}
    assert top == {"json", "collections.abc", "typing", "jevtools.policy", "jevtools.redact", "jevtools.canonical"}
    assert guarded == {"jevtools.decision", "jevtools.trace"}
    inner = {str(n.module) for f in tree.body if isinstance(f, ast.FunctionDef) for n in ast.walk(f)
             if isinstance(n, ast.ImportFrom)}  # fmt: skip
    assert inner == {"jevtools.trace"}


def test_explain_of_a_router_decision_names_its_pending_card() -> None:
    """End to end on a router: the pending line carries the card's id and expiry (to the second, UTC)."""
    tool = {"type": "function", "function": {"name": "close_ticket", "description": "Close a support ticket.",
            "x-jev": {"risk": "write", "confirm": "always"}, "parameters": {"type": "object", "required": ["ticket"],
            "properties": {"ticket": {"type": "string", "description": "Ticket number"}}}}}  # fmt: skip
    script = {"tool": {"close_ticket": 0.97, "NO_TOOL": 0.02, "UNSUPPORTED": 0.01}, "close_ticket.authorized": 0.97,
              "close_ticket.ticket": {"4417": 0.97}}  # fmt: skip
    router = Router([tool], backend=ScriptedBackend(script), context=Context(now=NOW))
    d = router.decide("Close ticket 4417 please")
    assert d.outcome is Outcome.CONFIRM and d.pending is not None
    expires = d.pending.expires_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert f"Pending: {d.pending_id} (expires {expires})" in d.explain()
    assert d.pending.expires_at - d.pending.created_at == timedelta(minutes=15)
