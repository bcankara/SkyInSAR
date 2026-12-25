# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Input checks and records of ``skyinsar build`` / ``run`` added after v1.0.0."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import h5py
import numpy as np
import pytest
from affine import Affine

from skyinsar.errors import SkyInsarError
from tests.test_writer import _build, _setup_synthetic_stack


@pytest.fixture(autouse=True)
def _restore_logging_after_cli_test():
    yield
    logging.getLogger("skyinsar").setLevel(logging.NOTSET)
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_skyinsar_cli_handler", False):
            root.removeHandler(handler)


@pytest.fixture
def stack(tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof):
    return _setup_synthetic_stack(
        tmp_path, circular_orbit, make_3band_tif, make_geotiff, make_eof
    )


def _cfg_value(out_dir, key):
    from skyinsar.config import effective_config_options

    return effective_config_options(out_dir / "mintpy.cfg").get(f"mintpy.{key}")


DROPPED = "20251125_20251207"  # coherence 0.72, dropped by drop_min_coherence=0.8


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        ("251125_251201", f"{DROPPED},20251125_20251201"),
        ("20251125-20251207, 20251201_20251207", f"{DROPPED},20251201_20251207"),
        ("auto", DROPPED),
        ("no", DROPPED),
        ("off", DROPPED),
        ("none", DROPPED),
        ("false", DROPPED),
        ("def", DROPPED),
        ("default", DROPPED),
        ("n", DROPPED),
        ("[20251125_20251201]", f"{DROPPED},20251125_20251201"),
        ("20251125_20251201 # note", f"{DROPPED},20251125_20251201"),
        ("[251125-251201, 20251201_20251207] # a, b",
         f"{DROPPED},20251125_20251201,20251201_20251207"),
        ("off # keep all", DROPPED),
    ],
)
def test_user_exclude_date12_is_merged_with_screened_pairs(tmp_path, stack, user, expected):
    out_dir, res = _build(
        tmp_path, stack, "out", drop_min_coherence=0.8,
        mintpy_options={"network.excludeDate12": user},
    )
    assert _cfg_value(out_dir, "network.excludeDate12") == expected
    record = res["record"]
    assert record["mintpy_options_user"]["mintpy.network.excludeDate12"] == user
    assert record["mintpy_options_effective"]["mintpy.network.excludeDate12"] == expected


def test_user_exclude_date12_is_verbatim_without_screened_pairs(tmp_path, stack):
    out_dir, _ = _build(
        tmp_path, stack, "out", mintpy_options={"network.excludeDate12": "251125_251201"}
    )
    assert _cfg_value(out_dir, "network.excludeDate12") == "251125_251201"


def test_merged_exclusions_that_disconnect_the_network_warn(tmp_path, stack, caplog):
    with caplog.at_level(logging.WARNING, logger="skyinsar"):
        _build(
            tmp_path, stack, "out", drop_min_coherence=0.8,
            mintpy_options={"network.excludeDate12": "20251125_20251201"},
        )
    assert "disconnect the network" in caplog.text


def test_invalid_exclude_date12_stops_before_writing(tmp_path, stack):
    with pytest.raises(SkyInsarError) as err:
        _build(
            tmp_path, stack, "out", drop_min_coherence=0.8,
            mintpy_options={"network.excludeDate12": "20251125"},
        )
    assert err.value.code == "USAGE-INVALID"
    assert not (tmp_path / "out" / "inputs" / "ifgramStack.h5").exists()


@pytest.mark.parametrize(
    "user", ["20251125_20251201", "[20251125_20251201]", "20251125_20251201 # note"]
)
def test_mintpy_keeps_screened_and_user_pairs_dropped(tmp_path, stack, monkeypatch, user):
    modify_network = pytest.importorskip("mintpy.cli.modify_network")
    out_dir, _ = _build(
        tmp_path, stack, "out", drop_min_coherence=0.8,
        mintpy_options={"network.excludeDate12": user},
    )
    monkeypatch.chdir(out_dir)
    h5 = out_dir / "inputs" / "ifgramStack.h5"
    modify_network.main([str(h5), "-t", str(out_dir / "mintpy.cfg")])
    with h5py.File(h5) as f:
        assert f["dropIfgram"][:].tolist() == [False, False, True]


