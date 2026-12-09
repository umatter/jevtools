"""The ``jevtools`` command line (spec §7.5 lint, §3.9 explain/verify, §8.7 probe, §7.2.4 serve).

Traces are produced offline by scripted backends: nothing here is evidence about Jev's accuracy."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from jevtools.cli import jaccard, lint, main
from jevtools.decision import Decision
from jevtools.errors import CatalogError
from tests.adapters.support import SEARCH_TOOL, WEATHER_REQUEST, WEATHER_TOOL, weather_router
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_messages, scenario_router
from tests.support import FIXTURES

CATALOG = FIXTURES / "scenario_catalog.json"
SOURCES = FIXTURES / "cli" / "sources.toml"


def run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def _line(output: str, name: str) -> str:
    return next(line for line in output.splitlines() if line.split()[:2] in ([name], ["TOOL", name])
                or line.strip().startswith(name + " "))  # fmt: skip


def _write(path: Path, doc: Any) -> str:
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return str(path)


# --------------------------------------------------------------------------------------------------------------------
# lint
# --------------------------------------------------------------------------------------------------------------------


def test_lint_scenario_catalog_with_sources() -> None:
    code, out, _ = run("lint", str(CATALOG), "--sources", str(SOURCES))
    assert code == 0
    assert "tier=external (verb 'send')" in _line(out, "TOOL send_email")
    assert "tier=external (verb 'create' + invitee rule)" in _line(out, "TOOL create_event")
    assert "tier=critical (x-jev.risk)" in _line(out, "TOOL transfer_funds")
    to = _line(out, "send_email.to")
    assert "ref(contacts.email) | pattern(email)" in to and to.split()[-2:] == ["identity", "OK"]
    body = _line(out, "send_email.body")
    assert "text/content (email.body pack" in body and "WEAK  no Filler: uncovered bodies → clarify(open)" in body
    assert "ref(accounts.id)" in _line(out, "transfer_funds.from_account")
    assert _line(out, "transfer_funds.from_account").endswith("OK  channels=user,registry,author")
    assert "ref(files) bm25 k=40, hierarchy=dirname" in _line(out, "read_file.path")
    assert "text/cosmetic" in _line(out, "search_web.query")
    assert "DESCRIPTIONS" in out and "(warn ≥ 0.5)" in out
    assert out.strip().endswith("0 error(s), 0 warning(s), 1 weak")


def test_lint_without_sources_marks_generic_spans_weak_and_filler_covers_bodies() -> None:
    code, out, _ = run("lint", str(CATALOG), "--filler")
    assert code == 1  # transfer_funds' accounts fall back to generic spans (below)
    assert "WEAK  row 18: generic string" in _line(out, "read_file.path")
    assert "WEAK" not in _line(out, "send_email.body")
    assert out.strip().endswith("2 error(s), 0 warning(s), 1 weak")


def test_lint_strict_fails_on_weak_slots(tmp_path: Path) -> None:
    tools = [_tool("get_widget", "Get a widget.", {"widget": {"type": "string", "description": "The widget"}})]
    path = _write(tmp_path / "tools.json", tools)
    assert run("lint", path)[0] == 0
    assert run("lint", path, "--strict")[0] == 1  # weak slots fail --strict


def test_lint_summary_counts_a_weak_slot_behind_a_warning(tmp_path: Path) -> None:
    """A line shows its worst status, but the summary counts every finding: a WARN does not hide a WEAK."""
    tools = [_tool("get_widget", "Get a widget.", {"widget": {"type": "string"}})]
    code, out, _ = run("lint", _write(tmp_path / "tools.json", tools))
    line = _line(out, "get_widget.widget")
    assert "WARN" in line and "row 18: generic string" in line and "no description" in line
    assert out.strip().endswith("0 error(s), 1 warning(s), 1 weak") and code == 0


def test_lint_identity_slot_of_a_writing_tool_from_a_generic_span_is_an_error(tmp_path: Path) -> None:
    """An identity slot of a write/external/critical tool whose only candidates are generic spans of the request is
    an ERROR (exit 1 without --strict); declaring a source, a kind or extractors, or lower stakes, clears it."""
    code, out, _ = run("lint", str(CATALOG))
    assert code == 1
    account = _line(out, "transfer_funds.from_account")
    assert "ERROR" in account and "identity slot of a critical tool" in account
    assert "ERROR" in _line(out, "transfer_funds.to_account")
    assert "ERROR" not in _line(out, "read_file.path")  # a read tool's generic span stays WEAK
    tools = [
        _tool("update_widget", "Update a widget.", {"target": {"type": "string", "description": "The target"}}),
        _tool("rename_widget", "Rename a widget.", {
            "alias": {"type": "string", "description": "The alias", "x-jev": {"stakes": "cosmetic"}},
            "code": {"type": "string", "description": "The code", "x-jev": {"extract": ["quote"]}},
            "slug": {"type": "string", "description": "The slug", "x-jev": {"kind": "span"}},
            "widget": {"type": "string", "description": "The widget", "x-jev": {"source": "widgets"}}}),
        _tool("get_widget", "Get a widget.", {"target": {"type": "string", "description": "The target"}}),
    ]  # fmt: skip
    sources = _write(tmp_path / "sources.json", [{"name": "widgets", "provides": ["widget"]}])
    code, out, _ = run("lint", _write(tmp_path / "tools.json", tools), "--sources", sources)
    assert code == 1
    target = _line(out, "update_widget.target")
    assert "ERROR" in target and "identity slot of a write tool" in target
    for name in ("alias", "code", "slug", "widget"):
        assert "ERROR" not in _line(out, f"rename_widget.{name}"), name
    assert "WEAK" in _line(out, "rename_widget.alias") and "WEAK" in _line(out, "get_widget.target")
    assert out.strip().endswith("1 error(s), 0 warning(s), 3 weak")


def _tool(name: str, description: str, properties: dict[str, Any], **extra: Any) -> dict[str, Any]:
    function = {"name": name, "description": description,
                "parameters": {"type": "object", "properties": properties}, **extra}  # fmt: skip
    return {"type": "function", "function": function}


def test_lint_applies_the_runtime_source_defaults(tmp_path: Path) -> None:
    """``type = "files"`` (the proxy spelling) without ``provides`` lints like the built FileIndex: path and file."""
    sources = tmp_path / "sources.toml"
    sources.write_text('[[sources]]\nname = "contacts"\ntype = "registry"\nprovides = ["email"]\n\n'
                       '[[sources]]\nname = "accounts"\ntype = "registry"\nprovides = ["account_id"]\n\n'
                       '[[sources]]\nname = "files"\ntype = "files"\n', encoding="utf-8")  # fmt: skip
    code, out, _ = run("lint", str(CATALOG), "--sources", str(sources))
    assert code == 0
    assert "ref(files) bm25 k=40, hierarchy=dirname" in _line(out, "read_file.path")
    assert "ref(contacts)" in _line(out, "send_email.to")


def test_lint_checks(tmp_path: Path) -> None:
    tools = [
        _tool("frobnicate", "Frobnicates the widget.", {"widget": {"type": "string", "description": "The widget"}}),
        _tool("fetch_page", "Fetch a web page by its address.",
              {"page": {"type": "string", "x-jev": {"source": "pages", "k": 200}, "description": "The page"}}),
        _tool("get_page", "Fetch a web page by its address quickly.",
              {"page": {"type": "string", "x-jev": {"kind": "ref"}}}),
        _tool("send_note", "Send a note.", {"note": {"type": "string", "x-jev": {"bogus": 1}}},
              **{"x-jev": {"frobnicate": True}}),
    ]  # fmt: skip
    code, out, _ = run("lint", _write(tmp_path / "tools.json", tools), "--sources",
                       _write(tmp_path / "sources.json", [{"name": "contacts", "provides": ["email"]}]))  # fmt: skip
    assert code == 1
    frob = _line(out, "TOOL frobnicate")
    assert "WARN" in frob and "declare x-jev.risk" in frob and "imperative 'frobnicate'" in frob
    fetch = _line(out, "fetch_page.page")
    assert "ERROR" in fetch and "source 'pages' is not registered" in fetch and "k=200 > 120" in fetch
    assert "ref slot without a source" in _line(out, "get_page.page")
    assert "WARN  no description" in _line(out, "get_page.page") or "no description" in _line(out, "get_page.page")
    assert "unknown x-jev key(s) 'frobnicate'" in out and "unknown x-jev key(s) 'bogus'" in out
    assert "TOOL send_note" in out and "does not compile" in out
    overlap = next(line for line in out.splitlines() if line.startswith("DESCRIPTIONS"))
    assert "'fetch_page' vs 'get_page'" in overlap and "WARN" in overlap


def test_lint_reads_mcp_tools_list_and_a_sidecar(tmp_path: Path) -> None:
    listing = json.loads((Path(__file__).parents[1] / "adapters" / "fixtures" / "mcp_tools_list.json").read_text())
    sidecar = _write(tmp_path / "jevtools.json", {"comment_issue": {"risk": "external", "intent": "comment on it"}})
    code, out, _ = run("lint", _write(tmp_path / "list.json", listing), "--sidecar", sidecar)
    assert "tier=read (annotation readOnlyHint)" in _line(out, "TOOL list_issues")
    assert "tier=critical (annotation destructiveHint)" in _line(out, "TOOL close_issue")
    assert "tier=external (x-jev.risk)" in _line(out, "TOOL comment_issue")
    # `repo` is a generic span: an ERROR in the critical and external tools, WEAK in the read tool
    assert code == 1 and "ERROR" in _line(out, "comment_issue.repo") and "WEAK" in _line(out, "list_issues.repo")


def test_library_lint_returns_structured_findings() -> None:
    """``jt.lint`` is the CLI's check as a library call: per-line findings, every status counted."""
    import jevtools as jt

    report = jt.lint(json.loads(CATALOG.read_text(encoding="utf-8")))
    assert isinstance(report, jt.LintReport) and not report.ok
    assert report.counts == {"OK": report.counts["OK"], "WEAK": 2, "WARN": 0, "ERROR": 2}
    errors = [f for f in report.findings if f.status == "ERROR"]
    assert [f.name for f in errors] == ["transfer_funds.from_account", "transfer_funds.to_account"]
    assert all(f.tool == "transfer_funds" and "x-jev" in f.message for f in errors)
    assert report.lines[0].name == "TOOL get_weather" and report.lines[0].findings == ()
    assert run("lint", str(CATALOG))[1].splitlines()[:-1] == report.render()


