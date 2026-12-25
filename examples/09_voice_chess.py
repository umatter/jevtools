"""09 · Voice chess: say a move however you like; Jev picks it from the legal moves, so no illegal move can be played.

Chess is the classic place where a language model shows it is writing rather than choosing: asked for a move, it can
name one that does not exist (a sixth rook, a bishop jumping a pawn). Here code lists the legal moves
(``examples/_chess.py``, checked by perft) as a ``jt.Registry``, and the one tool, ``play_move``, takes a reference
into it. Jev elects one of those rows for what the player said, so:

- a sloppy command ("horsey to c6") binds to the one legal move it means;
- a command two moves fit ("horsey to e7", with both knights able to go there) comes back as a menu of the two;
- a command no legal move fits ("queen straight to f7" with a pawn in the way) plays nothing.

Jev is the hands here, not the brain: it turns words into one of the moves the position allows. It does not choose
good moves.

Backends: ``replay`` (default) replays ``examples/fixtures/chess.cassette.jsonl``, Jev's live answers to the game
below as recorded live on 2026-12-11 (``examples/README.md``), with no key and no network; ``sim`` is the offline
LexicalSimulator (a lexical test double, not a model); ``live`` asks Jev (``jevtools.backends.auto()``), and with
``--record FILE`` keeps its answers. ``--play`` reads your own commands from the terminal instead of the game below.

Run: ``python examples/09_voice_chess.py [--backend replay|sim|live] [--record FILE] [--play] [--details]``.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import _chess
import _show

import jevtools as jt
from jevtools.backends import Backend, LexicalSimulator
from jevtools.backends.cassette import Cassette
from jevtools.policy import RECORDED_BEFORE_2026_12_24

CASSETTE = _show.FIXTURES / "chess.cassette.jsonl"
NOW = datetime(2026, 12, 11, 20, 0, tzinfo=ZoneInfo("Europe/Zurich"))


@dataclass(frozen=True)
class Turn:
    said: str
    """What the player says."""
    click: str | None = None
    """If a menu comes back: click the option whose text contains this."""


GAME: tuple[Turn, ...] = (
    Turn("King's pawn, two squares up"),
    Turn("pawn to e5"),
    Turn("Bishop to c4, aim at the weak spot"),
    Turn("Horsey to c6"),
    Turn("Queen straight to f7, take it!"),  # nothing legal fits: the e2 pawn's diagonal is open, f7 is not
    Turn("Fine. Queen to h5"),
    Turn("Horsey to e7", click="g8"),  # both knights can: Jev asks which
    Turn("Queen takes f7, checkmate"),
)
"""A four-move mate with one impossible command and one ambiguous one."""


# -- the tool --------------------------------------------------------------------------------------------------------


@jt.tool
def play_move(
    move: Annotated[str, jt.Ref(source="legal_moves"), jt.Noun("the move")],
) -> str:
    """Play a move on the chess board."""
    return move


HINTS = jt.hints({"play_move": {"risk": "write", "render": "Play {move.label}"}})
PLAY: dict[str, object] = {"type": "function", "function": {"name": "play_move"}}
"""``tool_choice``: in this game everything said is a move attempt, so there is no question about which tool."""


def make_router(board: _chess.Board, backend: Backend) -> jt.Router:
    """A router whose only candidates for ``move`` are this position's legal moves (all of them, every turn). A
    replayed backend gets the policy the bundled recordings (2026-12-11) were made under, so they replay unchanged."""
    rows = [board.describe(m) for m in board.legal]
    moves = jt.Registry(
        "legal_moves", rows, key="uci", label="{label}", match=["san", "piece", "from", "to", "captures"],
        provides=["move"], send_whole_if_under=len(rows), item="move",
    )  # fmt: skip
    side = "White" if board.white else "Black"
    context = jt.Context(now=NOW, locale="en-US", user={"name": f"the {side} player"}, sources=[moves])
    catalog = jt.Catalog.from_any([play_move], hints=HINTS, sources=[moves])
    replaying = isinstance(backend, Cassette) and backend.mode == "replay"
    policy = jt.Policy.from_dict(RECORDED_BEFORE_2026_12_24) if replaying else None
    return jt.Router(catalog, backend=backend, context=context, policy=policy)


def make_backend(kind: str, record: Path | None) -> Backend:
    if kind == "replay":
        return Cassette(CASSETTE, mode="replay", sequence=True)
    if kind == "sim":
        return LexicalSimulator()
    live = _show.backend("live", "")
    if record is None:
        return live
    if record.exists() and record.stat().st_size:
        raise SystemExit(f"--record: {record} already holds a recording; record into a new file")
    return Cassette(record, mode="record", inner=live)


# -- one turn --------------------------------------------------------------------------------------------------------


@dataclass
class Result:
    said: str
    outcome: str
    """``played``, ``menu``, ``card``, ``question`` (an open question: several moves could fit) or ``nothing`` (no
    legal move fits)."""
    move: _chess.Move | None = None
    san: str | None = None
    menu: tuple[str, ...] = ()
    decision: jt.Decision | None = None


def play_turn(board: _chess.Board, backend: Backend, turn: Turn, *, details: bool = False,
              ask: bool = False) -> tuple[_chess.Board, Result]:  # fmt: skip
    """Decide what ``turn`` says; play the move if Jev elected one (after a click on a menu, when one comes back)."""
    router = make_router(board, backend)
    d = router.decide(turn.said, tool_choice=PLAY)
    if details:
        _show.decision(d)
    result = Result(turn.said, "nothing", decision=d)
    if d.prompt is not None and d.prompt.kind in ("menu", "confirm") and d.pending_id is not None:
        options = [o for o in d.prompt.options if o.id == "ok" or o.id.startswith(("alt:", "pick:"))]
        result.menu = tuple(o.text for o in options)
        result.outcome = "menu" if d.prompt.kind == "menu" else "card"
        say(f"  Jev  : {d.prompt.text}")
        for number, o in enumerate(options, 1):
            say(f"         [{number}] {o.text}")
        chosen = _choose(d.prompt.text, options, turn.click, ask)
        if chosen is None:
            return board, result
        say(f"  click: {chosen.text}")
        d = router.resume(d.pending_id, selection=chosen.id)
        result.decision = d
    elif d.prompt is not None:
        say(f"  Jev  : {d.prompt.text}")
        if d.slots.get("move") is not None and d.slots["move"].value is not None:
            result.outcome = "question"  # moves fit, none clearly: it asks the player to say which
    if not d.tool_calls:
        if result.outcome == "nothing":
            say("  board: no legal move fits that; nothing was played")
        elif result.outcome == "question":
            say("  board: several moves could fit; nothing was played yet")
        return board, result
    move = board.find(str(d.tool_calls[0].arguments["move"]))
    assert move is not None, "a ref slot only ever holds a registry key, so the move is legal"  # bind, don't write
    result.move, result.san = move, board.san(move)
    result.outcome = "played" if result.outcome == "nothing" else result.outcome
    say(f"  plays: {board.describe(move)['label']}")
    return board.push(move), result


def _choose(question: str, options: Sequence[jt.decision.PromptOption], click: str | None,
            ask: bool) -> jt.decision.PromptOption | None:  # fmt: skip
    """The option to click: the player's pick (``--play``); else the one whose text has ``click`` (a card's "ok" when
    its question does); else "ok"."""
    if ask:
        answer = input("  your pick (number, empty to skip): ").strip()
        return options[int(answer) - 1] if answer.isdigit() and 0 < int(answer) <= len(options) else None
    if click is not None:
        if click in question:
            return next((o for o in options if o.id == "ok"), None)
        return next((o for o in options if click in o.text), None)
    return next((o for o in options if o.id == "ok"), None)


def say(text: str = "") -> None:
    _show.out(text)


# --------------------------------------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> list[Result]:
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().splitlines()[0])
    parser.add_argument("--backend", choices=("replay", "sim", "live"), default="replay")
    parser.add_argument("--record", type=Path, help="with --backend live: keep Jev's answers in this cassette file")
    parser.add_argument("--play", action="store_true", help="read your own commands (an empty line ends the game)")
    parser.add_argument("--details", action="store_true", help="print the questions, rule and confidence per turn")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.record is not None and args.backend != "live":
        parser.error("--record needs --backend live")
    backend = make_backend(args.backend, args.record)

    say("━" * _show.WIDTH)
    say("09 · voice chess: Jev picks your move from the legal ones")
    say("━" * _show.WIDTH)
    notes = {"replay": f"replay · Jev's recorded live answers ({CASSETTE.name}, no network)",
             "sim": "sim · LexicalSimulator, an offline lexical test double (not a model)",
             "live": "live · jevtools.backends.auto() (TypeSafe or OpenRouter)"}  # fmt: skip
    _show.kv("backend", notes[args.backend], indent=0)
    if args.backend == "sim":
        _show.kv("", _show.NOT_EVIDENCE, indent=0)

    board = _chess.Board()
    results: list[Result] = []
    say()
    say(board.render())
    turns = _ask_turns() if args.play else iter(GAME)
    for turn in turns:
        side = "White" if board.white else "Black"
        say()
        say(f'▸ {side}: "{turn.said}"')
        board, result = play_turn(board, backend, turn, details=args.details, ask=args.play)
        results.append(result)
        if result.move is not None:
            say()
            say(board.render(highlight=(result.move.start, result.move.end)))
        ending = board.outcome()
        if ending is not None:
            say()
            say(f"  checkmate: {'Black' if board.white else 'White'} wins" if ending == "checkmate" else "  stalemate")
            break
    return results


def _ask_turns() -> Iterator[Turn]:
    """The player's own commands, one per line; an empty line ends the game."""
    while True:
        said = input("\nyour move: ").strip()
        if not said:
            return
        yield Turn(said)


if __name__ == "__main__":
    main()
