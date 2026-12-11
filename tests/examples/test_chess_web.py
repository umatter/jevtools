"""``examples/chess_web/server.py``: the talking chess board's server, driven over HTTP with the recorded game
(``replay``: Jev's live answers from ``examples/fixtures/chess.cassette.jsonl``, no network)."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.fast

SERVER = Path(__file__).resolve().parents[2] / "examples" / "chess_web" / "server.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("chess_web_server", SERVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["chess_web_server"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def base(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    for variable in ("TYPESAFE_API_KEY", "OPENROUTER_API_KEY", "JEVTOOLS_BACKEND"):
        monkeypatch.delenv(variable, raising=False)
    server = _load().make_server("replay", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _post(base: str, path: str, body: dict[str, Any], origin: str | None = None) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"} | ({"Origin": origin} if origin else {})
    request = urllib.request.Request(base + path, json.dumps(body).encode(), headers, method="POST")
    with urllib.request.urlopen(request, timeout=30) as answer:
        result: dict[str, Any] = json.loads(answer.read())
        return result


def test_the_page_and_the_state(base: str) -> None:
    with urllib.request.urlopen(base + "/", timeout=10) as answer:
        assert b"Talk to the board" in answer.read()
    with urllib.request.urlopen(base + "/api/state", timeout=10) as answer:
        state = json.loads(answer.read())
    assert state["white_to_move"] and state["backend"] == "replay" and len(state["script"]) == 8


def test_the_recorded_game_over_http(base: str) -> None:
    with urllib.request.urlopen(base + "/api/state", timeout=10) as answer:
        script = json.loads(answer.read())["script"]
    kinds = []
    for turn in script:
        a = _post(base, "/api/say", {"text": turn["said"]})
        kinds.append(a["kind"])
        if a["kind"] == "asks":
            assert [o["text"] for o in a["options"]] == ["Nge7: knight g8 to e7", "Nce7: knight c6 to e7"]
            assert [s["san"] for s in a["sure"][:2]] == ["Nge7", "Nce7"]
            a = _post(base, "/api/click", {"option": "ok"})
            assert a["kind"] == "played"
        if a["kind"] == "nothing":
            assert a["sure"][0]["san"] is None and a["sure"][0]["p"] > 0.5  # "none fits" led
    assert kinds == ["played", "played", "played", "played", "nothing", "played", "asks", "played"]
    state = a["state"]
    assert state["history"] == ["e4", "e5", "Bc4", "Nc6", "Qh5", "Nge7", "Qxf7#"] and state["outcome"] == "checkmate"
    assert _post(base, "/api/say", {"text": "pawn to a3"})["kind"] == "error"  # the game is over


def test_a_command_the_recording_lacks_plays_nothing(base: str) -> None:
    a = _post(base, "/api/say", {"text": "castle please"})
    assert a["kind"] == "error" and "not in the recording" in a["message"] and a["state"]["history"] == []
    assert _post(base, "/api/click", {"option": "ok"})["kind"] == "error"  # no question waits


def test_a_post_from_another_origin_is_refused(base: str) -> None:
    with pytest.raises(urllib.error.HTTPError) as refused:
        _post(base, "/api/say", {"text": "King's pawn, two squares up"}, origin="http://elsewhere.example")
    assert refused.value.code == 403
    assert _post(base, "/api/say", {"text": "King's pawn, two squares up"}, origin=base)["kind"] == "played"


def test_compare_shows_what_the_llm_wrote_beside_jevs_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """``--compare`` with ``replay``: gpt-4.1-mini's recorded answers to the same words on the same board."""
    for variable in ("TYPESAFE_API_KEY", "OPENROUTER_API_KEY", "JEVTOOLS_BACKEND"):
        monkeypatch.delenv(variable, raising=False)
    server = _load().make_server("replay", 0, compare="openai/gpt-4.1-mini")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/state", timeout=10) as answer:
            state = json.loads(answer.read())
        assert state["compare"] == "gpt-4.1-mini"
        seen = []
        for turn in state["script"]:
            a = _post(base, "/api/say", {"text": turn["said"]})
            seen.append((a["kind"], a["llm"]["wrote"], a["llm"]["outcome"]))
            if a["kind"] == "asks":
                a = _post(base, "/api/click", {"option": "ok"})
        assert seen[4] == ("nothing", "Qxf7#", "invalid")  # Jev plays nothing; the LLM writes a mate that is not legal
        assert seen[6] == ("asks", "Nxe7", "unclear")  # Jev asks which knight; the LLM's move does not say
        assert a["state"]["history"][-1] == "Qxf7#"  # the board followed Jev
    finally:
        server.shutdown()
        server.server_close()


def test_compare_top_shows_what_jevs_answer_alone_would_play(monkeypatch: pytest.MonkeyPatch) -> None:
    """``--compare top``: the same answers, decided by "play the most probable legal move" (the public demos' rule)."""
    for variable in ("TYPESAFE_API_KEY", "OPENROUTER_API_KEY", "JEVTOOLS_BACKEND"):
        monkeypatch.delenv(variable, raising=False)
    server = _load().make_server("replay", 0, compare="top")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/state", timeout=10) as answer:
            state = json.loads(answer.read())
        assert (state["compare"], state["compare_title"], state["jev_title"]) == (
            "top", "Jev's top pick, always played", "Jev with jevtools")  # fmt: skip
        seen = []
        for turn in state["script"]:
            a = _post(base, "/api/say", {"text": turn["said"]})
            seen.append((a["kind"], a["llm"]["wrote"], a["llm"]["outcome"]))
            if a["kind"] == "asks":
                a = _post(base, "/api/click", {"option": "ok"})
        assert seen[4] == ("nothing", "Bxf7+", "flag")  # "Queen straight to f7": the bishop takes f7 instead
        assert seen[6] == ("asks", "Nge7", "flag")  # "Horsey to e7": one knight, without asking which
        agree = [s for i, s in enumerate(seen) if i not in (4, 6)]
        assert all(kind == "played" and outcome == "played" for kind, _, outcome in agree)
        assert a["state"]["history"][-1] == "Qxf7#"  # the board followed jevtools
    finally:
        server.shutdown()
        server.server_close()
