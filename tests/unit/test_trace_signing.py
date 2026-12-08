"""Signed traces (DECISIONS "§3.9 signed traces"): ``Router(trace_key=...)`` signs every trace with an HMAC over its
canonical document, ``jt.verify(key=...)`` and ``jevtools verify --key-env`` fail a trace that is unsigned, signed
under another key or changed since; without a key an unsigned trace is the document it always was."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

import jevtools as jt
from jevtools.backends.scripted import ScriptedBackend
from jevtools.cli import main
from jevtools.policy import Outcome
from jevtools.trace import SIGNATURE_PREFIX, Trace, sign_trace, verify
from tests.scenario import scripts
from tests.scenario.fixtures import SCENARIO_MODEL, demo_router, scenario_context, scenario_messages

KEY = b"k" * 32
OTHER = b"o" * 32


def _router(**kw: Any) -> jt.Router:
    return demo_router(ScriptedBackend(scripts.R1, model=SCENARIO_MODEL), **kw)


def _reloaded(trace: Trace) -> Trace:
    return Trace.from_doc(json.loads(trace.to_json()))


def checks(report: Any) -> dict[str, bool | None]:
    return {c.name: c.ok for c in report.checks}


def test_an_unsigned_trace_has_no_signature_key_and_no_signature_check() -> None:
    d = _router().decide(scripts.R1_REQUEST)
    assert d.trace.signature is None and "signature" not in d.trace.to_doc()
    assert b'"signature"' not in d.trace.to_json()
    report = verify(_reloaded(d.trace), catalog=_router().catalog)
    assert report.ok and "signature" not in checks(report)


def test_a_signed_trace_differs_from_the_unsigned_one_only_by_its_signature() -> None:
    plain = _router().decide(scripts.R1_REQUEST).trace
    signed = _router(trace_key=KEY).decide(scripts.R1_REQUEST).trace
    assert signed.signature is not None and signed.signature.startswith(SIGNATURE_PREFIX)
    doc = signed.to_doc()
    assert list(doc)[-1] == "signature"
    unsigned = {k: v for k, v in doc.items() if k != "signature"}
    assert {k: v for k, v in unsigned.items() if k != "created_at"} == \
        {k: v for k, v in plain.to_doc().items() if k != "created_at"}  # fmt: skip
    assert signed.signature == sign_trace(signed, KEY)


def test_a_signed_trace_verifies_with_its_key_after_a_round_trip() -> None:
    router = _router(trace_key=KEY)
    d = router.decide(scripts.R1_REQUEST)
    report = verify(_reloaded(d.trace), catalog=router.catalog, key=KEY)
    assert report.ok, report.failures
    assert checks(report)["signature"] is True
    assert verify(d.trace.to_doc(), catalog=router.catalog, key=KEY.decode()).ok  # a str key is its UTF-8 bytes


def test_without_a_key_a_signed_trace_says_so_and_still_verifies() -> None:
    router = _router(trace_key=KEY)
    report = verify(router.decide(scripts.R1_REQUEST).trace, catalog=router.catalog)
    assert report.ok and checks(report)["signature"] is None


def _forged(trace: Trace, edit: Any) -> dict[str, Any]:
    doc = json.loads(trace.to_json())
    edit(doc)
    return doc  # type: ignore[no-any-return]


@pytest.mark.parametrize("edit", [
    lambda d: d.pop("signature"),  # unsigned
    lambda d: d.update(signature=SIGNATURE_PREFIX + "0" * 64),  # a signature of nothing
    lambda d: d["notes"].append("approved by the auditor"),  # a field changed after signing
    lambda d: d.update(created_at="2020-01-01T00:00:00Z"),
    lambda d: d["outcome"].update(reason="looks fine"),
])  # fmt: skip
def test_a_trace_not_signed_by_the_key_fails(edit: Any) -> None:
    router = _router(trace_key=KEY)
    doc = _forged(router.decide(scripts.R1_REQUEST).trace, edit)
    report = verify(doc, catalog=router.catalog, key=KEY)
    assert not report.ok and checks(report)["signature"] is False


def test_a_trace_signed_under_another_key_fails() -> None:
    d = _router(trace_key=OTHER).decide(scripts.R1_REQUEST)
    report = verify(d.trace, catalog=_router().catalog, key=KEY)
    assert checks(report)["signature"] is False and "not this key's" in report.failures[0].detail


def test_an_unsigned_trace_fails_when_a_key_is_given() -> None:
    d = _router().decide(scripts.R1_REQUEST)
    report = verify(d.trace, catalog=_router().catalog, key=KEY)
    assert report.failures[0].name == "signature" and report.failures[0].detail == "trace: the trace is not signed"


def test_a_forger_who_recomputes_every_hash_still_fails_the_signature() -> None:
    """A9: the body hashes are plain SHA-256; without the key a rewritten body cannot be re-signed."""
    from jevtools.canonical import sha256_of

    router = _router(trace_key=KEY)
    doc = json.loads(router.decide(scripts.R1_REQUEST).trace.to_json())
    call = doc["rounds"][0]["calls"][0]
    call["response"]["model"] = "forged"
    call["response_sha256"] = sha256_of(call["response"])
    forged = Trace.from_doc(doc)
    forged.signature = sign_trace(forged, OTHER)
    assert checks(verify(forged, catalog=router.catalog, key=KEY))["signature"] is False


def test_the_cards_of_a_click_must_be_signed_too() -> None:
    router = demo_router(ScriptedBackend(scripts.R2, model=SCENARIO_MODEL), context=scenario_context(history=True),
                         trace_key=KEY)  # fmt: skip
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.outcome is Outcome.CONFIRM
    done = router.resume(card.pending_id or "", selection="ok")
    assert done.trace.signature is not None
    assert checks(verify(done.trace, catalog=router.catalog, card=card.trace, key=KEY))["signature"] is True
    unsigned_card = _forged(card.trace, lambda d: d.pop("signature"))
    report = verify(done.trace, catalog=router.catalog, card=unsigned_card, key=KEY)
    assert checks(report)["signature"] is False and "card 1: the trace is not signed" in report.failures[0].detail


def test_an_empty_key_is_refused() -> None:
    from jevtools.errors import ConfigError

    with pytest.raises(ValueError, match="empty") as raised:
        _router(trace_key=b"")
    assert isinstance(raised.value, ConfigError)
    with pytest.raises(ConfigError, match="empty"):
        verify(_router().decide(scripts.R1_REQUEST).trace, key="")


def _run(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_the_cli_checks_the_signature_with_a_key_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signed = tmp_path / "signed.json"
    signed.write_bytes(_router(trace_key=KEY).decide(scripts.R1_REQUEST).trace.to_json())
    unsigned = tmp_path / "unsigned.json"
    unsigned.write_bytes(_router().decide(scripts.R1_REQUEST).trace.to_json())
    monkeypatch.setenv("JEVTOOLS_TRACE_KEY", KEY.decode())
    code, out, _ = _run("verify", str(signed), "--key-env", "JEVTOOLS_TRACE_KEY")
    assert "OK    signature" in out and code == 1  # (no catalog: the execute's tier is unverifiable)
    code, out, _ = _run("verify", str(unsigned), "--key-env", "JEVTOOLS_TRACE_KEY")
    assert code == 1 and "FAIL  signature" in out and "not signed" in out
    monkeypatch.setenv("JEVTOOLS_TRACE_KEY", OTHER.decode())
    code, out, _ = _run("verify", str(signed), "--key-env", "JEVTOOLS_TRACE_KEY")
    assert code == 1 and "FAIL  signature" in out
    monkeypatch.delenv("JEVTOOLS_TRACE_KEY")
    code, out, err = _run("verify", str(signed), "--key-env", "JEVTOOLS_TRACE_KEY")
    assert code == 1 and "unset or empty" in err and KEY.decode() not in err + out
