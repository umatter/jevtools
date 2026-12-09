"""The run store's sealed-record codec (``jevtools.runs``; DECISIONS "§6.5 paused runs across processes", "§6.4
entity store across processes"): HMAC over the exact bytes before parsing, bound to the row key and kind; the
fidelity check that refuses a run JSON would change; the decode invariants that hold under a valid MAC; errors that
name a row, a check or a part, never a value."""

from __future__ import annotations

import json
import math
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from jevtools.candidates import Channel
from jevtools.context import Context, Observation, Turn
from jevtools.decision import Pending, ToolCall
from jevtools.errors import RunRecordError, RunStoreError
from jevtools.loop import EntityStore, LoopStep, PausedRun, ingest_observation
from jevtools.runs import (
    RUN_FORMAT,
    done_document,
    execution_entry,
    observation_document,
    open_record,
    principal_tag,
    run_document,
    run_from_document,
    run_row_key,
    seal_record,
)

KEY = b"k" * 32
NOW = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(hours=24)
PRINCIPAL = principal_tag(b"i" * 32, "sha256:requester", "alice")
ROW = run_row_key(PRINCIPAL, "pnd_0001")
SECRET_TEXT = "my PIN is 4821"


def _run(content: Any = None, text: str = "Email Anna, " + SECRET_TEXT) -> PausedRun:
    call = ToolCall.build("send_email", {"to": "anna@example.com", "body": "late"}, trace_id="tr_1")
    pending = Pending.new(pending_id="pnd_0001", decision_id="dec_0001", ballot_sha256="sha256:b", created_at=NOW,
                          call=call, state={"messages": [{"role": "user", "text": text}], "loop": True})  # fmt: skip
    observation = ingest_observation({"city": "Zurich", "contact": "desk@meteo.example"} if content is None
                                     else content, "get_weather", 1)  # fmt: skip
    entities = EntityStore()
    added = entities.add_observation(observation)
    step = LoopStep(step=1, outcome="execute", rule="P9.read.execute", call=call, executed=True, status="ok")
    return PausedRun(base=Context(), messages=[Turn(role="user", text=text)], observations=[observation], turn=1,
                     step=1, steps=[step], outcomes={"tag1": "ok"}, contents={"tag2"}, pending=pending,
                     agent="a" * 32, scope_tag="s", requester_tag="r", host={"trusted_tools": [], "secret_fields": []},
                     policy_sha256="sha256:p", catalog_sha256="sha256:c", call_tag="ct",
                     entity_ids=[e.id for e in added], entity_snapshot=added)  # fmt: skip


def _sealed(body: dict[str, Any] | None = None, row: str = ROW, kind: str = "run") -> bytes:
    return seal_record(KEY, row, kind, body or {"state": "paused", "text": SECRET_TEXT}, written_at=NOW,
                       expires_at=LATER)  # fmt: skip


def _check(exc: pytest.ExceptionInfo[RunRecordError]) -> str | None:
    assert SECRET_TEXT not in str(exc.value) and "4821" not in str(exc.value)
    return exc.value.check


# -- sealed records ----------------------------------------------------------------------------------------------------


def test_a_sealed_record_opens_with_its_key_row_and_kind() -> None:
    value = _sealed()
    assert value.startswith(b"jr1.") and json.loads(value[69:])["format"] == RUN_FORMAT
    body, expires_at = open_record(KEY, ROW, "run", value)
    assert body == {"state": "paused", "text": SECRET_TEXT} and expires_at == LATER


def test_a_record_sealed_under_another_key_is_refused() -> None:
    with pytest.raises(RunRecordError) as raised:
        open_record(b"x" * 32, ROW, "run", _sealed())
    assert _check(raised) == "mac" and raised.value.row_key == ROW


@pytest.mark.parametrize("offset", [4, 20, 67, 69, 80, -40, -2])
def test_every_changed_byte_fails_the_mac(offset: int) -> None:
    value = bytearray(_sealed())
    value[offset] = value[offset] ^ 0x01
    with pytest.raises(RunRecordError) as raised:
        open_record(KEY, ROW, "run", bytes(value))
    assert _check(raised) in ("mac", "prefix")


def test_a_record_moved_to_another_key_or_read_as_another_kind_is_refused() -> None:
    value = _sealed()
    for row, kind in ((run_row_key(PRINCIPAL, "pnd_0002"), "run"), (run_row_key("other", "pnd_0001"), "run"),
                      (ROW, "execution")):  # fmt: skip
        with pytest.raises(RunRecordError) as raised:
            open_record(KEY, row, kind, value)
        assert _check(raised) == "mac"


