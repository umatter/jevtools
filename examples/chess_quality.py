"""How good were the moves? Every move of a set of games scored by full-strength Stockfish.

A win or a loss says little when every player loses to the weakest Stockfish there is. This scores the moves
themselves: Stockfish (full strength, one thread, fixed depth, so the same on every run) evaluates every position the
players faced, and a move's **loss** is how much worse the position got for the player who made it, in centipawns
(100 = a pawn), compared with the best move. Evaluations are clamped to ±1000, and a forced mate counts as 1000, so
one hung queen does not outweigh a game of play. Per player:

- **average centipawn loss** (ACPL; lower is better),
- the share of moves that are **mistakes** (loss of 100 or more) and **blunders** (300 or more),
- the share of moves that are Stockfish's **best move**,
- the **ACPL in open positions**, where neither side was 3 pawns ahead before the move. With evaluations clamped,
  a move in a lost or won position costs little whatever it is, which flatters a player who is lost early; this
  figure leaves those moves out.

The opening's book moves are nobody's and are not scored. Run with the ``stockfish`` binary installed:

    python examples/chess_quality.py GAMES.pgn [MORE.pgn ...] [--depth 14] [--out evals.json]

``--out`` keeps every evaluation, so the numbers can be recomputed without Stockfish: ``--evals evals.json``.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from collections import defaultdict
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import _chess
import chess_llm
import chess_match

CLAMP = 1000
MISTAKE, BLUNDER = 100, 300
OPEN = 300
"""A position is still open while neither side is more than this ahead (centipawns)."""


def read_pgn(text: str) -> list[tuple[dict[str, str], list[str]]]:
    """The games of a PGN file as (tags, SAN moves); comments and variations are not supported."""
    games = []
    for block in re.split(r"\n\n(?=\[Event )", text.strip()):
        head, _, body = block.partition("\n\n")
        tags = dict(re.findall(r'\[(\w+) "([^"]*)"\]', head))
        sans = [t for t in body.split() if not re.fullmatch(r"\d+\.|1-0|0-1|1/2-1/2|\*", t)]
        games.append((tags, sans))
    return games


def book_length(tags: dict[str, str]) -> int:
    """How many of the game's first moves were the opening's (not chosen by either player)."""
    return len(dict(chess_match.OPENINGS)[tags["Opening"]])


def positions(sans: Sequence[str]) -> list[_chess.Board]:
    """Every position of the game, the start and the final one included."""
    board = _chess.Board()
    out = [board]
    for san in sans:
        move = next((m for m in board.legal if board.san(m) == san), None)
        if move is None:
            raise ValueError(f"{san} is not legal in {chess_llm.board_fen(board)}")
        board = board.push(move)
        out.append(board)
    return out


class Engine:
    """Full-strength Stockfish on one thread, the hash cleared before every position: the same answer every run."""

    def __init__(self, depth: int) -> None:
        binary = shutil.which("stockfish") or "/usr/games/stockfish"
        self.depth = depth
        self.proc = subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        self._send("uci", "uciok")
        self._send("setoption name Threads value 1")
        self._send("setoption name Hash value 32")
        self._send("isready", "readyok")

    def _send(self, command: str, until: str | None = None) -> list[str]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(command + "\n")
        lines: list[str] = []
        while until is not None:
            line: str = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("stockfish exited")
            lines.append(line.strip())
            if line.startswith(until):
                break
        return lines

    def evaluate(self, board: _chess.Board) -> tuple[int, str | None]:
        """The position's value for the side to move (centipawns, clamped; mate = ±CLAMP) and the best move."""
        ending = board.outcome()
        if ending == "checkmate":
            return -CLAMP, None
        if ending == "stalemate":
            return 0, None
        self._send("ucinewgame")
        self._send("isready", "readyok")
        self._send(f"position fen {chess_llm.board_fen(board)}")
        lines = self._send(f"go depth {self.depth}", "bestmove")
        score = 0
        for line in lines:
            m = re.search(r" score (cp|mate) (-?\d+)(?! (lower|upper)bound)", line)
            if m:
                value = int(m.group(2))
                score = value if m.group(1) == "cp" else (CLAMP if value > 0 else -CLAMP)
        return max(-CLAMP, min(CLAMP, score)), lines[-1].split()[1]

    def close(self) -> None:
        self._send("quit")
        self.proc.wait(timeout=10)


