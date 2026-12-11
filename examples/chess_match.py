"""Who plays better chess, Jev or an LLM? Games between them, every move chosen from the legal moves.

Example 09 only turns a player's words into a move. Here each player chooses the move itself:

- **Jev** gets the position and the game so far in the request, and elects one of the legal moves (a ``jt.Registry``,
  as in example 09) for a tool whose slot is "the strongest move". When the policy would ask instead of acting
  (several moves close), the player takes Jev's top candidate: a player has to move.
- **An LLM** (OpenRouter) gets the same position, game and legal moves, and answers with one move. A reply that is
  not one of them is asked again once; a second miss plays the first legal move, and both are counted.
- **Stockfish** (``stockfish@elo=1320``, ``stockfish@skill=0``; needs the ``stockfish`` binary to record) is a
  yardstick of known strength: ``UCI_Elo`` is calibrated, down to 1320; ``Skill Level`` goes lower but is not.

Fairness: both players see the same facts and choose from the same list; neither can play an illegal move. The
games start from common openings (a few moves in), each opening played twice with the colours swapped, so a strong
first move in one opening cannot decide the match. A game ends in checkmate, stalemate, the 50-move rule, threefold
repetition, insufficient material, or after ``--max-plies`` plies, when it is adjudicated on material (3 pawns or
more ahead wins, else a draw) and flagged as adjudicated.

Run live, keeping every answer (Jev through ``jevtools.backends.auto()``):

    python examples/chess_match.py --record DIR [--pairings jev:openai/gpt-4.1-mini,...] [--openings 8]

and again offline from the recording: ``python examples/chess_match.py --replay DIR``. The games are written as PGN
to ``DIR/games.pgn``. Results and their cost go in ``docs/BENCH.md``.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import threading
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Protocol
from zoneinfo import ZoneInfo

import _chess
import chess_llm

import jevtools as jt
from jevtools.backends import Backend
from jevtools.backends.cassette import Cassette
from jevtools.bench.app.llm import LLMRecording, request_key
from jevtools.fallback import FallbackError, OpenAICompatibleClient

NOW = datetime(2026, 12, 11, 20, 0, tzinfo=ZoneInfo("Europe/Zurich"))
OPENINGS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Italian Game", ("e2e4", "e7e5", "g1f3", "b8c6", "f1c4")),
    ("Sicilian Defence", ("e2e4", "c7c5", "g1f3", "d7d6")),
    ("French Defence", ("e2e4", "e7e6", "d2d4", "d7d5")),
    ("Caro-Kann Defence", ("e2e4", "c7c6", "d2d4", "d7d5")),
    ("Queen's Gambit Declined", ("d2d4", "d7d5", "c2c4", "e7e6")),
    ("King's Indian Defence", ("d2d4", "g8f6", "c2c4", "g7g6")),
    ("English Opening", ("c2c4", "e7e5", "b1c3", "g8f6")),
    ("Ruy Lopez", ("e2e4", "e7e5", "g1f3", "b8c6", "f1b5")),
    ("Scandinavian Defence", ("e2e4", "d7d5", "e4d5", "d8d5")),
    ("London System", ("d2d4", "d7d5", "g1f3", "g8f6", "c1f4")),
)
"""Common openings, a few moves deep; each is played twice per pairing, colours swapped."""
VALUES = {"p": 1, "n": 3, "b": 3, "r": 5, "q": 9, "k": 0}


# -- the position as a player sees it --------------------------------------------------------------------------------


def movetext(history: Sequence[str]) -> str:
    """``1. e4 e5 2. Nf3`` (SAN)."""
    return " ".join((f"{i // 2 + 1}. " if i % 2 == 0 else "") + san for i, san in enumerate(history))


def position_text(board: _chess.Board, history: Sequence[str]) -> str:
    """The facts both players get: whose move, the board, the FEN and the game so far."""
    side = "White" if board.white else "Black"
    diagram = "\n".join(
        f"{rank + 1} " + " ".join(board.squares[rank * 8 + f] or "." for f in range(8)) for rank in range(7, -1, -1)
    ) + "\n  a b c d e f g h"  # fmt: skip
    played = movetext(history) or "(none)"
    return (f"You are playing chess as {side}, and it is your move.\n\nBoard (upper case White, lower case Black):\n"
            f"{diagram}\nFEN: {chess_llm.board_fen(board)}\nMoves so far: {played}\n")  # fmt: skip


@dataclass
class Move:
    san: str
    uci: str
    fallback: bool = False
    """No move came back that the position allows: the first legal move was played."""
    retried: bool = False
    asked: bool = False
    """Jev's policy would have asked rather than act; the player took its top candidate."""
    p: float | None = None
    cost: float = 0.0


