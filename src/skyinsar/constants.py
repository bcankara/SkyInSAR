# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Sentinel-1 IW-mode physical constants and CLI exit codes.

Only mission and geodetic constants live here. Scene-dependent values
(orbit direction, heading, incidence, slant range, satellite height,
centre-line time, baselines) are computed from precise orbits by
:mod:`skyinsar.geometry` and never replaced by nominal defaults.
"""

from __future__ import annotations

# Physical and WGS84 geodetic constants
SPEED_OF_LIGHT = 299_792_458.0  # m/s
GM_EARTH = 3.986004418e14  # m^3 / s^2
WGS84_A = 6_378_137.0  # m (semi-major axis)
WGS84_E2 = 6.69437999014e-3  # first eccentricity squared

# Sentinel-1 C-band SAR parameters
S1_CARRIER_FREQUENCY = 5.405e9  # Hz
S1_WAVELENGTH = SPEED_OF_LIGHT / S1_CARRIER_FREQUENCY  # ~0.05546576 m
S1_PRF = 486.486  # Hz (IW burst effective PRF)

# Sentinel-1 IW mode single-look pixel spacings (m)
S1_RANGE_PIXEL_SIZE = 2.329562  # slant range
S1_AZIMUTH_PIXEL_SIZE = 13.932898  # along track

# Sentinel-1 IW single-look spatial resolutions (m) used for NCORRLOOKS
S1_IW_RESOLUTION: dict[str, dict[str, float]] = {
    "IW1": {"range_resolution": 2.7, "azimuth_resolution": 22.5},
    "IW2": {"range_resolution": 3.1, "azimuth_resolution": 22.7},
    "IW3": {"range_resolution": 3.5, "azimuth_resolution": 22.6},
}

DEFAULT_ANTENNA_SIDE = -1  # right-looking
DEFAULT_PLATFORM = "Sen"  # MintPy sensor key for Sentinel-1 (S1A/B/C/D)
HDF5_PROCESSOR = "isce"  # Root PROCESSOR attribute written to HDF5 outputs

# Band indices (1-based) in raw 3-band CDSE openEO GeoTIFFs
OPENEO_WRAPPED_BAND = 1
OPENEO_UNW_BAND = 2
OPENEO_COH_BAND = 3

# Default DEM NaN guard threshold on valid phase pixels
DEFAULT_MAX_DEM_NAN_FRACTION = 0.05

# Standard CLI exit codes
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_EXISTS = 3
EXIT_PENDING = 4
EXIT_INTERRUPT = 130
