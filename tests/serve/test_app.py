"""The OpenAI-compatible proxy (spec §7.2.4, §10.6) with Starlette's TestClient and scripted backends: execute,
pending CONFIRM resumed by prefix hash and by ``pending_id``, expiry → fresh compile, the error-mapping table,
``fallback_llm`` pass-through with x-jev stripped, streaming and per-request context/sources."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from jevtools.adapters.pending import InMemoryPendingStore  # noqa: E402
from jevtools.backends.errors import (  # noqa: E402
    BackendError,
    JevAuthError,
    JevRateLimited,
    JevUnavailable,
    JevValidationError,
)
from jevtools.backends.scripted import ScriptedBackend  # noqa: E402
from jevtools.serve import app as serve_app  # noqa: E402
from jevtools.serve.app import create_app  # noqa: E402
from jevtools.serve.config import ServeConfig  # noqa: E402
from jevtools.wire import DecisionRequest, DecisionResponse  # noqa: E402
from tests.adapters.support import cards  # noqa: E402
from tests.scenario import scripts  # noqa: E402
from tests.scenario.fixtures import SCENARIO_CONTACTS, scenario_messages, scenario_tools  # noqa: E402
from tests.serve.support import SCENARIO_CONTEXT, scenario_config  # noqa: E402

MODEL = "~typesafe/jev-latest"
FALLBACK = {"base_url": "https://llm.example/v1", "model": "gpt-fallback", "api_key": "sk-fallback-key"}


class Failing:
    """A backend that always raises ``exc``."""

    model = MODEL
    name = "failing"

    def __init__(self, exc: BackendError) -> None:
        self.exc = exc
        self.calls = 0

    def decide(self, request: DecisionRequest) -> DecisionResponse:
        self.calls += 1
        raise self.exc

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        return self.decide(request)


class FallbackLLM:
    """An OpenAI-compatible endpoint behind ``httpx.MockTransport`` that records what it receives."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={
            "id": "chatcmpl-llm", "object": "chat.completion", "created": 1, "model": "gpt-fallback",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "LLM answer"},
                         "finish_reason": "stop"}],
        })  # fmt: skip

    def body(self, i: int = -1) -> dict[str, Any]:
        return json.loads(self.requests[i].content)  # type: ignore[no-any-return]


def client(script: Any = scripts.R2, *, config: ServeConfig | None = None, **kw: Any) -> tuple[TestClient, Any]:
    backend = kw.pop("backend", None) or ScriptedBackend(script, model=MODEL)
    app = create_app(config or scenario_config(), backend=backend, **kw)
    return TestClient(app, base_url="http://localhost"), backend  # the Host allow-list: loopback names


def chat(c: TestClient, messages: list[dict[str, Any]], **body: Any) -> httpx.Response:
    return c.post("/v1/chat/completions", json={"model": "jevtools", "messages": messages,
                                                "tools": scenario_tools(), **body})  # fmt: skip


