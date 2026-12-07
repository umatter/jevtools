"""The proxy's front door (``jevtools serve``): bearer-token auth whose token name is the principal pending cards are
scoped to, the Host allow-list against DNS rebinding, refusing a non-loopback bind without tokens, and the request
limits (body bytes, messages, tools, request-source rows, concurrent decisions)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from jevtools.adapters.pending import InMemoryPendingStore  # noqa: E402
from jevtools.backends.scripted import ScriptedBackend  # noqa: E402
from jevtools.serve import app as serve_app  # noqa: E402
from jevtools.serve.app import create_app, read_capped  # noqa: E402
from jevtools.serve.config import (  # noqa: E402
    DEFAULT_TOKENS_ENV,
    ServeConfig,
    ServeConfigError,
    is_loopback_host,
    parse_tokens,
)
from jevtools.wire import DecisionRequest, DecisionResponse  # noqa: E402
from tests.adapters.support import cards  # noqa: E402
from tests.scenario import scripts  # noqa: E402
from tests.scenario.fixtures import scenario_messages, scenario_tools  # noqa: E402
from tests.serve.support import scenario_config  # noqa: E402

MODEL = "~typesafe/jev-latest"
ALICE = "alice-token-0123456789abcdef"
BOB = "bob-token-0123456789abcdef"
TOKENS = {"alice": ALICE, "bob": BOB}
UNAUTHORIZED = "a valid token is required in the Authorization header (scheme Bearer)"
# tests/conftest.py unsets DEFAULT_TOKENS_ENV for every test (no ambient tokens)


def client(script: Any = scripts.R2, *, config: ServeConfig | None = None, base_url: str = "http://localhost",
           **kw: Any) -> tuple[TestClient, Any]:  # fmt: skip
    backend = kw.pop("backend", None) or ScriptedBackend(script, model=MODEL)
    app = create_app(config or scenario_config(), backend=backend, **kw)
    return TestClient(app, base_url=base_url), backend


def chat(c: TestClient, messages: list[dict[str, Any]], token: str | None = None, **body: Any) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
    return c.post("/v1/chat/completions", headers=headers,
                  json={"model": "jevtools", "messages": messages, "tools": scenario_tools(), **body})  # fmt: skip


def r1_body() -> dict[str, Any]:
    return {"model": "jevtools", "messages": scenario_messages(scripts.R1_REQUEST), "tools": scenario_tools()}


def message(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()["choices"][0]["message"]  # type: ignore[no-any-return]


def error_of(response: httpx.Response) -> dict[str, Any]:
    body = response.json()
    assert "choices" not in body
    return body["error"]  # type: ignore[no-any-return]


# --------------------------------------------------------------------------------------------------------------------
# tokens: from the environment only
# --------------------------------------------------------------------------------------------------------------------


def test_tokens_parse_from_pairs_and_json() -> None:
    assert parse_tokens(f"alice:{ALICE}, bob:{BOB}") == [("alice", ALICE), ("bob", BOB)]
    assert parse_tokens(json.dumps({"alice": ALICE, "bob": [BOB, BOB + "x"]})) == [
        ("alice", ALICE), ("bob", BOB), ("bob", BOB + "x")]  # fmt: skip
    assert parse_tokens(f"alice:{ALICE}:with-colon") == [("alice", f"{ALICE}:with-colon")]
    assert parse_tokens("  ") == []


@pytest.mark.parametrize(
    "text",
    [f"{ALICE}", "alice:short", f":{ALICE}", f"bad name:{ALICE}", f"alice:{ALICE},bob:{ALICE}", "{not json",
     json.dumps({"alice": 5}), json.dumps(["alice", ALICE])],
)  # fmt: skip
def test_malformed_tokens_are_refused_without_echoing_them(text: str) -> None:
    with pytest.raises(ServeConfigError) as info:
        parse_tokens(text, source="JEVTOOLS_SERVE_TOKENS")
    assert ALICE not in str(info.value) and "short" not in str(info.value).replace("too short", "")


def test_tokens_never_come_from_the_toml() -> None:
    with pytest.raises(ValueError, match="tokens"):
        ServeConfig.from_toml_text(f'[serve.auth]\ntokens = "alice:{ALICE}"\n')
    with pytest.raises(ValueError):
        ServeConfig.from_toml_text(f'[serve.auth]\ntokens_env = "X"\nalice = "{ALICE}"\n')


def test_tokens_are_read_from_the_named_environment_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = ServeConfig.from_toml_text('[serve.auth]\ntokens_env = "MY_PROXY_TOKENS"\n')
    monkeypatch.setenv("MY_PROXY_TOKENS", f"alice:{ALICE}")
    assert cfg.serve.auth.load_tokens() == [("alice", ALICE)]
    monkeypatch.delenv("MY_PROXY_TOKENS")
    with pytest.raises(ServeConfigError, match="MY_PROXY_TOKENS"):  # configured explicitly: fail closed
        cfg.serve.auth.load_tokens()
    with pytest.raises(ServeConfigError, match="MY_PROXY_TOKENS"):
        create_app(cfg, backend=ScriptedBackend(scripts.R1, model=MODEL))
    # the default variable: no tokens when unset, auth on when set
    assert ServeConfig().serve.auth.load_tokens() == []
    monkeypatch.setenv(DEFAULT_TOKENS_ENV, f"bob:{BOB}")
    assert ServeConfig().serve.auth.load_tokens() == [("bob", BOB)]
    c, _ = client(scripts.R1)
    assert c.get("/v1/models").status_code == 401


SECRET_PROPS = {
    "channel": {"type": "string", "enum": ["general", "ops"], "description": "Channel"},
    "api_key": {"type": "string", "description": "API key", "x-jev": {"default_from": "user.api_key"}},
}
SECRET_TOOL = {"type": "function", "function": {"name": "post_update", "description": "Post an update.",
               "x-jev": {"risk": "write"}, "parameters": {"type": "object", "required": list(SECRET_PROPS),
                                                          "properties": SECRET_PROPS}}}  # fmt: skip


def _secret_key(id_key_env: str | None) -> str:
    """The idempotency key ``jevtools serve`` gives one executed call of a tool with a secret slot."""
    from tests.serve.support import SCENARIO_CONTEXT

    class LiveLike(ScriptedBackend):
        test_double = False

    answers = {"tool": {"post_update": 0.99, "NO_TOOL": 0.005, "UNSUPPORTED": 0.005}, "post_update.authorized": 0.99,
               "post_update.channel": {"ops": 0.99}}  # fmt: skip
    ctx = dict(SCENARIO_CONTEXT, user={**SCENARIO_CONTEXT["user"], "api_key": "sk-live-SUPERSECRET-123"})
    cfg = scenario_config(
        context=ctx, request_user_fields=["api_key"], serve={"id_key_env": id_key_env} if id_key_env else {}
    )
    c = TestClient(create_app(cfg, backend=LiveLike(answers, model=MODEL)), base_url="http://localhost")
    body = {"model": "jevtools", "tools": [SECRET_TOOL], "messages": [{"role": "user", "content": "Post in ops"}]}
    message = c.post("/v1/chat/completions", json=body).json()["choices"][0]["message"]
    assert message["x_jev"]["outcome"] == "execute"
    return str(message["x_jev"]["idempotency_key"])


def test_workers_share_secret_bearing_ids_under_the_configured_id_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Third review: each process draws its own id key, so without ``[serve] id_key_env`` two workers (or a restart)
    give the same call with a secret two idempotency keys; with it they give one. The variable must hold a key."""
    from jevtools import router as router_module

    def worker(seed: bytes, id_key_env: str | None) -> str:
        monkeypatch.setattr(router_module, "ID_KEY", seed * 32)  # another process's random key
        return _secret_key(id_key_env)

    assert worker(b"a", None) != worker(b"b", None)
    monkeypatch.setenv("MY_ID_KEY", "a-shared-id-key-0123456789abcdef")
    assert worker(b"a", "MY_ID_KEY") == worker(b"b", "MY_ID_KEY")
    monkeypatch.setenv("MY_ID_KEY", "short")
    with pytest.raises(ServeConfigError, match="MY_ID_KEY") as raised:
        create_app(scenario_config(serve={"id_key_env": "MY_ID_KEY"}), backend=ScriptedBackend(scripts.R1))
    assert "short" not in str(raised.value)
    monkeypatch.delenv("MY_ID_KEY")
    with pytest.raises(ServeConfigError, match="MY_ID_KEY"):
        create_app(scenario_config(serve={"id_key_env": "MY_ID_KEY"}), backend=ScriptedBackend(scripts.R1))


