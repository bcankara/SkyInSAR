# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar.snap_header."""

from __future__ import annotations

import logging
import struct

import pytest

from skyinsar.snap_header import (
    SNAP_TAG,
    _snap_date,
    crosscheck_baselines,
    read_dimap_header,
    read_tiff_tag,
    snap_geolocation_grid,
    snap_pair_baselines,
)


def _tiff(value: bytes | None, order: str = ">", big: bool = False) -> bytes:
    """Minimal TIFF with an ImageWidth entry and, optionally, tag 65000 (ASCII)."""
    entries = [(256, 3, 1, struct.pack(order + "H", 4))]
    if value is not None:
        entries.append((SNAP_TAG, 2, len(value), value))
    head = (b"MM" if order == ">" else b"II")
    if big:
        head += struct.pack(order + "HHHQ", 43, 8, 0, 16)
        ifd_size = 8 + 20 * len(entries) + 8
        field, count_fmt, entry_fmt, off_fmt = 8, "Q", "HHQ", "Q"
    else:
        head += struct.pack(order + "HI", 42, 8)
        ifd_size = 2 + 12 * len(entries) + 4
        field, count_fmt, entry_fmt, off_fmt = 4, "H", "HHI", "I"
    data_offset = len(head) + ifd_size
    ifd, data = struct.pack(order + count_fmt, len(entries)), b""
    for tag, typ, count, raw in entries:
        ifd += struct.pack(order + entry_fmt, tag, typ, count)
        if len(raw) <= field:
            ifd += raw.ljust(field, b"\0")
        else:
            ifd += struct.pack(order + off_fmt, data_offset + len(data))
            data += raw
    ifd += struct.pack(order + off_fmt, 0)
    return head + ifd + data


def _header(ref: str, sec: str, value: float, reverse: float) -> bytes:
    """DIMAP header shaped like the CDSE products: ISO-8859-1, both pair directions."""
    def secondary(name, perp):
        return (f'<MDElem name="Secondary_{name}">'
                f'<MDATTR name="Perp Baseline" type="float64" mode="rw">{perp}</MDATTR>'
                f'<MDATTR name="Temp Baseline" type="float64" mode="rw">6.0</MDATTR></MDElem>')
    text = (
        '<?xml version="1.0" encoding="ISO-8859-1"?>\n'
        '<Dimap_Document name="tmp_geocoded_interferogram.dim"><Dataset_Sources>'
        '<MDElem name="metadata"><MDElem name="Abstracted_Metadata">'
        '<MDATTR name="incidence_near" type="float64">99999.0</MDATTR>'
        '<MDATTR name="comment" type="ascii">angle in °</MDATTR></MDElem>'
        '<MDElem name="Baselines">'
        f'<MDElem name="Ref_{ref}">{secondary(ref, 0.0)}{secondary(sec, value)}</MDElem>'
        f'<MDElem name="Ref_{sec}">{secondary(ref, reverse)}{secondary(sec, 0.0)}</MDElem>'
        '</MDElem></MDElem></Dataset_Sources></Dimap_Document>'
    )
    return text.encode("latin-1") + b"\0"


HEADER = _header("25Nov2025", "01Dec2025", -29.221569061279297, 29.20039176940918)


def test_snap_date():
    assert _snap_date("Ref_25Nov2025") == "20251125"
    assert _snap_date("Secondary_01Dec2025") == "20251201"
    with pytest.raises(ValueError):
        _snap_date("Ref_2025-11-25")


@pytest.mark.parametrize("order,big", [(">", False), ("<", False), (">", True), ("<", True)])
def test_read_header_all_layouts(tmp_path, order, big):
    path = tmp_path / "a.tif"
    path.write_bytes(_tiff(HEADER, order, big))
    assert read_tiff_tag(path, SNAP_TAG) == HEADER
    root = read_dimap_header(path)
    assert root.tag == "Dimap_Document"
    assert snap_pair_baselines(root) == {
        ("20251125", "20251125"): 0.0,
        ("20251125", "20251201"): pytest.approx(-29.221569061279297),
        ("20251201", "20251125"): pytest.approx(29.20039176940918),
        ("20251201", "20251201"): 0.0,
    }


