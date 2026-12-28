"""``shapes.same_name``: a menu when another record has the elected one's name apart from numbers the request does
not tell apart (§3.8.3; DECISIONS "Several fitting records")."""

from __future__ import annotations

from typing import Any

from jevtools.bench.app.runner import _oracle_router, heldout_dir, load_domain
from jevtools.candidates import Candidate, Channel, Pool
from jevtools.kinds.ref import same_name
from jevtools.policy import SAME_NAME_FLAG, Outcome, Policy, PolicyInput, SlotState, Tier, evaluate
from jevtools.sources.files import FileIndex
from jevtools.sources.registry import Registry

WEEKLY = [
    "reports/weekly/2026-09-04_weekly_report.md",
    "reports/weekly/2026-09-11_weekly_report.md",
    "reports/weekly/2026-09-18_weekly_report.md",
    "reports/weekly/agenda_1.md",
]
DECKS = ["board/2025-Q1_board_deck.pptx", "board/2026-Q1_board_deck.pptx", "board/2026-Q2_board_deck.pptx"]


def file_pool(index: FileIndex, request: str) -> Pool:
    hits = enumerate(index.search(request), start=1)
    return Pool(
        tool="read_file", path=("path",), kind="ref", candidates=[index.candidate(i, s, t, r) for r, (i, s, t) in hits]
    )


def row(registry: Registry, values: dict[str, Any], anchor: str) -> Candidate:
    return Candidate(value=values[registry.key], channel=Channel.REGISTRY, attrs=registry.attrs_of(values),
                     prov={"source": registry.name, "key": values[registry.key], "anchor": anchor, "match": "bm25",
                           "score": 0.8})  # fmt: skip


def test_dated_versions_of_one_file_fit_alike() -> None:
    files = FileIndex("files", WEEKLY)
    pool = file_pool(files, "Show me the weekly report")
    newest = "reports/weekly/2026-09-18_weekly_report.md"
    assert same_name(newest, pool, "Show me the weekly report", {"files": files})
    assert not same_name(newest, pool, "Show me the weekly report of 2026-09-18", {"files": files})
    assert not same_name("reports/weekly/agenda_1.md", pool, "Show me the weekly agenda", {"files": files})


def test_a_number_the_request_says_separates_unless_the_rival_has_it_too() -> None:
    files = FileIndex("files", DECKS)
    q2 = "Open the Q2 board deck"
    assert not same_name("board/2026-Q2_board_deck.pptx", file_pool(files, q2), q2, {"files": files})
    q1 = "Open the Q1 board deck"  # 2025 and 2026 both have a Q1 deck
    assert same_name("board/2026-Q1_board_deck.pptx", file_pool(files, q1), q1, {"files": files})


def test_names_that_differ_by_a_word_are_left_to_jev() -> None:
    deals = Registry("deals", [], key="id", label="{id} {name}", match=["id", "name", "company"])
    pilot = row(deals, {"id": "D-1003", "name": "Globex pilot", "company": "Globex"}, "Globex pilot")
    extension = row(deals, {"id": "D-1201", "name": "Globex pilot extension", "company": "Globex"}, "Globex pilot")
    pool = Pool(tool="get_deal", path=("deal_id",), kind="ref", candidates=[pilot, extension])
    assert not same_name("D-1003", pool, "Show me the Globex pilot deal", {"deals": deals})


def test_words_in_other_fields_and_spelled_out_numbers_separate() -> None:
    tickets = Registry("tickets", [], key="id", label="{id} {title}", match=["id", "title", "requester"])
    julia = row(tickets, {"id": "INC-1", "title": "Outlook keeps asking", "requester": "Julia Arnold"}, "Outlook")
    felix = row(tickets, {"id": "INC-2", "title": "Outlook keeps asking", "requester": "Felix Arnold"}, "Outlook")
    pool = Pool(tool="get_ticket", path=("ticket_id",), kind="ref", candidates=[julia, felix])
    sources = {"tickets": tickets}
    assert not same_name("INC-1", pool, "Show me Julia Arnold's Outlook keeps asking ticket", sources)
    assert same_name("INC-1", pool, "Show me the Outlook keeps asking ticket", sources)
    datasets = Registry("datasets", [], key="id", label="{name} ({rows} rows)", match=["name", "description"])
    waves = [row(datasets, {"id": f"ds_{n}", "name": f"survey_2024_wave{n}", "description": "Household survey"},
                 "household survey") for n in (1, 2)]  # fmt: skip
    pool = Pool(tool="summarize_dataset", path=("dataset_id",), kind="ref", candidates=waves)
    assert not same_name("ds_2", pool, "Summarize wave 2 of the household survey", {"datasets": datasets})
    assert same_name("ds_2", pool, "Summarize the household survey", {"datasets": datasets})


def test_the_flag_gives_a_menu_only_on_the_tiers_listed() -> None:
    def outcome(tier: Tier, policy: Policy) -> tuple[Outcome, str | None]:
        slot = SlotState(name="path", factor=0.95, top=[0.95], flags=[SAME_NAME_FLAG], channel="registry")
        inp = PolicyInput(tools={"read_file": 0.97}, chosen="read_file", tier=tier, slots=[slot], C=0.95,
                          authorized=0.99)  # fmt: skip
        result = evaluate(inp, policy)
        return result.outcome, result.reason

    assert outcome(Tier.READ, Policy()) == (Outcome.CLARIFY, "same_name")
    assert outcome(Tier.READ, Policy.from_dict({"shapes": {"same_name": []}}))[0] is Outcome.EXECUTE


def flagged(decision: Any) -> list[str]:
    return [s["name"] for s in decision.trace.policy_input["slots"] if SAME_NAME_FLAG in s["flags"]]


def test_two_waves_of_one_survey_get_a_menu_a_named_deck_does_not() -> None:
    survey = next(c for c in load_domain("research") if c.id == "rs-04")  # "income from the household survey"
    on = _oracle_router(survey, removed=False).decide(survey.messages)
    assert on.outcome is Outcome.CLARIFY and flagged(on) == ["dataset_id"]  # survey_2024_wave1, survey_2024_wave2
    off = _oracle_router(survey, removed=False, policy=Policy.from_dict({"shapes": {"same_name": []}}))
    assert off.decide(survey.messages).outcome is Outcome.EXECUTE
    deck = next(c for c in load_domain("workspace", heldout_dir()) if c.id == "h-ws-001")  # "Open the Q1 board deck"
    named = _oracle_router(deck, removed=False).decide(deck.messages)
    assert named.outcome is Outcome.EXECUTE and not flagged(named)
