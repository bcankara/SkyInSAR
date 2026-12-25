# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""Tests for skyinsar.orbit."""

from __future__ import annotations

import datetime as dt
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from skyinsar.orbit import (
    Orbit,
    clear_listing_cache,
    download_orbit_file,
    find_orbit_file,
    list_orbit_files,
    parse_orbit_name,
    resolve_orbit_file,
    select_orbit_file,
)


class TestOrbitNames:
    def test_parse_poeorb(self):
        key = (
            "AUX_POEORB/S1C_OPER_AUX_POEORB_OPOD_20251201T070825_"
            "V20251110T225942_20251112T005942.EOF"
        )
        f = parse_orbit_name(key)
        assert f.platform == "S1C"
        assert f.orbit_type == "AUX_POEORB"
        assert f.valid_start == dt.datetime(2025, 11, 10, 22, 59, 42)
        assert f.name.endswith(".EOF")

    def test_unrelated_key(self):
        assert parse_orbit_name("AUX_POEORB/readme.txt") is None

    def test_select_latest_covering(self):
        keys = [
            "S1A_OPER_AUX_POEORB_OPOD_20251215T070000_V20251124T225942_20251126T005942.EOF",
            "S1A_OPER_AUX_POEORB_OPOD_20251216T070000_V20251124T225942_20251126T005942.EOF",
            "S1A_OPER_AUX_POEORB_OPOD_20251216T070000_V20251125T225942_20251127T005942.EOF",
            "S1C_OPER_AUX_POEORB_OPOD_20251216T070000_V20251124T225942_20251126T005942.EOF",
        ]
        files = [parse_orbit_name(k) for k in keys]
        t = dt.datetime(2025, 11, 25, 15, 35, 20)
        chosen = select_orbit_file(files, "S1A", t)
        assert chosen.production == dt.datetime(2025, 12, 16, 7, 0, 0)
        assert chosen.valid_start == dt.datetime(2025, 11, 24, 22, 59, 42)

    def test_select_none_when_uncovered(self):
        f = parse_orbit_name(
            "S1A_OPER_AUX_POEORB_OPOD_20251216T070000_V20251124T225942_20251126T005942.EOF"
        )
        assert select_orbit_file([f], "S1A", dt.datetime(2025, 11, 26, 0, 58, 0)) is None


class TestOrbitCachingAndOffline:
    def test_in_memory_listing_cache_avoids_duplicate_s3_requests(self):
        clear_listing_cache()
        xml_body = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            b"<IsTruncated>false</IsTruncated>"
            b"<Contents><Key>AUX_POEORB/"
            b"S1A_OPER_AUX_POEORB_OPOD_20251216T070000_V20251124T225942_20251126T005942.EOF"
            b"</Key></Contents></ListBucketResult>"
        )
        cm = MagicMock()
        cm.__enter__.return_value.read.return_value = xml_body
        with patch("urllib.request.urlopen", return_value=cm) as mock_open:
            first = list_orbit_files("AUX_POEORB/S1A_OPER_AUX_POEORB_OPOD_202512")
            second = list_orbit_files("AUX_POEORB/S1A_OPER_AUX_POEORB_OPOD_202512")
        assert len(first) == 1
        assert len(second) == 1
        mock_open.assert_called_once()
        clear_listing_cache()

    def test_resolve_uses_local_poeorb_and_respects_offline(self, tmp_path):
        orbit_name = (
            "S1A_OPER_AUX_POEORB_OPOD_20251216T070000_V20251124T225942_20251126T005942.EOF"
        )
        t = dt.datetime(2025, 11, 25, 15, 35, 20)

        # Offline + empty cache -> LookupError with zero network calls
        with patch("urllib.request.urlopen") as mock_open:
            with pytest.raises(LookupError, match="Offline mode"):
                resolve_orbit_file("S1A", t, orbit_dir=tmp_path, offline=True)
            with pytest.raises(LookupError, match="Offline mode"):
                find_orbit_file("S1A", t, offline=True)
            mock_open.assert_not_called()

        # Populate local cache -> both online and offline hit local file with zero network calls
        cached = tmp_path / orbit_name
        cached.write_text("<Earth_Explorer_File/>", encoding="utf-8")
        with patch("urllib.request.urlopen") as mock_open:
            path_on, name_on = resolve_orbit_file("S1A", t, orbit_dir=tmp_path, offline=False)
            path_off, name_off = resolve_orbit_file("S1A", t, orbit_dir=tmp_path, offline=True)
            mock_open.assert_not_called()
        assert path_on == cached
        assert name_on == orbit_name
        assert path_off == cached
        assert name_off == orbit_name

    def test_download_orbit_atomic_and_offline_guard(self, tmp_path):
        orb = parse_orbit_name(
            "AUX_POEORB/S1A_OPER_AUX_POEORB_OPOD_20251216T070000_"
            "V20251124T225942_20251126T005942.EOF"
        )
        with patch("urllib.request.urlopen") as mock_open:
            with pytest.raises(FileNotFoundError, match="Offline mode"):
                download_orbit_file(orb, tmp_path, offline=True)
            mock_open.assert_not_called()

        cm = MagicMock()
        cm.__enter__.return_value.read.return_value = b"<Earth_Explorer_File/>"
        with patch("urllib.request.urlopen", return_value=cm):
            saved = download_orbit_file(orb, tmp_path, offline=False)
        assert saved.read_bytes() == b"<Earth_Explorer_File/>"
        assert list(tmp_path.glob("*.part*")) == []