def test_inline_value_and_missing_tag(tmp_path):
    path = tmp_path / "small.tif"
    path.write_bytes(_tiff(b"ab\0"))
    assert read_tiff_tag(path, SNAP_TAG) == b"ab\0"
    assert read_tiff_tag(path, 256) == struct.pack(">H", 4)
    path.write_bytes(_tiff(None))
    assert read_tiff_tag(path, SNAP_TAG) is None
    assert read_dimap_header(path) is None


def test_not_a_tiff(tmp_path):
    path = tmp_path / "x.tif"
    path.write_bytes(b"PK\3\4 not a tiff")
    with pytest.raises(ValueError, match="not a TIFF"):
        read_tiff_tag(path, SNAP_TAG)


def _stack(tmp_path):
    (tmp_path / "phase_coh_20251125T153521_20251201T153418.tif").write_bytes(_tiff(HEADER))
    (tmp_path / "phase_coh_20251201T153418_20251207T153520.tif").write_bytes(_tiff(None))
    return tmp_path


def test_crosscheck_agrees(tmp_path, caplog):
    acquisitions = [{"date": "20251125", "bperp_mean": 0.0},
                    {"date": "20251201", "bperp_mean": -29.223455976993154},
                    {"date": "20251207", "bperp_mean": 12.0}]
    with caplog.at_level(logging.INFO):
        out = crosscheck_baselines(_stack(tmp_path), acquisitions)
    assert out["products"] == 2
    assert out["products_with_snap_header"] == 1
    assert out["pairs_compared"] == 1
    pair = out["pairs"][0]
    assert pair["pair"] == "20251125_20251201"
    assert pair["snap_m"] == pytest.approx(-29.221569061279297)
    assert pair["difference_m"] == pytest.approx(-0.0018869, abs=1e-6)
    assert out["max_abs_difference_m"] == pytest.approx(0.0018869, abs=1e-6)
    assert "agree with SNAP" in caplog.text


def test_crosscheck_warns_on_mismatch(tmp_path, caplog):
    acquisitions = [{"date": "20251125", "bperp_mean": 0.0},
                    {"date": "20251201", "bperp_mean": 29.2}]
    with caplog.at_level(logging.WARNING):
        out = crosscheck_baselines(_stack(tmp_path), acquisitions)
    assert out["max_abs_difference_m"] == pytest.approx(58.42, abs=0.01)
    assert "differ by more than" in caplog.text
    assert out["pairs_outside_tolerance"] == 1
    assert out["pairs"][0]["within_tolerance"] is False


def _big_baseline_stack(tmp_path, snap_value):
    header = _header("25Nov2025", "01Dec2025", snap_value, -snap_value)
    (tmp_path / "phase_coh_20251125T153521_20251201T153418.tif").write_bytes(_tiff(header))
    return tmp_path


def test_crosscheck_relative_tolerance_scales_with_baseline(tmp_path, caplog):
    # 4.5 m apart on a 300 m baseline (1.5 %): inside max(2 m, 3 % of |B|) = 9 m
    stack = _big_baseline_stack(tmp_path, 300.0)
    acq = [{"date": "20251125", "bperp_mean": 0.0}, {"date": "20251201", "bperp_mean": 295.5}]
    with caplog.at_level(logging.INFO):
        out = crosscheck_baselines(stack, acq)
    assert out["max_abs_difference_m"] == pytest.approx(4.5, abs=0.01)
    pair = out["pairs"][0]
    assert pair["tolerance_m"] == pytest.approx(8.865)
    assert pair["within_tolerance"] is True
    assert out["pairs_outside_tolerance"] == 0
    assert "agree with SNAP" in caplog.text
    assert "differ by more than" not in caplog.text


def test_crosscheck_small_baseline_uses_absolute_floor(tmp_path):
    # 2.5 m apart on a 29 m baseline: 3 % is only 0.9 m, the 2 m floor applies and is exceeded
    out = crosscheck_baselines(
        _stack(tmp_path),
        [{"date": "20251125", "bperp_mean": 0.0}, {"date": "20251201", "bperp_mean": -26.72}],
    )
    assert out["pairs"][0]["tolerance_m"] == pytest.approx(2.0)
    assert out["pairs_outside_tolerance"] == 1
    # tolerance is overridable
    out = crosscheck_baselines(
        _stack(tmp_path),
        [{"date": "20251125", "bperp_mean": 0.0}, {"date": "20251201", "bperp_mean": -26.72}],
        tolerance_abs_m=3.0,
    )
    assert out["pairs_outside_tolerance"] == 0


