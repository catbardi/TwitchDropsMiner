#!/usr/bin/env python3
"""
Bardi chess prototype (v1)
==========================

One script, four stages:

  1. Capture the chessboard (screenshot, or --image).
  2. Find the board and label every square.
  3. List the legal moves from that position.
  4. Print the best move by material (a short search, no full engine).

OpenCV does not grab the Windows desktop, so the screenshot itself comes from
Pillow (or from mss, if you installed it). Everything after that — board
geometry, square crops, template match, shape match — is OpenCV.

Install:

    pip install opencv-python numpy pillow python-chess

mss is optional and a bit more reliable for multi-monitor capture:

    pip install mss

Examples:

    python bardi_chess_prototype.py --delay 3 --debug
    python bardi_chess_prototype.py --region 100,80,640,640
    python bardi_chess_prototype.py --image board.png --debug
    python bardi_chess_prototype.py --fen "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
    python bardi_chess_prototype.py --calibrate --delay 3
    python bardi_chess_prototype.py --self-test

Recognition order for each occupied square:

  * template, if piece_templates/ was filled by --calibrate
  * the standard starting setup, if the occupied squares match it
  * otherwise a coarse silhouette match against built-in piece shapes

--calibrate is the accurate path. Open the starting position in the same
piece theme you play, then run with --calibrate (and --flipped if you are
looking from Black's side). Later runs match those saved squares.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

# Vision is optional so --fen and the built-in move tests still run
# if OpenCV has not been installed yet.
try:
    import cv2
    import numpy as np
except ImportError:
    cv2 = None
    np = None

try:
    import chess
except ImportError:
    chess = None


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
START_FEN = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
START_ROWS = [
    "rnbqkbnr",
    "pppppppp",
    "........",
    "........",
    "........",
    "........",
    "PPPPPPPP",
    "RNBQKBNR",
]

# Centipawns. The king is unscored: a legal search never captures it.
VALUES = {"p": 100, "n": 320, "b": 330, "r": 500, "q": 900, "k": 0}
INF = 10 ** 9
MATE = 100_000
BOARD_PX = 800
# Ortho-neighbor color gap minus diagonal gap. A real checkerboard scores well above this.
BOARD_SCORE_MIN = 12.0
OCCUPANCY_MIN = 0.015
TEMPLATE_MIN = 0.45
COLOR_DISTANCE = 32.0

KNIGHT_DELTAS = ((1, 2), (2, 1), (-1, 2), (-2, 1), (1, -2), (2, -1), (-1, -2), (-2, -1))
KING_DELTAS = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))
BISHOP_DELTAS = ((1, 1), (1, -1), (-1, 1), (-1, -1))
ROOK_DELTAS = ((1, 0), (-1, 0), (0, 1), (0, -1))


# ---------------------------------------------------------------------------
# Minimal move generator
# Used only when python-chess is not installed. Squares match python-chess:
# a1 = 0 ... h1 = 7, a8 = 56 ... h8 = 63.
# ---------------------------------------------------------------------------

def square_name(sq: int) -> str:
    return chr(ord("a") + sq % 8) + chr(ord("1") + sq // 8)


def parse_square(name: str) -> int | None:
    if len(name) != 2:
        return None
    file = ord(name[0]) - ord("a")
    rank = ord(name[1]) - ord("1")
    if not (0 <= file < 8 and 0 <= rank < 8):
        return None
    return rank * 8 + file


def on_board(file: int, rank: int) -> bool:
    return 0 <= file < 8 and 0 <= rank < 8


def move_uci(move: tuple[int, int, str | None]) -> str:
    text = square_name(move[0]) + square_name(move[1])
    if move[2]:
        text += move[2].lower()
    return text


class MiniBoard:
    """Legal chess moves, including castling, en passant, and promotion.

    A move is (from_square, to_square, promotion_or_None). Pseudo-legal
    moves are filtered by playing them and rejecting any that leave the
    mover's king in check, which also covers pins and discovered checks.
    """

    def __init__(self, fen: str = START_FEN):
        self.squares: list[str | None] = [None] * 64
        self.turn = "w"
        self.castling: set[str] = set()
        self.ep: int | None = None
        self.halfmove = 0
        self.fullmove = 1
        self.parse(fen)

    def parse(self, fen: str) -> None:
        parts = fen.split()
        if len(parts) < 4:
            raise ValueError(f"FEN needs at least 4 fields: {fen}")
        rows = parts[0].split("/")
        if len(rows) != 8:
            raise ValueError("FEN board must have 8 ranks")
        self.squares = [None] * 64
        for rank_index, row in enumerate(rows):
            file = 0
            for ch in row:
                if ch.isdigit():
                    file += int(ch)
                elif ch in "pnbrqkPNBRQK":
                    self.squares[(7 - rank_index) * 8 + file] = ch
                    file += 1
                else:
                    raise ValueError(f"Bad FEN character: {ch}")
            if file != 8:
                raise ValueError(f"Rank {8 - rank_index} does not have 8 squares")
        self.turn = parts[1]
        if self.turn not in ("w", "b"):
            raise ValueError(f"Bad side to move: {self.turn}")
        self.castling = set() if parts[2] == "-" else {ch for ch in parts[2] if ch in "KQkq"}
        self.ep = None if parts[3] == "-" else parse_square(parts[3])
        self.halfmove = int(parts[4]) if len(parts) > 4 else 0
        self.fullmove = int(parts[5]) if len(parts) > 5 else 1

    def copy(self) -> "MiniBoard":
        other = MiniBoard.__new__(MiniBoard)
        other.squares = self.squares[:]
        other.turn = self.turn
        other.castling = set(self.castling)
        other.ep = self.ep
        other.halfmove = self.halfmove
        other.fullmove = self.fullmove
        return other

    def apply(self, move: tuple[int, int, str | None]) -> "MiniBoard":
        frm, to, promo = move
        board = self.copy()
        piece = board.squares[frm]
        if piece is None:
            return board
        captured = board.squares[to]
        # En passant removes the pawn that sits behind the landing square.
        if piece.lower() == "p" and board.ep is not None and to == board.ep and captured is None:
            cap_sq = to - 8 if piece.isupper() else to + 8
            captured = board.squares[cap_sq]
            board.squares[cap_sq] = None
        board.squares[frm] = None
        board.squares[to] = piece
        if promo:
            board.squares[to] = promo.upper() if piece.isupper() else promo.lower()
        if piece.lower() == "k" and abs(to - frm) == 2:
            if to > frm:
                rook_from, rook_to = frm + 3, frm + 1
            else:
                rook_from, rook_to = frm - 4, frm - 1
            board.squares[rook_to] = board.squares[rook_from]
            board.squares[rook_from] = None
        rights = set(board.castling)
        if piece == "K":
            rights -= {"K", "Q"}
        elif piece == "k":
            rights -= {"k", "q"}
        # A rook that leaves its corner, or is captured there, loses that side.
        for corner, right in ((0, "Q"), (7, "K"), (56, "q"), (63, "k")):
            if frm == corner or to == corner:
                rights.discard(right)
        board.castling = rights
        board.ep = None
        from_rank, to_rank = frm // 8, to // 8
        if piece.lower() == "p" and abs(to_rank - from_rank) == 2:
            board.ep = ((from_rank + to_rank) // 2) * 8 + (frm % 8)
        if piece.lower() == "p" or captured:
            board.halfmove = 0
        else:
            board.halfmove += 1
        if piece.islower():
            board.fullmove += 1
        board.turn = "b" if self.turn == "w" else "w"
        return board

    def is_attacked(self, sq: int, by_white: bool) -> bool:
        file, rank = sq % 8, sq // 8
        pawn = "P" if by_white else "p"
        pawn_rank = rank - 1 if by_white else rank + 1
        for df in (-1, 1):
            if on_board(file + df, pawn_rank) and self.squares[pawn_rank * 8 + file + df] == pawn:
                return True
        knight = "N" if by_white else "n"
        for df, dr in KNIGHT_DELTAS:
            ff, rr = file + df, rank + dr
            if on_board(ff, rr) and self.squares[rr * 8 + ff] == knight:
                return True
        king = "K" if by_white else "k"
        for df, dr in KING_DELTAS:
            ff, rr = file + df, rank + dr
            if on_board(ff, rr) and self.squares[rr * 8 + ff] == king:
                return True
        if self._ray(file, rank, BISHOP_DELTAS, by_white, "bq"):
            return True
        if self._ray(file, rank, ROOK_DELTAS, by_white, "rq"):
            return True
        return False

    def _ray(self, file: int, rank: int, deltas, by_white: bool, kinds: str) -> bool:
        # A piece that is not the attacker blocks that one direction only.
        # Returning there would hide a real attack along a later direction.
        for df, dr in deltas:
            ff, rr = file + df, rank + dr
            while on_board(ff, rr):
                piece = self.squares[rr * 8 + ff]
                if piece is not None:
                    if piece.isupper() == by_white and piece.lower() in kinds:
                        return True
                    break
                ff += df
                rr += dr
        return False

    def in_check(self) -> bool:
        king = "K" if self.turn == "w" else "k"
        if king not in self.squares:
            return False
        return self.is_attacked(self.squares.index(king), self.turn == "b")

    def pseudo_moves(self) -> list[tuple[int, int, str | None]]:
        moves: list[tuple[int, int, str | None]] = []
        white = self.turn == "w"
        for sq, piece in enumerate(self.squares):
            if piece is None or piece.isupper() != white:
                continue
            kind = piece.lower()
            if kind == "p":
                moves.extend(self._pawn_moves(sq, piece))
            elif kind == "n":
                moves.extend(self._leaps(sq, KNIGHT_DELTAS, white))
            elif kind == "b":
                moves.extend(self._slides(sq, BISHOP_DELTAS, white))
            elif kind == "r":
                moves.extend(self._slides(sq, ROOK_DELTAS, white))
            elif kind == "q":
                moves.extend(self._slides(sq, BISHOP_DELTAS + ROOK_DELTAS, white))
            elif kind == "k":
                moves.extend(self._leaps(sq, KING_DELTAS, white))
                moves.extend(self._castle_moves(sq, piece))
        return moves

    def _leaps(self, sq: int, deltas, white: bool):
        file, rank = sq % 8, sq // 8
        moves = []
        for df, dr in deltas:
            ff, rr = file + df, rank + dr
            if not on_board(ff, rr):
                continue
            occ = self.squares[rr * 8 + ff]
            if occ is None or (occ.isupper() != white and occ.lower() != "k"):
                moves.append((sq, rr * 8 + ff, None))
        return moves

    def _slides(self, sq: int, deltas, white: bool):
        file, rank = sq % 8, sq // 8
        moves = []
        for df, dr in deltas:
            ff, rr = file + df, rank + dr
            while on_board(ff, rr):
                occ = self.squares[rr * 8 + ff]
                if occ is None:
                    moves.append((sq, rr * 8 + ff, None))
                else:
                    if occ.isupper() != white and occ.lower() != "k":
                        moves.append((sq, rr * 8 + ff, None))
                    break
                ff += df
                rr += dr
        return moves

    def _pawn_moves(self, sq: int, piece: str):
        white = piece.isupper()
        file, rank = sq % 8, sq // 8
        direction = 1 if white else -1
        start_rank = 1 if white else 6
        promo_rank = 7 if white else 0
        moves = []
        one = rank + direction
        if on_board(file, one) and self.squares[one * 8 + file] is None:
            self._add_pawn(moves, sq, one * 8 + file, one == promo_rank)
            two = rank + 2 * direction
            if rank == start_rank and on_board(file, two) and self.squares[two * 8 + file] is None:
                moves.append((sq, two * 8 + file, None))
        for df in (-1, 1):
            tf, tr = file + df, rank + direction
            if not on_board(tf, tr):
                continue
            target = tr * 8 + tf
            occ = self.squares[target]
            if occ is not None and occ.isupper() != white and occ.lower() != "k":
                self._add_pawn(moves, sq, target, tr == promo_rank)
            elif self.ep == target:
                self._add_pawn(moves, sq, target, False)
        return moves

    @staticmethod
    def _add_pawn(moves, frm, to, promote: bool) -> None:
        if promote:
            for promo in ("q", "r", "b", "n"):
                moves.append((frm, to, promo))
        else:
            moves.append((frm, to, None))

    def _castle_moves(self, sq: int, piece: str):
        """King steps two squares. The square it crosses must not be attacked."""
        moves = []
        if piece == "K" and sq == 4 and not self.is_attacked(4, False):
            if (
                "K" in self.castling
                and self.squares[5] is None
                and self.squares[6] is None
                and self.squares[7] == "R"
                and not self.is_attacked(5, False)
                and not self.is_attacked(6, False)
            ):
                moves.append((4, 6, None))
            if (
                "Q" in self.castling
                and self.squares[1] is None
                and self.squares[2] is None
                and self.squares[3] is None
                and self.squares[0] == "R"
                and not self.is_attacked(2, False)
                and not self.is_attacked(3, False)
            ):
                moves.append((4, 2, None))
        elif piece == "k" and sq == 60 and not self.is_attacked(60, True):
            if (
                "k" in self.castling
                and self.squares[61] is None
                and self.squares[62] is None
                and self.squares[63] == "r"
                and not self.is_attacked(61, True)
                and not self.is_attacked(62, True)
            ):
                moves.append((60, 62, None))
            if (
                "q" in self.castling
                and self.squares[57] is None
                and self.squares[58] is None
                and self.squares[59] is None
                and self.squares[56] == "r"
                and not self.is_attacked(58, True)
                and not self.is_attacked(59, True)
            ):
                moves.append((60, 58, None))
        return moves

    def legal_moves(self) -> list[tuple[int, int, str | None]]:
        white = self.turn == "w"
        legal = []
        for move in self.pseudo_moves():
            child = self.apply(move)
            king = "K" if white else "k"
            if king not in child.squares:
                continue
            if not child.is_attacked(child.squares.index(king), not white):
                legal.append(move)
        return legal


def material_white(squares) -> int:
    score = 0
    for piece in squares:
        if piece is None:
            continue
        value = VALUES[piece.lower()]
        score += value if piece.isupper() else -value
    return score


def centrality(to_sq: int) -> int:
    """Higher when the landing square is closer to d4, e4, d5, or e5.

    Used only to break material ties, so the reported 'best' move is stable
    when every capture-free move has the same material.
    """
    file, rank = to_sq % 8, to_sq // 8
    return -min(abs(file - cf) + abs(rank - cr) for cf, cr in ((3, 3), (4, 3), (3, 4), (4, 4)))


# ---------------------------------------------------------------------------
# Search: material only, depth 2 by default. python-chess when it is present.
# ---------------------------------------------------------------------------

def search_position(fen: str, depth: int) -> dict:
    if chess is not None:
        return _search_python_chess(fen, depth)
    return _search_mini(fen, depth)


def _search_python_chess(fen: str, depth: int) -> dict:
    board = chess.Board(fen)
    values = {
        chess.PAWN: 100,
        chess.KNIGHT: 320,
        chess.BISHOP: 330,
        chess.ROOK: 500,
        chess.QUEEN: 900,
    }

    def white_material() -> int:
        score = 0
        for piece_type, value in values.items():
            score += value * len(board.pieces(piece_type, chess.WHITE))
            score -= value * len(board.pieces(piece_type, chess.BLACK))
        return score

    def stm_material() -> int:
        score = white_material()
        return score if board.turn == chess.WHITE else -score

    def ordered():
        victim = {
            chess.PAWN: 1,
            chess.KNIGHT: 3,
            chess.BISHOP: 3,
            chess.ROOK: 5,
            chess.QUEEN: 9,
        }

        def key(move: chess.Move) -> int:
            score = 0
            if board.is_capture(move) or board.is_en_passant(move):
                score += 10
                taken = board.piece_at(move.to_square)
                if taken is not None:
                    score += victim.get(taken.piece_type, 0)
            if move.promotion:
                score += 8
            return score

        return sorted(board.legal_moves, key=key, reverse=True)

    def negamax(ply: int, alpha: int, beta: int) -> int:
        if ply == 0:
            return stm_material()
        moves = ordered()
        if not moves:
            if board.is_check():
                return -MATE
            return 0
        best = -INF
        for move in moves:
            board.push(move)
            try:
                score = -negamax(ply - 1, -beta, -alpha)
            finally:
                board.pop()
            if score > best:
                best = score
            if score > alpha:
                alpha = score
            if alpha >= beta:
                break
        return best

    legal = list(board.legal_moves)
    ranked = []
    for move in legal:
        board.push(move)
        try:
            # Full window at the root so a cutoff cannot hide a better move.
            score = -negamax(depth - 1, -INF, INF)
            mate = board.is_checkmate()
        finally:
            board.pop()
        ranked.append((score, centrality(move.to_square), move.uci(), mate))
    ranked.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return _pack_result(
        fen=board.fen(),
        turn="w" if board.turn == chess.WHITE else "b",
        in_check=board.is_check(),
        legal=[move.uci() for move in legal],
        ranked=ranked,
        generator="python-chess",
        valid=board.is_valid(),
    )


def _search_mini(fen: str, depth: int) -> dict:
    board = MiniBoard(fen)

    def stm_material(node: MiniBoard) -> int:
        score = material_white(node.squares)
        return score if node.turn == "w" else -score

    def ordered(node: MiniBoard):
        def key(move):
            score = 0
            taken = node.squares[move[1]]
            if taken is not None:
                score += 10 + VALUES[taken.lower()] // 100
            elif node.ep == move[1] and node.squares[move[0]] and node.squares[move[0]].lower() == "p":
                score += 10
            if move[2]:
                score += 8
            return score

        return sorted(node.legal_moves(), key=key, reverse=True)

    def negamax(node: MiniBoard, ply: int, alpha: int, beta: int) -> int:
        if ply == 0:
            return stm_material(node)
        moves = ordered(node)
        if not moves:
            return -MATE if node.in_check() else 0
        best = -INF
        for move in moves:
            score = -negamax(node.apply(move), ply - 1, -beta, -alpha)
            if score > best:
                best = score
            if score > alpha:
                alpha = score
            if alpha >= beta:
                break
        return best

    legal = board.legal_moves()
    ranked = []
    for move in legal:
        child = board.apply(move)
        score = -negamax(child, depth - 1, -INF, INF)
        mate = not child.legal_moves() and child.in_check()
        ranked.append((score, centrality(move[1]), move_uci(move), mate))
    ranked.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return _pack_result(
        fen=fen,
        turn=board.turn,
        in_check=board.in_check(),
        legal=[move_uci(move) for move in legal],
        ranked=ranked,
        generator="built-in",
        valid=True,
    )


def _pack_result(fen, turn, in_check, legal, ranked, generator, valid) -> dict:
    return {
        "fen": fen,
        "turn": turn,
        "in_check": in_check,
        "legal": sorted(legal),
        "ranked": ranked,
        "generator": generator,
        "valid": valid,
    }


def format_eval(stm_cp: int, turn: str) -> str:
    """Print material from White's point of view."""
    white_cp = stm_cp if turn == "w" else -stm_cp
    if abs(stm_cp) >= MATE - 100:
        # A positive score means the side to move is the one delivering mate.
        mating = "White" if (stm_cp > 0) == (turn == "w") else "Black"
        return f"checkmate for {mating}"
    return f"{white_cp / 100:+.2f} for White"


