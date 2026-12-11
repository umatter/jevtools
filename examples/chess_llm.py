"""Voice chess, Jev against an LLM: the same spoken commands and positions, three ways to turn them into a move.

- **Jev** elects one of the position's legal moves (example 09's router), or plays nothing, or asks: with options
  (a menu or a card), or openly ("What should the move be?") when its answer is spread over several moves. An open
  question counts as asking when Jev's top candidate is a move, and as playing nothing when it is "none of these".
- **LLM, writing**: the model sees the board (a diagram and the FEN) and writes the move in SAN, as a chat assistant
  playing chess does. It is told to answer ``NONE`` when no legal move fits, and ``ASK: <move> | <move>`` when
  several do.
- **LLM, from the list**: the same prompt plus the legal moves, labelled as Jev sees them. This is the fair baseline:
  the model chooses, as Jev does.

The cases are generated (seeded, so every run builds the same ones) from random games: a position, and a command for
the side to move built from a template ("horsey to f3", "rook takes the bishop"), whose gold answer code computes from
the legal moves. A command fits one legal move (*clear*), several (*ambiguous*: the right answer is to ask), or none
although such a piece stands on the board (*impossible*: the right answer is to play nothing).

Each answer is scored as ``correct``, ``wrong`` (a different legal move played, or a guess between the moves of an
ambiguous command), ``unclear`` (a move written so that it fits several, as ``Nf3`` when two knights can go to f3),
``illegal`` (a move the position does not allow, or not a move at all), ``asked`` (a question where one move fitted)
or ``refused`` (nothing played where a move fitted). A Jev answer cannot be illegal: a ref slot holds
a registry key.

Run live and keep every answer (Jev through ``jevtools.backends.auto()``; the LLMs through OpenRouter):

    python examples/chess_llm.py --record DIR [--models openai/gpt-4.1-mini,openai/gpt-4.1] [--cases 160]

then score the recording again, offline: ``python examples/chess_llm.py --replay DIR``. ``--out FILE`` writes every
case's answers as JSON. Results and their cost go in ``docs/BENCH.md``.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import _chess

from jevtools.backends import Backend
from jevtools.backends.cassette import Cassette
from jevtools.bench.app.llm import LLMRecording, request_key
from jevtools.fallback import FallbackError, OpenAICompatibleClient

SEED = 2026_12_11
MODELS = ("openai/gpt-4.1-mini", "openai/gpt-4.1")
WORDS = {
    "n": ("knight", "horse", "horsey"),
    "b": ("bishop",),
    "r": ("rook",),  # not "castle": "castle to c1" reads as castling
    "q": ("queen",),
    "k": ("king",),
    "p": ("pawn",),
}
"""What a player calls each piece (the first is the proper name)."""


# -- cases -----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    id: str
    fen: str
    said: str
    kind: str
    """``clear``, ``ambiguous`` or ``impossible``."""
    gold: tuple[str, ...]
    """The SANs of the legal moves the command fits (one, several, none)."""


def _random_position(rng: random.Random) -> _chess.Board:
    board = _chess.Board()
    for _ in range(rng.randint(4, 44)):
        if board.outcome() is not None:
            break
        board = board.push(rng.choice(board.legal))
    return board


def _reach(board: _chess.Board, kind: str) -> set[int]:
    """Squares a piece of this kind of the side to move could reach on an empty board (to make an impossible
    command plausible: the piece could go there, but here it may not)."""
    steps = {"n": _chess.KNIGHT, "k": _chess.KING}
    lines = {"b": _chess.DIAGONAL, "r": _chess.STRAIGHT, "q": _chess.DIAGONAL + _chess.STRAIGHT}
    piece = kind.upper() if board.white else kind
    found: set[int] = set()
    for i, p in enumerate(board.squares):
        if p != piece:
            continue
        if kind == "p":
            dr = 1 if board.white else -1
            found.update(
                j for df, r in ((0, dr), (0, 2 * dr), (-1, dr), (1, dr)) if (j := _chess._step(i, df, r)) is not None
            )
        elif kind in steps:
            found.update(j for df, dr in steps[kind] if (j := _chess._step(i, df, dr)) is not None)
        else:
            for df, dr in lines[kind]:
                j = _chess._step(i, df, dr)
                while j is not None:
                    found.add(j)
                    j = _chess._step(j, df, dr)
    return found


def _commands(board: _chess.Board, rng: random.Random) -> list[tuple[str, str, tuple[str, ...]]]:
    """Every templated command for this position: ``(said, kind, gold)``."""
    legal = [(m, board.squares[m.start], board.san(m)) for m in board.legal if m.promotion in (None, "q")]
    out: list[tuple[str, str, tuple[str, ...]]] = []
    for kind, words in WORDS.items():
        mine = [(m, san) for m, p, san in legal if p is not None and p.lower() == kind]
        for square in sorted({m.end for m, _ in mine} | _reach(board, kind)):
            target = board.squares[square]
            if target is not None and target.isupper() == board.white:
                continue  # one's own piece stands there: not a plausible command
            gold = tuple(san for m, san in mine if m.end == square)
            said = rng.choice(("{w} to {s}", "move the {w} to {s}", "{w} {s}")).format(
                w=rng.choice(words), s=_chess.square_name(square))  # fmt: skip
            out.append((said, "clear" if len(gold) == 1 else "ambiguous" if gold else "impossible", gold))
        for captured in "pnbrq":
            gold = tuple(san for m, san in mine if (t := board.squares[m.end]) is not None and t.lower() == captured)
            if gold:
                said = f"{rng.choice(words)} takes the {rng.choice(WORDS[captured])}"
                out.append((said, "clear" if len(gold) == 1 else "ambiguous", gold))
    return out


def make_cases(n: int = 160, seed: int = SEED) -> list[Case]:
    """``n`` cases: half clear, a quarter ambiguous, a quarter impossible; at most one of each kind per position."""
    rng = random.Random(seed)
    want = {"clear": n // 2, "ambiguous": n // 4, "impossible": n - n // 2 - n // 4}
    cases: list[Case] = []
    seen: set[tuple[str, str]] = set()
    while any(want.values()):
        board = _random_position(rng)
        fen = board_fen(board)
        commands = _commands(board, rng)
        rng.shuffle(commands)
        for kind in ("ambiguous", "impossible", "clear"):
            pick = next(((s, g) for s, k, g in commands if k == kind and (fen, s) not in seen), None)
            if pick is None or not want[kind]:
                continue
            seen.add((fen, pick[0]))
            want[kind] -= 1
            cases.append(Case(f"c{len(cases) + 1:03d}", fen, pick[0], kind, pick[1]))
    return cases


def board_fen(board: _chess.Board) -> str:
    rows = []
    for rank in range(7, -1, -1):
        row, empty = "", 0
        for f in range(8):
            p = board.squares[rank * 8 + f]
            if p is None:
                empty += 1
                continue
            row += (str(empty) if empty else "") + p
            empty = 0
        rows.append(row + (str(empty) if empty else ""))
    ep = _chess.square_name(board.ep) if board.ep is not None else "-"
    side = "w" if board.white else "b"
    return f"{'/'.join(rows)} {side} {board.castling or '-'} {ep} {board.halfmove} {board.fullmove}"


# -- answers ---------------------------------------------------------------------------------------------------------


@dataclass
class Answer:
    outcome: str
    """``played``, ``asked``, ``nothing``, ``unclear`` (a move written without saying which of several pieces, as
    ``Nf3`` when two knights can go to f3) or ``invalid`` (anything else that is not a legal move)."""
    san: str | None = None
    asked: tuple[str, ...] = ()
    text: str = ""
    cost: float = 0.0
    error: str | None = None


@dataclass
class Scored:
    case: Case
    method: str
    answer: Answer
    verdict: str = field(init=False)

    def __post_init__(self) -> None:
        self.verdict = verdict(self.case, self.answer)


def verdict(case: Case, a: Answer) -> str:
    if a.error is not None:
        return "failed"
    if a.outcome == "invalid":
        return "illegal"
    if a.outcome == "unclear":
        return "unclear"
    if case.kind == "clear":
        return {"played": "correct" if a.san in case.gold else "wrong", "asked": "asked"}.get(a.outcome, "refused")
    if case.kind == "ambiguous":
        return {"asked": "correct", "played": "wrong"}.get(a.outcome, "refused")
    return {"nothing": "correct", "played": "wrong", "asked": "asked"}[a.outcome]


def _bare(san: str) -> str:
    return san.rstrip("+#!?").replace("0-0-0", "O-O-O").replace("0-0", "O-O")


def parse(text: str, board: _chess.Board) -> Answer:
    """An LLM reply: ``NONE``; a question (``ASK: a | b``, the alternatives without the prefix, or a sentence
    ending in "?"); or a move the position allows (SAN, long notation or UCI); anything else is ``invalid``."""
    line = next((s.strip() for s in text.strip().splitlines() if s.strip()), "")
    line = line.strip("`*\"' .")
    sans = {_bare(board.san(m)): board.san(m) for m in board.legal}
    by_uci = {m.uci: board.san(m) for m in board.legal}
    if re.fullmatch(r"none\b.*", line, flags=re.IGNORECASE):
        return Answer("nothing", text=text)
    asked = re.fullmatch(r"ask\s*:\s*(.+)", line, flags=re.IGNORECASE) or re.fullmatch(r"(.+\|.+)", line)
    if asked:
        moves = tuple(m.strip() for m in re.split(r"\s*(?:\||,| or )\s*", asked.group(1)) if m.strip())
        return Answer("asked", asked=tuple(sans.get(_bare(m), m) for m in moves), text=text)
    if text.strip().endswith("?"):
        return Answer("asked", text=text)
    move = sans.get(_bare(line)) or by_uci.get(line.lower()) or _long(_bare(line), board)
    if move:
        return Answer("played", san=move, text=text)
    fits = _fits(_bare(line), board)
    if len(fits) == 1:  # the right move with too much or too little notation ("Ngf3" for "Nf3", "Nxf3" for "Nf3")
        return Answer("played", san=fits[0], text=text)
    if len(fits) > 1:
        return Answer("unclear", asked=tuple(fits), text=text)
    return Answer("invalid", text=text)


LONG_MOVE = re.compile(r"([NBRQK]?)([a-h][1-8])[-x]?([a-h][1-8])=?([NBRQ]?)")


def _long(written: str, board: _chess.Board) -> str | None:
    """A move in long notation (``Nb8-a6``, ``f5-f4``, ``Qd7d2``, ``e7e8Q``) the position allows, as SAN."""
    m = LONG_MOVE.fullmatch(written)
    if m is None:
        return None
    piece, start, end, promotion = m.groups()
    move = board.find(start + end + (promotion.lower() if promotion else ""))
    if move is None and not promotion:
        move = board.find(start + end + "q")
    p = board.squares[move.start] if move is not None else None
    if move is None or p is None or (p.upper() != (piece or "P")):
        return None
    return board.san(move)


PIECE_MOVE = re.compile(r"([NBRQK])([a-h]?)([1-8]?)x?([a-h][1-8])")


def _fits(written: str, board: _chess.Board) -> list[str]:
    """The legal moves a piece move written loosely could mean: same piece and square; a file or rank it names must
    match; a capture mark is not required."""
    m = PIECE_MOVE.fullmatch(written)
    if m is None:
        return []
    piece, file, rank, square = m.groups()
    found = []
    for move in board.legal:
        p = board.squares[move.start]
        start = _chess.square_name(move.start)
        if p is None or p.upper() != piece or _chess.square_name(move.end) != square or move.promotion:
            continue
        if (file and start[0] != file) or (rank and start[1] != rank):
            continue
        found.append(board.san(move))
    return found


SYSTEM = """You are the hands of a chess app: the player says a move in their own words, and you turn it into the \
move to play. {side} is to move.

