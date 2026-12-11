"""A small chess move generator for example 09: positions from FEN, legal moves, SAN, check and mate.

Example 09 binds a spoken move to one of :meth:`Board.legal_moves`, so this module decides which moves exist; Jev
never does. ``tests/examples/test_chess.py`` checks it against the standard perft counts (castling, en passant,
promotion, pins and discovered checks). No draw rules beyond stalemate: enough for a demo, not for a tournament.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from typing import Any

FILES = "abcdefgh"
START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
NAMES = {"p": "pawn", "n": "knight", "b": "bishop", "r": "rook", "q": "queen", "k": "king"}
GLYPHS = dict(zip("KQRBNPkqrbnp", "♔♕♖♗♘♙♚♛♜♝♞♟", strict=True))

KNIGHT = ((1, 2), (2, 1), (2, -1), (1, -2), (-1, -2), (-2, -1), (-2, 1), (-1, 2))
KING = ((1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1))
DIAGONAL = ((1, 1), (1, -1), (-1, 1), (-1, -1))
STRAIGHT = ((1, 0), (-1, 0), (0, 1), (0, -1))
CASTLING_SQUARES = ((4, "KQ"), (60, "kq"), (0, "Q"), (7, "K"), (56, "q"), (63, "k"))
"""A move from or to one of these squares (king or rook home) loses these castling rights."""


def square(text: str) -> int:
    """``"e4"`` → 28 (a1 = 0, h8 = 63)."""
    return FILES.index(text[0]) + 8 * (int(text[1]) - 1)


def square_name(index: int) -> str:
    """28 → ``"e4"``."""
    return FILES[index % 8] + str(index // 8 + 1)


def _step(index: int, df: int, dr: int) -> int | None:
    f, r = index % 8 + df, index // 8 + dr
    return r * 8 + f if 0 <= f < 8 and 0 <= r < 8 else None


@dataclass(frozen=True)
class Move:
    start: int
    end: int
    promotion: str | None = None
    """``"q"``, ``"r"``, ``"b"`` or ``"n"``."""

    @property
    def uci(self) -> str:
        return square_name(self.start) + square_name(self.end) + (self.promotion or "")


class Board:
    """A position: 64 squares (white pieces upper case), side to move, castling rights, en passant square."""

    def __init__(self, fen: str = START) -> None:
        placement, side, castling, ep, *counters = fen.split()
        self.squares: list[str | None] = [None] * 64
        for r, row in enumerate(placement.split("/")):
            f = 0
            for ch in row:
                if ch.isdigit():
                    f += int(ch)
                else:
                    self.squares[(7 - r) * 8 + f] = ch
                    f += 1
        self.white = side == "w"
        self.castling = "" if castling == "-" else castling
        self.ep = None if ep == "-" else square(ep)
        self.halfmove = int(counters[0]) if counters else 0
        self.fullmove = int(counters[1]) if len(counters) > 1 else 1

    # -- attacks and moves -------------------------------------------------------------------------------------------

    def _mine(self, piece: str | None, white: bool) -> bool:
        return piece is not None and piece.isupper() == white

    def attacked(self, index: int, by_white: bool) -> bool:
        """Is ``index`` attacked by a piece of that colour?"""
        pawn_rank = -1 if by_white else 1  # a white pawn attacking ``index`` stands one rank below it
        for df in (-1, 1):
            j = _step(index, df, pawn_rank)
            if j is not None and self.squares[j] == ("P" if by_white else "p"):
                return True
        for steps, piece in ((KNIGHT, "n"), (KING, "k")):
            for df, dr in steps:
                j = _step(index, df, dr)
                if j is not None and self.squares[j] == (piece.upper() if by_white else piece):
                    return True
        for directions, pieces in ((DIAGONAL, "bq"), (STRAIGHT, "rq")):
            for df, dr in directions:
                j = _step(index, df, dr)
                while j is not None:
                    p = self.squares[j]
                    if p is not None:
                        if p.isupper() == by_white and p.lower() in pieces:
                            return True
                        break
                    j = _step(j, df, dr)
        return False

    def king(self, white: bool) -> int:
        return self.squares.index("K" if white else "k")

    def is_check(self) -> bool:
        """Is the side to move in check?"""
        return self.attacked(self.king(self.white), by_white=not self.white)

    def _pseudo_moves(self) -> list[Move]:
        moves: list[Move] = []
        white = self.white
        for i, p in enumerate(self.squares):
            if not self._mine(p, white):
                continue
            assert p is not None
            kind = p.lower()
            if kind == "p":
                self._pawn_moves(i, moves)
            elif kind in "nk":
                for df, dr in KNIGHT if kind == "n" else KING:
                    j = _step(i, df, dr)
                    if j is not None and not self._mine(self.squares[j], white):
                        moves.append(Move(i, j))
                if kind == "k":
                    self._castling_moves(i, moves)
            else:
                directions = DIAGONAL if kind == "b" else STRAIGHT if kind == "r" else DIAGONAL + STRAIGHT
                for df, dr in directions:
                    j = _step(i, df, dr)
                    while j is not None and not self._mine(self.squares[j], white):
                        moves.append(Move(i, j))
                        if self.squares[j] is not None:
                            break
                        j = _step(j, df, dr)
        return moves

    def _pawn_moves(self, i: int, moves: list[Move]) -> None:
        white = self.white
        forward = 1 if white else -1
        last_rank = 7 if white else 0

        def add(j: int) -> None:
            if j // 8 == last_rank:
                moves.extend(Move(i, j, promotion) for promotion in "qrbn")
            else:
                moves.append(Move(i, j))

        j = _step(i, 0, forward)
        if j is not None and self.squares[j] is None:
            add(j)
            k = _step(j, 0, forward)
            if i // 8 == (1 if white else 6) and k is not None and self.squares[k] is None:
                moves.append(Move(i, k))
        for df in (-1, 1):
            j = _step(i, df, forward)
            if j is None:
                continue
            target = self.squares[j]
            if (target is not None and not self._mine(target, white)) or j == self.ep:
                add(j)

    def _castling_moves(self, i: int, moves: list[Move]) -> None:
        white = self.white
        home = 4 if white else 60
        if i != home or self.is_check():
            return
        rook = "R" if white else "r"
        for right, rook_from, between, passes in (("K", 7, (5, 6), (5, 6)), ("Q", 0, (1, 2, 3), (3, 2))):
            if (right if white else right.lower()) not in self.castling:
                continue
            offset = 0 if white else 56
            if self.squares[rook_from + offset] != rook:
                continue
            if any(self.squares[s + offset] is not None for s in between):
                continue
            if any(self.attacked(s + offset, by_white=not white) for s in passes):
                continue
            moves.append(Move(i, home + (2 if right == "K" else -2)))

    @cached_property
    def legal(self) -> tuple[Move, ...]:
        """Every legal move of the side to move."""
        mover = self.white
        return tuple(
            m for m in self._pseudo_moves() if not (after := self.push(m)).attacked(after.king(mover), not mover)
        )

    def legal_moves(self) -> tuple[Move, ...]:
        return self.legal

    # -- making a move -----------------------------------------------------------------------------------------------

    def push(self, move: Move) -> Board:
        """The position after ``move`` (a new board; this one is unchanged)."""
        b = Board.__new__(Board)
        b.squares = list(self.squares)
        piece = b.squares[move.start]
        assert piece is not None, f"no piece on {square_name(move.start)}"
        kind, white = piece.lower(), self.white
        captured = b.squares[move.end]
        b.squares[move.end] = (move.promotion.upper() if white else move.promotion) if move.promotion else piece
        b.squares[move.start] = None
        if kind == "p" and move.end == self.ep:  # en passant: the captured pawn is behind the target square
            b.squares[move.end - 8 if white else move.end + 8] = None
            captured = "p"
        if kind == "k" and abs(move.end - move.start) == 2:
            rook_from, rook_to = (
                (move.start + 3, move.start + 1) if move.end > move.start else (move.start - 4, move.start - 1)
            )
            b.squares[rook_to], b.squares[rook_from] = b.squares[rook_from], None
        rights = self.castling
        for home, lost in CASTLING_SQUARES:
            if home in (move.start, move.end):
                rights = "".join(c for c in rights if c not in lost)
        b.castling = rights
        b.ep = (move.start + move.end) // 2 if kind == "p" and abs(move.end - move.start) == 16 else None
        b.halfmove = 0 if kind == "p" or captured else self.halfmove + 1
        b.fullmove = self.fullmove + (0 if white else 1)
        b.white = not white
        return b

    def find(self, uci: str) -> Move | None:
        """The legal move with this UCI text, if any."""
        return next((m for m in self.legal if m.uci == uci), None)

    # -- text --------------------------------------------------------------------------------------------------------

    def is_capture(self, move: Move) -> bool:
        piece = self.squares[move.start]
        return self.squares[move.end] is not None or (piece is not None and piece.lower() == "p" and
                                                      move.end == self.ep)  # fmt: skip

    def san(self, move: Move) -> str:
        """Standard algebraic notation (``Nf3``, ``exd5``, ``O-O``, ``e8=Q#``)."""
        piece = self.squares[move.start]
        assert piece is not None
        kind = piece.lower()
        capture = self.is_capture(move)
        if kind == "k" and abs(move.end - move.start) == 2:
            text = "O-O" if move.end > move.start else "O-O-O"
        elif kind == "p":
            text = (FILES[move.start % 8] + "x" if capture else "") + square_name(move.end)
            text += "=" + move.promotion.upper() if move.promotion else ""
        else:
            rivals = [m.start for m in self.legal
                      if m.end == move.end and m.start != move.start and self.squares[m.start] == piece]  # fmt: skip
            hint = ""
            if rivals:
                if all(s % 8 != move.start % 8 for s in rivals):
                    hint = FILES[move.start % 8]
                elif all(s // 8 != move.start // 8 for s in rivals):
                    hint = str(move.start // 8 + 1)
                else:
                    hint = square_name(move.start)
            text = kind.upper() + hint + ("x" if capture else "") + square_name(move.end)
        after = self.push(move)
        if after.is_check():
            text += "#" if not after.legal else "+"
        return text

    def describe(self, move: Move) -> dict[str, Any]:
        """A registry row for ``move``: the UCI key, SAN, and a plain-words label."""
        piece = self.squares[move.start]
        assert piece is not None
        kind = piece.lower()
        san = self.san(move)
        start, end = square_name(move.start), square_name(move.end)
        if san.startswith("O-O"):
            words = f"castle {'queenside' if san.startswith('O-O-O') else 'kingside'} (king {start} to {end})"
            captured = None
        else:
            words = f"{NAMES[kind]} {start} to {end}"
            target = self.squares[move.end]
            captured = NAMES[target.lower()] if target is not None else ("pawn" if self.is_capture(move) else None)
            if captured:
                words += f", takes the {captured}" + (" en passant" if target is None else "")
        if move.promotion:
            words += f", becomes a {NAMES[move.promotion]}"
        if san.endswith("#"):
            words += ", checkmate"
        elif san.endswith("+"):
            words += ", check"
        return {"uci": move.uci, "san": san, "label": f"{san}: {words}", "piece": NAMES[kind], "from": start,
                "to": end, "captures": captured or ""}  # fmt: skip

    def outcome(self) -> str | None:
        """``"checkmate"``, ``"stalemate"`` or ``None`` while the game goes on."""
        if self.legal:
            return None
        return "checkmate" if self.is_check() else "stalemate"

    def render(self, highlight: tuple[int, ...] = ()) -> str:
        """The board from White's side in Unicode; ``highlight`` squares (the last move) are bracketed."""
        lines = []
        for rank in range(7, -1, -1):
            cells = []
            for f in range(8):
                i = rank * 8 + f
                p = self.squares[i]
                glyph = GLYPHS[p] if p else (" " if (rank + f) % 2 else "·")  # dark squares dotted
                cells.append(f"[{glyph}]" if i in highlight else f" {glyph} ")
            lines.append(f"{rank + 1} " + "".join(cells))
        lines.append("   " + "  ".join(FILES))
        return "\n".join(lines)


def perft(board: Board, depth: int) -> int:
    """The number of leaf positions ``depth`` plies deep (the standard move-generator check)."""
    if depth == 0:
        return 1
    if depth == 1:
        return len(board.legal)
    return sum(perft(board.push(m), depth - 1) for m in board.legal)
