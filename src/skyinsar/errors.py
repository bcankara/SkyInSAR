# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Deterministic error catalogue for SkyInSAR.

Every user-facing failure carries a short, stable code (for example
``ORBIT-MISSING``), a process exit code, a one-line title and a hint that tells
the user what to do next. The catalogue is a plain registry (:data:`REGISTRY`),
so the command line, the ``--json`` payloads and ``docs/errors.md`` are all
generated from one source and cannot drift apart.

The public exception classes (:class:`SkyInsarError`, :class:`UsageError`,
:class:`MintPyError`, :class:`MintPyNotInstalledError`) are re-exported from
:mod:`skyinsar`. Data errors raised by the processing modules also derive from
the standard exception they replaced (``ValueError``, ``LookupError``,
``FileNotFoundError``, ``FileExistsError``, ``RuntimeError``), so existing
``except`` clauses keep working.

Print the generated reference with ``python -m skyinsar.errors --markdown``.
"""

from __future__ import annotations

import argparse
import re
import sys
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from skyinsar.constants import EXIT_ERROR, EXIT_EXISTS, EXIT_USAGE

__all__ = [
    "JOB_LIMIT_CODE",
    "REGISTRY",
    "ErrorSpec",
    "MintPyError",
    "MintPyNotInstalledError",
    "SkyInsarError",
    "UsageError",
    "classify_network_error",
    "coded",
    "error_payload",
    "is_job_limit",
    "job_limit_value",
    "markdown_table",
    "spec_for",
]


@dataclass(frozen=True)
class ErrorSpec:
    """One catalogue entry."""

    code: str
    exit_code: int
    title: str
    hint: str
    kind: str = "value"  # usage | value | lookup | notfound | exists | runtime


def _specs() -> list[ErrorSpec]:
    u, v, lk, nf, ex, rt = "usage", "value", "lookup", "notfound", "exists", "runtime"
    return [
        # --- usage and input errors (exit 2) ---
        ErrorSpec("USAGE-INVALID", EXIT_USAGE, "Invalid or inconsistent input",
                  "Check the command arguments; run `skyinsar <command> --help`.", u),
        ErrorSpec("INPUT-BBOX", EXIT_USAGE, "Invalid bounding box",
                  "Pass four numbers with west < east and south < north, in degrees: "
                  "`--bbox WEST SOUTH EAST NORTH`.", u),
        ErrorSpec("SUBMIT-ARGS-MISSING", EXIT_USAGE,
                  "Required options for a fresh submission are missing",
                  "A new submission needs --start, --end, one area (--bbox, --point or "
                  "--aoi) and --manifest. Pass --track, --burst-id and --sub-swath together, "
                  "or leave all three out to get a suggested burst. Use `--resume jobs.json` "
                  "to continue an existing manifest.", u),
        ErrorSpec("INPUT-AOI", EXIT_USAGE, "Invalid or ambiguous area of interest",
                  "Give exactly one of --bbox WEST SOUTH EAST NORTH, --point LON LAT or "
                  "--aoi FILE.geojson (Polygon or MultiPolygon in WGS84, as geometry, "
                  "Feature or FeatureCollection).", u),
        ErrorSpec("SUBMIT-NO-CANDIDATE", EXIT_USAGE, "No burst can be suggested",
                  "Only IW1, IW2 and IW3 bursts with at least two dates are suggested for "
                  "the chosen direction. Widen the period or the area, try another "
                  "--direction, or run `skyinsar search` and pass --track, --burst-id and "
                  "--sub-swath yourself.", u),
        ErrorSpec("SUBMIT-CONFIRM-REQUIRED", EXIT_USAGE,
                  "Confirmation needed but stdin is not interactive",
                  "Nothing was submitted. Add --yes to accept the suggested burst(s), use "
                  "--dry-run to only write the planned pairs, or give --track, --burst-id "
                  "and --sub-swath yourself.", u),
        ErrorSpec("SUBMIT-LOW-COVERAGE", EXIT_USAGE,
                  "Suggested burst covers too little of the area",
                  "Nothing was submitted. Check the table, lower --min-coverage explicitly "
                  "if the partial coverage is acceptable, or choose a burst yourself with "
                  "--track, --burst-id and --sub-swath.", u),
        ErrorSpec("SUBMIT-OVER-BUDGET", EXIT_USAGE,
                  "Estimated credits exceed --max-credits",
                  "Nothing was submitted. Raise --max-credits, or plan fewer pairs with a "
                  "shorter period, fewer --connections or --no-bridge.", u),
        ErrorSpec("INPUT-CONFLICT", EXIT_USAGE, "Conflicting options",
                  "Remove one of the conflicting options named in the message; see "
                  "`skyinsar <command> --help-all`.", u),
        ErrorSpec("INPUT-LONG-TOLERANCE", EXIT_USAGE,
                  "--long-baselines needs --long-tolerance",
                  "Give the accepted deviation in days with --long-tolerance DAYS "
                  "(there is no default), for example `--long-baselines 90,365 "
                  "--long-tolerance 12`.", u),
        ErrorSpec("SUBMIT-NOT-CONNECTED", EXIT_USAGE,
                  "The planned pair network is not connected",
                  "Nothing was written or submitted because --require-connected is set and "
                  "the planned pairs form more than one group of dates. Use fewer or "
                  "different thinning options, a larger --max-bridge-days, or drop "
                  "--require-connected.", u),
        ErrorSpec("INPUT-FEW-ACQUISITIONS", EXIT_USAGE,
                  "Fewer than two acquisitions for this burst",
                  "Widen the period, or check --track, --burst-id and --sub-swath against "
                  "`skyinsar search --bbox ... --start ... --end ...`.", u),
        ErrorSpec("INPUT-NO-PAIRS", EXIT_USAGE,
                  "No pairs within the temporal baseline",
                  "Increase --max-temporal-baseline or widen the period so consecutive "
                  "acquisitions fall within the limit.", u),
        ErrorSpec("MANIFEST-MISSING", EXIT_USAGE, "jobs.json manifest not given or not found",
                  "Pass the manifest path, positional or with -m/--manifest, for example "
                  "`skyinsar status jobs.json`.", u),
        ErrorSpec("MANIFEST-NO-JOBS", EXIT_USAGE, "Manifest lists no active jobs",
                  "The manifest has no active (non-superseded) jobs. Submit first with "
                  "`skyinsar submit ... -m jobs.json`.", u),
        ErrorSpec("RUN-DIR-MISSING", EXIT_USAGE, "Build directory not found",
                  "Pass the output directory of `skyinsar build`: `skyinsar run <build_dir>`.", u),
        ErrorSpec("CFG-MISSING", EXIT_USAGE, "mintpy.cfg not found in the build directory",
                  "Run `skyinsar build RAW_DIR -o OUT --dem glo30` first, or pass the "
                  "directory that contains mintpy.cfg.", u),
        ErrorSpec("RUN-INPUTS-MISSING", EXIT_USAGE, "inputs/ directory not found",
                  "The build directory has no inputs/. Run `skyinsar build` first.", u),
        ErrorSpec("RUN-TROPO-NO-CDS", EXIT_USAGE,
                  "ERA5 tropospheric correction needs Copernicus CDS credentials",
                  "mintpy.cfg uses troposphericDelay.method = pyaps, which downloads ERA5 "
                  "from the Copernicus Climate Data Store. Create ~/.cdsapirc "
                  "(https://cds.climate.copernicus.eu/how-to-api) or set CDSAPI_URL and "
                  "CDSAPI_KEY, or choose another method with `skyinsar build --mintpy-opt "
                  "troposphericDelay.method=opera|gacos|height_correlation|no`.", u),
        ErrorSpec("RUN-TROPO-NO-EARTHDATA", EXIT_USAGE,
                  "OPERA tropospheric correction needs NASA Earthdata credentials",
                  "mintpy.cfg uses troposphericDelay.method = opera (SkyInSAR's default), which "
                  "downloads NASA OPERA L4 TROPO-ZENITH products from ASF. Create a free "
                  "Earthdata account at https://urs.earthdata.nasa.gov, add the line `machine "
                  "urs.earthdata.nasa.gov login USER password PASSWORD` to ~/.netrc "
                  "(chmod 600), or choose another method with `skyinsar build --mintpy-opt "
                  "troposphericDelay.method=pyaps|no`.", u),
        ErrorSpec("RUN-TROPO-OPERA-DEPS", EXIT_USAGE,
                  "OPERA tropospheric correction needs asf_search and fsspec",
                  "mintpy.cfg uses troposphericDelay.method = opera, which needs the Python "
                  "packages asf_search and fsspec. Install them with `pip install asf_search "
                  "fsspec` (or `conda install -c conda-forge asf_search fsspec`), or choose "
                  "another method with `skyinsar build --mintpy-opt "
                  "troposphericDelay.method=pyaps|no`.", u),
        ErrorSpec("INFO-NOT-FOUND", EXIT_USAGE, "Path to inspect does not exist",
                  "Check the path passed to `skyinsar info`.", u),
        ErrorSpec("INFO-UNRECOGNISED", EXIT_USAGE, "Input type could not be detected",
                  "`skyinsar info` accepts a raw openEO GeoTIFF folder, a build output "
                  "folder (inputs/*.h5) or a jobs.json manifest.", u),
        ErrorSpec("WIZARD-NO-TTY", EXIT_USAGE, "The wizard needs an interactive terminal",
                  "Run the wizard in a terminal, or use subcommands such as "
                  "`skyinsar build` and `skyinsar search` in scripts.", u),
        # --- outputs exist (exit 3) ---
        ErrorSpec("OUTPUT-EXISTS", EXIT_EXISTS, "Output files already exist",
                  "Re-run with --overwrite to replace them, or choose another output "
                  "directory: `skyinsar build RAW_DIR -o OUT --dem glo30 --overwrite`.", ex),
        ErrorSpec("MANIFEST-EXISTS", EXIT_EXISTS, "Manifest already exists",
                  "Pass --overwrite to replace it, or continue with `--resume jobs.json` "
                  "or `--retry jobs.json`.", ex),
        # --- cloud, network and authentication (exit 1) ---
        ErrorSpec("MANIFEST-INVALID", EXIT_ERROR, "Manifest is not valid JSON",
                  "The jobs.json file is unreadable or damaged. Restore it from a backup "
                  "or re-create it with `skyinsar submit --dry-run ... --overwrite`.", v),
        ErrorSpec("AUTH-FAILED", EXIT_ERROR, "CDSE authentication failed",
                  "Run again and complete the device-code login shown on stderr; "
                  "check your Copernicus Data Space account. Verify with "
                  "`skyinsar doctor --online`.", rt),
        ErrorSpec("NET-UNREACHABLE", EXIT_ERROR, "Network request failed",
                  "Check the internet connection and proxy settings, then retry. "
                  "For builds with cached data use --offline. Verify with "
                  "`skyinsar doctor --online`.", rt),
        ErrorSpec("NET-RATE-LIMIT", EXIT_ERROR, "Server rate limit (HTTP 429)",
                  "Wait a few minutes and run the same command again. If a submission was "
                  "interrupted, continue it with `skyinsar submit --resume jobs.json`, "
                  "optionally with a larger --start-delay.", rt),
        ErrorSpec("NET-CATALOGUE", EXIT_ERROR, "CDSE catalogue query failed",
                  "The public burst catalogue returned an error. Retry later; the catalogue "
                  "needs no login.", rt),
        ErrorSpec("JOB-FAILED", EXIT_ERROR, "One or more remote jobs failed or were canceled",
                  "Inspect the logs with `skyinsar status jobs.json --logs`, then re-submit "
                  "the failed jobs in smaller batches with `skyinsar submit --retry jobs.json`.",
                  rt),
        ErrorSpec("SUBMIT-JOB-LIMIT", EXIT_ERROR,
                  "The server's limit of jobs at the same time is reached",
                  "Continue later with `skyinsar submit --resume jobs.json`, or add "
                  "--wait-for-slot to wait for free places.", rt),
        ErrorSpec("MANIFEST-BUSY", EXIT_ERROR,
                  "Another `skyinsar submit` is working on this manifest",
                  "Let it finish or stop it, then run the command again.", rt),
        # --- MintPy (exit 1) ---
        ErrorSpec("MINTPY-MISSING", EXIT_ERROR, "MintPy is not installed",
                  'Install it with `pip install "skyinsar[mintpy]"` or '
                  "`conda install -c conda-forge mintpy`.", rt),
        ErrorSpec("MINTPY-FAILED", EXIT_ERROR, "MintPy exited with an error",
                  "Read skyinsar_run.log in the build directory; re-run a single step "
                  "with `skyinsar run <build_dir> --dostep <step>`.", rt),
        # --- build inputs (exit 1) ---
        ErrorSpec("BUILD-SAME-DIR", EXIT_ERROR, "Output directory equals the input directory",
                  "Use a separate directory: `skyinsar build RAW_DIR -o OUT_DIR ...`.", v),
        ErrorSpec("INPUT-DIR-MISSING", EXIT_ERROR, "Input directory does not exist",
                  "Check the raw GeoTIFF directory path (the output of `skyinsar download`).", nf),
        ErrorSpec("INPUT-EMPTY", EXIT_ERROR, "No openEO pair GeoTIFFs in the input directory",
                  "The folder must hold files named like phase_coh_<date1>_<date2>.tif. "
                  "Fetch them with `skyinsar download jobs.json -o RAW_DIR`.", nf),
        ErrorSpec("INPUT-PAIR-ORDER", EXIT_ERROR, "Pair dates are not in increasing order",
                  "A file name has date1 >= date2. Remove or rename the offending file.", v),
        ErrorSpec("INPUT-PAIR-DUPLICATE", EXIT_ERROR, "Duplicate interferogram pair",
                  "Two files carry the same date pair. Keep one of them.", v),
        ErrorSpec("INPUT-BANDS", EXIT_ERROR, "GeoTIFF has too few bands",
                  "Pair files must be 3-band openEO products (phase, unwrapped phase, "
                  "coherence). Re-download the product.", v),
        ErrorSpec("INPUT-NO-TIMES", EXIT_ERROR, "No acquisition times in the file names",
                  "File names must contain timestamps like 20251125T153521. "
                  "Do not rename the downloaded files.", v),
        ErrorSpec("INPUT-MIXED-BURSTS", EXIT_ERROR,
                  "Job-results files disagree on burst, swath or looks",
                  "The folder mixes products of different bursts or processing settings. "
                  "Build each burst from its own directory.", v),
        ErrorSpec("NETWORK-DISCONNECTED", EXIT_ERROR,
                  "Interferograms form separate groups of dates",
                  "Pairs between the groups are missing, so one time series cannot be "
                  "built. Run `skyinsar submit --retry jobs.json`, download again with "
                  "`skyinsar download jobs.json -o RAW_DIR --wait`, then build. To use "
                  "only the largest group now, add `--drop-disconnected`.", v),
        ErrorSpec("INPUT-MIXED-DIRECTIONS", EXIT_ERROR, "Stack mixes orbit directions",
                  "Ascending and descending acquisitions cannot be stacked. Use one track "
                  "per build.", v),
        ErrorSpec("INPUT-BURST-UNKNOWN", EXIT_ERROR, "Burst id or sub-swath unknown",
                  "Pass --burst-id and --sub-swath, or keep the job-results*.json files "
                  "next to the GeoTIFFs.", v),
        ErrorSpec("ACQ-TIME-CONFLICT", EXIT_ERROR, "One date has two different start times",
                  "File names disagree on the acquisition time of a date; remove the "
                  "inconsistent files.", v),
        ErrorSpec("ACQ-NO-MATCH", EXIT_ERROR, "No catalogue record matches an acquisition time",
                  "Check --burst-id, --sub-swath and --polarisation; the files must belong "
                  "to that burst.", lk),
        ErrorSpec("ACQ-METADATA-OFFLINE", EXIT_ERROR, "Acquisition metadata not cached (offline)",
                  "Run once without --offline to fill the catalogue cache, or place "
                  "acquisitions.json next to the GeoTIFFs.", lk),
        ErrorSpec("ACQ-METADATA-MISSING", EXIT_ERROR, "Acquisition metadata incomplete",
                  "A pair date has no catalogue record or azimuth time. Re-run without "
                  "--offline.", v),
        # --- raster grid (exit 1) ---
        ErrorSpec("RASTER-UNSUPPORTED", EXIT_ERROR, "GeoTIFF is not a supported geocoded raster",
                  "Products must be north-up, geocoded GeoTIFFs with a CRS. Re-download "
                  "the product; do not reproject or edit it.", v),
        ErrorSpec("GRID-MISMATCH", EXIT_ERROR, "Rasters do not share a CRS or pixel grid",
                  "All pairs must come from the same burst and processing run. Build "
                  "mixed sets separately.", v),
        ErrorSpec("GRID-NO-OVERLAP", EXIT_ERROR, "Rasters have no common footprint",
                  "The pair files do not overlap. Check that they belong to one burst.", v),
        # --- orbits (exit 1) ---
        ErrorSpec("ORBIT-MISSING", EXIT_ERROR, "No orbit file covers the acquisition",
                  "Precise orbits appear about 20 days after acquisition (restituted "
                  "earlier). Retry later, or supply .EOF files with --orbit-dir.", lk),
        ErrorSpec("ORBIT-OFFLINE", EXIT_ERROR, "Orbit file not cached (offline)",
                  "Run once without --offline, or place the .EOF files in --orbit-dir.", lk),
        ErrorSpec("ORBIT-INVALID", EXIT_ERROR, "Orbit file has too few or unordered state vectors",
                  "Delete the damaged .EOF file from the orbit cache and run again.", v),
        ErrorSpec("ORBIT-RANGE", EXIT_ERROR, "Time lies outside the orbit state vectors",
                  "The orbit file does not span the acquisition. Remove it from the cache "
                  "so a covering file is fetched.", v),
        ErrorSpec("ORBIT-NO-CONVERGE", EXIT_ERROR, "Zero-Doppler solution did not converge",
                  "Check the DEM and the orbit file for the acquisition date.", rt),
        # --- DEM (exit 1) ---
        ErrorSpec("DEM-REQUIRED", EXIT_ERROR, "No DEM source given",
                  "Pass `--dem glo30` (Copernicus GLO-30) or a local DEM path.", v),
        ErrorSpec("DEM-MISSING", EXIT_ERROR, "DEM source or tiles not found",
                  "Check the --dem path; it may be a .tif/.hgt/.dem file, a folder or a .zip.", nf),
        ErrorSpec("DEM-OFFLINE", EXIT_ERROR, "DEM data not cached (offline)",
                  "Run once without --offline to cache GLO-30 tiles, or pass a local DEM.", nf),
        ErrorSpec("DEM-DOWNLOAD", EXIT_ERROR, "Copernicus GLO-30 download failed",
                  "Check the connection and retry, or pass a local DEM with `--dem PATH`.", rt),
        ErrorSpec("DEM-COVERAGE", EXIT_ERROR, "DEM does not cover the stack footprint",
                  "Use a DEM that spans the whole footprint, or `--dem glo30`.", v),
        ErrorSpec("DEM-NAN-FRACTION", EXIT_ERROR, "Too many invalid DEM pixels on the stack grid",
                  "Fill voids or use a DEM that covers the footprint. The limit is set with "
                  "`--max-dem-nan-fraction` (default 0.05).", v),
        ErrorSpec("DEM-CRS", EXIT_ERROR, "DEM has a missing or inconsistent CRS",
                  "All DEM tiles need the same defined CRS. Reproject the tiles first.", v),
        ErrorSpec("DEM-GRID-MISMATCH", EXIT_ERROR, "DEM does not match the stack grid",
                  "Pass the DEM through `skyinsar build --dem`, which resamples it onto "
                  "the stack grid.", v),
        ErrorSpec("DEM-EMPTY", EXIT_ERROR, "DEM has no finite elevation values on the grid",
                  "Check that the DEM covers the area and is not all nodata.", v),
        ErrorSpec("GEOID-UNAVAILABLE", EXIT_ERROR, "Geoid grid for the DEM heights not available",
                  "Allow the PROJ network (run without --offline) so pyproj fetches the grid, "
                  "or install it with `projsync --file us_nga_egm08_25` (EGM2008) / "
                  "`us_nga_egm96_15` (EGM96).", rt),
        # --- errors without a specific code ---
        ErrorSpec("UNEXPECTED", EXIT_ERROR, "Unexpected error",
                  "Run again with --debug for the full traceback.", rt),
        # --- reference point (--ref-lalo) ---
        ErrorSpec("REF-OUTSIDE-GRID", EXIT_USAGE, "Reference point is outside the stack grid",
                  "Give --ref-lalo LAT LON inside the area covered by the interferograms "
                  "(the error message lists the grid bounds).", u),
        ErrorSpec("REF-INVALID-PIXEL", EXIT_ERROR,
                  "Reference pixel is not valid in every interferogram used",
                  "MintPy needs valid phase in all pairs kept in the network. Pick a stable, "
                  "coherent pixel with data in every pair, or leave --ref-lalo out so MintPy "
                  "chooses one automatically.", v),
        # --- geometry (exit 1) ---
        ErrorSpec("GEOM-NONFINITE", EXIT_ERROR, "Non-finite geometry or baseline value",
                  "Check the orbit files and DEM; delete cached orbits and re-run "
                  "with `--overwrite`.", v),
        ErrorSpec("GEOM-REF-DATE", EXIT_ERROR, "Reference date is not in the acquisition table",
                  "Pass --ref-date as YYYYMMDD of an acquisition in the stack.", v),
    ]


REGISTRY: dict[str, ErrorSpec] = {s.code: s for s in _specs()}


def spec_for(code: str) -> ErrorSpec | None:
    """Return the catalogue entry of ``code`` or None for an unknown code."""
    return REGISTRY.get(code)


class SkyInsarError(Exception):
    """Base class for user-facing errors. Carries ``code``, ``hint`` and ``exit_code``."""

    default_code = "USAGE-INVALID"

    def __init__(
        self, message: str = "", *, code: str | None = None, hint: str | None = None
    ) -> None:
        super().__init__(message)
        self.message = str(message)
        self.code = code or self.default_code
        spec = REGISTRY.get(self.code)
        self.hint = hint if hint is not None else (spec.hint if spec else "")

    @property
    def exit_code(self) -> int:
        spec = REGISTRY.get(self.code)
        return spec.exit_code if spec else EXIT_ERROR

    def as_payload(self) -> dict[str, Any]:
        """The ``error`` object of the ``--json`` failure payload."""
        return {
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "exit_code": self.exit_code,
        }


class UsageError(SkyInsarError, ValueError):
    """Invalid or missing input (the CLI reports these with exit code 2)."""

    default_code = "USAGE-INVALID"


class MintPyNotInstalledError(SkyInsarError, ImportError):
    """MintPy cannot be imported by the current interpreter."""

    default_code = "MINTPY-MISSING"


class MintPyError(SkyInsarError, RuntimeError):
    """MintPy exited with a non-zero status. ``returncode`` and ``log_file`` are attached."""

    default_code = "MINTPY-FAILED"

    def __init__(
        self,
        message: str,
        *,
        returncode: int,
        log_file: Path | None = None,
        code: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message, code=code, hint=hint)
        self.returncode = returncode
        self.log_file = log_file


class _CodedValueError(SkyInsarError, ValueError):
    pass


class _CodedLookupError(SkyInsarError, LookupError):
    pass


class _CodedFileNotFoundError(SkyInsarError, FileNotFoundError):
    pass


class _CodedFileExistsError(SkyInsarError, FileExistsError):
    pass


class _CodedRuntimeError(SkyInsarError, RuntimeError):
    pass


_KIND_CLASSES: dict[str, type[SkyInsarError]] = {
    "usage": UsageError,
    "value": _CodedValueError,
    "lookup": _CodedLookupError,
    "notfound": _CodedFileNotFoundError,
    "exists": _CodedFileExistsError,
    "runtime": _CodedRuntimeError,
}


def coded(
    code: str, message: str, *, hint: str | None = None, kind: str | None = None
) -> SkyInsarError:
    """Build a catalogued error. ``raise coded("DEM-COVERAGE", "...")``.

    The exception derives from the standard class that the failure used before it was
    catalogued, so callers catching ``ValueError`` or ``FileNotFoundError`` still work.
    ``kind`` overrides the catalogue's default base class for one raise site.
    """
    spec = REGISTRY[code]
    return _KIND_CLASSES[kind or spec.kind](message, code=code, hint=hint)


def error_payload(exc: SkyInsarError) -> dict[str, Any]:
    """The full ``--json`` failure document for ``exc``."""
    return {"ok": False, "error": exc.as_payload()}


def _http_status(exc: BaseException) -> int | None:
    if isinstance(exc, urllib.error.HTTPError):
        return int(exc.code)
    for attr in ("http_status_code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    resp = getattr(exc, "response", None)
    sc = getattr(resp, "status_code", None)
    return sc if isinstance(sc, int) else None


JOB_LIMIT_CODE = "ConcurrentJobLimit"
"""openEO error code with which the backend refuses to start one job too many."""

_JOB_LIMIT_NUMBER = re.compile(r"\blimit\s*(?:of\b|:|=)?\s*\(?\s*(\d+)", re.IGNORECASE)


def is_job_limit(exc: BaseException) -> bool:
    """True for the refusal to start a job because too many are running or queued."""
    if getattr(exc, "code", None) == JOB_LIMIT_CODE:
        return True
    return _http_status(exc) in (400, 429) and JOB_LIMIT_CODE in str(exc)


def job_limit_value(exc: BaseException) -> int | None:
    """The limit named in a job-limit refusal, or None if it names none."""
    match = _JOB_LIMIT_NUMBER.search(str(getattr(exc, "message", None) or exc))
    value = int(match.group(1)) if match else 0
    return value if value > 0 else None


def classify_network_error(exc: BaseException, *, what: str = "request") -> SkyInsarError | None:
    """Map a transport or HTTP failure to a catalogued error, or None if it is not one.

    A job-limit refusal (:func:`is_job_limit`) -> ``SUBMIT-JOB-LIMIT``;
    HTTP 429 -> ``NET-RATE-LIMIT``; HTTP 401/403 -> ``AUTH-FAILED``; other HTTP errors,
    ``URLError``, timeouts and connection errors -> ``NET-UNREACHABLE``.
    """
    status = _http_status(exc)
    if is_job_limit(exc):
        return coded(
            "SUBMIT-JOB-LIMIT",
            f"{what} stopped at the server's limit of jobs at the same time: {exc}",
        )
    if status == 429:
        return coded("NET-RATE-LIMIT", f"{what} was rate limited by the server (HTTP 429): {exc}")
    if status in (401, 403):
        return coded("AUTH-FAILED", f"{what} was refused (HTTP {status}): {exc}")
    if status is not None:
        return coded("NET-UNREACHABLE", f"{what} failed (HTTP {status}): {exc}")
    if isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError)):
        return coded("NET-UNREACHABLE", f"{what} failed: {exc}")
    try:
        import requests

        if isinstance(exc, requests.exceptions.RequestException):
            return coded("NET-UNREACHABLE", f"{what} failed: {exc}")
    except ImportError:  # pragma: no cover - requests ships with openeo
        pass
    return None


# ---------------------------------------------------------------------------
# docs/errors.md generation
# ---------------------------------------------------------------------------

_MD_HEADER = """\
# Error reference

