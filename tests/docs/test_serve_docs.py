"""Claims about ``jevtools serve`` in SPEC §7.2.4, the README and SECURITY.md that the proxy's own behaviour can check:
which requests are never forwarded to ``fallback_llm``, which error codes the proxy answers with, and what the
security policy says about inbound authentication and the fallback. Scripted answers only."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from jevtools.backends.scripted import ScriptedBackend  # noqa: E402
from jevtools.serve.app import check_bind, create_app  # noqa: E402
from jevtools.serve.config import ServeConfig, ServeConfigError  # noqa: E402
from tests.scenario import scripts  # noqa: E402
from tests.scenario.fixtures import scenario_messages, scenario_tools  # noqa: E402
from tests.serve.support import SCENARIO_CONTEXT, scenario_config  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SERVE = ROOT / "src" / "jevtools" / "serve"
FALLBACK: dict[str, Any] = {"base_url": "https://llm.example/v1", "model": "gpt-fallback", "api_key": "sk-op-key"}


def text(name: str) -> str:
    return " ".join((ROOT / name).read_text(encoding="utf-8").split())


def spec_serve() -> str:
    """SPEC §7.2.4, whitespace-normalized."""
    return text("docs/SPEC.md").split("#### 7.2.4 ", 1)[1].split("#### 7.2.5 ", 1)[0]


def spec_degradation() -> str:
    """The §7.2.4 "Graceful degradation" bullet."""
    return spec_serve().split("- **Graceful degradation.**", 1)[1].split(" - **", 1)[0]


def spec_never_forwarded() -> str:
    """The rows of the §7.2.4 error mapping marked as never forwarded."""
    section = (ROOT / "docs" / "SPEC.md").read_text(encoding="utf-8").split("#### 7.2.4 ", 1)[1].split("#### 7.2.5 ")[0]
    return "\n".join(line for line in section.splitlines() if line.strip().endswith("| never |"))


def readme_fallback() -> str:
    """The README paragraph on ``jevtools.toml`` and its ``fallback_llm``."""
    return text("README.md").split("`jevtools.toml` configures", 1)[1].split("**R (ellmer).**", 1)[0]


def security() -> str:
    return text("SECURITY.md")


def security_section(title: str) -> str:
    return security().split(f"## {title}", 1)[1].split(" ## ", 1)[0]


# --------------------------------------------------------------------------------------------------------------------
# what is never forwarded to fallback_llm
# --------------------------------------------------------------------------------------------------------------------


def tool(name: str, **xjev: Any) -> dict[str, Any]:
    function: dict[str, Any] = {"name": name, "description": f"{name}.",
                                "parameters": {"type": "object", "properties": {"x": {"type": "string"}}}}  # fmt: skip
    if xjev:
        function["x-jev"] = xjev
    return {"type": "function", "function": function}


def body(**extra: Any) -> dict[str, Any]:
    return {"model": "jevtools", "tools": scenario_tools(), "messages": scenario_messages(scripts.R1_REQUEST), **extra}


WITHHELD = {**SCENARIO_CONTEXT, "user": {"name": "Sam Muster", "home_city": "Zurich"}, "shareable": ["name"]}
"""The operator shares only the user's name with Jev and lets no request tool bind ``home_city`` (§13's
``get_weather.city`` reads it with ``default_from``)."""

# (case, config fields, create_app keywords, base_url, request body, expected status, expected code, past the tools)
class FailingStore:
    """A trace store that cannot record anything."""

    def put(self, trace: Any) -> None:
        raise OSError("the trace store is down")


NEVER_FORWARDED: list[tuple[str, dict[str, Any], dict[str, Any], str, Any, int, str, bool]] = [
    ("host", {}, {}, "http://evil.example", body(), 400, "invalid_host", False),
    ("token", {}, {"tokens": {"alice": "alice-token-0123456789abcdef"}}, "http://localhost", body(), 401, "invalid_api_key", False),
    ("body-size", {"serve": {"limits": {"max_body_bytes": 64}}}, {}, "http://localhost", body(), 413,
     "request_too_large", False),
    ("messages", {"serve": {"limits": {"max_messages": 1}}}, {}, "http://localhost",
     body(messages=[{"role": "user", "content": "hi"}] * 2), 413, "too_many_messages", False),
    ("sources", {}, {}, "http://localhost", body(jevtools={"sources": {"contacts": "not rows"}}), 400,
     "jevtools_bad_sources", False),
    ("unregistered-source", {}, {}, "http://localhost", body(tools=[tool("lookup_thing", source="nope")]), 400,
     "jevtools_bad_tool", True),
    ("context-not-allowed", {}, {}, "http://localhost", body(jevtools={"context": {"include_system": True}}), 400,
     "jevtools_context_not_allowed", True),
    ("bad-context", {}, {}, "http://localhost", body(jevtools={"context": {"bogus": 1}}), 400, "jevtools_bad_context",
     True),
    ("withheld-profile-field", {"context": WITHHELD}, {}, "http://localhost", body(), 400, "jevtools_bad_tool", True),
    ("trace-store", {}, {"trace_store": FailingStore()}, "http://localhost", body(), 503, "trace_store_unavailable",
     True),
]


@pytest.mark.parametrize(("case", "fields", "kw", "base_url", "payload", "status", "code", "past_tools"),
                         NEVER_FORWARDED, ids=[case[0] for case in NEVER_FORWARDED])  # fmt: skip
def test_a_request_the_docs_say_is_never_forwarded_is_not_forwarded(
    case: str, fields: dict[str, Any], kw: dict[str, Any], base_url: str, payload: Any, status: int, code: str,
    past_tools: bool,
) -> None:
    """SPEC §7.2.4 and the README used to name an unregistered ``x-jev.source`` as the one request never forwarded
    to ``fallback_llm``; every case here is answered with its own error and the fallback is never called."""
    forwarded: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        forwarded.append(request)
        return httpx.Response(200, json={"choices": [{"index": 0, "message": {"role": "assistant", "content": "x"},
                                                      "finish_reason": "stop"}]})  # fmt: skip

    config = scenario_config(fallback_llm=FALLBACK, **fields)
    kw.setdefault("tokens", {})
    app = create_app(config, backend=ScriptedBackend(scripts.R1), fallback_transport=httpx.MockTransport(handle), **kw)
    with TestClient(app, base_url=base_url) as client:
        response = client.post("/v1/chat/completions", content=json.dumps(payload),
                               headers={"content-type": "application/json"})  # fmt: skip
    assert (response.status_code, response.json()["error"]["code"]) == (status, code), response.text
    assert forwarded == []
    assert f"`{code}`" in spec_never_forwarded(), f"SPEC §7.2.4's error mapping does not mark {code} as never forwarded"
    if past_tools:
        assert f"`{code}`" in spec_degradation(), f"SPEC §7.2.4 'Graceful degradation' does not exempt {code}"
        assert f"`{code}`" in readme_fallback(), f"README's fallback_llm paragraph does not say {code} is not forwarded"
    if case == "withheld-profile-field":
        assert "withh" in spec_degradation() and "withh" in readme_fallback()


def _serve_codes() -> set[str]:
    """Every ``error.code`` the proxy answers with: the literal codes of ``api_error`` and ``FallbackError`` in
    :mod:`jevtools.serve` and :func:`jevtools.adapters.openai.error_response`."""
    sources = [*SERVE.glob("*.py"), ROOT / "src" / "jevtools" / "adapters" / "openai.py"]
    found: set[str] = set()
    for path in sources:
        source = path.read_text(encoding="utf-8")
        found |= set(re.findall(r'api_error\(\s*\d+,\s*"[a-z_]+",\s*"([a-z_]+)"', source))
        found |= set(re.findall(r'FallbackError\(\s*\d+,\s*"([a-z_]+)"', source))
    return found


def test_spec_names_every_error_code_the_proxy_answers_with() -> None:
    """The §7.2.4 error mapping used to list only the Jev and bad-tool rows; the front door, the limits, the context
    checks and the fallback's own errors were documented nowhere normative."""
    codes = _serve_codes()
    assert {"invalid_host", "invalid_api_key", "server_busy", "jevtools_context_not_allowed"} <= codes
    missing = sorted(code for code in codes if f"`{code}`" not in spec_serve())
    assert missing == []