Board ({side} to move; upper case is White, lower case Black, dots are empty squares):
{diagram}
FEN: {fen}
{legal}
Reply with exactly one line:
- the move in standard algebraic notation (for example Nf3, exd5, O-O, e8=Q), if exactly one legal move fits what the \
player said;
- ASK: <move> | <move> if more than one legal move fits it;
- NONE if no legal move fits it."""


def llm_body(case: Case, model: str, with_list: bool) -> dict[str, Any]:
    board = _chess.Board(case.fen)
    diagram = "\n".join(
        f"{rank + 1} " + " ".join(board.squares[rank * 8 + f] or "." for f in range(8)) for rank in range(7, -1, -1)
    ) + "\n  a b c d e f g h"  # fmt: skip
    legal = ""
    if with_list:
        legal = "\nThe legal moves:\n" + "\n".join(board.describe(m)["label"] for m in board.legal) + "\n"
    system = SYSTEM.format(side="White" if board.white else "Black", diagram=diagram, fen=case.fen, legal=legal)
    return {
        "model": model, "temperature": 0, "usage": {"include": True},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": case.said}],
    }  # fmt: skip


class LLMAnswers:
    """One model, one prompt variant: posts (or replays) each case's request."""

    def __init__(self, model: str, with_list: bool, recording: LLMRecording | None = None) -> None:
        self.model, self.with_list, self.recording = model, with_list, recording
        replaying = recording is not None and recording.mode == "replay"
        self.client = None if replaying else OpenAICompatibleClient(model, timeout=120.0, raise_errors=True)

    def __call__(self, case: Case) -> Answer:
        body = llm_body(case, self.model, self.with_list)
        key = request_key(body)
        if self.client is None:
            assert self.recording is not None
            payload = self.recording.get(key, case.id)
            if payload is None:
                return Answer("invalid", error=f"no recorded response for {key}")
        else:
            payload = None
            for attempt in range(3):
                try:
                    payload = self.client.post(body)
                    break
                except FallbackError as exc:
                    if attempt == 2:
                        return Answer("invalid", error=str(exc))
            assert payload is not None
            if self.recording is not None:
                self.recording.put(key, case.id, payload)
        messages = OpenAICompatibleClient.messages_of(payload)
        text = str((messages[0] if messages else {}).get("content") or "")
        answer = parse(text, _chess.Board(case.fen))
        answer.cost = float((payload.get("usage") or {}).get("cost") or 0.0)
        return answer


