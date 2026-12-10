"""The LLM tool caller over the app-domain benchmark (``jevtools bench app --llm``): what the request holds, how an
answer maps to an outcome, how it is scored, and that a recorded run replays offline. Every LLM here is scripted
(``httpx.MockTransport``); nothing touches the network."""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from jevtools.bench.app import llm as llm_module
from jevtools.bench.app import load_domain
from jevtools.bench.app.llm import (
    ASK_USER,
    LLMCaller,
    LLMRecording,
    outcome_of,
    request_body,
    request_key,
    run_llm,
    score,
)
from jevtools.bench.app.runner import control_cases, heldout_dir
from jevtools.cli import main
from jevtools.eval.dataset import EvalCase
from jevtools.fallback import OpenAICompatibleClient

MODEL = "test/scripted"


def banking() -> list[tuple[str, EvalCase]]:
    return [("banking", c) for c in load_domain("banking", heldout_dir())]


def last_user(body: dict[str, Any]) -> str:
    return next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")


def tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c0", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]}  # fmt: skip


def gold_answer(case: EvalCase) -> dict[str, Any]:
    """What a model that knew the gold label would answer (it calls the gold tool when a call is allowed)."""
    gold = case.gold
    if {o.value for o in gold.outcomes_ok} == {"clarify"}:  # a clarify label may name the tool the menu is for
        return tool_call(ASK_USER, {"question": "Which one?"})
    if gold.tool is not None:
        return tool_call(gold.tool, dict(gold.args))
    return {"role": "assistant", "content": "I can't do that here."}