def print_search(result: dict, depth: int) -> None:
    legal = result["legal"]
    print(f"Move generator: {result['generator']}")
    if not result["valid"]:
        print("Warning: python-chess says this position is illegal (kings may be touching, or a king is already in check).")
    if result["in_check"]:
        print("The side to move is in check.")
    print(f"Legal moves ({len(legal)}):")
    if not legal:
        if result["in_check"]:
            print("  none — checkmate.")
        else:
            print("  none — stalemate.")
        return
    for index in range(0, len(legal), 10):
        print("  " + " ".join(legal[index:index + 10]))
    best_score, _center, best_uci, mate = result["ranked"][0]
    same = [item for item in result["ranked"] if item[0] == best_score]
    print()
    print(f"Best move: {best_uci}")
    if mate:
        print(f"Material eval: checkmate (depth {depth}).")
    else:
        print(f"Material eval: {format_eval(best_score, result['turn'])} (depth {depth}).")
    if len(same) > 1:
        print(
            f"Tie-break: {len(same)} moves share this material score. "
            "The reported move lands closest to the center, then first in alphabetical order."
        )
    print("Top moves:")
    for score, _center, uci, move_mate in result["ranked"][:5]:
        label = "checkmate" if move_mate else format_eval(score, result["turn"])
        print(f"  {uci}  {label}")


