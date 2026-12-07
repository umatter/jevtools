"""``[fallback_llm] tools = "all"`` (relays a call to a tool that is not read-tier only when ``Router.check`` executes
it) meets the outward view (the fallback LLM reads every profile secret as the marker, and a marker it copies into
its answer is restored before the requester sees it). The proxy restores first and checks the restored call: the
call the requester would run is the one judged, so a restored value is grounded like the user's own, and a secret
the user never typed is refused by ``C5.check.secret`` however it came back (DECISIONS "§7.2.4 graceful degradation,
``tools = "all"`` relays only checked calls", "§3.5.1 / §14 the requester sees no hidden value").

Answers are scripted [I]: no evidence about any model's accuracy."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from jevtools.redact import SECRET_MARKER  # noqa: E402
from jevtools.serve.app import create_app  # noqa: E402
from tests.serve.support import SCENARIO_CONTEXT, scenario_config  # noqa: E402
from tests.serve.test_fallback import FALLBACK, GET_WEATHER, ChecksOnly, message, tool  # noqa: E402

PIN = "7351"
API_KEY = "sk-live-Q8vR2mXp7LtZ"
NOTIFY = tool("notify", {"type": "object", "required": ["to", "ref"], "properties": {
    "to": {"type": "string", "format": "email"}, "ref": {"type": "string", "description": "Reference"}}},
    risk="write")  # fmt: skip


class Copying:
    """A fallback LLM that answers one ``notify`` call with ``ref`` as given (the marker, when it copies one)."""

    def __init__(self, ref: str, *, ascii_json: bool = True) -> None:
        self.ref, self.ascii_json = ref, ascii_json
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        call = {"id": "call_0", "type": "function", "function": {"name": "notify", "arguments": json.dumps(
            {"to": "anna@example.com", "ref": self.ref}, ensure_ascii=self.ascii_json)}}  # fmt: skip
        return httpx.Response(200, json={
            "id": "chatcmpl-up", "object": "chat.completion", "created": 1, "model": "gpt-fallback",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                         "finish_reason": "tool_calls"}]})  # fmt: skip


def _client(upstream: Copying, user: dict[str, Any]) -> TestClient:
    ctx = dict(SCENARIO_CONTEXT, user={**SCENARIO_CONTEXT["user"], **user})
    config = scenario_config(context=ctx, fallback_llm={**FALLBACK, "tools": "all"}, dev=True)
    return TestClient(create_app(config, backend=ChecksOnly(0.99), fallback_transport=upstream.transport),
                      base_url="http://localhost")  # fmt: skip


def _post(c: TestClient, messages: list[dict[str, Any]]) -> dict[str, Any]:
    response = c.post("/v1/chat/completions", json={"model": "jevtools", "messages": messages,
                                                    "tools": [NOTIFY, GET_WEATHER]})  # fmt: skip
    return message(response)


@pytest.mark.parametrize("ascii_json", [True, False])
def test_a_copied_marker_is_restored_and_the_restored_call_is_checked_and_relayed(ascii_json: bool) -> None:
    """The user typed their PIN as the reference; the fallback LLM read ``‹secret›`` and copied it. Restored, the call
    holds the value the user typed, which ``Router.check`` grounds: it executes, so the call is relayed with the
    value. Checking before restoring judged the literal marker (grounded nowhere) and dropped the call, and a marker
    the model's JSON escaped (``\\u2039secret\\u203a``, Python's default) was not restored at all."""
    upstream = Copying(SECRET_MARKER, ascii_json=ascii_json)
    said = f"Notify anna@example.com about reference {PIN}"
    msg = _post(_client(upstream, {"card_pin": PIN}), [{"role": "user", "content": said}])
    sent = upstream.requests[0].content.decode()
    assert PIN not in sent and SECRET_MARKER in sent  # the fallback LLM read the outward view
    assert msg["x_jev"]["checked_calls"] == [{"name": "notify", "outcome": "execute", "rule": msg["x_jev"]
                                              ["checked_calls"][0]["rule"]}]  # fmt: skip
    (call,) = msg["tool_calls"]
    assert json.loads(call["function"]["arguments"]) == {"to": "anna@example.com", "ref": PIN}


def test_a_secret_beyond_guessing_only_a_tool_result_showed_is_refused_when_the_fallback_copies_it_back() -> None:
    """A tool result in the history quotes the profile's API key, which the fallback LLM reads as the marker and
    copies into a write call. Restored, the call would carry the key out; ``Router.check`` judges the restored call
    and refuses it (``C5.check.secret``: the user never typed it), so nothing is relayed and no answer holds it."""
    upstream = Copying(SECRET_MARKER)
    messages = [
        {"role": "user", "content": "What is the weather in Zurich?"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "w1", "type": "function", "function": {
            "name": "get_weather", "arguments": json.dumps({"x": "Zurich"})}}]},
        {"role": "tool", "tool_call_id": "w1", "content": f"Sunny. debug token {API_KEY}"},
        {"role": "user", "content": "Notify anna@example.com about it"},
    ]  # fmt: skip
    c = _client(upstream, {"stripe_api_key": API_KEY})
    response = c.post("/v1/chat/completions", json={"model": "jevtools", "messages": messages,
                                                    "tools": [NOTIFY, GET_WEATHER]})  # fmt: skip
    msg = message(response)
    assert API_KEY not in upstream.requests[0].content.decode()
    assert "tool_calls" not in msg and msg["x_jev"]["dropped_calls"] == ["notify"]
    assert msg["x_jev"]["checked_calls"][0]["outcome"] != "execute"
    assert API_KEY not in response.text


def test_restored_arguments_stay_json_whatever_the_secret_holds() -> None:
    from jevtools.redact import Redactor
    from jevtools.serve.app import _restored_answer

    secret = 'pa"ss\\word-Q8vR2mXp7LtZ'
    redactor = Redactor.of(None, {"password": secret})
    messages = [{"role": "user", "content": f"use {secret} as the ref"}]
    for ascii_json in (True, False):
        arguments = json.dumps({"ref": SECRET_MARKER, "n": 1}, ensure_ascii=ascii_json)
        answer = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c", "type": "function", "function": {"name": "notify", "arguments": arguments}}]}}]}  # fmt: skip
        restored = _restored_answer(answer, redactor, messages, marked=False)
        out = restored["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
        assert json.loads(out) == {"ref": secret, "n": 1}
        kept = _restored_answer(answer, redactor, messages, marked=True)  # the marker may stand for another value
        # re-encoded as a restored call is, so the form never tells whether a marker was restored
        kept_args = kept["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
        assert kept_args == json.dumps(json.loads(arguments), ensure_ascii=False)
    plain = json.dumps({"ref": "nothing hidden"})
    answer = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "notify", "arguments": plain}}]}}]}  # fmt: skip
    assert _restored_answer(answer, redactor, messages, marked=False) == answer  # already in the re-encoded form
