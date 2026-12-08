# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar.config."""

from __future__ import annotations

from pathlib import Path

import pytest

from skyinsar.config import DEFAULT_CONFIG_NAME, write_mintpy_config


def _parse_cfg(config_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in config_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("mintpy.") and "=" in line:
            key, value = line.split("=", 1)
            out[key.strip()] = value.strip()
    return out


def test_default_mintpy_cfg_contract(tmp_path):
    cfg = write_mintpy_config(tmp_path / "work")
    assert cfg.name == DEFAULT_CONFIG_NAME == "mintpy.cfg"
    values = _parse_cfg(cfg)
    assert values["mintpy.load.processor"] == "hyp3"
    assert values["mintpy.load.autoPath"] == "no"
    assert values["mintpy.load.unwFile"] == "auto"
    assert values["mintpy.load.demFile"] == "auto"
    assert values["mintpy.networkInversion.weightFunc"] == "var"
    assert values["mintpy.networkInversion.maskDataset"] == "no"
    assert values["mintpy.topographicResidual"] == "yes"


def test_min_temp_coh_default_is_mintpys_0_7(tmp_path):
    cfg = write_mintpy_config(tmp_path / "work")
    assert _parse_cfg(cfg)["mintpy.networkInversion.minTempCoh"] == "0.7"
    assert "Yunjun" in cfg.read_text(encoding="utf-8")


def test_custom_options_normalise_prefix_and_replace_without_duplicates(tmp_path):
    cfg = write_mintpy_config(
        tmp_path,
        custom_options={
            "networkInversion.minTempCoh": 0.8,
            "mintpy.networkInversion.minRedundancy": 2,
            "mintpy.deramp": "linear",
        },
    )
    text = cfg.read_text(encoding="utf-8")
    values = _parse_cfg(cfg)
    assert values["mintpy.networkInversion.minTempCoh"] == "0.8"
    assert values["mintpy.networkInversion.minRedundancy"] == "2"  # appended
    assert values["mintpy.deramp"] == "linear"
    for key in values:
        assert sum(ln.startswith(key + " ") for ln in text.splitlines()) == 1
    assert "Custom Options" in text
    assert text.index("minRedundancy") > text.index("Custom Options")
    # the replaced template line keeps its place (before Custom Options)
    assert text.index("minTempCoh   = 0.8") < text.index("Custom Options")


def test_custom_options_unknown_key_lists_close_matches(tmp_path):
    from skyinsar.config import mintpy_default_keys
    from skyinsar.errors import SkyInsarError

    if mintpy_default_keys() is None:
        pytest.skip("needs an installed MintPy (keys are checked against its smallbaselineApp.cfg)")

    with pytest.raises(SkyInsarError) as out:
        write_mintpy_config(tmp_path, custom_options={"networkInversion.minTempCoh_": 0.5})
    assert out.value.code == "USAGE-INVALID"
    assert "Close matches" in out.value.message
    assert "mintpy.networkInversion.minTempCoh" in out.value.message


def test_custom_options_accepted_with_warning_when_mintpy_missing(tmp_path, monkeypatch, caplog):
    import skyinsar.config as config

    monkeypatch.setattr(config, "mintpy_default_keys", lambda: None)
    with caplog.at_level("WARNING"):
        cfg = write_mintpy_config(tmp_path, custom_options={"some.unknownKey": "x"})
    assert _parse_cfg(cfg)["mintpy.some.unknownKey"] == "x"
    assert "not validated" in caplog.text


def test_overwrite_protection(tmp_path):
    work = tmp_path / "work"
    cfg = write_mintpy_config(work, project_name="first")
    assert "first" in cfg.read_text(encoding="utf-8")

    with pytest.raises(FileExistsError, match="--overwrite"):
        write_mintpy_config(work, project_name="second", overwrite=False)

    cfg2 = write_mintpy_config(work, project_name="second", overwrite=True)
    assert "second" in cfg2.read_text(encoding="utf-8")


def test_exclude_date12_written_and_parsed_like_mintpy(tmp_path):
    from skyinsar.config import write_mintpy_config

    path = write_mintpy_config(
        tmp_path, exclude_date12=[("20260101", "20260113"), ("2026-02-01", "2026-02-13")]
    )
    line = next(
        ln for ln in path.read_text(encoding="utf-8").splitlines()
        if ln.startswith("mintpy.network.excludeDate12")
    )
    value = line.split("=", 1)[1].strip()
    # the format MintPy's read_template2inps splits on ','
    assert value.split(",") == ["20260101_20260113", "20260201_20260213"]
    assert "excludeDate12" not in write_mintpy_config(
        tmp_path, config_name="b.cfg"
    ).read_text(encoding="utf-8")