# ---------------------------------------------------------------------------
# Vision. Screenshot -> board quad -> 64 squares -> piece letters.
# ---------------------------------------------------------------------------

def require_vision() -> None:
    if cv2 is None or np is None:
        raise SystemExit(
            "OpenCV and numpy are required for image recognition.\n"
            "    pip install opencv-python numpy pillow python-chess"
        )


def imread_unicode(path: str):
    """cv2.imread breaks on Windows paths that contain non-ASCII characters."""
    data = np.fromfile(path, dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def imwrite_unicode(path: str, image) -> None:
    ext = os.path.splitext(path)[1] or ".png"
    ok, buf = cv2.imencode(ext, image)
    if not ok:
        raise OSError(f"Could not encode image: {path}")
    buf.tofile(path)


def capture_screen(region: tuple[int, int, int, int] | None):
    """Grab the desktop and return a BGR image for OpenCV.

    mss is used when it is installed. Pillow is the fallback and covers a
    normal Windows desktop without an extra package.
    """
    try:
        import mss  # type: ignore

        with mss.mss() as sct:
            if region is None:
                mon = sct.monitors[1]
            else:
                left, top, width, height = region
                mon = {"left": left, "top": top, "width": width, "height": height}
            raw = np.array(sct.grab(mon))
            return raw[:, :, :3].copy()
    except Exception:
        try:
            from PIL import ImageGrab
        except ImportError as exc:
            raise SystemExit(
                "Screen capture needs Pillow or mss.\n"
                "    pip install pillow"
            ) from exc
        bbox = None
        if region is not None:
            left, top, width, height = region
            bbox = (left, top, left + width, top + height)
        rgb = ImageGrab.grab(bbox=bbox)
        return cv2.cvtColor(np.array(rgb), cv2.COLOR_RGB2BGR)


def order_corners(pts) -> "np.ndarray":
    """Return corners as top-left, top-right, bottom-right, bottom-left."""
    pts = np.array(pts, dtype=np.float32).reshape(4, 2)
    total = pts.sum(axis=1)
    diff = np.diff(pts, axis=1).reshape(-1)
    ordered = np.zeros((4, 2), dtype=np.float32)
    ordered[0] = pts[np.argmin(total)]
    ordered[2] = pts[np.argmax(total)]
    ordered[1] = pts[np.argmin(diff)]
    ordered[3] = pts[np.argmax(diff)]
    return ordered


def warp_board(image, corners):
    dst = np.array(
        [[0, 0], [BOARD_PX - 1, 0], [BOARD_PX - 1, BOARD_PX - 1], [0, BOARD_PX - 1]],
        dtype=np.float32,
    )
    matrix = cv2.getPerspectiveTransform(order_corners(corners), dst)
    return cv2.warpPerspective(image, matrix, (BOARD_PX, BOARD_PX))


def corner_bgr(cell):
    """Median color of the four corners. Piece sprites usually sit in the middle."""
    height, width = cell.shape[:2]
    cs_y = max(2, int(height * 0.12))
    cs_x = max(2, int(width * 0.12))
    patches = (
        cell[0:cs_y, 0:cs_x],
        cell[0:cs_y, width - cs_x:width],
        cell[height - cs_y:height, 0:cs_x],
        cell[height - cs_y:height, width - cs_x:width],
    )
    pixels = np.concatenate([patch.reshape(-1, 3) for patch in patches], axis=0)
    return np.median(pixels, axis=0).astype(np.float32)


def checkerboard_score(board) -> float:
    """High when orthogonal squares differ and diagonal squares agree.

    Corners are sampled so a piece standing in the middle does not hide the
    square color underneath it.
    """
    if board is None or board.size == 0:
        return -1e9
    cell_h = board.shape[0] // 8
    cell_w = board.shape[1] // 8
    if cell_h < 8 or cell_w < 8:
        return -1e9
    means = np.zeros((8, 8, 3), np.float32)
    for rank in range(8):
        for file in range(8):
            tile = board[rank * cell_h:(rank + 1) * cell_h, file * cell_w:(file + 1) * cell_w]
            means[rank, file] = corner_bgr(tile)
    ortho = []
    diag = []
    for rank in range(8):
        for file in range(8):
            if file + 1 < 8:
                ortho.append(np.linalg.norm(means[rank, file] - means[rank, file + 1]))
            if rank + 1 < 8:
                ortho.append(np.linalg.norm(means[rank, file] - means[rank + 1, file]))
            if rank + 1 < 8 and file + 1 < 8:
                diag.append(np.linalg.norm(means[rank, file] - means[rank + 1, file + 1]))
    if not ortho or not diag:
        return -1e9
    return float(np.mean(ortho) - np.mean(diag))


def board_candidates(image):
    """Quadrilaterals that could be the outer edge of a board."""
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blur, 40, 120)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
    contours, _hier = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    height, width = gray.shape
    min_area = 0.04 * height * width
    found = []
    contours = sorted(contours, key=cv2.contourArea, reverse=True)[:25]
    for cnt in contours:
        area = cv2.contourArea(cnt)
        if area < min_area:
            continue
        peri = cv2.arcLength(cnt, True)
        for eps in (0.015, 0.03, 0.05):
            approx = cv2.approxPolyDP(cnt, eps * peri, True)
            if len(approx) == 4 and cv2.isContourConvex(approx):
                corners = order_corners(approx)
                if _square_like(corners):
                    found.append(corners)
                break
        rect = cv2.minAreaRect(cnt)
        rw, rh = rect[1]
        if min(rw, rh) < 40:
            continue
        if max(rw, rh) / max(1.0, min(rw, rh)) > 1.35:
            continue
        box = order_corners(cv2.boxPoints(rect))
        if _square_like(box):
            found.append(box)
    return found