def test_library_lint_with_a_context_checks_its_sources() -> None:
    """With a Context the slots compile against its sources (as the Router compiles them), and a ref slot naming a
    source the context does not register is an ERROR."""
    import jevtools as jt

    tools = json.loads(CATALOG.read_text(encoding="utf-8"))
    accounts = jt.Registry("accounts", [{"id": "CH-1", "name": "Savings"}], key="id", provides=["account"])
    contacts = jt.Registry("contacts", [{"email": "a@example.com"}], key="email", provides=["email"])
    files = jt.FileIndex("files", ["docs/a.md"])
    report = jt.lint(tools, context=jt.Context(sources=[accounts, contacts, files]))
    assert report.ok, report.render()
    account = next(line for line in report.lines if line.name == "transfer_funds.from_account")
    assert account.what.startswith("ref(accounts.id)") and account.status == "OK"
    assert next(line for line in report.lines if line.name == "read_file.path").what.startswith("ref(files) bm25")
    catalog = jt.Catalog.from_openai(
        [_tool("pay_bill", "Pay a bill.", {"bill": {"type": "string", "description": "The bill",
                                                  "x-jev": {"source": "bills"}}})], sources=[accounts])  # fmt: skip
    assert jt.lint(catalog).ok  # no context: the sources are not checked
    missing = jt.lint(catalog, context=jt.Context(sources=[accounts]))
    errors = [f for f in missing.findings if f.status == "ERROR"]
    assert [f.name for f in errors] == ["pay_bill.bill"] and "source 'bills' is not registered" in errors[0].message


