# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for the compact screens: help levels, login display, credits wording, start banner."""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from skyinsar import art, banner
from skyinsar import openeo_client as oc
from skyinsar.cli import (
    _credits_summary,
    _DownloadProgress,
    _print_status_table,
    build_parser,
    main,
)
from skyinsar.constants import EXIT_OK
from skyinsar.openeo_client import JobProgress


def _help(capsys, *argv):
    with pytest.raises(SystemExit) as exc:
        main(list(argv))
    assert exc.value.code == EXIT_OK
    return capsys.readouterr().out


class TestHelpLevels:
    def test_top_level_help_is_a_short_command_list(self, capsys):
        out = _help(capsys, "-h")
        for cmd in ("search", "submit", "status", "download", "build", "run", "info", "doctor"):
            assert f"  {cmd} " in out
        assert "Quick start" in out and "-q, --quiet" in out and "-v, --verbose" in out
        assert "--debug" not in out and "--no-color" not in out
        assert "More options: skyinsar --help-all" in out
        assert len(out.splitlines()) < 40

    @pytest.mark.parametrize(
        ("cmd", "shown", "hidden"),
        [
            (
                "search",
                ["--bbox", "--start", "--end", "--json"],
                ["--min-coverage", "--geojson", "--polarisation"],
            ),
            (
                "submit",
                ["--direction", "-m", "--dry-run", "--yes", "--resume", "--retry"],
                ["--rlooks", "--auth-timeout", "--overwrite", "--json", "-q"],
            ),
            ("status", ["--wait", "manifest_pos"], ["--logs", "--poll-seconds", "--json"]),
            ("download", ["--out", "--wait"], ["--poll-seconds", "--timeout"]),
            ("build", ["--out", "--dem"], ["--offline", "--overwrite", "--dem-datum"]),
            ("run", ["--start", "--end"], ["--dostep", "--dry-run"]),
            ("info", ["path"], ["--json", "--debug"]),
            ("doctor", [], ["--online", "--path", "--timeout"]),
        ],
    )
    def test_help_shows_essentials_and_help_all_shows_everything(self, capsys, cmd, shown, hidden):
        short = _help(capsys, cmd, "--help")
        for flag in shown:
            assert flag in short, (cmd, flag)
        for flag in hidden:
            assert flag not in short, (cmd, flag)
        assert f"More options: skyinsar {cmd} --help-all" in short.splitlines()[-1]
        full = _help(capsys, cmd, "--help-all")
        for flag in shown + hidden:
            if flag != "manifest_pos":
                assert flag in full, (cmd, flag)
        assert "More options" not in full

    def test_search_help_holds_the_ranking_rule(self, capsys):
        out = _help(capsys, "search", "-h").replace("\n", " ")
        assert "highest AOI coverage" in out and "shortest maximum gap" in out

    def test_hidden_options_still_parse(self):
        parser = build_parser()
        args = parser.parse_args(
            [
                "submit",
                "--bbox",
                "1",
                "2",
                "3",
                "4",
                "--start",
                "a",
                "--end",
                "b",
                "--rlooks",
                "8",
                "--auth-timeout",
                "5",
                "--overwrite",
                "--json",
                "-q",
            ]
        )
        assert args.rlooks == 8 and args.auth_timeout == 5.0
        assert args.overwrite and args.as_json and args.quiet
        status = parser.parse_args(["status", "jobs.json", "--poll-seconds", "5", "--logs"])
        assert status.poll_seconds == 5.0 and status.logs


class _FakeConnection:
    """Stands in for the openeo connection; drives ``display`` like OidcDeviceAuthenticator."""

    def __init__(self, *, refresh_ok: bool):
        self.refresh_ok = refresh_ok
        self.max_poll_time = None

    def authenticate_oidc_refresh_token(self):
        if not self.refresh_ok:
            raise RuntimeError("no stored token")

    def authenticate_oidc_device(self, *, store_refresh_token=True, display=print, max_poll_time=0):
        self.max_poll_time = max_poll_time
        display("Visit https://cdse.example/device?user_code=ABCD to authenticate.")
        for status in ("Authorization pending", "Polling", "Authorization pending"):
            display(f"[####      ] {status}".ljust(80), end="\r")
        display("Authorized successfully".ljust(80), end="\r")
        display("", end="\n")


