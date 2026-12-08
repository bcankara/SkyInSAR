# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar CLI, wizard, logging, info auto-detection, and zero tkinter."""

from __future__ import annotations

import ast
import datetime as dt
import json
import logging
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from affine import Affine

from skyinsar import __version__
from skyinsar.cli import _configure_logging, main
from skyinsar.constants import (
    EXIT_ERROR,
    EXIT_EXISTS,
    EXIT_INTERRUPT,
    EXIT_OK,
    EXIT_PENDING,
    EXIT_USAGE,
)


@pytest.fixture(autouse=True)
def _restore_logging_after_cli_test():
    yield
    logging.getLogger("skyinsar").setLevel(logging.NOTSET)
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_skyinsar_cli_handler", False):
            root.removeHandler(handler)


def _burst(
    date: str,
    burst_id: int = 123456,
    track: int = 1,
    swath: str = "IW2",
    platform: str = "A",
) -> dict:
    return {
        "BeginningDateTime": f"{date}T15:35:21.0Z",
        "RelativeOrbitNumber": track,
        "BurstId": burst_id,
        "SwathIdentifier": swath,
        "PlatformSerialIdentifier": platform,
        "OrbitDirection": "ASCENDING",
        "GeoFootprint": {
            "type": "Polygon",
            "coordinates": [
                [[10.0, 44.5], [11.0, 44.5], [11.0, 45.2], [10.0, 45.2], [10.0, 44.5]]
            ],
        },
    }


def _make_cli_stack(
    tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof, bad_dem=False
):
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    orbit_dir = tmp_path / "orbits"
    orbit_dir.mkdir()

    transform = Affine(0.001, 0.0, 0.2, 0.0, -0.001, 0.02)
    dem_transform = Affine(0.001, 0.0, 0.195, 0.0, -0.001, 0.025)
    epochs = [
        ("20251125", dt.datetime(2025, 11, 25, 15, 35, 21), 7_070_000.0),
        ("20251201", dt.datetime(2025, 12, 1, 15, 34, 18), 7_070_060.0),
    ]
    acquisitions = []
    for d, ep, r in epochs:
        orb, *_ = circular_orbit(radius=r, beta_deg=5.0, epoch=ep)
        v0 = (ep - dt.timedelta(hours=1)).strftime("%Y%m%dT%H%M%S")
        v1 = (ep + dt.timedelta(hours=1)).strftime("%Y%m%dT%H%M%S")
        make_eof(orbit_dir / f"S1A_OPER_AUX_POEORB_OPOD_20251228T070000_V{v0}_{v1}.EOF", orb)
        acquisitions.append(
            {
                "date": d,
                "start_time": ep.isoformat(),
                "azimuth_time": ep.isoformat(),
                "platform": "S1A",
                "orbit_direction": "ASCENDING",
                "relative_orbit": 1,
                "burst_id": 123456,
                "sub_swath": "IW2",
                "parent_product": "",
            }
        )
    (raw_dir / "acquisitions.json").write_text(json.dumps(acquisitions), encoding="utf-8")

    make_3band_tif(
        raw_dir / "phase_coh_20251125T153521_20251201T153418.tif",
        np.full((10, 10), 1.5, dtype=np.float32),
        np.full((10, 10), 0.8, dtype=np.float32),
        transform=transform,
    )
    dem_arr = np.full((20, 20), 300.0, dtype=np.float32)
    if bad_dem:
        dem_arr[5:10, 5:15] = np.nan
    dem_tif = make_geotiff(tmp_path / "dem.tif", dem_arr, transform=dem_transform)
    return raw_dir, orbit_dir, dem_tif


