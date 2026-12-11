"""``examples/_chess.py``, the move generator behind example 09: it decides which moves exist, so it is checked against
the standard perft counts (castling, en passant, promotion, pins, discovered checks) and for SAN."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.fast

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("examples_chess", EXAMPLES / "_chess.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["examples_chess"] = module
    spec.loader.exec_module(module)
    return module


chess = _load()

PERFT = [
    (chess.START, [20, 400, 8902]),
    ("r3k2r/p1ppqpb1/bn2pnp1/3PN3/1p2P3/2N2Q1p/PPPBBPPP/R3K2R w KQkq - 0 1", [48, 2039]),  # "Kiwipete"
    ("8/2p5/3p4/KP5r/1R3p1k/8/4P1P1/8 w - - 0 1", [14, 191, 2812]),  # en passant and pins
    ("r3k2r/Pppp1ppp/1b3nbN/nP6/BBP1P3/q4N2/Pp1P2PP/R2Q1RK1 w kq - 0 1", [6, 264]),  # promotions, check
    ("rnbq1k1r/pp1Pbppp/2p5/8/2B5/8/PPP1NnPP/RNBQK2R w KQ - 1 8", [44, 1486]),
    ("r4rk1/1pp1qppp/p1np1n2/2b1p1B1/2B1P1b1/P1NP1N2/1PP1QPPP/R4RK1 w - - 0 10", [46, 2079]),
]
"""The Chess Programming Wiki's perft positions 1-6 and their counts."""


@pytest.mark.parametrize(("fen", "counts"), PERFT, ids=[f"position-{i}" for i in range(1, 7)])
def test_perft_counts(fen: str, counts: list[int]) -> None:
    board = chess.Board(fen)
    assert [chess.perft(board, depth) for depth in range(1, len(counts) + 1)] == counts


@pytest.mark.parametrize("fen", [fen for fen, _ in PERFT])
def test_every_move_has_its_own_san_and_label(fen: str) -> None:
    """Jev sees the labels: two moves sharing one would be one option for two values."""
    board = chess.Board(fen)
    rows = [board.describe(m) for m in board.legal]
    assert len({r["san"] for r in rows}) == len({r["label"] for r in rows}) == len(rows) == len(board.legal)
    assert all(board.find(r["uci"]) is not None for r in rows)


def _san(fen: str, uci: str) -> str:
    board = chess.Board(fen)
    move = board.find(uci)
    assert move is not None, uci
    return str(board.san(move))


def test_san() -> None:
    assert _san(chess.START, "g1f3") == "Nf3"
    assert _san(chess.START, "e2e4") == "e4"
    kiwipete = PERFT[1][0]
    assert _san(kiwipete, "e1g1") == "O-O" and _san(kiwipete, "e1c1") == "O-O-O"
    assert _san(kiwipete, "e5f7") == "Nxf7" and _san(kiwipete, "d5e6") == "dxe6"
    assert _san(kiwipete, "c3b1") == "Nb1"  # the e5 knight cannot reach b1
    assert _san("4k3/8/8/8/8/8/8/R4RK1 w - - 0 1", "a1d1") == "Rad1"  # two rooks can: the file says which
    assert _san("4k3/8/8/8/8/8/8/R3K2R w - - 0 1", "a1d1") == "Rd1"  # the king blocks the h1 rook
    assert _san("4k3/8/8/8/R7/8/8/R3K3 w - - 0 1", "a1a3") == "R1a3"  # same file: the rank says which
    assert _san("k7/7P/8/8/8/8/8/K7 w - - 0 1", "h7h8q") == "h8=Q+"
    assert _san("k7/4P3/1K6/8/8/8/8/8 w - - 0 1", "e7e8q") == "e8=Q#"
    assert _san("4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 1", "e5d6") == "exd6"


def test_the_four_move_mate_of_example_09() -> None:
    board = chess.Board()
    for uci in ("e2e4", "e7e5", "f1c4", "b8c6", "d1h5", "g8e7"):
        move = board.find(uci)
        assert move is not None, uci
        board = board.push(move)
    assert board.find("d1f7") is None and board.find("h5f7") is not None
    mate = board.find("h5f7")
    assert board.describe(mate)["label"] == "Qxf7#: queen h5 to f7, takes the pawn, checkmate"
    assert board.push(mate).outcome() == "checkmate"


def test_en_passant_and_castling_rights() -> None:
    board = chess.Board("4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 1")
    ep = board.find("e5d6")
    assert board.describe(ep)["captures"] == "pawn" and "en passant" in board.describe(ep)["label"]
    assert board.push(ep).squares[chess.square("d5")] is None
    rooks = chess.Board("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1")
    assert rooks.push(rooks.find("h1h8")).castling == "Qq"  # the rook left h1 and took the h8 rook
    attacked = chess.Board("4k3/8/8/8/8/8/5r2/R3K2R w KQ - 0 1")  # the f2 rook covers f1, not d1 or c1
    assert attacked.find("e1g1") is None and attacked.find("e1c1") is not None
    checked = chess.Board("4k3/8/8/8/8/8/4r3/R3K2R w KQ - 0 1")  # in check: no castling either way
    assert checked.find("e1g1") is None and checked.find("e1c1") is None


def test_stalemate_and_render() -> None:
    stalemate = chess.Board("k7/2Q5/1K6/8/8/8/8/8 b - - 0 1")
    assert stalemate.outcome() == "stalemate"
    lines = chess.Board().render(highlight=(chess.square("e2"),)).splitlines()
    assert lines[0].startswith("8 ") and "[♙]" in lines[6] and lines[-1].split() == list("abcdefgh")
