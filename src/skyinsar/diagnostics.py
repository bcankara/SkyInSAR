# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Read-only environment check behind ``skyinsar doctor``.

Each check returns one row ``{"name", "status", "message", "hint"}`` with status
``OK``, ``WARN`` or ``FAIL``. Nothing is written, installed or downloaded. The only
network access is the optional ``online=True`` probe of the CDSE openEO endpoint, which
is bounded by a timeout. Credentials are never printed: stored login state is reported
only as present or absent.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from skyinsar.constants import EXIT_ERROR, EXIT_OK

OK = "OK"
WARN = "WARN"
FAIL = "FAIL"

MIN_PYTHON = (3, 10)
WARN_FREE_GB = 20.0
FAIL_FREE_GB = 2.0
CDSE_ISSUER_MARKER = "dataspace.copernicus.eu"
REQUIRED_PACKAGES = (
    "numpy",
    "h5py",
    "rasterio",
    "pyproj",
    "shapely",
    "openeo",
    "rich",
    "questionary",
)
GIB = 1024**3

Check = dict[str, str]


def _row(name: str, status: str, message: str, hint: str = "") -> Check:
    return {"name": name, "status": status, "message": message, "hint": hint}


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


def check_python() -> Check:
    v = sys.version_info
    text = f"{v.major}.{v.minor}.{v.micro}"
    if (v.major, v.minor) < MIN_PYTHON:
        return _row(
            "python",
            FAIL,
            f"Python {text} is too old (>= {MIN_PYTHON[0]}.{MIN_PYTHON[1]} required).",
            "Create an environment with a newer interpreter, for example "
            "`conda create -n skyinsar python=3.11`.",
        )
    return _row("python", OK, f"Python {text}")


def check_platform() -> Check:
    if sys.platform == "win32":
        return _row(
            "platform",
            WARN,
            f"Native Windows ({platform.platform()}).",
            "Use WSL2 for MintPy and the geospatial stack; install skyinsar inside the "
            "WSL2 distribution.",
        )
    return _row("platform", OK, platform.platform())


def _package_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _import_error(name: str) -> str | None:
    """Why ``import <name>`` fails, or None when it works (metadata alone can mislead)."""
    try:
        importlib.import_module(name)
    except Exception as exc:  # a broken binary install can raise more than ImportError
        return f"{type(exc).__name__}: {exc}"
    return None


def check_packages() -> list[Check]:
    rows: list[Check] = []
    for name in (*REQUIRED_PACKAGES, "skyinsar"):
        ver = _package_version(name)
        if ver is None and name == "skyinsar":
            from skyinsar import __version__

            ver = __version__
        error = None if name == "skyinsar" else _import_error(name)
        if ver is None or error is not None:
            rows.append(
                _row(
                    f"package:{name}",
                    FAIL,
                    f"{name} is not installed."
                    if error is None
                    else f"{name} cannot be imported ({error}).",
                    "Install the dependencies with `pip install skyinsar` "
                    "or `conda env create -f environment.yml`.",
                )
            )
        else:
            rows.append(_row(f"package:{name}", OK, f"{name} {ver}"))
    return rows


def check_mintpy() -> Check:
    try:
        found = importlib.util.find_spec("mintpy") is not None
    except (ImportError, ValueError):
        found = False
    if not found:
        return _row(
            "mintpy",
            WARN,
            "MintPy is not importable (optional; needed only for `skyinsar run`).",
            'Install it with `pip install "skyinsar[mintpy]"` or '
            "`conda install -c conda-forge mintpy`.",
        )
    ver = _package_version("mintpy") or "unknown version"
    return _row("mintpy", OK, f"MintPy {ver}")


def check_tropo_default() -> Check:
    """Readiness of the default tropospheric method (opera); never prints secrets."""
    from skyinsar.api import EARTHDATA_HOST, _netrc_candidates, _netrc_has_machine

    missing = [m for m in ("asf_search", "fsspec") if importlib.util.find_spec(m) is None]
    paths = _netrc_candidates()
    has_entry = any(p.is_file() and _netrc_has_machine(p, EARTHDATA_HOST) for p in paths)
    msg = (
        "default tropospheric method opera: Earthdata entry in netrc "
        f"{'yes' if has_entry else 'no'} ({', '.join(str(p) for p in paths)}), "
        f"asf_search/fsspec {'installed' if not missing else 'missing: ' + ', '.join(missing)}"
    )
    if has_entry and not missing:
        return _row("tropo-default", OK, msg)
    return _row(
        "tropo-default",
        WARN,
        msg,
        "Add `machine urs.earthdata.nasa.gov login USER password PASSWORD` to ~/.netrc "
        "(free account: https://urs.earthdata.nasa.gov) and install asf_search and fsspec, "
        "or choose another method with `--mintpy-opt troposphericDelay.method=pyaps|no`.",
    )


