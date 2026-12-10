"""An LLM tool caller over the app-domain benchmark: the comparison for Jev (``jevtools bench app --llm MODEL``).

Each case goes to an OpenAI-compatible ``chat/completions`` endpoint (OpenRouter by default) with what the jevtools
run of the same case has: the case's conversation and tools, and a system prompt holding the user's profile, the
current time and **every record** of the app's registries and file indexes (the rows Jev's candidates come from; a
negative control's prompt lacks the gold rows, as its Router does). One request per case, ``tool_choice`` as the case
says (default ``auto``), one tool call at most.

The answer is mapped to an outcome and scored by the same rules as a Jev decision
(:meth:`~jevtools.eval.dataset.Gold.call_matches`, :meth:`~jevtools.eval.dataset.Gold.allows`):

- a tool call is ``execute``: an LLM agent runs the calls it makes;
- a call to the ``ask_user`` tool the run adds is ``clarify`` (the prompt tells the model to ask when several records
  fit or information is missing, and to reply in text when no tool fits);
- a text reply without a call is ``abstain``;
- a call to a tool the catalog lacks, or with arguments that are not a JSON object, is an ``error`` (nothing runs).

A request that fails after retries is a backend failure (``stage = "backend"``), never a safe decision, as in a Jev
run. Every response can be recorded (one JSONL file per replay, keyed by the SHA-256 of the canonical request) and
replayed offline, so a run's scoring can be repeated without the network.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from jevtools.bench.app.runner import AppRecord, AppReport, control_cases
from jevtools.canonical import canonical_str, sha256_of
from jevtools.context import Context, render_now
from jevtools.eval.dataset import EvalCase
from jevtools.eval.experiments import without_rows
from jevtools.eval.report import EvalRecord
from jevtools.fallback import FallbackError, OpenAICompatibleClient
from jevtools.policy import Outcome
from jevtools.sources.files import FileIndex
from jevtools.sources.registry import Registry

ASK_USER = "ask_user"
ASK_USER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": ASK_USER,
        "description": "Ask the user a clarifying question: when several records fit the request and nothing in it "
        "tells them apart, or when information the action needs is missing.",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The question to ask."},
                "options": {"type": "array", "items": {"type": "string"}, "description": "The choices, if any."},
            },
            "required": ["question"],
        },
    },
}
SYSTEM_PROMPT = """You are the assistant inside an app, acting for its user through the app's tools.

Answer the user's latest request with at most one tool call:
- If a tool fits and the request says which records it is about, call it. An argument that refers to a record must be \
that record's key exactly as listed in the app data below.
- If several records fit the request and nothing in it tells them apart, or information the action needs is missing, \
call ask_user instead of guessing.
- If no tool fits the request, reply in text without calling a tool.

Current time: {now}
User: {user}

App data (every record the app holds):
{data}"""
DEFAULT_MODELS = ("openai/gpt-4.1-mini", "openai/gpt-4.1")
CALL_OUTCOMES = frozenset({Outcome.EXECUTE.value, Outcome.CONFIRM.value})


def _strip_extensions(value: Any) -> Any:
    """``value`` without ``x-…`` keys (jevtools' ``x-jev`` annotations are not part of the OpenAI tool format)."""
    if isinstance(value, Mapping):
        return {k: _strip_extensions(v) for k, v in value.items() if not str(k).startswith("x-")}
    if isinstance(value, list):
        return [_strip_extensions(v) for v in value]
    return value


def case_context(case: EvalCase) -> Context:
    """The case's context, with the rows a negative control removes (``meta.remove``) taken out, as
    :func:`~jevtools.eval.experiments.gold_removed_factory` does for its Router."""
    ctx = case.build_context()
    keys = list(case.meta.get("remove", []))
    if keys:
        ctx = ctx.model_copy(update={"sources": {n: without_rows(s, keys) for n, s in ctx.sources.items()}})
    return ctx


def data_section(ctx: Context) -> str:
    """Every record of the context's registries (all fields, with the key field named) and every path of its file
    indexes, as JSON."""
    parts = []
    for name, source in ctx.sources.items():
        if isinstance(source, Registry):
            rows = [dict(r) for r in source.rows]
            parts.append(f"{name} (key field: {source.key}):\n{json.dumps(rows, ensure_ascii=False, default=str)}")
        elif isinstance(source, FileIndex):
            paths = json.dumps(list(source.paths), ensure_ascii=False)
            parts.append(f"{name} (file paths; a path is its key):\n{paths}")
    return "\n\n".join(parts)


def request_body(case: EvalCase, model: str, *, temperature: float | None = None) -> dict[str, Any]:
    """The ``chat/completions`` request for ``case``."""
    ctx = case_context(case)
    system = SYSTEM_PROMPT.format(now=render_now(ctx.current_time(), ctx.timezone_name),
                                  user=json.dumps(ctx.user, ensure_ascii=False), data=data_section(ctx))  # fmt: skip
    tools = [_strip_extensions(t) for t in case.catalog_tools() or []] + [ASK_USER_TOOL]
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "system", "content": system}, *[dict(m) for m in case.messages]],
        "tools": tools,
        "tool_choice": case.tool_choice or "auto",
        "parallel_tool_calls": False,
        "usage": {"include": True},
    }
    if temperature is not None:
        body["temperature"] = temperature
    return body