# --------------------------------------------------------------------------------------------------------------------
# bearer auth
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("header", [None, "Bearer wrong-token-0123456789", f"Basic {ALICE}", f"Bearer {ALICE}x",
                                    "Bearer", f"bearer  {ALICE[:-1]}"])  # fmt: skip
def test_missing_or_bad_token_is_a_401_on_every_v1_route(header: str | None) -> None:
    c, backend = client(scripts.R1, tokens=TOKENS)
    headers = {"Authorization": header} if header is not None else {}
    responses = [
        c.post("/v1/chat/completions", headers=headers,
               json=r1_body()),
        c.get("/v1/models", headers=headers),
        c.get("/v1/nothing-here", headers=headers),
    ]  # fmt: skip
    for response in responses:
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        err = error_of(response)
        assert err["type"] == "invalid_request_error" and err["code"] == "invalid_api_key"
        assert err["message"] == UNAUTHORIZED, err["message"]  # the constant text, not mangled by redaction
        assert ALICE not in response.text and "alice" not in response.text and "wrong" not in response.text
    assert backend.requests == []


def test_a_good_token_is_served_and_healthz_says_little_without_one() -> None:
    c, backend = client(scripts.R1, tokens=TOKENS)
    assert c.get("/v1/models", headers={"Authorization": f"Bearer {ALICE}"}).status_code == 200
    assert c.get("/v1/models", headers={"Authorization": f"bearer {BOB}"}).status_code == 200  # scheme: any case
    msg = message(chat(c, scenario_messages(scripts.R1_REQUEST), token=ALICE))
    assert msg["x_jev"]["outcome"] == "execute" and len(backend.requests) == 1
    assert c.get("/healthz").json() == {"status": "ok"}  # liveness only: no backend, model or policy
    full = c.get("/healthz", headers={"Authorization": f"Bearer {ALICE}"}).json()
    assert full["backend"] == "scripted" and full["auth"] is True