class Player(Protocol):
    name: str

    def choose(self, board: _chess.Board, history: Sequence[str], game_id: str) -> Move: ...


# -- Jev -------------------------------------------------------------------------------------------------------------


@jt.tool
def choose_move(
    move: Annotated[str, jt.Ref(source="legal_moves"), jt.Noun("the strongest move in this position")],
) -> str:
    """Play the strongest chess move in the position described."""
    return move


CHOOSE: dict[str, object] = {"type": "function", "function": {"name": "choose_move"}}


class JevPlayer:
    """Jev elects the move among the legal ones; the request carries the position and the game."""

    name = "Jev"

    def __init__(self, backend: Backend) -> None:
        self.backend = backend

    def choose(self, board: _chess.Board, history: Sequence[str], game_id: str) -> Move:
        rows = [board.describe(m) for m in board.legal]
        moves = jt.Registry("legal_moves", rows, key="uci", label="{label}", match=["san", "piece", "from", "to"],
                            provides=["move"], send_whole_if_under=len(rows), item="move")  # fmt: skip
        context = jt.Context(now=NOW, locale="en-US", user={"name": "a chess player"}, sources=[moves])
        catalog = jt.Catalog.from_any([choose_move], hints=jt.hints({"choose_move": {"risk": "read"}}), sources=[moves])
        router = jt.Router(catalog, backend=self.backend, context=context)
        request = position_text(board, history) + "Choose the strongest move."
        d = router.decide(request, tool_choice=CHOOSE)
        cost = float(d.usage.cost_usd or 0.0)
        report = d.slots.get("move")
        ranked = ([(report.value, report.p)] + [(a.value, a.p) for a in report.alternatives]) if report else []
        for value, p in ranked:
            move = board.find(str(value)) if value is not None else None
            if move is not None:
                return Move(board.san(move), move.uci, asked=not d.tool_calls, p=round(float(p), 3), cost=cost)
        first = board.legal[0]
        return Move(board.san(first), first.uci, fallback=True, cost=cost)


# -- an LLM ----------------------------------------------------------------------------------------------------------

LLM_RULES = """The legal moves (standard algebraic notation, then in words):
{legal}

Choose the strongest move. Reply with exactly one line: that move in standard algebraic notation, as listed."""


class LLMPlayer:
    """An LLM through an OpenAI-compatible endpoint, answering with one legal move (recorded and replayable)."""

    def __init__(self, model: str, recording: LLMRecording | None) -> None:
        self.model = model
        self.name = model.split("/")[-1]
        self.recording = recording
        replaying = recording is not None and recording.mode == "replay"
        self.client = None if replaying else OpenAICompatibleClient(model, timeout=120.0, raise_errors=True)

    def _ask(self, messages: list[dict[str, str]], case_id: str) -> tuple[str, float]:
        body = {"model": self.model, "temperature": 0, "usage": {"include": True}, "messages": messages}
        key = request_key(body)
        if self.client is None:
            assert self.recording is not None
            payload = self.recording.get(key, case_id)
            if payload is None:
                raise LookupError(f"no recorded response for {key} ({case_id})")
        else:
            payload = None
            for attempt in range(3):
                try:
                    payload = self.client.post(body)
                    break
                except FallbackError:
                    if attempt == 2:
                        raise
            assert payload is not None
            if self.recording is not None:
                self.recording.put(key, case_id, payload)
        message = (OpenAICompatibleClient.messages_of(payload) or [{}])[0]
        return str(message.get("content") or ""), float((payload.get("usage") or {}).get("cost") or 0.0)

    def choose(self, board: _chess.Board, history: Sequence[str], game_id: str) -> Move:
        legal = "\n".join(board.describe(m)["label"] for m in board.legal)
        messages = [{"role": "user", "content": position_text(board, history) + "\n" + LLM_RULES.format(legal=legal)}]
        case_id = f"{game_id}-{len(history)}"
        text, cost = self._ask(messages, case_id)
        answer = chess_llm.parse(text, board)
        retried = False
        if answer.outcome != "played":
            retried = True
            messages += [{"role": "assistant", "content": text},
                         {"role": "user", "content": "That is not one of the legal moves. Reply with one move from the "
                                                     "list, exactly as listed."}]  # fmt: skip
            text, more = self._ask(messages, case_id + "-retry")
            cost += more
            answer = chess_llm.parse(text, board)
        if answer.outcome == "played" and answer.san is not None:
            move = next(m for m in board.legal if board.san(m) == answer.san)
            return Move(answer.san, move.uci, retried=retried, cost=cost)
        first = board.legal[0]
        return Move(board.san(first), first.uci, fallback=True, retried=retried, cost=cost)