def _nearest_existing(path: Path) -> Path:
    p = path
    while not p.exists() and p != p.parent:
        p = p.parent
    return p


def check_cache() -> Check:
    from skyinsar.cache import get_cache_dir

    try:
        cache = get_cache_dir()
    except Exception as exc:  # pragma: no cover - defensive
        return _row("cache", FAIL, f"Cache directory cannot be resolved: {exc}")
    anchor = _nearest_existing(cache)
    if not anchor.is_dir() or not os.access(anchor, os.W_OK | os.X_OK):
        return _row(
            "cache",
            FAIL,
            f"Cache directory {cache} is not writable.",
            "Point the cache to a writable location with `export SKYINSAR_CACHE_DIR=/path` "
            "or pass --cache-dir.",
        )
    state = "exists" if cache.exists() else "will be created on first use"
    return _row("cache", OK, f"{cache} ({state}, writable)")


def check_disk(
    path: Path | None = None,
    *,
    warn_gb: float = WARN_FREE_GB,
    fail_gb: float = FAIL_FREE_GB,
) -> Check:
    target = _nearest_existing(Path(path) if path is not None else Path.cwd())
    try:
        free_gb = shutil.disk_usage(target).free / GIB
    except OSError as exc:
        return _row("disk", FAIL, f"Free space of {target} cannot be read: {exc}")
    message = f"{free_gb:.1f} GB free at {target}"
    if free_gb < fail_gb:
        return _row(
            "disk",
            FAIL,
            message + f" (below {fail_gb:g} GB).",
            "Free disk space or choose another directory with --path; a stack build "
            "needs several GB.",
        )
    if free_gb < warn_gb:
        return _row(
            "disk",
            WARN,
            message + f" (below {warn_gb:g} GB).",
            "Large stacks need tens of GB; free space or choose another directory "
            "with --path.",
        )
    return _row("disk", OK, message)


def check_orbit_dir(orbit_dir: str | Path) -> Check:
    p = Path(orbit_dir).expanduser()
    if not p.is_dir():
        return _row(
            "orbit-dir",
            FAIL,
            f"{p} does not exist or is not a directory.",
            "Create it and place Sentinel-1 .EOF orbit files in it, or omit --orbit-dir "
            "to use the cache.",
        )
    if not os.access(p, os.R_OK | os.X_OK):
        return _row("orbit-dir", FAIL, f"{p} is not readable.", "Fix the directory permissions.")
    count = sum(1 for f in p.iterdir() if f.is_file() and f.suffix.upper() == ".EOF")
    if count == 0:
        return _row(
            "orbit-dir",
            WARN,
            f"{p} holds no .EOF files.",
            "Run `skyinsar build` without --offline to download orbits into it.",
        )
    return _row("orbit-dir", OK, f"{p}: {count} .EOF file(s)")


def check_dem(dem: str | Path) -> Check:
    text = str(dem)
    if text.strip().lower() == "glo30":
        return _row(
            "dem",
            OK,
            "DEM source is Copernicus GLO-30 (tiles are fetched or read from the cache).",
        )
    from skyinsar.dem import _LOCAL_DEM_EXTS

    p = Path(text).expanduser()
    if not p.exists():
        return _row(
            "dem",
            FAIL,
            f"DEM source {p} does not exist.",
            "Pass a .tif/.hgt/.dem file, a folder of tiles, a .zip, or `glo30`.",
        )
    if p.is_dir():
        files = [f for f in sorted(p.iterdir()) if f.is_file()]
    else:
        files = [p]
    rasters = [f for f in files if f.suffix.lower() in _LOCAL_DEM_EXTS]
    archives = [f for f in files if f.suffix.lower() == ".zip"]
    if not rasters:
        if archives:
            return _row("dem", OK, f"{p}: {len(archives)} .zip archive(s) (not opened).")
        return _row(
            "dem",
            FAIL,
            f"{p} holds no DEM tiles (.tif, .hgt, .dem, .zip).",
            "Check the --dem path.",
        )
    import rasterio

    try:
        with rasterio.open(rasters[0]) as src:
            detail = f"{src.width}x{src.height}, CRS {src.crs}"
    except Exception as exc:
        return _row(
            "dem",
            FAIL,
            f"{rasters[0].name} cannot be opened by rasterio: {exc}",
            "Check that the file is a valid raster.",
        )
    return _row("dem", OK, f"{p}: {len(rasters)} tile(s); first tile {detail}")


def _openeo_data_dir() -> Path | None:
    """Locate the openEO client data directory without creating it."""
    try:
        from openeo.config import get_user_data_dir

        return Path(get_user_data_dir(auto_create=False))
    except Exception:
        return None