def _square_like(corners) -> bool:
    sides = [float(np.linalg.norm(corners[i] - corners[(i + 1) % 4])) for i in range(4)]
    short, long = min(sides), max(sides)
    return short >= 40 and long / short <= 1.35


def locate_board(image):
    """Return a square board image and how checkerboard-like it is.

    The whole frame is scored too, so a screenshot that is already cropped
    to the board still works.
    """
    best_img = None
    best_score = -1e9
    resized = cv2.resize(image, (BOARD_PX, BOARD_PX), interpolation=cv2.INTER_AREA)
    best_img, best_score = resized, checkerboard_score(resized)
    for corners in board_candidates(image):
        warped = warp_board(image, corners)
        score = checkerboard_score(warped)
        if score > best_score:
            best_img, best_score = warped, score
    return best_img, best_score


def split_cells(board):
    height, width = board.shape[:2]
    cell_h, cell_w = height // 8, width // 8
    cells = []
    for rank in range(8):
        row = []
        for file in range(8):
            row.append(board[rank * cell_h:(rank + 1) * cell_h, file * cell_w:(file + 1) * cell_w].copy())
        cells.append(row)
    return cells


def luma_of(bgr) -> float:
    weights = np.array([0.114, 0.587, 0.299], np.float32)
    return float(np.dot(np.array(bgr, dtype=np.float32), weights))