class TestCliBasicsAndExitCodes:
    def test_bare_invocation_and_help_exit_0(self, capsys):
        with pytest.raises(SystemExit) as exc_bare:
            main([])
        assert exc_bare.value.code == EXIT_OK
        out = capsys.readouterr().out
        assert "Quick start" in out
        for cmd in ("search", "submit", "status", "download", "build", "info", "wizard"):
            assert cmd in out

        with pytest.raises(SystemExit) as exc_help:
            main(["--help"])
        assert exc_help.value.code == EXIT_OK

    def test_version_flag(self, capsys):
        with pytest.raises(SystemExit) as exc_info:
            main(["--version"])
        assert exc_info.value.code == EXIT_OK
        assert __version__ in capsys.readouterr().out

    def test_unknown_command_exits_2(self, capsys):
        with pytest.raises(SystemExit) as exc_info:
            main(["unknown-cmd"])
        assert exc_info.value.code == EXIT_USAGE
        cap = capsys.readouterr()
        assert cap.out == ""
        assert "invalid choice" in cap.err.lower()

    def test_cwl_url_rejected_in_submit(self):
        with pytest.raises(SystemExit) as exc_info:
            main(["submit", "--cwl-url", "https://example.org/x.cwl"])
        assert exc_info.value.code == EXIT_USAGE

    def test_keyboard_interrupt_exits_130(self, capsys):
        with patch("skyinsar.cli._cmd_info", side_effect=KeyboardInterrupt):
            with pytest.raises(SystemExit) as exc_info:
                main(["info", "some_path"])
        assert exc_info.value.code == EXIT_INTERRUPT
        assert "interrupted" in capsys.readouterr().err.lower()

    def test_non_tty_wizard_exits_2_without_importing_questionary(self, capsys, monkeypatch):
        class _NonTty:
            def isatty(self) -> bool:
                return False

        monkeypatch.setattr(sys, "stdin", _NonTty())
        monkeypatch.setattr(sys, "stdout", _NonTty())
        sys.modules.pop("questionary", None)

        with pytest.raises(SystemExit) as exc_info:
            main(["wizard"])
        assert exc_info.value.code == EXIT_USAGE
        assert "tty" in capsys.readouterr().err.lower()
        assert "questionary" not in sys.modules


class TestLoggingLevels:
    def test_verbose_and_debug_cap_third_party_loggers_at_warning(self, capsys):
        # -v: skyinsar -> INFO (not DEBUG), third-party -> WARNING
        _configure_logging(quiet=False, verbose=True, debug=False)
        sky = logging.getLogger("skyinsar.test_mod")
        rio = logging.getLogger("rasterio.env")

        sky.debug("sky-debug-hidden")
        sky.info("sky-info-shown")
        rio.debug("rio-debug-hidden")
        rio.info("rio-info-hidden")
        rio.warning("rio-warn-shown")

        err = capsys.readouterr().err
        assert "sky-debug-hidden" not in err
        assert "sky-info-shown" in err
        assert "rio-debug-hidden" not in err
        assert "rio-info-hidden" not in err
        assert "rio-warn-shown" in err

        # --debug: skyinsar -> DEBUG, third-party STILL capped at WARNING
        _configure_logging(quiet=False, verbose=False, debug=True)
        rio.setLevel(logging.DEBUG)  # Even if a third-party library lowers its own level
        try:
            sky.debug("sky-debug-shown")
            rio.debug("rio-debug-still-hidden")
            rio.info("rio-info-still-hidden")
            rio.warning("rio-warn-still-shown")
        finally:
            rio.setLevel(logging.NOTSET)

        err2 = capsys.readouterr().err
        assert "sky-debug-shown" in err2
        assert "rio-debug-still-hidden" not in err2
        assert "rio-info-still-hidden" not in err2
        assert "rio-warn-still-shown" in err2