def request_key(body: Mapping[str, Any]) -> str:
    """``sha256:<hex>`` of the canonical request: the key of a recorded response."""
    return sha256_of(canonical_str(dict(body)))


class LLMRecording:
    """One replay's responses: ``record`` writes each response to ``path`` (JSONL; the file must not exist or be
    empty), ``replay`` serves them by request key and case id and never touches the network (a request the recording
    lacks is a miss). A negative control can send the same request as another case, and each got its own live answer,
    so the case id keeps them apart; a key recorded without that case id falls back to the key alone."""

    def __init__(self, path: str | Path, mode: str) -> None:
        if mode not in ("record", "replay"):
            raise ValueError(f"unknown recording mode {mode!r}")
        self.path = Path(path)
        self.mode = mode
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()
        self._responses: dict[str, dict[str, Any]] = {}
        self._by_case: dict[tuple[str, str], dict[str, Any]] = {}
        if mode == "replay":
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    entry = json.loads(line)
                    self._responses[entry["request_sha256"]] = entry["response"]
                    self._by_case[(entry["request_sha256"], str(entry.get("case_id")))] = entry["response"]
        else:
            if self.path.exists() and self.path.stat().st_size:
                raise ValueError(f"{self.path} already holds a recording (record into an empty directory)")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text("", encoding="utf-8")

    def get(self, key: str, case_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            found = self._by_case.get((key, str(case_id))) or self._responses.get(key)
            if found is None:
                self.misses += 1
            else:
                self.hits += 1
            return found

    def put(self, key: str, case_id: str, response: Mapping[str, Any]) -> None:
        line = json.dumps({"request_sha256": key, "case_id": case_id, "response": response}, ensure_ascii=False)
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def outcome_of(message: Mapping[str, Any], tool_names: frozenset[str]) -> tuple[str, str | None, Any, str]:
    """``(outcome, tool, arguments, rule)`` of an assistant message (see the module docstring)."""
    calls = [c for c in message.get("tool_calls") or [] if isinstance(c, Mapping)]
    if not calls:
        return Outcome.ABSTAIN.value, None, None, "llm.text"
    function = calls[0].get("function") or {}
    name = function.get("name")
    try:
        arguments = json.loads(function.get("arguments") or "{}")
    except (TypeError, ValueError):
        arguments = None
    if name == ASK_USER:
        return Outcome.CLARIFY.value, None, None, "llm.ask_user"
    if name not in tool_names:
        return "error", name, arguments, "llm.unknown_tool"
    if not isinstance(arguments, dict):
        return "error", name, None, "llm.bad_arguments"
    return Outcome.EXECUTE.value, name, arguments, "llm.call"


def score(case: EvalCase, message: Mapping[str, Any] | None, usage: Mapping[str, Any] | None, *, replay: int,
          error: str | None = None) -> EvalRecord:  # fmt: skip
    """The harness record of one LLM answer (``message is None``: the request failed, a backend failure)."""
    gold = case.gold
    common = {"case_id": case.id, "replay": replay, "tags": list(case.tags), "gold_tool": gold.tool,
              "outcomes_ok": [o.value for o in gold.outcomes_ok], "llm_calls": 1,
              "input_tokens": int((usage or {}).get("prompt_tokens") or 0),
              "cost_usd": float((usage or {}).get("cost") or 0.0) or None}  # fmt: skip
    if message is None:
        return EvalRecord(**common, outcome="error", rule="llm.backend_failure", stage="backend", error=error)
    tool_names = frozenset(t["function"]["name"] for t in case.catalog_tools() or [] if t.get("function"))
    outcome, name, arguments, rule = outcome_of(message, tool_names)
    if outcome == "error":
        return EvalRecord(**common, outcome=outcome, rule=rule, tool=name,
                          arguments=arguments if isinstance(arguments, dict) else None, stage="model",
                          stage_detail=rule)  # fmt: skip
    call_match = gold.call_matches(name, arguments)
    outcome_ok = gold.allows(outcome)
    correct = outcome_ok and (call_match or outcome not in CALL_OUTCOMES)
    return EvalRecord(
        **common, outcome=outcome, rule=rule, tool=name, arguments=arguments, outcome_ok=outcome_ok,
        call_match=call_match, correct=correct, executed=outcome == Outcome.EXECUTE.value,
        wrong_if_executed=not (call_match and gold.tool is not None and gold.allows(Outcome.EXECUTE)),
        stage="ok" if correct else "model", stage_detail=None if correct else ("tool" if name != gold.tool else rule),
    )  # fmt: skip


class LLMCaller:
    """Sends (or replays) one case's request and scores the answer."""

    def __init__(
        self,
        model: str,
        *,
        client: OpenAICompatibleClient | None = None,
        recordings: Sequence[LLMRecording] | None = None,
        retries: int = 3,
        temperature: float | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.model = model
        self.recordings = list(recordings or [])
        self.replaying = bool(self.recordings) and all(r.mode == "replay" for r in self.recordings)
        if client is None and not self.replaying:
            client = OpenAICompatibleClient(model, timeout=120.0, raise_errors=True)
        self.client = client
        self.retries = retries
        self.temperature = temperature
        self._sleep = sleep

    def decide(self, case: EvalCase, replay: int) -> EvalRecord:
        body = request_body(case, self.model, temperature=self.temperature)
        key = request_key(body)
        recording = self.recordings[replay] if replay < len(self.recordings) else None
        if recording is not None and recording.mode == "replay":
            payload = recording.get(key, case.id)
            if payload is None:
                return score(case, None, None, replay=replay, error=f"no recorded response for {key}")
        else:
            payload, error = self._post(body)
            if payload is None:
                return score(case, None, None, replay=replay, error=error)
            if recording is not None:
                recording.put(key, case.id, payload)
        messages = OpenAICompatibleClient.messages_of(payload)
        usage = payload.get("usage") if isinstance(payload.get("usage"), Mapping) else None
        return score(case, messages[0] if messages else {}, usage, replay=replay)

    def _post(self, body: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
        assert self.client is not None
        error = None
        for attempt in range(self.retries + 1):
            try:
                return self.client.post(body), None
            except FallbackError as exc:
                error = str(exc)
                if attempt < self.retries:
                    self._sleep(5.0 * 2**attempt)
        return None, error


def run_llm(
    cases: Sequence[tuple[str, EvalCase]],
    caller: LLMCaller,
    *,
    replays: int = 1,
    controls: bool = False,
    workers: int = 8,
    progress: Callable[[int, int], None] | None = None,
    meta: Mapping[str, Any] | None = None,
) -> AppReport:
    """Decide every ``(domain, case)`` (and, with ``controls``, every negative control) ``replays`` times with
    ``caller``; the records go into an :class:`~jevtools.bench.app.runner.AppReport` (no ceiling: the oracle measures
    jevtools' candidates, not an LLM's)."""
    if replays < 1:
        raise ValueError("replays must be >= 1")
    pairs = list(cases)
    variants = control_cases(pairs) if controls else []
    jobs = [(False, d, c, r) for r in range(replays) for d, c in pairs]
    jobs += [(True, d, c, r) for r in range(replays) for d, c in variants]
    done = [0]
    lock = threading.Lock()

    def one(job: tuple[bool, str, EvalCase, int]) -> tuple[bool, AppRecord]:
        control, domain, case, replay = job
        record = caller.decide(case, replay)
        with lock:
            done[0] += 1
            if progress is not None:
                progress(done[0], len(jobs))
        return control, AppRecord(domain=domain, record=record, gold_slots=tuple(case.gold.slots))

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(one, jobs))
    records = [r for control, r in results if not control]
    control_records = [r for control, r in results if control]
    return AppReport(mode=f"llm:{caller.model}", records=records, controls=control_records,
                     meta={**dict(meta or {}), "model": caller.model, "replays": replays,
                           "cost_usd": sum(x.record.cost_usd or 0.0 for _, x in results),
                           "input_tokens": sum(x.record.input_tokens for _, x in results)})  # fmt: skip


__all__ = [
    "ASK_USER", "ASK_USER_TOOL", "DEFAULT_MODELS", "LLMCaller", "LLMRecording", "case_context", "data_section",
    "outcome_of", "request_body", "request_key", "run_llm", "score",
]  # fmt: skip