@pytest.mark.parametrize(
    "option",
    [
        {"reference.lalo": "0.0055, 0.2055"},
        {"reference.lalo": "auto"},
        {"reference.yx": "1, 2"},
    ],
)
def test_ref_lalo_contradicted_by_mintpy_opt_is_a_conflict(tmp_path, stack, option):
    with pytest.raises(SkyInsarError) as err:
        _build(tmp_path, stack, "out", ref_lalo=(0.0105, 0.2105), mintpy_options=option)
    assert err.value.code == "INPUT-CONFLICT"
    assert not (tmp_path / "out" / "inputs" / "ifgramStack.h5").exists()


def test_ref_lalo_agreeing_with_mintpy_opt_is_accepted(tmp_path, stack):
    out_dir, _ = _build(
        tmp_path, stack, "out", ref_lalo=(0.0105, 0.2105),
        mintpy_options={"reference.lalo": "0.0105,0.2105", "reference.yx": "9, 10"},
    )
    assert (out_dir / "mintpy.cfg").is_file()


def test_min_unw_ratio_that_removes_every_pixel_is_an_error(tmp_path, stack):
    with pytest.raises(SkyInsarError) as err:
        _build(tmp_path, stack, "out", min_unw_ratio=1.5)  # int(1.5 x 3) = 4 > 3 pairs
    assert err.value.code == "USAGE-INVALID"
    assert "3 dates" in str(err.value) and "3 pair(s)" in str(err.value)
    assert not list((tmp_path / "out" / "inputs").iterdir())


@pytest.mark.parametrize("option", ["drop_min_coherence", "drop_max_closure_frac"])
@pytest.mark.parametrize("value", [float("nan"), float("inf"), 40.0, -1.0])
def test_screening_values_must_be_fractions(tmp_path, stack, option, value):
    with pytest.raises(SkyInsarError) as err:
        _build(tmp_path, stack, "out", **{option: value})
    assert err.value.code == "USAGE-INVALID"
    assert "--" + option.replace("_", "-") in str(err.value)
    assert not (tmp_path / "out").exists()


def test_select_pairs_to_drop_rejects_percent():
    from skyinsar.quality import select_pairs_to_drop

    with pytest.raises(SkyInsarError):
        select_pairs_to_drop({"pairs": []}, min_coherence=40.0)


def test_default_thresholds_are_those_of_v1(tmp_path, stack):
    from skyinsar.quality import LOOP_CLOSURE_RULE_TEXT

    out_dir, res = _build(tmp_path, stack, "out")
    doc = json.loads((out_dir / "quality.json").read_text())
    assert doc["thresholds"]["loop_rms_rad"] == 1.5
    assert doc["thresholds"]["loop_coh_min"] == 0.5
    assert doc["thresholds"]["max_dem_nan_fraction"] == 0.05
    assert doc["loop_closure"]["rule"] == LOOP_CLOSURE_RULE_TEXT
    assert "coherence >= 0.5 in all three" in LOOP_CLOSURE_RULE_TEXT
    assert "bad when RMS >= 1.5 rad." in LOOP_CLOSURE_RULE_TEXT
    assert "user_set" not in doc["loop_closure"]
    assert res["record"]["max_dem_nan_fraction"] == 0.05