class TestOrbitInterpolation:
    def test_lagrange_matches_analytic_orbit(self, circular_orbit):
        orbit, truth, _, _ = circular_orbit(span_s=600.0)
        tq = np.linspace(-500.0, 500.0, 97) + 3.7
        pos, _ = orbit.interpolate(tq + 600.0)
        err = np.linalg.norm(pos - truth(tq), axis=1)
        assert err.max() < 1e-3

    def test_outside_range_raises(self, circular_orbit):
        orbit, *_ = circular_orbit()
        with pytest.raises(ValueError):
            orbit.interpolate(np.array([orbit.t[-1] + 1.0]))

    def test_from_eof(self, tmp_path, circular_orbit, make_eof):
        orbit, _, _, _ = circular_orbit(span_s=100.0)
        path = make_eof(tmp_path / "orbit.EOF", orbit)
        read = Orbit.from_eof(path)
        assert np.allclose(read.pos, orbit.pos)
        assert np.allclose(read.t, orbit.t)
        window = Orbit.from_eof(
            path,
            orbit.epoch + dt.timedelta(seconds=40),
            orbit.epoch + dt.timedelta(seconds=160),
        )
        assert len(window.t) == 13


class TestGeo2Rdr:
    def test_zero_doppler_time_and_range(self, circular_orbit):
        radius, beta = 7_070_000.0, 5.0
        orbit, truth, _, w = circular_orbit(radius=radius, beta_deg=beta)
        earth = 6_371_000.0
        theta0 = np.radians(0.8)
        target = earth * np.array([np.cos(theta0), 0.0, np.sin(theta0)])
        t, rng, pos, vel = orbit.geo2rdr(target[None, :], t_guess=600.0)
        theta = np.arctan(np.tan(theta0) / np.cos(np.radians(beta)))
        assert t[0] == pytest.approx(theta / w + 600.0, abs=1e-6)
        assert rng[0] == pytest.approx(np.linalg.norm(truth(theta / w)[0] - target), abs=1e-3)
        assert abs(np.dot(pos[0] - target, vel[0])) < 1e-3 * np.linalg.norm(vel[0])


def _listing(by_prefix):
    """Fake ``list_orbit_files`` over a fixed bucket; records the prefixes asked for."""
    asked = []

    def fake(prefix, *args, **kwargs):
        asked.append(prefix)
        found = []
        for name in by_prefix:
            orbit = parse_orbit_name(f"{name.split('_')[2]}_{name.split('_')[3]}/{name}")
            if orbit and orbit.key.startswith(prefix):
                found.append(orbit)
        return found

    return fake, asked


class TestOrbitSearch:
    def test_reprocessed_poeorb_is_found_outside_the_acquisition_months(self):
        # pre-2021 POEORB files in the bucket carry production dates of March 2021
        name = "S1A_OPER_AUX_POEORB_OPOD_20210307T232138_V20180614T225942_20180616T005942.EOF"
        fake, asked = _listing([name])
        with patch("skyinsar.orbit.list_orbit_files", side_effect=fake):
            found = find_orbit_file("S1A", dt.datetime(2018, 6, 15, 4, 0, 0))
        assert found.name == name
        assert asked[-1] == "AUX_POEORB/S1A_OPER_"

    def test_recent_date_does_not_list_the_whole_poeorb_archive(self):
        t = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(days=5)
        fake, asked = _listing([])
        with patch("skyinsar.orbit.list_orbit_files", side_effect=fake):
            with pytest.raises(LookupError):
                find_orbit_file("S1A", t)
        assert "AUX_POEORB/S1A_OPER_" not in asked

    def test_resorb_produced_in_the_following_month_is_found(self):
        name = "S1C_OPER_AUX_RESORB_OPOD_20261201T012859_V20261130T213330_20261201T010450.EOF"
        fake, _ = _listing([name])
        with patch("skyinsar.orbit.list_orbit_files", side_effect=fake):
            found = find_orbit_file("S1C", dt.datetime(2026, 11, 30, 23, 50, 0))
        assert found.name == name

    def test_covering_resorb_of_the_acquisition_month_is_kept(self):
        # a later file from the following month must not replace the covering one
        same = "S1C_OPER_AUX_RESORB_OPOD_20261130T234707_V20261130T195445_20261130T232805.EOF"
        later = "S1C_OPER_AUX_RESORB_OPOD_20261201T012859_V20261130T213330_20261201T010450.EOF"
        fake, _ = _listing([same, later])
        with patch("skyinsar.orbit.list_orbit_files", side_effect=fake):
            found = find_orbit_file("S1C", dt.datetime(2026, 11, 30, 21, 40, 0))
        assert found.name == same
