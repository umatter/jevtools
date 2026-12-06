"""The test-double cap (DECISIONS "Remaining safety and usability fixes"): a Router with ``test_double_cap=True``
never executes a non-read call on a test-double backend (LexicalSimulator, ScriptedBackend, OracleBackend) without
the user's confirmation; it shows the call as a confirm card instead (rule ``P9.<tier>.test_double``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jevtools.adapters._router import derive_router
from jevtools.backends.base import is_test_double
from jevtools.backends.cassette import Cassette
from jevtools.backends.http import HTTPBackend
from jevtools.backends.scripted import ScriptedBackend
from jevtools.backends.simulator import LexicalSimulator
from jevtools.bench.oracle import OracleBackend
from jevtools.demo.scenario import demo_router
from jevtools.policy import TIER_BANDS, Outcome, Policy
from jevtools.trace import verify
from tests.scenario import scripts
from tests.scenario.fixtures import scenario_messages
from tests.scenario.support import decide, verified

SURE_EMAIL: dict[str, Any] = {
    **scripts.R2,
    "send_email.to": {scripts.KELLER: 0.99, scripts.ROSSI: 0.005, "NONE_OF_THESE": 0.005},
    "send_email.to.present": 0.99,
    "send_email.subject.accept.0": 0.99,
    "send_email.body.accept.0": 0.99,
}
"""R2 with every slot near-certain: C = 0.89 clears the external execute threshold (0.80)."""


class LiveLike(ScriptedBackend):
    """A scripted backend that does not declare itself a test double (stands in for a real Jev backend)."""

    test_double = False


def test_the_test_doubles_say_so() -> None:
    assert is_test_double(LexicalSimulator()) and is_test_double(ScriptedBackend())
    assert OracleBackend.test_double is True
    assert not is_test_double(HTTPBackend.typesafe("key")) and not is_test_double(LiveLike())
    assert not is_test_double(object())  # a custom backend that says nothing is taken as real


def test_a_cassette_is_a_test_double_only_when_what_it_replays_was_one(tmp_path: Path) -> None:
    assert is_test_double(Cassette(tmp_path / "a.jsonl", "record", LexicalSimulator()))
    assert not is_test_double(Cassette(tmp_path / "b.jsonl", "record", LiveLike()))
    replay = Cassette(tmp_path / "c.jsonl", "replay", name="simulator", model="lexical-simulator")
    assert is_test_double(replay)
    assert not is_test_double(Cassette(tmp_path / "d.jsonl", "replay", name="typesafe", model="m"))


def test_without_the_cap_a_test_double_still_executes() -> None:
    """Library default: examples and tests on the simulator or a script keep executing."""
    _, _, d = decide(SURE_EMAIL, scripts.R2_REQUEST, history=True)
    assert (d.outcome, d.rule) == (Outcome.EXECUTE, "P9.external.execute")


def test_the_cap_turns_a_non_read_execute_into_a_confirm_card() -> None:
    router, backend, d = decide(SURE_EMAIL, scripts.R2_REQUEST, history=True, test_double_cap=True)
    assert (d.outcome, d.rule) == (Outcome.CONFIRM, "P9.external.test_double") and d.tool_calls == []
    assert "test_double" in TIER_BANDS and d.trace.outcome["caps"] == ["test_double"]
    assert d.prompt is not None and [o.id for o in d.prompt.options][0] == "ok"
    verified(d, router, scripts.R2_REQUEST, history=True)  # jt.verify accepts the cap
    done = router.resume(d.pending_id or "", selection="ok")  # the user's click is the confirmation
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.external.confirmed") and len(backend.requests) == 1


def test_the_cap_leaves_reads_and_real_backends_alone() -> None:
    _, _, read = decide(scripts.R1, scripts.R1_REQUEST, test_double_cap=True)
    assert (read.outcome, read.rule) == (Outcome.EXECUTE, "P9.read.execute")
    router = demo_router(LiveLike(SURE_EMAIL, model="~typesafe/jev-latest"), test_double_cap=True)
    d = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert (d.outcome, d.rule) == (Outcome.EXECUTE, "P9.external.execute")


def test_derived_routers_keep_the_cap() -> None:
    router, _, _ = decide(scripts.R1, scripts.R1_REQUEST, test_double_cap=True)
    assert derive_router(router, router.catalog).test_double_cap is True


# A card's confirmation counts only for the call it showed, and on a test double only when the user clicked it.

SEND_REPLY = {"Send": 0.9, "OTHER": 0.05, "CANCEL": 0.05}


def _swap(req: Any) -> Any:
    """First round: Keller, near-certain. The resume round reads the reply as ``Send`` but re-elects Rossi."""
    if "reply" in req.questions:
        to = {scripts.ROSSI: 0.99, scripts.KELLER: 0.005, "NONE_OF_THESE": 0.005}
        return {**SURE_EMAIL, "send_email.to": to, "reply": SEND_REPLY}
    return SURE_EMAIL


def _confirm_by_text(req: Any) -> Any:
    """First round as SURE_EMAIL; the resume round reads the reply as ``Send`` and keeps every argument."""
    return {**SURE_EMAIL, "reply": SEND_REPLY} if "reply" in req.questions else SURE_EMAIL


def test_a_confirmation_never_lets_a_different_call_through_the_cap() -> None:
    for reply in ("yes please go ahead", "hmm, actually make that the other one"):
        router, _, d = decide(_swap, scripts.R2_REQUEST, history=True, test_double_cap=True)
        assert d.rule == "P9.external.test_double" and d.call is not None
        assert d.call.arguments["to"] == "anna.keller@acme.com"
        r = router.resume(d.pending_id or "", reply=reply)
        assert r.outcome is not Outcome.EXECUTE and r.tool_calls == [], (reply, r.rule)
        assert (r.outcome, r.rule) == (Outcome.CONFIRM, "P9.external.test_double")
        assert r.call is not None and r.call.arguments["to"] == "anna.rossi@gmail.com"  # a fresh card for the new call


def test_on_a_test_double_a_free_text_confirmation_shows_the_card_again() -> None:
    """The test double's reading of free text is not the user's click: the same call comes back as a card."""
    router, backend, d = decide(_confirm_by_text, scripts.R2_REQUEST, history=True, test_double_cap=True)
    r = router.resume(d.pending_id or "", reply="sure, go ahead with that")
    assert (r.outcome, r.rule) == (Outcome.CONFIRM, "P9.external.test_double") and r.tool_calls == []
    assert r.call is not None and d.call is not None and r.call.arguments == d.call.arguments
    report = verify(r.trace)  # hashes, composition and policy: jt.verify accepts the re-issued card
    assert report.ok and r.trace.policy_input["confirmed"] is True, report.failures
    done = router.resume(r.pending_id or "", selection="ok")
    assert (done.outcome, done.rule) == (Outcome.EXECUTE, "P9.external.confirmed") and len(backend.requests) == 2


def test_a_free_text_confirmation_still_executes_on_a_real_backend() -> None:
    """The cap leaves a real backend's reading of a reply alone. A critical card needs a click whatever the backend
    (DECISIONS "§3.8.5 a critical card needs a click"), so this runs where the operator lets a reply confirm one."""

    def script(req: Any) -> Any:
        confirm = {"Confirm": 0.95, "OTHER": 0.03, "CANCEL": 0.02}
        return {**scripts.R3, "reply": confirm} if "reply" in req.questions else scripts.R3

    opted = Policy.from_dict({"tiers": {"critical": {"reply_confirms": True}}})
    router = demo_router(LiveLike(script, model="~typesafe/jev-latest"), test_double_cap=True, policy=opted)
    d = router.decide(scenario_messages(scripts.R3_REQUEST))
    assert d.outcome is Outcome.CONFIRM and d.rule != "P9.critical.test_double"
    r = router.resume(d.pending_id or "", reply="yes please go ahead")
    assert (r.outcome, r.rule) == (Outcome.EXECUTE, "P9.critical.confirmed")
    # an external card: a reply still confirms it by default
    r2 = demo_router(LiveLike(lambda req: {**scripts.R2, "reply": SEND_REPLY} if "reply" in req.questions
                              else scripts.R2, model="~typesafe/jev-latest"), test_double_cap=True)  # fmt: skip
    card = r2.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert card.outcome is Outcome.CONFIRM and card.pending_id is not None
    sent = r2.resume(card.pending_id, reply="sure, go ahead with that")
    assert (sent.outcome, sent.rule) == (Outcome.EXECUTE, "P9.external.confirmed")


def test_the_simulator_never_confirms_a_capped_card_from_free_text() -> None:
    replies = ("send it now? hmm, let me think", "please send it now... just kidding", "Send, but to Anna Rossi",
               "Send it with subject Running late")  # fmt: skip
    for reply in replies:
        router = demo_router(LexicalSimulator(), test_double_cap=True)
        d = router.decide([{"role": "user", "content": "Email anna.keller@acme.com that I am late"}])
        assert d.rule == "P9.external.test_double", d.rule
        r = router.resume(d.pending_id or "", reply=reply)
        assert r.outcome is not Outcome.EXECUTE and r.tool_calls == [], (reply, r.rule)


def test_a_shadow_sample_is_skipped_only_for_the_confirmed_call() -> None:
    """Shadow sampling (``shadow_share``) skips a decision only when its call is the one the user confirmed, not
    whenever some call was confirmed: a re-decoded call nobody saw is sampled like any other execute."""
    router = demo_router(LiveLike(_swap, model="~typesafe/jev-latest"), policy=Policy(shadow_share=1.0))
    d = router.decide(scenario_messages(scripts.R2_REQUEST, history=True))
    assert d.outcome is Outcome.CONFIRM and d.trace.outcome["caps"] == ["shadow"]
    r = router.resume(d.pending_id or "", reply="yes please go ahead")
    assert r.outcome is Outcome.CONFIRM and r.tool_calls == [] and "shadow" in r.trace.outcome["caps"]
    assert r.call is not None and r.call.arguments["to"] == "anna.rossi@gmail.com"