class TestLoginDisplay:
    def test_device_flow_prints_only_link_waiting_and_success(self, capsys):
        conn = _FakeConnection(refresh_ok=False)
        with patch.object(oc, "is_headless_or_wsl", return_value=True):
            oc.connect_and_auth(connect_fn=lambda url: conn, auth_timeout=42.0)
        err = capsys.readouterr().err
        assert err.splitlines() == [
            "CDSE login: open this link and approve access",
            "  https://cdse.example/device?user_code=ABCD",
            "Waiting for approval...",
            "Logged in.",
        ]
        assert conn.max_poll_time == 42.0  # the auth timeout still reaches the library

    def test_stored_login_prints_nothing(self, capsys):
        conn = _FakeConnection(refresh_ok=True)
        oc.connect_and_auth(connect_fn=lambda url: conn)
        captured = capsys.readouterr()
        assert captured.out == "" and captured.err == ""

    def test_user_code_variant_and_timeout_without_success(self):
        out = io.StringIO()
        display = oc._LoginDisplay(stream=out)
        display("Visit https://x.example and enter user code 'AB-12' to authenticate.")
        display("Timed out".ljust(80), end="\r")
        lines = out.getvalue().splitlines()
        assert lines[0] == "CDSE login: open this link and approve access"
        assert "AB-12" in lines[1] and lines[-1] == "Waiting for approval..."


class TestCreditWording:
    def test_unfinished_without_costs(self):
        counts = {"pending": 3, "finished": 0, "total_active": 3}
        assert _credits_summary(None, 0, counts) == "Credits: reported when jobs finish"

    def test_all_finished_without_costs(self):
        counts = {"pending": 0, "finished": 3, "total_active": 3}
        assert _credits_summary(None, 0, counts) == "Credits: not reported by the backend"

    def test_with_costs(self):
        counts = {"pending": 0, "finished": 3, "total_active": 3}
        assert _credits_summary(12.0, 3, counts) == "Credits: 12 (3 of 3 jobs)"


class TestStatusTable:
    def test_empty_columns_are_dropped_and_titles_shortened(self, capsys):
        rows = [
            {
                "job_id": "j-1",
                "status": "running",
                "pairs_count": 6,
                "costs": None,
                "title": "InSAR_T44_ascending_MintPy_Part01",
            },
            {
                "job_id": "j-2",
                "status": "queued",
                "pairs_count": 5,
                "costs": None,
                "title": "InSAR_T44_ascending_MintPy_Part02",
            },
        ]
        _print_status_table(rows, show_logs=False)
        out = capsys.readouterr().out
        header = out.splitlines()[0]
        assert "Credits" not in header and header.split()[-1] == "Part"
        assert "Part02" in out and "InSAR_T44" not in out

    def test_credits_column_shown_when_reported(self, capsys):
        rows = [
            {"job_id": "j-1", "status": "finished", "pairs_count": 6, "costs": 4.0, "title": ""}
        ]
        _print_status_table(rows, show_logs=False)
        assert "Credits" in capsys.readouterr().out.splitlines()[0]


class TestDownloadProgress:
    def test_non_tty_prints_one_line_per_finished_job(self, capsys, monkeypatch):
        monkeypatch.setattr("sys.stderr", SimpleNamespace(isatty=lambda: False, write=print))
        progress = _DownloadProgress(enabled=True)
        assert progress._tty is False
        lines = []
        monkeypatch.setattr("builtins.print", lambda *a, **k: lines.append(" ".join(map(str, a))))
        poll = JobProgress({"queued": 2, "finished": 1}, 1, 3, 5400.0)
        progress.waiting(poll)
        progress.waiting(poll)  # unchanged: nothing new
        progress.downloaded(1, 3, "j-1")
        progress.close()
        assert lines == ["Jobs: 2 queued, 1 finished (of 3) - waiting 1 h 30 min", "Downloaded j-1"]


class TestArt:
    def test_mark_and_lockup_dimensions_and_red_cells(self):
        assert len(art.MARK) == 5 and {len(r) for r in art.MARK} == {9}
        rows = art.lockup()
        assert len(rows) == 9 and {len(r) for r in rows} == {48}
        assert set("".join(rows)) == set(".ar")
        red = [(y, x) for y, row in enumerate(rows) for x, c in enumerate(row) if c == "r"]
        # the dot of the i (word starts at column 12; S k y = 4+1+4+1+4+1) and the upward tip
        # of the mark's upper stroke (mark rows start at MARK_TOP = 1)
        assert red == [(0, 12 + 15), (1, 4)]
        assert [row[27] for row in rows] == list("r.aaaaa..")

    def test_cells_are_half_blocks_one_pixel_wide(self):
        grid = art.cells(art.lockup())
        assert len(grid) == 5 and {len(r) for r in grid} == {48}
        chars = {ch for row in grid for ch, _, _ in row}
        assert chars <= set(" ▀▄█") and {"▀", "▄", "█", " "} <= chars
        assert {"a", "r"} <= {fg for row in grid for _, fg, _ in row}

    def test_mixed_cells_keep_default_foreground_for_the_stroke(self):
        rows = ["ar", "ra"]
        assert art.cells(rows) == [[("▀", "a", "r"), ("▄", "a", "r")]]
        assert art.cells(rows, colour=False) == [[("█", "a", "."), ("█", "r", ".")]]

    def test_logo_script_grids_match_package(self):
        import importlib.util
        from pathlib import Path

        path = Path(__file__).resolve().parents[1] / "docs" / "assets" / "make_logo.py"
        spec = importlib.util.spec_from_file_location("make_logo", path)
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        assert script.MARK == art.MARK and script.FONT == art.FONT
        assert script.lockup() == art.lockup()

    def test_svg_files_exist_with_crisp_edges_and_both_colours(self):
        from pathlib import Path

        assets = Path(__file__).resolve().parents[1] / "docs" / "assets"
        for name in ("logo.svg", "logo-name.svg"):
            text = (assets / name).read_text(encoding="utf-8")
            assert "crispEdges" in text and "#1A1A1A" in text and "#C41818" in text
        for name in ("logo-dark.svg", "logo-name-dark.svg"):
            text = (assets / name).read_text(encoding="utf-8")
            assert "crispEdges" in text and "#E6EDF3" in text and "#F0545A" in text
        assert "currentColor" in (assets / "logo-mono.svg").read_text(encoding="utf-8")
        assert 'viewBox="0 0 48 9"' in (assets / "logo-name.svg").read_text(encoding="utf-8")