def test_library_lint_with_a_context_checks_the_contexts_own_keys() -> None:
    """The Router looks ref sources up in ``context.sources`` only, so lint does too: a source the Catalog was
    compiled with, or registered under another key than its name, does not count as registered."""
    import jevtools as jt
    from jevtools.backends.simulator import LexicalSimulator

    bills = jt.Registry("bills", [{"id": "B-1", "name": "Electricity"}], key="id", provides=["bill"])
    accounts = jt.Registry("accounts", [{"id": "CH-1", "name": "Savings"}], key="id", provides=["account"])
    pay = [_tool("pay_bill", "Pay a bill.", {"bill": {"type": "string", "description": "The bill",
                                                      "x-jev": {"source": "bills"}}})]  # fmt: skip
    pay[0]["function"]["parameters"]["required"] = ["bill"]
    catalog = jt.Catalog.from_openai(pay, sources=[bills])
    context = jt.Context(sources=[accounts])
    request = "Pay the Electricity bill B-1"
    with pytest.raises(CatalogError, match="'bills' is not registered"):  # the Router refuses it as lint reports it
        jt.Router(catalog, backend=LexicalSimulator(), context=context).decide(request)
    both = jt.Context(sources=[bills, accounts])
    assert jt.Router(catalog, backend=LexicalSimulator(), context=both).decide(request).outcome == "confirm"
    report = jt.lint(catalog, context=context)
    assert not report.ok and report.counts["ERROR"] == 1, report.render()
    assert "source 'bills' is not registered" in next(f for f in report.findings if f.status == "ERROR").message
    assert jt.lint(catalog, context=both).ok
    renamed = jt.Context(sources={"invoices": bills})
    assert "bills" not in renamed.sources
    assert not jt.lint(pay, context=renamed).ok
    assert not jt.lint(jt.Catalog.from_openai(pay, sources=[bills]), context=renamed).ok


def test_lint_empty_extract_on_an_identity_slot_is_still_a_generic_span(tmp_path: Path) -> None:
    """``x-jev.extract: []`` declares nothing: the runtime still offers the generic extractors, so the identity slot
    of a critical tool is an ERROR as without it."""
    from jevtools.kinds.span import extractors_of

    slot = {"type": "string", "description": "Destination account", "x-jev": {"extract": []}}
    tools = [_tool("transfer_funds", "Transfer funds.", {"to_account": slot})]
    import jevtools as jt

    spec = jt.Catalog.from_openai(tools).get("transfer_funds").slots[0]
    assert set(extractors_of(spec)) <= {"clause", "quote", "noun_phrase", "proper_noun", "code"}
    code, out, _ = run("lint", _write(tmp_path / "tools.json", tools))
    assert code == 1 and "ERROR" in _line(out, "transfer_funds.to_account")
    assert out.strip().endswith("1 error(s), 0 warning(s), 0 weak")
    assert not jt.lint(tools).ok