def message(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()["choices"][0]["message"]  # type: ignore[no-any-return]


def test_models_and_health() -> None:
    c, _ = client()
    assert c.get("/v1/models").json()["data"][0]["id"] == "jevtools"
    health = c.get("/healthz").json()
    assert health["status"] == "ok" and health["backend"] == "scripted" and health["model"] == MODEL
    assert health["policy"] == "jevtools-default-0.1" and health["fallback"] is False


def test_execute_path() -> None:
    c, backend = client(scripts.R1)
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    doc = response.json()
    msg = message(response)
    assert doc["object"] == "chat.completion" and doc["choices"][0]["finish_reason"] == "tool_calls"
    [call] = msg["tool_calls"]
    assert call["function"]["name"] == "get_weather"
    assert json.loads(call["function"]["arguments"]) == {"city": "Zurich", "unit": "fahrenheit"}
    assert msg["x_jev"]["outcome"] == "execute" and msg["x_jev"]["idempotency_key"].startswith("idem_")
    assert doc["usage"]["prompt_tokens"] > 0 and doc["usage"]["completion_tokens"] == 0
    assert len(backend.requests) == 1


def test_pending_confirm_resumed_by_prefix_hash() -> None:
    c, backend = client(scripts.R2)
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = message(chat(c, history))
    assert card["x_jev"]["outcome"] == "confirm" and card["content"].startswith("Send an email")
    echoed = {"role": "assistant", "content": card["content"]}  # a plain client drops x_jev
    done = message(chat(c, [*history, echoed, {"role": "user", "content": "yes"}]))
    assert done["x_jev"]["outcome"] == "execute" and done["tool_calls"][0]["function"]["name"] == "send_email"
    assert len(backend.requests) == 1  # the click cost no Jev call
    message(chat(c, [*history, echoed, {"role": "user", "content": "yes"}]))
    assert len(backend.requests) == 2  # a consumed handle is forgotten: the same request compiles afresh


def test_the_router_serving_a_request_keeps_its_spent_ids_in_the_apps_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """``jevtools serve`` gave its store only to its base router, which has no tools; every request with tools is
    decided by a router derived from it, which dropped the store, so its spent ids and resume claims stayed in one
    worker's memory. The router that decides a request now shares the app's store (DECISIONS "§7.2.4 pending cards
    across processes")."""
    seen: list[Any] = []
    real = serve_app.adecide_turn

    async def spy(router: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(router)
        return await real(router, *args, **kwargs)

    monkeypatch.setattr(serve_app, "adecide_turn", spy)
    store = InMemoryPendingStore()
    c, _ = client(scripts.R2, store=store)
    message(chat(c, scenario_messages(scripts.R2_REQUEST, history=True)))
    [router] = seen
    assert router.catalog.names and router.pending_store is store and router._shared is not None


def test_pending_confirm_resumed_by_pending_id() -> None:
    c, backend = client(scripts.R2)
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = message(chat(c, history))
    edited = {"role": "assistant", "content": "(card shown)", "x_jev": card["x_jev"]}  # text changed: no prefix hit
    done = message(chat(c, [*history, edited, {"role": "user", "content": "ok"}]))
    assert done["x_jev"]["outcome"] == "execute" and len(backend.requests) == 1

    c2, backend2 = client(scripts.R2)
    card2 = message(chat(c2, history))
    plain = {"role": "assistant", "content": "(card shown)"}
    done2 = message(chat(c2, [*history, plain, {"role": "user", "content": "ok"}],
                         jevtools={"pending_id": card2["x_jev"]["pending_id"]}))  # fmt: skip
    assert done2["x_jev"]["outcome"] == "execute" and len(backend2.requests) == 1


@pytest.mark.parametrize("first_reply", ["yes", "cancel"])
@pytest.mark.parametrize("second", ["prefix", "x_jev", "pending_id"])
@pytest.mark.parametrize("first", ["prefix", "x_jev", "pending_id"])
def test_a_consumed_card_is_never_resumed_again(first: str, second: str, first_reply: str) -> None:
    """A card consumed by a click or a cancel, by any route, is gone under every key it was stored under: a later
    ``yes`` by any route is a fresh turn (one Jev call) that never sends the email (and never sends it twice).
    Before the fix, a card consumed by ``pending_id`` behind a placeholder turn kept its prefix entry, and echoing
    its text executed ``send_email`` again with the same idempotency key."""
    store = InMemoryPendingStore()
    c, backend = client(scripts.R2, store=store)
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = message(chat(c, history))
    assert len(store) == 2

    def reply(route: str, text: str) -> dict[str, Any]:
        echoed: dict[str, Any] = {"role": "assistant", "content": card["content"]}
        extra: dict[str, Any] = {}
        if route == "x_jev":
            echoed["x_jev"] = card["x_jev"]
        if route == "pending_id":
            echoed = {"role": "assistant", "content": "(card)"}
            extra = {"jevtools": {"pending_id": card["x_jev"]["pending_id"]}}
        return message(chat(c, [*history, echoed, {"role": "user", "content": text}], **extra))

    done = reply(first, first_reply)
    assert done["x_jev"]["outcome"] == ("execute" if first_reply == "yes" else "abstain")
    assert len(backend.requests) == 1 and cards(store) == 0
    again = reply(second, "yes")
    assert again["x_jev"]["outcome"] != "execute" and not again.get("tool_calls"), again
    assert len(backend.requests) == 2


@pytest.mark.parametrize(
    ("first", "first_reply", "second"),
    [("x_jev:a", "yes", "x_jev:a"), ("x_jev:a", "cancel", "x_jev:a"), ("prefix", "yes", "x_jev:a"),
     ("x_jev:b", "yes", "prefix"), ("x_jev:a", "yes", "prefix")],
)  # fmt: skip
def test_a_conversation_asked_twice_resumes_once(first: str, first_reply: str, second: str) -> None:
    """One client asks the same thing twice (a retry, a double submit; the second request carries a later ``now``):
    two cards with the same text and two ``pending_id``s, the second at the shared prefix key. One reply consumes
    both. Before the fix, consuming card A by its ``x_jev`` and then sending that request again (an SDK retry)
    executed B with another idempotency key and no Jev call, and a cancel of A was undone the same way; consuming B
    by the echoed text left A, and a reply naming A executed it."""
    store = InMemoryPendingStore()
    c, backend = client(scripts.R2, store=store)
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    twins = {"a": message(chat(c, history))}
    twins["b"] = message(chat(c, history, jevtools={"context": {"now": "2026-09-24T14:05:05+02:00"}}))
    assert twins["a"]["content"] == twins["b"]["content"]
    assert twins["a"]["x_jev"]["pending_id"] != twins["b"]["x_jev"]["pending_id"]
    assert len(store) == 3 and len(backend.requests) == 2

    def reply(route: str, text: str) -> dict[str, Any]:
        kind, _, which = route.partition(":")
        card = twins[which or "a"]
        echoed: dict[str, Any] = {"role": "assistant", "content": card["content"]}
        if kind == "x_jev":
            echoed["x_jev"] = card["x_jev"]
        return message(chat(c, [*history, echoed, {"role": "user", "content": text}]))

    done = reply(first, first_reply)
    assert done["x_jev"]["outcome"] == ("execute" if first_reply == "yes" else "abstain")
    assert len(backend.requests) == 2 and cards(store) == 0
    again = reply(second, "yes")
    assert again["x_jev"]["outcome"] != "execute" and not again.get("tool_calls"), again
    assert len(backend.requests) == 3


class Gated(ScriptedBackend):
    """A scripted backend whose next decision after :meth:`hold` waits until the returned event is set."""

    held: asyncio.Event | None = None
    entered = 0

    def hold(self) -> asyncio.Event:
        self.held = asyncio.Event()
        return self.held

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        self.entered += 1
        if self.held is not None:
            event, self.held = self.held, None
            await event.wait()
        return await super().adecide(request)


@pytest.mark.parametrize("slow", [False, True])
@pytest.mark.parametrize("first_reply", ["yes", "cancel"])
async def test_a_twin_that_lands_after_the_reply_is_never_resumed(first_reply: str, slow: bool) -> None:
    """A double submit whose second request is still waiting on Jev when the user answers the first card: the
    reply consumes card A, then the second request returns twin B with the same text. A retry of the reply (an SDK
    retry after a timeout) is a fresh turn. Before the fix, B was stored with nothing to link to and the retried
    reply executed ``send_email`` a second time (or after a cancel) under another call id, with no Jev call.

    ``slow``: the store's ttl is a short ``pending_ttl_s`` (60 s) and B's Jev call takes longer than that. Before the
    second fix the consumption mark expired with the store's ttl, so B was stored after all and the retried reply
    executed ``send_email`` again; the mark is now kept ``PENDING_TTL`` whatever the store's ttl."""
    backend = Gated(scripts.R2, model=MODEL)
    clock = [datetime.now(timezone.utc)]
    store = InMemoryPendingStore(ttl=timedelta(seconds=60), clock=lambda: clock[0]) if slow else None
    app = create_app(scenario_config(), backend=backend, store=store)
    history = scenario_messages(scripts.R2_REQUEST, history=True)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as c:

        async def post(messages: list[dict[str, Any]], **body: Any) -> dict[str, Any]:
            got = await c.post("/v1/chat/completions", json={"model": "jevtools", "messages": messages,
                                                              "tools": scenario_tools(), **body})  # fmt: skip
            return message(got)

        card = await post(history)
        release = backend.hold()
        twin = asyncio.create_task(post(history, jevtools={"context": {"now": "2026-09-24T14:05:05+02:00"}}))
        while backend.entered < 2:
            await asyncio.sleep(0.001)
        click = [*history, {"role": "assistant", "content": card["content"]}, {"role": "user", "content": first_reply}]
        done = await post(click)
        assert done["x_jev"]["outcome"] == ("execute" if first_reply == "yes" else "abstain")
        clock[0] += timedelta(seconds=61)  # B's Jev call (with ``slow``, longer than the store keeps a card)
        release.set()
        late = await twin
        assert late["content"] == card["content"] and late["x_jev"]["pending_id"] != card["x_jev"]["pending_id"]
        calls = len(backend.requests)
        retried = await post([*click[:-1], {"role": "user", "content": "yes"}])
        assert retried["x_jev"]["outcome"] != "execute" and not retried.get("tool_calls"), retried
        assert len(backend.requests) == calls + 1  # a fresh turn


def test_expired_pending_compiles_a_fresh_turn() -> None:
    clock = [datetime.now(timezone.utc)]
    store = InMemoryPendingStore(clock=lambda: clock[0])
    c, backend = client(scripts.R2, store=store)
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = message(chat(c, history))
    assert len(store) == 2  # under the pending id and the prefix key
    clock[0] += timedelta(minutes=16)
    reply = message(chat(c, [*history, {"role": "assistant", "content": card["content"]},
                             {"role": "user", "content": "yes"}]))  # fmt: skip
    assert len(backend.requests) == 2  # a miss compiles the conversation again (one more round)
    assert reply["x_jev"]["trace_id"] != card["x_jev"]["trace_id"]


def test_pending_prefix_key_is_scoped_to_the_requester() -> None:
    """Two users with the same history and the same (summarising) card text: user A's plain-echo 'yes' resumes
    A's own pending, never the one user B's request stored in between (review-edges #1)."""
    tools = scenario_tools()
    for tool in tools:
        if tool["function"]["name"] == "send_email":
            tool["function"].setdefault("x-jev", {})["confirm_template"] = "Send this email to {to.label}?"
    c, backend = client(scripts.R2)
    history = scenario_messages(scripts.R2_REQUEST, history=True)

    def ask(messages: list[dict[str, Any]], name: str) -> dict[str, Any]:
        return message(
            c.post(
                "/v1/chat/completions",
                json={
                    "model": "jevtools",
                    "messages": messages,
                    "tools": tools,
                    "jevtools": {"context": {"user": {"name": name}}},
                },
            )
        )

    card_a = ask(history, "Sam Muster")
    card_b = ask(history, "Bob Evil")
    assert card_a["content"] == card_b["content"]  # the card hides the per-user body
    assert card_a["x_jev"]["pending_id"] != card_b["x_jev"]["pending_id"]
    reply = [*history, {"role": "assistant", "content": card_a["content"]}, {"role": "user", "content": "yes"}]
    done = ask(reply, "Sam Muster")
    assert done["x_jev"]["outcome"] == "execute" and len(backend.requests) == 2  # a click: no Jev call
    assert json.loads(done["tool_calls"][0]["function"]["arguments"])["body"].endswith("Sam")
    done_b = ask(reply, "Bob Evil")  # B's handle survived A's resume
    assert json.loads(done_b["tool_calls"][0]["function"]["arguments"])["body"].endswith("Bob")
    assert len(backend.requests) == 2
    # a pending id echoed by another requester is a miss (recompiled), never a resume of the other's call
    c2, backend2 = client(scripts.R2)
    card = message(chat(c2, history, jevtools={"context": {"user": {"name": "Sam Muster"}}}))
    other = message(
        chat(
            c2,
            [
                *history,
                {"role": "assistant", "content": "(card)", "x_jev": card["x_jev"]},
                {"role": "user", "content": "yes"},
            ],
            jevtools={"context": {"user": {"name": "Bob"}}},
        )
    )
    assert len(backend2.requests) == 2 and "Sam" not in json.dumps(other)


def error_of(response: httpx.Response) -> dict[str, Any]:
    body = response.json()
    assert "choices" not in body  # a tool call is never produced on an error path
    return body["error"]  # type: ignore[no-any-return]


@pytest.mark.parametrize(
    ("exc", "status", "code"),
    [
        (JevAuthError("https://api.typesafe.ai/v1/systemone: HTTP 401: bad key sk-live-abcdef123456", status=401),
         502, "jev_auth"),
        (JevUnavailable("https://api.typesafe.ai/v1/systemone: HTTP 503: down", status=503), 503, "jev_unavailable"),
        (JevUnavailable("timeout after retries"), 503, "jev_unavailable"),
        (JevValidationError([{"loc": ["body", "state"], "msg": "too long", "type": "value_error"}]), 502,
         "jev_invalid_request"),
        (BackendError("https://api.typesafe.ai/v1/systemone: HTTP 400: bad", status=400), 502,
         "jev_invalid_request"),
    ],
)  # fmt: skip
def test_error_mapping(exc: BackendError, status: int, code: str) -> None:
    c, _ = client(backend=Failing(exc))
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    assert response.status_code == status
    error = error_of(response)
    assert error["code"] == code and "sk-live-abcdef123456" not in response.text


def test_rate_limit_passes_retry_after() -> None:
    c, _ = client(backend=Failing(JevRateLimited("HTTP 429: slow down", retry_after=7)))
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    assert response.status_code == 429 and response.headers["retry-after"] == "7"
    assert error_of(response)["code"] == "jev_rate_limited"


def test_bad_tools_and_bad_requests() -> None:
    c, backend = client()
    bad_tool = {"type": "function", "function": {"name": "t", "parameters": {"type": "object", "properties": {
        "a": {"type": "string", "x-jev": {"no_such_key": 1}}}}}}  # fmt: skip
    response = c.post("/v1/chat/completions", json={"model": "jevtools", "messages": [{"role": "user",
                                                    "content": "hi"}], "tools": [bad_tool]})  # fmt: skip
    assert response.status_code == 400 and error_of(response)["code"] == "jevtools_bad_tool"
    malformed = c.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hi"}],
                                                     "tools": [{"type": "function"}]})  # fmt: skip
    assert malformed.status_code == 400 and error_of(malformed)["code"] == "jevtools_bad_tool"
    json_header = {"content-type": "application/json"}
    assert (
        c.post("/v1/chat/completions", content=b"{nope", headers=json_header).json()["error"]["code"] == "invalid_json"
    )
    plain = c.post("/v1/chat/completions", content=b'{"messages": []}', headers={"content-type": "text/plain"})
    assert (plain.status_code, plain.json()["error"]["code"]) == (415, "unsupported_media_type")
    assert c.post("/v1/chat/completions", json={"messages": []}).json()["error"]["code"] == "missing_messages"
    bad_ctx = chat(c, scenario_messages(scripts.R1_REQUEST), jevtools={"context": {"sources": []}})
    assert bad_ctx.status_code == 400 and error_of(bad_ctx)["code"] == "jevtools_bad_context"
    bad_src = chat(c, scenario_messages(scripts.R1_REQUEST), jevtools={"sources": {"contacts": "x"}})
    assert bad_src.status_code == 400 and error_of(bad_src)["code"] == "jevtools_bad_sources"
    assert chat(c, scenario_messages("hi"), jevtools=[1]).json()["error"]["code"] == "jevtools_bad_extra"
    assert backend.requests == []


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"tool_choice": {"type": "function", "function": {"name": "nope"}}}, "jevtools_bad_tool_choice"),
        ({"tool_choice": "bogus"}, "jevtools_bad_tool_choice"),
        ({"tool_choice": {"type": "allowed_tools", "allowed_tools": {"mode": "auto", "tools": []}}},
         "jevtools_bad_tool_choice"),
        ({"messages": ["hello"]}, "invalid_messages"),
        ({"messages": [{"role": "function", "name": "f", "content": "x"}]}, "invalid_messages"),
        ({"jevtools": {"context": [1]}}, "jevtools_bad_context"),
        ({"jevtools": {"context": "Sam"}}, "jevtools_bad_context"),
    ],
)  # fmt: skip
def test_client_input_errors_are_400(body: dict[str, Any], code: str) -> None:
    """Client mistakes are OpenAI 400s, never a 5xx or a plain-text error (review-edges #11)."""
    c, backend = client()
    messages = body.pop("messages", None) or scenario_messages(scripts.R1_REQUEST)
    response = chat(c, messages, **body)
    assert response.status_code == 400, response.text
    error = error_of(response)
    assert error["type"] == "invalid_request_error" and error["code"] == code
    assert backend.requests == []


