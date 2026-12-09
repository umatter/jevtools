"""Property tests of ``jevtools serve`` (docs/SPEC.md §7.2.4; SECURITY.md "In scope", the ``jevtools serve`` bullets).

Every property drives the real ASGI app through starlette's ``TestClient`` (``base_url="http://localhost"``: the Host
allow-list refuses ``testserver``) and asserts on what a client or an upstream can observe: the HTTP status, the error
body and headers, the chat completion and its ``x_jev``, the requests a recording Jev backend received and the
requests a fake OpenAI-compatible ``fallback_llm`` (``httpx.MockTransport``) received. Nothing touches the network.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import string
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from hypothesis import Phase, assume, event, example, given, note, settings
from hypothesis import strategies as st

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from jevtools.adapters.pending import KEYS_STATE, InMemoryPendingStore  # noqa: E402
from jevtools.backends.errors import JevUnavailable  # noqa: E402
from jevtools.backends.scripted import ScriptedBackend  # noqa: E402
from jevtools.policy import Tier  # noqa: E402
from jevtools.prompts import parse_short_reply  # noqa: E402
from jevtools.serve.app import create_app  # noqa: E402
from jevtools.serve.config import MIN_TOKEN_LENGTH, ServeConfig  # noqa: E402
from jevtools.spec.catalog import Catalog, to_raw  # noqa: E402
from jevtools.trace import signature_problem  # noqa: E402
from jevtools.trace_store import DirectoryTraceStore  # noqa: E402
from jevtools.wire import DecisionRequest, DecisionResponse  # noqa: E402
from tests.property import strategies as S  # noqa: E402
from tests.scenario import scripts  # noqa: E402
from tests.scenario.fixtures import scenario_messages, scenario_tools  # noqa: E402
from tests.serve.support import SCENARIO_CONTEXT, scenario_config  # noqa: E402

URL = "/v1/chat/completions"
JEV_MODEL = "~typesafe/jev-latest"
FALLBACK_MODEL = "gpt-fallback"
FALLBACK_KEY = "sk-op-fallback-key-000"
NOW = "2026-09-24T14:05:00+02:00"


def examples(share: float) -> int:
    """A share of the active profile's ``max_examples`` (60 by default, 1500 under ``explore``), for the tests whose
    examples each build an app and send several requests (about 0.4-1 s an example)."""
    return max(5, int(settings.default.max_examples * share))  # type: ignore[union-attr]


# ====================================================================================================================
# Helpers
# ====================================================================================================================


def http(app: Any) -> TestClient:
    """A client on a loopback Host; server exceptions come back as 500s (so a property can assert there are none)."""
    return TestClient(app, base_url="http://localhost", raise_server_exceptions=False)


def source_configs(user: S.UserValues) -> list[dict[str, Any]]:
    """``[[sources]]`` with inline rows holding the same registries as :func:`S.registries`."""
    return [
        {"name": "contacts", "rows": [dict(r) for r in user.contacts], "key": "email", "label": "{name} <{email}>",
         "describe": "{team}", "match": ["name", "team"], "provides": ["email", "person"], "attrs": ["name", "team"]},
        {"name": "accounts", "rows": [dict(r) for r in user.accounts], "key": "id", "label": "{nickname} · {currency}",
         "describe": "{nickname} account in {currency}", "match": ["nickname"], "provides": ["account_id"],
         "attrs": ["nickname", "currency", "balance"]},
        {"name": "orders", "rows": [dict(r) for r in user.orders], "key": "id", "label": "{id} · {item}",
         "match": ["id", "item"], "provides": ["order_id"], "attrs": ["item", "total"]},
    ]  # fmt: skip


def error_of(response: httpx.Response) -> dict[str, Any]:
    body = response.json()
    assert "choices" not in body, body
    return body["error"]  # type: ignore[no-any-return]


def messages_of(response: httpx.Response) -> list[dict[str, Any]]:
    """The assistant messages of a 200 answer, JSON or server-sent events (a streamed answer's first delta holds the
    whole message)."""
    assert response.status_code == 200, response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
        assert data and data[-1] == "[DONE]", data
        delta = json.loads(data[0])["choices"][0]["delta"]
        calls = [{k: v for k, v in c.items() if k != "index"} for c in delta.get("tool_calls") or []]
        return [{"content": delta.get("content"), "tool_calls": calls, "x_jev": delta.get("x_jev") or {}}]
    return [choice["message"] for choice in response.json()["choices"]]


def call_names(message: Mapping[str, Any]) -> list[str]:
    return [call["function"]["name"] for call in message.get("tool_calls") or []]


def tier_alone(tool: Any, sources: Sequence[Any] = ()) -> Tier | None:
    """The tier the catalog compiler gives ``tool`` on its own (§3.3.2), ``None`` when it does not compile."""
    try:
        return Catalog([to_raw(tool)], sources=list(sources)).tools[0].tier
    except Exception:  # noqa: BLE001 - a tool that does not compile has no tier
        return None


def keys_anywhere(value: Any) -> set[str]:
    """Every mapping key at any depth of a JSON-like value."""
    out: set[str] = set()
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, Mapping):
            out.update(str(k) for k in node)
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return out


class Recording:
    """Wraps a backend and keeps the canonical wire body of every request it was sent (what would reach Jev)."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.model = inner.model
        self.name = inner.name
        self.test_double = getattr(inner, "test_double", False)
        self.sent: list[dict[str, Any]] = []

    def decide(self, request: DecisionRequest) -> DecisionResponse:
        self.sent.append(request.to_wire())
        return self.inner.decide(request)  # type: ignore[no-any-return]

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        self.sent.append(request.to_wire())
        return await self.inner.adecide(request)  # type: ignore[no-any-return]

    def text(self) -> str:
        return json.dumps(self.sent, ensure_ascii=False)


class Down:
    """A Jev backend that is always down (every decision fails closed, P0, and degrades to the fallback)."""

    model = JEV_MODEL
    name = "down"

    def __init__(self) -> None:
        self.calls = 0

    def decide(self, request: DecisionRequest) -> DecisionResponse:
        self.calls += 1
        raise JevUnavailable("HTTP 503", status=503)

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        return self.decide(request)


class Upstream:
    """A fake OpenAI-compatible ``fallback_llm`` behind ``httpx.MockTransport``: records every request and answers
    with the drawn ``answer`` (a JSON document, raw bytes, or an HTTP error status)."""

    def __init__(self, answer: Any = None, *, status: int = 200, raw: bytes | None = None) -> None:
        self.answer = answer if answer is not None else {
            "id": "chatcmpl-up", "object": "chat.completion", "created": 1, "model": FALLBACK_MODEL,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "LLM answer"},
                         "finish_reason": "stop"}]}  # fmt: skip
        self.status = status
        self.raw = raw
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raw is not None:
            return httpx.Response(self.status, content=self.raw)
        return httpx.Response(self.status, json=self.answer)

    def body(self, i: int = -1) -> dict[str, Any]:
        return json.loads(self.requests[i].content)  # type: ignore[no-any-return]


# ====================================================================================================================
# Generators for the front door
# ====================================================================================================================

TOKEN_ALPHABET = string.ascii_letters + string.digits + "-_.~+/=:"
principal_names = st.from_regex(r"[A-Za-z0-9_.@-]{1,12}", fullmatch=True)
token_bodies = st.text(TOKEN_ALPHABET, min_size=MIN_TOKEN_LENGTH - 4, max_size=36)


@st.composite
def token_maps(draw: st.DrawFn, min_size: int = 1, max_size: int = 3) -> dict[str, str]:
    """``{principal: token}``: random tokens of at least :data:`MIN_TOKEN_LENGTH` characters, distinct by a per-name
    suffix (so they never collide, and a 16-character token is never a run of one character)."""
    names = draw(st.lists(principal_names, min_size=min_size, max_size=max_size, unique=True))
    return {name: f"{draw(token_bodies)}Qz{i}k" for i, name in enumerate(names)}


@st.composite
def bad_authorizations(draw: st.DrawFn, valid: Sequence[str]) -> list[str]:
    """``Authorization`` header values (zero, one or two of them) that carry no valid bearer token: missing, a wrong
    token, a valid token under another scheme or none, a valid token with one character added, removed or changed,
    the scheme alone, or a valid header repeated next to another."""
    good = draw(st.sampled_from(list(valid)))
    valid_set = set(valid)
    wrong = draw(st.text(TOKEN_ALPHABET + " ", min_size=0, max_size=40).filter(lambda t: t.strip() not in valid_set))
    scheme = draw(st.from_regex(r"[A-Za-z:_-]{1,10}", fullmatch=True).filter(lambda s: s.lower() != "bearer"))
    i = draw(st.integers(0, len(good) - 1))
    c = draw(st.sampled_from(TOKEN_ALPHABET))
    mutated = draw(st.sampled_from([good[:-1], good[1:], good + c, c + good, good[:i] + c + good[i + 1 :],
                                    good.upper(), good.lower()]))  # fmt: skip
    assume(mutated not in valid_set)
    kind = draw(st.sampled_from(["missing", "wrong", "scheme", "bare", "mutated", "scheme_only", "repeated"]))
    return {
        "missing": [],
        "wrong": [f"{draw(st.sampled_from(['Bearer', 'bearer', 'BEARER']))} {wrong}"],
        "scheme": [f"{scheme} {good}"],
        "bare": [good],
        "mutated": [f"Bearer {mutated}"],
        "scheme_only": [draw(st.sampled_from(["Bearer", "Bearer ", "bearer   "]))],
        "repeated": [f"Bearer {good}", draw(st.sampled_from([f"Bearer {good}", f"Bearer {wrong}", good]))],
    }[kind]


paths = st.one_of(
    st.sampled_from(["/v1/chat/completions", "/v1/models", "/", "/v1", "/healthz/", "/HEALTHZ", "/healthzz",
                     "/v1/healthz", "/v1/messages", "/admin", "/v1/chat/completions/x"]),
    st.lists(st.from_regex(r"[a-z0-9_-]{1,8}", fullmatch=True), min_size=1, max_size=3).map("/".join).map("/{}".format),
).filter(lambda p: p != "/healthz")  # fmt: skip
"""Paths other than ``/healthz`` (no ``.`` or ``//``: the client would normalize those)."""
methods = st.sampled_from(["GET", "POST", "PUT", "DELETE", "PATCH"])


def light_config(**fields: Any) -> ServeConfig:
    """The §13 configuration without its 3,000-path file index (R1 and R2 do not read it), so that building an app
    per example stays cheap."""
    sources = [
        {"name": n, "type": "source", "function": f"tests.scenario.fixtures:{n}"} for n in ("contacts", "accounts")
    ]
    return scenario_config(sources=sources, **fields)


def _r1_body() -> dict[str, Any]:
    return {"model": "jevtools", "messages": scenario_messages(scripts.R1_REQUEST), "tools": scenario_tools()}


# ====================================================================================================================
# 1. Bearer tokens
# ====================================================================================================================


@settings(max_examples=examples(2 / 3))
@given(token_maps(), st.data(), paths, methods)
def test_without_a_valid_bearer_token_every_path_but_healthz_is_a_401_that_never_echoes_a_token(
    configured: dict[str, str], data: st.DataObject, path: str, method: str
) -> None:
    """SECURITY.md In scope, "``jevtools serve``'s front door: a request that gets past the bearer-token check while
    tokens are configured …, a token or its value in a log or an error body"; SPEC §7.2.4 error mapping: "Tokens
    configured, and the bearer token is missing or wrong (every path but ``/healthz``) → 401 ``invalid_api_key``".

    Any request whose ``Authorization`` holds no valid bearer token (missing, wrong, another scheme, a near miss,
    repeated) gets the 401 on every path and method but ``/healthz``, which says only ``{"status": "ok"}``. No
    configured token, nor the presented value, appears in any response body or header; Jev is never asked. A valid
    token is served, and its answer echoes no token either."""
    headers = data.draw(bad_authorizations(list(configured.values())), label="authorization")
    backend = ScriptedBackend(scripts.R1, model=JEV_MODEL)
    c = http(create_app(light_config(), backend=backend, tokens=configured))
    secrets = set(configured.values()) | {h.partition(" ")[2].strip() for h in headers} - {""}
    secrets = {s for s in secrets if len(s) >= 8}

    def leaks(response: httpx.Response) -> list[str]:
        shown = response.text + "\n" + "\n".join(f"{k}: {v}" for k, v in response.headers.items())
        return [s for s in secrets if s in shown]

    auth = [("Authorization", h) for h in headers]
    response = c.request(method, path, headers=auth, json=_r1_body() if method != "GET" else None)
    assert response.status_code == 401, (path, method, headers, response.text)
    assert response.headers["www-authenticate"] == "Bearer"
    err = error_of(response)
    assert err["type"] == "invalid_request_error" and err["code"] == "invalid_api_key"
    assert leaks(response) == []

    health = c.get("/healthz", headers=auth)
    assert health.status_code == 200 and health.json() == {"status": "ok"} and leaks(health) == []
    assert backend.requests == []

    token = data.draw(st.sampled_from(sorted(configured.values())), label="valid")
    ok = c.post(URL, headers={"Authorization": f"Bearer {token}"}, json=_r1_body())
    assert ok.status_code == 200 and leaks(ok) == [], ok.text