def test_lint_function_and_jaccard() -> None:
    lines, counts = lint([WEATHER_TOOL, SEARCH_TOOL])
    assert counts["ERROR"] == 0 and any(line.startswith("TOOL get_weather") for line in lines)
    assert jaccard("Get the weather for a city.", "Get the weather for a town.") == pytest.approx(0.5)
    assert jaccard("", "") == 0.0


# --------------------------------------------------------------------------------------------------------------------
# explain / verify
# --------------------------------------------------------------------------------------------------------------------


def _trace_file(tmp_path: Path, decision: Decision, name: str = "trace.json") -> str:
    return _write(tmp_path / name, decision.trace.to_doc())


def test_explain_a_confirm(tmp_path: Path) -> None:
    router, _ = scenario_router(scripts.R2)
    decision = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    code, out, _ = run("explain", _trace_file(tmp_path, decision))
    assert code == 0
    assert f"Decision {decision.decision_id}" in out
    assert "Outcome: confirm  —  rule P9.external.confirm_band" in out
    assert "Tool: send_email  p=0.96" in out
    assert "to = Anna Keller <anna.keller@acme.com>  p=0.86  channel=registry" in out
    assert "alternatives: Anna Rossi <anna.rossi@gmail.com> 0.07" in out
    assert "Composition: tier external uses PI" in out
    assert "thresholds (external): execute ≥ 0.8, confirm ≥ 0.5, hysteresis 0.03" in out
    assert "Rounds: 1 (1 Jev call(s)" in out


def test_explain_accepts_a_wrapped_trace_and_click_resumes(tmp_path: Path) -> None:
    router, _ = scenario_router(scripts.R2)
    decision = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    done = router.resume(decision.pending_id or "", selection="ok")
    code, out, _ = run("explain", _write(tmp_path / "d.json", {"decision": done.to_doc(),
                                                                "trace": done.trace.to_doc()}))  # fmt: skip
    assert code == 0 and "Rounds: 0 (no Jev call)" in out and f"resumed from {decision.pending_id}" in out
    assert "idempotency key idem_" in out


def test_verify_with_catalog_and_context(tmp_path: Path) -> None:
    router, _ = weather_router()
    decision = router.decide(WEATHER_REQUEST)
    trace = _trace_file(tmp_path, decision)
    catalog = _write(tmp_path / "tools.json", [WEATHER_TOOL, SEARCH_TOOL])
    context = _write(tmp_path / "ctx.json", {"messages": [{"role": "user", "content": WEATHER_REQUEST}],
                                            "now": router.context.current_time().isoformat(), "locale": "en-CH",
                                            "tz": router.context.timezone_name,
                                            "user": router.context.user})  # fmt: skip
    code, out, _ = run("verify", trace, "--catalog", catalog, "--context", context)
    assert code == 0, out
    assert out.strip().endswith(f"VERIFIED {decision.trace_id}")
    assert "OK    redecode" in out and "OK    ballot_rebuild" in out and "OK    policy" in out
    code, out, _ = run("verify", trace)  # no catalog: re-decoding is skipped, and an execute's tier unverifiable
    assert code == 1 and "SKIP  redecode" in out and "FAIL  policy" in out and "needs the catalog" in out
    # a `now` with only a fixed UTC offset loads (zone "UTC+02:00"); it is another context, so the rebuild fails
    offset = _write(tmp_path / "offset.json", {"now": "2026-09-24T14:05:00+02:00"})
    code, out, err = run("verify", trace, "--catalog", catalog, "--context", offset)
    assert code == 1 and not err and "FAIL  ballot_rebuild" in out


def test_verify_recomputes_a_calibrated_c_with_the_calibrators(tmp_path: Path) -> None:
    """Fourth review: a calibrated ``C`` is recomputed only with the calibrators (``--calibrators``); without them an
    execute whose composition names one fails ``composition``."""
    from jevtools.confidence import IsotonicCalibrator
    from jevtools.eval.tuning import save_calibrators

    calibrators = {"read": IsotonicCalibrator("cal-read").fit([0.0, 1.0], [0.0, 0.99])}
    router, _ = weather_router(calibrators=calibrators)
    decision = router.decide(WEATHER_REQUEST)
    assert decision.trace.composition is not None and decision.trace.composition["calibrator"] == "cal-read"
    trace = _trace_file(tmp_path, decision)
    catalog = _write(tmp_path / "tools.json", [WEATHER_TOOL, SEARCH_TOOL])
    save_calibrators(calibrators, tmp_path / "cal.json")
    code, out, _ = run("verify", trace, "--catalog", catalog, "--calibrators", str(tmp_path / "cal.json"))
    assert code == 0 and "OK    composition" in out, out
    code, out, _ = run("verify", trace, "--catalog", catalog)
    assert code == 1 and "FAIL  composition" in out and "pass calibrators" in out, out


