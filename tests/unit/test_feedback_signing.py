"""Feedback rows signed by the host (DECISIONS "§11.3 feedback rows are signed by the host"): a log given a key writes
each row with the principal that answered the card and an HMAC over the row; ``jevtools tune --feedback`` certifies
the critical tier only from rows signed by the key it is given, or from a log the operator says is trusted."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from jevtools._compat import load_toml
from jevtools.cli import main
from jevtools.feedback import FeedbackLog, FeedbackRecord, sign_row, unsigned_rows
from jevtools.policy import Outcome
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_context, scenario_messages, scenario_router

KEY = "feedback-key-0123456789abcdef"
T0 = datetime(2026, 10, 1, tzinfo=timezone.utc)


def _answered(log: FeedbackLog, selection: str = "ok", **kw: Any) -> FeedbackRecord:
    router, _ = scenario_router(scripts.R2, context=scenario_context(history=True), feedback=log)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.outcome is Outcome.CONFIRM and card.pending is not None
    router.resume(card.pending, selection=selection)
    (row,) = log.records()
    return row


def test_a_log_without_a_key_writes_the_row_as_before(tmp_path: Path) -> None:
    log = FeedbackLog(tmp_path / "f.jsonl")
    row = _answered(log)
    raw = json.loads((tmp_path / "f.jsonl").read_text())
    assert "principal" not in raw and "sig" not in raw and row.sig is None
    assert list(raw) == [f for f in FeedbackRecord.model_fields if f not in ("principal", "trace_id", "sig")]


def test_a_log_with_a_key_signs_each_row_and_records_the_principal(tmp_path: Path) -> None:
    log = FeedbackLog(tmp_path / "f.jsonl", key=KEY)
    router, _ = scenario_router(scripts.R2, context=scenario_context(history=True), feedback=log)
    card = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.pending is not None
    log.add(card, "accepted", principal="alice")
    (row,) = log.records()
    assert row.principal == "alice" and row.trace_id == card.trace_id
    assert row.sig is not None and row.sig == sign_row(row, KEY)
    assert unsigned_rows(log.records(), KEY) == []
    assert unsigned_rows(log.records(), "another-key-0123456789") == log.records()


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.parametrize("edit", [
    lambda r: r.update(label="accepted" if r["label"] != "accepted" else "edited"),  # a verdict changed
    lambda r: r.update(principal="mallory"),  # another principal claimed
    lambda r: r.update(trace_id="tr_0000000000000000"),  # bound to another decision
    lambda r: r.update(C=0.999),  # the confidence rewritten
    lambda r: r.pop("sig"),  # the signature dropped
])  # fmt: skip
def test_an_edited_row_is_not_signed_by_the_key(tmp_path: Path, edit: Any) -> None:
    path = tmp_path / "f.jsonl"
    _answered(FeedbackLog(path, key=KEY), selection="cancel")
    (doc,) = _lines(path)
    edit(doc)
    path.write_text(json.dumps(doc) + "\n")
    assert len(unsigned_rows(FeedbackLog(path).records(), KEY)) == 1


def test_a_row_a_client_appends_without_the_key_is_not_signed(tmp_path: Path) -> None:
    """The A6 attack on the log: rows that claim accepted critical cards, written by anyone but the host."""
    path = tmp_path / "f.jsonl"
    _answered(FeedbackLog(path, key=KEY))
    forged = _row(1, critical=True).model_copy(update={"principal": "alice"})
    forged = forged.model_copy(update={"sig": sign_row(forged, "guessed-key-0123456789")})
    with path.open("a") as fh:
        fh.write(forged.model_dump_json() + "\n")
    assert [r.decision_id for r in unsigned_rows(FeedbackLog(path).records(), KEY)] == ["d1"]


def _row(i: int, *, critical: bool, principal: str | None = None) -> FeedbackRecord:
    return FeedbackRecord(decision_id=f"d{i}", at=T0 + timedelta(seconds=i), label="accepted", tool="pay",
                          arguments={}, outcome="confirm", rule="P9.critical.confirm",
                          tier="critical" if critical else "read", composition="MIN_L_J", C=0.97, W=0.97, PI=0.97,
                          L=0.97, J=0.97, principal=principal)  # fmt: skip


def _log(path: Path, n: int, *, key: str | None, principals: tuple[str, ...] = ("alice",)) -> Path:
    with path.open("w") as fh:
        for i in range(n):
            row = _row(i, critical=True, principal=principals[i % len(principals)] if key else None)
            if key is not None:
                row = row.model_copy(update={"sig": sign_row(row, key)})
            fh.write(row.model_dump_json(exclude=None if key else {"principal", "trace_id", "sig"}) + "\n")
    return path


def _tune(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = main(["tune", *argv], out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def _certified(out_dir: Path) -> int:
    doc = load_toml((out_dir / "policy.toml").read_text())
    return int(doc.get("certified", {}).get("critical_cases", 0))


ROWS = 3900
"""Enough accepted critical rows that the older 80% hold 3,000 cases with a bound under the critical budget."""


def test_tune_never_certifies_from_unauthenticated_rows(tmp_path: Path) -> None:
    log = _log(tmp_path / "f.jsonl", ROWS, key=None)
    code, out, _ = _tune("--feedback", str(log), "--out", str(tmp_path / "plain"))
    assert "critical auto-execution: not certified (unauthenticated feedback rows" in out, out
    assert _certified(tmp_path / "plain") == 0
    code, out, _ = _tune("--feedback", str(log), "--trusted-log", "--out", str(tmp_path / "trusted"))
    assert "critical auto-execution: certified" in out, out  # the operator vouches for the log
    assert _certified(tmp_path / "trusted") >= 3000


def test_tune_certifies_from_rows_the_key_signed_and_refuses_a_forged_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JEVTOOLS_FEEDBACK_KEY", KEY)
    log = _log(tmp_path / "f.jsonl", ROWS, key=KEY, principals=("alice", "bob"))
    code, out, _ = _tune("--feedback", str(log), "--key-env", "JEVTOOLS_FEEDBACK_KEY", "--out", str(tmp_path / "a"))
    assert "critical auto-execution: certified" in out and "critical rows by principal: alice: 1950, bob: 1950" in out
    code, out, _ = _tune("--feedback", str(log), "--key-env", "JEVTOOLS_FEEDBACK_KEY", "--principal", "alice",
                         "--out", str(tmp_path / "b"))  # fmt: skip
    assert "not certified" in out and "alice: 1950" in out and "bob" not in out  # alice alone has too few cases
    with log.open("a") as fh:
        fh.write(_row(ROWS, critical=True, principal="alice").model_dump_json() + "\n")  # no signature
    code, out, _ = _tune("--feedback", str(log), "--key-env", "JEVTOOLS_FEEDBACK_KEY", "--out", str(tmp_path / "c"))
    assert code == 2 and "1 of 3901 row(s)" in out and not (tmp_path / "c" / "policy.toml").exists()
    assert KEY not in out


def test_key_env_and_trusted_log_exclude_each_other(tmp_path: Path) -> None:
    log = _log(tmp_path / "f.jsonl", 3, key=None)
    code, _, _ = _tune("--feedback", str(log), "--key-env", "X", "--trusted-log")
    assert code == 2


CASES = 3200
"""Enough accepted critical rows that :func:`jevtools.eval.tune` certifies them when it trusts them."""


def test_tune_on_a_feedback_report_certifies_only_from_rows_the_log_authenticates(tmp_path: Path) -> None:
    """The Python API keeps the CLI's rule (THREAT_MODEL I7): a report of a log's rows says whether the log's key signed
    every row, unchanged and once; ``tune`` certifies the critical tier from it only then, or when the caller passes
    ``certify=True`` for a log it audited."""
    from jevtools.eval import tune

    plain = FeedbackLog(_log(tmp_path / "plain.jsonl", CASES, key=None))
    report = plain.report()
    assert report.meta["authenticated"] is False
    result = tune(report)
    assert not result.certification.certified and result.certification.cases == 0
    assert "not authenticated" in result.certification.reason
    assert tune(report, certify=True).certification.certified  # the caller vouches for the log

    signed = FeedbackLog(_log(tmp_path / "signed.jsonl", CASES, key=KEY), key=KEY)
    assert signed.report().meta["authenticated"] is True
    assert tune(signed.report()).certification.certified
    assert FeedbackLog(signed.path, key="another-key-0123456789").report().meta["authenticated"] is False
    assert FeedbackLog(signed.path).report().meta["authenticated"] is False  # no key to check the rows with


def test_a_replayed_signed_row_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows are signed one by one, so whoever can write the file can copy a genuine row: a row seen twice (same
    signature) is a replay, which ``jevtools tune --key-env`` refuses and a report does not count as authenticated."""
    from jevtools.feedback import replayed_rows

    path = _log(tmp_path / "f.jsonl", 3, key=KEY)
    lines = path.read_text().splitlines()
    assert replayed_rows(FeedbackLog(path).records()) == []
    path.write_text("\n".join([*lines, lines[1], lines[1]]) + "\n")
    rows = FeedbackLog(path).records()
    assert [r.decision_id for r in replayed_rows(rows)] == ["d1", "d1"] and unsigned_rows(rows, KEY) == []
    assert FeedbackLog(path, key=KEY).report().meta["authenticated"] is False
    monkeypatch.setenv("JEVTOOLS_FEEDBACK_KEY", KEY)
    code, out, _ = _tune("--feedback", str(path), "--key-env", "JEVTOOLS_FEEDBACK_KEY", "--out", str(tmp_path / "o"))
    assert code == 2 and "2 of 5 row(s)" in out and "repeat" in out and not (tmp_path / "o" / "policy.toml").exists()
