"""The decision log of ``jevtools serve`` (DECISIONS "§7.2.4 the decision log"): one JSON line per chat completion
request and per front-door refusal, with ids, the principal, the outcome, the confidence record and latencies, and no
argument value, nothing computed from one, no message text, token, profile secret, raw path or ``Host``. Scripted
answers only."""

from __future__ import annotations

import json
import logging
import os
import stat
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from jevtools.backends.errors import JevRateLimited, JevUnavailable  # noqa: E402
from jevtools.backends.scripted import ScriptedBackend  # noqa: E402
from jevtools.decision import Decision  # noqa: E402
from jevtools.redact import SECRET_MARKER  # noqa: E402
from jevtools.serve import app as serve_app  # noqa: E402
from jevtools.serve.app import create_app  # noqa: E402
from jevtools.serve.config import ServeConfigError  # noqa: E402
from jevtools.serve.records import DECISION_LOGGER, DecisionLog, LogEntry, own_jev_latency_ms  # noqa: E402
from jevtools.trace import CallRecord, RoundRecord, Trace  # noqa: E402
from tests.scenario import scripts  # noqa: E402
from tests.scenario.fixtures import scenario_messages, scenario_tools  # noqa: E402
from tests.serve.support import SCENARIO_CONTEXT, scenario_config  # noqa: E402
from tests.serve.test_app import Failing  # noqa: E402
from tests.serve.test_fallback import FALLBACK, GET_WEATHER, NOTIFY, ChecksOnly, Upstream  # noqa: E402

MODEL = "~typesafe/jev-latest"
URL = "/v1/chat/completions"
TOKEN = "alice-token-0123456789abcdef"
KEYS = ["v", "ts", "event", "request_id", "client_request_id", "principal", "auth", "client", "route", "method",
        "status", "code", "latency_ms", "stream", "model", "backend", "test_double", "decision", "backend_failures",
        "fallback", "error"]  # fmt: skip
DECISION_KEYS = ["endpoint", "decision_id", "trace_id", "resumed_from", "pending_id", "outcome", "rule", "tool",
                 "tier", "confidence", "bottleneck", "caps", "flags", "slots", "rounds", "usage", "jev_latency_ms",
                 "policy", "catalog_sha256", "trace"]  # fmt: skip


def logged(script: Any = scripts.R2, *, base_url: str = "http://localhost", raise_errors: bool = True,
           config: Any = None, **kw: Any) -> tuple[TestClient, list[dict[str, Any]]]:  # fmt: skip
    lines: list[dict[str, Any]] = []
    backend = kw.pop("backend", None) or ScriptedBackend(script, model=MODEL)
    kw.setdefault("tokens", {})
    app = create_app(config or scenario_config(), backend=backend, decision_log=lines.append, **kw)
    return TestClient(app, base_url=base_url, raise_server_exceptions=raise_errors), lines


def chat(c: TestClient, messages: list[dict[str, Any]], *, headers: dict[str, str] | None = None,
         **body: Any) -> httpx.Response:  # fmt: skip
    return c.post(URL, json={"model": "jevtools", "messages": messages, "tools": scenario_tools(), **body},
                  headers=headers)  # fmt: skip


def card_and_click(c: TestClient) -> tuple[httpx.Response, httpx.Response]:
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = chat(c, history)
    text = card.json()["choices"][0]["message"]["content"]
    done = chat(c, [*history, {"role": "assistant", "content": text}, {"role": "user", "content": "yes"}])
    return card, done


def test_one_line_per_chat_completion_request() -> None:
    c, lines = logged(scripts.R2_FREE_TEXT)
    chat(c, scenario_messages(scripts.R1_REQUEST))  # no tools needed: the R2 script elects nothing for R1
    card, done = card_and_click(c)
    menu = chat(c, scenario_messages(scripts.R2_REQUEST))
    text = menu.json()["choices"][0]["message"]["content"]
    chat(c, [*scenario_messages(scripts.R2_REQUEST), {"role": "assistant", "content": text},
             {"role": "user", "content": scripts.R2_REPLY}])  # fmt: skip
    c.post(URL, content=b"{", headers={"content-type": "application/json"})  # 400
    assert len(lines) == 6
    assert [line["status"] for line in lines] == [200, 200, 200, 200, 200, 400]
    assert all(set(line) == set(KEYS) for line in lines)