class TestBuildAndInfo:
    def test_build_requires_dem_flag(self, tmp_path):
        with pytest.raises(SystemExit) as exc_info:
            main(["build", str(tmp_path), "--out", str(tmp_path / "out")])
        assert exc_info.value.code == EXIT_USAGE

    def test_build_end_to_end_json_overwrite_and_info_autodetect(
        self, tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof, capsys
    ):
        raw_dir, orbit_dir, dem_tif = _make_cli_stack(
            tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
        )
        out_dir = tmp_path / "out"

        # 1. info auto-detects raw openEO folder + pure --json
        main(["info", str(raw_dir), "--json"])
        cap = capsys.readouterr()
        raw_info = json.loads(cap.out)
        assert raw_info["type"] == "raw_openeo"
        assert raw_info["num_pairs"] == 1

        # 2. build with -v and --json produces pure JSON on stdout and timings on stderr
        main(
            [
                "build",
                str(raw_dir),
                "--out",
                str(out_dir),
                "--dem",
                str(dem_tif),
                "--orbit-dir",
                str(orbit_dir),
                "--offline",
                "-v",
                "--json",
            ]
        )
        cap = capsys.readouterr()
        built = json.loads(cap.out)
        assert built["record"]["num_pairs"] == 1
        assert "Step timings (s):" in cap.err
        assert "Peak memory" in cap.err

        # 3. info auto-detects MintPy build output directory
        main(["info", str(out_dir), "--json"])
        out_info = json.loads(capsys.readouterr().out)
        assert out_info["type"] == "build_output"
        assert out_info["has_ifgram_stack"] is True
        assert out_info["has_geometry_geo"] is True
        assert out_info["has_mintpy_cfg"] is True

        # 4. Re-running without --overwrite must exit 3
        with pytest.raises(SystemExit) as exc_exists:
            main(
                [
                    "build",
                    str(raw_dir),
                    "--out",
                    str(out_dir),
                    "--dem",
                    str(dem_tif),
                    "--orbit-dir",
                    str(orbit_dir),
                    "--offline",
                ]
            )
        assert exc_exists.value.code == EXIT_EXISTS

        # 5. With --overwrite succeeds
        main(
            [
                "build",
                str(raw_dir),
                "--out",
                str(out_dir),
                "--dem",
                str(dem_tif),
                "--orbit-dir",
                str(orbit_dir),
                "--offline",
                "--overwrite",
            ]
        )
        assert "Next: skyinsar run " in capsys.readouterr().out

    def test_build_dem_nan_guard_exits_1(
        self, tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof, capsys
    ):
        raw_dir, orbit_dir, dem_tif = _make_cli_stack(
            tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof, bad_dem=True
        )
        with pytest.raises(SystemExit) as exc_info:
            main(
                [
                    "build",
                    str(raw_dir),
                    "--out",
                    str(tmp_path / "out_bad"),
                    "--dem",
                    str(dem_tif),
                    "--orbit-dir",
                    str(orbit_dir),
                    "--offline",
                ]
            )
        assert exc_info.value.code == EXIT_ERROR
        assert "5.0%" in capsys.readouterr().err

    def test_info_autodetects_jobs_json_and_rejects_unknown(self, tmp_path, capsys):
        jobs_path = tmp_path / "jobs.json"
        jobs_path.write_text(
            json.dumps(
                {
                    "request": {
                        "track": 1,
                        "burst_id": 123456,
                        "sub_swath": "IW2",
                        "direction": "ascending",
                        "polarisation": "VV",
                        "dates": ["2025-11-25", "2025-12-01"],
                        "pairs": [["2025-11-25", "2025-12-01"]],
                    },
                    "jobs": [{"job_id": "j-1", "started": True}],
                }
            ),
            encoding="utf-8",
        )
        main(["info", str(jobs_path), "--json"])
        jinfo = json.loads(capsys.readouterr().out)
        assert jinfo["type"] == "jobs_manifest"
        assert jinfo["active_jobs"] == 1

        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        with pytest.raises(SystemExit) as exc_info:
            main(["info", str(empty_dir)])
        assert exc_info.value.code == EXIT_USAGE


class TestCloudCliCommands:
    def test_search_table_cov_geojson_and_pure_json(self, tmp_path, capsys):
        records = [
            _burst("2019-06-01", platform="B"),
            _burst("2025-12-01", platform="C"),
            _burst("2025-11-25", burst_id=123457),
        ]
        geojson_path = tmp_path / "bursts.geojson"
        with patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records):
            main(
                [
                    "search",
                    "--start",
                    "2019-01-01",
                    "--end",
                    "2025-12-05",
                    "--bbox",
                    "10.3",
                    "44.8",
                    "10.6",
                    "45.0",
                    "--geojson",
                    str(geojson_path),
                ]
            )
            out = capsys.readouterr().out
            assert "Cov%" in out and "100%" in out and "123456" in out and "123457" in out
            assert geojson_path.is_file()

            main(
                [
                    "search",
                    "--start",
                    "2019-01-01",
                    "--end",
                    "2025-12-05",
                    "--bbox",
                    "10.3",
                    "44.8",
                    "10.6",
                    "45.0",
                    "--json",
                ]
            )
            payload = json.loads(capsys.readouterr().out)
            assert payload["burst_count"] == 2
            assert payload["bursts"][0]["coverage_pct"] == pytest.approx(100.0)

    def test_submit_dry_run_json_and_overwrite_exit_3(self, tmp_path, capsys):
        records = [_burst(d) for d in ("2025-11-25", "2025-12-07", "2025-12-19", "2026-01-24")]
        manifest = tmp_path / "jobs.json"
        with (
            patch("skyinsar.openeo_client.query_burst_acquisitions", return_value=records),
            patch("skyinsar.openeo_client.connect_and_auth") as auth,
        ):
            main(
                [
                    "submit",
                    "--start",
                    "2025-11-20",
                    "--end",
                    "2026-02-01",
                    "--bbox",
                    "10.3",
                    "44.8",
                    "10.6",
                    "45.0",
                    "--track",
                    "1",
                    "--burst-id",
                    "123456",
                    "--sub-swath",
                    "IW2",
                    "--max-temporal-baseline",
                    "24",
                    "--connections",
                    "2",
                    "--max-pairs-per-job",
                    "6",
                    "--manifest",
                    str(manifest),
                    "--dry-run",
                    "--json",
                ]
            )
            auth.assert_not_called()

        summary = json.loads(capsys.readouterr().out)
        assert summary["mode"] == "dry-run"
        assert summary["num_pairs"] == 5  # 3 regular + 2 bridge pairs over the 36-day gap
        assert summary["network_plan"]["num_bridge_pairs"] == 2

        # Re-submitting to existing manifest without --overwrite exits 3
        with pytest.raises(SystemExit) as exc_exists:
            main(
                [
                    "submit",
                    "--start",
                    "2025-11-20",
                    "--end",
                    "2026-02-01",
                    "--bbox",
                    "10.3",
                    "44.8",
                    "10.6",
                    "45.0",
                    "--track",
                    "1",
                    "--burst-id",
                    "123456",
                    "--sub-swath",
                    "IW2",
                    "--manifest",
                    str(manifest),
                    "--dry-run",
                ]
            )
        assert exc_exists.value.code == EXIT_EXISTS

    def test_status_exit_4_pending_and_pure_json(self, tmp_path, capsys):
        manifest = tmp_path / "jobs.json"
        manifest.write_text(
            json.dumps(
                {"request": {}, "jobs": [{"job_id": "j-1", "title": "p1", "pairs": []}]}
            ),
            encoding="utf-8",
        )
        fake_report = {
            "manifest_path": str(manifest),
            "jobs": [
                {
                    "job_id": "j-1",
                    "title": "p1",
                    "status": "running",
                    "pairs_count": 3,
                    "started": True,
                }
            ],
            "counts": {
                "finished": 0,
                "failed": 0,
                "pending": 1,
                "superseded": 0,
                "total_active": 1,
            },
            "exit_code": EXIT_PENDING,
        }
        with (
            patch("skyinsar.openeo_client.connect_and_auth", return_value=object()),
            patch("skyinsar.openeo_client.get_jobs_status", return_value=fake_report),
        ):
            with pytest.raises(SystemExit) as exc_info:
                main(["status", str(manifest), "--json"])
        assert exc_info.value.code == EXIT_PENDING
        parsed = json.loads(capsys.readouterr().out)
        assert parsed["exit_code"] == EXIT_PENDING
        assert parsed["jobs"][0]["status"] == "running"