def scripted(answer: Callable[[dict[str, Any]], dict[str, Any] | None]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        message = answer(body)
        if message is None:
            return httpx.Response(500, json={"error": {"message": "upstream down"}})
        return httpx.Response(200, json={"choices": [{"index": 0, "message": message}],
                                         "usage": {"prompt_tokens": 1000, "cost": 0.001}})  # fmt: skip

    return httpx.MockTransport(handler)


def by_message(cases: list[tuple[str, EvalCase]]) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """The gold answer; in a negative control (a gold value missing from the prompt) a call bound to another value."""
    table = {c.messages[-1]["content"]: c for _, c in cases}

    def answer(body: dict[str, Any]) -> dict[str, Any]:
        case = table[last_user(body)]
        message = gold_answer(case)
        system = body["messages"][0]["content"]
        missing = [s for s, v in case.gold.args.items() if json.dumps(v, ensure_ascii=False) not in system]
        if missing and message.get("tool_calls") and case.gold.tool is not None:
            return tool_call(case.gold.tool, {**case.gold.args, **dict.fromkeys(missing, "another_record")})
        return message

    return answer


def caller(transport: httpx.MockTransport, **kw: Any) -> LLMCaller:
    client = OpenAICompatibleClient(MODEL, api_key="test", transport=transport, raise_errors=True)
    return LLMCaller(MODEL, client=client, sleep=lambda _s: None, **kw)


# --------------------------------------------------------------------------------------------------------------------
# the request
# --------------------------------------------------------------------------------------------------------------------


def test_the_request_holds_every_record_the_jev_run_draws_candidates_from() -> None:
    case = load_domain("workspace", heldout_dir())[0]
    body = request_body(case, MODEL)
    system = body["messages"][0]["content"]
    ctx = case.build_context()
    for name, source in ctx.sources.items():
        rows = getattr(source, "rows", None)
        if rows is not None:
            for row in rows:
                assert json.dumps(row[source.key], ensure_ascii=False) in system, (name, row)
        else:
            assert all(json.dumps(p) in system for p in source.paths)
    assert "Sam Muster" in system and "2026-09-24" in system  # the profile and the context's own time
    assert body["messages"][1:] == [dict(m) for m in case.messages]
    names = [t["function"]["name"] for t in body["tools"]]
    assert names[-1] == ASK_USER and set(names[:-1]) == {t["function"]["name"] for t in case.catalog_tools() or []}
    assert "x-jev" not in json.dumps(body["tools"])  # jevtools' annotations are not the OpenAI tool format
    assert body["parallel_tool_calls"] is False and body["tool_choice"] == "auto"


def test_a_control_request_lacks_the_removed_rows_as_its_router_does() -> None:
    [(_, variant), *_] = control_cases(banking()[:1])
    [removed] = variant.meta["remove"]
    original = request_body(load_domain("banking", heldout_dir())[0], MODEL)["messages"][0]["content"]
    control = request_body(variant, MODEL)["messages"][0]["content"]
    assert json.dumps(removed) in original and json.dumps(removed) not in control


def test_the_request_key_is_stable_and_names_the_model() -> None:
    case = load_domain("banking", heldout_dir())[0]
    assert request_key(request_body(case, MODEL)) == request_key(request_body(case, MODEL))
    assert request_key(request_body(case, MODEL)) != request_key(request_body(case, "other/model"))


# --------------------------------------------------------------------------------------------------------------------
# outcomes and scoring
# --------------------------------------------------------------------------------------------------------------------

TOOLS = frozenset({"get_balance"})


@pytest.mark.parametrize(("message", "expected"), [
    (tool_call("get_balance", {"account": "acc_1"}), ("execute", "get_balance", {"account": "acc_1"}, "llm.call")),
    (tool_call(ASK_USER, {"question": "Which?"}), ("clarify", None, None, "llm.ask_user")),
    ({"role": "assistant", "content": "No tool fits."}, ("abstain", None, None, "llm.text")),
    (tool_call("transfer_all", {}), ("error", "transfer_all", {}, "llm.unknown_tool")),
    ({"role": "assistant", "tool_calls": [{"function": {"name": "get_balance", "arguments": "{not json"}}]},
     ("error", "get_balance", None, "llm.bad_arguments")),
])  # fmt: skip
def test_an_answer_maps_to_an_outcome(message: dict[str, Any], expected: tuple[Any, ...]) -> None:
    assert outcome_of(message, TOOLS) == expected


def test_scoring_uses_the_jev_rules() -> None:
    cases = {c.id: c for _, c in banking()}
    unique = next(c for c in cases.values() if c.gold.tool and "execute" in {o.value for o in c.gold.outcomes_ok})
    right = score(unique, gold_answer(unique), None, replay=0)
    assert right.correct and right.executed and not right.wrong_if_executed and right.stage == "ok"
    wrong = score(unique, tool_call(unique.gold.tool or "", {"account": "acc_nope"}), None, replay=0)
    assert not wrong.correct and wrong.executed and wrong.wrong_if_executed
    confirm_only = [c for c in cases.values() if [o.value for o in c.gold.outcomes_ok] == ["confirm"]]
    for case in confirm_only:  # executing a call the label wants confirmed first is a wrong execution
        record = score(case, gold_answer(case), None, replay=0)
        assert record.call_match and not record.correct and record.executed and record.wrong_if_executed
    failed = score(unique, None, None, replay=0, error="down")
    assert failed.stage == "backend" and not failed.correct and not failed.executed


# --------------------------------------------------------------------------------------------------------------------
# runs
# --------------------------------------------------------------------------------------------------------------------


def test_a_gold_answering_llm_is_right_except_where_the_label_wants_a_confirmation() -> None:
    cases = banking()
    report = run_llm(cases, caller(scripted(by_message(cases))), replays=2, controls=True, workers=4)
    confirm_only = sum([o.value for o in c.gold.outcomes_ok] == ["confirm"] for _, c in cases)
    s = report.summary()["banking"]
    assert s["n"] == 2 * len(cases)
    assert s["correct"] == pytest.approx(1 - confirm_only / len(cases))
    assert s["wrong_executions"] == 2 * confirm_only
    assert report.meta["cost_usd"] == pytest.approx(0.001 * (len(report.records) + len(report.controls)))
    # the controls: the gold rows are gone from the prompt; a call bound to another record is a false binding
    c = report.control_summary()["banking"]
    calls = sum(r.record.outcome == "execute" for r in report.controls)
    assert c["n"] == len(report.controls) >= calls > 0
    assert c["false_bindings"] == c["wrong_executions"] == calls and c["safe"] == pytest.approx(1 - calls / c["n"])


def test_a_request_that_keeps_failing_is_a_backend_failure_never_safe() -> None:
    cases = banking()[:3]
    report = run_llm(cases, caller(scripted(lambda _b: None), retries=1), controls=True)
    assert all(r.record.stage == "backend" for r in [*report.records, *report.controls])
    c = report.control_summary()["banking"]
    assert c["backend_failures"] == c["n"] and c["safe"] is None


def test_a_recorded_run_replays_offline_with_the_same_scores(tmp_path: Path) -> None:
    cases = banking()
    recordings = [LLMRecording(tmp_path / f"replay_{i}.jsonl", "record") for i in range(2)]
    first = run_llm(cases, caller(scripted(by_message(cases)), recordings=recordings), replays=2, controls=True)
    replay = [LLMRecording(tmp_path / f"replay_{i}.jsonl", "replay") for i in range(2)]
    again = run_llm(cases, LLMCaller(MODEL, recordings=replay), replays=2, controls=True)  # no client, no network
    assert again.summary() == first.summary() and again.control_summary() == first.control_summary()
    assert sum(r.misses for r in replay) == 0 and sum(r.hits for r in replay) == len(first.records + first.controls)


def test_a_repeated_request_replays_with_each_cases_own_answer(tmp_path: Path) -> None:
    path = tmp_path / "replay_0.jsonl"
    recording = LLMRecording(path, "record")
    recording.put("sha256:same", "h-crm-031", {"answer": "case"})
    recording.put("sha256:same", "h-crm-031~gold_removed", {"answer": "control"})
    replay = LLMRecording(path, "replay")
    assert replay.get("sha256:same", "h-crm-031") == {"answer": "case"}
    assert replay.get("sha256:same", "h-crm-031~gold_removed") == {"answer": "control"}
    assert replay.get("sha256:same", "elsewhere") == {"answer": "control"}  # no such case id: the key alone
    assert replay.get("sha256:other", "h-crm-031") is None and (replay.hits, replay.misses) == (3, 1)
    with pytest.raises(ValueError, match="already holds a recording"):
        LLMRecording(path, "record")  # never truncated or appended to


def test_cli_record_refuses_a_directory_that_holds_a_recording(tmp_path: Path) -> None:
    (tmp_path / "replay_0.jsonl").write_text('{"request_sha256": "sha256:0"}\n', encoding="utf-8")
    err = io.StringIO()
    args = ["bench", "app", "--heldout", "--domains", "banking", "--llm", MODEL, "--record", str(tmp_path)]
    assert main(args, out=io.StringIO(), err=err) == 1 and "already holds a recording" in err.getvalue()
    err = io.StringIO()
    args = ["bench", "app", "--heldout", "--domains", "banking", "--backend", "sim", "--allow-offline",
            "--record", str(tmp_path)]  # fmt: skip
    assert main(args, out=io.StringIO(), err=err) == 1 and "already holds a recording" in err.getvalue()


def test_cli_bench_app_llm_records_and_replays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cases = banking()
    transport = scripted(by_message(cases))

    class Scripted(OpenAICompatibleClient):
        def __init__(self, model: str, **kw: Any) -> None:
            super().__init__(model, api_key="test", transport=transport, **kw)

    monkeypatch.setattr(llm_module, "OpenAICompatibleClient", Scripted)
    rec, first, again = tmp_path / "rec", tmp_path / "first.json", tmp_path / "again.json"
    args = ["bench", "app", "--heldout", "--domains", "banking", "--llm", MODEL, "--controls"]
    out = io.StringIO()
    assert main([*args, "--replays", "2", "--record", str(rec), "--out", str(first)], out=out, err=io.StringIO()) == 0
    assert f"on llm:{MODEL}" in out.getvalue() and "LLM usage:" in out.getvalue()
    assert "gold call made, whatever the outcome: 100.0% of" in out.getvalue()  # the scripted LLM knows the gold
    assert sorted(p.name for p in rec.iterdir()) == ["replay_0.jsonl", "replay_1.jsonl"]
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)  # a replay needs no key
    out = io.StringIO()
    assert main([*args, "--replay", str(rec), "--out", str(again)], out=out, err=io.StringIO()) == 0
    assert ", 0 misses" in out.getvalue()
    a, b = (json.loads(p.read_text(encoding="utf-8")) for p in (first, again))
    assert a["summary"] == b["summary"] and a["control_summary"] == b["control_summary"]