def test_user_thresholds_are_used_and_recorded(tmp_path, stack):
    out_dir, res = _build(
        tmp_path, stack, "out", loop_rms_threshold=0.2, loop_coh_min=0.8,
        max_dem_nan_fraction=0.2,
    )
    doc = json.loads((out_dir / "quality.json").read_text())
    assert doc["thresholds"]["loop_rms_rad"] == 0.2
    assert doc["thresholds"]["loop_coh_min"] == 0.8
    assert doc["thresholds"]["max_dem_nan_fraction"] == 0.2
    block = doc["loop_closure"]
    assert block["coh_min"] == 0.8 and block["user_set"] == ["loop_thre_rad", "coh_min"]
    assert "RMS >= 0.2 rad" in block["rule"] and "coherence >= 0.8" in block["rule"]
    # the middle pair has coherence 0.72 < 0.8, so no pixel enters the loop
    assert doc["triplets"][0]["loop_rms_rad"] is None
    assert res["record"]["quality"]["loop_closure"]["loop_thre_rad"] == 0.2
    assert res["record"]["quality"]["loop_closure"]["coh_min"] == 0.8
    assert res["record"]["max_dem_nan_fraction"] == 0.2


@pytest.mark.parametrize(
    "kwargs",
    [
        {"loop_rms_threshold": 0.0},
        {"loop_rms_threshold": float("inf")},
        {"loop_coh_min": 1.5},
        {"loop_coh_min": float("nan")},
        {"max_dem_nan_fraction": -0.1},
        {"max_dem_nan_fraction": 5.0},
    ],
)
def test_invalid_thresholds_are_rejected(tmp_path, stack, kwargs):
    with pytest.raises(SkyInsarError) as err:
        _build(tmp_path, stack, "out", **kwargs)
    assert err.value.code == "USAGE-INVALID"


@pytest.mark.parametrize("kwargs", [{"loop_rms_threshold": 2.0}, {"loop_coh_min": 0.4}])
def test_loop_options_need_quality(tmp_path, stack, kwargs):
    with pytest.raises(SkyInsarError) as err:
        _build(tmp_path, stack, "out", quality=False, **kwargs)
    assert err.value.code == "INPUT-CONFLICT"


def test_cli_and_api_pass_the_thresholds(tmp_path, stack, capsys):
    from skyinsar import api, cli

    raw_dir, orbit_dir, dem_tif, _ = stack
    args = [
        "build", str(raw_dir), "--out", str(tmp_path / "cli"), "--dem", str(dem_tif),
        "--orbit-dir", str(orbit_dir), "--offline", "--loop-rms-threshold", "2.0",
        "--loop-coh-min", "0.4", "--max-dem-nan-fraction", "0.1",
    ]
    cli.main(args)  # returns only on success
    record = json.loads((tmp_path / "cli" / "skyinsar_build.json").read_text())
    assert record["max_dem_nan_fraction"] == 0.1
    assert record["quality"]["loop_closure"]["loop_thre_rad"] == 2.0
    res = api.build(
        raw_dir, tmp_path / "api", dem=dem_tif, orbit_dir=orbit_dir, offline=True,
        loop_rms_threshold=2.0, loop_coh_min=0.4, max_dem_nan_fraction=0.1,
    )
    assert res["record"]["max_dem_nan_fraction"] == 0.1
    assert res["record"]["quality"]["loop_closure"]["coh_min"] == 0.4


def test_closure_screening_help_says_minimum():
    from skyinsar import cli

    build = cli.build_parser(show_all=True)._subparsers._group_actions[0].choices["build"]
    text = next(a.help for a in build._actions if a.dest == "drop_max_closure_frac")
    assert "minimum over their triplets" in text and "mean" not in text


def test_common_area_is_recorded_and_reported_when_one_input_is_small(
    tmp_path, stack, make_3band_tif, caplog
):
    small = sorted(stack[0].glob("phase_coh_*.tif"))[1]
    make_3band_tif(
        small, np.full((3, 4), 2.5, np.float32), np.full((3, 4), 0.72, np.float32),
        transform=Affine(0.001, 0.0, 0.204, 0.0, -0.001, 0.018), crs="EPSG:4326",
        nodata=-9999.0,
    )
    with caplog.at_level(logging.INFO, logger="skyinsar"):
        _, res = _build(tmp_path, stack, "out")
    area = res["record"]["common_area"]
    assert area["common_shape"] == [3, 4] and area["largest_input_shape"] == [16, 20]
    assert area["share_of_largest"] == pytest.approx(12 / 320)
    assert set(area["limited_by"]) == {"west", "south", "east", "north"}
    assert set(area["limited_by"].values()) == {small.name}
    assert f"Common area: 3.7% of the largest interferogram (limited by {small.name})" \
        in caplog.text