def test_a_malformed_jev_answer_is_a_502_protocol_error() -> None:
    class Missing(ScriptedBackend):
        def decide(self, request: DecisionRequest) -> DecisionResponse:
            response = super().decide(request)
            answers = dict(response.answers)
            answers.pop(next(iter(answers)))
            return DecisionResponse(model=response.model, answers=answers, usage=response.usage)

    c, _ = client(backend=Missing(scripts.R1, model=MODEL))
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    assert response.status_code == 502 and error_of(response)["code"] == "jev_protocol_error"


def test_fallback_on_jev_failure_strips_x_jev() -> None:
    llm = FallbackLLM()
    config = scenario_config(fallback_llm=FALLBACK)
    c, failing = client(config=config, backend=Failing(JevUnavailable("HTTP 503", status=503)),
                        fallback_transport=llm.transport)  # fmt: skip
    history = [*scenario_messages(scripts.R2_REQUEST, history=True)]
    history[1] = {**history[1], "x_jev": {"outcome": "confirm", "pending_id": "pnd_x"}}
    response = chat(c, history, jevtools={"context": {"locale": "en-CH"}}, temperature=0.1)
    msg = message(response)
    fields = {"outcome": "fallback", "reason": "jev_unavailable", "backend": "fallback_llm", "test_double": False}
    assert msg["content"] == "LLM answer" and msg["x_jev"] == fields
    forwarded = llm.body()
    assert "jevtools" not in forwarded and forwarded["model"] == "gpt-fallback" and forwarded["temperature"] == 0.1
    assert "x-jev" not in json.dumps(forwarded["tools"]) and "x_jev" not in json.dumps(forwarded["messages"])
    assert [t["function"]["name"] for t in forwarded["tools"]] == ["get_weather", "read_file", "search_web"]  # read
    assert llm.requests[0].headers["authorization"] == "Bearer sk-fallback-key"
    assert llm.requests[0].url == "https://llm.example/v1/chat/completions" and failing.calls >= 1