def stored_cdse_token_present(data_dir: Path | None = None) -> bool | None:
    """Return True if the openEO client stores a CDSE refresh token, False if not.

    The openEO Python client keeps refresh tokens in ``refresh-tokens.json`` in its user
    data directory, keyed by OIDC issuer URL and client id. Only the presence of an entry
    under a CDSE issuer is reported; token values are never read into the result.
    Returns None when the state cannot be determined (unreadable or malformed file).
    """
    base = data_dir if data_dir is not None else _openeo_data_dir()
    if base is None:
        return False
    store = Path(base) / "refresh-tokens.json"
    if not store.is_file():
        return False
    try:
        doc = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    for issuer, clients in doc.items():
        if CDSE_ISSUER_MARKER not in str(issuer) or not isinstance(clients, dict):
            continue
        for entry in clients.values():
            if isinstance(entry, dict) and entry.get("refresh_token"):
                return True
    return False


def check_cdse_auth() -> Check:
    present = stored_cdse_token_present()
    if present is True:
        return _row("cdse-auth", OK, "A stored CDSE refresh token is present (offline check).")
    if present is None:
        return _row(
            "cdse-auth",
            WARN,
            "The openEO refresh-token store exists but cannot be read.",
            "Run `skyinsar status jobs.json` to log in again.",
        )
    return _row(
        "cdse-auth",
        WARN,
        "No stored CDSE refresh token found (only submit, status and download need a login).",
        "The first `skyinsar submit`, `status` or `download` starts the device-code login "
        "and stores a token. Probe with `skyinsar doctor --online`.",
    )


def check_cdse_online(
    timeout: float = 15.0,
    *,
    connect_fn: Callable[..., Any] | None = None,
    url: str | None = None,
) -> Check:
    """Connect to the CDSE openEO endpoint and try the stored token (no interactive login)."""
    from skyinsar import openeo_client as oc
    from skyinsar.errors import classify_network_error

    endpoint = url or oc.DEFAULT_BACKEND
    if connect_fn is None:
        import openeo

        connect_fn = openeo.connect
    try:
        conn = connect_fn(endpoint, default_timeout=int(max(1, round(timeout))))
    except Exception as exc:
        mapped = classify_network_error(exc, what=f"Connecting to {endpoint}")
        code = mapped.code if mapped is not None else "NET-UNREACHABLE"
        return _row(
            "cdse-online",
            FAIL,
            f"[{code}] {endpoint} is not reachable: {exc}",
            "Check the internet connection, proxy and firewall settings, then retry.",
        )

    refresh = getattr(conn, "authenticate_oidc_refresh_token", None)
    if not callable(refresh):
        return _row(
            "cdse-online",
            OK,
            f"{endpoint} is reachable; authentication state cannot be probed with this client.",
        )
    try:
        refresh()
    except Exception as exc:
        mapped = classify_network_error(exc, what="Token refresh")
        if mapped is not None and mapped.code == "NET-UNREACHABLE":
            return _row(
                "cdse-online",
                FAIL,
                f"[{mapped.code}] {endpoint} answered, but the token refresh failed: {exc}",
                "Retry in a few minutes.",
            )
        return _row(
            "cdse-online",
            WARN,
            f"{endpoint} is reachable but not authenticated ({type(exc).__name__}).",
            "Run `skyinsar status jobs.json` (or submit/download) to complete the "
            "device-code login.",
        )
    return _row("cdse-online", OK, f"{endpoint} is reachable and authenticated.")


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------


def _safe(name: str, func: Callable[[], Check | list[Check]]) -> list[Check]:
    try:
        out = func()
    except Exception as exc:
        return [_row(name, FAIL, f"The check crashed: {type(exc).__name__}: {exc}")]
    return out if isinstance(out, list) else [out]


def run_doctor(
    *,
    path: str | Path | None = None,
    orbit_dir: str | Path | None = None,
    dem: str | Path | None = None,
    online: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Run all checks and return ``{"ok", "exit_code", "counts", "checks"}``."""
    jobs: list[tuple[str, Callable[[], Check | list[Check]]]] = [
        ("python", check_python),
        ("platform", check_platform),
        ("packages", check_packages),
        ("mintpy", check_mintpy),
        ("tropo-default", check_tropo_default),
        ("cache", check_cache),
        ("disk", lambda: check_disk(Path(path) if path is not None else None)),
    ]
    if orbit_dir is not None:
        jobs.append(("orbit-dir", lambda: check_orbit_dir(orbit_dir)))
    if dem is not None:
        jobs.append(("dem", lambda: check_dem(dem)))
    jobs.append(("cdse-auth", check_cdse_auth))
    if online:
        jobs.append(("cdse-online", lambda: check_cdse_online(timeout)))

    checks: list[Check] = []
    for name, func in jobs:
        checks.extend(_safe(name, func))

    counts = {OK: 0, WARN: 0, FAIL: 0}
    for c in checks:
        counts[c["status"]] += 1
    ok = counts[FAIL] == 0
    return {
        "ok": ok,
        "exit_code": EXIT_OK if ok else EXIT_ERROR,
        "counts": counts,
        "checks": checks,
    }
