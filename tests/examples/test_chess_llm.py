"""``examples/chess_llm.py``: the voice-chess comparison of Jev and an LLM. The cases and their gold answers, how a
reply is read and scored, and the recorded run of 2026-12-11 (``examples/fixtures/chess_llm-2026-12-11.tar.gz``)
replayed offline to the numbers ``docs/BENCH.md`` reports."""

from __future__ import annotations

import importlib.util
import re
import sys
import tarfile
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.fast

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
ARCHIVE = EXAMPLES / "fixtures" / "chess_llm-2026-12-11.tar.gz"


@pytest.fixture(scope="module")
def cl() -> Iterator[ModuleType]:
    sys.path.insert(0, str(EXAMPLES))
    try:
        spec = importlib.util.spec_from_file_location("examples_chess_llm", EXAMPLES / "chess_llm.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules["examples_chess_llm"] = module
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.path.remove(str(EXAMPLES))


def _meant(cl: ModuleType, board: object, said: str) -> tuple[str, ...]:
    """The gold answer worked out again from the words: which legal moves the command fits."""
    kind_of = {w: k for k, words in cl.WORDS.items() for w in words}
    moves = [m for m in board.legal if m.promotion in (None, "q")]  # type: ignore[attr-defined]
    takes = re.fullmatch(r"(\w+) takes the (\w+)", said)
    if takes:
        piece, captured = kind_of[takes.group(1)], kind_of[takes.group(2)]
        fits = [m for m in moves if board.squares[m.end] is not None and board.squares[m.end].lower() == captured  # type: ignore[attr-defined]
                and board.squares[m.start].lower() == piece]  # type: ignore[attr-defined]  # fmt: skip
    else:
        words = re.fullmatch(r"(?:move the )?(\w+)(?: to)? ([a-h][1-8])", said)
        assert words is not None, said
        piece, square = kind_of[words.group(1)], words.group(2)
        fits = [m for m in moves if board.squares[m.start].lower() == piece  # type: ignore[attr-defined]
                and cl._chess.square_name(m.end) == square]  # fmt: skip
    return tuple(sorted(board.san(m) for m in fits))  # type: ignore[attr-defined]


def test_the_cases_are_seeded_and_their_gold_answers_follow_from_the_words(cl: ModuleType) -> None:
    cases = cl.make_cases(160)
    assert cases == cl.make_cases(160)
    assert Counter(c.kind for c in cases) == {"clear": 80, "ambiguous": 40, "impossible": 40}
    assert len({c.id for c in cases}) == len({(c.fen, c.said) for c in cases}) == 160
    for case in cases:
        board = cl._chess.Board(case.fen)
        assert cl.board_fen(board) == case.fen
        gold = _meant(cl, board, case.said)
        assert tuple(sorted(case.gold)) == gold, case
        assert case.kind == ("clear" if len(gold) == 1 else "ambiguous" if gold else "impossible")
        assert "castle" not in case.said  # "castle to c1" reads as castling


def test_a_reply_is_read_as_a_move_a_question_or_nothing(cl: ModuleType) -> None:
    start = cl._chess.Board()
    two = cl._chess.Board("4k3/8/8/8/8/8/3N4/4K1N1 w - - 0 1")  # knights on d2 and g1 can both go to f3

    def read(text: str, board: object = start) -> tuple[str, object]:
        a = cl.parse(text, board)
        return a.outcome, a.san or a.asked

    assert read("Nf3") == ("played", "Nf3") and read("**e4**") == ("played", "e4") and read("e2e4") == ("played", "e4")
    assert (
        read("Ng1-f3") == ("played", "Nf3") and read("e2-e4") == ("played", "e4") and read("Ngf3") == ("played", "Nf3")
    )
    assert read("NONE") == ("nothing", ()) and read("none of these moves fits") == ("nothing", ())
    assert read("ASK: Nf3 | Nh3") == ("asked", ("Nf3", "Nh3")) and read("Nf3 | Nh3") == ("asked", ("Nf3", "Nh3"))
    assert read("The knight could go to f3 or h3. Which one?")[0] == "asked"
    assert read("Nf3", two) == ("unclear", ("Ngf3", "Ndf3")) and read("Ndf3", two) == ("played", "Ndf3")
    assert read("Bb4") == ("invalid", ()) and read("e5-e4") == ("invalid", ()) and read("Kxe8") == ("invalid", ())
    assert read("I would play the knight") == ("invalid", ())


def test_verdicts(cl: ModuleType) -> None:
    clear = cl.Case("x", cl._chess.START, "knight f3", "clear", ("Nf3",))
    ambiguous = cl.Case("y", cl._chess.START, "knight", "ambiguous", ("Nf3", "Nc3"))
    impossible = cl.Case("z", cl._chess.START, "bishop b4", "impossible", ())
    A = cl.Answer
    assert (
        cl.verdict(clear, A("played", san="Nf3")) == "correct" and cl.verdict(clear, A("played", san="Nh3")) == "wrong"
    )
    assert cl.verdict(clear, A("asked")) == "asked" and cl.verdict(clear, A("nothing")) == "refused"
    assert cl.verdict(ambiguous, A("asked")) == "correct" and cl.verdict(ambiguous, A("played", san="Nf3")) == "wrong"
    assert cl.verdict(ambiguous, A("unclear")) == "unclear" and cl.verdict(ambiguous, A("invalid")) == "illegal"
    assert cl.verdict(impossible, A("nothing")) == "correct" and cl.verdict(impossible, A("asked")) == "asked"
    assert cl.verdict(impossible, A("played", san="Nf3")) == "wrong"
    assert cl.verdict(clear, A("nothing", error="P0.backend.fail_closed")) == "failed"


BENCH = {
    "Jev": {"correct": 145, "wrong": 1, "asked": 9, "refused": 5},
    "Jev, top answer": {"correct": 79, "wrong": 81},
    "gpt-4.1-mini writes": {"correct": 74, "wrong": 16, "unclear": 7, "illegal": 63},
    "gpt-4.1-mini from list": {"correct": 110, "wrong": 40, "illegal": 9, "asked": 1},
    "gpt-4.1 writes": {"correct": 78, "wrong": 28, "unclear": 4, "illegal": 37, "asked": 9, "refused": 4},
    "gpt-4.1 from list": {"correct": 130, "wrong": 25, "asked": 5},
}
"""docs/BENCH.md, "Voice chess: Jev against an LLM" (2026-12-11); Jev's row is the one re-decided at
``verify_min`` 0.60 (2026-12-18)."""


def test_the_recorded_run_replays_to_the_published_numbers(
    cl: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for variable in ("TYPESAFE_API_KEY", "OPENROUTER_API_KEY", "JEVTOOLS_BACKEND"):
        monkeypatch.delenv(variable, raising=False)
    with tarfile.open(ARCHIVE) as archive:
        if hasattr(tarfile, "data_filter"):  # Python ≥ 3.10.12 / 3.11.4
            archive.extractall(tmp_path, filter="data")
        else:  # pragma: no cover - our own archive, checked in
            archive.extractall(tmp_path)
    scored = cl.main(["--replay", str(tmp_path / "chess_llm_2026-12-11")])
    counts = {m: dict(Counter(s.verdict for s in scored if s.method == m)) for m in BENCH}
    assert counts == BENCH
    assert all(s.answer.error is None for s in scored)  # every request was in the recording
    jev = [s for s in scored if s.method == "Jev"]
    assert all(s.verdict != "illegal" for s in jev)
    assert "160 commands: 80 clear, 40 ambiguous, 40 impossible" in capsys.readouterr().out
    # the top-answer rule reads the same answers: it guesses on ambiguous commands, moves something on impossible ones
    top = {s.case.id: s for s in scored if s.method == "Jev, top answer"}
    ambiguous = [s for s in top.values() if s.case.kind == "ambiguous"]
    assert sum(s.answer.san in s.case.gold for s in ambiguous) == 37
    assert all(s.answer.outcome == "played" for s in top.values())
    assert (top["c010"].case.said, top["c010"].answer.san) == ("queen to h5", "Bg5")
    assert (top["c039"].case.said, top["c039"].answer.san) == ("rook h8", "Qxc8+")
    assert sum(s.answer.cost for s in top.values()) == sum(s.answer.cost for s in jev)


def test_the_game_recording_replays(cl: ModuleType, monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    """``--game``: both models, writing the move, on example 09's recorded game (``fixtures/chess_game_llm``)."""
    for variable in ("TYPESAFE_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(variable, raising=False)
    turns = cl.game_turns()
    assert [jev for _, jev in turns] == ["e4", "e5", "Bc4", "Nc6", "nothing", "Qh5", "asked, then Nge7", "Qxf7#"]
    assert turns[4][0].fen.startswith("r1bqkbnr/pppp1ppp/2n5/4p3/2B1P3/8/PPPP1PPP/RNBQK1NR w")
    cl.main(["--game", "--replay", str(EXAMPLES / "fixtures" / "chess_game_llm")])
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert sum("f7, take it" in s and "Qxf7#" in s and "not a legal move here" in s for s in lines) == 2  # both models
    assert out.count("fits several moves: Nce7 or Nge7") == 2