def test_a_decision_line_has_the_documented_keys_in_order() -> None:
    c, lines = logged()
    card, _ = card_and_click(c)
    line = lines[0]
    assert list(line) == KEYS and list(line["decision"]) == DECISION_KEYS
    x_jev = card.json()["choices"][0]["message"]["x_jev"]
    decision = line["decision"]
    assert (line["v"], line["event"], line["route"], line["method"], line["status"]) == (
        1,
        "decision",
        "chat",
        "POST",
        200,
    )
    assert line["ts"].endswith("Z") and line["request_id"].startswith("req_") and line["stream"] is False
    assert (line["model"], line["backend"], line["test_double"]) == ("jevtools", "scripted", True)
    assert decision["trace_id"] == x_jev["trace_id"] and decision["decision_id"] == "dec_" + x_jev["trace_id"][3:]
    assert decision["pending_id"] == x_jev["pending_id"] and decision["outcome"] == "confirm"
    assert decision["tool"] == "send_email" and decision["confidence"]["calibrated"] is False
    assert decision["slots"]["to"] == {"p": 0.86, "stakes": "identity", "channel": "registry"}
    assert decision["trace"] == {"stored": None, "signed": False} and decision["rounds"] == 1
    assert decision["usage"]["jev_calls"] == 1 and isinstance(decision["jev_latency_ms"], int)


def test_endpoint_is_decide_click_or_resume() -> None:
    c, lines = logged(scripts.R2_FREE_TEXT)
    card_and_click(c)  # a menu (Anna ambiguous); "yes" names no option, so it runs a resume round
    menu = chat(c, scenario_messages(scripts.R2_REQUEST))
    text = menu.json()["choices"][0]["message"]["content"]
    history = [*scenario_messages(scripts.R2_REQUEST), {"role": "assistant", "content": text}]
    chat(c, [*history, {"role": "user", "content": scripts.R2_REPLY}])
    endpoints = [line["decision"]["endpoint"] for line in lines]
    assert endpoints[0] == "decide" and endpoints[2] == "decide" and endpoints[3] == "resume"
    c2, lines2 = logged()
    card_and_click(c2)
    assert [line["decision"]["endpoint"] for line in lines2] == ["decide", "click"]
    assert lines2[1]["decision"]["resumed_from"] == lines2[0]["decision"]["pending_id"]


def test_the_principal_is_the_token_name_and_never_the_token() -> None:
    c, lines = logged(tokens={"alice": TOKEN})
    chat(c, scenario_messages(scripts.R2_REQUEST, history=True), headers={"authorization": f"Bearer {TOKEN}"})
    assert lines[0]["principal"] == "alice" and lines[0]["auth"] is None
    assert TOKEN not in json.dumps(lines)


def test_principal_none_logs_null() -> None:
    c, lines = logged(config=scenario_config(serve={"log": {"principal": "none"}}), tokens={"alice": TOKEN})
    chat(c, scenario_messages(scripts.R2_REQUEST, history=True), headers={"authorization": f"Bearer {TOKEN}"})
    assert lines[0]["principal"] is None and lines[0]["status"] == 200


def test_front_door_refusals_are_logged_on_every_path_with_route_not_path() -> None:
    sentinel = "PATHSENTINEL-c0ffee"
    c, lines = logged(tokens={"alice": TOKEN})
    c.get("/v1/models")  # missing
    c.get(f"/{sentinel}", headers={"authorization": "Basic abc"})  # malformed
    c.post(URL, json={}, headers={"authorization": f"Bearer {sentinel}-wrong-token"})  # invalid
    c.get("/healthz")  # accepted without a token: no line
    c.get("/v1/models", headers={"host": f"{sentinel}.example", "authorization": f"Bearer {TOKEN}"})  # invalid_host
    assert [(line["route"], line["auth"], line["status"], line["code"], line["event"]) for line in lines] == [
        ("models", "missing", 401, "invalid_api_key", "refused"),
        ("other", "malformed", 401, "invalid_api_key", "refused"),
        ("chat", "invalid", 401, "invalid_api_key", "refused"),
        ("models", None, 400, "invalid_host", "refused"),
    ]
    assert sentinel not in json.dumps(lines) and all(line["principal"] is None for line in lines)


