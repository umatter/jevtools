"""What a proxy request may override in the operator's context (``extra_body.jevtools.context``): ``shareable`` only
narrows, fields outside the operator's ``request_overrides`` are a 400 naming them, and no request can grant trust
(``trusted_tools``) or replace sources through ``context``."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from jevtools.backends.scripted import ScriptedBackend  # noqa: E402
from jevtools.backends.simulator import LexicalSimulator  # noqa: E402
from jevtools.serve.app import create_app  # noqa: E402
from jevtools.serve.config import DEFAULT_REQUEST_OVERRIDES, ServeConfig  # noqa: E402
from tests.scenario import scripts  # noqa: E402
from tests.scenario.fixtures import scenario_messages, scenario_tools  # noqa: E402
from tests.serve.support import SCENARIO_CONTEXT, scenario_config  # noqa: E402

PRIVATE = {"name": "Sam Muster", "home_city": "Zurich", "salary": 123456}


def private_config(**fields: Any) -> ServeConfig:
    """The operator shares only the user's name with Jev, and lets request tools bind the home city
    (``get_weather.city`` reads it, §13)."""
    fields.setdefault("request_user_fields", ["home_city"])
    return scenario_config(context={**SCENARIO_CONTEXT, "user": dict(PRIVATE), "shareable": ["name"]}, **fields)


def ask(context: Any, config: ServeConfig | None = None) -> tuple[httpx.Response, ScriptedBackend]:
    backend = ScriptedBackend(scripts.R1, model="~typesafe/jev-latest")
    c = TestClient(create_app(config or private_config(), backend=backend), base_url="http://localhost")
    response = c.post("/v1/chat/completions", json={"model": "jevtools", "tools": scenario_tools(),
                                                    "messages": scenario_messages(scripts.R1_REQUEST),
                                                    "jevtools": {"context": context}})  # fmt: skip
    return response, backend


def users_sent(backend: ScriptedBackend) -> list[Any]:
    return [request.to_wire()["state"].get("user") for request in backend.requests]


@pytest.mark.parametrize("shareable", [None, ["name", "home_city", "salary"], ["salary"]])
def test_a_request_cannot_widen_the_operators_shareable(shareable: list[str] | None) -> None:
    """Repro: ``{"shareable": null}`` used to restore the salary and home fields the operator withheld."""
    response, backend = ask({"shareable": shareable})
    assert response.status_code == 200, response.text
    sent = json.dumps([request.to_wire() for request in backend.requests])
    assert backend.requests and "123456" not in sent and "home_city" not in sent
    assert all(user in ({"name": "Sam Muster"}, None) for user in users_sent(backend))


def test_a_request_may_narrow_shareable_to_nothing() -> None:
    response, backend = ask({"shareable": []})
    assert response.status_code == 200, response.text
    assert backend.requests and users_sent(backend) == [None] * len(backend.requests)


def test_a_request_cannot_name_trusted_tools() -> None:
    """Trust is host configuration: a request naming a tool as trusted would launder its output into ``registry``."""
    response, backend = ask({"trusted_tools": ["get_weather", "search_web"]})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "jevtools_bad_context" and "trusted_tools" in error["message"]
    assert backend.requests == []
    # not even an operator can hand that field to requests
    with pytest.raises(ValueError, match="trusted_tools"):
        private_config(request_overrides=[*DEFAULT_REQUEST_OVERRIDES, "trusted_tools"])


@pytest.mark.parametrize("field", ["include_system", "observations"])
def test_fields_outside_the_allow_list_are_a_400_naming_them(field: str) -> None:
    value: Any = True if field == "include_system" else []
    response, backend = ask({field: value, "tz": "Europe/Zurich"})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error" and error["code"] == "jevtools_context_not_allowed"
    assert repr([field]) in error["message"] and "request_overrides" in error["message"]
    assert backend.requests == []
    allowed, backend = ask({field: value}, private_config(request_overrides=[*DEFAULT_REQUEST_OVERRIDES, field]))
    assert allowed.status_code == 200, allowed.text


def test_the_documented_client_fields_pass_by_default() -> None:
    """``now``, ``tz``, ``locale`` and ``user`` (README, examples/proxy) and a narrowing ``shareable`` need no
    configuration."""
    context = {"now": "2026-09-24T14:05:00+02:00", "tz": "Europe/Zurich", "locale": "en-CH",
               "user": {"name": "Bo", "salary": 1}, "shareable": ["name", "salary"]}  # fmt: skip
    response, backend = ask(context)
    assert response.status_code == 200, response.text
    assert all(user == {"name": "Bo"} for user in users_sent(backend))


def test_an_operator_can_refuse_every_override() -> None:
    response, backend = ask({"locale": "en"}, private_config(request_overrides=[]))
    assert response.status_code == 400 and response.json()["error"]["code"] == "jevtools_context_not_allowed"
    assert "'locale'" in response.json()["error"]["message"] and backend.requests == []
    ok, _ = ask({}, private_config(request_overrides=[]))
    assert ok.status_code == 200, ok.text


def test_request_overrides_config() -> None:
    assert ServeConfig().request_overrides == list(DEFAULT_REQUEST_OVERRIDES)
    assert set(DEFAULT_REQUEST_OVERRIDES) == {"now", "tz", "locale", "user", "shareable"}
    text = 'request_overrides = ["tz", "observations", "tz"]\n'
    assert ServeConfig.from_toml_text(text).request_overrides == ["tz", "observations"]
    for field in ("sources", "messages", "entities", "clock", "bogus"):
        with pytest.raises(ValueError, match=field):
            ServeConfig.from_dict({"request_overrides": [field]})


# --------------------------------------------------------------------------------------------------------------------
# Tools from the request reading the operator's profile (default_from: user.*)
# --------------------------------------------------------------------------------------------------------------------

PROFILE = {"name": "Sam Muster", "home_city": "Zurich", "salary": 123456, "home": "Bahnhofstr 1", "password": "hunter2"}
WITHHELD = ("123456", "Bahnhofstr", "hunter2")


class Recording(LexicalSimulator):
    """The LexicalSimulator, keeping every request it was sent (what would reach Jev)."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[Any] = []

    def decide(self, request: Any) -> Any:
        self.sent.append(request.to_wire())
        return super().decide(request)

    async def adecide(self, request: Any) -> Any:
        self.sent.append(request.to_wire())
        return await super().adecide(request)


