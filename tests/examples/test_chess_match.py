"""``examples/chess_match.py`` and ``chess_quality.py``: games between Jev, LLMs and Stockfish. The rules that end a
game, the scoring and the PGN with stub players (no network, no Stockfish); the published games of 2026-12-11 checked
move by move against docs/BENCH.md, and their move quality recomputed from the kept evaluations."""

from __future__ import annotations

import importlib.util
import json
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.fast

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


@pytest.fixture(scope="module")
def cm() -> Iterator[ModuleType]:
    sys.path.insert(0, str(EXAMPLES))
    try:
        spec = importlib.util.spec_from_file_location("examples_chess_match", EXAMPLES / "chess_match.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules["examples_chess_match"] = module
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.path.remove(str(EXAMPLES))


class Scripted:
    """Plays the given UCI moves in order, then the first legal move."""

    def __init__(self, cm: ModuleType, name: str, moves: Sequence[str] = ()) -> None:
        self.cm, self.name, self.moves = cm, name, list(moves)

    def choose(self, board: Any, history: Sequence[str], game_id: str) -> Any:
        move = board.find(self.moves.pop(0)) if self.moves else board.legal[0]
        assert move is not None
        return self.cm.Move(board.san(move), move.uci)


def test_checkmate_ends_the_game_and_the_pgn_says_so(cm: ModuleType) -> None:
    white = Scripted(cm, "W", ["d1h5", "h5f7"])  # after the Italian opening: Qh5, Qxf7#
    black = Scripted(cm, "B", ["g8f6"])
    game, opening = cm.play(cm.Game("g1", "W", "B", "Italian Game"), white, black, ["e2e4", "e7e5", "f1c4", "b8c6"], 40)
    assert (game.result, game.reason, game.adjudicated) == ("1-0", "checkmate", False)
    assert [m.san for m in game.moves] == ["Qh5", "Nf6", "Qxf7#"] and game.white_first
    pgn = game.pgn(opening)
    assert '[Result "1-0"]' in pgn and "1. e4 e5 2. Bc4 Nc6 3. Qh5 Nf6 4. Qxf7# 1-0" in pgn


def test_threefold_repetition_is_a_draw(cm: ModuleType) -> None:
    shuffle = ["g1f3", "f3g1"] * 3
    white = Scripted(cm, "W", shuffle)
    black = Scripted(cm, "B", ["g8f6", "f6g8"] * 3)
    game, _ = cm.play(cm.Game("g2", "W", "B", "-"), white, black, [], 40)
    assert (game.result, game.reason) == ("1/2-1/2", "threefold repetition") and len(game.moves) == 8


def test_the_ply_cap_adjudicates_on_material(cm: ModuleType) -> None:
    white = Scripted(cm, "W", ["d1h5", "h5f7"])  # wins a pawn (f7), not mate: Black's king is not boxed in
    black = Scripted(cm, "B", ["a7a6", "e8e7"])
    game, _ = cm.play(cm.Game("g3", "W", "B", "-"), white, black, ["e2e4", "e7e5"], 2)
    assert game.adjudicated and game.result == "1/2-1/2" and game.reason == "2 plies, material +0"


def test_insufficient_material_and_material(cm: ModuleType) -> None:
    board = cm._chess.Board("8/8/8/4k3/8/8/8/4KB2 w - - 0 1")
    assert cm._insufficient(board)
    assert not cm._insufficient(cm._chess.Board("8/8/8/4k3/8/8/8/4KR2 w - - 0 1"))
    assert cm.material(cm._chess.Board()) == 0 and cm.material(cm._chess.Board("4k3/8/8/8/8/8/8/3QK3 w - - 0 1")) == 9


def test_score_and_report(cm: ModuleType) -> None:
    games = [cm.Game("1", "A", "B", "x", result="1-0"), cm.Game("2", "B", "A", "x", result="1/2-1/2"),
             cm.Game("3", "B", "A", "x", result="1-0")]  # fmt: skip
    assert cm.score(games, "A") == 1.5 and cm.score(games, "B") == 1.5
    text = cm.report(games)
    assert "A 1.5 – 1.5 B" in text and "A won 1, B won 1, 1 drawn" in text


def test_the_position_text_both_players_get(cm: ModuleType) -> None:
    board = cm._chess.Board()
    text = cm.position_text(board, [])
    assert "playing chess as White" in text and "Moves so far: (none)" in text and "FEN: rnbqkbnr/" in text
    assert cm.movetext(["e4", "e5", "Nf3"]) == "1. e4 e5 2. Nf3"


FIXTURES = EXAMPLES / "fixtures"
PGNS = [FIXTURES / "chess_match-2026-12-11.pgn", FIXTURES / "chess_match_stockfish-2026-12-11.pgn"]
EVALS = FIXTURES / "chess_match-2026-12-11.evals.json"
SF = "stockfish-elo1320"
BENCH = {
    ("Jev", "gpt-4.1-mini"): (6.5, 9.5, 2, 5, 9),
    ("Jev", "gpt-4.1"): (6.5, 9.5, 1, 4, 11),
    ("gpt-4.1", "gpt-4.1-mini"): (8.0, 8.0, 4, 4, 8),
    ("Jev", SF): (0.5, 15.5, 0, 15, 1),
    ("gpt-4.1", SF): (0.5, 15.5, 0, 15, 1),
    ("gpt-4.1-mini", SF): (0.0, 16.0, 0, 16, 0),
}
"""docs/BENCH.md, "Voice chess: who plays better?": points, points, wins, wins, draws."""
QUALITY = {"Jev": (1422, 91.1, 10.8, 126.1), "gpt-4.1": (1538, 95.7, 10.6, 146.4),
           "gpt-4.1-mini": (1544, 105.1, 12.5, 136.5), SF: (872, 31.1, 1.6, 40.1)}  # fmt: skip
"""docs/BENCH.md: moves, ACPL, blunders (%), ACPL in open positions."""


@pytest.fixture(scope="module")
def cq(cm: ModuleType) -> Iterator[ModuleType]:
    sys.path.insert(0, str(EXAMPLES))
    try:
        import chess_quality

        yield chess_quality
    finally:
        sys.path.remove(str(EXAMPLES))


def test_the_published_games_are_legal_and_score_as_reported(cm: ModuleType, cq: ModuleType) -> None:
    games = [g for path in PGNS for g in cq.read_pgn(path.read_text(encoding="utf-8"))]
    assert len(games) == 96
    found = []
    for tags, sans in games:
        boards = cq.positions(sans)  # every move legal
        board, seen = boards[-1], Counter(cm._key(b) for b in boards)
        ending = tags["Termination"]
        if ending == "checkmate":
            assert board.outcome() == "checkmate" and tags["Result"] == ("0-1" if board.white else "1-0")
        elif ending == "threefold repetition":
            assert max(seen.values()) >= 3 and tags["Result"] == "1/2-1/2"
        elif ending == "insufficient material":
            assert cm._insufficient(board)
        found.append(cm.Game(tags["Round"], tags["White"], tags["Black"], tags["Opening"], result=tags["Result"]))
    for (a, b), (pa, pb, wa, wb, draws) in BENCH.items():
        mine = [g for g in found if {g.white, g.black} == {a, b}]
        assert (cm.score(mine, a), cm.score(mine, b)) == (pa, pb)
        assert sum(g.result == "1/2-1/2" for g in mine) == draws and len(mine) == 16
        assert sum((g.result == "1-0") == (g.white == a) for g in mine if g.result != "1/2-1/2") == wa
        assert sum((g.result == "1-0") == (g.white == b) for g in mine if g.result != "1/2-1/2") == wb


def test_move_quality_recomputes_from_the_kept_evaluations(cq: ModuleType) -> None:
    games = [g for path in PGNS for g in cq.read_pgn(path.read_text(encoding="utf-8"))]
    kept = json.loads(EVALS.read_text(encoding="utf-8"))
    assert kept["depth"] == 14 and len(kept["games"]) == 96
    result = cq.score(games, kept["games"])
    for name, (moves, acpl, blunders, acpl_open) in QUALITY.items():
        q = result[name]
        assert q.moves == moves
        assert round(q.loss / q.moves, 1) == acpl and round(100 * q.blunders / q.moves, 1) == blunders
        assert round(q.open_loss / q.open_moves, 1) == acpl_open


def test_a_move_loss_is_what_the_mover_gave_away(cq: ModuleType) -> None:
    """Before: +50 for the mover; after: +250 for the opponent (-250 for the mover), so the move cost 300."""
    tags = {"Round": "r", "White": "W", "Black": "B", "Opening": "Italian Game"}
    sans = ["e4", "e5", "Nf3", "Nc6", "Bc4", "Qh4"]
    evals = [{"round": "r", "from": 5, "evals": [50, 250], "best": ["g8f6", None]}]
    q = cq.score([(tags, sans)], evals)["B"]
    assert (q.moves, q.loss, q.mistakes, q.blunders, q.best, q.open_moves) == (1, 300, 1, 1, 0, 1)


def test_stockfish_moves_replay_from_the_recording(cm: ModuleType, tmp_path: Path) -> None:
    recording = tmp_path / "stockfish_elo1320.jsonl"
    recording.write_text('{"id": "g-0", "uci": "e2e4"}\n', encoding="utf-8")
    player = cm.StockfishPlayer("elo=1320", recording, "replay")
    assert player.name == SF
    assert player.choose(cm._chess.Board(), [], "g").san == "e4"
    with pytest.raises(LookupError):
        player.choose(cm._chess.Board(), ["e4"], "g")
    with pytest.raises(ValueError, match="expected stockfish@elo=1320"):
        cm.StockfishPlayer("elo", recording, "replay")