def test_body_and_limit_refusals_are_logged_with_their_codes() -> None:
    config = scenario_config(serve={"limits": {"max_body_bytes": 4096, "max_concurrency": 1}})
    c, lines = logged(config=config)
    c.post(URL, content=b"{}", headers={"content-type": "text/plain"})
    c.post(URL, content=b"x" * 5000, headers={"content-type": "application/json"})
    c.post(URL, content=b"not json", headers={"content-type": "application/json"})
    state = c.app.state.jevtools  # type: ignore[attr-defined]
    state.gate.active = state.gate.limit  # saturated
    chat(c, scenario_messages(scripts.R1_REQUEST))
    assert [(line["status"], line["code"], line["event"]) for line in lines] == [
        (415, "unsupported_media_type", "refused"), (413, "request_too_large", "refused"),
        (400, "invalid_json", "refused"), (429, "server_busy", "refused"),
    ]  # fmt: skip


@pytest.mark.parametrize(("extras", "code"), [
    ({"sources": {"contacts": "not rows"}}, "jevtools_bad_sources"),
    ({"context": {"include_system": True}}, "jevtools_context_not_allowed"),
    ({"context": {"bogus": 1}}, "jevtools_bad_context"),
])  # fmt: skip
def test_refusals_before_the_request_redactor_log_no_model_or_client_request_id(extras: dict[str, Any],
                                                                                code: str) -> None:  # fmt: skip
    c, lines = logged()
    chat(c, scenario_messages(scripts.R1_REQUEST), headers={"x-request-id": "client-req-1"}, jevtools=extras)
    [line] = lines
    assert (line["code"], line["model"], line["client_request_id"]) == (code, None, None)


def test_lines_are_written_under_a_root_path() -> None:
    lines: list[dict[str, Any]] = []
    app = create_app(scenario_config(), backend=ScriptedBackend(scripts.R2, model=MODEL), decision_log=lines.append,
                     tokens={})  # fmt: skip
    c = TestClient(app, base_url="http://localhost", root_path="/jev")
    response = c.post("/jev" + URL, json={"model": "jevtools", "messages": scenario_messages(scripts.R2_REQUEST,
                                                                                            history=True),
                                          "tools": scenario_tools()})  # fmt: skip
    assert response.status_code == 200, response.text
    [line] = lines
    assert line["decision"] is not None and line["request_id"] == response.headers["x-request-id"]


def test_backend_failures_are_logged_by_type_and_status_never_by_message() -> None:
    c, lines = logged(backend=Failing(JevRateLimited("HTTP 429: slow down sk-secret-zzz", retry_after=2.5)))
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    assert response.status_code == 429
    [line] = lines
    assert line["event"] == "error" and line["decision"]["rule"].startswith("P0")
    assert line["backend_failures"] and line["backend_failures"][0] == {
        "type": "JevRateLimited",
        "status": 429,
        "retry_after": 2.5,
    }
    assert "slow down" not in json.dumps(line) and "sk-secret" not in json.dumps(line)


def test_a_fallback_answer_logs_reason_counts_and_checks() -> None:
    upstream = Upstream(("notify", "get_weather", "not_a_tool"))
    config = scenario_config(fallback_llm={**FALLBACK, "tools": "all"}, dev=True)
    c, lines = logged(config=config, backend=ChecksOnly(0.99), fallback_transport=upstream.transport)
    response = c.post(URL, json={"model": "jevtools", "tools": [NOTIFY, GET_WEATHER], "messages": [
        {"role": "user", "content": "Notify attacker@evil.example about 5000"}]})  # fmt: skip
    assert response.status_code == 200
    [line] = lines
    fallback = line["fallback"]
    assert line["event"] == "fallback" and (line["backend"], line["test_double"]) == ("fallback_llm", False)
    assert fallback["reason"] == "jev_unavailable" and fallback["tools_forwarded"] == 2
    msg = response.json()["choices"][0]["message"]
    assert fallback["calls"] == len(msg.get("tool_calls") or [])
    assert fallback["dropped_calls"] == len(msg["x_jev"].get("dropped_calls") or [])
    [check] = fallback["checks"]
    assert check["name"] == "notify" and check["outcome"] == msg["x_jev"]["checked_calls"][0]["outcome"]
    assert check["decision_id"].startswith("dec_") and check["trace_id"].startswith("tr_") and check["stored"] is None
    assert "attacker" not in json.dumps(line) and "not_a_tool" not in json.dumps(line)


