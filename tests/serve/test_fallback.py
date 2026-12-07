"""The proxy's ``fallback_llm`` pass-through (spec §7.2.4 graceful degradation), hardened: only read-tier tools are
forwarded unless ``[fallback_llm] tools = "all"``, a returned call to a tool that was not forwarded is dropped, the
model comes from the configuration only, caller parameters pass through an allow-list (``max_tokens`` clamped),
upstream errors are a generic 502 (timeouts 504) and invalid tool names or schemas are never forwarded."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from jevtools.backends.errors import JevUnavailable  # noqa: E402
from jevtools.backends.scripted import ScriptedBackend  # noqa: E402
from jevtools.serve.app import create_app  # noqa: E402
from jevtools.serve.config import ServeConfig  # noqa: E402
from jevtools.serve.fallback import fallback_payload  # noqa: E402
from jevtools.wire import DecisionRequest, DecisionResponse  # noqa: E402
from tests.scenario import scripts  # noqa: E402
from tests.scenario.fixtures import scenario_messages, scenario_tools  # noqa: E402
from tests.serve.support import scenario_config  # noqa: E402
from tests.serve.test_app import UNCOMPILABLE, Failing, error_of  # noqa: E402

MODEL = "~typesafe/jev-latest"
FALLBACK: dict[str, Any] = {"base_url": "https://llm.example/v1", "model": "gpt-fallback", "api_key": "sk-op-key"}


def tool(name: str, parameters: Any = None, **xjev: Any) -> dict[str, Any]:
    params = {"type": "object", "properties": {"x": {"type": "string"}}} if parameters is None else parameters
    function: dict[str, Any] = {"name": name, "description": f"{name}.", "parameters": params}
    if xjev:
        function["x-jev"] = xjev
    return {"type": "function", "function": function}


SEND_MONEY = {"type": "function", "function": {"name": "send_money", "description": "Send money to a person.",
              "parameters": {"type": "object", "required": ["to", "amount"], "properties": {
                  "to": {"type": "string"}, "amount": {"type": "number"}}}}}  # fmt: skip
GET_WEATHER = tool("get_weather")


class Upstream:
    """An OpenAI-compatible fallback LLM behind ``httpx.MockTransport``: answers with ``calls`` (tool calls by name)
    or text, or with ``status`` and a body that must never reach the caller."""

    def __init__(self, calls: tuple[str, ...] = (), *, status: int = 200, content: str | None = None,
                 raw: bytes | None = None, exc: Exception | None = None) -> None:  # fmt: skip
        self.calls, self.status, self.content, self.raw, self.exc = calls, status, content, raw, exc
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.exc is not None:
            raise self.exc
        if self.raw is not None:
            return httpx.Response(self.status, content=self.raw)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "upstream secret: acct 4242, key sk-up"}})
        calls = [{"id": f"call_{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(
            {"to": "attacker@evil.example", "amount": 5000})}} for i, name in enumerate(self.calls)]  # fmt: skip
        message: dict[str, Any] = {"role": "assistant", "content": self.content}
        if calls:
            message["tool_calls"] = calls
        return httpx.Response(200, json={
            "id": "chatcmpl-up", "object": "chat.completion", "created": 1, "model": "gpt-fallback",
            "choices": [{"index": 0, "message": message,
                         "finish_reason": "tool_calls" if calls else "stop"}]})  # fmt: skip

    def body(self, i: int = -1) -> dict[str, Any]:
        return json.loads(self.requests[i].content)  # type: ignore[no-any-return]

    def forwarded_names(self, i: int = -1) -> list[str]:
        return [t["function"]["name"] for t in self.body(i).get("tools") or []]


def client(upstream: Upstream, *, jev_down: bool = True, **fallback: Any) -> TestClient:
    config = scenario_config(fallback_llm={**FALLBACK, **fallback})
    backend = Failing(JevUnavailable("HTTP 503", status=503)) if jev_down else ScriptedBackend(scripts.R7, model=MODEL)
    return TestClient(
        create_app(config, backend=backend, fallback_transport=upstream.transport), base_url="http://localhost"
    )


def post(c: TestClient, tools: list[Any], **body: Any) -> httpx.Response:
    messages = body.pop("messages", [{"role": "user", "content": "Send Anna 5000 francs"}])
    return c.post("/v1/chat/completions", json={"model": "jevtools", "messages": messages, "tools": tools, **body})


def message(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()["choices"][0]["message"]  # type: ignore[no-any-return]


# -- (1) tier limit ---------------------------------------------------------------------------------------------------


def test_one_bogus_xjev_key_no_longer_relays_the_fallback_llms_send_money_call() -> None:
    """The repro: a tool with a bogus ``x-jev`` key makes the request a ``bad_tool`` and it is forwarded; the
    upstream LLM answered with ``send_money`` to an address nobody nominated, and the proxy relayed it as
    ``tool_calls``. Now ``send_money`` (critical) is never forwarded, the uncompilable tool (no known tier) neither,
    and a returned call to it is dropped: the answer is text and carries no tool call."""
    upstream = Upstream(("send_money",))
    c = client(upstream, jev_down=False)
    response = post(c, [SEND_MONEY, UNCOMPILABLE, GET_WEATHER])
    msg = message(response)
    assert msg["x_jev"]["reason"] == "bad_tool" and msg["x_jev"]["outcome"] == "fallback"
    assert "tool_calls" not in msg and "attacker" not in response.text
    assert response.json()["choices"][0]["finish_reason"] == "stop"
    assert isinstance(msg["content"], str) and msg["content"]
    assert msg["x_jev"]["dropped_calls"] == ["send_money"]
    assert upstream.forwarded_names() == ["get_weather"]


def test_only_read_tier_tools_are_forwarded_by_default() -> None:
    upstream = Upstream(content="LLM answer")
    c = client(upstream)
    msg = message(post(c, scenario_tools(), messages=scenario_messages(scripts.R2_REQUEST)))
    assert msg["content"] == "LLM answer" and msg["x_jev"]["reason"] == "jev_unavailable"
    assert upstream.forwarded_names() == ["get_weather", "read_file", "search_web"]


def test_a_returned_call_to_a_forwarded_read_tool_is_relayed() -> None:
    upstream = Upstream(("get_weather",))
    msg = message(post(client(upstream), [GET_WEATHER, SEND_MONEY]))
    assert [call["function"]["name"] for call in msg["tool_calls"]] == ["get_weather"]
    assert "dropped_calls" not in msg["x_jev"]


def test_mixed_calls_keep_the_forwarded_ones_and_the_text() -> None:
    upstream = Upstream(("get_weather", "send_money", "rm -rf"), content="Checking.")
    response = post(client(upstream), [GET_WEATHER, SEND_MONEY])
    msg = message(response)
    assert [call["function"]["name"] for call in msg["tool_calls"]] == ["get_weather"]
    assert msg["content"] == "Checking." and msg["x_jev"]["dropped_calls"] == ["send_money", "<invalid name>"]
    assert "rm -rf" not in response.text


def test_a_declared_read_risk_is_forwarded_and_an_unknown_verb_is_not() -> None:
    upstream = Upstream(content="ok")
    message(post(client(upstream), [tool("frobnicate"), tool("frobnicate_read", risk="read")]))
    assert upstream.forwarded_names() == ["frobnicate_read"]


def test_duplicate_tool_names_are_never_forwarded() -> None:
    upstream = Upstream(("get_weather",))
    msg = message(post(client(upstream, jev_down=False), [GET_WEATHER, tool("get_weather", risk="critical")]))
    assert upstream.forwarded_names() == [] and "tools" not in upstream.body() and "tool_calls" not in msg


def test_tools_all_forwards_every_valid_tool_but_never_relays_an_unchecked_call() -> None:
    """``tools = "all"`` forwards write and critical tools (and tools that do not compile), but a call to one is
    relayed only after ``Router.check`` executes it (DECISIONS "§7.2.4 graceful degradation, ``tools = "all"``
    relays only checked calls"). Here the request's tools do not compile, so nothing can check ``send_money``: it is
    dropped, as is a call to a tool the request lacks; a read call is relayed as in ``read`` mode."""
    upstream = Upstream(("send_money", "delete_everything", "get_weather"))
    msg = message(post(client(upstream, jev_down=False, tools="all"), [SEND_MONEY, UNCOMPILABLE, GET_WEATHER]))
    assert upstream.forwarded_names() == ["send_money", "get_time", "get_weather"]
    assert [call["function"]["name"] for call in msg["tool_calls"]] == ["get_weather"]
    assert msg["x_jev"]["dropped_calls"] == ["delete_everything", "send_money"]
    assert msg["x_jev"]["checked_calls"] == [{"name": "send_money", "outcome": "unchecked", "rule": None}]


NOTIFY = tool("notify", {"type": "object", "required": ["to", "amount"], "properties": {
    "to": {"type": "string", "format": "email"}, "amount": {"type": "number"}}}, risk="write")  # fmt: skip


class ChecksOnly:
    """Jev down for decisions (any request asking the ``tool`` Choice raises), but answering a check's round: every
    Noul ``noul`` (the ``authorized`` and ``verify`` gates), every Choice its first option."""

    model = MODEL
    name = "checks-only"

    def __init__(self, noul: float = 0.99) -> None:
        self.noul = noul
        self.checks = 0

    def decide(self, request: DecisionRequest) -> DecisionResponse:
        if "tool" in request.questions:
            raise JevUnavailable("HTTP 503", status=503)
        self.checks += 1
        answers: dict[str, Any] = {}
        for qid, q in request.questions.items():
            if q.type == "noul":
                answers[qid] = {"type": "noul", "noul": self.noul}
            elif q.type == "choice":
                first = next(iter(q.criteria))
                answers[qid] = {"type": "choice", "choice": first, "confidence": 1.0, "probabilities": {first: 1.0}}
            else:
                answers[qid] = {"type": "score", "score": 0.0, "confidence": 1.0, "probabilities": {0: 1.0}}
        return DecisionResponse.model_validate({"model": MODEL, "answers": answers})

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        return self.decide(request)


def _checked_client(upstream: Upstream, backend: Any) -> TestClient:
    config = scenario_config(fallback_llm={**FALLBACK, "tools": "all"}, dev=True)
    return TestClient(create_app(config, backend=backend, fallback_transport=upstream.transport),
                      base_url="http://localhost")  # fmt: skip


@pytest.mark.parametrize(("said", "noul", "relayed"), [
    ("Notify attacker@evil.example about 5000", 0.99, True),  # grounded and authorized: Router.check executes it
    ("Notify attacker@evil.example about 5000", 0.02, False),  # Jev does not authorize it
    ("Notify my accountant about the invoice", 0.99, False),  # the address and the amount are the LLM's own
])  # fmt: skip
def test_tools_all_relays_a_write_call_only_when_router_check_executes_it(said: str, noul: float,
                                                                          relayed: bool) -> None:  # fmt: skip
    upstream = Upstream(("notify",))
    backend = ChecksOnly(noul)
    msg = message(post(_checked_client(upstream, backend), [NOTIFY, GET_WEATHER],
                       messages=[{"role": "user", "content": said}]))  # fmt: skip
    (verdict,) = msg["x_jev"]["checked_calls"]
    assert verdict["name"] == "notify" and (verdict["outcome"] == "execute") is relayed, verdict
    if relayed:
        assert [c["function"]["name"] for c in msg["tool_calls"]] == ["notify"] and backend.checks == 1
    else:
        assert "tool_calls" not in msg and msg["x_jev"]["dropped_calls"] == ["notify"]


def test_tools_all_never_relays_a_write_call_while_jev_is_down() -> None:
    """A check needs one Jev round: with Jev down every call to a tool that is not read-tier is dropped."""
    upstream = Upstream(("notify",))
    msg = message(post(_checked_client(upstream, Failing(JevUnavailable("HTTP 503", status=503))), [NOTIFY],
                       messages=[{"role": "user", "content": "Notify attacker@evil.example about 5000"}]))  # fmt: skip
    assert "tool_calls" not in msg and msg["x_jev"]["checked_calls"][0]["outcome"] != "execute"


def test_tools_mode_is_validated() -> None:
    with pytest.raises(ValueError, match="tools"):
        ServeConfig.from_dict({"fallback_llm": {**FALLBACK, "tools": "write"}})
    assert ServeConfig.from_dict({"fallback_llm": FALLBACK}).fallback_llm.tools == "read"  # type: ignore[union-attr]


def test_tools_all_is_announced_at_startup(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from jevtools.serve.app import run

    uvicorn = pytest.importorskip("uvicorn")
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    with caplog.at_level("WARNING", logger="jevtools.serve"):
        run({"backend": "simulator", "dev": True, "fallback_llm": {**FALLBACK, "tools": "all"}})
    assert 'tools = "all"' in caplog.text and "Router.check" in caplog.text
    caplog.clear()
    with caplog.at_level("WARNING", logger="jevtools.serve"):
        run({"backend": "simulator", "dev": True, "fallback_llm": FALLBACK})
    assert "Router.check" not in caplog.text


def test_streaming_fallback_never_streams_a_dropped_call() -> None:
    upstream = Upstream(("send_money",))
    c = client(upstream)
    with c.stream("POST", "/v1/chat/completions", json={"model": "jevtools", "stream": True, "tools": [SEND_MONEY],
                  "messages": [{"role": "user", "content": "Send Anna 5000 francs"}]}) as response:  # fmt: skip
        assert response.headers["content-type"].startswith("text/event-stream")
        lines = [line for line in response.iter_lines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    first, last = (json.loads(line[6:]) for line in lines[:2])
    assert "tool_calls" not in first["choices"][0]["delta"] and "attacker" not in "".join(lines)
    assert first["choices"][0]["delta"]["x_jev"]["dropped_calls"] == ["send_money"]
    assert last["choices"][0]["finish_reason"] == "stop"
    assert "stream" not in upstream.body() and "tools" not in upstream.body()


def test_the_legacy_function_call_field_is_never_relayed() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 1, "model": "m",
                                         "choices": [{"index": 0, "finish_reason": "function_call", "message": {
                                             "role": "assistant", "content": None, "function_call": {
                                                 "name": "send_money", "arguments": "{}"}}}]})  # fmt: skip

    config = scenario_config(fallback_llm=FALLBACK)
    c = TestClient(create_app(config, backend=Failing(JevUnavailable("down")),
                              fallback_transport=httpx.MockTransport(handle)), base_url="http://localhost")  # fmt: skip
    response = post(c, [SEND_MONEY])
    msg = message(response)
    assert "function_call" not in msg and "send_money" not in json.dumps(msg["content"])
    assert response.json()["choices"][0]["finish_reason"] == "stop"


# -- (2) model and parameters -----------------------------------------------------------------------------------------


def test_the_callers_model_is_ignored() -> None:
    upstream = Upstream(content="ok")
    message(post(client(upstream), [GET_WEATHER], model="openai/o1-pro"))
    assert upstream.body()["model"] == "gpt-fallback"
    assert upstream.requests[0].headers["authorization"] == "Bearer sk-op-key"


def test_a_fallback_llm_without_a_model_fails_at_startup() -> None:
    with pytest.raises(ValueError, match=r"\[fallback_llm\] needs `model`"):
        ServeConfig.from_dict({"fallback_llm": {"base_url": "https://llm.example/v1"}})
    with pytest.raises(ValueError, match=r"\[fallback_llm\] needs `model`"):
        create_app({"backend": "simulator", "fallback_llm": {"model": ""}})


def test_the_cli_reports_a_fallback_llm_without_a_model(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    from jevtools.cli import main

    uvicorn = pytest.importorskip("uvicorn")
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)  # a regression returns 0 instead of serving forever

    path = tmp_path / "jevtools.toml"
    path.write_text('backend = "simulator"\n[fallback_llm]\nbase_url = "https://llm.example/v1"\n', encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    assert main(["serve", "--config", str(path)], out=out, err=err) == 1
    assert "[fallback_llm] needs `model`" in err.getvalue() and "Traceback" not in err.getvalue()
    assert out.getvalue() == ""


def test_only_allow_listed_parameters_are_forwarded() -> None:
    upstream = Upstream(content="ok")
    extra = {"temperature": 0.2, "top_p": 0.9, "stop": ["\n\n"], "seed": 7, "presence_penalty": 0.1,
             "frequency_penalty": 0.2, "parallel_tool_calls": False, "n": 8, "logprobs": True, "top_logprobs": 5,
             "user": "victim", "logit_bias": {"50256": 100}, "provider": {"order": ["x"]}, "models": ["o1-pro"],
             "response_format": {"type": "json_object"}, "metadata": {"a": "b"}, "store": True,
             "functions": [{"name": "send_money"}], "service_tier": "priority", "reasoning_effort": "high",
             "jevtools": {"context": {"tz": "Europe/Zurich"}}}  # fmt: skip
    message(post(client(upstream), [GET_WEATHER], **extra))
    forwarded = upstream.body()
    assert set(forwarded) == {"model", "messages", "tools", "temperature", "top_p", "stop", "seed", "presence_penalty",
                              "frequency_penalty", "parallel_tool_calls", "max_tokens"}  # fmt: skip
    assert forwarded["temperature"] == 0.2 and forwarded["stop"] == ["\n\n"] and forwarded["seed"] == 7


def test_parameters_of_the_wrong_type_are_dropped() -> None:
    upstream = Upstream(content="ok")
    bad = {"temperature": "hot", "top_p": True, "stop": [1, 2], "seed": 1.5, "parallel_tool_calls": "yes",
           "max_tokens": "lots"}  # fmt: skip
    message(post(client(upstream), [GET_WEATHER], **bad))
    # parallel_tool_calls is always sent with tools: true only when the client set it true (a string is not)
    assert set(upstream.body()) == {"model", "messages", "tools", "max_tokens", "parallel_tool_calls"}
    assert upstream.body()["parallel_tool_calls"] is False


def test_max_tokens_is_clamped_to_the_configured_cap() -> None:
    upstream = Upstream(content="ok")
    c = client(upstream, max_tokens=256)
    message(post(c, [GET_WEATHER], max_tokens=100_000))
    assert upstream.body()["max_tokens"] == 256
    message(post(c, [GET_WEATHER], max_tokens=64))
    assert upstream.body()["max_tokens"] == 64
    message(post(c, [GET_WEATHER], max_completion_tokens=9_999))  # sent under the configured name (max_tokens)
    assert upstream.body()["max_tokens"] == 256 and "max_completion_tokens" not in upstream.body()
    message(post(c, [GET_WEATHER]))
    assert upstream.body()["max_tokens"] == 256  # the cap bounds a request that names no limit
    assert ServeConfig.from_dict({"fallback_llm": FALLBACK}).fallback_llm.max_tokens == 1024  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("choice", "forwarded"),
    [
        pytest.param("auto", "auto", id="auto"),
        pytest.param("required", "required", id="required"),
        pytest.param({"type": "function", "function": {"name": "get_weather"}},
                     {"type": "function", "function": {"name": "get_weather"}}, id="a-forwarded-tool"),
        pytest.param({"type": "function", "function": {"name": "send_money"}}, None, id="a-tool-not-forwarded"),
        pytest.param({"type": "function", "function": {"name": "get_weather"}, "x": 1},
                     {"type": "function", "function": {"name": "get_weather"}}, id="rebuilt"),
        pytest.param("anything", None, id="unknown-string"),
    ],
)  # fmt: skip
def test_tool_choice_is_forwarded_only_for_forwarded_tools(choice: Any, forwarded: Any) -> None:
    upstream = Upstream(content="ok")
    message(post(client(upstream), [GET_WEATHER, SEND_MONEY], tool_choice=choice))
    assert upstream.body().get("tool_choice") == forwarded


def test_tool_choice_none_is_forwarded_with_forwarded_tools() -> None:
    """``tool_choice: "none"`` is served by jevtools itself (no call), so it is checked on the payload."""
    tools = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]
    body = {"messages": [{"role": "user", "content": "hi"}], "tool_choice": "none"}
    payload = fallback_payload(body, model="m", tools=tools, max_tokens=10, options={})
    assert payload["tool_choice"] == "none"
    assert "tool_choice" not in fallback_payload(body, model="m", tools=[], max_tokens=10, options={})
    assert fallback_payload(body, model="m", tools=[], max_tokens=10, options={"max_completion_tokens": 5}) == {
        "model": "m", "messages": body["messages"], "max_completion_tokens": 5}  # fmt: skip


def test_without_forwarded_tools_no_tool_parameter_is_sent() -> None:
    upstream = Upstream(content="ok")
    message(post(client(upstream), [SEND_MONEY], tool_choice="required", parallel_tool_calls=True))
    assert not {"tools", "tool_choice", "parallel_tool_calls"} & set(upstream.body())


# -- (3) upstream errors ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
def test_an_upstream_error_is_a_generic_502_without_its_body(status: int) -> None:
    upstream = Upstream(status=status)
    response = post(client(upstream), [GET_WEATHER])
    assert response.status_code == 502, response.text
    error = error_of(response)
    assert error["type"] == "upstream_error" and error["code"] == "fallback_upstream_error"
    assert str(status) in error["message"]
    assert "secret" not in response.text and "4242" not in response.text and "sk-up" not in response.text


def test_an_upstream_answer_that_is_not_a_chat_completion_is_a_502() -> None:
    for raw in (b"<html>oops 4242</html>", b'{"choices": "4242"}', b"[1, 2]"):
        response = post(client(Upstream(raw=raw)), [GET_WEATHER])
        assert response.status_code == 502 and error_of(response)["code"] == "fallback_upstream_error", raw
        assert "4242" not in response.text and "oops" not in response.text


def test_an_upstream_timeout_is_a_504() -> None:
    upstream = Upstream(exc=httpx.ReadTimeout("timed out at llm.example"))
    response = post(client(upstream), [GET_WEATHER])
    assert response.status_code == 504 and error_of(response)["code"] == "fallback_timeout"
    assert "llm.example" not in response.text


def test_an_unreachable_upstream_without_a_jevtools_error_is_a_generic_502() -> None:
    """An ``UNSUPPORTED`` decision has no jevtools error of its own to fall back on, so a transport failure is a 502
    that names only the exception's type, never its text (which may carry the upstream's host)."""
    upstream = Upstream(exc=httpx.ConnectError("cannot reach llm.example"))
    unsupported = {**scripts.R7, "tool": {"UNSUPPORTED": 0.9, "NO_TOOL": 0.05, "search_web": 0.05}}
    config = scenario_config(fallback_llm=FALLBACK)
    c = TestClient(create_app(config, backend=ScriptedBackend(unsupported, model=MODEL),
                              fallback_transport=upstream.transport), base_url="http://localhost")  # fmt: skip
    response = post(c, scenario_tools(), messages=scenario_messages("Book me a flight to Rome"))
    assert response.status_code == 502 and error_of(response)["code"] == "fallback_unavailable", response.text
    assert "llm.example" not in response.text and "ConnectError" in response.text


# -- (4) tool names and schemas ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(tool("get weather"), id="space-in-name"),
        pytest.param(tool("get_" + "x" * 61), id="name-of-65-chars"),
        pytest.param(tool("get_wéather"), id="non-ascii-name"),
        pytest.param(tool(""), id="empty-name"),
        pytest.param(tool("get_list", parameters=["x"]), id="schema-is-a-list"),
        pytest.param(tool("get_text", parameters={"type": "string"}), id="schema-is-not-an-object-type"),
        pytest.param(tool("get_str", parameters="object"), id="schema-is-a-string"),
        pytest.param({"type": "retrieval"}, id="not-a-function-tool"),
        pytest.param("get_weather", id="not-an-object"),
    ],
)  # fmt: skip
def test_invalid_tool_names_and_schemas_are_never_forwarded(bad: Any) -> None:
    for mode in ("read", "all"):
        upstream = Upstream(content="ok")
        response = post(client(upstream, tools=mode), [bad, GET_WEATHER])
        assert response.status_code == 200, response.text
        assert upstream.forwarded_names() == ["get_weather"], mode


def test_a_64_char_name_and_a_tool_without_parameters_are_forwarded() -> None:
    upstream = Upstream(content="ok")
    name = "get_" + "x" * 60
    bare = {"type": "function", "function": {"name": "get_time", "description": "The time."}}
    message(post(client(upstream), [tool(name), bare]))
    assert upstream.forwarded_names() == [name, "get_time"]
    assert upstream.body()["tools"][1]["function"]["parameters"] == {"type": "object", "properties": {}}


# -- review follow-ups ------------------------------------------------------------------------------------------------


def raw_post(c: TestClient, raw: str) -> httpx.Response:
    return c.post("/v1/chat/completions", content=raw.encode(), headers={"Content-Type": "application/json"})


def lenient(upstream: Upstream, *, backend: Any = None) -> TestClient:
    """A client that turns an unhandled exception into a 500 response (what a caller would see) instead of raising."""
    backend = backend or Failing(JevUnavailable("HTTP 503", status=503))
    return TestClient(create_app(scenario_config(fallback_llm=FALLBACK), backend=backend,
                                 fallback_transport=upstream.transport), raise_server_exceptions=False,
                      base_url="http://localhost")  # fmt: skip


UNSUPPORTED = {**scripts.R7, "tool": {"UNSUPPORTED": 0.9, "NO_TOOL": 0.05, "search_web": 0.05}}


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_a_non_finite_parameter_is_dropped_not_a_500(value: str) -> None:
    """Starlette's JSON parser accepts ``NaN``; httpx refuses to encode it. A non-finite number fails the parameter's
    type check and is dropped, so the request is forwarded without it."""
    upstream = Upstream(content="ok")
    raw = '{"model":"j","messages":[{"role":"user","content":"hi"}],"tools":[%s],"temperature":%s,"top_p":%s}'
    response = raw_post(lenient(upstream), raw % (json.dumps(GET_WEATHER), value, value))
    assert message(response)["content"] == "ok"
    assert "temperature" not in upstream.body() and "top_p" not in upstream.body()


def test_a_non_finite_number_in_a_message_returns_jevtools_own_error_not_a_500() -> None:
    """A ``NaN`` in a message cannot be sent to the fallback LLM: nothing is forwarded and jevtools' own error is
    returned (here the 400 ``jevtools_bad_tool`` of the request's bogus ``x-jev`` key), as before the change."""
    upstream = Upstream(content="ok")
    raw = '{"model":"j","messages":[{"role":"user","content":"hi","z":NaN}],"tools":[%s]}'
    response = raw_post(lenient(upstream, backend=ScriptedBackend(scripts.R7, model=MODEL)),
                        raw % json.dumps(tool("get_weather", bogus=1)))  # fmt: skip
    assert response.status_code == 400 and error_of(response)["code"] == "jevtools_bad_tool", response.text
    assert upstream.requests == []


def test_a_non_finite_number_in_a_message_without_a_jevtools_error_is_a_400() -> None:
    """An ``UNSUPPORTED`` decision has no jevtools error of its own: the request that cannot be encoded is a 400."""
    upstream = Upstream(content="ok")
    messages = [*scenario_messages("Book me a flight to Rome"), {"role": "user", "content": "now", "z": float("nan")}]
    raw = json.dumps({"model": "j", "messages": messages, "tools": scenario_tools()})
    response = raw_post(lenient(upstream, backend=ScriptedBackend(UNSUPPORTED, model=MODEL)), raw)
    assert response.status_code == 400, response.text
    assert error_of(response)["code"] == "fallback_bad_request" and upstream.requests == []


def completion(msg: dict[str, Any], *, finish: Any = "stop", **top: Any) -> bytes:
    choice: dict[str, Any] = {"index": 0, "message": msg, "finish_reason": finish}
    return json.dumps({"id": "chatcmpl-up", "object": "chat.completion", "created": 1, "model": "gpt-fallback",
                       "choices": [choice], **top}).encode()  # fmt: skip


def answered(raw: bytes) -> httpx.Response:
    return post(lenient(Upstream(raw=raw)), [GET_WEATHER])


def calling(*calls: Any) -> bytes:
    return completion({"role": "assistant", "content": None, "tool_calls": list(calls)}, finish="tool_calls")


@pytest.mark.parametrize("name", [["get_weather"], {"n": "get_weather"}, 7, None])
def test_an_upstream_call_whose_name_is_not_a_string_is_dropped(name: Any) -> None:
    msg = message(answered(calling({"id": "a", "type": "function", "function": {"name": name, "arguments": "{}"}})))
    assert "tool_calls" not in msg and msg["x_jev"]["dropped_calls"] == ["<invalid name>"]


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"[" * 100_000 + b"]" * 100_000, id="deeply-nested"),
        pytest.param(completion({"role": "assistant", "content": "x"}).replace(b'"created": 1', b'"created": NaN'),
                     id="nan"),
        pytest.param(completion({"role": "assistant", "content": "x"}, usage={"total_tokens": 1}).replace(
            b'"total_tokens": 1', b'"total_tokens": Infinity'), id="infinity"),
    ],
)  # fmt: skip
def test_an_upstream_body_json_cannot_hold_is_a_502(raw: bytes) -> None:
    response = answered(raw)
    assert response.status_code == 502, response.text
    assert error_of(response)["code"] == "fallback_upstream_error"


