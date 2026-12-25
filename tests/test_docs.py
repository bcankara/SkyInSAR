# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Static checks of the documents against the package."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def test_architecture_names_every_module():
    text = _read("docs", "architecture.md")
    modules = [p.name for p in (ROOT / "src" / "skyinsar").glob("*.py")]
    assert [m for m in modules if f"`{m}`" not in text] == []


def test_usage_dry_run_sample_has_the_printed_lines():
    text = _read("docs", "usage.md")
    assert "job 1: 6 pairs" not in text
    for line in ("UDP parameters (InSAR_pairs per job):", "Dry run: nothing submitted."):
        assert line in text


def test_usage_search_sample_has_the_printed_footnote():
    footnote = "* suggested burst (best coverage, then edge margin, then shortest gap; see --help)"
    assert footnote in _read("src", "skyinsar", "cli.py")
    assert footnote in _read("docs", "usage.md")