class TestPackageHygiene:
    def test_zero_tkinter_imports_anywhere_in_package(self):
        src_dir = Path(__file__).resolve().parent.parent / "src" / "skyinsar"
        offenders: list[str] = []
        for py_file in sorted(src_dir.glob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith(("tkinter", "tkintermapview")):
                            offenders.append(f"{py_file.name}:{node.lineno}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod.startswith(("tkinter", "tkintermapview")):
                        offenders.append(f"{py_file.name}:{node.lineno}: from {mod}")
        assert offenders == []

    def test_main_module_exists_and_exposes_cli_main(self):
        import skyinsar.__main__ as main_mod

        assert main_mod.main is main


def test_build_help_all_lists_ref_lalo_min_unw_ratio_and_mintpy_opt(capsys):
    with pytest.raises(SystemExit):
        main(["build", "--help-all"])
    out = capsys.readouterr().out
    assert "--ref-lalo LAT LON" in out
    assert "--min-unw-ratio" in out and "--mintpy-opt" in out
    assert "--min-valid-fraction" not in out


def test_build_rejects_ref_lalo_with_one_value(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["build", "raw", "-o", "out", "--dem", "glo30", "--ref-lalo", "40.8"])
    assert exc.value.code == 2


def test_mintpy_opt_parsing_and_errors():
    from skyinsar.cli import _parse_mintpy_opts
    from skyinsar.errors import SkyInsarError

    assert _parse_mintpy_opts(["networkInversion.minTempCoh=0.8", "mintpy.deramp = linear"]) == {
        "networkInversion.minTempCoh": "0.8",
        "mintpy.deramp": "linear",
    }
    for bad in (["noequals"], ["=1"], ["a.b="], ["x=1", "x=2"]):
        with pytest.raises(SkyInsarError) as out:
            _parse_mintpy_opts(bad)
        assert out.value.code == "USAGE-INVALID"


def test_build_passes_new_options_to_api(monkeypatch):
    from skyinsar import api

    seen = {}

    def fake_build(*a, **kw):
        seen.update(kw)
        raise RuntimeError("stop")

    monkeypatch.setattr(api, "build", fake_build)
    with pytest.raises(SystemExit):
        main(["build", "raw", "-o", "out", "--dem", "glo30", "--min-unw-ratio", "1.0",
              "--mintpy-opt", "networkInversion.minRedundancy=2"])
    assert seen["min_unw_ratio"] == 1.0
    assert seen["mintpy_options"] == {"networkInversion.minRedundancy": "2"}