def test_common_area_is_silent_for_equal_inputs(tmp_path, stack, caplog):
    with caplog.at_level(logging.INFO, logger="skyinsar"):
        _, res = _build(tmp_path, stack, "out")
    assert res["record"]["common_area"]["share_of_largest"] == 1.0
    assert res["record"]["common_area"]["limited_by"] == {}
    assert "Common area" not in caplog.text


def test_looks_from_job_results_are_recorded(tmp_path, stack, caplog):
    with caplog.at_level(logging.WARNING, logger="skyinsar"):
        _, res = _build(tmp_path, stack, "out")
    record = res["record"]
    assert (record["rlooks"], record["alooks"]) == (4, 1)
    assert record["looks_source"] == {"rlooks": "job-results", "alooks": "job-results"}
    assert "Looks not found" not in caplog.text


def test_assumed_looks_are_warned_and_recorded(tmp_path, stack, caplog):
    path = stack[0] / "job-results.json"
    path.write_text(path.read_text().replace('"n_az_looks": 1', '"unused": 1'))
    with caplog.at_level(logging.WARNING, logger="skyinsar"):
        _, res = _build(tmp_path, stack, "out", burst_id=123456, sub_swath="IW2")
    record = res["record"]
    assert (record["rlooks"], record["alooks"]) == (4, 1)
    assert record["looks_source"] == {"rlooks": "job-results", "alooks": "assumed"}
    assert "assuming alooks=1." in caplog.text


def test_overwrite_without_quality_removes_the_old_report(tmp_path, stack):
    out_dir, _ = _build(tmp_path, stack, "out", drop_min_coherence=0.8)
    (out_dir / "notes.csv").write_text("mine")
    assert (out_dir / "quality.json").is_file() and (out_dir / "quality.csv").is_file()
    _build(tmp_path, stack, "out", overwrite=True, quality=False)
    assert not (out_dir / "quality.json").exists()
    assert not (out_dir / "quality.csv").exists()
    assert (out_dir / "notes.csv").read_text() == "mine"


def test_failed_overwrite_keeps_the_old_report(tmp_path, stack):
    out_dir, _ = _build(tmp_path, stack, "out")
    with pytest.raises(SkyInsarError):
        _build(tmp_path, stack, "out", overwrite=True, quality=False, min_unw_ratio=1.5)
    assert (out_dir / "quality.json").is_file()


def test_locked_old_report_does_not_leave_the_build_half_written(
    tmp_path, stack, monkeypatch, caplog
):
    out_dir, _ = _build(tmp_path, stack, "out", drop_min_coherence=0.8)
    unlink = Path.unlink

    def locked(self, *args, **kwargs):
        if self.name == "quality.csv":  # as when the file is open in a spreadsheet
            raise PermissionError("locked")
        return unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    with caplog.at_level(logging.WARNING, logger="skyinsar"):
        _build(tmp_path, stack, "out", overwrite=True, quality=False)
    assert _cfg_value(out_dir, "network.excludeDate12") != DROPPED
    record = json.loads((out_dir / "skyinsar_build.json").read_text())
    assert "quality" not in record
    assert not (out_dir / "quality.json").exists()
    assert (out_dir / "quality.csv").is_file()
    assert "quality.csv" in caplog.text and "earlier build" in caplog.text


def _runnable(tmp_path, method, datasets=("unwrapPhase",)):
    out = tmp_path / "run"
    (out / "inputs").mkdir(parents=True)
    (out / "mintpy.cfg").write_text(
        f"mintpy.unwrapError.method = {method}\nmintpy.troposphericDelay.method = no\n"
    )
    with h5py.File(out / "inputs" / "ifgramStack.h5", "w") as f:
        for name in datasets:
            f.create_dataset(name, data=np.zeros((1, 2, 2)))
    (out / "inputs" / "geometryGeo.h5").write_bytes(b"")
    return out