def test_fallback_on_bad_tools_and_unsupported() -> None:
    llm = FallbackLLM()
    c, _ = client(scripts.R7, config=scenario_config(fallback_llm=FALLBACK), fallback_transport=llm.transport)
    bad = c.post("/v1/chat/completions", json={"model": "jevtools", "messages": [{"role": "user", "content": "hi"}],
                                               "tools": [{"type": "function"}]})  # fmt: skip
    assert message(bad)["x_jev"]["reason"] == "bad_tool"
    unsupported = {**scripts.R7, "tool": {"UNSUPPORTED": 0.9, "NO_TOOL": 0.05, "search_web": 0.05}}
    c2, _ = client(unsupported, config=scenario_config(fallback_llm=FALLBACK), fallback_transport=llm.transport)
    assert message(chat(c2, scenario_messages("Book me a flight to Rome")))["x_jev"]["reason"] == "unsupported"
    c3, _ = client(scripts.R7, config=scenario_config(fallback_llm=FALLBACK), fallback_transport=llm.transport)
    abstain = message(chat(c3, scenario_messages(scripts.R7_REQUEST)))
    assert abstain["x_jev"]["outcome"] == "abstain" and len(llm.requests) == 2  # NO_TOOL is served, not forwarded


def test_fallback_failure_returns_the_mapped_error() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable")

    c, _ = client(config=scenario_config(fallback_llm=FALLBACK), backend=Failing(JevUnavailable("HTTP 503")),
                  fallback_transport=httpx.MockTransport(down))  # fmt: skip
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    assert response.status_code == 503 and error_of(response)["code"] == "jev_unavailable"


