# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""SkyInSAR logo as a pixel grid, shared by the terminal start screen and the docs.

The mark is a 9 x 5 grid: two point-symmetric strokes, one looking up and one looking
down; the upward tip of the upper stroke is red (the satellite). The name lockup is the mark,
three empty columns and the word "SkyInSAR" in a small pixel font with the same
one-pixel stroke; its ``i`` carries a red dot. Pixels are ``.`` (empty), ``a`` (stroke)
or ``r`` (red).

``docs/assets/make_logo.py`` draws the SVG files from the same grids; keep the two
copies of ``MARK`` and ``FONT`` identical (a test checks it). :func:`cells` packs two
vertically adjacent pixels into one terminal cell with half-block characters, so
pixels stay square. Run ``python -m skyinsar.art`` to print the lockup.
"""

from __future__ import annotations

MARK: list[str] = [
    "....r....",  # upper piece looks up; its tip is the red satellite...
    "....aaaaa",  # ...and runs to the right
    ".........",
    "aaaaa....",  # lower piece runs from the left...
    "....a....",  # ...and looks down
]

# Font rows: "#" is a stroke pixel, "r" a red pixel. Rows 0-6 are cap height down to the
# baseline, rows 7-8 hold the descender of "y".
FONT: dict[str, list[str]] = {
    "S": ["####", "#...", "#...", "####", "...#", "...#", "####", "....", "...."],
    "k": ["#...", "#...", "#..#", "#.#.", "##..", "#.#.", "#..#", "....", "...."],
    "y": ["....", "....", "....", "#..#", "#..#", "#..#", "####", "...#", "####"],
    "I": ["r", ".", "#", "#", "#", "#", "#", ".", "."],
    "n": ["....", "....", "....", "####", "#..#", "#..#", "#..#", "....", "...."],
    "A": ["####", "#..#", "#..#", "####", "#..#", "#..#", "#..#", "....", "...."],
    "R": ["####", "#..#", "#..#", "####", "#.#.", "#..#", "#..#", "....", "...."],
}

NAME = "SkyInSAR"
GAP = 3  # empty columns between the mark and the word
MARK_TOP = 1  # the mark sits on rows 1-5, centred on the cap height (rows 0-6)
ROWS = 9  # lockup height: cap height plus the descender of "y"


def word(text: str = NAME) -> list[str]:
    """Pixel rows of ``text`` (``a`` stroke, ``r`` red), one empty column between letters."""
    rows = [""] * ROWS
    for k, ch in enumerate(text):
        for r in range(ROWS):
            rows[r] += FONT[ch][r].replace("#", "a") + ("." if k < len(text) - 1 else "")
    return rows


def lockup() -> list[str]:
    """The mark and the name side by side (9 rows, 48 columns)."""
    blank = "." * len(MARK[0])
    mark = [blank] * MARK_TOP + MARK + [blank] * (ROWS - MARK_TOP - len(MARK))
    return [m + "." * GAP + w for m, w in zip(mark, word(), strict=True)]


def cells(rows: list[str], *, colour: bool = True) -> list[list[tuple[str, str, str]]]:
    """Pack pixel rows into half-block cells of ``(character, fg, bg)``.

    Each cell is one pixel wide and two pixels tall (an odd last row is padded with an
    empty one). ``fg`` and ``bg`` are ``a`` (stroke), ``r`` (red) or ``.`` (terminal
    default, no fill). A cell whose two pixels differ is ``▀`` (top in fg, bottom in bg)
    or ``▄`` (top in bg, bottom in fg), arranged so that the stroke stays the default
    foreground. Without colour a cell holding two pixels is a full block, so the
    silhouette still reads.
    """
    if len(rows) % 2:
        rows = [*rows, "." * len(rows[0])]
    out: list[list[tuple[str, str, str]]] = []
    for r in range(0, len(rows), 2):
        line: list[tuple[str, str, str]] = []
        for top, bottom in zip(rows[r], rows[r + 1], strict=True):
            if top == "." and bottom == ".":
                line.append((" ", ".", "."))
            elif bottom == ".":
                line.append(("▀", top, "."))
            elif top == ".":
                line.append(("▄", bottom, "."))
            elif top == bottom or not colour:
                line.append(("█", top, "."))
            elif top == "a":  # stroke (default fg) above, red below
                line.append(("▀", "a", bottom))
            else:  # red above, stroke below
                line.append(("▄", "a", top))
        out.append(line)
    return out


if __name__ == "__main__":
    import sys

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    for line in cells(lockup(), colour=False):
        print("".join(ch for ch, _, _ in line).rstrip())
