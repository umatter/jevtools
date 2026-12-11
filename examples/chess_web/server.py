"""A chess board you talk to, in the browser: example 09 behind a small local web server.

The page (``index.html``) listens through the browser's speech recognition (or takes typed text), sends the words
here, and shows what Jev did with them: the move it played, the question it asked, or that no legal move fits. The
server keeps one game; every move it plays is one of the position's legal moves, bound by Jev through example 09's
router (``09_voice_chess.make_router``).

Backends as in example 09: ``replay`` (default) answers the recorded game's commands with Jev's live answers from
``examples/fixtures/chess.cassette.jsonl`` and nothing else (the page's "Play the recorded game" button sends exactly
those); ``live`` asks Jev and needs ``TYPESAFE_API_KEY`` or ``OPENROUTER_API_KEY``; ``sim`` is the lexical test
double. It listens on 127.0.0.1 only, and refuses a POST sent from another origin (a web page elsewhere cannot spend
your key). Chrome's speech recognition sends the audio to Google; type instead if that matters.

``--compare top`` shows, beside it, what Jev's answer alone would do: play the most probable legal move, always, as
the public Jev game demos do. It reads the same answers (no extra call), so it shows only what the policy adds: where
jevtools asks or plays nothing, the top pick plays a move anyway.

``--compare openai/gpt-4.1-mini`` also asks that model to write the move for the same words on the same board (as
``examples/chess_llm.py`` does) and shows what it wrote beside Jev's answer; the board follows Jev. With ``replay``
its answers come from ``examples/fixtures/chess_game_llm/`` (recorded for gpt-4.1-mini and gpt-4.1).

Run: ``python examples/chess_web/server.py [--backend replay|live|sim] [--compare MODEL] [--port 8765]``, then open the
printed URL
(add ``?autoplay`` to play the recorded game on load, for a screen recording;
``?autoplay&turns=7`` stops after seven commands, leaving a question of the last one open).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import threading
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

HERE = Path(__file__).resolve().parent
EXAMPLES = HERE.parent
if str(EXAMPLES) not in sys.path:
    sys.path.insert(0, str(EXAMPLES))

import _chess  # noqa: E402

import jevtools as jt  # noqa: E402
from jevtools.backends import Backend  # noqa: E402
from jevtools.bench.app.llm import LLMRecording  # noqa: E402


def _load_example() -> ModuleType:
    """``examples/09_voice_chess.py`` (its file name starts with a digit, so it is loaded by path)."""
    spec = importlib.util.spec_from_file_location("voice_chess_09", EXAMPLES / "09_voice_chess.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["voice_chess_09"] = module
    spec.loader.exec_module(module)
    return module


voice = _load_example()
import chess_llm  # noqa: E402

GAME_LLM = EXAMPLES / "fixtures" / "chess_game_llm"
"""Recorded LLM answers to the recorded game's commands (``chess_llm.py --game``)."""
TOP = "top"
"""``--compare top``: Jev's top pick beside jevtools' decision, from the same answers."""
MAX_WORDS = 400
"""Longest command accepted, in characters."""