def test_garbage_and_a_failing_cipher_are_refused_by_name() -> None:
    for garbage in (b"", b"jr1.", b"not a record", b"jr1." + b"g" * 64 + b".{}"):
        with pytest.raises(RunRecordError) as raised:
            open_record(KEY, ROW, "run", garbage)
        assert _check(raised) in ("prefix", "mac")

    class Broken:
        def encrypt(self, data: bytes) -> bytes:
            return data

        def decrypt(self, token: bytes) -> bytes:
            raise ValueError(f"bad token {SECRET_TEXT}")

    with pytest.raises(RunRecordError) as raised:
        open_record(KEY, ROW, "run", _sealed(), cipher=Broken())
    assert _check(raised) == "cipher" and raised.value.__cause__ is None


def test_the_cipher_wraps_the_sealed_bytes() -> None:
    class Xor:
        def encrypt(self, data: bytes) -> bytes:
            return bytes(b ^ 0x5A for b in data)

        def decrypt(self, token: bytes) -> bytes:
            return bytes(b ^ 0x5A for b in token)

    value = seal_record(KEY, ROW, "run", {"text": SECRET_TEXT}, written_at=NOW, expires_at=LATER, cipher=Xor())
    assert SECRET_TEXT.encode() not in value and not value.startswith(b"jr1.")
    assert open_record(KEY, ROW, "run", value, cipher=Xor())[0] == {"text": SECRET_TEXT}


def test_open_record_does_not_judge_expiry() -> None:
    value = seal_record(KEY, ROW, "run", {"x": 1}, written_at=NOW, expires_at=NOW - timedelta(days=1))
    assert open_record(KEY, ROW, "run", value)[1] < NOW  # the store compares, after the MAC


def test_a_mac_valid_envelope_with_another_format_kind_or_key_is_refused() -> None:
    import hmac
    from hashlib import sha256

    def forge(envelope: dict[str, Any], row: str = ROW, kind: str = "run") -> bytes:
        payload = json.dumps(envelope).encode()
        mac = hmac.new(KEY, RUN_FORMAT.encode() + b"\x1f" + row.encode() + b"\x1f" + kind.encode() + b"\x1f" + payload,
                       sha256).hexdigest()  # fmt: skip
        return b"jr1." + mac.encode() + b"." + payload

    good = {"format": RUN_FORMAT, "kind": "run", "key": ROW, "written_at": NOW.isoformat(),
            "expires_at": LATER.isoformat(), "body": {}}  # fmt: skip
    assert open_record(KEY, ROW, "run", forge(good))[0] == {}
    for change, check in (({"format": "jevtools/runs/0"}, "format"), ({"kind": "execution"}, "kind"),
                          ({"key": "run:x:y"}, "key"), ({"expires_at": "tomorrow"}, "expires_at_format"),
                          ({"expires_at": "2026-12-10T10:00:00"}, "expires_at_format"),
                          ({"body": []}, "json")):  # fmt: skip
        with pytest.raises(RunRecordError) as raised:
            open_record(KEY, ROW, "run", forge({**good, **change}))
        assert _check(raised) == check


# -- fidelity ---------------------------------------------------------------------------------------------------------


def test_a_run_round_trips_in_type_and_value() -> None:
    run = _run()
    body = run_document(run, principal=PRINCIPAL)
    back = run_from_document(json.loads(json.dumps(body)), "pnd_0001", principal=PRINCIPAL)
    assert back.restored and back.messages == run.messages and back.observations == run.observations
    assert back.entity_snapshot == run.entity_snapshot
    # the handle field by field: ``==`` also compares private attributes, and a restored handle has no record view
    # until the resuming Agent hides its secrets (DECISIONS "§3.10 / §14 the record documents of a decision without
    # its record view")
    assert back.pending is not None and run.pending is not None
    assert type(back.pending) is Pending and back.pending.model_dump() == run.pending.model_dump()
    assert type(back.observations[0]) is type(run.observations[0])
    assert (back.turn, back.step, back.outcomes, back.contents) == (1, 1, {"tag1": "ok"}, {"tag2"})
    assert "decisions" not in json.dumps(body) and "requester_sha256" not in json.dumps(body)


def test_non_nfc_text_round_trips_unchanged() -> None:
    decomposed = unicodedata.normalize("NFD", "Zürich, Genève")
    run = _run(text=decomposed)
    back = run_from_document(json.loads(json.dumps(run_document(run, principal=PRINCIPAL))), "pnd_0001",
                             principal=PRINCIPAL)  # fmt: skip
    assert back.messages[0].text == decomposed != unicodedata.normalize("NFC", decomposed)


@pytest.mark.parametrize("value", [datetime(2026, 1, 1), ("a", "b"), {"a", "b"}, b"raw", Decimal("1.10"),
                                   math.nan, {1: "x"}, Context()], ids=lambda v: type(v).__name__)  # fmt: skip