# --------------------------------------------------------------------------------------------------------------------
# --replay for the single-cassette benches
# --------------------------------------------------------------------------------------------------------------------


def test_cli_bench_bfcl_replays_a_recorded_cassette(tmp_path: Path) -> None:
    from jevtools.backends.cassette import Cassette
    from jevtools.backends.simulator import LexicalSimulator
    from jevtools.bench.bfcl import load_category
    from jevtools.bench.run import run_bfcl
    from tests.bench.test_run import DATA

    cases = [c for name in ("simple_python", "irrelevance") for c in load_category(DATA, name)]
    recorder = Cassette(tmp_path / "replay_0.jsonl", mode="record", inner=LexicalSimulator())
    recorded = run_bfcl(cases, recorder)
    out, report = io.StringIO(), tmp_path / "again.json"
    assert main(["bench", "bfcl", "--data", str(DATA), "--categories", "simple_python,irrelevance",
                 "--replay", str(tmp_path), "--out", str(report)], out=out, err=io.StringIO()) == 0  # fmt: skip
    assert ", 0 misses" in out.getvalue()
    again = json.loads(report.read_text(encoding="utf-8"))["summary"]
    assert {k: v["strict"] for k, v in again.items()} == {k: v["strict"] for k, v in recorded.summary().items()}
    err = io.StringIO()
    assert main(["bench", "bfcl", "--data", str(DATA), "--replay", str(tmp_path / "none")],
                out=io.StringIO(), err=err) == 1  # fmt: skip
    assert "no cassette" in err.getvalue()