# -- Stockfish, a yardstick ------------------------------------------------------------------------------------------


class StockfishPlayer:
    """Stockfish at a set strength: ``elo`` (``UCI_Elo``, calibrated, 1320 at the least) or ``skill`` (``Skill Level``
    0-20, below 1320 but not calibrated). A weakened Stockfish picks among moves at random, so its moves are recorded
    (one JSON line per move) and replayed from the recording rather than recomputed."""

    def __init__(self, setting: str, recording: Path, mode: str, movetime_ms: int = 100) -> None:
        kind, _, value = setting.partition("=")
        if kind not in ("elo", "skill") or not value.isdigit():
            raise ValueError(f"stockfish@{setting}: expected stockfish@elo=1320 or stockfish@skill=0")
        self.name = f"stockfish-{kind}{value}"
        self.recording, self.mode, self.movetime = recording, mode, movetime_ms
        self.lock = threading.Lock()
        self.replayed: dict[str, str] = {}
        self.engine: subprocess.Popen[str] | None = None
        if mode == "replay":
            for line in recording.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                self.replayed[row["id"]] = row["uci"]
            return
        binary = shutil.which("stockfish") or "/usr/games/stockfish"
        self.engine = subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        options = {"Threads": "1", "Hash": "16"}
        options |= {"UCI_LimitStrength": "true", "UCI_Elo": value} if kind == "elo" else {"Skill Level": value}
        self._send("uci", until="uciok")
        for name, v in options.items():
            self._send(f"setoption name {name} value {v}")
        self._send("isready", until="readyok")

    def _send(self, command: str, until: str | None = None) -> str:
        assert self.engine is not None and self.engine.stdin is not None and self.engine.stdout is not None
        self.engine.stdin.write(command + "\n")
        while until is not None:
            line: str = self.engine.stdout.readline()
            if not line:
                raise RuntimeError("stockfish exited")
            if line.startswith(until):
                return line.strip()
        return ""

    def choose(self, board: _chess.Board, history: Sequence[str], game_id: str) -> Move:
        case_id = f"{game_id}-{len(history)}"
        if self.mode == "replay":
            uci = self.replayed.get(case_id)
            if uci is None:
                raise LookupError(f"no recorded stockfish move for {case_id}")
        else:
            with self.lock:
                self._send(f"position fen {chess_llm.board_fen(board)}")
                uci = self._send(f"go movetime {self.movetime}", until="bestmove").split()[1]
                with self.recording.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"id": case_id, "uci": uci}) + "\n")
        move = board.find(uci)
        if move is None:
            raise ValueError(f"stockfish answered {uci} for {case_id}, which this position does not allow")
        return Move(board.san(move), move.uci)


# -- a game ----------------------------------------------------------------------------------------------------------


def _key(board: _chess.Board) -> str:
    return " ".join(chess_llm.board_fen(board).split()[:4])


def _insufficient(board: _chess.Board) -> bool:
    """Bare kings, or a king and one bishop or knight against a bare king."""
    pieces = [p.lower() for p in board.squares if p is not None and p.lower() != "k"]
    return not pieces or (len(pieces) == 1 and pieces[0] in "bn")


