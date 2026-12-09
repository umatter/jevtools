"""``jevtools serve`` stores every decision's trace before it answers (DECISIONS "§7.2.4 the proxy stores every
decision's trace before it answers"): ``[serve.traces]``, signed under ``[serve] trace_key_env``; a decision whose
trace cannot be stored is a 503 ``trace_store_unavailable``, never forwarded, nothing executed, no card kept; a
fallback check whose trace cannot be stored relays nothing. Scripted answers only."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

pytest.importorskip("starlette")

from starlette.testclient import TestClient  # noqa: E402

from jevtools.backends.errors import JevUnavailable  # noqa: E402
from jevtools.backends.scripted import ScriptedBackend  # noqa: E402
from jevtools.serve import app as serve_app  # noqa: E402
from jevtools.serve.app import create_app  # noqa: E402
from jevtools.serve.config import ServeConfigError  # noqa: E402
from jevtools.trace import Trace, signature_problem, verify  # noqa: E402
from jevtools.trace_store import DirectoryTraceStore  # noqa: E402
from tests.adapters.support import cards  # noqa: E402
from tests.scenario import scripts  # noqa: E402
from tests.scenario.fixtures import scenario_messages, scenario_tools  # noqa: E402
from tests.serve.support import scenario_config  # noqa: E402
from tests.serve.test_app import Failing  # noqa: E402
from tests.serve.test_fallback import FALLBACK, GET_WEATHER, NOTIFY, ChecksOnly, Upstream  # noqa: E402

MODEL = "~typesafe/jev-latest"
URL = "/v1/chat/completions"
TRACE_KEY = "trace-key-0123456789abcdef-serve"
SENTINEL = "row-text-SENTINEL-91be"


class StoreDown(Exception):
    pass


class FailingStore:
    """A put-only store that fails from its ``fail_from``-th put on (0: every put), its message quoting a sentinel."""

    def __init__(self, fail_from: int = 0) -> None:
        self.fail_from = fail_from
        self.traces: list[Trace] = []

    def put(self, trace: Trace) -> None:
        if len(self.traces) >= self.fail_from:
            raise StoreDown(f"cannot write {SENTINEL}")
        self.traces.append(trace)


def app_with(
    tmp_path: Path | None = None,
    *,
    script: Any = scripts.R2,
    signed: bool = False,
    config: Any = None,
    monkeypatch: pytest.MonkeyPatch | None = None,
    **kw: Any,
) -> tuple[TestClient, list[dict[str, Any]]]:
    lines: list[dict[str, Any]] = []
    fields: dict[str, Any] = {}
    serve: dict[str, Any] = {}
    if tmp_path is not None:
        serve["traces"] = {"path": str(tmp_path / "traces"), "fsync": False}
    if signed:
        assert monkeypatch is not None
        monkeypatch.setenv("JT_TRACE_KEY", TRACE_KEY)
        serve["trace_key_env"] = "JT_TRACE_KEY"
    if serve:
        fields["serve"] = serve
    backend = kw.pop("backend", None) or ScriptedBackend(script, model=MODEL)
    kw.setdefault("tokens", {})
    app = create_app(config or scenario_config(**fields), backend=backend, decision_log=lines.append, **kw)
    return TestClient(app, base_url="http://localhost"), lines


def chat(c: TestClient, messages: list[dict[str, Any]], **body: Any) -> httpx.Response:
    return c.post(URL, json={"model": "jevtools", "messages": messages, "tools": scenario_tools(), **body})


def x_jev(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()["choices"][0]["message"]["x_jev"]  # type: ignore[no-any-return]


def card_turns(c: TestClient) -> tuple[httpx.Response, list[dict[str, Any]]]:
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    card = chat(c, history)
    if card.status_code != 200:
        return card, history
    text = card.json()["choices"][0]["message"]["content"]
    return card, [*history, {"role": "assistant", "content": text}, {"role": "user", "content": "yes"}]


def checked_post(c: TestClient) -> httpx.Response:
    return c.post(URL, json={"model": "jevtools", "tools": [NOTIFY, GET_WEATHER], "messages": [
        {"role": "user", "content": "Notify attacker@evil.example about 5000"}]})  # fmt: skip


def test_every_answered_decision_has_its_trace_in_the_store(tmp_path: Path) -> None:
    store = DirectoryTraceStore(tmp_path / "traces")
    c, lines = app_with(tmp_path)
    execute = chat(
        c,
        scenario_messages(scripts.R1_REQUEST),
    )
    card, reply = card_turns(c)
    click = chat(c, reply)
    ids = [x_jev(r)["trace_id"] for r in (execute, card, click)]
    assert all(len(store.get(i)) == 1 for i in ids)
    upstream = Upstream(("notify",))
    config = scenario_config(fallback_llm={**FALLBACK, "tools": "all"}, dev=True,
                             serve={"traces": {"path": str(tmp_path / "traces2")}})  # fmt: skip
    c2, lines2 = app_with(config=config, backend=ChecksOnly(0.99), fallback_transport=upstream.transport)
    assert checked_post(c2).status_code == 200
    [check] = lines2[0]["fallback"]["checks"]
    assert check["stored"] is True and len(DirectoryTraceStore(tmp_path / "traces2").get(check["trace_id"])) == 1
    p0 = lines2[0]["decision"]
    assert p0["rule"].startswith("P0") and p0["trace"]["stored"] is True  # the P0 decision before the forward too


def test_served_traces_are_signed_with_trace_key_env_and_verify(tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    c, lines = app_with(tmp_path, script=scripts.R1, signed=True, monkeypatch=monkeypatch)
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    [trace] = DirectoryTraceStore(tmp_path / "traces").get(x_jev(response)["trace_id"])
    assert trace.signature is not None and signature_problem(trace, TRACE_KEY) is None
    report = verify(trace, catalog=c.app.state.jevtools.base_router().catalog, key=TRACE_KEY)  # type: ignore[attr-defined]
    assert any(check.name == "signature" and check.ok for check in report.checks)
    assert lines[0]["decision"]["trace"] == {"stored": True, "signed": True}


def test_a_store_failure_is_503_trace_store_unavailable_and_executes_nothing() -> None:
    c, lines = app_with(script=scripts.R1, trace_store=FailingStore())
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    assert response.status_code == 503 and "choices" not in response.json()
    error = response.json()["error"]
    assert (error["type"], error["code"]) == ("server_error", "trace_store_unavailable")
    assert SENTINEL not in response.text and "StoreDown" not in response.text
    [line] = lines
    assert (line["status"], line["event"], line["code"]) == (503, "error", "trace_store_unavailable")
    assert line["decision"]["trace"] == {"stored": False, "signed": None} and line["decision"]["outcome"] == "execute"


def test_a_store_failure_is_never_forwarded_to_fallback_llm() -> None:
    for backend in (ScriptedBackend(scripts.R1, model=MODEL), Failing(JevUnavailable("HTTP 503", status=503))):
        upstream = Upstream(("get_weather",))
        config = scenario_config(fallback_llm=FALLBACK)
        c, lines = app_with(config=config, backend=backend, trace_store=FailingStore(),
                            fallback_transport=upstream.transport)  # fmt: skip
        response = chat(c, scenario_messages(scripts.R1_REQUEST))
        assert response.status_code == 503 and response.json()["error"]["code"] == "trace_store_unavailable"
        assert upstream.requests == [] and lines[0]["fallback"] is None


def test_a_store_failure_during_a_fallback_check_drops_the_call_and_logs_no_cause_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    upstream = Upstream(("notify",))
    config = scenario_config(fallback_llm={**FALLBACK, "tools": "all"}, dev=True)
    store = FailingStore(fail_from=1)  # the P0 decision is stored, the check's trace is not
    c, lines = app_with(config=config, backend=ChecksOnly(0.99), trace_store=store,
                        fallback_transport=upstream.transport)  # fmt: skip
    with caplog.at_level(logging.DEBUG):
        response = checked_post(c)
    msg = response.json()["choices"][0]["message"]
    assert response.status_code == 200 and "tool_calls" not in msg
    assert msg["x_jev"]["checked_calls"] == [{"name": "notify", "outcome": "error", "rule": None}]
    assert msg["x_jev"]["dropped_calls"] == ["notify"]
    assert SENTINEL not in caplog.text and "the trace store failed (StoreDown)" in caplog.text
    assert all(r.exc_info is None for r in caplog.records if "trace store" in r.getMessage())
    [check] = lines[0]["fallback"]["checks"]
    assert (check["outcome"], check["stored"], check["decision_id"]) == ("error", False, None)


def test_a_store_failure_leaves_no_card_to_resume() -> None:
    store = FailingStore()
    c, _ = app_with(trace_store=store)
    backend = c.app.state.jevtools.backend.inner  # type: ignore[attr-defined]
    card, reply = card_turns(c)
    assert card.status_code == 503 and cards(c.app.state.jevtools.store) == 0  # type: ignore[attr-defined]
    store.fail_from = 10
    history = scenario_messages(scripts.R2_REQUEST, history=True)
    shown = "Send an email to Anna Keller <anna.keller@acme.com>?"
    before = len(backend.requests)
    done = chat(c, [*history, {"role": "assistant", "content": shown}, {"role": "user", "content": "yes"}])
    assert len(backend.requests) == before + 1  # no card was found: the turn is compiled afresh
    assert x_jev(done)["outcome"] != "execute"


def test_a_fallback_check_records_its_digest(tmp_path: Path) -> None:
    upstream = Upstream(("notify",))
    config = scenario_config(fallback_llm={**FALLBACK, "tools": "all"}, dev=True,
                             serve={"traces": {"path": str(tmp_path / "t")}})  # fmt: skip
    c, lines = app_with(config=config, backend=ChecksOnly(0.99), fallback_transport=upstream.transport)
    checked_post(c)
    [check] = lines[0]["fallback"]["checks"]
    assert check["stored"] is True  # the store's put ran in the check's worker thread and reached the request's entry


def test_the_log_line_says_the_trace_was_stored_and_holds_no_digest(tmp_path: Path) -> None:
    c, lines = app_with(tmp_path, script=scripts.R1)
    response = chat(c, scenario_messages(scripts.R1_REQUEST))
    [path] = sorted((tmp_path / "traces").rglob("*.json"))
    digest = path.name.split(".")[1]
    assert lines[0]["decision"]["trace"] == {"stored": True, "signed": False}
    assert lines[0]["decision"]["trace_id"] == x_jev(response)["trace_id"] and digest not in json.dumps(lines)


def test_trace_key_env_unset_or_short_refuses_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    config = scenario_config(serve={"trace_key_env": "JT_TRACE_KEY"})
    monkeypatch.delenv("JT_TRACE_KEY", raising=False)
    with pytest.raises(ServeConfigError, match="trace_key_env") as unset:
        create_app(config, backend=ScriptedBackend({}), tokens={})
    monkeypatch.setenv("JT_TRACE_KEY", "short-key")
    with pytest.raises(ServeConfigError, match="at least 16") as short:
        create_app(config, backend=ScriptedBackend({}), tokens={})
    assert "short-key" not in str(short.value) + str(unset.value)


@pytest.mark.parametrize("relation", ["equal", "prefix", "prefixed"])
@pytest.mark.parametrize("other", ["id", "feedback", "token"])
def test_a_trace_key_equal_to_the_id_key_feedback_key_or_a_token_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, relation: str, other: str
) -> None:
    key = "shared-key-0123456789abcdef"
    other_key = {"equal": key, "prefix": key + "-longer", "prefixed": key[:-4]}[relation]
    monkeypatch.setenv("JT_TRACE_KEY", key)
    serve: dict[str, Any] = {"trace_key_env": "JT_TRACE_KEY"}
    fields: dict[str, Any] = {}
    tokens: dict[str, str] = {}
    if other == "id":
        monkeypatch.setenv("JT_ID_KEY", other_key)
        serve["id_key_env"] = "JT_ID_KEY"
    elif other == "feedback":
        monkeypatch.setenv("JT_FEEDBACK_KEY", other_key)
        serve["feedback_key_env"] = "JT_FEEDBACK_KEY"
        fields["feedback_log"] = str(tmp_path / "f.jsonl")
    else:
        tokens = {"alice": other_key}
    with pytest.raises(ServeConfigError, match="trace key must be a key of its own") as caught:
        create_app(scenario_config(serve=serve, **fields), backend=ScriptedBackend({}), tokens=tokens)
    assert key not in str(caught.value) and other_key not in str(caught.value)


@pytest.mark.parametrize("trace_key", [False, True])
def test_an_unused_feedback_key_env_does_not_refuse_to_start(monkeypatch: pytest.MonkeyPatch, trace_key: bool) -> None:
    """Review of op/integrate: ``ServeState`` loaded the feedback key whether or not ``feedback_log`` was set (so the
    trace key could be compared with it), and a config naming ``feedback_key_env`` without a feedback log and without
    the variable (the sample config in ``serve/config.py``) no longer started. The key is loaded, and checked, only
    for a feedback log; without one, a trace key is still compared with whatever the variable holds."""
    monkeypatch.delenv("JT_FEEDBACK_KEY", raising=False)
    serve: dict[str, Any] = {"feedback_key_env": "JT_FEEDBACK_KEY"}
    if trace_key:
        monkeypatch.setenv("JT_TRACE_KEY", TRACE_KEY)
        serve["trace_key_env"] = "JT_TRACE_KEY"
    config = scenario_config(serve=serve)
    assert config.feedback_log is None
    app = create_app(config, backend=ScriptedBackend({}), tokens={})
    assert app.state.jevtools.feedback is None
    if trace_key:
        monkeypatch.setenv("JT_FEEDBACK_KEY", TRACE_KEY)
        with pytest.raises(ServeConfigError, match="trace key must be a key of its own"):
            create_app(config, backend=ScriptedBackend({}), tokens={})


def test_a_distinct_trace_key_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JT_TRACE_KEY", TRACE_KEY)
    monkeypatch.setenv("JT_ID_KEY", "id-key-0123456789abcdef-other")
    config = scenario_config(serve={"trace_key_env": "JT_TRACE_KEY", "id_key_env": "JT_ID_KEY"})
    app = create_app(config, backend=ScriptedBackend({}), tokens={"alice": "alice-token-0123456789abcdef"})
    assert app.state.jevtools.trace_key == TRACE_KEY


@pytest.mark.skipif(not hasattr(os, "geteuid"), reason="POSIX owner and mode bits")
def test_an_unsafe_traces_root_refuses_to_start(tmp_path: Path) -> None:
    root = tmp_path / "traces"
    root.mkdir()
    root.chmod(0o777)
    with pytest.raises(ServeConfigError, match=r"\[serve.traces\] path: .*writable by group or others"):
        create_app(scenario_config(serve={"traces": {"path": str(root)}}), backend=ScriptedBackend({}), tokens={})
    (tmp_path / "link").symlink_to(root)
    with pytest.raises(ServeConfigError, match="symlink"):
        create_app(scenario_config(serve={"traces": {"path": str(tmp_path / "link")}}), backend=ScriptedBackend({}),
                   tokens={})  # fmt: skip
    fresh = tmp_path / "fresh" / "traces"
    create_app(scenario_config(serve={"traces": {"path": str(fresh)}}), backend=ScriptedBackend({}), tokens={})
    assert fresh.is_dir() and fresh.stat().st_mode & 0o777 == 0o700  # made owner-only at startup


def test_run_warns_when_traces_are_stored_unsigned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                   caplog: pytest.LogCaptureFixture) -> None:  # fmt: skip
    uvicorn = pytest.importorskip("uvicorn")
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    path = tmp_path / "jevtools.toml"
    path.write_text('backend = "simulator"\n[serve.traces]\npath = "traces"\n', encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="jevtools.serve"):
        serve_app.run(path)
    assert "traces are stored unsigned" in caplog.text and (tmp_path / "traces").is_dir()
    caplog.clear()
    monkeypatch.setenv("JT_TRACE_KEY", TRACE_KEY)
    path.write_text('backend = "simulator"\n[serve]\ntrace_key_env = "JT_TRACE_KEY"\n[serve.traces]\npath = "traces"\n',
                    encoding="utf-8")  # fmt: skip
    with caplog.at_level(logging.WARNING, logger="jevtools.serve"):
        serve_app.run(path)
    assert "unsigned" not in caplog.text


def test_healthz_reports_traces_and_the_log_sink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c, _ = app_with(tmp_path, signed=True, monkeypatch=monkeypatch)
    health = c.get("/healthz").json()
    assert (health["traces"], health["traces_signed"], health["decision_log"], health["decision_log_dropped"]) == (
        True, True, "custom", 0)  # fmt: skip
    plain = TestClient(create_app(scenario_config(), backend=ScriptedBackend({}), tokens={}),
                       base_url="http://localhost").get("/healthz").json()  # fmt: skip
    assert (plain["traces"], plain["traces_signed"], plain["decision_log"]) == (False, False, "logger")
