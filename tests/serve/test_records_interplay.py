"""The proxy's records (DECISIONS "§7.2.4 the proxy stores every decision's trace before it answers", "§7.2.4 the
decision log") meet a check refusal's bottleneck and explain (DECISIONS "§9.1 / §14 a check refusal's bottleneck",
"§3.10 / §14 explain is a record"): a fallback call that uses a profile secret as an undeclared argument key is
refused (``C4.check.undeclared``), and neither the stored trace, ``jevtools explain --store`` of it, nor the decision
log names the secret. Scripted answers only."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from jevtools.cli import main as cli_main  # noqa: E402
from jevtools.redact import SECRET_MARKER  # noqa: E402
from jevtools.serve.app import create_app  # noqa: E402
from jevtools.trace_store import DirectoryTraceStore  # noqa: E402
from tests.serve.support import SCENARIO_CONTEXT, scenario_config  # noqa: E402
from tests.serve.test_fallback import FALLBACK, GET_WEATHER, NOTIFY, ChecksOnly  # noqa: E402

URL = "/v1/chat/completions"
API_KEY = "sk-live-Q8vR2mXp7LtZ-interplay"
PASSWORD = "hunter2pw"


class Proposing:
    """A fallback LLM that proposes ``notify`` with one extra argument whose key is ``key``."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        arguments = {"to": "anna.keller@acme.com", "amount": 5, self.key: 1}
        call = {"id": "c0", "type": "function", "function": {"name": "notify", "arguments": json.dumps(arguments)}}
        return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 1, "model": "m",
                                         "choices": [{"index": 0, "message": {"role": "assistant", "content": None,
                                                                              "tool_calls": [call]},
                                                      "finish_reason": "tool_calls"}]})  # fmt: skip


@pytest.mark.parametrize("secret", [API_KEY, PASSWORD], ids=["unguessable", "guessable"])
def test_a_secret_key_in_a_checked_fallback_call_reaches_no_record(tmp_path: Path, secret: str) -> None:
    ctx = dict(SCENARIO_CONTEXT, user={**SCENARIO_CONTEXT["user"], "stripe_api_key": API_KEY, "password": PASSWORD})
    config = scenario_config(context=ctx, fallback_llm={**FALLBACK, "tools": "all"}, dev=True,
                             serve={"traces": {"path": str(tmp_path / "traces"), "fsync": False}})  # fmt: skip
    lines: list[dict[str, Any]] = []
    app = create_app(config, backend=ChecksOnly(0.99), decision_log=lines.append, tokens={},
                     fallback_transport=Proposing(secret).transport)  # fmt: skip
    c = TestClient(app, base_url="http://localhost")
    response = c.post(URL, json={"model": "jevtools", "tools": [NOTIFY, GET_WEATHER], "messages": [
        {"role": "user", "content": "Notify Anna about the 5 francs"}]})  # fmt: skip
    assert response.status_code == 200
    message = response.json()["choices"][0]["message"]
    assert "tool_calls" not in message
    assert message["x_jev"]["checked_calls"] == [{"name": "notify", "outcome": "refuse", "rule": "C4.check.undeclared"}]
    [check] = lines[0]["fallback"]["checks"]
    assert check["stored"] is True and check["trace_id"]
    [stored] = DirectoryTraceStore(tmp_path / "traces").get(check["trace_id"])
    assert stored.outcome["bottleneck"] == SECRET_MARKER
    out, err = io.StringIO(), io.StringIO()
    assert cli_main(["explain", check["trace_id"], "--store", str(tmp_path / "traces")], out=out, err=err) == 0
    files = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "traces").rglob("*.json"))
    for where, text in {"log": json.dumps(lines, ensure_ascii=False), "stored": files, "explain": stored.explain(),
                        "cli": out.getvalue() + err.getvalue(), "x_jev": json.dumps(message)}.items():  # fmt: skip
        assert secret not in text, where