Every user-facing failure of the `skyinsar` command line and of the Python API carries a
stable code, an exit code and a hint. The command line prints

```
Error [CODE]: message
Hint: what to do next
```

to stderr. With `--json` it also writes a failure document to stdout (command-line usage
errors, such as an unknown option or a malformed value, stay plain text on stderr):

```json
{"ok": false, "error": {"code": "CODE", "message": "...", "hint": "...", "exit_code": 1}}
```

In Python, the same values are available as `exc.code`, `exc.hint` and `exc.exit_code` on
`skyinsar.SkyInsarError` and its subclasses.

This file is generated from `skyinsar.errors.REGISTRY`; do not edit it by hand.
Regenerate it with:

    python -W ignore::RuntimeWarning -m skyinsar.errors --markdown > docs/errors.md

"""


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def markdown_table() -> str:
    """Return the complete text of ``docs/errors.md``."""
    lines = [
        "| Code | Exit | Meaning | What to do |",
        "| --- | --- | --- | --- |",
    ]
    for spec in REGISTRY.values():
        lines.append(
            f"| `{spec.code}` | {spec.exit_code} | {_cell(spec.title)} | {_cell(spec.hint)} |"
        )
    return _MD_HEADER + "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m skyinsar.errors", description=__doc__)
    parser.add_argument("--markdown", action="store_true", help="Print docs/errors.md.")
    parser.add_argument("--list", action="store_true", help="List the codes.")
    args = parser.parse_args(argv)
    if args.markdown:
        sys.stdout.write(markdown_table())
    elif args.list:
        for spec in REGISTRY.values():
            print(f"{spec.code}\t{spec.exit_code}\t{spec.title}")
    else:
        parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