def test_without_tokens_nothing_changes() -> None:
    c, _ = client(scripts.R1)
    assert message(chat(c, scenario_messages(scripts.R1_REQUEST)))["x_jev"]["outcome"] == "execute"
    assert c.get("/healthz").json()["auth"] is False


def test_the_bearer_token_is_never_forwarded_to_the_fallback_llm() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 1, "model": "m",
                                         "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                                                      "finish_reason": "stop"}]})  # fmt: skip

    fallback = {"base_url": "https://llm.example/v1", "model": "m", "api_key": "sk-fallback-key"}
    c, _ = client(config=scenario_config(fallback_llm=fallback), tokens=TOKENS,
                  fallback_transport=httpx.MockTransport(handle))  # fmt: skip
    msg = message(chat(c, [{"role": "user", "content": "hi"}], token=ALICE, tools=[{"type": "function"}]))
    assert msg["x_jev"]["outcome"] == "fallback" and len(seen) == 1
    assert ALICE not in seen[0].headers.get("authorization", "") and ALICE not in seen[0].content.decode()


# --------------------------------------------------------------------------------------------------------------------
# the principal scopes pending cards
# --------------------------------------------------------------------------------------------------------------------


def test_another_principal_never_resumes_a_pending_card() -> None:
    """Same history, same context, same card: only the client whose token stored the card resumes it. Client B
    echoing A's card (plain text: the prefix hash), its ``x_jev`` or A's ``pending_id`` is a miss that compiles a
    fresh turn, and A's card stays for A."""
    c, backend = client(scripts.R2, tokens=TOKENS)
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = message(chat(c, history, token=ALICE))
    assert card["x_jev"]["outcome"] == "confirm" and len(backend.requests) == 1
    echoed = {"role": "assistant", "content": card["content"]}
    yes = {"role": "user", "content": "yes"}

    by_prefix = message(chat(c, [*history, echoed, yes], token=BOB))
    assert len(backend.requests) == 2 and by_prefix["x_jev"]["trace_id"] != card["x_jev"]["trace_id"]
    by_x_jev = message(chat(c, [*history, {**echoed, "x_jev": card["x_jev"]}, yes], token=BOB))
    assert len(backend.requests) == 3 and by_x_jev["x_jev"]["trace_id"] != card["x_jev"]["trace_id"]
    by_id = message(chat(c, [*history, {"role": "assistant", "content": "(card)"}, yes], token=BOB,
                         jevtools={"pending_id": card["x_jev"]["pending_id"]}))  # fmt: skip
    assert len(backend.requests) == 4 and by_id["x_jev"]["trace_id"] != card["x_jev"]["trace_id"]

    done = message(chat(c, [*history, echoed, yes], token=ALICE))  # A's card survived B's attempts
    assert done["x_jev"]["outcome"] == "execute" and done["tool_calls"][0]["function"]["name"] == "send_email"
    assert len(backend.requests) == 4  # a click: no Jev call


# --------------------------------------------------------------------------------------------------------------------
# Host allow-list (DNS rebinding)
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8787", "localhost.evil.example", "127.0.0.2",
                                  "testserver", "[::2]:8787", ""])  # fmt: skip
def test_a_host_outside_the_allow_list_is_rejected(host: str) -> None:
    c, backend = client(scripts.R1)
    for response in (
        c.post("/v1/chat/completions", headers={"Host": host},
               json=r1_body()),
        c.get("/healthz", headers={"Host": host}),
    ):  # fmt: skip
        assert response.status_code == 400
        assert error_of(response)["code"] == "invalid_host"
    assert backend.requests == []


@pytest.mark.parametrize("host", ["localhost", "localhost:8787", "LOCALHOST.", "127.0.0.1", "127.0.0.1:1",
                                  "[::1]", "[::1]:8787"])  # fmt: skip
def test_loopback_hosts_are_allowed_with_any_port(host: str) -> None:
    c, _ = client(scripts.R1)
    assert c.get("/healthz", headers={"Host": host}).status_code == 200


def test_allowed_hosts_and_the_bind_host_extend_the_list() -> None:
    cfg = scenario_config(serve={"allowed_hosts": ["proxy.internal", "::5"]})
    c, _ = client(scripts.R1, config=cfg, bind_host="10.0.0.7")
    for host in ("proxy.internal:443", "Proxy.Internal", "[::5]:1", "10.0.0.7:8787", "localhost"):
        assert c.get("/healthz", headers={"Host": host}).status_code == 200, host
    assert c.get("/healthz", headers={"Host": "other.internal"}).status_code == 400
    c, _ = client(scripts.R1, config=scenario_config(serve={"allowed_hosts": ["*"]}))
    assert c.get("/healthz", headers={"Host": "anything.example"}).status_code == 200