@dataclass
class Quality:
    moves: int = 0
    loss: int = 0
    mistakes: int = 0
    blunders: int = 0
    best: int = 0
    open_moves: int = 0
    open_loss: int = 0

    def line(self, name: str) -> str:
        n = max(1, self.moves)
        return (f"{name:20} {self.moves:5d} moves  ACPL {self.loss / n:6.1f}  mistakes {self.mistakes / n:6.1%}  "
                f"blunders {self.blunders / n:6.1%}  best move {self.best / n:6.1%}  "
                f"ACPL open {self.open_loss / max(1, self.open_moves):6.1f} ({self.open_moves})")  # fmt: skip


def evaluate_games(games: Sequence[tuple[dict[str, str], list[str]]], depth: int, workers: int) -> list[dict[str, Any]]:
    """Per game: its round, the evaluation of every position and the best move in it (``None`` at the end)."""

    def one(game: tuple[dict[str, str], list[str]]) -> dict[str, Any]:
        tags, sans = game
        engine = Engine(depth)
        try:
            boards = positions(sans)
            start = book_length(tags)
            values = [engine.evaluate(b) for b in boards[start:]]
        finally:
            engine.close()
        return {"round": tags["Round"], "from": start, "evals": [v for v, _ in values], "best": [b for _, b in values]}

    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(one, games))


def score(games: Sequence[tuple[dict[str, str], list[str]]], evals: Sequence[dict[str, Any]]) -> dict[str, Quality]:
    by_round = {e["round"]: e for e in evals}
    out: dict[str, Quality] = defaultdict(Quality)
    for tags, sans in games:
        e = by_round[tags["Round"]]
        boards = positions(sans)
        start: int = e["from"]
        for i in range(start, len(sans)):
            before, after = e["evals"][i - start], e["evals"][i - start + 1]
            loss = max(0, before + after)  # after is the opponent's value: the mover's is -after
            board = boards[i]
            q = out[tags["White"] if board.white else tags["Black"]]
            q.moves += 1
            q.loss += loss
            q.mistakes += loss >= MISTAKE
            q.blunders += loss >= BLUNDER
            if abs(before) <= OPEN:
                q.open_moves += 1
                q.open_loss += loss
            best = e["best"][i - start]
            move = next(m for m in board.legal if board.san(m) == sans[i])
            q.best += best == move.uci
    return dict(out)


def main(argv: Sequence[str] | None = None) -> dict[str, Quality]:
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().splitlines()[0])
    parser.add_argument("pgn", type=Path, nargs="+")
    parser.add_argument("--depth", type=int, default=14)
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--out", type=Path, help="keep every evaluation in this JSON file")
    parser.add_argument("--evals", type=Path, help="score from these kept evaluations, without Stockfish")
    args = parser.parse_args(list(argv) if argv is not None else None)
    games = [g for path in args.pgn for g in read_pgn(path.read_text(encoding="utf-8"))]
    if args.evals:
        evals = json.loads(args.evals.read_text(encoding="utf-8"))["games"]
    else:
        evals = evaluate_games(games, args.depth, args.workers)
        if args.out:
            kept = {"engine": "Stockfish 16, 1 thread, hash cleared per position", "depth": args.depth, "games": evals}
            args.out.write_text(json.dumps(kept, separators=(",", ":")) + "\n", encoding="utf-8")
    result = score(games, evals)
    for name, q in sorted(result.items(), key=lambda kv: kv[1].loss / max(1, kv[1].moves)):
        print(q.line(name))
    return result


if __name__ == "__main__":
    main()