def material(board: _chess.Board) -> int:
    """White's material minus Black's, in pawns."""
    return sum((1 if p.isupper() else -1) * VALUES[p.lower()] for p in board.squares if p is not None)


@dataclass
class Game:
    id: str
    white: str
    black: str
    opening: str
    moves: list[Move] = field(default_factory=list)
    result: str = "*"
    """``1-0``, ``0-1`` or ``1/2-1/2``."""
    reason: str = ""
    adjudicated: bool = False
    white_first: bool = True
    """Whether White made the first move after the opening (an opening of odd length leaves Black to move)."""

    def pgn(self, opening_sans: Sequence[str]) -> str:
        tags = {"Event": "jevtools chess match", "Date": "2026.12.11", "Round": self.id, "White": self.white,
                "Black": self.black, "Opening": self.opening, "Result": self.result,
                "Termination": self.reason + (" (adjudicated on material)" if self.adjudicated else "")}  # fmt: skip
        head = "\n".join(f'[{k} "{v}"]' for k, v in tags.items())
        return f"{head}\n\n{movetext([*opening_sans, *(m.san for m in self.moves)])} {self.result}\n"


def play(game: Game, white: Player, black: Player, opening: Sequence[str], max_plies: int) -> tuple[Game, list[str]]:
    board = _chess.Board()
    sans: list[str] = []
    for uci in opening:
        book = board.find(uci)
        assert book is not None, uci
        sans.append(board.san(book))
        board = board.push(book)
    seen = Counter([_key(board)])
    opening_sans = list(sans)
    game.white_first = board.white
    while True:
        ending = board.outcome()
        if ending == "checkmate":
            game.result, game.reason = ("0-1" if board.white else "1-0"), "checkmate"
            break
        if ending == "stalemate" or _insufficient(board) or board.halfmove >= 100 or seen[_key(board)] >= 3:
            game.result = "1/2-1/2"
            game.reason = ("stalemate" if ending else "insufficient material" if _insufficient(board)
                           else "50-move rule" if board.halfmove >= 100 else "threefold repetition")  # fmt: skip
            break
        if len(game.moves) >= max_plies:
            diff = material(board)
            game.result = "1-0" if diff >= 3 else "0-1" if diff <= -3 else "1/2-1/2"
            game.reason, game.adjudicated = f"{max_plies} plies, material {diff:+d}", True
            break
        player = white if board.white else black
        move = player.choose(board, sans, game.id)
        found = board.find(move.uci)
        assert found is not None, f"{player.name} returned {move.uci}, not a legal move"  # both choose from the list
        game.moves.append(move)
        sans.append(move.san)
        board = board.push(found)
        seen[_key(board)] += 1
    return game, opening_sans


# -- a match ---------------------------------------------------------------------------------------------------------


def score(games: Sequence[Game], name: str) -> float:
    points = 0.0
    for g in games:
        if g.result == "1/2-1/2":
            points += 0.5
        elif (g.result == "1-0" and g.white == name) or (g.result == "0-1" and g.black == name):
            points += 1
    return points


def report(games: Sequence[Game]) -> str:
    lines = []
    pairs = sorted({tuple(sorted((g.white, g.black))) for g in games})
    for a, b in pairs:
        mine = [g for g in games if {g.white, g.black} == {a, b}]
        wins_a = sum(1 for g in mine if (g.result == "1-0" and g.white == a) or (g.result == "0-1" and g.black == a))
        wins_b = sum(1 for g in mine if (g.result == "1-0" and g.white == b) or (g.result == "0-1" and g.black == b))
        draws = len(mine) - wins_a - wins_b
        lines.append(f"{a} {score(mine, a):g} – {score(mine, b):g} {b}   ({len(mine)} games: {a} won {wins_a}, "
                     f"{b} won {wins_b}, {draws} drawn; {sum(g.adjudicated for g in mine)} adjudicated)")  # fmt: skip
        reasons = Counter(g.reason.split(",")[0] if not g.adjudicated else "adjudicated" for g in mine)
        lines.append("  endings: " + ", ".join(f"{k} {v}" for k, v in reasons.most_common()))
    lines.append("")
    for name in sorted({g.white for g in games} | {g.black for g in games}):
        moves = [m for g in games for m in _moves_of(g, name)]
        cost = sum(m.cost for m in moves)
        extra = []
        if any(m.asked for m in moves):
            extra.append(f"took its top candidate where the policy would ask on {sum(m.asked for m in moves)}")
        extra.append(f"retried {sum(m.retried for m in moves)}, fell back {sum(m.fallback for m in moves)}")
        lines.append(f"{name}: {len(moves)} moves, ${cost:.4f}; " + "; ".join(extra))
    return "\n".join(lines)