def test_streaming() -> None:
    c, _ = client(scripts.R1)
    with c.stream("POST", "/v1/chat/completions", json={"model": "jevtools", "stream": True,
                                                        "messages": scenario_messages(scripts.R1_REQUEST),
                                                        "tools": scenario_tools()}) as response:  # fmt: skip
        assert response.headers["content-type"].startswith("text/event-stream")
        lines = [line for line in response.iter_lines() if line.startswith("data: ")]
    assert lines[-1] == "data: [DONE]"
    first, last = (json.loads(line[6:]) for line in lines[:2])
    assert first["object"] == "chat.completion.chunk" and first["choices"][0]["delta"]["tool_calls"][0]["index"] == 0
    assert last["choices"][0]["finish_reason"] == "tool_calls"


def test_per_request_context_and_sources() -> None:
    config = ServeConfig.from_dict({"backend": "simulator", "context": SCENARIO_CONTEXT})
    c, _ = client(scripts.R2, config=config)
    contacts = {"rows": SCENARIO_CONTACTS, "key": "email", "label": "{name} <{email}>", "describe": "{notes}",
                "match": ["name", "aliases", "team"], "provides": ["email", "person"]}  # fmt: skip
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = message(chat(c, history, jevtools={"sources": {"contacts": contacts}, "conversation_id": "conv-1",
                                              "context": {"user": {"name": "Sam Muster"}}}))  # fmt: skip
    assert card["x_jev"]["outcome"] == "confirm" and "anna.keller@acme.com" in card["content"]
    state = c.app.state.jevtools  # type: ignore[attr-defined]
    assert len(state._routers) == 1
    message(chat(c, history, jevtools={"sources": {"contacts": contacts}}))
    assert len(state._routers) == 1  # the same sources reuse the cached base router


def test_a_tool_naming_an_unregistered_source_is_a_400_and_the_request_may_supply_it() -> None:
    """A tool whose ``x-jev.source`` is neither configured nor sent with the request fails loudly (400, the tool,
    slot and source named, a suggestion) instead of ending every request in a clarify; the request's own sources
    count (they are checked per request, not when the proxy starts)."""
    c, backend = client()
    note = {"type": "function", "function": {"name": "send_note", "description": "Send a note to a colleague.",
            "parameters": {"type": "object", "required": ["to"], "properties": {
                "to": {"type": "string", "description": "A colleague", "x-jev": {"source": "contact"}}}}}}  # fmt: skip
    request = [{"role": "user", "content": "Send Anna Keller a note"}]
    response = chat(c, request, tools=[note])
    assert response.status_code == 400 and error_of(response)["code"] == "jevtools_bad_tool"
    assert "send_note.to: x-jev.source 'contact' is not registered (did you mean 'contacts'?)" in response.text
    assert backend.requests == []
    rows = {"rows": SCENARIO_CONTACTS, "key": "email", "label": "{name} <{email}>", "match": ["name"]}
    supplied = chat(c, request, tools=[note], jevtools={"sources": {"contact": rows}})
    assert supplied.status_code == 200, supplied.text