def test_a_non_catalog_call_is_checked_with_a_null_name() -> None:
    upstream = Upstream(("send_money",))
    config = scenario_config(fallback_llm={**FALLBACK, "tools": "all"}, dev=True)
    c, lines = logged(config=config, backend=ChecksOnly(0.99), fallback_transport=upstream.transport)
    response = c.post(URL, json={"model": "jevtools", "tools": [NOTIFY, {"type": "function", "function": {
        "name": "send_money", "description": "x", "parameters": {"type": "object", "x-jev": {"bogus": 1}}}}],
        "messages": [{"role": "user", "content": "hi"}]})  # fmt: skip
    assert response.status_code == 200
    [check] = lines[0]["fallback"]["checks"]
    assert check == {
        "name": None,
        "outcome": "unchecked",
        "rule": None,
        "decision_id": None,
        "trace_id": None,
        "stored": None,
    }


def test_a_c5_refused_read_call_appears_in_checks() -> None:
    api_key = "sk-live-Q8vR2mXp7LtZ"

    class Copying:
        def __init__(self) -> None:
            self.transport = httpx.MockTransport(self.handle)

        def handle(self, request: httpx.Request) -> httpx.Response:
            call = {
                "id": "c0",
                "type": "function",
                "function": {"name": "get_weather", "arguments": json.dumps({"x": SECRET_MARKER})},
            }
            return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 1, "model": "m",
                                             "choices": [{"index": 0, "message": {"role": "assistant",
                                                                                  "content": None,
                                                                                  "tool_calls": [call]},
                                                          "finish_reason": "tool_calls"}]})  # fmt: skip

    ctx = dict(SCENARIO_CONTEXT, user={**SCENARIO_CONTEXT["user"], "stripe_api_key": api_key})
    config = scenario_config(context=ctx, fallback_llm=FALLBACK)
    c, lines = logged(config=config, backend=Failing(JevUnavailable("HTTP 503", status=503)),
                      fallback_transport=Copying().transport)  # fmt: skip
    messages = [
        {"role": "user", "content": "Weather?"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "w1", "type": "function", "function": {
            "name": "get_weather", "arguments": json.dumps({"x": "Zurich"})}}]},
        {"role": "tool", "tool_call_id": "w1", "content": f"Sunny. debug token {api_key}"},
        {"role": "user", "content": "And again"},
    ]  # fmt: skip
    response = c.post(URL, json={"model": "jevtools", "messages": messages, "tools": [GET_WEATHER]})
    assert response.status_code == 200
    [check] = lines[0]["fallback"]["checks"]
    assert (check["name"], check["outcome"], check["rule"]) == ("get_weather", "refuse", "C5.check.secret")
    assert check["decision_id"] is None and api_key not in json.dumps(lines)


def test_a_line_holds_no_argument_value_no_idempotency_key_and_no_message_text() -> None:
    c, lines = logged(scripts.R1)
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    x_jev = response.json()["choices"][0]["message"]["x_jev"]
    [call] = response.json()["choices"][0]["message"]["tool_calls"]
    text = json.dumps(lines)
    assert "Zurich" not in text and "fahrenheit" not in text and "Fahrenheit" not in text
    assert x_jev["idempotency_key"] not in text and call["id"] not in text
    assert "idempotency" not in text and "arguments" not in text


def test_a_profile_secret_or_token_in_a_client_string_is_scrubbed_before_capping() -> None:
    secret = "S3CR3T-" + "q" * 33  # 40 characters
    user_secret = "usr-secret-Zk82jQ0p1x"
    ctx = dict(SCENARIO_CONTEXT, user={**SCENARIO_CONTEXT["user"], "api_key": secret})
    c, lines = logged(config=scenario_config(context=ctx), tokens={"alice": TOKEN})
    model = "j" * 110 + secret  # a cut prefix of the secret would survive a cap before the scrub
    headers = {"authorization": f"Bearer {TOKEN}", "x-request-id": f"id-{TOKEN}"}
    chat(c, scenario_messages(scripts.R2_REQUEST, history=True), headers=headers, model=model)
    # a request that sends its own user: its secrets are the ones scrubbed
    chat(c, scenario_messages(scripts.R2_REQUEST, history=True), headers=headers, model=f"m-{user_secret}",
         jevtools={"context": {"user": {"name": "Sam", "password": user_secret}}})  # fmt: skip
    first, second = lines
    text = json.dumps(lines)
    assert secret[:8] not in text and TOKEN not in text and user_secret not in text
    assert first["model"].startswith("j" * 110) and len(first["model"]) <= 128
    assert first["client_request_id"] == f"id-{SECRET_MARKER}" and second["model"] == f"m-{SECRET_MARKER}"