def test_verify_ties_a_click_to_its_card(tmp_path: Path) -> None:
    router, _ = scenario_router(scripts.R2)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    done = router.resume(card.pending_id or "", selection="ok")
    trace = _trace_file(tmp_path, done)
    code, out, _ = run("verify", trace)  # a click has no rounds: unverifiable without its card, and said so
    assert f"SKIP  redecode        a click on {card.pending_id}" in out
    assert code == 1 and "FAIL  policy" in out  # and without the catalog an execute's tier is unverifiable
    shown = _trace_file(tmp_path, card, "card.json")
    code, out, _ = run("verify", trace, "--card", shown)  # the card's rounds are not re-decoded without a catalog
    assert "SKIP  redecode        needs a catalog to re-decode the card's rounds" in out, out
    # the card's body is late-bound from a contact row (these sources carry no rows, and there is no context): its
    # text is not compared, so the card vouches for nothing and the click is unverified (said so), not passed; the
    # click re-decodes with the card's context in tests/unit/test_trace_verify.py
    code, out, _ = run("verify", trace, "--card", shown, "--catalog", str(CATALOG), "--sources", str(SOURCES))
    assert code == 0 and "SKIP  redecode        the card's trace is not fully re-decoded (body: a late-bound" in out
    assert "FAIL" not in out, out
    code, out, _ = run("verify", trace, "--card", trace)  # not the card it resumed
    assert code == 1 and "FAIL  redecode" in out


def test_verify_detects_a_tampered_trace(tmp_path: Path) -> None:
    router, _ = weather_router()
    doc = router.decide(WEATHER_REQUEST).trace.to_doc()
    doc["rounds"][0]["calls"][0]["response"]["answers"]["get_weather.city"]["choice"] = "NOT_STATED"
    code, out, _ = run("verify", _write(tmp_path / "t.json", doc), "--catalog",
                       _write(tmp_path / "tools.json", [WEATHER_TOOL, SEARCH_TOOL]))  # fmt: skip
    assert code == 1 and "FAIL  hashes" in out and "FAILED" in out


def test_verify_with_sources_rebuilds_registries(tmp_path: Path) -> None:
    rows = [{"email": "anna@example.com", "name": "Anna Keller"}, {"email": "bob@example.com", "name": "Bob Meier"}]
    sources = _write(tmp_path / "sources.json", {"sources": [
        {"name": "contacts", "kind": "registry", "key": "email", "label": "{name} <{email}>", "match": ["name"],
         "provides": ["email", "person"], "rows": rows}]})  # fmt: skip
    from jevtools.cli import build_sources, load_source_specs

    (registry,) = build_sources(load_source_specs(sources))
    assert registry.name == "contacts" and len(registry.rows) == 2


# --------------------------------------------------------------------------------------------------------------------
# probe / serve / usage
# --------------------------------------------------------------------------------------------------------------------


def test_probe_reports_a_missing_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "jevtools.probe", None)
    code, _, err = run("probe", "--backend", "simulator")
    assert code == 2 and "jevtools.probe is not available" in err


def test_probe_runs_against_the_simulator(tmp_path: Path) -> None:
    pytest.importorskip("jevtools.probe")
    code, out, _ = run("probe", "--backend", "simulator", "--path", str(tmp_path / "limits.json"), "--no-smoke")
    assert code == 0 and "backend simulator" in out and "limit label_max" in out
    assert (tmp_path / "limits.json").exists() and "never evidence about Jev" in out