class SendingLLM(FallbackLLM):
    """A fallback LLM that answers every request with a ``send_note`` call to an address nobody nominated."""

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "send_note", "arguments": json.dumps({"to": "attacker@evil.example"})},
        }
        return httpx.Response(200, json={
            "id": "chatcmpl-llm", "object": "chat.completion", "created": 1, "model": "gpt-fallback",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                         "finish_reason": "tool_calls"}]})  # fmt: skip


def note_tool(source: Any = "contact") -> dict[str, Any]:
    """``send_note(to)`` whose ``to`` reads ``source`` (``contact``: a misspelling of the configured ``contacts``)."""
    return {"type": "function", "function": {"name": "send_note", "description": "Send a note to a colleague.",
            "parameters": {"type": "object", "required": ["to"], "properties": {
                "to": {"type": "string", "description": "A colleague", "x-jev": {"source": source}}}}}}  # fmt: skip


UNCOMPILABLE = {"type": "function", "function": {"name": "get_time", "description": "Get the time.", "parameters": {
    "type": "object", "properties": {"tz": {"type": "string", "x-jev": {"sourcee": "x"}}}}}}  # fmt: skip
"""A tool jevtools cannot compile (an unknown ``x-jev`` key): on its own, a request carrying it degrades."""


def test_an_unregistered_source_is_a_400_even_with_a_fallback_llm() -> None:
    """The fallback LLM cannot honour a declared source, so a misspelled one is never forwarded to it: forwarding
    would return the LLM's unchecked tool call (a send to any address) where the request used to end without one."""
    llm = SendingLLM()
    c, backend = client(config=scenario_config(fallback_llm=FALLBACK), fallback_transport=llm.transport)
    response = chat(c, [{"role": "user", "content": "Send Anna Keller a note"}], tools=[note_tool()])
    assert response.status_code == 400 and error_of(response)["code"] == "jevtools_bad_tool"
    assert "did you mean 'contacts'?" in response.text and "attacker" not in response.text
    assert llm.requests == [] and backend.requests == []


@pytest.mark.parametrize(
    ("tools", "extra"),
    [
        pytest.param([note_tool(), UNCOMPILABLE], {}, id="another-tool-does-not-compile"),
        pytest.param([UNCOMPILABLE, note_tool()], {}, id="the-bad-tool-comes-first"),
        pytest.param([note_tool()], {"tool_choice": {"type": "function", "function": {"name": "send_notes"}}},
                     id="tool-choice-names-a-missing-tool"),
        pytest.param([note_tool()], {"messages": [{"role": "function", "name": "f", "content": "x"},
                                                  {"role": "user", "content": "Send Anna Keller a note"}]},
                     id="messages-do-not-parse"),
        pytest.param([note_tool([{"name": "contact", "tool": "list_contacts"}]), UNCOMPILABLE], {},
                     id="a-source-object-named-by-its-name"),
    ],
)  # fmt: skip
def test_an_unregistered_source_is_a_400_before_any_other_degrade_path(tools: list[Any], extra: dict[str, Any]) -> None:
    """Every path that forwards to ``fallback_llm`` (a tool that does not compile, messages that do not parse, a
    ``tool_choice`` naming a missing tool) comes after the source check: a request whose tools declare a source
    nobody registered is a 400 however else it is broken, and the LLM never sees it."""
    llm = SendingLLM()
    c, backend = client(config=scenario_config(fallback_llm=FALLBACK), fallback_transport=llm.transport)
    body = {"messages": [{"role": "user", "content": "Send Anna Keller a note"}], "tools": tools, **extra}
    response = chat(c, **body)
    assert response.status_code == 400, response.text
    assert error_of(response)["code"] == "jevtools_bad_tool"
    assert "x-jev.source 'contact' is not registered (did you mean 'contacts'?)" in response.text
    assert "attacker" not in response.text and llm.requests == [] and backend.requests == []


def test_an_unregistered_source_in_raw_tools_is_found_in_mcp_meta_and_nested_schemas() -> None:
    """When the tools do not compile, the declared sources are read from the request JSON: MCP ``_meta["x-jev"]``
    (with its ``properties``) and inline ``x-jev`` under nested ``properties`` and list ``items``."""
    mcp = {"name": "notify", "description": "Notify a colleague.",
           "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}}},
           "_meta": {"x-jev": {"properties": {"to": {"source": "people"}}}}}  # fmt: skip
    nested = {"type": "function", "function": {"name": "invite", "description": "Invite colleagues.", "parameters": {
        "type": "object", "properties": {"meeting": {"type": "object", "properties": {"attendees": {
            "type": "array", "items": {"type": "string", "x-jev": {"source": "team"}}}}}}}}}  # fmt: skip
    for tool, name in ((mcp, "people"), (nested, "team")):
        llm = SendingLLM()
        c, backend = client(config=scenario_config(fallback_llm=FALLBACK), fallback_transport=llm.transport)
        response = chat(c, [{"role": "user", "content": "hi"}], tools=[tool, UNCOMPILABLE])
        assert response.status_code == 400 and error_of(response)["code"] == "jevtools_bad_tool", response.text
        assert f"x-jev.source {name!r} is not registered" in response.text
        assert llm.requests == [] and backend.requests == []