def piece_mask(cell):
    """Binary mask of pixels that differ from the square's own corner color."""
    board_color = corner_bgr(cell)
    dist = np.linalg.norm(cell.astype(np.float32) - board_color, axis=2)
    mask = np.zeros(dist.shape, np.uint8)
    mask[dist > COLOR_DISTANCE] = 255
    height, width = mask.shape
    border = max(2, int(min(height, width) * 0.08))
    mask[:border, :] = 0
    mask[-border:, :] = 0
    mask[:, :border] = 0
    mask[:, -border:] = 0
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    count, labels, stats, _cent = cv2.connectedComponentsWithStats(mask, 8)
    if count <= 1:
        return None, board_color
    # Label 0 is the background.
    index = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    area_frac = stats[index, cv2.CC_STAT_AREA] / float(height * width)
    if area_frac < OCCUPANCY_MIN:
        return None, board_color
    clean = np.zeros_like(mask)
    clean[labels == index] = 255
    return clean, board_color


def paint_piece(image, kind: str, color, ox: int, oy: int, size: int) -> None:
    """Draw a distinct v1 silhouette. Used as the shape prototype and in --self-test.

    Real website pieces do not look like these drawings. That is why
    --calibrate (template match against the theme you actually play) is the
    path that works on a live board. These shapes only separate pawn, rook,
    knight, bishop, queen, and king when the picture is this simple.
    """
    color = tuple(int(channel) for channel in color)

    def point(fx: float, fy: float):
        return (int(ox + fx * size), int(oy + fy * size))

    if kind == "p":
        cv2.circle(image, point(0.50, 0.62), max(2, int(size * 0.16)), color, -1)
    elif kind == "r":
        cv2.rectangle(image, point(0.30, 0.28), point(0.70, 0.76), color, -1)
    elif kind == "n":
        pts = np.array([
            point(0.62, 0.76), point(0.34, 0.76), point(0.36, 0.50), point(0.26, 0.40),
            point(0.34, 0.24), point(0.58, 0.28), point(0.74, 0.46), point(0.56, 0.54),
        ], np.int32)
        cv2.fillPoly(image, [pts], color)
    elif kind == "b":
        pts = np.array([point(0.50, 0.16), point(0.30, 0.76), point(0.70, 0.76)], np.int32)
        cv2.fillPoly(image, [pts], color)
    elif kind == "q":
        cv2.rectangle(image, point(0.38, 0.36), point(0.62, 0.78), color, -1)
        for fx in (0.34, 0.50, 0.66):
            cv2.circle(image, point(fx, 0.30), max(2, int(size * 0.10)), color, -1)
    elif kind == "k":
        cv2.rectangle(image, point(0.42, 0.36), point(0.58, 0.78), color, -1)
        cv2.rectangle(image, point(0.46, 0.14), point(0.54, 0.42), color, -1)
        cv2.rectangle(image, point(0.34, 0.20), point(0.66, 0.30), color, -1)


def shape_prototypes(size: int = 80) -> dict[str, "np.ndarray"]:
    masks = {}
    for kind in "pnbrqk":
        canvas = np.zeros((size, size, 3), np.uint8)
        paint_piece(canvas, kind, (255, 255, 255), 0, 0, size)
        masks[kind] = cv2.cvtColor(canvas, cv2.COLOR_BGR2GRAY)
    return masks


_SHAPE_PROTOS = None


def classify_shape(mask) -> tuple[str, float]:
    """Match the piece blob against the six built-in silhouettes, both facings."""
    global _SHAPE_PROTOS
    if _SHAPE_PROTOS is None:
        _SHAPE_PROTOS = shape_prototypes()
    resized = cv2.resize(mask, (80, 80), interpolation=cv2.INTER_NEAREST)
    flipped = cv2.flip(resized, 1)
    best_kind, best_score = "p", -1.0
    for kind, proto in _SHAPE_PROTOS.items():
        forward = float(cv2.matchTemplate(resized, proto, cv2.TM_CCOEFF_NORMED)[0, 0])
        mirror = float(cv2.matchTemplate(flipped, proto, cv2.TM_CCOEFF_NORMED)[0, 0])
        score = max(forward, mirror)
        if score > best_score:
            best_kind, best_score = kind, score
    return best_kind, best_score


def template_stem(piece: str, shade: str) -> str:
    # "wP_light" / "bP_light". A plain "P" and "p" would collide on Windows.
    side = "w" if piece.isupper() else "b"
    return f"{side}{piece.upper()}_{shade}"


def load_templates(folder: str) -> dict[str, "np.ndarray"]:
    templates = {}
    if not folder or not os.path.isdir(folder):
        return templates
    for name in os.listdir(folder):
        if not name.lower().endswith(".png"):
            continue
        image = imread_unicode(os.path.join(folder, name))
        if image is not None:
            templates[os.path.splitext(name)[0]] = image
    return templates