class TestBanner:
    def test_picks_layout_from_terminal_or_skips_art(self):
        assert banner.pick_art(120, 50) == banner.LAYOUT_LOCKUP
        assert banner.pick_art(120, 8) == banner.LAYOUT_LOCKUP  # 5 + 2 + 0 + 1
        assert banner.pick_art(120, 7) == banner.LAYOUT_MARK
        assert banner.pick_art(120, 5) == banner.LAYOUT_MARK
        assert banner.pick_art(120, 3) is None
        assert banner.pick_art(120, 8, reserve=1) == banner.LAYOUT_MARK
        assert banner.pick_art(40, 50) is None
        assert banner.pick_art(120, 50, unicode_ok=False) is None
        assert banner.can_encode_blocks("utf-8") and not banner.can_encode_blocks("ascii")

    def test_banner_text_has_name_version_author_url_licence(self):
        for layout in (banner.LAYOUT_LOCKUP, banner.LAYOUT_MARK):
            plain = banner.build_banner(layout).plain
            for part in (banner.DESCRIPTION, "Burak Can Kara", banner.URL, "GPL-3.0"):
                assert part in plain
            assert "█" in plain or "▀" in plain
        text_only = banner.build_banner(None).plain
        assert "SkyInSAR" in text_only and "█" not in text_only and "▀" not in text_only
        for part in (banner.DESCRIPTION, "Burak Can Kara", banner.URL, "GPL-3.0"):
            assert part in text_only

    def test_lockup_banner_is_five_art_lines_plus_two_text_lines(self):
        assert banner.build_banner(banner.LAYOUT_LOCKUP).plain.count("\n") == 7
        assert banner.build_banner(banner.LAYOUT_MARK).plain.count("\n") == 3

    def test_no_colour_still_draws_blocks(self):
        plain = banner.build_banner(banner.LAYOUT_LOCKUP, colour=False).plain
        assert "█" in plain and "▀" in plain

    def test_never_allowed_with_quiet_or_without_tty(self):
        assert banner.banner_allowed(quiet=True) is False
        with patch("skyinsar.wizard.is_interactive_tty", return_value=False):
            assert banner.banner_allowed(quiet=False) is False
        with patch("skyinsar.wizard.is_interactive_tty", return_value=True):
            assert banner.banner_allowed(quiet=False) is True
            assert banner.banner_allowed(quiet=True) is False

    def test_bare_command_on_non_tty_prints_plain_help(self, capsys):
        with patch("skyinsar.wizard.is_interactive_tty", return_value=False):
            with pytest.raises(SystemExit) as exc:
                main([])
        assert exc.value.code == EXIT_OK
        out = capsys.readouterr().out
        assert out.startswith("usage: skyinsar") and "█" not in out and "▀" not in out

    def test_bare_command_on_tty_shows_banner_then_commands(self, capsys):
        with patch("skyinsar.wizard.is_interactive_tty", return_value=True):
            with pytest.raises(SystemExit):
                main([])
        out = capsys.readouterr().out
        assert "Burak Can Kara" in out and "Quick start" in out and "  search " in out

    def test_bare_command_with_quiet_prints_plain_help(self, capsys):
        with patch("skyinsar.wizard.is_interactive_tty", return_value=True):
            with pytest.raises(SystemExit):
                main(["-q"])
        assert capsys.readouterr().out.startswith("usage: skyinsar")

    def test_no_color_drops_colours(self):
        from rich.console import Console

        buf = io.StringIO()
        console = Console(file=buf, force_terminal=True, no_color=True, width=100, height=40)
        banner.show_banner(console)
        assert "38;2" not in buf.getvalue() and "224;57;62" not in buf.getvalue()