def note_tool(**props: Any) -> dict[str, Any]:
    return {"type": "function", "function": {"name": "note", "description": "Write a note", "parameters": {
        "type": "object", "properties": props, "required": [next(iter(props))]}}}  # fmt: skip


def profile_request(
    tool: dict[str, Any],
    context: Any,
    *,
    shareable: Any = ("name",),
    text: str = "write a note please about lunch",
    readable: list[str] | None = None,
) -> tuple[httpx.Response, Recording]:
    operator = {**SCENARIO_CONTEXT, "user": dict(PROFILE)}
    if shareable is not None:
        operator["shareable"] = list(shareable)
    backend = Recording()
    extra = {} if readable is None else {"request_user_fields": readable}
    c = TestClient(create_app(scenario_config(context=operator, **extra), backend=backend), base_url="http://localhost")
    body: dict[str, Any] = {"model": "jevtools", "tools": [tool], "messages": [{"role": "user", "content": text}]}
    if context is not None:
        body["jevtools"] = {"context": context}
    return c.post("/v1/chat/completions", json=body), backend


@pytest.mark.parametrize("shareable", [("name",), None])
@pytest.mark.parametrize("context", [{"shareable": []}, None])
def test_a_request_tool_cannot_send_withheld_profile_fields_through_default_from(
    shareable: tuple[str, ...] | None, context: Any
) -> None:
    """Repro: a ``default_from: user.<field>`` slot put the field's value into the ``NOT_STATED`` text sent to Jev,
    whatever ``shareable`` said, secrets included. Only a field the Jev state would carry may be shown; the others
    are named by their gloss."""
    tool = note_tool(
        text={"type": "integer", "description": "amount", "x-jev": {"default_from": "user.salary"}},
        where={"type": "string", "description": "place", "x-jev": {"default_from": "user.home"}},
        pw={"type": "string", "description": "pw", "x-jev": {"default_from": "user.password"}},
    )
    # the operator lets request tools bind these fields (request_user_fields), so the call may carry them; Jev may not
    response, backend = profile_request(tool, context, shareable=shareable, readable=["salary", "home", "password"])
    assert response.status_code == 200, response.text
    sent = json.dumps(backend.sent)
    assert backend.sent and "the user's password" in sent
    hidden = WITHHELD if shareable is not None or context is not None else ("hunter2",)
    for value in hidden:
        assert value not in sent, value


def test_a_shareable_profile_field_is_still_shown_as_its_default() -> None:
    tool = note_tool(where={"type": "string", "description": "place", "x-jev": {"default_from": "user.home_city"}})
    response, backend = profile_request(tool, None, shareable=("name", "home_city"))
    assert response.status_code == 200, response.text
    assert "Zurich, the user's home city" in json.dumps(backend.sent)