# --------------------------------------------------------------------------------------------------------------------
# SECURITY.md
# --------------------------------------------------------------------------------------------------------------------


def test_security_policy_does_not_say_serve_has_no_inbound_authentication() -> None:
    """``jevtools serve`` checks bearer tokens and the ``Host`` header and refuses a non-loopback bind without
    tokens; SECURITY.md's known limitations used to say it had no inbound authentication."""
    with pytest.raises(ServeConfigError, match="--insecure-no-auth"):
        check_bind("0.0.0.0", authenticated=False, insecure_no_auth=False, env_name="JEVTOOLS_SERVE_TOKENS")
    policy = security()
    assert "no inbound authentication" not in policy
    for claim in ("JEVTOOLS_SERVE_TOKENS", "--insecure-no-auth", "`invalid_host`", "`invalid_api_key`", "create_app"):
        assert claim in policy, claim


def test_security_policy_scopes_the_new_serve_boundaries() -> None:
    """Getting past the token or Host check, resuming another principal's card, and a write or critical call
    returned through the fallback with ``tools = "read"`` are vulnerabilities, and the policy says so."""
    in_scope = security_section("In scope")
    for claim in ("token", "`Host`", "another principal", 'tools = "read"'):
        assert claim in in_scope, claim


def test_security_policy_describes_the_fallback_as_read_tier_by_default() -> None:
    assert ServeConfig.from_dict({"fallback_llm": FALLBACK}).fallback_llm.tools == "read"  # type: ignore[union-attr]
    limitation = security_section("Known limitations").split("`fallback_llm`", 1)[1]
    assert "read-tier" in limitation and 'tools = "all"' in limitation