def test_crosscheck_records_ratio_statistics(tmp_path):
    stack = _big_baseline_stack(tmp_path, 300.0)
    acq = [{"date": "20251125", "bperp_mean": 0.0}, {"date": "20251201", "bperp_mean": 295.0}]
    out = crosscheck_baselines(stack, acq)
    assert out["ratio_pairs"] == 1
    assert out["ratio_median"] == pytest.approx(300.0 / 295.0)
    assert out["ratio_min"] == out["ratio_max"] == pytest.approx(300.0 / 295.0)


def test_crosscheck_without_headers(tmp_path):
    (tmp_path / "phase_coh_20251125T153521_20251201T153418.tif").write_bytes(_tiff(None))
    out = crosscheck_baselines(tmp_path, [{"date": "20251125", "bperp_mean": 0.0}])
    assert out["products_with_snap_header"] == 0
    assert out["pairs_compared"] == 0
    assert "max_abs_difference_m" not in out


def test_snap_99999_placeholder_ignored_with_warning(tmp_path, caplog):
    header_99999 = _header("25Nov2025", "01Dec2025", 99999.0, -99999.0)
    path = tmp_path / "phase_coh_20251125T153521_20251201T153418.tif"
    path.write_bytes(_tiff(header_99999))
    root = read_dimap_header(path)
    with caplog.at_level(logging.WARNING):
        baselines = snap_pair_baselines(root)
    assert ("20251125", "20251201") not in baselines
    assert ("20251201", "20251125") not in baselines
    assert "placeholder" in caplog.text.lower()


def test_snap_geolocation_grid_and_99999_filter(tmp_path, caplog):
    xml = (
        '<?xml version="1.0" encoding="ISO-8859-1"?>'
        '<Dimap_Document><Dataset_Sources><MDElem name="metadata">'
        '<MDElem name="geolocationGridPointList">'
        '<MDElem name="geolocationGridPoint">'
        '<MDATTR name="latitude">44.85</MDATTR>'
        '<MDATTR name="longitude">10.45</MDATTR>'
        '<MDATTR name="incidenceAngle">39.12</MDATTR>'
        '<MDATTR name="slantRangeTime">0.0058</MDATTR>'
        "</MDElem>"
        '<MDElem name="geolocationGridPoint">'
        '<MDATTR name="latitude">44.90</MDATTR>'
        '<MDATTR name="longitude">10.50</MDATTR>'
        '<MDATTR name="incidenceAngle">99999.0</MDATTR>'
        "</MDElem>"
        "</MDElem></MDElem></Dataset_Sources></Dimap_Document>"
    ).encode("latin-1") + b"\0"
    path = tmp_path / "geo.tif"
    path.write_bytes(_tiff(xml))
    root = read_dimap_header(path)
    with caplog.at_level(logging.WARNING):
        pts = snap_geolocation_grid(root)
    assert len(pts) == 1
    assert pts[0]["latitude"] == pytest.approx(44.85)
    assert pts[0]["longitude"] == pytest.approx(10.45)
    assert pts[0]["incidence_angle"] == pytest.approx(39.12)
    assert pts[0]["slant_range_time"] == pytest.approx(0.0058)
    assert "placeholder" in caplog.text.lower()



def test_crosscheck_snap_value_includes_along_track(tmp_path):
    # SNAP reports sign(Bperp) * hypot(Bperp, B_along): 30 m cross + 40 m along -> -50 m
    header = _header("25Nov2025", "01Dec2025", -50.0, 50.0)
    (tmp_path / "phase_coh_20251125T153521_20251201T153418.tif").write_bytes(_tiff(header))
    acq = [
        {"date": "20251125", "bperp_mean": 0.0, "balong_mean": 0.0},
        {"date": "20251201", "bperp_mean": -30.0, "balong_mean": 40.0},
    ]
    out = crosscheck_baselines(tmp_path, acq)
    pair = out["pairs"][0]
    assert pair["reconstructed_bperp_m"] == pytest.approx(-30.0)
    assert pair["reconstructed_balong_m"] == pytest.approx(40.0)
    assert pair["reconstructed_snap_equivalent_m"] == pytest.approx(-50.0)
    assert pair["snap_m"] == pytest.approx(-50.0)
    assert pair["difference_m"] == pytest.approx(0.0, abs=1e-9)
    assert pair["within_tolerance"] is True