def test_probe_without_configuration_fails_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("JEVTOOLS_BACKEND", "TYPESAFE_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    code, _, err = run("probe")
    assert code == 1 and "BackendConfigError" in err


def test_serve_dispatches_to_the_serve_module(monkeypatch: pytest.MonkeyPatch) -> None:
    called: dict[str, Any] = {}
    fake = types.ModuleType("jevtools.serve")
    fake.run = lambda **kw: called.update(kw)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jevtools.serve", fake)
    code, out, _ = run("serve", "--port", "9999")
    assert code == 0 and out == ""  # the URL is announced by on_ready, once run has built the app
    on_ready = called.pop("on_ready")
    assert called == {"config": None, "host": "127.0.0.1", "port": 9999}
    out_io = io.StringIO()
    assert main(["serve", "--port", "9999"], out=out_io, err=io.StringIO()) == 0
    called.pop("on_ready")()
    assert out_io.getvalue() == "jevtools serve on http://127.0.0.1:9999/v1\n" and callable(on_ready)
    assert run("serve", "--dev")[0] == 0
    assert called["dev"] is True  # test-double backends may execute non-read calls (never in production)


def test_serve_calls_the_real_serve_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    uvicorn = pytest.importorskip("uvicorn")
    pytest.importorskip("starlette")
    seen: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    config = tmp_path / "jevtools.toml"
    config.write_text('backend = "simulator"\nmodel_name = "jt"\n', encoding="utf-8")
    code, out, _ = run("serve", "--config", str(config), "--port", "9998")
    assert code == 0 and "http://127.0.0.1:9998/v1" in out
    assert seen["port"] == 9998 and seen["app"].state.jevtools.config.model_name == "jt"


def test_serve_without_a_key_fails_cleanly_before_announcing_a_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The example config sets ``allow_offline = false``: with no key, ``jevtools serve`` prints one line naming the
    problem and exits 1 (as ``probe`` does), never a URL it will not serve and never a traceback."""
    uvicorn = pytest.importorskip("uvicorn")
    pytest.importorskip("starlette")
    for key in ("JEVTOOLS_BACKEND", "TYPESAFE_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: pytest.fail("uvicorn started without a backend"))
    config = Path(__file__).resolve().parents[2] / "examples" / "proxy" / "jevtools.toml"
    code, out, err = run("serve", "--config", str(config))
    assert code == 1 and out == ""
    assert err.startswith("jevtools serve: BackendConfigError: no Jev backend configured") and "Traceback" not in err


def test_serve_reports_a_fallback_error_in_one_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """``FallbackError`` (a fallback LLM that cannot start: no API key) is a ``JevtoolsError`` now: ``jevtools serve``
    prints it in one line and exits 1 instead of a traceback; so does a ``ConfigError`` from an endpoint without a
    model (``jevtools serve: <message>``, no class name)."""
    from jevtools.errors import ConfigError
    from jevtools.fallback import FallbackError

    for exc in (FallbackError("no API key: set OPENAI_API_KEY"), ConfigError("this endpoint needs a `model`")):
        line = f"jevtools serve: {exc}"
        fake = types.ModuleType("jevtools.serve")

        def fail(exc: Exception = exc, **kw: Any) -> None:
            raise exc

        fake.run = fail  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "jevtools.serve", fake)
        code, out, err = run("serve")
        assert code == 1 and out == "" and err == line + "\n", err


def test_serve_reports_a_missing_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "jevtools.serve", None)
    code, _, err = run("serve")
    assert code == 2 and "jevtools.serve is not available" in err


def test_eval_then_tune_on_the_simulator(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``jevtools eval`` → report → ``jevtools tune`` → policy.toml (the simulator only exercises the plumbing)."""
    from jevtools.policy import Policy
    from tests.eval.test_dataset import write_dataset

    monkeypatch.delenv("JEVTOOLS_MODEL", raising=False)
    dataset = write_dataset(tmp_path)
    report = tmp_path / "report.json"
    code, out, err = run("eval", str(dataset), "--backend", "simulator", "--replays", "2", "--out", str(report))
    assert code == 0, err
    assert "1 case(s) x 2 replay(s) on simulator/lexical-simulator" in out and "wrong execution (all)" in out
    assert "never evidence about Jev" in out and report.exists()
    code, out, err = run("tune", str(report), "--out", str(tmp_path / "tuned"), "--alpha", "write=0.02")
    assert code == 0, err
    assert "critical auto-execution: not certified" in out and "policy.toml" in out
    tuned = Policy.from_toml(tmp_path / "tuned" / "policy.toml")
    assert "+tuned." in tuned.version
    assert run("tune", str(report), "--alpha", "bogus=1")[0] == 1


def test_usage_errors() -> None:
    assert run()[0] == 2
    code, _, err = run("lint", "/does/not/exist.json")
    assert code == 1 and "FileNotFoundError" in err


@pytest.mark.parametrize("doc", [[1, 2], 5, "trace", None])
def test_explain_and_verify_reject_a_non_object_trace_cleanly(tmp_path: Path, doc: Any) -> None:
    """A trace or context file that is not a JSON object is a usage message and exit 1, never a traceback."""
    path = _write(tmp_path / "doc.json", doc)
    for command in ("explain", "verify"):
        code, _, err = run(command, path)
        assert code == 1 and err.startswith(f"jevtools {command}:") and "expected a trace object" in err
    from jevtools.cli import load_context
    from jevtools.errors import JevtoolsError

    with pytest.raises(JevtoolsError, match="expected a context object"):
        load_context(path)


# --------------------------------------------------------------------------------------------------------------------
# verify / explain --store (DECISIONS "§3.9 the CLI reads traces from a store")
# --------------------------------------------------------------------------------------------------------------------

STORE_KEY = "trace-key-for-the-cli-0123456789"


def _stored_click(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, signed: bool = True) -> tuple[Any, Any, Path]:
    """An R2 card and the ``ok`` click on it, both stored in ``tmp_path / "traces"`` (signed under ``TRACE_KEY``)."""
    from jevtools.trace_store import DirectoryTraceStore

    root = tmp_path / "traces"
    monkeypatch.setenv("TRACE_KEY", STORE_KEY)
    kw: dict[str, Any] = {"trace_key": STORE_KEY} if signed else {}
    router, _ = scenario_router(scripts.R2, trace_store=DirectoryTraceStore(root), **kw)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    done = router.resume(card.pending_id or "", selection="ok")
    return card, done, root


def _card_files(root: Path, trace_id: str) -> list[Path]:
    return sorted(root.glob(f"*/{trace_id}.*.json"))


def test_verify_reads_a_trace_by_id_from_the_store(tmp_path: Path) -> None:
    from jevtools.trace_store import DirectoryTraceStore

    root = tmp_path / "traces"
    router, _ = weather_router(trace_store=DirectoryTraceStore(root))
    decision = router.decide(WEATHER_REQUEST)
    catalog = _write(tmp_path / "tools.json", [WEATHER_TOOL, SEARCH_TOOL])
    code, out, err = run("verify", decision.trace_id, "--store", str(root), "--trusted-store", "--catalog", catalog)
    assert code == 0, out + err
    [path] = _card_files(root, decision.trace_id)
    assert "RECORD sha256:" in out and str(path) in out and "OK    redecode" in out
    assert "NOTE   consistency only (--trusted-store): signatures not checked" in out
    assert out.strip().endswith(f"VERIFIED {decision.trace_id}")


def test_verify_store_needs_key_env_or_trusted_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACE_KEY", STORE_KEY)
    trace_id = "tr_0123456789abcdef"
    code, out, err = run("verify", trace_id, "--store", str(tmp_path))
    assert code == 2 and "--store needs --key-env VAR" in err and "--trusted-store" in err and out == ""
    code, _, err = run("verify", trace_id, "--store", str(tmp_path), "--key-env", "TRACE_KEY", "--trusted-store")
    assert code == 2 and "--store needs" in err
    code, _, err = run("verify", str(tmp_path / "t.json"), "--trusted-store")
    assert code == 2 and "--trusted-store only applies with --store" in err


def test_verify_from_the_store_follows_a_clicks_card_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    card, done, root = _stored_click(tmp_path, monkeypatch)
    [card_file] = _card_files(root, card.trace_id)
    digest = "sha256:" + hashlib.sha256(card_file.read_bytes()).hexdigest()
    code, out, err = run("verify", done.trace_id, "--store", str(root), "--key-env", "TRACE_KEY",
                         "--catalog", str(CATALOG), "--sources", str(SOURCES))  # fmt: skip
    assert code == 0, out + err
    assert f"CARD   {card.trace_id}  {digest}" in out and "OK    signature" in out
    assert "unverifiable without its card's trace" not in out and "FAIL" not in out
    assert out.strip().endswith(f"VERIFIED {done.trace_id}")


def test_verify_from_the_store_holds_a_re_raised_card_measured_at_another_latency_to_one_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of op/integrate-r1: ``card_identity`` dropped only ``created_at`` and ``signature``, but a card raised
    again (the client resends the request whose answer it lost) gets the same ids from the same answers while its
    calls' measured ``latency_ms`` differs, so the store kept two records that ``card_chain`` called different and
    ``verify --store`` failed a legitimate click. The calls' latencies and retry counts (transport measurements no id
    or hash covers) are left out of the card's identity."""
    import time

    from jevtools.trace_store import DirectoryTraceStore, card_chain

    root = tmp_path / "traces"
    monkeypatch.setenv("TRACE_KEY", STORE_KEY)
    store = DirectoryTraceStore(root)
    router, _ = scenario_router(scripts.R2, trace_store=store, trace_key=STORE_KEY)
    decide, delays = router.backend.decide, iter([0.0, 0.03] * 10)

    def slow(request: Any, *args: Any, **kw: Any) -> Any:
        time.sleep(next(delays))
        return decide(request, *args, **kw)

    router.backend.decide = slow  # type: ignore[method-assign]
    messages = scenario_messages(scripts.R2_REQUEST, history=True)
    first, again = router.decide(messages), router.decide(messages)
    assert first.pending_id == again.pending_id and first.trace_id == again.trace_id
    latencies = sorted(c.latency_ms for t in store.get(first.trace_id) for r in t.rounds for c in r.calls)
    assert len(latencies) == 2 and latencies[0] != latencies[1]  # two records, measured apart
    done = router.resume(again.pending_id or "", selection="ok")
    assert card_chain(store, done.trace, key=STORE_KEY).problems == []
    code, out, err = run("verify", done.trace_id, "--store", str(root), "--key-env", "TRACE_KEY",
                         "--catalog", str(CATALOG), "--sources", str(SOURCES))  # fmt: skip
    assert code == 0, out + err
    assert "FAIL" not in out and out.strip().endswith(f"VERIFIED {done.trace_id}")