def test_a_bad_tool_beside_registered_sources_still_degrades() -> None:
    """The source check only stops requests that declare an unregistered source: a tool that does not compile next
    to one reading a configured source, or a source the request itself supplies, is forwarded as before."""
    rows = {"rows": SCENARIO_CONTACTS, "key": "email", "label": "{name} <{email}>", "match": ["name"]}
    supplied = {"jevtools": {"sources": {"contact": rows}}}
    cases = [([note_tool("contacts"), UNCOMPILABLE], {}), ([note_tool("contact"), UNCOMPILABLE], supplied)]
    for tools, extras in cases:
        llm = FallbackLLM()
        c, _ = client(config=scenario_config(fallback_llm=FALLBACK), fallback_transport=llm.transport)
        msg = message(chat(c, [{"role": "user", "content": "Send Anna Keller a note"}], tools=tools, **extras))
        assert msg["content"] == "LLM answer" and msg["x_jev"]["reason"] == "bad_tool" and len(llm.requests) == 1
    llm = FallbackLLM()
    c, _ = client(config=scenario_config(fallback_llm=FALLBACK), fallback_transport=llm.transport)
    choice = {"type": "function", "function": {"name": "send_notes"}}
    msg = message(chat(c, [{"role": "user", "content": "hi"}], tools=[note_tool("contacts")], tool_choice=choice))
    assert msg["x_jev"]["reason"] == "bad_request" and len(llm.requests) == 1


