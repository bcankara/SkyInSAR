"""Generate the SkyInSAR logo as plain SVG (no dependencies).

The mark is a 9 x 5 pixel grid (two strokes; the upper one points up to a red satellite);
the name lockup adds the word "SkyInSAR" in a pixel font with the same one-pixel stroke.
Run:  python docs/assets/make_logo.py
Writes logo.svg, logo-dark.svg, logo-mono.svg (mark) and logo-name.svg,
logo-name-dark.svg (lockup).
"""

from pathlib import Path

HERE = Path(__file__).resolve().parent

# MARK and FONT must match src/skyinsar/art.py (a test checks it).
MARK = [
    "....r....",  # upper piece looks up; its tip is the red satellite...
    "....aaaaa",  # ...and runs to the right
    ".........",
    "aaaaa....",  # lower piece runs from the left...
    "....a....",  # ...and looks down
]
FONT = {
    "S": ["####", "#...", "#...", "####", "...#", "...#", "####", "....", "...."],
    "k": ["#...", "#...", "#..#", "#.#.", "##..", "#.#.", "#..#", "....", "...."],
    "y": ["....", "....", "....", "#..#", "#..#", "#..#", "####", "...#", "####"],
    "I": ["r", ".", "#", "#", "#", "#", "#", ".", "."],
    "n": ["....", "....", "....", "####", "#..#", "#..#", "#..#", "....", "...."],
    "A": ["####", "#..#", "#..#", "####", "#..#", "#..#", "#..#", "....", "...."],
    "R": ["####", "#..#", "#..#", "####", "#.#.", "#..#", "#..#", "....", "...."],
}
NAME = "SkyInSAR"
GAP = 3
MARK_TOP = 1
ROWS = 9

LIGHT = {"a": "#1A1A1A", "r": "#C41818"}
DARK = {"a": "#E6EDF3", "r": "#F0545A"}
MONO = {"a": "currentColor", "r": "currentColor"}


def lockup() -> list[str]:
    word = [""] * ROWS
    for k, ch in enumerate(NAME):
        for r in range(ROWS):
            word[r] += FONT[ch][r].replace("#", "a") + ("." if k < len(NAME) - 1 else "")
    blank = "." * len(MARK[0])
    mark = [blank] * MARK_TOP + MARK + [blank] * (ROWS - MARK_TOP - len(MARK))
    return [m + "." * GAP + w for m, w in zip(mark, word, strict=True)]


def svg(grid: list[str], colours: dict[str, str]) -> str:
    """One <rect> per horizontal run of the same colour."""
    w, h = len(grid[0]), len(grid)
    rects = []
    for y, row in enumerate(grid):
        x = 0
        while x < w:
            end = x
            while end < w and row[end] == row[x]:
                end += 1
            if row[x] != ".":
                rects.append(
                    f'<rect x="{x}" y="{y}" width="{end - x}" height="1" fill="{colours[row[x]]}"/>'
                )
            x = end
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" role="img" '
        f'aria-label="SkyInSAR" shape-rendering="crispEdges">{"".join(rects)}</svg>\n'
    )


def main() -> None:
    files = {
        "logo.svg": (MARK, LIGHT),
        "logo-dark.svg": (MARK, DARK),
        "logo-mono.svg": (MARK, MONO),
        "logo-name.svg": (lockup(), LIGHT),
        "logo-name-dark.svg": (lockup(), DARK),
    }
    for name, (grid, colours) in files.items():
        (HERE / name).write_text(svg(grid, colours), encoding="utf-8")


if __name__ == "__main__":
    main()
