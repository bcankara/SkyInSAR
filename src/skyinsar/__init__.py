# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
SkyInSAR: Sentinel-1 InSAR time-series stacks from CDSE openEO interferograms.

Builds MintPy-compatible ``inputs/ifgramStack.h5``, ``inputs/geometryGeo.h5``
and ``mintpy.cfg`` directly from raw 3-band CDSE openEO GeoTIFFs, Sentinel-1
precise orbits, and a DEM (local or Copernicus GLO-30) without intermediate
GeoTIFF splitting or ``.rsc`` sidecars.
"""

__version__ = "1.1.0"
__author__ = "Burak Can Kara"
__email__ = "burakcan.kara@amasya.edu.tr"
__license__ = "GPL-3.0-or-later"

import importlib
from typing import TYPE_CHECKING

from skyinsar.api import (
    MintPyError,
    MintPyNotInstalledError,
    SkyInsarError,
    UsageError,
    build,
    build_selection,
    connect,
    doctor,
    download,
    rank_bursts,
    run_mintpy,
    search,
    status,
    submit,
    suggest_submission,
)
from skyinsar.config import write_mintpy_config

if TYPE_CHECKING:
    from skyinsar.dem import prepare_dem
    from skyinsar.geometry import compute_stack_geometry
    from skyinsar.writer import build_stack

# Imported on first access (PEP 562), so that `skyinsar doctor` and `--help` still work
# when numpy, h5py, rasterio or pyproj is missing or broken.
_LAZY_NAMES = {
    "build_stack": "writer",
    "compute_stack_geometry": "geometry",
    "prepare_dem": "dem",
}
_LAZY_MODULES = frozenset(
    {
        "acquisitions",
        "dem",
        "geometry",
        "grid",
        "openeo_client",
        "orbit",
        "provenance",
        "quality",
        "reference",
        "snap_header",
        "writer",
    }
)


def __getattr__(name: str):
    if name in _LAZY_NAMES:
        module = importlib.import_module(f"{__name__}.{_LAZY_NAMES[name]}")
        value = globals()[name] = getattr(module, name)
        return value
    if name in _LAZY_MODULES:
        return importlib.import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_NAMES) | _LAZY_MODULES)

__all__ = [
    "MintPyError",
    "MintPyNotInstalledError",
    "SkyInsarError",
    "UsageError",
    "__version__",
    "build",
    "build_selection",
    "build_stack",
    "compute_stack_geometry",
    "connect",
    "doctor",
    "download",
    "prepare_dem",
    "rank_bursts",
    "run_mintpy",
    "search",
    "status",
    "submit",
    "suggest_submission",
    "write_mintpy_config",
]