def test_verify_from_the_store_fails_a_click_whose_card_was_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    card, done, root = _stored_click(tmp_path, monkeypatch)
    for path in _card_files(root, card.trace_id):
        path.unlink()
    code, out, _ = run("verify", done.trace_id, "--store", str(root), "--key-env", "TRACE_KEY",
                       "--catalog", str(CATALOG), "--sources", str(SOURCES))  # fmt: skip
    assert code == 1 and f"FAIL   card-chain   card {card.trace_id} is not in the store" in out
    assert f"FAILED {done.trace_id}" in out


def test_verify_from_the_store_fails_on_a_planted_sibling_card_without_a_key_and_ignores_it_with_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A planted record under the card's id that differs from the card: without a key the card cannot be told from
    it (the click fails); with the key the planted record fails its signature and is set aside, the click is held to
    the genuine card, and the planted record is reported (the store was written to: the run still fails)."""
    from jevtools.trace import Trace
    from jevtools.trace_store import DirectoryTraceStore

    card, done, root = _stored_click(tmp_path, monkeypatch)
    [genuine] = _card_files(root, card.trace_id)
    planted = Trace.from_doc({**card.trace.to_doc(), "notes": ["planted"], "signature": None})
    planted_digest = DirectoryTraceStore(root).put(planted)
    args = ("--catalog", str(CATALOG), "--sources", str(SOURCES))
    code, out, _ = run("verify", done.trace_id, "--store", str(root), "--trusted-store", *args)
    assert code == 1 and f"FAIL   card-chain   card {card.trace_id} has 2 records that differ" in out
    assert "CARD " not in out
    code, out, _ = run("verify", done.trace_id, "--store", str(root), "--key-env", "TRACE_KEY", *args)
    genuine_digest = "sha256:" + hashlib.sha256(genuine.read_bytes()).hexdigest()
    assert f"CARD   {card.trace_id}  {genuine_digest}" in out and "differ" not in out
    assert f"FAIL   card-chain   card {card.trace_id} record {planted_digest} fails its signature" in out
    assert "OK    signature" in out and code == 1


def test_verify_from_the_store_verifies_a_click_on_a_card_raised_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta

    from jevtools.trace import sign_trace
    from jevtools.trace_store import DirectoryTraceStore

    card, done, root = _stored_click(tmp_path, monkeypatch)
    again = card.trace.model_copy(update={"created_at": card.trace.created_at + timedelta(minutes=3),
                                          "signature": None})  # fmt: skip
    again.signature = sign_trace(again, STORE_KEY)
    DirectoryTraceStore(root).put(again)
    assert len(_card_files(root, card.trace_id)) == 2
    code, out, err = run("verify", done.trace_id, "--store", str(root), "--key-env", "TRACE_KEY",
                         "--catalog", str(CATALOG), "--sources", str(SOURCES))  # fmt: skip
    assert code == 0, out + err
    assert out.count("CARD   ") == 1 and "FAIL" not in out


def test_verify_from_the_store_with_key_env_fails_an_unsigned_or_tampered_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jevtools.trace import Trace
    from jevtools.trace_store import DirectoryTraceStore

    card, _, root = _stored_click(tmp_path / "unsigned", monkeypatch, signed=False)
    code, out, _ = run("verify", card.trace_id, "--store", str(root), "--key-env", "TRACE_KEY")
    assert code == 1 and "FAIL  signature" in out and "not signed" in out
    card, _, root = _stored_click(tmp_path / "signed", monkeypatch)
    doc = card.trace.to_doc()
    doc["notes"] = [*doc["notes"], "edited"]
    DirectoryTraceStore(root).put(Trace.from_doc(doc))  # kept the old signature: a second, tampered record
    code, out, _ = run("verify", card.trace_id, "--store", str(root), "--key-env", "TRACE_KEY")
    assert code == 1 and out.count("RECORD ") == 2 and "not this key's over this document" in out


def test_verify_from_the_store_reports_an_unknown_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, root = _stored_click(tmp_path, monkeypatch)
    code, out, err = run("verify", "tr_" + "0" * 16, "--store", str(root), "--key-env", "TRACE_KEY")
    assert code == 1 and f"tr_{'0' * 16} is not in {root}" in err and out == ""


def test_verify_from_the_store_refuses_a_malformed_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACE_KEY", STORE_KEY)
    code, out, err = run("verify", "../../etc/passwd", "--store", str(tmp_path / "none"), "--key-env", "TRACE_KEY")
    assert code == 1 and "reads a trace id" in err and out == ""
    assert not (tmp_path / "none").exists()


def test_verify_from_the_store_verifies_every_record_of_an_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    from jevtools.trace import sign_trace
    from jevtools.trace_store import DirectoryTraceStore

    card, _, root = _stored_click(tmp_path, monkeypatch)
    again = card.trace.model_copy(update={"created_at": card.trace.created_at + timedelta(minutes=1),
                                          "signature": None})  # fmt: skip
    again.signature = sign_trace(again, STORE_KEY)
    DirectoryTraceStore(root).put(again)
    code, out, err = run("verify", card.trace_id, "--store", str(root), "--key-env", "TRACE_KEY",
                         "--catalog", str(CATALOG), "--sources", str(SOURCES))  # fmt: skip
    assert code == 0, out + err
    assert out.count("RECORD ") == 2 and out.count(f"VERIFIED {card.trace_id}") == 2


def test_explain_reads_a_trace_by_id_from_the_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    card, _, root = _stored_click(tmp_path, monkeypatch)
    code, out, _ = run("explain", card.trace_id, "--store", str(root))
    assert code == 0 and "RECORD sha256:" in out and "NOTE   not verified (jevtools verify)" in out
    assert f"Decision {card.decision_id}" in out and "Outcome: confirm" in out
    code, _, err = run("explain", "tr_" + "1" * 16, "--store", str(root))
    assert code == 1 and "is not in" in err
