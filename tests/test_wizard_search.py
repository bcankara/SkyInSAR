# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Wizard search: ranked table and a preselected, user-confirmed burst (no questionary)."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any

from rich.console import Console

from skyinsar import openeo_client as oc
from skyinsar import wizard


class FakeQuestionary:
    """Scripted stand-in for questionary: records every prompt, answers in order."""

    class Choice:
        def __init__(self, title, value=None):
            self.title = title
            self.value = value

    def __init__(self, answers: list[Any]):
        self.answers = list(answers)
        self.selects: list[dict[str, Any]] = []

    def _prompt(self, answer):
        return SimpleNamespace(ask=lambda: answer)

    def text(self, message, default=""):
        return self._prompt(self.answers.pop(0))

    def select(self, message, choices, default=None):
        self.selects.append({"message": message, "choices": choices, "default": default})
        answer = self.answers.pop(0)
        if answer == "DEFAULT":
            answer = default.value
        return self._prompt(answer)


def _burst(track, direction, swath, burst_id, dates, cov):
    return {
        "track": track, "direction": direction, "swath": swath, "burst_id": burst_id,
        "count": len(dates), "dates": dates, "date_count": len(dates),
        "coverage_pct": cov, "platforms": ["S1A"],
    }


def _run(monkeypatch, answers, bursts):
    monkeypatch.setattr(oc, "query_burst_acquisitions", lambda *a, **k: [{}])
    monkeypatch.setattr(oc, "extract_unique_bursts", lambda *a, **k: bursts)
    q = FakeQuestionary(answers)
    buf = io.StringIO()
    console = Console(file=buf, width=200, force_terminal=False)
    code = wizard._wizard_search(q, console)
    return code, q, buf.getvalue()


BURSTS = [
    # descending: poorer gap/dates burst listed first on purpose
    _burst(80, "DESCENDING", "IW2", 1, ["2025-01-01", "2025-03-01"], 100.0),
    _burst(80, "DESCENDING", "IW1", 2, ["2025-01-01", "2025-01-13", "2025-01-25"], 100.0),
    _burst(15, "ASCENDING", "IW2", 3, ["2025-01-01", "2025-01-13", "2025-01-25"], 97.0),
]


def test_table_shows_rank_and_top_burst_is_preselected(monkeypatch):
    answers = ["2025-01-01", "2025-02-01", "10 20 11 21", "VV", "", "DEFAULT", "DEFAULT"]
    code, q, out = _run(monkeypatch, answers, [dict(b) for b in BURSTS])
    assert code == 0
    assert "Rank" in out and "MaxGap" in out and "1 *" in out

    # one question per direction, ascending first, the top-ranked burst preselected
    burst_selects = [s for s in q.selects if s["message"].startswith("Burst for")]
    assert [s["message"].split()[2] for s in burst_selects] == ["ASCENDING", "DESCENDING"]
    for sel in burst_selects:
        assert sel["default"] is sel["choices"][0]
        assert "(suggested)" in sel["default"].title
        assert len(sel["choices"]) <= wizard.MAX_BURST_CHOICES + 1
        assert sel["choices"][-1].title.startswith("Skip")
    desc = burst_selects[1]
    assert desc["default"].value["burst_id"] == 2  # more dates, shorter gap

    # the confirmed bursts are turned into ready-to-run submit commands
    assert "--track 15 --burst-id 3 --sub-swath IW2" in out
    assert "--track 80 --burst-id 2 --sub-swath IW1" in out
    assert "jobs_asc.json" in out and "jobs_dsc.json" in out
    # a manual submit has no confirmation prompt: every command is a dry run
    assert "asks again" not in out
    assert out.count("--dry-run") >= 3  # one per command plus the hint line
    cmd_lines = [ln for ln in out.splitlines() if "skyinsar submit" in ln]
    assert len(cmd_lines) == 2 and all("--dry-run" in ln for ln in cmd_lines)
    assert "Remove --dry-run to submit (this spends CDSE credits)." in out


def test_user_can_change_or_skip(monkeypatch):
    chosen_other = BURSTS[0] | {"rank": 2}
    answers = ["2025-01-01", "2025-02-01", "10 20 11 21", "VV", "", "skip", chosen_other]
    code, q, out = _run(monkeypatch, answers, [dict(b) for b in BURSTS])
    assert code == 0
    assert "--track 15" not in out  # ascending skipped
    assert "--track 80 --burst-id 1 --sub-swath IW2" in out  # user changed the descending pick


def test_no_rankable_burst_gives_no_question(monkeypatch):
    ew = [_burst(1, "ASCENDING", "EW1", 9, ["2025-01-01", "2025-01-13"], 100.0)]
    code, q, out = _run(monkeypatch, ["2025-01-01", "2025-02-01", "10 20 11 21", "VV", ""], ew)
    assert code == 0
    assert not [s for s in q.selects if s["message"].startswith("Burst for")]
    assert "No burst can be suggested" in out