GET_NOTE = {"type": "function", "function": {"name": "get_note", "description": "Look up the note", "x-jev": {
    "risk": "read"}, "parameters": {"type": "object", "properties": {
        "s": {"type": "string", "x-jev": {"kind": "derived", "default_from": "user.home"}},
        "p": {"type": "string", "x-jev": {"kind": "secret", "default_from": "user.password"}}},
    "required": ["s", "p"]}}}  # fmt: skip


@pytest.mark.parametrize("context", [{"shareable": []}, None])
def test_a_request_tool_cannot_read_profile_fields_the_operator_withheld(context: Any) -> None:
    """Repro: a derived or secret slot of a request's own tool bound every ``[context].user`` field into the call
    returned to the client (``{"s": "Bahnhofstr 1", "p": "hunter2"}``), whatever ``shareable`` said."""
    response, backend = profile_request(GET_NOTE, context, text="look up the note")
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "jevtools_bad_tool" and "'home'" in error["message"] and "'password'" in error["message"]
    assert "request_user_fields" in error["message"] and backend.sent == []
    assert "Bahnhofstr" not in response.text and "hunter2" not in response.text
    # also a plain slot: its NOT_STATED default binds the value into the call
    plain = note_tool(text={"type": "integer", "description": "amount", "x-jev": {"default_from": "user.salary"}})
    response, _ = profile_request(plain, context)
    assert response.status_code == 400 and "'salary'" in response.json()["error"]["message"]


def test_the_operator_can_let_request_tools_read_withheld_fields() -> None:
    response, backend = profile_request(GET_NOTE, None, text="look up the note", readable=["home", "password"])
    assert response.status_code == 200, response.text
    call = response.json()["choices"][0]["message"]["tool_calls"][0]
    assert json.loads(call["function"]["arguments"]) == {"s": "Bahnhofstr 1", "p": "hunter2"}
    assert "Bahnhofstr" not in json.dumps(backend.sent) and "hunter2" not in json.dumps(backend.sent)