class Game:
    """One game: the board, the moves played, and the router of a question that waits for a click."""

    def __init__(self, backend: Backend, backend_name: str, compare: chess_llm.LLMAnswers | None = None,
                 top: bool = False) -> None:  # fmt: skip
        self.backend = backend
        self.backend_name = backend_name
        self.compare = compare
        self.top = top
        self.lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        self.board = _chess.Board()
        self.history: list[str] = []
        self.last: tuple[int, int] | None = None
        self.waiting: tuple[jt.Router, str, _chess.Board] | None = None

    # -- requests ----------------------------------------------------------------------------------------------------

    def state(self) -> dict[str, Any]:
        b = self.board
        return {
            "squares": b.squares, "white_to_move": b.white, "history": self.history,
            "last": list(self.last) if self.last else None, "outcome": b.outcome(), "check": b.is_check(),
            "backend": self.backend_name,
            "compare": self.compare.model.split("/")[-1] if self.compare else TOP if self.top else None,
            "compare_title": (f"{self.compare.model.split('/')[-1]} writes the move" if self.compare
                              else "Jev's top pick, always played" if self.top else None),
            "jev_title": "Jev with jevtools" if self.top else "Jev picks from the legal moves",
            "script": [{"said": t.said, "click": t.click} for t in voice.GAME] if self.backend_name == "replay" else [],
        }  # fmt: skip

    def say(self, text: str) -> dict[str, Any]:
        text = " ".join(text.split())[:MAX_WORDS]
        if not text:
            return {"kind": "error", "message": "Say or type a move first.", "state": self.state()}
        if self.board.outcome() is not None:
            return {"kind": "error", "message": "The game is over. Start a new one.", "state": self.state()}
        self.waiting = None
        board = self.board
        router = voice.make_router(board, self.backend)
        llm = self._llm(board, text)
        try:
            d = router.decide(text, tool_choice=voice.PLAY)
        except Exception as exc:  # a replay miss or a backend outage: nothing is played
            return {"kind": "error", "message": _failure(exc, self.backend_name), "state": self.state(), "llm": llm}
        answer = self._answer(text, board, router, d)
        if self.top:
            llm = _top_pick(board, d, answer)
        return answer | {"llm": llm}

    def _llm(self, board: _chess.Board, text: str) -> dict[str, Any] | None:
        """What the comparison LLM writes for the same words on the same board (it plays nothing: the board
        follows Jev)."""
        if self.compare is None:
            return None
        case = chess_llm.Case(f"game-{len(self.history) + 1}", chess_llm.board_fen(board), text, "game", ())
        a = self.compare(case)
        if a.error is not None:
            return {"model": self.state()["compare"], "error": "not in the recording" if "recorded" in a.error
                    else "no answer"}  # fmt: skip
        wrote = a.text.strip().splitlines()[0].strip() if a.text.strip() else ""
        return {"model": self.state()["compare"], "wrote": wrote, "outcome": a.outcome, "san": a.san,
                "meaning": chess_llm.describe_answer(a)}  # fmt: skip

    def click(self, option: str) -> dict[str, Any]:
        if self.waiting is None:
            return {"kind": "error", "message": "There is no question waiting.", "state": self.state()}
        router, pending_id, board = self.waiting
        self.waiting = None
        d = router.resume(pending_id, selection=option)
        return self._answer(None, board, router, d)

    # -- decisions ---------------------------------------------------------------------------------------------------

    def _answer(self, text: str | None, board: _chess.Board, router: jt.Router, d: jt.Decision) -> dict[str, Any]:
        answer: dict[str, Any] = {"said": text, "rule": d.rule, "sure": _sure(board, d)}
        if d.tool_calls:
            move = board.find(str(d.tool_calls[0].arguments["move"]))
            assert move is not None, "a ref slot only ever holds a registry key, so the move is legal"
            row = board.describe(move)
            self.board = board.push(move)
            self.history.append(row["san"])
            self.last = (move.start, move.end)
            answer.update(kind="played", move={"san": row["san"], "label": row["label"], "from": row["from"],
                                               "to": row["to"]})  # fmt: skip
        elif d.prompt is not None and d.prompt.kind in ("menu", "confirm") and d.pending_id is not None:
            options = [o for o in d.prompt.options if o.id == "ok" or o.id.startswith(("alt:", "pick:"))]
            proposed = d.call.arguments.get("move") if d.call is not None else None
            self.waiting = (router, d.pending_id, board)
            texts = [{"id": o.id, "text": _option_text(board, o, proposed)} for o in options]
            answer.update(kind="asks", question=d.prompt.text, options=texts)
        elif d.prompt is not None and d.slots.get("move") is not None and d.slots["move"].value is not None:
            answer.update(kind="asks", question=f"{d.prompt.text} Several moves could fit; say which.", options=[])
        else:
            answer.update(kind="nothing", message="No legal move fits that. Nothing was played.")
        answer["state"] = self.state()
        return answer


def _top_pick(board: _chess.Board, d: jt.Decision, answer: Mapping[str, Any]) -> dict[str, Any]:
    """What Jev's answer alone would do: play the most probable legal move it ranked (``chess_llm.JevAnswers.top``),
    and how that differs from what jevtools did with the same answer."""
    report = d.slots.get("move")
    ranked = ([report.value] + [a.value for a in report.alternatives]) if report is not None else []
    move = next((m for v in ranked if v is not None and (m := board.find(str(v))) is not None), None)
    if move is None:  # Jev ranked no legal move; a demo would still play one, which is not known here
        return {"model": TOP, "wrote": "some move", "outcome": "flag", "san": None, "meaning": "Played anyway."}
    row = board.describe(move)
    words = str(row["label"]).split(": ", 1)[-1]
    if answer["kind"] == "played":
        same = answer["move"]["san"] == row["san"]
        meaning, outcome = (words, "played") if same else (f"{words}. A different move.", "flag")
    elif answer["kind"] == "asks":
        meaning, outcome = f"{words}. Played without asking.", "flag"
    else:
        meaning, outcome = f"{words}. Played anyway.", "flag"
    return {"model": TOP, "wrote": row["san"], "outcome": outcome, "san": row["san"], "meaning": meaning}