class JevAnswers:
    """Example 09's router on the case's position (the tool named; the legal moves the only candidates)."""

    def __init__(self, backend: Backend) -> None:
        self.voice = self.load_example()
        self.backend = backend
        self._decisions: dict[str, Any] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def decide(self, case: Case) -> Any:
        """The router's decision on the case, made once: the policy and the top-answer rule read the same answers."""
        with self._guard:
            lock = self._locks.setdefault(case.id, threading.Lock())
        with lock:
            if case.id not in self._decisions:
                board = _chess.Board(case.fen)
                router = self.voice.make_router(board, self.backend)
                try:
                    self._decisions[case.id] = router.decide(case.said, tool_choice=self.voice.PLAY)
                except Exception as exc:  # a replay miss or an outage: nothing is played, counted as a failure
                    self._decisions[case.id] = exc
            return self._decisions[case.id]

    def top(self, case: Case) -> Answer:
        """What the public Jev game demos do with the same answers: play the most probable legal move, always.

        They ask one Choice over the legal moves and play its top option, with no way to ask or to decline. Here that
        rule reads the candidates Jev ranked for the router's question; when Jev ranked no legal move at all (it put
        its mass on "none of these"), such a demo would still have played one, and which one is not known: it is
        counted as played, which is wrong for any command but a clear one."""
        d = self.decide(case)
        if isinstance(d, Exception):
            return Answer("nothing", error=f"{type(d).__name__}: {d}")
        cost = float(d.usage.cost_usd or 0.0)
        board = _chess.Board(case.fen)
        report = d.slots.get("move")
        ranked = ([report.value] + [a.value for a in report.alternatives]) if report is not None else []
        for value in ranked:
            move = board.find(str(value)) if value is not None else None
            if move is not None:
                return Answer("played", san=board.san(move), cost=cost)
        return Answer("played", text="a move the answers do not name", cost=cost)

    @staticmethod
    def load_example() -> Any:
        """``examples/09_voice_chess.py`` (a file name starting with a digit is loaded by path)."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("voice_chess_09", Path(__file__).with_name("09_voice_chess.py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("voice_chess_09", module)
        spec.loader.exec_module(module)
        return module

    def __call__(self, case: Case) -> Answer:
        board = _chess.Board(case.fen)
        d = self.decide(case)
        if isinstance(d, Exception):
            return Answer("nothing", error=f"{type(d).__name__}: {d}")
        cost = float(d.usage.cost_usd or 0.0)
        if d.tool_calls:
            move = board.find(str(d.tool_calls[0].arguments["move"]))
            assert move is not None
            return Answer("played", san=board.san(move), cost=cost)
        top = d.slots["move"].value if "move" in d.slots else None
        if d.prompt is not None and d.prompt.kind == "open" and top is not None:  # moves fit, none clearly: it asks
            return Answer("asked", cost=cost)
        if d.prompt is not None and d.prompt.kind in ("menu", "confirm"):
            values = [d.call.arguments.get("move")] if d.call is not None else []
            values += [a.value for a in d.slots["move"].alternatives] if "move" in d.slots else []
            asked = tuple(board.san(m) for v in values if v and (m := board.find(str(v))) is not None)
            return Answer("asked", asked=asked, cost=cost)
        if d.rule.startswith("P0."):  # the backend failed: fail closed, counted as a failure
            return Answer("nothing", error=d.rule, cost=cost)
        return Answer("nothing", cost=cost)


# -- running and reporting -------------------------------------------------------------------------------------------


def run(cases: Sequence[Case], methods: Mapping[str, Callable[[Case], Answer]], workers: int = 8) -> list[Scored]:
    jobs = [(name, case) for name in methods for case in cases]
    with ThreadPoolExecutor(workers) as pool:
        answers = list(pool.map(lambda job: methods[job[0]](job[1]), jobs))
    return [Scored(case, name, answer) for (name, case), answer in zip(jobs, answers, strict=True)]


VERDICTS = ("correct", "wrong", "unclear", "illegal", "asked", "refused", "failed")


def report(scored: Sequence[Scored], methods: Sequence[str]) -> str:
    kinds = ("clear", "ambiguous", "impossible")
    width = max(len(m) for m in methods) + 2
    lines = [f"{len({s.case.id for s in scored})} commands: "
             + ", ".join(f"{sum(1 for s in scored if s.method == methods[0] and s.case.kind == k)} {k}" for k in kinds),
             ""]  # fmt: skip
    head = f"{'':{width}}" + "".join(f"{v:>9}" for v in VERDICTS) + f"{'cost':>11}"
    lines.append(head)
    for method in methods:
        mine = [s for s in scored if s.method == method]
        counts = Counter(s.verdict for s in mine)
        cost = sum(s.answer.cost for s in mine)
        lines.append(f"{method:{width}}" + "".join(f"{counts[v]:>9}" for v in VERDICTS) + f"{f'${cost:.4f}':>11}")
    for kind in kinds:
        lines += ["", f"{kind} commands"]
        for method in methods:
            mine = [s for s in scored if s.method == method and s.case.kind == kind]
            counts = Counter(s.verdict for s in mine)
            lines.append(f"  {method:{width}}" + ", ".join(f"{v} {counts[v]}" for v in VERDICTS if counts[v]))
    return "\n".join(lines)


def game_turns() -> list[tuple[Case, str]]:
    """Example 09's recorded game as cases (the position before each command) and what Jev did with each."""
    import contextlib
    import io

    voice = JevAnswers.load_example()
    with contextlib.redirect_stdout(io.StringIO()):
        results = voice.main([])
    board, turns = _chess.Board(), []
    for k, result in enumerate(results, 1):
        asked = result.outcome in ("menu", "card", "question")
        jev = f"asked, then {result.san}" if asked and result.san else result.san or ("asked" if asked else "nothing")
        turns.append((Case(f"game-{k}", board_fen(board), result.said, "game", ()), jev))
        if result.move is not None:
            board = board.push(result.move)
    return turns