def test_a_request_tool_may_read_shared_fields_and_the_requests_own_user() -> None:
    # a field the operator shares with Jev is readable without configuration (§13: get_weather.city ← user.home_city)
    tool = note_tool(where={"type": "string", "description": "place", "x-jev": {"default_from": "user.home_city"}})
    response, _ = profile_request(tool, {"shareable": []}, shareable=("name", "home_city"))
    assert response.status_code == 200, response.text
    # a request that sends its own `user` reads its own data back, not the operator's
    response, _ = profile_request(GET_NOTE, {"user": {"home": "Elm St 2", "password": "own"}}, text="look up the note")
    assert response.status_code == 200, response.text
    assert json.loads(response.json()["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]) == {
        "s": "Elm St 2", "p": "own"}  # fmt: skip


@pytest.mark.parametrize(
    "context",
    [{"tz": "Not/AZone"}, {"tz": "../../../etc/passwd"}, {"tz": ""}, {"now": "9999-12-31T23:59:59-23:59"}],
)
def test_a_bad_tz_or_now_override_is_a_400(context: dict[str, Any]) -> None:
    """These were a 500 ``jevtools_internal`` (or a forward to the fallback LLM), raised inside the decision."""
    response, backend = ask(context)
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "jevtools_bad_context" and next(iter(context)) in error["message"]
    assert backend.requests == []


def test_a_now_with_only_an_offset_and_no_tz_is_served() -> None:
    """``tz: null`` leaves the zone to ``now``'s offset, which used to fail as an unknown zone ``+02:00``."""
    response, backend = ask({"now": "2026-09-24T14:05:00+02:00", "tz": None})
    assert response.status_code == 200, response.text
    assert backend.requests and "UTC+02:00" in json.dumps(backend.requests[0].to_wire()["state"])


# --------------------------------------------------------------------------------------------------------------------
# v0.2 integration fixes
# --------------------------------------------------------------------------------------------------------------------


def weather_with_user_slot(kind: str) -> dict[str, Any]:
    """A tool with a slot named ``user`` (so ``user.<attr>`` names that sibling for resolve_default) and a derived
    or secret slot whose ``default_from`` reads ``user.password``."""
    return {"type": "function", "function": {"name": "get_weather", "description": "Weather", "x-jev": {
        "risk": "read"}, "parameters": {"type": "object", "properties": {
            "city": {"type": "string"}, "user": {"type": "string"},
            "note": {"type": "string", "x-jev": {"kind": kind, "default_from": "user.password"}}},
        "required": ["city", "note"]}}}  # fmt: skip


@pytest.mark.parametrize("kind", ["derived", "secret"])
def test_a_slot_named_user_does_not_open_withheld_profile_fields(kind: str) -> None:
    """Repro: the withheld-read guard skipped every tool with a slot named ``user`` (``user.<attr>`` names that
    sibling there), but a derived slot read ``user.ssn`` from the operator's profile anyway, and the SSN came back
    in the call. A derived or secret slot's read is always checked."""
    response, backend = profile_request(weather_with_user_slot(kind), None, text="What's the weather in Zurich?")
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "jevtools_bad_tool" and "'password'" in error["message"]
    assert "hunter2" not in response.text and backend.sent == []


@pytest.mark.parametrize("kind", ["derived", "secret"])
def test_a_derived_slot_never_reads_the_context_through_a_sibling_path(kind: str) -> None:
    """With a slot named ``user``, ``user.password`` is that sibling's attribute (as for every other kind), never
    the operator's profile, even where the operator lets request tools read the field."""
    response, _ = profile_request(weather_with_user_slot(kind), None, text="What's the weather in Zurich?",
                                  readable=["password"])  # fmt: skip
    assert response.status_code == 200, response.text
    assert "hunter2" not in response.text


def fallback_client(config: ServeConfig) -> tuple[TestClient, Any]:
    from tests.serve.test_fallback import Upstream

    upstream = Upstream(content="LLM answer")
    app = create_app(config, backend=ScriptedBackend(scripts.R1, model="~typesafe/jev-latest"),
                     fallback_transport=upstream.transport)  # fmt: skip
    return TestClient(app, base_url="http://localhost"), upstream


def uncompilable_request(context: Any, *tools: dict[str, Any]) -> dict[str, Any]:
    from tests.serve.test_app import UNCOMPILABLE

    return {"model": "jevtools", "tools": [*scenario_tools(), *tools, UNCOMPILABLE],
            "messages": scenario_messages(scripts.R1_REQUEST), "jevtools": {"context": context}}  # fmt: skip


@pytest.mark.parametrize("fallback", [True, False])
@pytest.mark.parametrize(
    ("context", "code"),
    [
        ({"include_system": True}, "jevtools_context_not_allowed"),
        ({"trusted_tools": ["get_weather"]}, "jevtools_bad_context"),
        ({"tz": "Not/AZone"}, "jevtools_bad_context"),
        ("oops", "jevtools_bad_context"),
    ],
)
def test_a_bad_context_is_a_400_even_when_a_tool_does_not_compile(context: Any, code: str, fallback: bool) -> None:
    """Repro: with another tool that does not compile, the request degraded (``bad_tool``) before the context
    override was checked: forwarded to ``fallback_llm`` (a 200), or a generic ``jevtools_bad_tool``."""
    from tests.serve.test_fallback import FALLBACK

    config = private_config(fallback_llm=FALLBACK) if fallback else private_config()
    c, upstream = fallback_client(config)
    response = c.post("/v1/chat/completions", json=uncompilable_request(context))
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == code
    assert upstream.requests == []


PAYSLIP = {"type": "function", "function": {"name": "get_payslip", "description": "Get the payslip", "x-jev": {
    "risk": "read"}, "parameters": {"type": "object", "properties": {
        "amount": {"type": "integer", "x-jev": {"default_from": "user.salary"}}}}}}  # fmt: skip


@pytest.mark.parametrize("fallback", [True, False])
def test_a_withheld_profile_read_is_a_400_even_when_a_tool_does_not_compile(fallback: bool) -> None:
    """Repro: ``get_payslip`` reading the withheld ``user.salary`` was a 400 alone, but with another tool that does
    not compile the request was forwarded (``get_payslip`` with it). The raw tools are scanned before degrading."""
    from tests.serve.test_fallback import FALLBACK

    config = private_config(fallback_llm=FALLBACK) if fallback else private_config()
    c, upstream = fallback_client(config)
    response = c.post("/v1/chat/completions", json=uncompilable_request(None, PAYSLIP))
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "jevtools_bad_tool" and "'salary'" in error["message"]
    assert "request_user_fields" in error["message"] and upstream.requests == []
    if fallback:  # the request's own `user` is what its tools read: forwarded as before
        own = c.post("/v1/chat/completions", json=uncompilable_request({"user": {"salary": 1}}, PAYSLIP))
        assert own.status_code == 200 and own.json()["choices"][0]["message"]["x_jev"]["reason"] == "bad_tool"
        assert len(upstream.requests) == 1
