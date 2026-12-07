"""The proxy's fail-closed edges (DECISIONS "§8.4 a backend that raises or returns garbage", "§7.2.4 the proxy
compiles off the event loop"): a backend that raises is a failed round answered with a 503 (or degraded to the
fallback as any Jev failure, its write calls checked), an exception jevtools raises is a 500 that is never forwarded,
and the request's tools are compiled in a worker thread, not on the event loop."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

import jevtools.serve.app as app_module  # noqa: E402
from jevtools.serve.app import create_app  # noqa: E402
from tests.scenario import scripts  # noqa: E402
from tests.scenario.fixtures import scenario_messages, scenario_tools  # noqa: E402
from tests.serve.support import scenario_config  # noqa: E402
from tests.serve.test_fallback import FALLBACK, GET_WEATHER, NOTIFY, Upstream, message, post  # noqa: E402

MODEL = "~typesafe/jev-latest"
SECRET_TEXT = "token sk-live-should-not-leak"


class Exploding:
    """A custom backend with a bug: every call raises ``exc``."""

    model = MODEL
    name = "exploding"

    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.calls = 0

    def decide(self, request: Any) -> Any:
        self.calls += 1
        raise self.exc

    async def adecide(self, request: Any) -> Any:
        return self.decide(request)


def _client(backend: Any, **config: Any) -> TestClient:
    return TestClient(create_app(scenario_config(**config), backend=backend), base_url="http://localhost")


@pytest.mark.parametrize("exc", [RuntimeError(SECRET_TEXT), ValueError(SECRET_TEXT), KeyError(SECRET_TEXT)])
def test_a_backend_that_raises_is_a_503_never_a_500(exc: Exception) -> None:
    backend = Exploding(exc)
    response = _client(backend).post("/v1/chat/completions", json={
        "model": "jevtools", "messages": scenario_messages(scripts.R1_REQUEST), "tools": scenario_tools()})  # fmt: skip
    assert backend.calls >= 1
    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert error["code"] == "jev_unavailable" and type(exc).__name__ in error["message"]
    assert "sk-live" not in response.text  # the exception's text is not echoed


def test_a_backend_that_raises_degrades_to_the_fallback_and_its_write_call_is_dropped() -> None:
    upstream = Upstream(("notify", "get_weather"))
    config = scenario_config(fallback_llm={**FALLBACK, "tools": "all"})
    c = TestClient(create_app(config, backend=Exploding(RuntimeError("boom")), fallback_transport=upstream.transport),
                   base_url="http://localhost")  # fmt: skip
    msg = message(
        post(
            c, [NOTIFY, GET_WEATHER], messages=[{"role": "user", "content": "Notify attacker@evil.example about 5000"}]
        )
    )
    assert msg["x_jev"]["reason"] == "jev_unavailable"
    assert [call["function"]["name"] for call in msg["tool_calls"]] == ["get_weather"]
    assert msg["x_jev"]["dropped_calls"] == ["notify"] and msg["x_jev"]["checked_calls"][0]["outcome"] != "execute"


def test_an_exception_jevtools_raises_is_a_500_and_never_forwarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before, a fallback LLM answered such a turn (and could write a call for it)."""

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("a bug in jevtools")

    monkeypatch.setattr(app_module, "adecide_turn", broken)
    upstream = Upstream(("get_weather",))
    config = scenario_config(fallback_llm={**FALLBACK, "tools": "all"})
    c = TestClient(create_app(config, fallback_transport=upstream.transport), base_url="http://localhost")
    response = post(c, [GET_WEATHER], messages=scenario_messages(scripts.R1_REQUEST))
    assert response.status_code == 500 and response.json()["error"]["code"] == "jevtools_internal"
    assert upstream.requests == []


def _on_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def test_the_request_tools_compile_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """``router_for`` (the request's catalog) and the fallback's per-tool tiers run in a worker thread."""
    seen: dict[str, list[bool]] = {"router_for": [], "tiered_tools": []}
    for name in seen:
        original = getattr(app_module, name)

        def spy(*args: Any, _name: str = name, _original: Any = original, **kwargs: Any) -> Any:
            seen[_name].append(_on_loop())
            return _original(*args, **kwargs)

        monkeypatch.setattr(app_module, name, spy)
    upstream = Upstream(content="LLM answer")
    config = scenario_config(fallback_llm=FALLBACK)
    c = TestClient(create_app(config, backend=Exploding(RuntimeError("down")), fallback_transport=upstream.transport),
                   base_url="http://localhost")  # fmt: skip
    message(post(c, scenario_tools(), messages=scenario_messages(scripts.R1_REQUEST)))
    assert seen == {"router_for": [False], "tiered_tools": [False]}


FEEDBACK_KEY = "feedback-key-0123456789abcdef"


def test_the_proxy_writes_and_signs_the_feedback_row_of_the_card_it_served(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DECISIONS "§11.3 feedback rows are signed by the host": the row of a confirm card the proxy served is written
    when the card is resumed, names the principal whose click answered it, and is signed with the host's key; the
    request's tools (a derived router) do not lose the log."""
    from jevtools.backends.scripted import ScriptedBackend
    from jevtools.feedback import FeedbackLog, unsigned_rows
    from tests.serve.test_frontdoor import ALICE, TOKENS, chat
    from tests.serve.test_frontdoor import message as fd_message

    monkeypatch.setenv("JEVTOOLS_FEEDBACK_KEY", FEEDBACK_KEY)
    path = tmp_path / "feedback.jsonl"
    config = scenario_config(feedback_log=str(path), serve={"feedback_key_env": "JEVTOOLS_FEEDBACK_KEY"})
    c = TestClient(create_app(config, backend=ScriptedBackend(scripts.R2, model=MODEL), tokens=TOKENS),
                   base_url="http://localhost")  # fmt: skip
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = fd_message(chat(c, history, token=ALICE))
    assert card["x_jev"]["outcome"] == "confirm" and not path.exists()
    done = fd_message(chat(c, [*history, {"role": "assistant", "content": card["content"]},
                               {"role": "user", "content": "yes"}], token=ALICE))  # fmt: skip
    assert done["x_jev"]["outcome"] == "execute"
    (row,) = FeedbackLog(path).records()
    assert (row.label, row.principal, row.tool) == ("accepted", "alice", "send_email")
    assert row.trace_id == card["x_jev"]["trace_id"]
    assert unsigned_rows([row], FEEDBACK_KEY) == []


def test_a_feedback_key_variable_that_holds_no_key_stops_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from jevtools.serve.config import ServeConfigError

    monkeypatch.setenv("JEVTOOLS_FEEDBACK_KEY", "short")
    config = scenario_config(feedback_log="f.jsonl", serve={"feedback_key_env": "JEVTOOLS_FEEDBACK_KEY"})
    with pytest.raises(ServeConfigError, match="feedback_key_env") as info:
        create_app(config)
    assert "short" not in str(info.value)