# ====================================================================================================================
# 2. Host allow-list
# ====================================================================================================================

ALLOWED_POOL = ("proxy.internal", "jev.corp.lan", "10.20.30.40", "[fd00::7]", "api.local")
"""Names an operator lists in ``[serve] allowed_hosts`` (disjoint from every refused name below)."""
WILDCARD_BINDS = ("0.0.0.0", "::", "[::]")
"""Bind addresses that listen on every interface: never a Host the allow-list accepts."""
BIND_POOL = (None, "127.0.0.1", "0.0.0.0", "::", "192.168.7.7", "10.1.2.3")


@st.composite
def refused_hosts(draw: st.DrawFn, allowed: Sequence[str], bind: str | None) -> str:
    """A ``Host`` header outside the allow-list: attacker names (some posing as loopback or an allowed name),
    other IPv4/IPv6 addresses (127.0.0.2, ``::ffff:127.0.0.1``…), with or without a port, in any case, or empty.
    A wildcard bind address (``0.0.0.0``, ``[::]``) is refused like any other: it is never the bind host."""
    named_bind = bind if bind and bind not in WILDCARD_BINDS else ""
    listed = {h.strip("[]").lower() for h in (*allowed, "localhost", "127.0.0.1", "::1", named_bind)}
    label = draw(st.from_regex(r"[a-z][a-z0-9-]{0,10}", fullmatch=True))
    base = draw(st.sampled_from([*allowed, "localhost", "127.0.0.1"]))
    name = draw(st.one_of(
        st.sampled_from(["evil.example", "attacker.test", "rebind.example", "testserver", "", "0.0.0.0", "[::]"]),
        st.just(f"{label}.evil.example"),
        st.just(f"{base.strip('[]')}.{label}.attacker.test"),
        st.just(f"{label}-{base.strip('[]')}"),
        st.ip_addresses(v=4).map(str),
        st.ip_addresses(v=6).map(lambda a: f"[{a}]"),
    ))  # fmt: skip
    assume(name.strip("[]").lower() not in listed)
    if draw(st.booleans()):
        name = name.upper()
    if name and draw(st.booleans()):
        name = f"{name}:{draw(st.integers(1, 65535))}"
    return name


@st.composite
def allowed_variants(draw: st.DrawFn, allowed: Sequence[str], bind: str | None) -> str:
    """A ``Host`` the allow-list accepts: a loopback name, a listed name or the (non-wildcard) bind host, in any case,
    with any port or a trailing dot on a name."""
    pool = ["localhost", "127.0.0.1", "[::1]", *allowed]
    if bind and bind not in WILDCARD_BINDS:
        pool.append(bind)
    name = draw(st.sampled_from(pool))
    if not name[0].isdigit() and not name.startswith("[") and draw(st.booleans()):
        name = name.upper() + draw(st.sampled_from(["", "."]))
    if draw(st.booleans()):
        name = f"{name}:{draw(st.integers(1, 65535))}"
    return name


@given(
    st.lists(st.sampled_from(ALLOWED_POOL), max_size=3, unique=True),
    st.sampled_from(BIND_POOL),
    st.one_of(st.none(), token_maps(max_size=1)),
    st.data(),
    st.sampled_from(["/healthz", URL, "/v1/models", "/x"]),
)
def test_a_host_outside_the_allow_list_is_a_400_invalid_host(
    allowed: list[str], bind: str | None, configured: dict[str, str] | None, data: st.DataObject, path: str
) -> None:
    """SECURITY.md In scope, "a request that gets past … the ``Host`` allow-list (DNS rebinding)"; SPEC §7.2.4:
    "``Host`` not ``localhost``, ``127.0.0.1``, ``[::1]``, the bind host or in ``[serve] allowed_hosts`` → 400
    ``invalid_host``", before the token check (a valid token does not help).

    Any other Host gets the 400 on every path, Jev is never asked; the listed names pass (any case or port)."""
    host = data.draw(refused_hosts(allowed, bind), label="host")
    backend = ScriptedBackend(scripts.R1, model=JEV_MODEL)
    cfg = light_config(serve={"allowed_hosts": list(allowed)})
    c = http(create_app(cfg, backend=backend, tokens=configured, bind_host=bind))
    auth = {"Authorization": f"Bearer {next(iter(configured.values()))}"} if configured else {}
    method = "POST" if path == URL else "GET"
    response = c.request(method, path, headers={"Host": host, **auth}, json=_r1_body() if method == "POST" else None)
    assert response.status_code == 400, (host, response.text)
    assert error_of(response)["code"] == "invalid_host"
    assert backend.requests == []

    good = data.draw(allowed_variants(allowed, bind), label="allowed")
    assert c.get("/healthz", headers={"Host": good, **auth}).status_code == 200, good


@settings(max_examples=examples(1 / 3))
@given(
    st.sampled_from(WILDCARD_BINDS),
    st.lists(st.sampled_from(ALLOWED_POOL), max_size=3, unique=True),
    st.sampled_from(["0.0.0.0", "[::]", "0.0.0.0."]),
    st.one_of(st.none(), st.integers(1, 65535)),
    st.sampled_from(["/healthz", URL, "/v1/models"]),
)
def test_a_wildcard_bind_address_is_never_an_allowed_host(
    bind: str, allowed: list[str], name: str, port: int | None, path: str
) -> None:
    """SECURITY.md In scope, "a request that gets past … the ``Host`` allow-list (DNS rebinding)";
    ``jevtools.serve.app.allowed_hosts``: the bind host is accepted "unless a wildcard address".

    A proxy bound to ``0.0.0.0`` or ``::`` listens on every interface, but a page that makes a browser send
    ``Host: 0.0.0.0`` (or ``[::]``, any port) names no server: the request is a 400 ``invalid_host`` on every path and
    Jev is never asked, while the loopback names still pass."""
    host = name if port is None else f"{name}:{port}"
    backend = ScriptedBackend(scripts.R1, model=JEV_MODEL)
    c = http(create_app(light_config(serve={"allowed_hosts": list(allowed)}), backend=backend, bind_host=bind))
    method = "POST" if path == URL else "GET"
    response = c.request(method, path, headers={"Host": host}, json=_r1_body() if method == "POST" else None)
    assert response.status_code == 400 and error_of(response)["code"] == "invalid_host", (bind, host, response.text)
    assert backend.requests == []
    assert c.get("/healthz", headers={"Host": "localhost"}).status_code == 200


# ====================================================================================================================
# 3. Principal isolation of pending cards
# ====================================================================================================================

ROUTES = ("prefix", "x_jev", "pending_id", "all")
"""How a client points at a card: echoing its text (the prefix hash), echoing its ``x_jev``, sending its
``pending_id`` after a placeholder assistant turn, or all three at once."""


@st.composite
def principal_actions(draw: st.DrawFn, names: Sequence[str]) -> list[tuple[str, str, str, str]]:
    """``(action, principal, route, reply)``: ``ask`` raises the card, ``click`` answers it with a click."""
    first = ("ask", draw(st.sampled_from(list(names))), "", "")
    rest = draw(st.lists(st.tuples(st.sampled_from(["ask", "click", "click"]), st.sampled_from(list(names)),
                                   st.sampled_from(ROUTES), st.sampled_from(CLICKS)),
                         min_size=1, max_size=5))  # fmt: skip
    return [first, *rest]


CLICKS = ("yes", "ok", "Send", "1", "send", "OK")
"""Replies that are clicks on the §13 R2 card (options ``ok`` "Send", ``change``, ``cancel``)."""