class _StartedError(Exception):
    pass


def _fake_mintpy(monkeypatch):
    from skyinsar import api

    def popen(*args, **kwargs):
        raise _StartedError

    monkeypatch.setattr(api, "_mintpy_available", lambda: True)
    monkeypatch.setattr(api.subprocess, "Popen", popen)


@pytest.mark.parametrize(
    "steps",
    [
        {},
        {"dostep": "correct_unwrap_error"},
        {"dostep": "invert_network"},
        {"start": "invert_network"},
    ],
)
@pytest.mark.parametrize("method", ["bridging", "phase_closure", "bridging+phase_closure"])
def test_run_stops_before_mintpy_without_connect_component(
    tmp_path, monkeypatch, method, steps
):
    from skyinsar import api

    _fake_mintpy(monkeypatch)
    with pytest.raises(SkyInsarError) as err:
        api.run_mintpy(_runnable(tmp_path, method), stream=False, **steps)
    assert err.value.code == "USAGE-INVALID"
    assert "connectComponent" in str(err.value)


@pytest.mark.parametrize(
    ("method", "datasets", "steps"),
    [
        ("no", ("unwrapPhase",), {}),
        ("auto", ("unwrapPhase",), {}),
        ("off", ("unwrapPhase",), {}),
        ("off", ("unwrapPhase",), {"dostep": "correct_unwrap_error"}),
        ("none", ("unwrapPhase",), {}),
        ("false", ("unwrapPhase",), {}),
        ("def", ("unwrapPhase",), {}),
        ("default", ("unwrapPhase",), {}),
        ("n", ("unwrapPhase",), {}),
        ("bridging", ("unwrapPhase", "connectComponent"), {}),
        ("bridging", ("unwrapPhase",), {"end": "modify_network"}),
        ("bridging", ("unwrapPhase",), {"dostep": "velocity"}),
        ("bridging", ("unwrapPhase",), {"start": "velocity"}),
    ],
)
def test_run_reaches_mintpy_when_the_correction_is_not_affected(
    tmp_path, monkeypatch, method, datasets, steps
):
    from skyinsar import api

    _fake_mintpy(monkeypatch)
    with pytest.raises(_StartedError):
        api.run_mintpy(_runnable(tmp_path, method, datasets), stream=False, **steps)


def test_build_warns_but_succeeds_with_unwrap_error_method(tmp_path, stack, caplog):
    with caplog.at_level(logging.WARNING, logger="skyinsar"):
        _, res = _build(
            tmp_path, stack, "out", mintpy_options={"unwrapError.method": "bridging"}
        )
    assert "connectComponent" in caplog.text
    assert "connectComponent" in res["record"]["mintpy_option_warnings"][0]


def test_subset_and_load_options_are_reported_as_without_effect(tmp_path, stack, caplog):
    options = {"subset.lalo": "0.0:0.01,0.2:0.21", "load.unwFile": "x", "load.corFile": "auto"}
    with caplog.at_level(logging.WARNING, logger="skyinsar"):
        _, res = _build(tmp_path, stack, "out", mintpy_options=options)
    warnings = res["record"]["mintpy_option_warnings"]
    assert [w.split()[0] for w in warnings] == ["mintpy.subset.lalo", "mintpy.load.unwFile"]
    assert all("has no effect" in w for w in warnings)
    assert "mintpy.subset.lalo has no effect" in caplog.text


@pytest.mark.parametrize("word", ["off", "none", "false", "def", "default", "n"])
def test_mintpy_off_words_are_not_reported_as_active(tmp_path, stack, word):
    options = {"subset.lalo": word, "unwrapError.method": word}
    _, res = _build(tmp_path, stack, "out", mintpy_options=options)
    assert "mintpy_option_warnings" not in res["record"]


def test_no_option_warnings_by_default(tmp_path, stack):
    _, res = _build(tmp_path, stack, "out")
    assert "mintpy_option_warnings" not in res["record"]