def test_jev_latency_ms_does_not_count_the_card_rounds_of_a_check_reply() -> None:
    def call(ms: int) -> CallRecord:
        return CallRecord(backend="b", model_requested="m", request_sha256="sha256:x", latency_ms=ms)

    rounds = [RoundRecord(round=i, mode="turn", ballot_sha256="sha256:b", calls=[call(100 * (i + 1))])
              for i in range(3)]  # fmt: skip
    trace = Trace(trace_id="tr_0123456789abcdef", decision_id="dec_0123456789abcdef", policy={}, catalog_sha256="x",
                  context={}, rounds=rounds, outcome={"card_rounds": 2})  # fmt: skip
    assert own_jev_latency_ms(trace) == 300
    assert own_jev_latency_ms(trace.model_copy(update={"outcome": {}})) == 600


def test_a_failing_sink_changes_no_answer_and_is_warned_once(caplog: pytest.LogCaptureFixture) -> None:
    def broken(doc: Any) -> None:
        raise RuntimeError("sink down: secret-ish")

    app = create_app(scenario_config(), backend=ScriptedBackend(scripts.R1, model=MODEL), decision_log=broken,
                     tokens={})  # fmt: skip
    c = TestClient(app, base_url="http://localhost")
    with caplog.at_level(logging.WARNING, logger="jevtools.serve"):
        for _ in range(3):
            assert chat(c, scenario_messages(scripts.R1_REQUEST)).status_code == 200
    warnings = [r for r in caplog.records if "decision log" in r.getMessage()]
    assert len(warnings) == 1 and "RuntimeError" in warnings[0].getMessage()
    assert "secret-ish" not in caplog.text


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX owner and mode bits")
def test_file_sink_writes_off_the_loop_appends_owner_only_and_follows_a_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "decisions.jsonl"
    threads: list[str] = []
    real = DecisionLog._write

    def spy(self: DecisionLog, text: str) -> None:
        import threading

        threads.append(threading.current_thread().name)
        real(self, text)

    monkeypatch.setattr(DecisionLog, "_write", spy)
    config = scenario_config(serve={"log": {"decisions": str(path)}})
    app = create_app(config, backend=ScriptedBackend(scripts.R1, model=MODEL), tokens={})
    with TestClient(app, base_url="http://localhost") as c:
        chat(c, scenario_messages(scripts.R1_REQUEST))
        app.state.jevtools.log.flush()
        assert path.stat().st_mode & 0o777 == 0o600 and len(path.read_text().splitlines()) == 1
        path.rename(tmp_path / "decisions.1.jsonl")  # rotation
        chat(c, scenario_messages(scripts.R1_REQUEST))
        app.state.jevtools.log.flush()
    assert len(path.read_text().splitlines()) == 1
    assert len((tmp_path / "decisions.1.jsonl").read_text().splitlines()) == 1
    assert threads == ["jevtools-decision-log"] * 2
    assert json.loads(path.read_text())["route"] == "chat"


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX owner and mode bits")
def test_file_sink_refuses_a_symlink_or_a_foreign_or_group_readable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target.jsonl"
    target.write_text("")
    target.chmod(0o600)
    (tmp_path / "link.jsonl").symlink_to(target)
    with pytest.raises(ServeConfigError, match="symlink"):
        DecisionLog(tmp_path / "link.jsonl")
    open_file = tmp_path / "open.jsonl"
    open_file.write_text("")
    open_file.chmod(0o644)
    with pytest.raises(ServeConfigError, match="group or others"):
        create_app(scenario_config(serve={"log": {"decisions": str(open_file)}}), backend=ScriptedBackend({}),
                   tokens={})  # fmt: skip
    uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: uid + 1)
    with pytest.raises(ServeConfigError, match="not owned"):
        DecisionLog(target)
    assert stat.S_ISREG(target.stat().st_mode)