def test_a_body_that_does_not_round_trip_is_not_stored(value: Any) -> None:
    run = _run()
    odd = Observation(step=2, tool="search_web", content={"value": value, "note": SECRET_TEXT})
    run.observations.append(odd)
    with pytest.raises(RunStoreError) as raised:
        run_document(run, principal=PRINCIPAL)
    assert "observation step 2" in str(raised.value) and SECRET_TEXT not in str(raised.value)


def test_steps_are_stored_with_redacted_calls() -> None:
    call = ToolCall.build("unlock", {"pin": "4821"}, trace_id="tr_2", secret_paths=[["pin"]])
    run = _run()
    run.steps.append(LoopStep(step=2, outcome="execute", rule="P9", call=call, executed=True, status="ok"))
    body = run_document(run, principal=PRINCIPAL)
    assert "4821" not in json.dumps(body["run"]["steps"])


def test_a_restored_runs_steps_keep_their_arguments_when_it_is_stored_again() -> None:
    """Review of op2/integrate: a step call read back has no record view, and ``redacted()`` of such a call holds no
    argument, so a restored run that paused again stored its earlier steps with ``arguments={}``: after the next
    restore they printed ``0 argument(s) not shown`` and ``LoopResult.executed`` showed calls without arguments. A
    step call without its view is stored as records keep it (its secret paths and the profile's secrets the marker),
    so a second store keeps what the first stored."""
    from jevtools.redact import SECRET_MARKER

    run = _run()
    unlock = ToolCall.build("unlock", {"pin": "4821", "door": "front"}, trace_id="tr_2", secret_paths=[["pin"]])
    run.steps.append(LoopStep(step=2, outcome="execute", rule="P9", call=unlock, executed=True, status="ok"))
    first = json.loads(json.dumps(run_document(run, principal=PRINCIPAL)))
    back = run_from_document(first, "pnd_0001", principal=PRINCIPAL)
    second = json.loads(json.dumps(run_document(back, principal=PRINCIPAL)))
    assert second["run"]["steps"] == first["run"]["steps"]
    again = run_from_document(second, "pnd_0001", principal=PRINCIPAL)
    calls = [s.call for s in again.steps if s.call is not None]
    assert [c.arguments for c in calls] == [{"to": "anna@example.com", "body": "late"},
                                            {"pin": SECRET_MARKER, "door": "front"}]  # fmt: skip
    assert [str(c) for c in calls] == ["send_email(2 argument(s) not shown)", "unlock(2 argument(s) not shown)"]


def test_a_step_call_without_its_view_hides_a_catalog_declared_secret() -> None:
    """Review of op2/integrate (round 3): ``_stored_call`` built its redactor without the catalog, so a host router's
    hand-built step call (no record view) was stored with a secret slot's value in clear when the slot's name is no
    secret name and its value comes from a nested profile field (``default_from: user.office.door``). The run carries
    the pausing router's catalog (never stored), and a step call is stored as the Agent's observation of it records
    it."""
    from jevtools.redact import SECRET_MARKER
    from jevtools.spec.catalog import Catalog

    props = {"door": {"type": "string", "description": "Door",
                      "x-jev": {"kind": "secret", "default_from": "user.office.door"}},
             "note": {"type": "string", "description": "Note"}}  # fmt: skip
    tool = {"type": "function", "function": {"name": "unlock", "description": "Unlock a door.",
            "parameters": {"type": "object", "required": ["door", "note"], "properties": props}}}  # fmt: skip
    run = _run()
    run.base = Context(user={"name": "Sam", "office": {"door": "731942"}})
    run.catalog = Catalog.from_any([tool])
    hand = ToolCall(name="unlock", arguments={"door": "731942", "note": "door 731942 opened"}, id="c1",
                    idempotency_key="k1")  # fmt: skip
    run.steps.append(LoopStep(step=2, outcome="execute", rule="P9", call=hand, executed=True, status="ok"))
    body = json.loads(json.dumps(run_document(run, principal=PRINCIPAL)))
    assert "731942" not in json.dumps(body)
    back = run_from_document(body, "pnd_0001", principal=PRINCIPAL)
    assert back.steps[-1].call is not None
    assert back.steps[-1].call.arguments == {"door": SECRET_MARKER, "note": f"door {SECRET_MARKER} opened"}
    assert back.catalog is None  # never stored


def test_a_run_with_its_own_entity_store_is_stored_as_such() -> None:
    """``own_entities`` says whether the run read and wrote its own entity store (a run another Agent paused), so the
    Agent that stores it again resumes it with one even without its live object."""
    run = _run()
    assert run_from_document(_doc(), "pnd_0001", principal=PRINCIPAL).own_entities is False
    run.entities = EntityStore()
    body = json.loads(json.dumps(run_document(run, principal=PRINCIPAL)))
    assert body["own_entities"] is True
    back = run_from_document(body, "pnd_0001", principal=PRINCIPAL)
    assert back.own_entities is True and back.entities is None  # the resuming Agent builds it from the snapshot
    assert run_document(back, principal=PRINCIPAL)["own_entities"] is True