def template_crop(tmpl):
    """Crop a template down to the piece so it can slide inside a square.

    Matching a full square against a full square breaks when the warp shifts
    a small piece by a few pixels: the square color dominates the score and a
    pawn can lose to a knight. Searching the piece crop across the square
    keeps the match attached to the silhouette.
    """
    gray = cv2.cvtColor(tmpl, cv2.COLOR_BGR2GRAY) if tmpl.ndim == 3 else tmpl
    mask, _board = piece_mask(tmpl)
    if mask is None:
        border = max(1, min(gray.shape[:2]) // 20)
        return gray[border:-border, border:-border]
    ys, xs = np.where(mask > 0)
    pad = 2
    y0 = max(0, int(ys.min()) - pad)
    y1 = min(gray.shape[0], int(ys.max()) + 1 + pad)
    x0 = max(0, int(xs.min()) - pad)
    x1 = min(gray.shape[1], int(xs.max()) + 1 + pad)
    crop = gray[y0:y1, x0:x1]
    return crop if crop.size else gray


def match_template(cell, templates: dict, shade: str) -> tuple[str | None, float]:
    gray = cv2.cvtColor(cell, cv2.COLOR_BGR2GRAY)
    best_piece, best_score = None, -1.0
    height, width = gray.shape[:2]
    for key, tmpl in templates.items():
        if "_" not in key:
            continue
        side_piece, tmpl_shade = key.rsplit("_", 1)
        if tmpl_shade != shade or len(side_piece) != 2:
            continue
        letter = side_piece[1]
        piece = letter if side_piece[0] == "w" else letter.lower()
        crop = template_crop(tmpl)
        if crop.shape[0] >= height or crop.shape[1] >= width:
            crop = cv2.resize(
                crop,
                (max(1, width - 4), max(1, height - 4)),
                interpolation=cv2.INTER_AREA,
            )
        score = float(cv2.matchTemplate(gray, crop, cv2.TM_CCOEFF_NORMED).max())
        if score > best_score:
            best_piece, best_score = piece, score
    return best_piece, best_score


def expand_row(text: str) -> list[str | None]:
    squares: list[str | None] = []
    for ch in text:
        if ch == ".":
            squares.append(None)
        elif ch.isdigit():
            squares.extend([None] * int(ch))
        else:
            squares.append(ch)
    if len(squares) != 8:
        raise ValueError(f"Rank does not have 8 squares: {text}")
    return squares


def start_grid() -> list[list[str | None]]:
    return [expand_row(row) for row in START_ROWS]


def occupancy_code(grid) -> list[str]:
    rows = []
    for row in grid:
        text = []
        for piece in row:
            if piece is None:
                text.append(".")
            elif piece.isupper():
                text.append("W")
            else:
                text.append("b")
        rows.append("".join(text))
    return rows


def matches_start_occupancy(grid) -> bool:
    return occupancy_code(grid) == occupancy_code(start_grid())


def square_colors_are_light(cells) -> list[list[bool]]:
    """True on the lighter of the two checkerboard colors."""
    even_luma = []
    odd_luma = []
    for rank in range(8):
        for file in range(8):
            value = luma_of(corner_bgr(cells[rank][file]))
            if (rank + file) % 2 == 0:
                even_luma.append(value)
            else:
                odd_luma.append(value)
    even_is_light = float(np.mean(even_luma)) >= float(np.mean(odd_luma))
    lights = []
    for rank in range(8):
        lights.append([even_is_light if (rank + file) % 2 == 0 else not even_is_light for file in range(8)])
    return lights


def recognize_grid(cells, templates: dict):
    """Return an 8x8 grid of FEN letters, plus notes about how each piece was read."""
    lights = square_colors_are_light(cells)
    occupancy: list[list[str | None]] = [[None] * 8 for _ in range(8)]
    masks = [[None] * 8 for _ in range(8)]
    for rank in range(8):
        for file in range(8):
            mask, board_color = piece_mask(cells[rank][file])
            masks[rank][file] = mask
            if mask is None:
                continue
            pixels = cells[rank][file][mask > 0]
            piece_l = luma_of(pixels.mean(axis=0))
            board_l = luma_of(board_color)
            if abs(piece_l - board_l) < 12:
                white = piece_l >= 140
            else:
                white = piece_l > board_l
            occupancy[rank][file] = "W" if white else "b"

    notes: list[str] = []
    counts = {"template": 0, "start": 0, "shape": 0}
    low_shape: list[str] = []
    grid: list[list[str | None]] = [[None] * 8 for _ in range(8)]

    use_start = matches_start_occupancy(occupancy) and not templates
    if use_start:
        notes.append("Occupied squares match the starting position, so the usual pieces were used.")
        return start_grid(), notes, {"start": 32, "template": 0, "shape": 0}, lights

    if templates:
        notes.append(f"Using {len(templates)} calibrated template(s).")
    else:
        notes.append(
            "No piece templates yet. Unknown squares are matched to coarse built-in silhouettes. "
            "Run --calibrate on the starting position of your piece theme for a real board."
        )

    for rank in range(8):
        for file in range(8):
            if occupancy[rank][file] is None:
                continue
            shade = "light" if lights[rank][file] else "dark"
            piece = None
            if templates:
                guessed, score = match_template(cells[rank][file], templates, shade)
                if guessed is not None and score >= TEMPLATE_MIN:
                    piece = guessed
                    counts["template"] += 1
            if piece is None:
                kind, score = classify_shape(masks[rank][file])
                piece = kind.upper() if occupancy[rank][file] == "W" else kind
                counts["shape"] += 1
                if score < 0.35:
                    low_shape.append(alg_square(rank, file))
            # Keep the color we measured even if a template from the other side scored well.
            if occupancy[rank][file] == "W":
                piece = piece.upper()
            else:
                piece = piece.lower()
            grid[rank][file] = piece

    if low_shape:
        notes.append("Low-confidence shape guesses: " + ", ".join(low_shape) + ".")
    return grid, notes, counts, lights


def alg_square(rank: int, file: int) -> str:
    return chr(ord("a") + file) + str(8 - rank)


def infer_castling(grid, disabled: bool) -> str:
    if disabled:
        return "-"
    rights = ""
    rank1 = grid[7]
    rank8 = grid[0]
    if rank1[4] == "K":
        if rank1[7] == "R":
            rights += "K"
        if rank1[0] == "R":
            rights += "Q"
    if rank8[4] == "k":
        if rank8[7] == "r":
            rights += "k"
        if rank8[0] == "r":
            rights += "q"
    return rights or "-"


def grid_to_fen(grid, turn: str, castling: str) -> str:
    rows = []
    for rank in range(8):
        empty = 0
        parts: list[str] = []
        for file in range(8):
            piece = grid[rank][file]
            if piece is None:
                empty += 1
                continue
            if empty:
                parts.append(str(empty))
                empty = 0
            parts.append(piece)
        if empty:
            parts.append(str(empty))
        rows.append("".join(parts))
    return f"{'/'.join(rows)} {turn} {castling or '-'} - 0 1"


def ascii_board(grid) -> str:
    lines = ["  +-----------------+"]
    for rank in range(8):
        cells = [grid[rank][file] or "." for file in range(8)]
        lines.append(f"{8 - rank} | {' '.join(cells)} |")
    lines.append("  +-----------------+")
    lines.append("    a b c d e f g h")
    return "\n".join(lines)


def annotate(board, grid):
    out = board.copy()
    height, width = out.shape[:2]
    cell_h, cell_w = height // 8, width // 8
    for rank in range(8):
        for file in range(8):
            x, y = file * cell_w, rank * cell_h
            cv2.rectangle(out, (x, y), (x + cell_w, y + cell_h), (40, 180, 40), 1)
            label = grid[rank][file] or "."
            cv2.putText(
                out, label, (x + 6, y + cell_h - 10),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (20, 20, 220), 2, cv2.LINE_AA,
            )
    return out


def save_templates(cells, lights, folder: str) -> int:
    os.makedirs(folder, exist_ok=True)
    saved = 0
    for rank in range(8):
        for file in range(8):
            piece = start_grid()[rank][file]
            if piece is None:
                continue
            shade = "light" if lights[rank][file] else "dark"
            path = os.path.join(folder, template_stem(piece, shade) + ".png")
            imwrite_unicode(path, cells[rank][file])
            saved += 1
    return saved


def read_position(image, templates, turn: str, flipped: bool, no_castle: bool):
    board, score = locate_board(image)
    if score < BOARD_SCORE_MIN:
        raise SystemExit(
            f"Could not find a chessboard (checkerboard score {score:.1f}). "
            "Crop it with --region left,top,width,height, or pass --image. "
            "Add --debug to save the frame that was searched."
        )
    if flipped:
        board = cv2.rotate(board, cv2.ROTATE_180)
    cells = split_cells(board)
    grid, notes, counts, lights = recognize_grid(cells, templates)
    kings_w = sum(piece == "K" for row in grid for piece in row)
    kings_b = sum(piece == "k" for row in grid for piece in row)
    if kings_w != 1 or kings_b != 1:
        notes.append(f"Expected one king per side, found white={kings_w} black={kings_b}.")
    castling = infer_castling(grid, no_castle)
    fen = grid_to_fen(grid, turn, castling)
    return {
        "board": board,
        "score": score,
        "grid": grid,
        "fen": fen,
        "notes": notes,
        "counts": counts,
        "lights": lights,
        "cells": cells,
    }


# ---------------------------------------------------------------------------
# Self-test image. A green margin around a drawn board, so detection has to
# find the board instead of assuming the whole picture is one.
# ---------------------------------------------------------------------------

def render_grid(grid, cell: int = 80, margin: int = 36):
    board = cell * 8
    image = np.full((board + 2 * margin, board + 2 * margin, 3), (40, 140, 40), np.uint8)
    # BGR. Top-left is light, which makes a1 (bottom-left) dark, as on a real board.
    light = (181, 217, 240)
    dark = (99, 136, 181)
    for rank in range(8):
        for file in range(8):
            color = light if (rank + file) % 2 == 0 else dark
            x = margin + file * cell
            y = margin + rank * cell
            cv2.rectangle(image, (x, y), (x + cell, y + cell), color, -1)
            piece = grid[rank][file]
            if piece:
                ink = (245, 245, 245) if piece.isupper() else (20, 20, 20)
                paint_piece(image, piece.lower(), ink, x, y, cell)
    return image


def placement_of(fen: str) -> str:
    return fen.split()[0]


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

COMPARE_FENS = [
    START_FEN,
    "rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq e3 0 1",
    "rnbqkbnr/pppp1ppp/8/4p3/4P3/8/PPPP1PPP/RNBQKBNR w KQkq - 0 2",
    "rnbqkbnr/ppp1pppp/8/3p4/4P3/8/PPPP1PPP/RNBQKBNR w KQkq d6 0 2",
    "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQ - 0 1",
    "r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1",
    "r3k2r/8/8/8/8/8/8/R3K2R b KQkq - 0 1",
    "6r1/8/8/8/8/8/8/4K2R w K - 0 1",
    "4r3/8/8/8/8/8/8/4K2R w K - 0 1",
    "4r3/8/8/8/8/8/4N3/4K3 w - - 0 1",
    "8/P7/8/8/8/8/8/k6K w - - 0 1",
    "1q2k3/P7/8/8/8/8/8/7K w - - 0 1",
    "rnbqkbnr/p1pppppp/8/1p6/2P5/8/PP1PPPPP/RNBQKBNR b KQkq c3 0 1",
    "4k3/8/8/pP6/8/8/8/4K3 w - a6 0 1",
    "r3k2r/p1ppqpb1/bn2pnp1/3PN3/1p2P3/2N2Q1p/PPPBBPPP/R3K2R w KQkq - 0 1",
    "6k1/8/8/8/8/6q1/8/6QK w - - 0 1",
    "6k1/6p1/8/8/8/8/8/6QK w - - 0 1",
]


def self_test() -> None:
    print("Self-test: built-in move generator")
    if chess is None:
        mini_start = {move_uci(move) for move in MiniBoard(START_FEN).legal_moves()}
        if len(mini_start) != 20:
            raise AssertionError(f"start position should have 20 legal moves, got {len(mini_start)}")
        print("  python-chess is not installed; checked the start position (20 moves) only.")
        print("  pip install python-chess   # then re-run --self-test for a full comparison")
    else:
        for fen in COMPARE_FENS:
            mini = {move_uci(move) for move in MiniBoard(fen).legal_moves()}
            official = {move.uci() for move in chess.Board(fen).legal_moves}
            if mini != official:
                raise AssertionError(
                    f"Move list mismatch for {fen}\n"
                    f"  only built-in: {sorted(mini - official)}\n"
                    f"  only python-chess: {sorted(official - mini)}"
                )
        print(f"  matched python-chess on {len(COMPARE_FENS)} positions.")

    win = search_position("6k1/8/8/8/8/6q1/8/6QK w - - 0 1", 2)
    if win["ranked"][0][2] != "g1g3" or win["ranked"][0][0] < 800:
        raise AssertionError(f"Expected the queen capture g1g3, got {win['ranked'][:3]}")
    poison = search_position("6k1/6p1/8/8/8/8/8/6QK w - - 0 1", 2)
    if poison["ranked"][0][2] == "g1g7" or poison["ranked"][0][0] < 500:
        raise AssertionError(f"Depth 2 should refuse the poisoned queen capture, got {poison['ranked'][:3]}")
    opening = search_position(START_FEN, 2)
    if opening["ranked"][0][2] != "d2d4":
        raise AssertionError(f"Equal material should tie-break to d2d4, got {opening['ranked'][0]}")
    print("  material search picks the queen capture and refuses the poisoned one.")

    require_vision()
    print("Self-test: board detection and piece labels")
    start_image = render_grid(start_grid())
    seen = read_position(start_image, {}, "w", flipped=False, no_castle=False)
    if placement_of(seen["fen"]) != placement_of(START_FEN):
        raise AssertionError(f"Start image was read as {seen['fen']}")
    if seen["score"] < BOARD_SCORE_MIN:
        raise AssertionError(f"Board score too low: {seen['score']}")
    print(f"  starting position recovered (board score {seen['score']:.1f}).")

    sample_rows = ["1n2k3", "p7", "8", "8", "3Q4", "8", "4P3", "4K3"]
    sample = [expand_row(row) for row in sample_rows]
    sample_image = render_grid(sample)
    mid = read_position(sample_image, {}, "w", flipped=False, no_castle=False)
    if placement_of(mid["fen"]) != "1n2k3/p7/8/8/3Q4/8/4P3/4K3":
        raise AssertionError(
            "Shape recognition missed the sample position:\n"
            + ascii_board(mid["grid"])
        )
    print("  silhouette match recovered the sample position.")

    import shutil
    import tempfile

    folder = tempfile.mkdtemp(prefix="bardi_chess_")
    try:
        save_templates(seen["cells"], seen["lights"], folder)
        templates = load_templates(folder)
        again = read_position(start_image, templates, "w", flipped=False, no_castle=False)
        if placement_of(again["fen"]) != placement_of(START_FEN):
            raise AssertionError(f"Template match failed: {again['fen']}")
        if again["counts"]["template"] < 32:
            raise AssertionError(f"Expected templates to label every piece, counts={again['counts']}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("  calibrate + template match round-trip passed.")
    print("Self-test passed.")


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def parse_region(text: str) -> tuple[int, int, int, int]:
    parts = [int(piece.strip()) for piece in text.split(",")]
    if len(parts) != 4 or parts[2] <= 0 or parts[3] <= 0:
        raise SystemExit("--region needs four positive integers: left,top,width,height")
    return parts[0], parts[1], parts[2], parts[3]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Bardi chess prototype: see a board, list legal moves, print a material-best move.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  python bardi_chess_prototype.py --delay 3 --debug\n"
            "  python bardi_chess_prototype.py --fen \"8/8/8/4q3/8/8/4Q3/K6k w - - 0 1\"\n"
            "  python bardi_chess_prototype.py --calibrate --image start.png\n"
            "  python bardi_chess_prototype.py --self-test"
        ),
    )
    parser.add_argument("--image", help="Read this image instead of capturing the screen")
    parser.add_argument("--region", help="Screenshot crop as left,top,width,height")
    parser.add_argument("--fen", help="Skip vision and analyse this FEN")
    parser.add_argument("--turn", choices=("w", "b"), default="w", help="Side to move when reading an image (default: white)")
    parser.add_argument("--flipped", action="store_true", help="The board is shown from Black's side")
    parser.add_argument("--depth", type=int, default=2, help="Search depth in plies (default: 2)")
    parser.add_argument("--delay", type=float, default=0.0, help="Seconds to wait before the screenshot")
    parser.add_argument("--calibrate", action="store_true", help="Save piece templates from a starting position")
    parser.add_argument("--templates", default=os.path.join(SCRIPT_DIR, "piece_templates"), help="Template folder")
    parser.add_argument("--no-castle", action="store_true", help="Do not guess castling rights from the corner pieces")
    parser.add_argument("--debug", action="store_true", help="Save bardi_chess_debug.png next to this script")
    parser.add_argument("--show", action="store_true", help="Pop up the detected board for a few seconds")
    parser.add_argument("--self-test", action="store_true", help="Check move lists, search, and a drawn board")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.depth < 1:
        raise SystemExit("--depth must be at least 1")
    if args.self_test:
        self_test()
        return 0

    if args.fen:
        print(f"FEN: {args.fen}")
        try:
            result = search_position(args.fen, args.depth)
        except Exception as exc:
            raise SystemExit(f"Could not read that FEN: {exc}") from exc
        print_search(result, args.depth)
        return 0

    require_vision()
    if args.delay > 0 and not args.image:
        print(f"Capturing the screen in {args.delay:.0f}s. Put the chessboard in view.")
        time.sleep(args.delay)

    if args.image:
        if not os.path.isfile(args.image):
            raise SystemExit(f"Image not found: {args.image}")
        image = imread_unicode(args.image)
        if image is None:
            raise SystemExit(f"Could not read image: {args.image}")
        print(f"Source: {args.image}")
    else:
        region = parse_region(args.region) if args.region else None
        image = capture_screen(region)
        print("Source: screenshot")

    templates = load_templates(args.templates)
    debug_path = os.path.join(SCRIPT_DIR, "bardi_chess_debug.png")
    try:
        seen = read_position(image, templates, args.turn, args.flipped, args.no_castle)
    except SystemExit:
        if args.debug:
            imwrite_unicode(debug_path, image)
            print(f"Saved the searched frame to {debug_path}")
        raise

    print(f"Board score: {seen['score']:.1f}")
    counts = seen["counts"]
    print(
        "Recognition:"
        f" templates={counts['template']}"
        f" start-position={counts['start']}"
        f" shape={counts['shape']}"
    )
    for note in seen["notes"]:
        print(f"Note: {note}")
    print()
    print(ascii_board(seen["grid"]))
    print()
    print(f"FEN: {seen['fen']}")
    side = "White" if args.turn == "w" else "Black"
    print(f"Assumed side to move: {side}. Pass --turn to change it.")
    print("Castling rights are guessed from the corner pieces. Pass --no-castle to disable that.")
    print()

    if args.calibrate:
        occ = [[None if piece is None else ("W" if piece.isupper() else "b") for piece in row] for row in seen["grid"]]
        if not matches_start_occupancy(occ):
            raise SystemExit(
                "Refusing to calibrate: this is not a starting position. "
                "Show the initial setup (use --flipped from Black's side) and run again."
            )
        saved = save_templates(seen["cells"], seen["lights"], args.templates)
        print(f"Saved {saved} square templates to {args.templates}")
        print()

    if args.debug:
        imwrite_unicode(debug_path, annotate(seen["board"], seen["grid"]))
        print(f"Saved the labelled board to {debug_path}")
        print()
    if args.show:
        cv2.imshow("Bardi chess", annotate(seen["board"], seen["grid"]))
        cv2.waitKey(4000)
        cv2.destroyAllWindows()

    try:
        result = search_position(seen["fen"], args.depth)
    except Exception as exc:
        raise SystemExit(f"Recognized the board, but could not search it: {exc}") from exc
    print_search(result, args.depth)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        # Allow piping the move list into `more` without a traceback.
        sys.exit(0)