def _option_text(board: _chess.Board, option: jt.decision.PromptOption, proposed: Any) -> str:
    """The card's "Play" names its move; the other options keep their own text."""
    if option.id == "ok" and isinstance(proposed, str) and (move := board.find(proposed)) is not None:
        return str(board.describe(move)["label"])
    return option.text.removesuffix(" instead")


def _sure(board: _chess.Board, d: jt.Decision) -> list[dict[str, Any]]:
    """Jev's top candidates for the move slot: the elected value and its alternatives, with their probabilities
    (``None`` is "none of these"). Not a calibrated probability: no calibrator is fitted in this example."""
    report = d.slots.get("move")
    if report is None:
        return []
    found = [(report.value, report.p)] + [(a.value, a.p) for a in report.alternatives]
    sure = []
    for value, p in found[:4]:
        move = board.find(str(value)) if value is not None else None
        sure.append({"san": board.san(move) if move else None, "p": round(float(p), 3)})
    return sure


def _failure(exc: Exception, backend_name: str) -> str:
    if backend_name == "replay":
        return "That command is not in the recording. Play the recorded game, or run the server with --backend live."
    return f"Jev did not answer ({type(exc).__name__}). Nothing was played."


# -- HTTP ------------------------------------------------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    game: Game

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the base class names it
        pass

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(HTTPStatus.OK, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/state":
            with self.game.lock:
                self._json(self.game.state())
        else:
            self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

    def do_POST(self) -> None:
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{self.headers.get('Host')}":
            self._send(HTTPStatus.FORBIDDEN, b"cross-origin request refused", "text/plain")
            return
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 10_000)) or b"{}")
        except (ValueError, json.JSONDecodeError):
            self._send(HTTPStatus.BAD_REQUEST, b"invalid JSON", "text/plain")
            return
        body = body if isinstance(body, Mapping) else {}
        with self.game.lock:
            if self.path == "/api/say":
                self._json(self.game.say(str(body.get("text", ""))))
            elif self.path == "/api/click":
                self._json(self.game.click(str(body.get("option", ""))))
            elif self.path == "/api/new":
                self.game.reset()
                self._json({"kind": "new", "state": self.game.state()})
            else:
                self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

    def _json(self, doc: Mapping[str, Any]) -> None:
        self._send(HTTPStatus.OK, json.dumps(doc).encode(), "application/json")

    def _send(self, status: HTTPStatus, data: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def make_server(backend_name: str = "replay", port: int = 8765, compare: str | None = None) -> ThreadingHTTPServer:
    """The server for one game on 127.0.0.1 (``port=0`` picks a free one); ``compare``: an LLM (OpenRouter model id)
    that writes the move for the same words, shown beside Jev's answer (recorded answers with ``replay``)."""
    llm = None
    if compare is not None and compare != TOP:
        short = compare.split("/")[-1]
        recording = LLMRecording(GAME_LLM / f"llm_{short}_game.jsonl", "replay") if backend_name == "replay" else None
        llm = chess_llm.LLMAnswers(compare, False, recording)
    game = Game(voice.make_backend(backend_name, None), backend_name, llm, top=compare == TOP)
    handler = type("GameHandler", (Handler,), {"game": game})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").strip().splitlines()[0])
    parser.add_argument("--backend", choices=("replay", "live", "sim"), default="replay")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--compare",
        metavar="MODEL|top",
        help="beside Jev: 'top' (Jev's top pick, always played) or an LLM, e.g. openai/gpt-4.1-mini",
    )
    args = parser.parse_args(argv)
    server = make_server(args.backend, args.port, args.compare)
    print(f"voice chess ({args.backend}): http://127.0.0.1:{server.server_address[1]}/  (Ctrl-C stops it)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
