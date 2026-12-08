# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Start screen: logo, name, version and a short description (rich only, lazy imported)."""

from __future__ import annotations

import os
import sys
import time
from typing import Any

from skyinsar import __author__, __license__, __version__
from skyinsar.art import GAP, MARK, cells, lockup

DESCRIPTION = "Sentinel-1 InSAR time series from CDSE openEO"
URL = "https://github.com/bcankara/SkyInSAR"
AUTO_CONTINUE_SECONDS = 3.0

RED = "#E0393E"  # the satellite dot; strokes use the terminal's default foreground

LAYOUT_LOCKUP = "lockup"  # mark and name drawn in pixels, two text lines below
LAYOUT_MARK = "mark"  # the mark alone, the two text lines to its right

_LOCKUP_WIDTH = len(MARK[0]) + GAP + 36  # 48 columns
_MARK_WIDTH = len(MARK[0])
_LOCKUP_LINES = 5  # 9 pixel rows
_MARK_LINES = 3  # 5 pixel rows, padded to 6
_TEXT_LINES = 2
_MARGIN = 2  # columns left free at the right edge (and between mark and text)


def _line1() -> str:
    return f"{__version__} · {DESCRIPTION}"


def _line2() -> str:
    return f"{__author__} · {__license__} · {URL}"


def _text_width() -> int:
    return max(len(_line1()), len(_line2()))


def can_encode_blocks(encoding: str | None) -> bool:
    """True when ``encoding`` can represent the half-block characters."""
    try:
        "▀▄█".encode(encoding or "ascii")
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def banner_allowed(*, quiet: bool) -> bool:
    """The banner is for interactive terminals only, never with -q."""
    if quiet:
        return False
    from skyinsar.wizard import is_interactive_tty

    return is_interactive_tty()


def pick_art(width: int, height: int, *, reserve: int = 0, unicode_ok: bool = True) -> str | None:
    """Choose the layout that fits the terminal.

    Returns ``LAYOUT_LOCKUP`` (pixel mark and name, 5 lines, the two text lines below it),
    ``LAYOUT_MARK`` (the mark alone, 3 lines, the two text lines to its right) or ``None``
    (text only, no art). ``reserve`` is the number of lines the caller prints below the
    banner. The text lines must fit the width as well, so the widths below are the larger
    of the art and the text.
    """
    if not unicode_ok:
        return None
    text = _text_width()
    if width >= _MARGIN + max(_LOCKUP_WIDTH, text) and height >= (
        _LOCKUP_LINES + _TEXT_LINES + reserve + 1
    ):
        return LAYOUT_LOCKUP
    if width >= _MARGIN + _MARK_WIDTH + _MARGIN + text and height >= _MARK_LINES + reserve + 1:
        return LAYOUT_MARK
    return None


def _text_lines() -> list[Any]:
    from rich.text import Text

    return [
        Text.assemble((__version__, "dim"), " · ", DESCRIPTION),
        Text.assemble((f"{__author__} · {__license__} · {URL}", "dim")),
    ]


def _append_art(out: Any, rows: list[str], *, colour: bool, texts: dict[int, Any] | None = None):
    """Draw pixel ``rows``; ``texts`` maps a terminal line to text placed on its right."""
    for r, row in enumerate(cells(rows, colour=colour)):
        for char, fg, bg in row:
            fg_style = RED if fg == "r" else ""
            out.append(char, style=f"{fg_style} on {RED}".strip() if bg == "r" else fg_style)
        if texts and r in texts:
            out.append(" " * _MARGIN)
            out.append_text(texts[r])
        out.append("\n")


def build_banner(layout: str | None, *, colour: bool = True) -> Any:
    """Compose the banner as a rich ``Text`` for ``layout`` (see :func:`pick_art`)."""
    from rich.text import Text

    out = Text()
    lines = _text_lines()
    if layout == LAYOUT_LOCKUP:
        _append_art(out, lockup(), colour=colour)
    elif layout == LAYOUT_MARK:
        _append_art(out, MARK, colour=colour, texts={1: lines[0], 2: lines[1]})
        return out
    else:
        out.append("SkyInSAR\n", style="bold")
    for line in lines:
        out.append_text(line)
        out.append("\n")
    return out


def show_banner(console: Any, *, reserve: int = 0) -> bool:
    """Print the banner on ``console``; return True when the logo was drawn."""
    width, height = console.size
    layout = pick_art(
        width, height, reserve=reserve, unicode_ok=can_encode_blocks(console.encoding)
    )
    colour = not (console.no_color or console.color_system is None)
    console.print(build_banner(layout, colour=colour), end="", highlight=False, soft_wrap=True)
    return layout is not None


def wait_for_key(timeout: float = AUTO_CONTINUE_SECONDS) -> None:
    """Block until a key is pressed or ``timeout`` seconds pass (never raises)."""
    try:
        if os.name == "nt":
            import msvcrt

            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if msvcrt.kbhit():
                    msvcrt.getwch()
                    return
                time.sleep(0.05)
            return
        import select
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            if select.select([sys.stdin], [], [], timeout)[0]:
                os.read(fd, 32)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
    except Exception:
        time.sleep(timeout)