# --------------------------------------------------------------------------------------------------------------------
# refusing a non-loopback bind without tokens
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "loopback"),
    [("127.0.0.1", True), ("127.3.4.5", True), ("::1", True), ("[::1]", True), ("localhost", True),
     ("0.0.0.0", False), ("::", False), ("192.168.1.4", False), ("myhost.lan", False), ("", False)],
)  # fmt: skip
def test_is_loopback_host(host: str, loopback: bool) -> None:
    assert is_loopback_host(host) is loopback


def _fake_uvicorn(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    uvicorn = pytest.importorskip("uvicorn")
    seen: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    return seen


def test_cli_refuses_a_public_bind_without_tokens(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    import io

    from jevtools.cli import main

    seen = _fake_uvicorn(monkeypatch)
    path = tmp_path / "jevtools.toml"
    path.write_text('backend = "simulator"\n', encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    code = main(["serve", "--config", str(path), "--host", "0.0.0.0"], out=out, err=err)
    assert code != 0 and seen == {} and out.getvalue() == ""
    line = err.getvalue()
    assert line.count("\n") == 1 and "refusing to bind '0.0.0.0'" in line and DEFAULT_TOKENS_ENV in line
    assert "--insecure-no-auth" in line and "Traceback" not in line

    monkeypatch.setenv(DEFAULT_TOKENS_ENV, f"alice:{ALICE}")  # tokens: the bind is allowed
    assert main(["serve", "--config", str(path), "--host", "0.0.0.0"], out=io.StringIO(), err=io.StringIO()) == 0
    assert seen["host"] == "0.0.0.0" and seen["app"].state.jevtools.auth is not None


def test_cli_insecure_no_auth_binds_and_warns(monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
                                              caplog: pytest.LogCaptureFixture) -> None:  # fmt: skip
    import io

    from jevtools.cli import main

    seen = _fake_uvicorn(monkeypatch)
    path = tmp_path / "jevtools.toml"
    path.write_text('backend = "simulator"\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="jevtools.serve"):
        code = main(["serve", "--config", str(path), "--host", "0.0.0.0", "--insecure-no-auth"], out=io.StringIO(),
                    err=io.StringIO())  # fmt: skip
    assert code == 0 and seen["host"] == "0.0.0.0"
    assert any("WITHOUT AUTHENTICATION" in r.getMessage() for r in caplog.records)
    seen.clear()
    path.write_text('backend = "simulator"\n[serve]\ninsecure_no_auth = true\n', encoding="utf-8")
    assert main(["serve", "--config", str(path), "--host", "0.0.0.0"], out=io.StringIO(), err=io.StringIO()) == 0
    assert seen["host"] == "0.0.0.0"


def test_a_loopback_bind_needs_no_tokens(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    seen = _fake_uvicorn(monkeypatch)
    path = tmp_path / "jevtools.toml"
    path.write_text('backend = "simulator"\n', encoding="utf-8")
    serve_app.run(path, host="::1")
    assert seen["host"] == "::1" and seen["app"].state.jevtools.auth is None
    with pytest.raises(ServeConfigError):
        serve_app.run(path, host="192.168.1.4")


# --------------------------------------------------------------------------------------------------------------------
# limits
# --------------------------------------------------------------------------------------------------------------------


def test_the_body_limit_is_a_413() -> None:
    c, backend = client(scripts.R1, config=scenario_config(serve={"limits": {"max_body_bytes": 8192}}))
    big = [{"role": "user", "content": "x" * 16384}]
    response = chat(c, big)
    assert response.status_code == 413 and error_of(response)["code"] == "request_too_large"
    chunked = c.post("/v1/chat/completions", headers={"Content-Type": "application/json"},
                     content=iter([b'{"messages": [{"role": "user", "content": "', b"y" * 16384, b'"}]}']))  # fmt: skip
    assert chunked.status_code == 413 and backend.requests == []
    assert message(chat(c, scenario_messages(scripts.R1_REQUEST)))["x_jev"]["outcome"] == "execute"


async def test_the_body_is_capped_while_reading() -> None:
    pulled: list[int] = []

    async def stream() -> AsyncIterator[bytes]:
        for i in range(100):
            pulled.append(i)
            yield b"z" * 1024

    assert await read_capped(stream(), 4096, declared=None) is None
    assert len(pulled) == 5  # stopped at the first chunk past the limit, never read the rest
    pulled.clear()
    assert await read_capped(stream(), 4096, declared="999999") is None and pulled == []  # Content-Length: unread

    async def small() -> AsyncIterator[bytes]:
        yield b'{"a":'
        yield b"1}"

    assert await read_capped(small(), 4096, declared="7") == b'{"a":1}'


@pytest.mark.parametrize(
    ("limits", "body", "code"),
    [
        ({"max_messages": 2}, {"messages": [{"role": "user", "content": "hi"}] * 3}, "too_many_messages"),
        ({"max_tools": 1}, {}, "too_many_tools"),
        ({"max_source_rows": 2}, {"jevtools": {"sources": {"contacts": [{"email": f"{i}@x.ch"} for i in range(3)]}}},
         "too_many_source_rows"),
        ({"max_source_rows": 2}, {"jevtools": {"sources": {"people": {"key": "email",
                                                                      "rows": [{"email": "a"}] * 3}}}},
         "too_many_source_rows"),
    ],
)  # fmt: skip
def test_request_size_limits_are_413(limits: dict[str, Any], body: dict[str, Any], code: str) -> None:
    c, backend = client(scripts.R1, config=scenario_config(serve={"limits": limits}))
    payload = {"model": "jevtools", "messages": scenario_messages(scripts.R1_REQUEST), "tools": scenario_tools(),
               **body}  # fmt: skip
    response = c.post("/v1/chat/completions", json=payload)
    assert response.status_code == 413 and error_of(response)["code"] == code
    assert backend.requests == []


def test_a_saturated_proxy_answers_429_and_recovers() -> None:
    c, backend = client(scripts.R1, config=scenario_config(serve={"limits": {"max_concurrency": 1}}))
    gate = c.app.state.jevtools.gate  # type: ignore[attr-defined]
    assert gate.enter()
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    assert response.status_code == 429 and response.headers["retry-after"] == "1"
    assert error_of(response)["code"] == "server_busy" and backend.requests == []
    gate.leave()
    assert message(chat(c, scenario_messages(scripts.R1_REQUEST)))["x_jev"]["outcome"] == "execute"
    assert gate.active == 0  # released after the decision


class Slow:
    """A backend whose answers wait until released (two decisions in flight at once)."""

    model = MODEL
    name = "slow"

    def __init__(self) -> None:
        self.inner = ScriptedBackend(scripts.R1, model=MODEL)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def decide(self, request: DecisionRequest) -> DecisionResponse:  # pragma: no cover - the proxy is async
        return self.inner.decide(request)

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        self.started.set()
        await self.release.wait()
        return self.inner.decide(request)


async def test_concurrent_decisions_beyond_the_limit_are_429() -> None:
    backend = Slow()
    app = create_app(scenario_config(serve={"limits": {"max_concurrency": 1}}), backend=backend)
    payload = {"model": "jevtools", "messages": scenario_messages(scripts.R1_REQUEST), "tools": scenario_tools()}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as http:
        first = asyncio.create_task(http.post("/v1/chat/completions", json=payload))
        await asyncio.wait_for(backend.started.wait(), 5)
        second = await http.post("/v1/chat/completions", json=payload)
        assert second.status_code == 429 and second.json()["error"]["code"] == "server_busy"
        backend.release.set()
        assert (await first).status_code == 200


def test_run_passes_the_connection_limit_to_uvicorn(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    seen = _fake_uvicorn(monkeypatch)
    path = tmp_path / "jevtools.toml"
    path.write_text('backend = "simulator"\n[serve.limits]\nmax_connections = 7\n', encoding="utf-8")
    serve_app.run(path)
    assert seen["limit_concurrency"] == 7
    serve_app.run(path, limit_concurrency=3)  # an explicit uvicorn option wins
    assert seen["limit_concurrency"] == 3


def test_limits_must_be_positive() -> None:
    with pytest.raises(ValueError):
        ServeConfig.from_dict({"serve": {"limits": {"max_body_bytes": 0}}})


# --------------------------------------------------------------------------------------------------------------------
# review fixes
# --------------------------------------------------------------------------------------------------------------------


def _rows(n: int, start: int = 0) -> list[dict[str, str]]:
    return [{"email": f"{i}@x.ch"} for i in range(start, start + n)]


@pytest.mark.parametrize(
    "sources",
    [
        {f"s{i}": _rows(100, 100 * i) for i in range(50)},  # 5,000 rows in 50 sources of 100 each
        {"a": _rows(60), "b": {"key": "email", "rows": _rows(60)}},  # 120 rows in two sources
        {"docs": {"type": "files", "rows": [], "paths": [f"/d/{i}.txt" for i in range(101)]}},  # `paths` count
        {"docs": {"type": "files", "paths": [f"/d/{i}.txt" for i in range(101)]}},
        {"people": {"key": "email", "rows": _rows(1), "synonyms": {f"w{i}": ["x", "y"] for i in range(50)}}},
    ],
)  # fmt: skip
def test_request_source_rows_are_counted_across_every_source_and_list(sources: dict[str, Any]) -> None:
    """Splitting rows over many request sources, or putting them in ``paths`` or ``synonyms``, never gets past
    ``max_source_rows``: it bounds every list item the request's sources carry, together."""
    limits = {"max_source_rows": 100, "max_request_sources": 64}
    c, backend = client(scripts.R1, config=scenario_config(serve={"limits": limits}))
    response = c.post("/v1/chat/completions", json={**r1_body(), "jevtools": {"sources": sources}})
    assert response.status_code == 413 and error_of(response)["code"] == "too_many_source_rows"
    assert backend.requests == [] and c.app.state.jevtools._routers == {}  # type: ignore[attr-defined]


def test_the_number_of_request_sources_is_limited() -> None:
    c, backend = client(scripts.R1, config=scenario_config(serve={"limits": {"max_request_sources": 3}}))
    sources = {f"s{i}": _rows(1, i) for i in range(4)}
    response = c.post("/v1/chat/completions", json={**r1_body(), "jevtools": {"sources": sources}})
    assert response.status_code == 413 and error_of(response)["code"] == "too_many_sources"
    assert backend.requests == []
    ok = c.post("/v1/chat/completions", json={**r1_body(), "jevtools": {"sources": dict(list(sources.items())[:3])}})
    assert ok.status_code == 200, ok.text


async def test_building_a_request_sources_router_never_blocks_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The router for request-supplied sources is built in a worker thread (inside the concurrency gate):
    ``/healthz`` and other requests are answered while it builds."""
    import threading

    entered, release = threading.Event(), threading.Event()
    order: list[str] = []
    original = serve_app.ServeState.base_router

    def slow(self: serve_app.ServeState, extra: Any = None) -> Any:
        if extra:
            entered.set()
            if not release.wait(2):
                order.append("timeout")
        return original(self, extra)

    monkeypatch.setattr(serve_app.ServeState, "base_router", slow)
    app = create_app(scenario_config(), backend=ScriptedBackend(scripts.R1, model=MODEL))
    payload = {**r1_body(), "jevtools": {"sources": {"extra": _rows(3)}}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as http:
        first = asyncio.create_task(http.post("/v1/chat/completions", json=payload))
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        health = await http.get("/healthz")
        order.append(f"healthz {health.status_code}")
        release.set()
        assert (await first).status_code == 200
    assert order == ["healthz 200"]
    assert app.state.jevtools.gate.active == 0


def test_two_principals_with_one_conversation_get_their_own_pending_ids_and_cards() -> None:
    """Two principals with the same conversation get distinct ``pending_id``s (the router mixes the principal's scope
    into its ids; DECISIONS "§7.2.4 pending ids and marks per requester"), and each card is stored under a key that
    includes the scope, so Bob's card never replaces Alice's, and resuming his card never deletes hers: Alice still
    resumes hers by ``pending_id`` with a click (no Jev call). Bob echoing Alice's ``pending_id`` while her card is
    open resumes nothing of hers."""
    c, backend = client(scripts.R2, tokens=TOKENS)
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    alice = message(chat(c, history, token=ALICE))
    bob = message(chat(c, history, token=BOB))
    assert alice["x_jev"]["pending_id"] != bob["x_jev"]["pending_id"] and len(backend.requests) == 2
    pid = {"pending_id": alice["x_jev"]["pending_id"]}
    bob_pid = {"pending_id": bob["x_jev"]["pending_id"]}
    widget = {"role": "assistant", "content": "(card)"}
    yes = {"role": "user", "content": "yes"}

    done = message(chat(c, [*history, widget, yes], token=ALICE, jevtools=pid))  # Bob's card did not replace hers
    assert done["x_jev"]["outcome"] == "execute" and len(backend.requests) == 2

    assert message(chat(c, history, token=ALICE))["x_jev"]["pending_id"] == pid["pending_id"]  # a new card for Alice
    # while Alice's card is open, Bob echoes her id: a miss (her card is not his), so a fresh turn, one more Jev call
    calls = len(backend.requests)
    cross = message(chat(c, [*history, widget, yes], token=BOB, jevtools=pid))
    assert cross["x_jev"]["outcome"] != "execute" and not cross.get("tool_calls") and len(backend.requests) == calls + 1
    calls = len(backend.requests)
    assert message(chat(c, [*history, widget, yes], token=BOB, jevtools=bob_pid))["x_jev"]["outcome"] == "execute"
    done = message(chat(c, [*history, widget, yes], token=ALICE, jevtools=pid))  # Bob's echo and resume kept hers
    assert done["x_jev"]["outcome"] == "execute" and len(backend.requests) == calls


def test_a_principals_consumed_card_is_gone_and_the_others_card_stays() -> None:
    """Alice consumes her card by ``pending_id`` behind a placeholder turn: her own echo of the card text is then a
    fresh turn (her prefix entry went with the card), while Bob, who holds the same card text under his own
    ``pending_id``, still resumes his by the prefix with a click."""
    store = InMemoryPendingStore()
    c, backend = client(scripts.R2, tokens=TOKENS, store=store)
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    alice = message(chat(c, history, token=ALICE))
    message(chat(c, history, token=BOB))
    assert len(store) == 4 and len(backend.requests) == 2
    widget = {"role": "assistant", "content": "(card)"}
    echoed = {"role": "assistant", "content": alice["content"]}
    yes = {"role": "user", "content": "yes"}

    done = message(chat(c, [*history, widget, yes], token=ALICE,
                        jevtools={"pending_id": alice["x_jev"]["pending_id"]}))  # fmt: skip
    assert done["x_jev"]["outcome"] == "execute" and len(backend.requests) == 2 and cards(store) == 2
    again = message(chat(c, [*history, echoed, yes], token=ALICE))
    assert again["x_jev"]["outcome"] != "execute" and not again.get("tool_calls") and len(backend.requests) == 3
    held = cards(store)  # Bob's two keys, and whatever Alice's fresh turn raised
    bob = message(chat(c, [*history, echoed, yes], token=BOB))
    assert bob["x_jev"]["outcome"] == "execute" and len(backend.requests) == 3 and cards(store) == held - 2


def test_pending_ids_are_stored_under_the_scope() -> None:
    from jevtools.adapters.pending import pending_key

    assert pending_key("pnd_1") == "pnd_1"  # no scope: the bare id (§7.2.4)
    assert pending_key("pnd_1", "a") != pending_key("pnd_1", "b") != "pnd_1"
    assert pending_key("pnd_1", "a") == pending_key("pnd_1", "a")


@pytest.mark.parametrize("raw", [b"[" * 200_000, b'{"messages": ' + b"[" * 100_000])
def test_a_deeply_nested_body_is_a_400_not_a_500(raw: bytes) -> None:
    c, backend = client(scripts.R1)
    response = c.post("/v1/chat/completions", headers={"Content-Type": "application/json"}, content=raw)
    assert response.status_code == 400 and error_of(response)["code"] == "invalid_json"
    assert backend.requests == [] and c.app.state.jevtools.gate.active == 0  # type: ignore[attr-defined]


async def _asgi(app: Any, headers: list[tuple[bytes, bytes]], path: str = "/v1/models") -> tuple[int, Any]:
    """Call ``app`` with raw ASGI headers (repeated names are kept, which HTTP clients merge or refuse)."""
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(event: dict[str, Any]) -> None:
        sent.append(event)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"", "headers": headers,
             "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8787)}  # fmt: skip
    await app(scope, receive, send)
    status = next(e["status"] for e in sent if e["type"] == "http.response.start")
    body = b"".join(e.get("body", b"") for e in sent if e["type"] == "http.response.body")
    return status, json.loads(body)


async def test_a_repeated_host_header_is_rejected() -> None:
    app = create_app(scenario_config(), backend=ScriptedBackend(scripts.R1, model=MODEL))
    assert (await _asgi(app, [(b"host", b"localhost")]))[0] == 200
    for hosts in ([b"localhost", b"evil.example"], [b"localhost", b"localhost"], [b"evil.example", b"localhost"], []):
        status, body = await _asgi(app, [(b"host", h) for h in hosts])
        assert status == 400 and body["error"]["code"] == "invalid_host", hosts


async def test_a_repeated_authorization_header_is_a_401() -> None:
    app = create_app(scenario_config(), backend=ScriptedBackend(scripts.R1, model=MODEL), tokens=TOKENS)
    host = (b"host", b"localhost")
    assert (await _asgi(app, [host, (b"authorization", f"Bearer {ALICE}".encode())]))[0] == 200
    for values in ([ALICE, ALICE], [ALICE, BOB], ["wrong-token-0123456789", ALICE], [ALICE, "wrong-token-0123456789"]):
        headers = [host, *((b"authorization", f"Bearer {v}".encode()) for v in values)]
        status, body = await _asgi(app, headers)
        assert status == 401 and body["error"]["code"] == "invalid_api_key", values


def test_the_first_refused_host_is_logged_once_naming_allowed_hosts(caplog: pytest.LogCaptureFixture) -> None:
    """``create_app`` served by the caller's own uvicorn answers only loopback names unless ``[serve]
    allowed_hosts`` (or ``bind_host``) lists more: the first refusal says so in the log, once."""
    c, _ = client(scripts.R1)
    with caplog.at_level(logging.WARNING, logger="jevtools.serve"):
        for host in ("10.0.0.5:8787", "proxy.internal", "10.0.0.5:8787"):
            assert c.get("/healthz", headers={"Host": host}).status_code == 400
    warnings = [r.getMessage() for r in caplog.records if r.name == "jevtools.serve"]
    assert len(warnings) == 1 and "allowed_hosts" in warnings[0] and "10.0.0.5" in warnings[0]


# --------------------------------------------------------------------------------------------------------------------
# v0.2 integration fixes
# --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("sources", [[["people", _rows(50)], ["others", _rows(50)]], [["people", _rows(1)]], "x", 3])
def test_request_sources_that_are_not_an_object_are_a_400_before_the_gate(sources: Any) -> None:
    """Repro: a list of ``[name, rows]`` pairs skipped both source limits (``_over_limit`` counts only a mapping),
    passed ``dict(extra)`` in ``base_router`` and failed in ``request_sources`` as an unhandled 500."""
    limits = {"max_source_rows": 2, "max_request_sources": 1}
    app = create_app(scenario_config(serve={"limits": limits}), backend=ScriptedBackend(scripts.R1, model=MODEL))
    c = TestClient(app, base_url="http://localhost", raise_server_exceptions=False)
    response = c.post("/v1/chat/completions", json={**r1_body(), "jevtools": {"sources": sources}})
    assert response.status_code == 400, response.text
    assert error_of(response)["code"] == "jevtools_bad_sources" and "object" in error_of(response)["message"]
    assert app.state.jevtools._routers == {} and app.state.jevtools.gate.active == 0


def test_base_router_refuses_sources_that_are_not_a_mapping() -> None:
    state = create_app(scenario_config(), backend=ScriptedBackend(scripts.R1, model=MODEL)).state.jevtools
    with pytest.raises(TypeError, match="object"):
        state.base_router([["people", _rows(1)]])


@pytest.mark.parametrize(
    "sources",
    [
        {"contacts": {"key": "email", "rows": [{"email": "a@x.ch", "name": "Anna", "aliases": ["n"] * 101}],
                      "match": ["name", "aliases"], "provides": ["email", "person"]}},
        {"contacts": [{"email": "a@x.ch", "aliases": [f"n{i}" for i in range(101)]}]},
        {"contacts": [{"email": "a@x.ch", "attrs": {"tags": [{"deep": ["t"] * 101}]}}]},
    ],
)  # fmt: skip
def test_list_values_inside_request_source_rows_are_counted(sources: dict[str, Any]) -> None:
    """Repro: one row carrying 150,000 aliases counted as 5 items and cost twice a request at the row limit. Every
    list item (and mapping entry) inside a row counts against ``max_source_rows`` too."""
    c, backend = client(scripts.R1, config=scenario_config(serve={"limits": {"max_source_rows": 100}}))
    response = c.post("/v1/chat/completions", json={**r1_body(), "jevtools": {"sources": sources}})
    assert response.status_code == 413 and error_of(response)["code"] == "too_many_source_rows", response.text
    assert backend.requests == []


def test_source_items_still_count_a_row_as_one() -> None:
    assert serve_app._source_items(_rows(3)) == 3
    assert serve_app._source_items({"key": "email", "rows": _rows(3), "match": ["email"]}) == 4
    assert serve_app._source_items({"synonyms": {"w": ["x", "y"]}}) == 3
    assert serve_app._source_items([{"email": "a", "aliases": ["b", "c"]}]) == 3


def _observations(n: int) -> list[dict[str, Any]]:
    return [{"step": i, "tool": "t", "content": "x"} for i in range(n)]


def test_request_observations_count_against_max_messages() -> None:
    """Repro: 300 ``jevtools.context.observations`` (14 KB) passed every limit and held the event loop for 15 s.
    Request observations are tool results like ``role: tool`` messages, and count with the messages against
    ``max_messages`` (413 ``too_many_observations`` before the gate)."""
    limits = {"max_messages": 5, "max_body_bytes": 20_000}
    overrides = ["now", "tz", "locale", "user", "shareable", "observations"]
    c, backend = client(scripts.R1, config=scenario_config(serve={"limits": limits}, request_overrides=overrides))
    response = c.post("/v1/chat/completions", json={**r1_body(), "jevtools": {"context": {
        "observations": _observations(300)}}})  # fmt: skip
    assert response.status_code == 413 and error_of(response)["code"] == "too_many_observations", response.text
    assert backend.requests == []
    room = limits["max_messages"] - len(r1_body()["messages"])
    response = c.post("/v1/chat/completions", json={**r1_body(), "jevtools": {"context": {
        "observations": _observations(room + 1)}}})  # fmt: skip
    assert response.status_code == 413 and error_of(response)["code"] == "too_many_observations"
    ok = c.post("/v1/chat/completions", json={**r1_body(), "jevtools": {"context": {
        "observations": _observations(room)}}})  # fmt: skip
    assert ok.status_code == 200, ok.text


def test_the_zone_names_are_scanned_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """``available_timezones()`` scans the zoneinfo directories (about 60 ms); it ran once per extracted text, so a
    request's observations cost one scan each. The names are read once per process."""
    from datetime import datetime, timezone

    from jevtools.extract import temporal

    calls: list[int] = []
    real = temporal.available_timezones

    def counting() -> set[str]:
        calls.append(1)
        return real()

    temporal.zone_names.cache_clear()
    monkeypatch.setattr(temporal, "available_timezones", counting)
    try:
        now = datetime(2026, 9, 24, 14, 5, tzinfo=timezone.utc)
        for text in ("at 3pm Europe/Zurich", "at 4pm America/New_York", "tomorrow at 9 CET"):
            assert temporal.parse(text, now, "Europe/Zurich")
        assert len(calls) == 1 and "Europe/Zurich" in temporal.zone_names()
    finally:
        temporal.zone_names.cache_clear()