def test_a_step_call_without_its_view_is_stored_without_a_profile_secret() -> None:
    """A step call built by hand (a host router's decision) is stored with every profile secret the marker."""
    run = _run()
    run.base = Context(user={"name": "Sam", "bank_pin": "975310"})
    hand = ToolCall(name="post_note", arguments={"text": "pin 975310", "to": "ops"}, id="c1", idempotency_key="k1")
    run.steps.append(LoopStep(step=2, outcome="execute", rule="P9", call=hand, executed=True, status="ok"))
    steps = run_document(run, principal=PRINCIPAL)["run"]["steps"]
    assert "975310" not in json.dumps(steps) and steps[1]["call"]["arguments"]["to"] == "ops"


# -- decode invariants under a valid MAC ----------------------------------------------------------------------------


def _doc() -> dict[str, Any]:
    return json.loads(json.dumps(run_document(_run(), principal=PRINCIPAL)))


def _edit(path: str, value: Any) -> dict[str, Any]:
    doc = _doc()
    target: Any = doc
    keys = path.split(".")
    for key in keys[:-1]:
        target = target[int(key)] if isinstance(target, list) else target[key]
    last = keys[-1]
    if isinstance(target, list):
        target[int(last)] = value
    else:
        target[last] = value
    return doc


@pytest.mark.parametrize(
    "path, value",
    [
        ("run.observations.0.doc.items.0.channel", "user"),
        ("entities.0.channel", "user"),
        ("run.outcomes", {"t": "maybe"}),
        ("run.step", -1),
        ("run.turn", True),
        ("run.observations.0.class", "Turn"),
        ("run.messages.0.role", "wizard"),
        ("run.messages.0.extra", "x"),
        ("pending.pending_id", "pnd_9999"),
        ("pending_id", "pnd_9999"),
        ("principal", "someone-else"),
        ("entity_ids", []),
        ("state", "claimed"),
        ("host", {"trusted_tools": []}),
        ("pending_call_shown", "not a mapping"),
        ("own_entities", "yes"),
        ("own_entities", None),
    ],
)
def test_a_sealed_record_breaking_a_decode_invariant_is_refused(path: str, value: Any) -> None:
    doc = _edit(path, value)
    with pytest.raises(RunRecordError) as raised:
        run_from_document(doc, "pnd_0001", principal=PRINCIPAL)
    assert str(raised.value).startswith(ROW) or "observations" in str(raised.value)
    assert SECRET_TEXT not in str(raised.value)


def test_a_restored_call_keeps_its_outward_view() -> None:
    call = ToolCall.build("close_ticket", {"ticket": "sk-live-Q8vR2mXp7LtZ"}, trace_id="tr_3",
                          shown={"ticket": "‹secret›"})  # fmt: skip
    run = _run()
    run.pending = run.pending.model_copy(update={"call": call})  # type: ignore[union-attr]
    back = run_from_document(json.loads(json.dumps(run_document(run, principal=PRINCIPAL))), "pnd_0001",
                             principal=PRINCIPAL)  # fmt: skip
    assert back.pending is not None and back.pending.call is not None
    assert back.pending.call.arguments == {"ticket": "sk-live-Q8vR2mXp7LtZ"}
    assert "sk-live" not in repr(back.pending.call) and "sk-live" not in str(back.pending.call)


# -- ledger rows ------------------------------------------------------------------------------------------------------


def test_a_done_row_replays_its_observation_and_names_its_principal() -> None:
    observation = ingest_observation({"city": "Zurich"}, "get_weather", 1)
    body = json.loads(json.dumps(done_document(PRINCIPAL, "idem_1", "tok", "get_weather", observation, NOW)))
    entry = execution_entry(body, principal=PRINCIPAL, key="idem_1")
    assert entry.state == "done" and entry.observation == observation
    with pytest.raises(RunRecordError):
        execution_entry(body, principal="another", key="idem_1")
    with pytest.raises(RunRecordError):
        execution_entry({**body, "state": "weird"}, principal=PRINCIPAL, key="idem_1")


def test_an_observation_that_would_not_replay_as_itself_is_refused() -> None:
    odd = ingest_observation({"city": "Zurich"}, "get_weather", 1).model_copy(update={"content": ("a", "b")})
    with pytest.raises(RunStoreError, match="observation step 1 content"):
        observation_document(odd)
    with pytest.raises(RunRecordError):
        execution_entry({"state": "done", "principal": PRINCIPAL, "key": "k", "observation": {"class": "Turn"}},
                        principal=PRINCIPAL, key="k")  # fmt: skip
    assert Channel.TOOL_OUTPUT.value == "tool_output"