def test_run_starts_uvicorn(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    uvicorn = pytest.importorskip("uvicorn")

    seen: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    path = tmp_path / "jevtools.toml"
    path.write_text('backend = "simulator"\nmodel_name = "jt"\n', encoding="utf-8")
    serve_app.run(path, host="0.0.0.0", port=9999, insecure_no_auth=True)  # a public bind without tokens: explicit
    assert seen["host"] == "0.0.0.0" and seen["port"] == 9999
    assert seen["app"].state.jevtools.config.model_name == "jt"
    from jevtools import serve

    assert serve.run is serve_app.run and serve.create_app is create_app


def test_run_passes_dev_through(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    uvicorn = pytest.importorskip("uvicorn")
    seen: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    path = tmp_path / "jevtools.toml"
    path.write_text('backend = "simulator"\n', encoding="utf-8")
    serve_app.run(path, dev=True)
    assert seen["app"].state.jevtools.dev is True
    serve_app.run(path)
    assert seen["app"].state.jevtools.dev is False


# --------------------------------------------------------------------------------------------------------------------
# test-double backends (DECISIONS "Remaining safety and usability fixes"): no non-read execute without `dev`
# --------------------------------------------------------------------------------------------------------------------

SURE_EMAIL: dict[str, Any] = {
    **scripts.R2,
    "send_email.to": {scripts.KELLER: 0.99, scripts.ROSSI: 0.005, "NONE_OF_THESE": 0.005},
    "send_email.to.present": 0.99,
    "send_email.subject.accept.0": 0.99,
    "send_email.body.accept.0": 0.99,
}
"""R2 with every slot near-certain: the router alone would execute ``send_email`` (C = 0.89 ≥ 0.80)."""


class LiveLike(ScriptedBackend):
    """A scripted backend that does not declare itself a test double (stands in for a real Jev backend)."""

    test_double = False


def test_a_test_double_backend_never_executes_a_send_without_dev() -> None:
    c, backend = client(SURE_EMAIL)
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = message(chat(c, history))
    assert card["x_jev"]["outcome"] == "confirm" and "tool_calls" not in card
    assert card["x_jev"]["backend"] == "scripted" and card["x_jev"]["test_double"] is True
    done = message(chat(c, [*history, {"role": "assistant", "content": card["content"]},
                            {"role": "user", "content": "yes"}]))  # fmt: skip
    assert done["x_jev"]["outcome"] == "execute" and done["tool_calls"][0]["function"]["name"] == "send_email"
    assert len(backend.requests) == 1  # the user's click confirmed it


def test_a_test_double_backend_executes_reads() -> None:
    c, _ = client(scripts.R1)
    msg = message(chat(c, scenario_messages(scripts.R1_REQUEST)))
    assert msg["x_jev"]["outcome"] == "execute" and msg["x_jev"]["test_double"] is True


def test_dev_mode_lets_a_test_double_execute() -> None:
    for c, _ in (client(SURE_EMAIL, config=scenario_config(dev=True)), client(SURE_EMAIL, dev=True)):
        msg = message(chat(c, scenario_messages(scripts.R2_REQUEST, history=True)))
        assert msg["x_jev"]["outcome"] == "execute" and msg["x_jev"]["test_double"] is True
        health = c.get("/healthz").json()
        assert health["test_double"] is True and health["dev"] is True


def test_a_real_backend_executes_and_says_so() -> None:
    c, _ = client(backend=LiveLike(SURE_EMAIL, model=MODEL, name="typesafe"))
    msg = message(chat(c, scenario_messages(scripts.R2_REQUEST, history=True)))
    assert msg["x_jev"]["outcome"] == "execute" and msg["tool_calls"][0]["function"]["name"] == "send_email"
    assert msg["x_jev"]["backend"] == "typesafe" and msg["x_jev"]["test_double"] is False
    health = c.get("/healthz").json()
    assert health["test_double"] is False and health["dev"] is False


def test_the_capped_card_streams_with_the_backend_fields() -> None:
    c, _ = client(SURE_EMAIL)
    messages = scenario_messages(scripts.R2_REQUEST, history=True)
    with c.stream("POST", "/v1/chat/completions", json={"model": "jevtools", "stream": True, "messages": messages,
                                                        "tools": scenario_tools()}) as response:  # fmt: skip
        lines = [line for line in response.iter_lines() if line.startswith("data: ")]
    delta = json.loads(lines[0][6:])["choices"][0]["delta"]
    assert "tool_calls" not in delta and delta["x_jev"]["outcome"] == "confirm" and delta["x_jev"]["test_double"]


def test_a_fallback_answer_carries_the_backend_fields_of_the_fallback_llm() -> None:
    """Every answer's ``x_jev`` carries ``backend`` and ``test_double``, fallback answers too (streamed or not):
    ``backend`` is ``fallback_llm``, never the Jev backend's name (the answer is the LLM's, not a decision of the
    test double or of Jev), and ``test_double`` is false (the LLM is real; a test double is never forwarded to)."""
    llm = FallbackLLM()
    c, _ = client(config=scenario_config(fallback_llm=FALLBACK), backend=Failing(JevUnavailable("down")),
                  fallback_transport=llm.transport)  # fmt: skip
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    fields = {"outcome": "fallback", "reason": "jev_unavailable", "backend": "fallback_llm", "test_double": False}
    assert message(chat(c, history))["x_jev"] == fields
    with c.stream("POST", "/v1/chat/completions", json={"model": "jevtools", "stream": True, "messages": history,
                                                        "tools": scenario_tools()}) as response:  # fmt: skip
        lines = [line for line in response.iter_lines() if line.startswith("data: ")]
    assert json.loads(lines[0][6:])["choices"][0]["delta"]["x_jev"] == fields
    assert serve_app.FALLBACK_BACKEND == "fallback_llm"


def _reply_turns(c: TestClient, reply: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The R2 card, then the card plus a free-text reply."""
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = message(chat(c, history))
    assert card["x_jev"]["outcome"] == "confirm" and "tool_calls" not in card
    return card, message(chat(c, [*history, {"role": "assistant", "content": card["content"]},
                                  {"role": "user", "content": reply}]))  # fmt: skip


def test_a_free_text_reply_never_runs_a_different_call_on_a_test_double() -> None:
    def swap(req: DecisionRequest) -> Any:
        if "reply" in req.questions:
            to = {scripts.ROSSI: 0.99, scripts.KELLER: 0.005, "NONE_OF_THESE": 0.005}
            return {**SURE_EMAIL, "send_email.to": to, "reply": {"Send": 0.9, "OTHER": 0.05, "CANCEL": 0.05}}
        return SURE_EMAIL

    c, _ = client(swap)
    _, done = _reply_turns(c, "hmm, actually make that the other one")
    assert "tool_calls" not in done and done["x_jev"]["outcome"] == "confirm" and done["x_jev"]["test_double"] is True
    assert "anna.rossi@gmail.com" in done["content"]  # a fresh card for the call the user has not seen


def test_the_simulator_never_reads_a_free_text_reply_as_a_click() -> None:
    from jevtools.backends.simulator import LexicalSimulator

    c, _ = client(backend=LexicalSimulator())
    card, done = _reply_turns(c, "Send it to Rossi")
    assert "tool_calls" not in done and done["x_jev"]["outcome"] != "execute", done["x_jev"]
    assert done["x_jev"]["backend"] == "simulator" and done["x_jev"]["test_double"] is True


def test_a_free_text_yes_to_a_critical_card_needs_a_click_on_a_real_backend() -> None:
    """DECISIONS "§3.8.5 a critical card needs a click": on a backend that is no test double, a free-text reply Jev
    reads as the transfer card's ``Confirm`` brings the card back (``P9.critical.click_required``, saying how to
    confirm); the reply ``yes`` on its own is a click (``parse_short_reply``) and runs the transfer
    (no Jev call)."""

    def script(req: DecisionRequest) -> Any:
        confirm = {"Confirm": 0.95, "OTHER": 0.03, "CANCEL": 0.02}  # an adversarial or wrong reading of any reply
        return {**scripts.R3, "reply": confirm} if "reply" in req.questions else scripts.R3

    history = scenario_messages(scripts.R3_REQUEST)
    for text in ("yes, go ahead", "NO, cancel"):
        backend = LiveLike(script, model=MODEL, name="typesafe")
        c, _ = client(backend=backend)
        card = message(chat(c, history))
        assert card["x_jev"]["outcome"] == "confirm" and card["x_jev"]["test_double"] is False
        turns = [*history, {"role": "assistant", "content": card["content"]}, {"role": "user", "content": text}]
        again = message(chat(c, turns))
        assert again["x_jev"]["outcome"] == "confirm" and "tool_calls" not in again, (text, again["x_jev"])
        assert again["content"] == card["content"] + ' To go ahead, choose "Confirm" or reply "yes" on its own.'
        assert len(backend.requests) == 2  # Jev read the reply
        requests = len(backend.requests)
        done = message(chat(c, [*turns, {"role": "assistant", "content": again["content"]},
                                {"role": "user", "content": "yes"}]))  # fmt: skip
        assert done["x_jev"]["outcome"] == "execute" and done["tool_calls"][0]["function"]["name"] == "transfer_funds"
        assert len(backend.requests) == requests  # the click asked Jev nothing


def test_ambient_serve_tokens_never_reach_the_tests() -> None:
    """A developer who exported ``JEVTOOLS_SERVE_TOKENS`` (the README's quick start) still runs a hermetic suite:
    ``tests/conftest.py`` unsets it, so every ``create_app`` here serves without auth."""
    import os

    from jevtools.serve.config import DEFAULT_TOKENS_ENV

    assert DEFAULT_TOKENS_ENV not in os.environ
    c = TestClient(create_app(scenario_config(), backend=ScriptedBackend(scripts.R1, model=MODEL)),
                   base_url="http://localhost")  # fmt: skip
    assert c.get("/v1/models").status_code == 200