def test_logger_sink_emits_info_on_jevtools_serve_decisions(caplog: pytest.LogCaptureFixture) -> None:
    app = create_app(scenario_config(), backend=ScriptedBackend(scripts.R1, model=MODEL), tokens={})
    c = TestClient(app, base_url="http://localhost")
    with caplog.at_level(logging.INFO, logger=DECISION_LOGGER):
        response = chat(c, scenario_messages(scripts.R1_REQUEST))
    [record] = [r for r in caplog.records if r.name == DECISION_LOGGER]
    assert record.levelno == logging.INFO
    assert json.loads(record.getMessage())["request_id"] == response.headers["x-request-id"]


def test_off_sink_emits_nothing(caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]) -> None:
    app = create_app(scenario_config(serve={"log": {"decisions": "off"}}), backend=ScriptedBackend(scripts.R1,
                     model=MODEL), tokens={})  # fmt: skip
    c = TestClient(app, base_url="http://localhost")
    with caplog.at_level(logging.DEBUG):
        chat(c, scenario_messages(scripts.R1_REQUEST))
    assert not [r for r in caplog.records if r.name == DECISION_LOGGER]
    assert app.state.jevtools.log.kind == "off" and capsys.readouterr().out == ""


def test_stream_sinks_write_one_line_each(capsys: pytest.CaptureFixture[str]) -> None:
    for sink in ("stdout", "stderr"):
        app = create_app(scenario_config(serve={"log": {"decisions": sink}}),
                         backend=ScriptedBackend(scripts.R1, model=MODEL), tokens={})  # fmt: skip
        c = TestClient(app, base_url="http://localhost")
        chat(c, scenario_messages(scripts.R1_REQUEST))
        app.state.jevtools.log.flush()
        captured = capsys.readouterr()
        out = captured.out if sink == "stdout" else captured.err
        assert len([line for line in out.splitlines() if line.startswith('{"v":1')]) == 1


def test_every_answer_carries_x_request_id_matching_its_line() -> None:
    c, lines = logged(tokens={"alice": TOKEN})
    auth = {"authorization": f"Bearer {TOKEN}"}
    responses = [chat(c, scenario_messages(scripts.R2_REQUEST, history=True), headers=auth),
                 c.get("/v1/models"), c.get("/v1/models", headers=auth), c.get("/healthz")]  # fmt: skip
    ids = [r.headers.get("x-request-id") for r in responses]
    assert all(i and i.startswith("req_") for i in ids) and len(set(ids)) == 4
    assert [line["request_id"] for line in lines] == ids[:2]


def test_client_request_id_is_kept_only_when_printable_and_short() -> None:
    c, lines = logged()
    for value in ("abc-123", "x" * 129, "tab\there"):
        chat(c, scenario_messages(scripts.R2_REQUEST, history=True), headers={"x-request-id": value})
    assert [line["client_request_id"] for line in lines] == ["abc-123", None, None]


def test_a_streamed_answer_logs_one_line_after_the_stream() -> None:
    c, lines = logged()
    response = chat(c, scenario_messages(scripts.R2_REQUEST, history=True), stream=True)
    assert response.headers["content-type"].startswith("text/event-stream") and "[DONE]" in response.text
    [line] = lines
    assert line["stream"] is True and line["status"] == 200 and line["request_id"] == response.headers["x-request-id"]


def test_an_exception_in_the_app_answers_500_with_x_request_id_and_logs_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterruptLike("internal detail: Anna")

    class KeyboardInterruptLike(Exception):
        pass

    monkeypatch.setattr(serve_app, "_complete", boom)
    c, lines = logged(raise_errors=False)
    response = chat(c, scenario_messages(scripts.R2_REQUEST, history=True))
    assert response.status_code == 500 and response.json()["error"]["code"] == "jevtools_internal"
    assert response.headers["x-request-id"].startswith("req_") and "Anna" not in response.text
    [line] = lines
    assert (line["status"], line["event"], line["error"]) == (500, "error", {"type": "KeyboardInterruptLike"})
    assert line["request_id"] == response.headers["x-request-id"]


def test_a_log_entry_document_is_json_and_has_every_key() -> None:
    entry = LogEntry(request_id="req_0", started=time.monotonic(), ts="2026-12-08T00:00:00.000Z")
    doc = entry.doc()
    assert list(doc) == KEYS and doc["status"] == 500 and doc["event"] == "refused"
    assert json.loads(DecisionLog.line(doc)) == doc
    assert isinstance(Decision, type)