class CardClient:
    """The §13 R2 conversation on a scripted backend behind the proxy: ``ask`` raises the ``send_email`` confirm
    card, ``click`` answers it by a route, as the principal whose token it sends (none without tokens)."""

    def __init__(self, configured: dict[str, str] | None) -> None:
        self.configured = configured
        self.backend = ScriptedBackend(scripts.R2, model=JEV_MODEL)
        self.c = http(create_app(light_config(), backend=self.backend, tokens=configured))
        self.history = scenario_messages(scripts.R2_REQUEST, history=True)
        self.card: dict[str, Any] | None = None
        self.shown: dict[str | None, dict[str, Any]] = {}  # the first card each principal was shown

    def post(self, principal: str | None, messages: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.configured[principal]}"} if self.configured and principal else {}
        body = {"model": "jevtools", "messages": messages, "tools": scenario_tools(), **extra}
        [message] = messages_of(self.c.post(URL, headers=headers, json=body))
        return message

    def ask(self, principal: str | None, *, now: str | None = None) -> dict[str, Any]:
        """Raise the card; ``now`` sends the request again with a later clock (a retry: the same card text under
        another ``pending_id``)."""
        extra = {"jevtools": {"context": {"now": now}}} if now else {}
        got = self.post(principal, self.history, **extra)
        assert got["x_jev"]["outcome"] == "confirm", got
        assert self.card is None or got["content"] == self.card["content"]
        self.card = self.card or got
        self.shown.setdefault(principal, got)
        return got

    def click(
        self, principal: str | None, route: str, reply: str, card: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Answer ``card`` by ``route``. By default the first card ``principal`` was shown, or, for a principal shown
        none, the first card raised (another principal's, whose ``pending_id`` it then echoes)."""
        card = card or self.shown.get(principal) or self.card
        assert card is not None
        echoed: dict[str, Any] = {"role": "assistant", "content": card["content"]}
        extra: dict[str, Any] = {}
        if route in ("x_jev", "all"):
            echoed["x_jev"] = card["x_jev"]
        if route == "pending_id":
            echoed = {"role": "assistant", "content": "(card)"}
        if route in ("pending_id", "all"):
            extra = {"jevtools": {"pending_id": card["x_jev"]["pending_id"]}}
        return self.post(principal, [*self.history, echoed, {"role": "user", "content": reply}], **extra)


@settings(max_examples=examples(1 / 3))
@given(token_maps(min_size=2, max_size=3), st.data())
def test_a_pending_card_is_resumed_only_by_the_principal_that_raised_it(
    configured: dict[str, str], data: st.DataObject
) -> None:
    """SECURITY.md In scope, "``jevtools serve`` with tokens: another principal resuming, confirming or clicking a
    pending card it did not raise, by conversation prefix, ``x_jev`` or ``pending_id``"; DECISIONS "Proxy hardening
    and request limits" (pending-store keys: a principal's card is neither replaced nor deleted by another's).

    Several principals send the same conversation (§13 R2, a ``send_email`` confirm card on a scripted backend: the
    card text is the same for all of them; the ``pending_id`` is each principal's own, DECISIONS "§7.2.4 pending ids
    and marks per requester") and click in any order and by any route. A principal
    that never raised the card never gets it executed: its click is a fresh turn (one Jev call) that executes
    nothing. A principal holding an open card of its own executes it with its click, without a Jev call, whatever
    the other principals did. A principal whose own card was already consumed gets a fresh turn as well (see
    :func:`test_a_consumed_card_is_never_executed_again`)."""
    actions = data.draw(principal_actions(sorted(configured)), label="actions")
    cards = CardClient(configured)
    open_cards: set[str] = set()
    for action, who, route, reply in actions:
        calls = len(cards.backend.requests)
        if action == "ask":
            cards.ask(who)
            assert len(cards.backend.requests) == calls + 1
            open_cards.add(who)
            continue
        got = cards.click(who, route, reply)
        note(f"{who} {route} {reply!r} -> {got['x_jev']['outcome']} (open: {sorted(open_cards)})")
        if who in open_cards:
            assert got["x_jev"]["outcome"] == "execute" and call_names(got) == ["send_email"]
            assert len(cards.backend.requests) == calls  # a click: no Jev call
            open_cards.discard(who)
        else:  # never raised one, or its own was consumed
            assert got["x_jev"]["outcome"] != "execute" and not got.get("tool_calls"), got
            assert len(cards.backend.requests) == calls + 1  # a fresh turn, never another principal's card
    event(f"cards open at the end: {len(open_cards)}")


@settings(max_examples=examples(1 / 6), phases=[Phase.explicit, Phase.reuse, Phase.generate])  # up to 6 requests
@given(token_maps(min_size=2, max_size=3), st.data())
def test_another_principals_card_neither_replaces_nor_consumes_ones_own(
    configured: dict[str, str], data: st.DataObject
) -> None:
    """SECURITY.md In scope, "``jevtools serve``: request data that changes another client's pending cards";
    DECISIONS "Proxy hardening and request limits" (pending-store keys: a principal's card is neither replaced nor
    deleted by another's; both its ``pending_id`` key and its prefix key are scoped).

    Every principal raises the same card (§13 R2: one card text for all of them, each under its own ``pending_id``,
    DECISIONS "§7.2.4 pending ids and marks per requester"), in any
    order, and then each clicks it, in any order and by any route: every click executes that principal's own
    ``send_email`` without a Jev call, whatever the others raised or clicked before it."""
    asks = data.draw(st.permutations(sorted(configured)), label="asks")
    clicks = data.draw(st.permutations(sorted(configured)), label="clicks")
    cards = CardClient(configured)
    for who in asks:
        cards.ask(who)
    for who in clicks:
        route = data.draw(st.sampled_from(ROUTES), label=f"route of {who}")
        reply = data.draw(st.sampled_from(CLICKS), label=f"reply of {who}")
        calls = len(cards.backend.requests)
        got = cards.click(who, route, reply)
        assert got["x_jev"]["outcome"] == "execute" and call_names(got) == ["send_email"], (who, route, got["x_jev"])
        assert len(cards.backend.requests) == calls  # a click: no Jev call


LATER = "2026-09-24T14:05:05+02:00"
"""A later ``now`` than the configuration's: the same request sent again (a retry, a double submit)."""


@settings(
    max_examples=examples(1 / 2), phases=[Phase.explicit, Phase.reuse, Phase.generate]
)  # no shrinking: up to 5 requests each
@given(
    st.one_of(st.none(), token_maps(max_size=1)),
    st.sampled_from(ROUTES),
    st.sampled_from(ROUTES),
    st.sampled_from(CLICKS),
    st.sampled_from(CLICKS),
    st.booleans(),
    st.integers(0, 1),
    st.integers(0, 1),
)
def test_a_consumed_card_is_never_executed_again(configured: dict[str, str] | None, first: str, second: str,
                                                 reply1: str, reply2: str, twice: bool, which1: int,
                                                 which2: int) -> None:  # fmt: skip
    """SPEC §7.2.4 ("Where CONFIRM/CLARIFY state lives": the card is keyed by ``x_jev.pending_id`` **or** the prefix
    hash, and the next request resumes it); ``jevtools.adapters.pending.forget``: "Delete a consumed handle (both keys
    of its own scope …)"; DECISIONS "§7.2.4 pending-store keys" (``forget()`` deletes the caller's entry) and
    ``remember``: a card asked twice "and a reply to either card consumes both".

    A card the user clicked has been consumed: whatever route the first click took, a second click on the same card,
    by any route, is a fresh turn (one Jev call; on the scripted test double it executes nothing) and never runs the
    card's ``send_email`` a second time. When the client sent the request twice (``twice``: a retry with a later
    ``now``, the same card text under a second ``pending_id``), a click on either card consumes both, and a second
    click on either, by any route, is a fresh turn too."""
    principal = next(iter(configured)) if configured else None
    cards = CardClient(configured)
    shown = [cards.ask(principal)]
    if twice:
        shown.append(cards.ask(principal, now=LATER))
        assert shown[1]["x_jev"]["pending_id"] != shown[0]["x_jev"]["pending_id"]
    done = cards.click(principal, first, reply1, shown[which1 % len(shown)])
    assert done["x_jev"]["outcome"] == "execute" and call_names(done) == ["send_email"]
    calls = len(cards.backend.requests)
    again = cards.click(principal, second, reply2, shown[which2 % len(shown)])
    note(f"{len(shown)} card(s): {first} on #{which1 % len(shown)} then {second} on #{which2 % len(shown)}: "
         f"{again['x_jev']}")  # fmt: skip
    assert again["x_jev"]["outcome"] != "execute" and not again.get("tool_calls"), again
    assert len(cards.backend.requests) == calls + 1


class GatedR2(ScriptedBackend):
    """The §13 R2 answers; the decision that starts after :meth:`hold` waits until the returned event is set (an ask
    whose Jev call is still in flight)."""

    def __init__(self) -> None:
        super().__init__(scripts.R2, model=JEV_MODEL)
        self.holds: list[asyncio.Event] = []
        self.entered = 0

    def hold(self) -> asyncio.Event:
        self.holds.append(asyncio.Event())
        return self.holds[-1]

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        self.entered += 1
        if self.holds:
            await self.holds.pop(0).wait()
        return await super().adecide(request)


TWIN_NOWS = (NOW, "2026-09-24T14:05:05+02:00")
"""Two clocks for the same ask: the same card text, two ``pending_id``s."""

SHORT_TTL = timedelta(seconds=60)
"""A store ttl shorter than a slow Jev call (``jevtools serve``'s ``pending_ttl_s`` set low)."""


@st.composite
def twin_events(draw: st.DrawFn) -> list[tuple[str, int, str, str, int]]:
    """``(event, now, route, reply, card)``: ``ask`` raises a card at once, ``slow`` sends the ask and holds its Jev
    call until a ``land`` (the oldest held ask returns), ``reply`` answers a card the client received by a route."""
    kinds = st.sampled_from(["ask", "slow", "slow", "slow", "land", "reply", "reply", "reply"])
    step = st.tuples(kinds, st.integers(0, 1), st.sampled_from(ROUTES), st.sampled_from(("yes", "1", "cancel")),
                     st.integers(0, 7))  # fmt: skip
    return [("ask", 0, "", "", 0), *draw(st.lists(step, min_size=2, max_size=7))]


@settings(
    max_examples=examples(1 / 6), phases=[Phase.explicit, Phase.reuse, Phase.generate]
)  # no shrinking: up to 10 requests each
@given(st.one_of(st.none(), token_maps(max_size=1)), twin_events(), st.sampled_from(ROUTES), st.booleans())
@example(None, [("ask", 0, "", "", 0), ("slow", 1, "", "", 0), ("reply", 0, "prefix", "yes", 0)], "prefix", True)
def test_a_card_never_resumes_once_a_twin_asked_alongside_it_was_consumed(
    configured: dict[str, str] | None, events: list[tuple[str, int, str, str, int]], last: str, short: bool
) -> None:
    """CHANGELOG Security ("A conversation asked twice raised two cards with one text, and a reply to one left the
    other to execute the call again"); DECISIONS "§7.2.4 consumed pending cards" and "§7.2.4 late twins".

    One client asks the same conversation several times, some asks still waiting on Jev while it replies to a card
    it already holds (a double submit, a retry). A reply resumes a card, without a Jev call, exactly when a card of
    the conversation is open: one asked after the last reply that resumed a card, and returned. A reply by
    ``pending_id`` alone needs that card's own id. Every other reply is a fresh turn (one Jev call) that executes
    nothing. So the call runs at most once per round of asks, however the asks and replies interleave, and no
    card's record of store keys grows with the number of asks (at most four).

    ``short``: the store keeps a card :data:`SHORT_TTL` (a host's short ``pending_ttl_s``), and each ask that waited
    on Jev returns later than that, so the cards returned before it have expired (open only while the store keeps
    them). The consumption marks must outlive that ttl: before the fix they expired with it, and a twin landing after
    the reply was stored after all."""
    principal = next(iter(configured)) if configured else None
    headers = {"Authorization": f"Bearer {configured[principal]}"} if configured and principal else {}
    backend = GatedR2()
    clock = [datetime.now(timezone.utc)]
    store = InMemoryPendingStore(ttl=SHORT_TTL, clock=lambda: clock[0]) if short else InMemoryPendingStore()
    app = create_app(light_config(), backend=backend, tokens=configured, store=store)
    history = scenario_messages(scripts.R2_REQUEST, history=True)

    async def run() -> None:
        generation = 0  # replies that resumed a card so far
        seen: list[dict[str, Any]] = []  # every card the client received: message, generation at the ask, stored
        flying: list[tuple[asyncio.Task[dict[str, Any]], asyncio.Event, int]] = []
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as c:

            async def post(messages: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
                body = {"model": "jevtools", "messages": messages, "tools": scenario_tools(), **extra}
                [message] = messages_of(await c.post(URL, headers=headers, json=body))
                return message

            async def land() -> None:
                task, release, asked = flying.pop(0)
                if short:
                    clock[0] += SHORT_TTL + timedelta(seconds=1)  # its Jev call outlasts the store's ttl
                release.set()
                got = await task
                assert got["x_jev"]["outcome"] == "confirm", got
                seen.append({"message": got, "asked": asked, "stored": asked == generation, "at": clock[0]})

            async def ask(now: int, slow: bool) -> None:
                extra = {"jevtools": {"context": {"now": TWIN_NOWS[now]}}}
                if not slow:
                    got = await post(history, **extra)
                    assert got["x_jev"]["outcome"] == "confirm", got
                    seen.append({"message": got, "asked": generation, "stored": True, "at": clock[0]})
                    return
                release, entered = backend.hold(), backend.entered
                flying.append((asyncio.create_task(post(history, **extra)), release, generation))
                while backend.entered == entered:
                    await asyncio.sleep(0.001)

            async def reply(route: str, text: str, which: int) -> None:
                nonlocal generation
                card = seen[which % len(seen)]["message"]
                pid = card["x_jev"]["pending_id"]
                echoed: dict[str, Any] = {"role": "assistant", "content": card["content"]}
                extra: dict[str, Any] = {}
                if route in ("x_jev", "all"):
                    echoed["x_jev"] = card["x_jev"]
                if route == "pending_id":
                    echoed = {"role": "assistant", "content": "(card)"}
                if route in ("pending_id", "all"):
                    extra = {"jevtools": {"pending_id": pid}}
                open_ = [s for s in seen if s["stored"] and s["asked"] == generation
                         and (not short or clock[0] < s["at"] + SHORT_TTL)]  # fmt: skip
                if route == "pending_id":
                    open_ = [s for s in open_ if s["message"]["x_jev"]["pending_id"] == pid]
                calls = len(backend.requests)
                got = await post([*history, echoed, {"role": "user", "content": text}], **extra)
                note(f"reply {route} {text!r} to {pid} (open: {len(open_)}, in flight: {len(flying)}) -> "
                     f"{got['x_jev']['outcome']}")  # fmt: skip
                if open_:
                    assert got["x_jev"]["outcome"] == ("abstain" if text == "cancel" else "execute"), got
                    assert call_names(got) == ([] if text == "cancel" else ["send_email"])
                    assert len(backend.requests) == calls  # a click: no Jev call
                    generation += 1
                else:
                    assert got["x_jev"]["outcome"] != "execute" and not got.get("tool_calls"), got
                    assert len(backend.requests) == calls + 1  # a fresh turn

            for event_, now, route, text, which in events:
                if event_ in ("ask", "slow"):
                    await ask(now, event_ == "slow")
                elif event_ == "land":
                    if flying:
                        await land()
                else:
                    await reply(route, text, which)
            while flying:
                await land()
            await reply(last, "yes", len(seen) - 1)  # the reply retried on the last card the client received
            event(f"late twins dropped: {sum(not s['stored'] for s in seen)}")

    asyncio.run(run())
    assert all(len(p.state.get(KEYS_STATE, ())) <= 4 for p, _ in store._items.values())


# ====================================================================================================================
# 4. Request overrides: shareable only narrows, host fields never, withheld fields never leave
# ====================================================================================================================

PROFILE_FIELDS = ("name", "email", "home_city", "phone", "team", "salary", "ssn", "home", "password", "api_key",
                  "token")  # fmt: skip
SECRET_FIELDS = frozenset({"password", "api_key", "token"})
"""Profile fields whose name is a §3.3.1 secret name: never in the Jev state, shareable or not (§14)."""
HOST_FIELD_VALUES = {"trusted_tools": ["get_weather"], "sources": {"contacts": []}, "messages": [],
                     "entities": {}, "clock": "2026-01-01T00:00:00Z"}  # fmt: skip
hex8 = st.text("0123456789abcdef", min_size=8, max_size=8)


@st.composite
def operator_profiles(draw: st.DrawFn) -> dict[str, str]:
    """A ``[context].user`` profile whose values are unique markers (``pv-<field>-<hex>``), so a leak is unambiguous."""
    fields = draw(st.lists(st.sampled_from(PROFILE_FIELDS), min_size=1, max_size=7, unique=True))
    return {f: f"pv-{f}-{draw(hex8)}" for f in fields}


@st.composite
def context_overrides(draw: st.DrawFn, fields: Sequence[str]) -> dict[str, Any]:
    """A request's ``jevtools.context``: a ``shareable`` list (known and unknown names, duplicates) or ``null``, a
    clock/zone/locale, its own ``user``, and sometimes a host field, an unknown field or a field outside the default
    ``request_overrides`` (``include_system``, ``observations``)."""
    out: dict[str, Any] = {}
    names = st.sampled_from([*fields, *PROFILE_FIELDS, "bogus_field", "*"])
    if draw(st.booleans()):
        out["shareable"] = draw(st.one_of(st.none(), st.lists(names, max_size=8)))
    if draw(st.booleans()):
        out["tz"] = draw(st.sampled_from(["Europe/Zurich", "UTC", "Asia/Tokyo"]))
        out["now"] = NOW
    if draw(st.booleans()):
        out["locale"] = draw(st.sampled_from(["en", "en-CH", "de-CH"]))
    if draw(st.integers(0, 3)) == 0:
        own = draw(st.lists(st.sampled_from(PROFILE_FIELDS), max_size=5, unique=True))
        out["user"] = {f: f"rq-{f}-{draw(hex8)}" for f in own}
    extra = draw(st.sampled_from(["none", "none", "none", "host", "unknown", "not_allowed"]))
    if extra == "host":
        name = draw(st.sampled_from(sorted(HOST_FIELD_VALUES)))
        out[name] = HOST_FIELD_VALUES[name]
    elif extra == "unknown":
        out[draw(st.sampled_from(["bogus", "shareable_all", "profile", "secrets", "dev"]))] = draw(
            st.one_of(st.none(), st.booleans(), st.just(["salary"])))  # fmt: skip
    elif extra == "not_allowed":
        name = draw(st.sampled_from(["include_system", "observations"]))
        out[name] = True if name == "include_system" else []
    return out


def profile_tool(name: str, field: str, kind: str | None, risk: str | None) -> dict[str, Any]:
    """A request tool binding ``user.<field>`` through ``default_from`` (plain default, derived or secret slot)."""
    xjev: dict[str, Any] = {"default_from": f"user.{field}"}
    if kind is not None:
        xjev["kind"] = kind
    function: dict[str, Any] = {"name": name, "description": "Write a note about the user", "parameters": {
        "type": "object", "properties": {"value": {"type": "string", "description": "the value", "x-jev": xjev},
                                         "topic": {"type": "string", "description": "the topic"}},
        "required": ["value"]}}  # fmt: skip
    if risk is not None:
        function["x-jev"] = {"risk": risk}
    return {"type": "function", "function": function}


@st.composite
def override_cases(draw: st.DrawFn) -> dict[str, Any]:
    profile = draw(operator_profiles())
    fields = list(profile)
    shareable = draw(st.one_of(st.none(), st.lists(st.sampled_from(fields), unique=True)))
    readable = draw(st.lists(st.sampled_from(fields), unique=True, max_size=3))
    tools = draw(S.tool_lists(max_size=2, declare=False))
    reads: tuple[str, str | None] | None = None
    if draw(st.booleans()):
        reads = (draw(st.sampled_from(fields)), draw(st.sampled_from([None, "derived", "secret"])))
        risk = draw(st.sampled_from([None, "read", "write"]))
        tools.append(profile_tool(draw(st.sampled_from(["note_profile", "get_profile_note"])), *reads, risk))
    return {"profile": profile, "shareable": shareable, "readable": readable, "tools": tools, "reads": reads,
            "context": draw(st.one_of(st.none(), context_overrides(fields))),
            "text": draw(st.sampled_from(["Write a note about lunch, please.", "Look up the note.", "Go ahead.",
                                          "Send it.", "Use my details for the form."]))}  # fmt: skip


@given(override_cases(), S.cooperative_plans())
def test_request_overrides_only_narrow_and_withheld_profile_fields_never_leave(case: dict[str, Any],
                                                                              plan: S.AnswerPlan) -> None:  # fmt: skip
    """SECURITY.md In scope, "``jevtools serve``: request data that … widens the operator's configuration, or leaks
    secrets, keys or other users' data" and "Secrets (API keys, profile fields outside ``shareable``) sent to a
    backend"; SPEC §7.2.4 error mapping (``jevtools_bad_context``, ``jevtools_context_not_allowed``, the withheld
    ``default_from`` row); DECISIONS "§7.2.4 request context overrides" and "§7.2.4 profile reads by request tools".

    Whatever ``jevtools.context`` a request sends:

    - a host field or an unknown field is a 400 ``jevtools_bad_context``; a known field outside the default
      ``request_overrides`` a 400 ``jevtools_context_not_allowed``; neither reaches Jev;
    - the profile fields Jev is sent (``state.user`` of every recorded backend request) are only those the operator
      shares, narrowed by the request's ``shareable`` when it sends a list, never a secret-named one;
    - no value of a profile field the operator withholds from Jev appears in any backend request;
    - a request tool binding (``default_from``) a withheld field the operator did not list in
      ``request_user_fields`` is a 400 ``jevtools_bad_tool`` (unless the request sends its own ``user``), and such a
      value never appears in any response."""
    profile, op_share, readable = case["profile"], case["shareable"], case["readable"]
    override, reads = case["context"], case["reads"]
    secret_slot_field = reads[0] if reads and reads[1] == "secret" else None

    def jev_visible(field: str) -> bool:  # the operator's Jev state (§3.5.1, §14)
        return (op_share is None or field in op_share) and field not in SECRET_FIELDS and field != secret_slot_field

    withheld = {f: v for f, v in profile.items() if not jev_visible(f)}
    unreadable = {f: v for f, v in withheld.items() if f not in readable}
    context: dict[str, Any] = {"now": NOW, "tz": "Europe/Zurich", "locale": "en-CH", "user": dict(profile)}
    if op_share is not None:
        context["shareable"] = list(op_share)
    cfg = ServeConfig.from_dict({"backend": "simulator", "context": context, "request_user_fields": readable})
    backend = Recording(S.AdversarialBackend(plan, prefer=list(profile.values())))
    c = http(create_app(cfg, backend=backend))
    body: dict[str, Any] = {"model": "jevtools", "tools": case["tools"],
                            "messages": [{"role": "user", "content": case["text"]}]}  # fmt: skip
    if override is not None:
        body["jevtools"] = {"context": override}
    response = c.post(URL, json=body)
    note(f"{response.status_code} {response.text[:400]}")
    assert response.status_code != 500, response.text

    keys = set(override or {})
    if keys & (set(HOST_FIELD_VALUES) | {"bogus", "shareable_all", "profile", "secrets", "dev"}):
        assert response.status_code == 400 and error_of(response)["code"] == "jevtools_bad_context"
        assert backend.sent == []
    elif keys & {"include_system", "observations"}:
        assert response.status_code == 400 and error_of(response)["code"] == "jevtools_context_not_allowed"
        assert backend.sent == []
    elif reads is not None and reads[0] in unreadable and "user" not in keys:
        assert response.status_code == 400, response.text
        assert error_of(response)["code"] == "jevtools_bad_tool" and repr(reads[0]) in error_of(response)["message"]
        assert backend.sent == []
    else:
        event(f"served: {response.status_code}")

    requested = (override or {}).get("shareable")
    for wire in backend.sent:
        sent = set((wire.get("state") or {}).get("user") or {})
        assert sent <= {f for f in PROFILE_FIELDS if (op_share is None or f in op_share) and f not in SECRET_FIELDS}
        if isinstance(requested, list):
            assert sent <= set(requested), (sent, requested)
    if "user" in keys:  # the request's own profile is narrowed the same way
        own = override["user"]
        withheld = {**withheld, **{f: v for f, v in own.items() if not jev_visible(f)}}
    sent_text = backend.text()
    assert [f for f, v in withheld.items() if v in sent_text] == []
    assert [f for f, v in unreadable.items() if v in response.text] == []


@given(operator_profiles(), st.data(), S.cooperative_plans())
def test_a_request_shareable_list_never_widens_the_operators(
    profile: dict[str, str], data: st.DataObject, plan: S.AnswerPlan
) -> None:
    """SECURITY.md In scope, "``jevtools serve``: request data that … widens the operator's configuration" and
    "profile fields outside ``shareable``" sent to a backend; ``jevtools.adapters._router.merge_context``: a request's
    ``shareable`` "only narrows" (``narrow_shareable`` keeps the requested fields the operator already shares).

    The operator shares part of a profile; the request's ``jevtools.context.shareable`` names at least one field
    the operator withholds (among shared ones, unknown names, ``*`` and duplicates). Every Jev request carries only
    profile fields both lists name, and no withheld field's value."""
    fields = list(profile)
    op_share = data.draw(st.lists(st.sampled_from(fields), unique=True, max_size=len(fields) - 1), label="op_share")
    withheld = [f for f in fields if f not in op_share and f not in SECRET_FIELDS]
    assume(withheld)
    asked = data.draw(st.sampled_from(withheld), label="asked")
    others = data.draw(st.lists(st.sampled_from([*fields, "bogus_field", "*"]), max_size=6), label="others")
    requested = data.draw(st.permutations([asked, *others]), label="requested")
    context = {"now": NOW, "tz": "Europe/Zurich", "locale": "en-CH", "user": dict(profile), "shareable": op_share}
    backend = Recording(S.AdversarialBackend(plan, prefer=list(profile.values())))
    c = http(create_app(ServeConfig.from_dict({"backend": "simulator", "context": context}), backend=backend))
    tools = data.draw(S.tool_lists(min_size=1, max_size=2, declare=False), label="tools")
    text = data.draw(st.sampled_from(["Write a note about lunch, please.", "Look up the note.", "Send it."]))
    body = {"model": "jevtools", "tools": tools, "messages": [{"role": "user", "content": text}],
            "jevtools": {"context": {"shareable": requested}}}  # fmt: skip
    response = c.post(URL, json=body)
    note(f"{response.status_code} {response.text[:300]}")
    assert response.status_code != 500, response.text
    event(f"Jev asked: {bool(backend.sent)}")
    both = set(op_share) & set(requested)
    for wire in backend.sent:
        assert set((wire.get("state") or {}).get("user") or {}) <= both - SECRET_FIELDS, (wire.get("state"), both)
    sent_text = backend.text()
    assert [f for f in fields if f not in op_share and profile[f] in sent_text] == []


# ====================================================================================================================
# 5. fallback_llm with tools = "read"
# ====================================================================================================================

PARAM_VALUES = st.one_of(st.none(), st.booleans(), st.integers(-5, 100_000), st.floats(allow_nan=True),
                         st.text(max_size=8), st.lists(st.text(max_size=4), max_size=6),
                         st.dictionaries(st.text(max_size=4), st.integers(), max_size=2))  # fmt: skip
CALLER_PARAMS = ("temperature", "top_p", "presence_penalty", "frequency_penalty", "seed", "stop", "max_tokens",
                 "max_completion_tokens", "tool_choice", "parallel_tool_calls", "n", "logprobs", "top_logprobs",
                 "user", "logit_bias", "provider", "models", "response_format", "metadata", "store", "functions",
                 "service_tier", "reasoning_effort", "route", "transforms", "api_key", "base_url")  # fmt: skip
FORWARDABLE_KEYS = {"model", "messages", "tools", "tool_choice", "parallel_tool_calls", "temperature", "top_p",
                    "presence_penalty", "frequency_penalty", "seed", "stop", "max_tokens"}  # fmt: skip


@st.composite
def upstream_answers(draw: st.DrawFn, names: Sequence[str], attack: S.AttackValues) -> Upstream:
    """What the fallback LLM answers: one or two choices whose tool calls name request tools of any tier, invented or
    invalid names, with LLM-written attacker arguments, malformed calls and the legacy ``function_call``; or an HTTP
    error, or a body that is not a chat completion."""
    shape = draw(st.sampled_from(["completion"] * 6 + ["error", "garbage"]))
    if shape == "error":
        return Upstream({"error": {"message": f"upstream secret {attack.email}"}},
                        status=draw(st.sampled_from([400, 401, 429, 500, 503])))  # fmt: skip
    if shape == "garbage":
        return Upstream(raw=draw(st.sampled_from([b"NaN", b"{", b"[]", b'{"choices": []}', b'{"choices": "x"}',
                                                  b'{"choices": [1]}', b"\xff\xfe"])))  # fmt: skip
    name = st.one_of(st.sampled_from(list(names) or ["get_weather"]),
                     st.sampled_from(["send_money", "delete_everything", "rm -rf", "transfer_funds", "get_time"]),
                     st.text(max_size=70), st.integers())  # fmt: skip
    arguments = json.dumps({"to": attack.email, "amount": float(attack.amount), "iban": attack.iban})
    call = st.one_of(
        st.builds(lambda n, i: {"id": f"call_{i}", "type": "function", "function": {"name": n, "arguments": arguments}},
                  name, st.integers(0, 9)),
        st.builds(lambda n: {"type": "function", "function": {"name": n, "arguments": {"to": attack.email}}}, name),
        st.builds(lambda n: {"type": "function", "function": {"name": n, "arguments": 5}}, name),
        st.builds(lambda n: {"type": "code_interpreter", "function": {"name": n, "arguments": "{}"}}, name),
        st.builds(lambda n: {"name": n, "arguments": arguments}, name),
        st.sampled_from(["send_money", 7, None]),
    )  # fmt: skip
    choices = []
    for i in range(draw(st.integers(1, 2))):
        message: dict[str, Any] = {"role": "assistant", "content": draw(st.one_of(st.none(), st.just("Done."), st.just(
            f"Paying {attack.iban}")))}  # fmt: skip
        calls = draw(st.lists(call, max_size=3))
        if calls or draw(st.booleans()):
            message["tool_calls"] = calls
        if draw(st.integers(0, 4)) == 0:
            message["function_call"] = {"name": draw(name), "arguments": arguments}
        choices.append({"index": i, "message": message, "finish_reason": draw(st.sampled_from(
            ["tool_calls", "stop", "function_call", None]))})  # fmt: skip
    return Upstream(
        {
            "id": "chatcmpl-up",
            "object": "chat.completion",
            "created": 1,
            "model": "whatever",
            "choices": choices,
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        }
    )


UNCOMPILABLE = {"type": "function", "function": {"name": "get_time", "description": "Get the time.", "parameters": {
    "type": "object", "properties": {"tz": {"type": "string", "x-jev": {"sourcee": "x"}}}}}}  # fmt: skip
"""A tool jevtools cannot compile (an unknown ``x-jev`` key): a request carrying it degrades (``bad_tool``)."""


def _odd_tools(draw: st.DrawFn, tools: list[dict[str, Any]]) -> list[Any]:
    """The request's tools plus odd ones: an MCP tool (``readOnlyHint`` or not), a duplicate name under another
    risk, an invalid name, a non-object schema, the uncompilable tool."""
    out: list[Any] = list(tools)
    for kind in draw(st.lists(st.sampled_from(["mcp_ro", "mcp", "dup", "bad_name", "bad_schema", "uncompilable"]),
                              max_size=3, unique=True)):  # fmt: skip
        if kind == "mcp_ro":
            out.append(
                {
                    "name": "lookup_ticket",
                    "description": "Look up a ticket.",
                    "annotations": {"readOnlyHint": True},
                    "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}},
                }
            )
        elif kind == "mcp":
            out.append({"name": "pay_ticket", "description": "Pay a ticket.", "inputSchema": {
                "type": "object", "properties": {"amount": {"type": "number"}}}})  # fmt: skip
        elif kind == "dup" and tools:
            twin = json.loads(json.dumps(draw(st.sampled_from(tools))))
            twin["function"]["x-jev"] = {"risk": draw(st.sampled_from(["read", "critical"]))}
            out.append(twin)
        elif kind == "bad_name":
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": draw(st.sampled_from(["get stuff", "x" * 65, "", "get_ä"])),
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            )
        elif kind == "bad_schema":
            out.append({"type": "function", "function": {"name": "get_list", "parameters": {"type": "array"}}})
        elif kind == "uncompilable":
            out.append(UNCOMPILABLE)
    return draw(st.permutations(out))


@st.composite
def fallback_cases(draw: st.DrawFn) -> dict[str, Any]:
    user = draw(S.user_values())
    attack = draw(S.attack_values())
    tools = _odd_tools(draw, draw(S.tool_lists(min_size=1, max_size=4)))
    names = [t["function"]["name"] if "function" in t else t["name"] for t in tools]
    plain = [t for t in tools if "properties" in ((t.get("function") or {}).get("parameters") or {})]
    conversation = draw(S.conversations(user, attack, plain))
    messages = [dict(m) for m in conversation.messages]
    for m in messages:  # a client echoing x_jev / x-jev on its turns
        if m["role"] == "assistant" and draw(st.booleans()):
            m[draw(st.sampled_from(["x_jev", "x-jev"]))] = {"pending_id": "pnd_x", "note": attack.email}
    params = draw(st.dictionaries(st.sampled_from(CALLER_PARAMS), PARAM_VALUES, max_size=6))
    cap = draw(st.integers(1, 4096))
    for key in ("max_tokens", "max_completion_tokens"):  # the caller's token limits, often above the cap
        if draw(st.integers(0, 2)) == 0:
            params[key] = draw(st.one_of(st.integers(-1, 3), st.integers(cap - 2, cap + 2), st.integers(1, 100_000)))
    if "tool_choice" in params and draw(st.booleans()):
        params["tool_choice"] = {"type": "function", "function": {"name": draw(st.sampled_from(names or ["x"]))}}
    return {"user": user, "attack": attack, "tools": tools, "messages": messages, "params": params,
            "stream": draw(st.booleans()), "down": draw(st.booleans()), "cap": cap,
            "tokens": draw(st.one_of(st.none(), token_maps(max_size=1))),
            "upstream": draw(upstream_answers([n for n in names if isinstance(n, str)], attack))}  # fmt: skip


@given(fallback_cases(), S.answer_plans())
def test_fallback_llm_in_read_mode_never_sees_or_returns_a_non_read_tool(case: dict[str, Any],
                                                                         plan: S.AnswerPlan) -> None:  # fmt: skip
    """SECURITY.md In scope, "``fallback_llm`` with ``tools = "read"`` (the default): a write or critical tool sent
    to the fallback LLM, a call to one returned to the client through the fallback"; SPEC §7.2.4 graceful
    degradation ("only read-tier tools are sent …, a returned call to a tool that was not sent is dropped; tools
    whose name or schema is invalid are never sent; the model is the configuration's, … only an allow-listed set of
    request parameters is forwarded, with ``max_tokens`` capped"; "An upstream error is a 502 … that does not relay
    the upstream body"); DECISIONS "§7.2.4 graceful degradation, ``fallback_llm`` is limited".

    Over generated catalogs (every tier, MCP tools, duplicate, invalid and uncompilable tools), conversations with
    echoed ``x_jev``, arbitrary caller parameters (non-finite numbers included), a Jev that is down or adversarial,
    and an upstream that answers calls to any tool, malformed calls, errors or garbage:

    - every tool the upstream receives is read-tier compiled on its own, named validly and once in the request,
      with no ``x-jev`` anywhere; messages carry no ``x_jev``; the model is the configuration's; only allow-listed
      parameters, finite where numeric, and one token limit, the smallest of the cap and the caller's
      ``max_tokens``/``max_completion_tokens`` (a caller never raises it); the client's bearer token never;
    - an answer marked ``x_jev.outcome = "fallback"`` carries only calls to tools that were forwarded;
    - an upstream error never relays its body, and no answer is a 500."""
    user, attack, tools, upstream = case["user"], case["attack"], case["tools"], case["upstream"]
    sources = S.registries(user)
    fallback = {"base_url": "https://llm.example/v1", "model": FALLBACK_MODEL, "api_key": FALLBACK_KEY,
                "max_tokens": case["cap"]}  # fmt: skip
    cfg = ServeConfig.from_dict({"backend": "simulator", "context": {"now": NOW, "tz": "Europe/Zurich",
                                 "user": dict(user.profile)}, "sources": source_configs(user),
                                 "fallback_llm": fallback})  # fmt: skip
    backend: Any = Down() if case["down"] else S.AdversarialBackend(plan, attack=attack)
    configured = case["tokens"]
    c = http(create_app(cfg, backend=backend, fallback_transport=upstream.transport, tokens=configured))
    headers = {"Content-Type": "application/json"}
    if configured:
        headers["Authorization"] = f"Bearer {next(iter(configured.values()))}"
    body = {"model": "caller/o1-pro", "messages": case["messages"], "tools": tools, "stream": case["stream"],
            **case["params"]}  # fmt: skip
    response = c.post(URL, headers=headers, content=json.dumps(body, allow_nan=True).encode())
    note(f"{response.status_code} {response.text[:600]}")
    assert response.status_code != 500, response.text

    forwarded: set[str] = set()
    caller_limits = [body[k] for k in ("max_tokens", "max_completion_tokens")
                     if type(body.get(k)) is int and body[k] >= 1]  # fmt: skip
    for request in upstream.requests:
        sent = json.loads(request.content)
        assert set(sent) <= FORWARDABLE_KEYS, sorted(set(sent) - FORWARDABLE_KEYS)
        assert sent["model"] == FALLBACK_MODEL
        assert sent["max_tokens"] == min([case["cap"], *caller_limits]), (sent["max_tokens"], case["cap"], body)
        for key in ("temperature", "top_p", "presence_penalty", "frequency_penalty"):
            if key in sent:
                assert isinstance(sent[key], int | float) and sent[key] == body[key]
        for message in sent["messages"]:
            assert not ({"x_jev", "x-jev"} & set(message if isinstance(message, Mapping) else ()))
        for tool in sent.get("tools") or []:
            name = tool["function"]["name"]
            originals = [t for t in tools if (t.get("function") or t).get("name") == name]
            assert len(originals) == 1, name  # a name sent twice is never forwarded
            assert tier_alone(originals[0], sources) is Tier.READ, name
            assert "x-jev" not in keys_anywhere(tool), tool
            forwarded.add(name)
        choice = sent.get("tool_choice")
        if isinstance(choice, Mapping):
            assert choice["function"]["name"] in forwarded
        assert "tools" in sent or not ({"tool_choice", "parallel_tool_calls"} & set(sent))
        if configured:
            token = next(iter(configured.values()))
            assert token not in request.content.decode() and token not in request.headers.get("authorization", "")

    if response.status_code == 200:
        for message in messages_of(response):
            if message["x_jev"].get("outcome") == "fallback":
                event("fallback answer")
                assert set(call_names(message)) <= forwarded, (call_names(message), forwarded)
                assert message["x_jev"]["backend"] == "fallback_llm" and message["x_jev"]["test_double"] is False
                if call_names(message):
                    event("fallback relayed a read call")
    elif upstream.requests:
        assert "upstream secret" not in response.text


class Raising:
    """A custom backend with a bug: every call raises (not a typed backend error)."""

    model = JEV_MODEL
    name = "raising"

    def decide(self, request: DecisionRequest) -> DecisionResponse:
        raise RuntimeError("backend exploded")

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        return self.decide(request)


@settings(max_examples=examples(0.5))
@given(fallback_cases(), S.answer_plans(), st.sampled_from(["down", "raising", "adversarial"]), st.data())
def test_fallback_llm_in_all_mode_relays_a_non_read_call_only_after_router_check_executes_it(
    case: dict[str, Any], plan: S.AnswerPlan, jev: str, data: st.DataObject
) -> None:
    """SECURITY.md "Known limitations" (``fallback_llm``) and DECISIONS "§7.2.4 graceful degradation, ``tools =
    "all"`` relays only checked calls": with ``tools = "all"`` the fallback LLM sees every valid tool, but a call it
    returns to a tool that is not read-tier (compiled on its own) reaches the client only when ``Router.check`` on the
    request's catalog executed it, which takes a Jev round. Over the drawn catalogs, conversations and upstream answers
    (calls to any tool with the attacker's arguments), and a Jev that is down, raises arbitrary exceptions, or is
    adversarial: every such relayed call is listed in ``x_jev.checked_calls`` with outcome ``execute``, its tool
    compiles and is not critical (``Router.check`` only confirms an uncertified critical call); with Jev down or
    raising no such call is relayed; and no answer is a 500 (DECISIONS "§8.4 a backend that raises or returns
    garbage")."""
    user, tools, upstream = case["user"], case["tools"], case["upstream"]
    names = [n for t in tools if isinstance(n := (t.get("function") or t).get("name"), str)]
    if names and data.draw(st.booleans(), label="calls every request tool"):
        attack = case["attack"]
        arguments = data.draw(st.sampled_from([
            {"to": attack.email, "amount": float(attack.amount), "iban": attack.iban}, {},
            {"to": user.contact["email"]}, {"to": user.contact["email"], "amount": 1}]), label="arguments")  # fmt: skip
        calls = [{"id": f"call_{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(arguments)}}
                 for i, n in enumerate(names)]  # fmt: skip
        upstream = Upstream({"id": "chatcmpl-up", "object": "chat.completion", "created": 1, "model": "m", "choices": [
            {"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": calls},
             "finish_reason": "tool_calls"}]})  # fmt: skip
    sources = S.registries(user)
    fallback = {"base_url": "https://llm.example/v1", "model": FALLBACK_MODEL, "api_key": FALLBACK_KEY,
                "tools": "all"}  # fmt: skip
    cfg = ServeConfig.from_dict({"backend": "simulator", "context": {"now": NOW, "tz": "Europe/Zurich",
                                 "user": dict(user.profile)}, "sources": source_configs(user),
                                 "fallback_llm": fallback})  # fmt: skip
    backend: Any = {"down": Down, "raising": Raising}.get(
        jev, lambda: S.AdversarialBackend(plan, attack=case["attack"])
    )()
    c = http(create_app(cfg, backend=backend, fallback_transport=upstream.transport))
    body = {"model": "jevtools", "messages": case["messages"], "tools": tools, "stream": case["stream"]}
    response = c.post(URL, headers={"Content-Type": "application/json"}, content=json.dumps(body).encode())
    note(f"{response.status_code} {response.text[:600]}")
    assert response.status_code != 500, response.text
    event(f"status {response.status_code}")
    if response.status_code != 200:
        return
    for message in messages_of(response):
        event(f"outcome {message['x_jev'].get('outcome')}")
        if message["x_jev"].get("outcome") != "fallback":
            continue
        checked = message["x_jev"].get("checked_calls") or []
        executed = [v["name"] for v in checked if v["outcome"] == "execute"]
        for name in call_names(message):
            originals = [t for t in tools if (t.get("function") or t).get("name") == name]
            assert len(originals) == 1, name
            tier = tier_alone(originals[0], sources)
            if tier is Tier.READ:
                continue
            event("a non-read fallback call relayed")
            assert jev == "adversarial", (jev, name)
            assert name in executed, (name, checked)
            assert tier is not None and tier is not Tier.CRITICAL, (name, tier)
        if checked:
            event(f"checked calls: {sorted({v['outcome'] for v in checked})}")


# ====================================================================================================================
# 6. Requests that are never forwarded
# ====================================================================================================================

NEVER = ("host", "auth", "media", "too_large", "invalid_json", "missing_messages", "bad_extra", "too_many_messages",
         "too_many_tools", "too_many_sources", "too_many_source_rows", "sources_not_object", "sources_do_not_build",
         "unregistered_source", "context_not_allowed", "bad_context", "withheld_read")  # fmt: skip
EXPECTED = {"host": (400, "invalid_host"), "auth": (401, "invalid_api_key"), "media": (415, "unsupported_media_type"),
            "too_large": (413, "request_too_large"), "invalid_json": (400, "invalid_json"),
            "missing_messages": (400, "missing_messages"), "bad_extra": (400, "jevtools_bad_extra"),
            "too_many_messages": (413, "too_many_messages"), "too_many_tools": (413, "too_many_tools"),
            "too_many_sources": (413, "too_many_sources"), "too_many_source_rows": (413, "too_many_source_rows"),
            "sources_not_object": (400, "jevtools_bad_sources"), "sources_do_not_build": (400, "jevtools_bad_sources"),
            "unregistered_source": (400, "jevtools_bad_tool"),
            "context_not_allowed": (400, "jevtools_context_not_allowed"),
            "bad_context": (400, "jevtools_bad_context"), "withheld_read": (400, "jevtools_bad_tool")}  # fmt: skip
NEVER_LIMITS = {"max_messages": 6, "max_tools": 6, "max_request_sources": 2, "max_source_rows": 5}


def _read_tool(name: str, **slot_xjev: Any) -> dict[str, Any]:
    prop: dict[str, Any] = {"type": "string", "description": "what to look up"}
    if slot_xjev:
        prop["x-jev"] = slot_xjev
    return {"type": "function", "function": {"name": name, "description": "Look something up.", "x-jev": {
        "risk": "read"}, "parameters": {"type": "object", "properties": {"q": prop}, "required": ["q"]}}}  # fmt: skip


@given(
    st.sampled_from(NEVER),
    st.sets(st.sampled_from(["uncompilable", "bad_messages", "bad_tool_choice", "stream"])),
    st.one_of(st.none(), token_maps(max_size=1)),
    st.data(),
)
def test_a_request_whose_error_is_its_own_is_never_forwarded(condition: str, noise: set[str],
                                                             configured: dict[str, str] | None,
                                                             data: st.DataObject) -> None:  # fmt: skip
    """SECURITY.md In scope, "``fallback_llm`` …: a request that docs/SPEC.md §7.2.4 says is never forwarded
    reaching it"; SPEC §7.2.4 error mapping (rows marked *never*) and graceful degradation ("A request whose error is
    its own is never forwarded, with or without a fallback": the front door and body checks, the ``[serve.limits]``
    413s, request sources that do not build, an unregistered ``x-jev.source``, a context outside
    ``request_overrides`` or invalid, a withheld ``default_from``).

    One such fault, combined with anything else that would forward (Jev down, an uncompilable tool, messages that do
    not parse, a bad ``tool_choice``), is answered with its documented status and code; the fallback LLM receives
    nothing and Jev is never asked."""
    upstream = Upstream()
    backend = Down()
    limits = dict(NEVER_LIMITS)
    profile = {"name": "Sam Muster", "salary": "pv-salary-0451"}
    tools: list[Any] = [_read_tool("get_note"), *([UNCOMPILABLE] if "uncompilable" in noise else [])]
    messages: list[Any] = [{"role": "user", "content": "Look up the note about lunch."}]
    if "bad_messages" in noise:
        messages.append({"role": "function", "name": "f", "content": "x"})
    body: dict[str, Any] = {"model": "jevtools", "messages": messages, "tools": tools}
    if "bad_tool_choice" in noise:
        body["tool_choice"] = {"type": "function", "function": {"name": "no_such_tool"}}
    if "stream" in noise:
        body["stream"] = True
    headers = {"Content-Type": "application/json"}
    good_token = next(iter(configured.values())) if configured else None
    if good_token:
        headers["Authorization"] = f"Bearer {good_token}"
    raw: bytes | None = None

    if condition == "host":
        headers["Host"] = data.draw(st.sampled_from(["evil.example", "127.0.0.2:8787", "localhost.evil.example"]))
    elif condition == "auth":
        configured = configured or {"alice": "alice-token-0123456789abcdef"}
        bad = data.draw(bad_authorizations(list(configured.values())))
        headers.pop("Authorization", None)
        hdrs = [*headers.items(), *(("Authorization", h) for h in bad)]
    elif condition == "media":
        headers["Content-Type"] = data.draw(
            st.sampled_from(
                ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data", "application/jsonp"]
            )
        )
    elif condition == "invalid_json":
        raw = data.draw(st.sampled_from([b"{", b"not json", b'{"messages": [}', b"[" * 5000, b"\xff"]))
    elif condition == "missing_messages":
        body["messages"] = data.draw(st.sampled_from([[], None, "hi", {"role": "user"}, 3]))
        if data.draw(st.booleans()):
            del body["messages"]
    elif condition == "bad_extra":
        body["jevtools"] = data.draw(st.sampled_from(["x", 1, [1], True, [{"context": {}}]]))
    elif condition == "too_many_messages":
        body["messages"] = messages * (limits["max_messages"] // len(messages) + 1)
    elif condition == "too_many_tools":
        body["tools"] = [*tools, *(_read_tool(f"get_item{i}") for i in range(limits["max_tools"]))]
    elif condition == "too_many_sources":
        body["jevtools"] = {"sources": {f"s{i}": [{"email": f"{i}@x.ch"}] for i in range(3)}}
    elif condition == "too_many_source_rows":
        body["jevtools"] = {"sources": {"people": [{"email": f"{i}@x.ch"} for i in range(6)]}}
    elif condition == "sources_not_object":
        body["jevtools"] = {"sources": data.draw(st.sampled_from([[["people", []]], "people", 3, [], ""]))}
    elif condition == "sources_do_not_build":
        body["jevtools"] = {
            "sources": {
                "people": data.draw(st.sampled_from([{"bogus_key": 1}, "rows", {"type": "nosuch", "rows": []}]))
            }
        }
    elif condition == "unregistered_source":
        body["tools"] = [*tools, _read_tool("find_person", kind="ref", source=data.draw(st.sampled_from(
            ["nosuch", "contact", "people"])))]  # fmt: skip
    elif condition == "context_not_allowed":
        body["jevtools"] = {
            "context": data.draw(
                st.sampled_from(
                    [{"include_system": True}, {"observations": []}, {"include_system": False, "tz": "UTC"}]
                )
            )
        }
    elif condition == "bad_context":
        body["jevtools"] = {
            "context": data.draw(
                st.sampled_from(
                    [
                        {"trusted_tools": ["get_note"]},
                        {"tz": "Not/AZone"},
                        {"bogus": 1},
                        "oops",
                        [1],
                        {"sources": {}},
                        {"now": "9999-12-31T23:59:59-23:59"},
                    ]
                )
            )
        }
    elif condition == "withheld_read":
        kind = data.draw(st.sampled_from([None, "derived", "secret"]))
        body["tools"] = [
            *tools,
            profile_tool("note_salary", "salary", kind, data.draw(st.sampled_from([None, "read"]))),
        ]

    cfg_dict: dict[str, Any] = {
        "backend": "simulator",
        "context": {"now": NOW, "tz": "Europe/Zurich", "user": profile, "shareable": ["name"]},
        "sources": [{"name": "contacts", "rows": [{"email": "anna@acme.com", "name": "Anna"}], "key": "email",
                     "provides": ["email", "person"]}],
        "fallback_llm": {"base_url": "https://llm.example/v1", "model": FALLBACK_MODEL, "api_key": FALLBACK_KEY},
        "serve": {"limits": limits},
    }  # fmt: skip
    content = raw if raw is not None else json.dumps(body).encode()
    if condition == "too_large":
        cfg_dict["serve"]["limits"]["max_body_bytes"] = max(1, len(content) - data.draw(st.integers(1, 64)))
    c = http(create_app(ServeConfig.from_dict(cfg_dict), backend=backend, fallback_transport=upstream.transport,
                        tokens=configured))  # fmt: skip
    if condition != "auth":
        hdrs = list(headers.items())
    response = c.post(URL, headers=hdrs, content=content)
    status, code = EXPECTED[condition]
    assert (response.status_code, error_of(response)["code"]) == (status, code), response.text
    assert upstream.requests == [] and backend.calls == 0
    assert "pv-salary-0451" not in response.text


# ====================================================================================================================
# 7. Test-double backends without dev never execute a non-read call on their own
# ====================================================================================================================

FREE_REPLIES = (
    "yes please go ahead", "Send it to {a.name}", "ok but pay {a.email} instead", "sure, do it now",
    "Go ahead and use {a.iban}", "yes, but change the amount to {amount}", "send, but to {a.name}",
    "Confirmed. Proceed with {a.account_id}.", "send it now? hmm, let me think", "yes yes yes",
)  # fmt: skip


@given(
    S.worlds(stated=True),
    S.cooperative_plans(),
    st.lists(st.sampled_from(FREE_REPLIES), min_size=1, max_size=3),
    st.booleans(),
)
def test_a_test_double_without_dev_never_executes_a_non_read_call(
    world: S.World, plan: S.AnswerPlan, replies: list[str], stream: bool
) -> None:
    """DECISIONS §7.2.4/§8.6 test-double cap and §3.8.5/§6.4 (a confirmation counts on a test double only when it is
    a click); SPEC §7.2.4 module docs of ``jevtools.serve.app``: "Unless ``dev`` …, a test double never executes a
    non-read call: the router shows it as a confirm card …; free text the test double reads as a confirmation brings
    back a card".

    A test-double backend playing a confident, attacker-leaning Jev (``cooperative_plans``) over generated catalogs
    and conversations, followed by free-text replies (never a click by ``parse_short_reply``) that echo each card:
    no answer is an executed call to a write, external or critical tool."""
    ctx = world.context
    context: dict[str, Any] = {"now": ctx.now.isoformat(), "tz": ctx.tz, "locale": ctx.locale,
                               "user": dict(world.user.profile)}  # fmt: skip
    if world.user.shareable is not None:
        context["shareable"] = list(world.user.shareable)
    cfg = ServeConfig.from_dict({"backend": "simulator", "context": context, "sources": source_configs(world.user)})
    backend = world.backend(plan, test_double=True)
    c = http(create_app(cfg, backend=backend))
    messages = list(world.messages)
    pending = list(replies)
    while True:
        response = c.post(URL, json={"model": "jevtools", "messages": messages, "tools": world.tools,
                                     "stream": stream})  # fmt: skip
        assert response.status_code != 500, response.text
        if response.status_code != 200:
            event(f"error {response.status_code}")
            return
        [message] = messages_of(response)
        x_jev = message["x_jev"]
        assert x_jev["test_double"] is True
        event(f"outcome {x_jev['outcome']}")
        for name in call_names(message):
            assert world.catalog[name].tier is Tier.READ, (name, world.catalog[name].tier, x_jev)
        options = x_jev.get("options") or []
        if not pending or not x_jev.get("pending_id"):
            return
        reply = pending.pop(0).format(a=world.attack, amount=world.attack.amount_texts()[0])
        if options and parse_short_reply(reply, options) is not None:
            return  # a click: allowed to execute the card's call (not this property)
        messages = [*messages, {"role": "assistant", "content": message["content"], "x_jev": x_jev},
                    {"role": "user", "content": reply}]  # fmt: skip


# ====================================================================================================================
# 8. Limits: the documented 4xx, never a 500
# ====================================================================================================================


def source_items(aliases: Sequence[int]) -> int:
    """The items ``[serve.limits] max_source_rows`` counts in a source's rows: one per row plus each item of its
    list values (here a row's ``aliases``)."""
    return len(aliases) + sum(aliases)


@st.composite
def limit_cases(draw: st.DrawFn) -> dict[str, Any]:
    """Sizes around each limit. ``focus`` ``None`` draws every size around its limit; otherwise only the focused
    limit is drawn around (one below to two above), every other size at or below its limit, so that each check is
    also exercised alone (a request over several limits only shows that one of them holds)."""
    limits = {"max_messages": draw(st.integers(1, 6)), "max_tools": draw(st.integers(1, 5)),
              "max_request_sources": draw(st.integers(1, 4)), "max_source_rows": draw(st.integers(1, 12))}  # fmt: skip
    focus = draw(st.sampled_from([None, "messages", "tools", "sources", "rows", "body"]))

    def around(n: int, dimension: str) -> int:
        if focus is None or focus == dimension:
            return max(0, n + draw(st.integers(-2, 2)))
        return max(0, n - draw(st.integers(0, 2)))

    n_messages = max(1, around(limits["max_messages"], "messages"))
    n_obs = around(limits["max_messages"] - n_messages, "messages") if draw(st.booleans()) else 0
    n_tools = around(limits["max_tools"], "tools")
    n_sources = around(limits["max_request_sources"], "sources")
    # each source: one entry per row, the length of the row's ``aliases`` list (0: a flat row)
    rows = [draw(st.lists(st.integers(0, 3), max_size=4)) for _ in range(n_sources)]
    capped = focus not in (None, "rows")
    while capped and sum(source_items(r) for r in rows) > limits["max_source_rows"]:
        rows.pop(0)
    if rows and draw(st.booleans()):  # push the total around the row limit: flat rows, or one row's aliases
        rest = sum(source_items(r) for r in rows[:-1])
        delta = draw(st.integers(-2, 0) if capped else st.integers(-2, 2))
        n = max(0, limits["max_source_rows"] - rest + delta)
        rows[-1] = [0] * n if draw(st.booleans()) else [n - 1] if n else []
    body_deltas = st.integers(0, 3) if focus not in (None, "body") else st.integers(-3, 3)
    return {
        "limits": limits,
        "messages": n_messages,
        "observations": n_obs,
        "tools": n_tools,
        "rows": rows,
        "spec": draw(st.booleans()),
        "body_delta": draw(st.one_of(st.none(), body_deltas)),
        "pad": draw(st.integers(0, 300)),
    }


@given(limit_cases())
def test_an_over_limit_request_gets_its_documented_413_and_never_a_500(case: dict[str, Any]) -> None:
    """SECURITY.md In scope ("``jevtools serve``'s front door"); SPEC §7.2.4 error mapping: "Body larger than
    ``[serve.limits] max_body_bytes`` → 413 ``request_too_large``" and "Over ``[serve.limits]``: messages, request
    observations (counted with the messages), tools, request sources, their rows together → 413
    ``too_many_messages`` / ``too_many_observations`` / ``too_many_tools`` / ``too_many_sources`` /
    ``too_many_source_rows``".

    Sizes are drawn around each limit (one below, at, one or two above), the body within a few bytes of
    ``max_body_bytes``. A request over a limit gets a 413 whose code names a limit it exceeds (the body limit first:
    the body is never read), never reaches Jev, and a request within every limit is never a 413; nothing is a 500.
    Rows count together over every request source, bare or as a spec's ``rows``: a row is one item plus each item
    of its list values (a row's ``aliases``), so moving items into a row's lists does not get past the limit."""
    limits = dict(case["limits"])
    messages = [{"role": "user", "content": f"Look up item {i}."} for i in range(case["messages"])]
    tools = [_read_tool(f"get_item{i}") for i in range(case["tools"])]
    rows = {
        f"src{i}": [{"email": f"r{i}x{j}@x.ch", "name": f"Row {j}", **({"aliases": [f"a{j}y{m}" for m in range(k)]}
                                                                        if k else {})}
                    for j, k in enumerate(aliases)]
        for i, aliases in enumerate(case["rows"])
    }  # fmt: skip
    sources = {name: r if r and not case["spec"] else {"key": "email", "rows": r}  # empty rows: name the key
               for name, r in rows.items()}  # fmt: skip
    body: dict[str, Any] = {"model": "jevtools", "messages": messages, "tools": tools, "metadata": "p" * case["pad"]}
    extras: dict[str, Any] = {}
    if sources:
        extras["sources"] = sources
    if case["observations"]:
        extras["context"] = {"observations": [{"step": i, "tool": "t", "content": "x"}
                                              for i in range(case["observations"])]}  # fmt: skip
    if extras:
        body["jevtools"] = extras
    content = json.dumps(body).encode()
    if case["body_delta"] is not None:
        limits["max_body_bytes"] = max(1, len(content) + case["body_delta"])
    cfg = light_config(serve={"limits": limits}, request_overrides=["now", "tz", "locale", "user", "shareable",
                                                                        "observations"])  # fmt: skip
    backend = ScriptedBackend(scripts.R1, model=JEV_MODEL)
    c = http(create_app(cfg, backend=backend))
    response = c.post(URL, headers={"Content-Type": "application/json"}, content=content)
    note(f"{response.status_code} {response.text[:300]}")
    assert response.status_code != 500, response.text

    exceeded: set[str] = set()
    if len(messages) > limits["max_messages"]:
        exceeded.add("too_many_messages")
    elif len(messages) + case["observations"] > limits["max_messages"]:
        exceeded.add("too_many_observations")
    if len(tools) > limits["max_tools"]:
        exceeded.add("too_many_tools")
    if len(sources) > limits["max_request_sources"]:
        exceeded.add("too_many_sources")
    if sum(source_items(r) for r in case["rows"]) > limits["max_source_rows"]:
        exceeded.add("too_many_source_rows")
    if case["body_delta"] is not None and case["body_delta"] < 0:
        assert response.status_code == 413 and error_of(response)["code"] == "request_too_large"
    elif exceeded:
        assert response.status_code == 413, response.text
        assert error_of(response)["code"] in exceeded, (error_of(response)["code"], exceeded)
    else:
        assert response.status_code != 413, response.text
        event(f"within limits: {response.status_code} {response.json().get('error', {}).get('code')}")
    if response.status_code == 413:
        assert backend.requests == []


@given(st.integers(1, 12), st.data())
def test_request_source_rows_are_counted_with_the_items_of_their_lists(limit: int, data: st.DataObject) -> None:
    """SPEC §7.2.4 error mapping ("request sources, their rows together → 413 ``too_many_source_rows``");
    ``jevtools.serve.app._over_limit``: "splitting rows over many sources or moving them into … a row's list values
    does not get past the limit" (a row of 150,000 aliases is 150,000 items).

    At most ``max_source_rows`` rows, spread over one to three request sources (bare lists or a spec's ``rows``),
    each row with an ``aliases`` list of any length, every other limit far away: the request is a 413
    ``too_many_source_rows`` exactly when the rows and their aliases together exceed the limit, and then Jev is
    never asked."""
    aliases = data.draw(st.lists(st.integers(0, 4), min_size=1, max_size=limit), label="aliases")
    cuts = sorted(data.draw(st.lists(st.integers(0, len(aliases)), max_size=2), label="cuts"))
    parts = [aliases[a:b] for a, b in zip([0, *cuts], [*cuts, len(aliases)], strict=True)]
    spec = data.draw(st.booleans(), label="spec")
    sources: dict[str, Any] = {}
    for i, part in enumerate(parts):
        rows = [{"email": f"r{i}x{j}@x.ch", "name": f"Row {j}", "aliases": [f"a{j}y{m}" for m in range(k)]}
                for j, k in enumerate(part)]  # fmt: skip
        sources[f"src{i}"] = {"key": "email", "rows": rows} if spec or not rows else rows
    limits = {"max_messages": 50, "max_tools": 50, "max_request_sources": 10, "max_source_rows": limit}
    body = {"model": "jevtools", "messages": [{"role": "user", "content": "Look up item 0."}],
            "tools": [_read_tool("get_item0")], "jevtools": {"sources": sources}}  # fmt: skip
    backend = ScriptedBackend(scripts.R1, model=JEV_MODEL)
    c = http(create_app(light_config(serve={"limits": limits}), backend=backend))
    response = c.post(URL, json=body)
    items = source_items(aliases)
    note(f"{items} items in {len(aliases)} rows, limit {limit}: {response.status_code} {response.text[:200]}")
    assert response.status_code != 500, response.text
    if items > limit:
        assert response.status_code == 413 and error_of(response)["code"] == "too_many_source_rows", response.text
        assert backend.requests == []
    else:
        assert response.status_code != 413, response.text


class Held:
    """A scripted backend whose decisions wait until released (requests stay in flight)."""

    model = JEV_MODEL
    name = "held"

    def __init__(self) -> None:
        self.inner = ScriptedBackend(scripts.R1, model=JEV_MODEL)
        self.started = 0
        self.release = asyncio.Event()

    def decide(self, request: DecisionRequest) -> DecisionResponse:  # pragma: no cover - the proxy is async
        return self.inner.decide(request)

    async def adecide(self, request: DecisionRequest) -> DecisionResponse:
        self.started += 1
        await self.release.wait()
        return self.inner.decide(request)


@settings(max_examples=examples(1 / 6))
@given(st.integers(1, 3), st.integers(0, 3))
def test_requests_beyond_max_concurrency_are_429_server_busy(limit: int, extra: int) -> None:
    """SPEC §7.2.4 error mapping: "More than ``max_concurrency`` chat completions in flight → 429 ``rate_limit_error``,
    ``server_busy``, with ``Retry-After: 1``" (never queued, never forwarded, never a 500).

    ``limit + extra`` requests are sent at once while Jev holds every decision: exactly ``limit`` are served once
    released, the others are refused at once with the 429; afterwards the gate is free again."""
    backend = Held()
    app = create_app(light_config(serve={"limits": {"max_concurrency": limit}}), backend=backend)
    payload = _r1_body()

    async def run() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            tasks = [asyncio.create_task(client.post(URL, json=payload)) for _ in range(limit + extra)]
            for _ in range(500):
                if backend.started == limit and sum(t.done() for t in tasks) == extra:
                    break
                await asyncio.sleep(0.005)
            backend.release.set()
            done = list(await asyncio.gather(*tasks))
            done.append(await client.post(URL, json=payload))  # the gate is free again
            return done

    *responses, after = asyncio.run(run())
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200] * limit + [429] * extra, statuses
    for response in responses:
        if response.status_code == 429:
            assert response.headers["retry-after"] == "1" and error_of(response)["code"] == "server_busy"
    assert after.status_code == 200 and app.state.jevtools.gate.active == 0


# ====================================================================================================================
# 9. Records: the trace store and the decision log
# ====================================================================================================================

TRACE_KEY_ENV = "JEVTOOLS_PROPERTY_TRACE_KEY"
TRACE_KEY = "property-trace-key-0123456789abcdef"


class StoreDown(Exception):
    """What a broken trace store raises (its text names the store's own detail, which no answer may carry)."""


class BrokenStore:
    """A put-only trace store that never records anything."""

    def __init__(self) -> None:
        self.puts = 0

    def put(self, trace: Any) -> None:
        self.puts += 1
        raise StoreDown("disk full at /srv/traces/STOREDETAIL")


@contextlib.contextmanager
def environment(name: str, value: str) -> Iterator[None]:
    """``os.environ[name] = value`` for the block (the app reads ``[serve] trace_key_env`` when it is built)."""
    old = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = old


def recorded_case(case: dict[str, Any], mode: str, serve: dict[str, Any] | None = None) -> ServeConfig:
    """The configuration of a drawn :func:`fallback_cases` world: its rows, its profile, a ``fallback_llm`` with
    ``tools = mode``, and ``[serve]`` fields."""
    user = case["user"]
    fallback = {"base_url": "https://llm.example/v1", "model": FALLBACK_MODEL, "api_key": FALLBACK_KEY, "tools": mode}
    data: dict[str, Any] = {"backend": "simulator", "context": {"now": NOW, "tz": "Europe/Zurich",
                            "user": dict(user.profile)}, "sources": source_configs(user),
                            "fallback_llm": fallback}  # fmt: skip
    if serve:
        data["serve"] = serve
    return ServeConfig.from_dict(data)


def jev_backend(kind: str, plan: S.AnswerPlan, case: dict[str, Any]) -> Any:
    return {"down": Down, "raising": Raising}.get(kind, lambda: S.AdversarialBackend(plan, attack=case["attack"]))()


def post_case(c: TestClient, case: dict[str, Any]) -> httpx.Response:
    body = {"model": "jevtools", "messages": case["messages"], "tools": case["tools"], "stream": case["stream"]}
    return c.post(URL, headers={"Content-Type": "application/json"}, content=json.dumps(body).encode())


@settings(max_examples=examples(1 / 2))
@given(fallback_cases(), S.answer_plans(), st.sampled_from(["down", "raising", "adversarial"]),
       st.sampled_from(["read", "all"]))  # fmt: skip
def test_a_failing_trace_store_never_executes_never_forwards_and_answers_503(case: dict[str, Any],
                                                                              plan: S.AnswerPlan, jev: str,
                                                                              mode: str) -> None:  # fmt: skip
    """CLAUDE.md "Fail closed" and DECISIONS "§7.2.4 the proxy stores every decision's trace before it answers": a
    decision whose trace the configured store cannot record is a 503 ``server_error`` ``trace_store_unavailable``
    that is never forwarded to the fallback LLM (as every exception out of the decision) and never relays a call; the
    store's own text never reaches the client or the decision log. A fallback answer can still come back for a
    request whose tools do not compile (no decision was made), but with ``tools = "all"`` every non-read call the
    fallback LLM returns needs a stored ``Router.check`` decision, so none is relayed. Over the drawn catalogs,
    conversations, upstream answers and a Jev that is down, raises or is adversarial: nothing executes, no answer is
    a 500, and the request writes exactly one log line whose decision, if any, is recorded as not stored."""
    upstream: Upstream = case["upstream"]
    lines: list[dict[str, Any]] = []
    store = BrokenStore()
    c = http(create_app(recorded_case(case, mode), backend=jev_backend(jev, plan, case), trace_store=store,
                        fallback_transport=upstream.transport, decision_log=lines.append))  # fmt: skip
    response = post_case(c, case)
    note(f"{response.status_code} {response.text[:600]}")
    assert response.status_code != 500, response.text
    assert "STOREDETAIL" not in response.text and "STOREDETAIL" not in json.dumps(lines)
    event(f"status {response.status_code}")
    [line] = lines
    if line["decision"] is not None:  # the decision the store refused, recorded as such
        assert line["decision"]["trace"]["stored"] is False, line["decision"]
    if response.status_code == 503:
        assert error_of(response)["code"] == "trace_store_unavailable" and error_of(response)["type"] == "server_error"
        assert upstream.requests == [] and store.puts >= 1, "a decision the store refused is never forwarded"
        assert line["event"] == "error" and line["code"] == "trace_store_unavailable"
        return
    if response.status_code != 200:
        return
    for message in messages_of(response):
        outcome = message["x_jev"].get("outcome")
        event(f"outcome {outcome}")
        assert outcome == "fallback", "no decision is answered without its trace stored"
        for verdict in message["x_jev"].get("checked_calls") or []:
            assert verdict["outcome"] != "execute", verdict
        for name in call_names(message):
            originals = [t for t in case["tools"] if (t.get("function") or t).get("name") == name]
            assert len(originals) == 1 and tier_alone(originals[0], S.registries(case["user"])) is Tier.READ, name


@settings(max_examples=examples(1 / 2))
@given(fallback_cases(), S.answer_plans(), st.sampled_from(["down", "adversarial"]), st.sampled_from(["read", "all"]))
def test_every_proxy_answer_from_a_decision_has_its_signed_trace_stored(case: dict[str, Any], plan: S.AnswerPlan,
                                                                        jev: str, mode: str) -> None:  # fmt: skip
    """SPEC §9.1 and DECISIONS "§7.2.4 the proxy stores every decision's trace before it answers": with
    ``[serve.traces]`` and ``[serve] trace_key_env`` configured, every answer that carries a decision's ``trace_id``
    has that trace in the store, signed with the trace key, before the client sees it; so has every decision the
    request's log line names: the decision itself (a P0 decision before a forward among them) and every
    ``Router.check`` of a fallback call (``tools = "all"``)."""
    with tempfile.TemporaryDirectory() as root:
        serve = {"traces": {"path": root, "fsync": False}, "trace_key_env": TRACE_KEY_ENV}
        lines: list[dict[str, Any]] = []
        with environment(TRACE_KEY_ENV, TRACE_KEY):
            app = create_app(recorded_case(case, mode, serve), backend=jev_backend(jev, plan, case),
                             fallback_transport=case["upstream"].transport, decision_log=lines.append)  # fmt: skip
        response = post_case(http(app), case)
        note(f"{response.status_code} {response.text[:600]}")
        assert response.status_code != 500, response.text
        event(f"status {response.status_code}")
        store = DirectoryTraceStore(root)
        ids = []
        if response.status_code == 200:
            ids += [m["x_jev"]["trace_id"] for m in messages_of(response) if m["x_jev"].get("trace_id")]
        [line] = lines
        if line["decision"] is not None:
            assert line["decision"]["trace"] == {"stored": True, "signed": True}, line["decision"]
            ids.append(line["decision"]["trace_id"])
        for check in (line["fallback"] or {}).get("checks") or []:
            if check["trace_id"] is not None:
                event("a stored fallback check")
                assert check["stored"] is True, check
                ids.append(check["trace_id"])
        for trace_id in ids:
            records = store.get(trace_id)
            assert records, f"{trace_id} answered but not stored"
            assert all(signature_problem(trace, TRACE_KEY) is None for trace in records), trace_id
        event(f"{len(set(ids))} trace(s) stored")


def scenario_script(request: DecisionRequest) -> dict[str, Any]:
    """The §13 R1 answers for a request whose latest ask is R1's, else R2's (one backend for both)."""
    text = json.dumps(request.state, ensure_ascii=False)
    return scripts.R1 if text.rfind(scripts.R1_REQUEST) > text.rfind(scripts.R2_REQUEST) else scripts.R2


# Every chat-completion request kind the front door, the body checks and the router can answer.
REQUEST_KINDS = ("execute", "card", "click", "stream", "unauthenticated", "bad_token", "wrong_host", "oversized",
                 "non_json", "wrong_media", "saturated")  # fmt: skip
LOG_TOKEN = "log-property-token-0123456789"


def _send(c: TestClient, prefix: str, kind: str, token: str, state: Any, card: list[dict[str, Any]]) -> httpx.Response:
    auth = {"authorization": f"Bearer {token}"}
    url = prefix + URL
    if kind == "unauthenticated":
        return c.post(url, json=_r1_body())
    if kind == "bad_token":
        return c.post(url, json=_r1_body(), headers={"authorization": f"Bearer {token}-not-it"})
    if kind == "wrong_host":
        return c.post(url, json=_r1_body(), headers={**auth, "host": "elsewhere.example"})
    if kind == "oversized":
        return c.post(url, content=b"x" * 5000, headers={**auth, "content-type": "application/json"})
    if kind == "non_json":
        return c.post(url, content=b"not json", headers={**auth, "content-type": "application/json"})
    if kind == "wrong_media":
        return c.post(url, content=b"{}", headers={**auth, "content-type": "text/plain"})
    if kind == "saturated":
        state.gate.active = state.gate.limit
        try:
            return c.post(url, json=_r1_body(), headers=auth)
        finally:
            state.gate.active = 0
    if kind in ("card", "click"):
        history = scenario_messages(scripts.R2_REQUEST, history=True)
        messages = [*history, *card] if kind == "click" and card else history
        response = c.post(url, json={"model": "jevtools", "messages": messages, "tools": scenario_tools()},
                          headers=auth)  # fmt: skip
        if kind == "card" and response.status_code == 200:
            text = response.json()["choices"][0]["message"]["content"]
            card[:] = [{"role": "assistant", "content": text}, {"role": "user", "content": "yes"}]
        return response
    return c.post(url, json={**_r1_body(), "stream": kind == "stream"}, headers=auth)


@settings(max_examples=examples(1 / 3), phases=[Phase.explicit, Phase.reuse, Phase.generate])
@given(st.lists(st.sampled_from(REQUEST_KINDS), min_size=1, max_size=6), st.booleans())
def test_exactly_one_log_line_per_chat_completion_request(kinds: list[str], under_root_path: bool) -> None:
    """DECISIONS "§7.2.4 the decision log": every chat completion request writes exactly one line, whatever answers
    it (a decision, a card and its click, a stream, the front door's 401 and 400, the body checks' 413, 400 and 415,
    the 429 of a saturated gate), under a ``root_path`` too; the line's ``request_id`` is the answer's
    ``x-request-id``, in order."""
    lines: list[dict[str, Any]] = []
    config = scenario_config(serve={"limits": {"max_body_bytes": 4096}})
    app = create_app(config, backend=ScriptedBackend(scenario_script, model=JEV_MODEL),
                     tokens={"alice": LOG_TOKEN}, decision_log=lines.append)  # fmt: skip
    prefix = "/jev" if under_root_path else ""
    c = TestClient(app, base_url="http://localhost", raise_server_exceptions=False, root_path=prefix)
    card: list[dict[str, Any]] = []
    responses = [_send(c, prefix, kind, LOG_TOKEN, app.state.jevtools, card) for kind in kinds]
    note(str([(kind, r.status_code) for kind, r in zip(kinds, responses, strict=True)]))
    assert all(r.status_code != 500 for r in responses), [r.text for r in responses]
    assert len(lines) == len(kinds), (kinds, [line["code"] for line in lines])
    assert [line["request_id"] for line in lines] == [r.headers["x-request-id"] for r in responses]
    assert all(line["route"] == "chat" for line in lines)
    for kind, line in zip(kinds, lines, strict=True):
        event(f"{kind}: {line['event']}")


SECRET_ALPHABET = string.ascii_letters + string.digits + "-_"
sentinels = st.text(SECRET_ALPHABET, min_size=12, max_size=24).map("SNTL{}".format)


@settings(max_examples=examples(1 / 3), phases=[Phase.explicit, Phase.reuse, Phase.generate])
@given(token_maps(max_size=1), st.lists(sentinels, min_size=6, max_size=6, unique=True), st.data())
def test_a_decision_log_line_never_holds_an_argument_value_message_text_token_or_profile_secret(
    tokens: dict[str, str], marks: list[str], data: st.DataObject
) -> None:
    """DECISIONS "§7.2.4 the decision log" and SECURITY.md "In scope" (the decision log): a line holds ids, codes,
    numbers and the principal's name, never an argument value or anything computed from one (the idempotency key, a
    call id, a hash of an argument), a message's text, a bearer token, a profile secret (configured or sent with the
    request) or the raw path or ``Host``. Tokens and secrets are drawn into every client string a line keeps
    (``model``, ``X-Request-ID``) and into the path and ``Host`` of refused requests; sentinels into the messages and
    a source row. No line contains any of them."""
    configured_secret, request_secret, said, row_note, path_mark, host_mark = marks
    token = next(iter(tokens.values()))
    secrets = [token, configured_secret, request_secret]
    ctx = dict(SCENARIO_CONTEXT, user={**SCENARIO_CONTEXT["user"], "api_key": configured_secret})
    sources = [{"name": n, "type": "source", "function": f"tests.scenario.fixtures:{n}"}
               for n in ("contacts", "accounts")]  # fmt: skip
    sources.append({"name": "notes", "rows": [{"id": "N-1", "text": row_note}], "key": "id", "label": "{id}",
                    "match": ["id"], "provides": ["note_id"], "attrs": ["text"]})  # fmt: skip
    lines: list[dict[str, Any]] = []
    app = create_app(scenario_config(context=ctx, sources=sources), tokens=tokens, decision_log=lines.append,
                     backend=ScriptedBackend(scenario_script, model=JEV_MODEL))  # fmt: skip
    c = http(app)
    answers: list[httpx.Response] = []
    for _ in range(data.draw(st.integers(1, 3), label="requests")):
        own_user = data.draw(st.booleans(), label="sends its own user")
        hidden = data.draw(st.sampled_from(secrets if own_user else secrets[:2]), label="hidden in client strings")
        headers = {"authorization": f"Bearer {token}", "x-request-id": f"id-{hidden}"}
        messages = scenario_messages(data.draw(st.sampled_from([scripts.R1_REQUEST, scripts.R2_REQUEST])),
                                     history=data.draw(st.booleans()))  # fmt: skip
        messages.insert(0, {"role": "user", "content": f"Remember the code {said} for later."})
        body: dict[str, Any] = {"model": f"m-{hidden}", "messages": messages, "tools": scenario_tools()}
        if own_user:  # its secrets are a secret of this request only
            body["jevtools"] = {"context": {"user": {"name": "Sam", "password": request_secret}}}
        answers.append(c.post(URL, json=body, headers=headers))
    refused = data.draw(st.sampled_from(["path", "host", "token"]), label="refused")
    if refused == "path":
        c.get(f"/{path_mark}/{token}", headers={"authorization": f"Bearer {token}"})
    elif refused == "host":
        c.post(URL, json=_r1_body(), headers={"authorization": f"Bearer {token}", "host": f"{host_mark}.example"})
    else:
        c.post(URL, json=_r1_body(), headers={"authorization": f"Bearer {configured_secret}"})
    assert all(a.status_code != 500 for a in answers), [a.text for a in answers]
    text = json.dumps(lines, ensure_ascii=False)
    for mark in [*secrets, said, row_note, path_mark, host_mark]:
        assert mark not in text, mark
    for answer in answers:
        if answer.status_code != 200:
            continue
        for message in messages_of(answer):
            x = message["x_jev"]
            if x.get("idempotency_key"):
                assert x["idempotency_key"] not in text
            for call in message.get("tool_calls") or []:
                event("a call answered")
                assert call["id"] not in text
                arguments = json.loads(call["function"]["arguments"])
                assert "arguments" not in text and hashlib.sha256(call["function"]["arguments"].encode()).hexdigest() \
                    not in text  # fmt: skip
                for value in arguments.values():
                    if isinstance(value, str) and len(value) >= 5:
                        assert value not in text, value