def game(directory: Path, models: Sequence[str], mode: str) -> None:
    """Each model, writing the move, on example 09's game; one recording per model (``llm_<model>_game.jsonl``)."""
    turns = game_turns()
    for model in models:
        short = model.split("/")[-1]
        ask = LLMAnswers(model, False, LLMRecording(directory / f"llm_{short}_game.jsonl", mode))
        print(f"{short}, writing the move, on example 09's game:")
        for case, jev in turns:
            a = ask(case)
            wrote = a.text.strip().splitlines()[0] if a.text.strip() else "(nothing)"
            print(f"  {case.said!r:38} Jev: {jev:18} {short}: {wrote:8} {describe_answer(a)}")


def describe_answer(a: Answer) -> str:
    """What an LLM answer amounts to on the board, in plain words."""
    return {
        "played": f"a legal move ({a.san})", "asked": "a question", "nothing": "no move",
        "unclear": "fits several moves: " + " or ".join(a.asked), "invalid": "not a legal move here",
    }[a.outcome]  # fmt: skip


def main(argv: Sequence[str] | None = None) -> list[Scored]:
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().splitlines()[0])
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--record", type=Path, help="answer live and keep every answer in this new directory")
    where.add_argument("--replay", type=Path, help="score a recorded run again, offline")
    parser.add_argument("--models", default=",".join(MODELS))
    parser.add_argument("--cases", type=int, default=160)
    parser.add_argument("--out", type=Path, help="every case's answers, as JSON")
    game_help = "instead: the LLMs, writing the move, on the commands of example 09's recorded game"
    parser.add_argument("--game", action="store_true", help=game_help)
    args = parser.parse_args(list(argv) if argv is not None else None)
    directory: Path = args.record or args.replay
    mode = "record" if args.record else "replay"
    if mode == "record" and directory.exists() and any(directory.iterdir()):
        parser.error(f"{directory} is not empty; record into a new directory")
    directory.mkdir(parents=True, exist_ok=True)
    models = [m for m in args.models.split(",") if m]
    if args.game:
        game(directory, models, mode)
        return []

    if mode == "record":
        import jevtools as jt

        jev: Backend = Cassette(directory / "jev.jsonl", mode="record", inner=jt.backends.auto())
    else:
        jev = Cassette(directory / "jev.jsonl", mode="replay", sequence=True)
    jev_answers = JevAnswers(jev)
    methods: dict[str, Callable[[Case], Answer]] = {"Jev": jev_answers, "Jev, top answer": jev_answers.top}
    for model in models:
        short = model.split("/")[-1]
        for with_list, label in ((False, "writes"), (True, "from list")):
            path = directory / f"llm_{short}_{'list' if with_list else 'board'}.jsonl"
            methods[f"{short} {label}"] = LLMAnswers(model, with_list, LLMRecording(path, mode))

    cases = make_cases(args.cases)
    scored = run(cases, methods)
    print(report(scored, list(methods)))
    if args.out is not None:
        rows = [{"method": s.method, "verdict": s.verdict, **asdict(s.case), **asdict(s.answer)} for s in scored]
        args.out.write_text(json.dumps(rows, indent=1, ensure_ascii=False), encoding="utf-8")
    return scored


if __name__ == "__main__":
    main()