def _moves_of(game: Game, name: str) -> list[Move]:
    """The moves ``name`` chose in ``game`` (the opening's moves are not anyone's)."""
    out = []
    for i, m in enumerate(game.moves):
        white_moved = (i % 2 == 0) == game.white_first
        if (game.white if white_moved else game.black) == name:
            out.append(m)
    return out


def main(argv: Sequence[str] | None = None) -> list[Game]:
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().splitlines()[0])
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--record", type=Path, help="play live and keep every answer in this new directory")
    where.add_argument("--replay", type=Path, help="play the recorded games again, offline")
    pairings = "jev:openai/gpt-4.1-mini,jev:openai/gpt-4.1,openai/gpt-4.1-mini:openai/gpt-4.1"
    who = "'jev' is Jev, 'stockfish@elo=1320' or 'stockfish@skill=0' Stockfish, anything else an OpenRouter model"
    parser.add_argument("--pairings", default=pairings, help=f"comma-separated player:player pairs; {who}")
    parser.add_argument("--openings", type=int, default=8, help="openings per pairing (each played twice)")
    parser.add_argument("--max-plies", type=int, default=160)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args(list(argv) if argv is not None else None)
    directory: Path = args.record or args.replay
    mode = "record" if args.record else "replay"
    if mode == "record" and directory.exists() and any(directory.iterdir()):
        parser.error(f"{directory} is not empty; record into a new directory")
    directory.mkdir(parents=True, exist_ok=True)

    players: dict[str, Player] = {}

    def player(spec: str) -> Player:
        if spec not in players:
            if spec.startswith("stockfish@"):
                setting = spec.partition("@")[2]
                players[spec] = StockfishPlayer(
                    setting, directory / f"stockfish_{setting.replace('=', '')}.jsonl", mode
                )
            elif spec == "jev":
                if mode == "record":
                    backend: Backend = Cassette(directory / "jev.jsonl", mode="record", inner=jt.backends.auto())
                else:
                    backend = Cassette(directory / "jev.jsonl", mode="replay", sequence=True)
                players[spec] = JevPlayer(backend)
            else:
                path = directory / f"llm_{spec.split('/')[-1]}.jsonl"
                players[spec] = LLMPlayer(spec, LLMRecording(path, mode))
        return players[spec]

    jobs = []
    for pairing in [p for p in args.pairings.split(",") if p]:
        a, b = (player(s) for s in pairing.split(":"))
        for k, (name, opening) in enumerate(OPENINGS[: args.openings]):
            for white, black in ((a, b), (b, a)):
                gid = f"{a.name}-{b.name}-{k + 1}{'a' if white is a else 'b'}"
                jobs.append((Game(gid, white.name, black.name, name), white, black, opening))
    with ThreadPoolExecutor(args.workers) as pool:
        played = list(pool.map(lambda job: play(job[0], job[1], job[2], job[3], args.max_plies), jobs))
    games = [g for g, _ in played]
    print(report(games))
    (directory / "games.pgn").write_text("\n".join(g.pgn(o) for g, o in played), encoding="utf-8")
    rows = [{"id": g.id, "white": g.white, "black": g.black, "opening": g.opening, "result": g.result,
             "reason": g.reason, "adjudicated": g.adjudicated, "moves": [vars(m) for m in g.moves]}
            for g in games]  # fmt: skip
    (directory / "games.json").write_text(json.dumps(rows, indent=1), encoding="utf-8")
    return games


if __name__ == "__main__":
    main()