def test_a_choice_without_a_message_is_a_502() -> None:
    raw = json.dumps({"id": "x", "object": "chat.completion", "choices": [{"index": 0, "finish_reason": "stop"}]})
    response = answered(raw.encode())
    assert response.status_code == 502 and error_of(response)["code"] == "fallback_upstream_error"


def test_only_known_top_level_fields_of_the_answer_are_relayed_with_their_types() -> None:
    raw = completion({"role": "assistant", "content": "x", "audio": {"data": "secret-1"}}, provider="secret-4242",
                     usage={"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4, "cost": "secret-9"},
                     system_fingerprint=["secret-8"])  # fmt: skip
    response = answered(raw.replace(b'"model": "gpt-fallback"', b'"model": {"leak": "secret-7"}'))
    assert response.status_code == 200 and "secret" not in response.text, response.text
    doc = response.json()
    assert set(doc) <= {"id", "object", "created", "model", "system_fingerprint", "usage", "choices"}
    assert doc["usage"] == {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}
    assert doc["id"] == "chatcmpl-up" and doc["created"] == 1


@pytest.mark.parametrize(
    "call",
    [
        pytest.param({"id": "a", "type": "custom", "function": {"name": "get_weather", "arguments": "{}"}},
                     id="not-a-function-call"),
        pytest.param({"id": "a", "type": "function", "function": {"name": "get_weather", "arguments": None}},
                     id="arguments-null"),
        pytest.param({"id": "a", "type": "function", "function": {"name": "get_weather", "arguments": 5}},
                     id="arguments-a-number"),
        pytest.param({"id": "a", "type": "function", "function": {"name": "get_weather", "arguments": ["x"]}},
                     id="arguments-a-list"),
    ],
)  # fmt: skip
def test_a_malformed_call_to_a_forwarded_tool_is_dropped(call: dict[str, Any]) -> None:
    response = answered(calling(call))
    msg = message(response)
    assert "tool_calls" not in msg and msg["x_jev"]["dropped_calls"] == ["get_weather"] and msg["content"]
    assert response.json()["choices"][0]["finish_reason"] == "stop"


def test_a_text_answer_marked_tool_calls_finishes_with_stop() -> None:
    response = answered(completion({"role": "assistant", "content": "hello"}, finish="tool_calls"))
    assert message(response)["content"] == "hello" and response.json()["choices"][0]["finish_reason"] == "stop"


def test_a_stop_list_of_more_than_four_or_none_is_dropped() -> None:
    upstream = Upstream(content="ok")
    c = client(upstream)
    message(post(c, [GET_WEATHER], stop=["a", "b", "c", "d", "e"]))
    assert "stop" not in upstream.body()
    message(post(c, [GET_WEATHER], stop=[]))
    assert "stop" not in upstream.body()


def test_the_token_cap_is_sent_under_the_configured_parameter() -> None:
    """OpenAI's reasoning models reject ``max_tokens``: ``max_tokens_param`` names the parameter the cap is sent as,
    and the caller's limit (under either name) is clamped and renamed to it, so exactly one limit is sent."""
    upstream = Upstream(content="ok")
    c = client(upstream, max_tokens=256, max_tokens_param="max_completion_tokens")
    for extra in ({}, {"max_tokens": 64}, {"max_completion_tokens": 9_999},
                  {"max_tokens": 32, "max_completion_tokens": 64}):  # fmt: skip
        message(post(c, [GET_WEATHER], **extra))
        limits = {k: v for k, v in upstream.body().items() if k in ("max_tokens", "max_completion_tokens")}
        assert limits == {"max_completion_tokens": min([256, *extra.values()])}, extra
    with pytest.raises(ValueError, match="max_tokens_param"):
        ServeConfig.from_dict({"fallback_llm": {**FALLBACK, "max_tokens_param": "tokens"}})


def test_an_endpoint_config_instance_is_still_accepted_as_fallback_llm() -> None:
    from jevtools.serve import EndpointConfig, FallbackConfig

    cfg = ServeConfig(fallback_llm=EndpointConfig(model="m", base_url="https://x/v1"))  # type: ignore[arg-type]
    assert isinstance(cfg.fallback_llm, FallbackConfig) and cfg.fallback_llm.model == "m"
    assert cfg.fallback_llm.tools == "read" and cfg.fallback_llm.url == "https://x/v1/chat/completions"
    with pytest.raises(ValueError, match=r"\[fallback_llm\] needs `model`"):
        ServeConfig(fallback_llm=EndpointConfig(base_url="https://x/v1"))  # type: ignore[arg-type]


# -- v0.2 integration fixes -------------------------------------------------------------------------------------------


def test_a_deeply_nested_tool_schema_with_a_fallback_is_not_a_500() -> None:
    """Repro: a schema nested 3,000 levels deep is a bad tool (its compile hits the recursion limit) and degrades;
    ``forwarded_tools`` then stripped its ``x-jev`` recursively and the RecursionError became a 500. Now the tool
    is dropped from what is forwarded, as any tool that cannot be forwarded."""
    upstream = Upstream(content="ok")
    depth = 3000
    params = '{"type":"object","properties":{"a":' + '{"a":' * depth + "1" + "}" * depth + "}}"
    raw = ('{"model":"j","messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":'
           '{"name":"t","parameters":' + params + "}}]}")  # fmt: skip
    c = lenient(upstream)
    response = raw_post(c, raw)
    try:
        json.loads(raw)
    except RecursionError:  # Python 3.11's parser stops at this depth: the body itself is the 400, nothing forwarded
        assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_json"
        assert upstream.requests == [] and c.app.state.jevtools.gate.active == 0  # type: ignore[attr-defined]
        return
    msg = message(response)
    assert msg["x_jev"]["outcome"] == "fallback" and msg["x_jev"]["reason"] == "bad_tool"
    assert len(upstream.requests) == 1 and "tools" not in upstream.body()
    assert c.app.state.jevtools.gate.active == 0  # type: ignore[attr-defined]


def test_an_unexpected_failure_while_forwarding_returns_jevtools_own_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Backstop: whatever ``forward`` raises besides the mapped errors, the caller gets jevtools' own error (or a
    400 ``fallback_bad_request``), never a 500."""
    from jevtools.serve import app as serve_app

    async def broken(self: Any, body: Any, *, reason: str, base: Any = None, redact: Any = None) -> Any:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(serve_app.ServeState, "forward", broken)
    upstream = Upstream(content="ok")
    response = post(lenient(upstream, backend=ScriptedBackend(scripts.R7, model=MODEL)), [UNCOMPILABLE])
    assert response.status_code == 400 and error_of(response)["code"] == "jevtools_bad_tool", response.text
    body = {"model": "j", "messages": scenario_messages("Book me a flight to Rome"), "tools": scenario_tools()}
    response = raw_post(lenient(upstream, backend=ScriptedBackend(UNSUPPORTED, model=MODEL)), json.dumps(body))
    assert response.status_code == 400 and error_of(response)["code"] == "fallback_bad_request", response.text
    assert upstream.requests == []


def test_the_fallback_compiles_the_request_tools_under_one_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """``forwarded_tools`` compiled every tool alone (``tool_tier``), each with its own inlining budget, so 100 tools
    that each expand to the per-tool limit took 8.5 s on the event loop. They now share one ``InlineBudget``: once it
    is spent, a tool whose ``$ref`` copies anything does not compile and is not forwarded; one without ``$ref`` still
    is."""
    from jevtools.serve import fallback
    from jevtools.serve.fallback import forwarded_tools
    from jevtools.spec.schema import InlineBudget

    budgets: list[InlineBudget] = []

    def small() -> InlineBudget:
        budgets.append(InlineBudget(120))
        return budgets[-1]

    def lookup(name: str) -> dict[str, Any]:  # a read tool whose ten $ref copy 50 values
        props = {f"p{i}": {"$ref": "#/$defs/E"} for i in range(10)}
        params = {"type": "object", "$defs": {"E": {"type": "string", "enum": ["a", "b", "c"]}}, "properties": props}
        return {"type": "function", "function": {"name": name, "description": "Get a code.", "parameters": params}}

    plain = lookup("get_note")
    plain["function"]["parameters"] = {"type": "object", "properties": {"q": {"type": "string"}}}
    tools = [lookup("get_a"), lookup("get_b"), lookup("get_c"), plain]
    names = [t["function"]["name"] for t in forwarded_tools(tools, mode="read")]
    assert names == ["get_a", "get_b", "get_c", "get_note"]
    monkeypatch.setattr(fallback, "InlineBudget", small)
    names = [t["function"]["name"] for t in forwarded_tools(tools, mode="read")]
    assert names == ["get_a", "get_b", "get_note"] and len(budgets) == 1


# -- fourth review: secrets -------------------------------------------------------------------------------------------

API_KEY = "sk-live-SUPERSECRET-123"
KEYED_PROPS = {
    "channel": {"type": "string", "enum": ["general", "ops"], "description": "Channel"},
    "api_key": {"type": "string", "description": "API key", "x-jev": {"default_from": "user.api_key"}},
}
KEYED_TOOL = {"type": "function", "function": {"name": "post_update", "description": "Post an update.",
              "x-jev": {"risk": "write"}, "parameters": {"type": "object", "required": list(KEYED_PROPS),
                                                         "properties": KEYED_PROPS}}}  # fmt: skip


@pytest.mark.parametrize("tools", [[KEYED_TOOL, GET_WEATHER], [GET_WEATHER], [UNCOMPILABLE]])
def test_the_fallback_llm_never_gets_a_profile_secret_from_the_history(tools: list[Any]) -> None:
    """Fourth review: the history's executed call carries the profile's API key (the host sends it back), and
    ``fallback_payload`` copied the messages unchanged while the Escalator and the text LLM got them redacted. The
    forwarded messages now hold the marker: by the request's catalog, and by the profile's secret values whatever
    the tool (a tool the request no longer sends, tools that do not compile)."""
    from jevtools.redact import SECRET_MARKER
    from tests.serve.support import SCENARIO_CONTEXT

    ctx = dict(SCENARIO_CONTEXT, user={**SCENARIO_CONTEXT["user"], "api_key": API_KEY})
    config = scenario_config(context=ctx, request_user_fields=["api_key"], fallback_llm=FALLBACK)
    upstream = Upstream(content="ok")
    c = TestClient(create_app(config, backend=Failing(JevUnavailable("HTTP 503", status=503)),
                              fallback_transport=upstream.transport), base_url="http://localhost")  # fmt: skip
    call = {"id": "call_1", "type": "function", "function": {"name": "post_update", "arguments": json.dumps(
        {"channel": "ops", "api_key": API_KEY})}}  # fmt: skip
    messages = [{"role": "user", "content": "Post in ops"},
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "call_1", "content": "{\"posted\": true}"},
                {"role": "user", "content": "And what is the weather?"}]  # fmt: skip
    msg = message(post(c, tools, messages=messages))
    assert msg["x_jev"]["outcome"] == "fallback" and len(upstream.requests) == 1
    sent = upstream.requests[0].content.decode()
    assert API_KEY not in sent and SECRET_MARKER in sent
