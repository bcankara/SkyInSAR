# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Command-line interface for SkyInSAR.

Subcommands (9):
  Cloud (CDSE openEO):
    - search   : list Sentinel-1 bursts covering an AOI and period (with Cov% & --geojson)
    - submit   : generate SBAS pairs and submit openEO jobs (supports --resume / --retry)
    - status   : status of the jobs in jobs.json, records credits (--logs, --wait, --json)
    - download : idempotently download finished job results into a local directory
  Local (MintPy):
    - build    : raw 3-band openEO GeoTIFFs -> inputs/ifgramStack.h5, geometryGeo.h5, mintpy.cfg
    - run      : run MintPy smallbaselineApp on a build directory (log in skyinsar_run.log)
    - info     : auto-detect and summarise a raw folder, build output dir, or jobs.json
  Diagnostics:
    - doctor   : read-only environment check (Python, packages, MintPy, cache, disk, CDSE login)
  Interactive:
    - wizard   : guided terminal workflow (questionary + rich, lazy-loaded; TTY required)

Every command accepts --json and then prints one JSON object with "ok": true/false. Failures
carry a stable error code, a hint and the exit code (see docs/errors.md).

Exit codes:
  0   success
  1   operational / data error (build check failed, remote job error/canceled, MintPy failed)
  2   CLI usage / input error or non-TTY wizard
  3   outputs already exist (--overwrite required)
  4   no errors, but remote jobs are still pending/running
  130 interrupted (Ctrl-C)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shlex
import sys
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from skyinsar.constants import (
    EXIT_ERROR,
    EXIT_INTERRUPT,
    EXIT_OK,
    EXIT_USAGE,
)
from skyinsar.errors import SkyInsarError, coded, error_payload
from skyinsar.network import DEFAULT_MAX_BRIDGE_DAYS
from skyinsar.selection import DEFAULT_COVERAGE_TIE, DEFAULT_MIN_COVERAGE


class _ThirdPartyCapFilter(logging.Filter):
    """Ensure third-party loggers never emit below WARNING even with -v or --debug."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "skyinsar" or record.name.startswith("skyinsar."):
            return True
        return record.levelno >= logging.WARNING


def _configure_logging(*, quiet: bool, verbose: bool, debug: bool) -> None:
    """Configure stderr logging: third-party capped at WARNING; -v -> INFO; --debug -> DEBUG."""
    root = logging.getLogger()
    pkg_logger = logging.getLogger("skyinsar")

    if quiet and not debug:
        root_level = logging.ERROR
        pkg_level = logging.ERROR
    elif debug:
        root_level = logging.WARNING
        pkg_level = logging.DEBUG
    elif verbose:
        root_level = logging.WARNING
        pkg_level = logging.INFO
    else:
        root_level = logging.WARNING
        pkg_level = logging.NOTSET

    root.setLevel(root_level)
    pkg_logger.setLevel(pkg_level)

    # Replace only our own CLI handler so pytest's caplog handler is never disturbed.
    for existing in list(root.handlers):
        if getattr(existing, "_skyinsar_cli_handler", False):
            root.removeHandler(existing)

    handler = logging.StreamHandler(sys.stderr)
    handler._skyinsar_cli_handler = True  # type: ignore[attr-defined]
    handler.setLevel(logging.DEBUG)
    handler.addFilter(_ThirdPartyCapFilter())
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%H:%M:%S",
        )
    )
    root.addHandler(handler)


def _use_no_color(flag: bool) -> bool:
    """Return True when ANSI colour output should be suppressed."""
    return bool(flag) or bool(os.environ.get("NO_COLOR", ""))


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected an integer, got {text!r}") from exc
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {text!r}")
    return value


def _nonneg_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected an integer, got {text!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {text!r}")
    return value


def _int_csv(low: int, high: int | None = None):
    """argparse type: comma-separated whole numbers within ``low`` .. ``high``."""

    def parse(text: str) -> list[int]:
        try:
            values = [int(x) for x in text.replace(" ", "").split(",") if x != ""]
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"expected comma-separated whole numbers, got {text!r}"
            ) from exc
        if not values:
            raise argparse.ArgumentTypeError("expected at least one number")
        bad = [v for v in values if v < low or (high is not None and v > high)]
        if bad:
            span = f"{low}..{high}" if high is not None else f">= {low}"
            raise argparse.ArgumentTypeError(f"values must be {span}, got {bad[0]}")
        return values

    return parse


def _positive_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a number, got {text!r}") from exc
    if not value > 0 or value == float("inf"):
        raise argparse.ArgumentTypeError(f"must be a positive number, got {text!r}")
    return value


def _percent(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number: {text!r}") from None
    if not 0.0 <= value <= 100.0:
        raise argparse.ArgumentTypeError("must be between 0 and 100")
    return value


def _non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected an integer, got {text!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {text!r}")
    return value


def _non_negative_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a number, got {text!r}") from exc
    if value < 0.0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {text!r}")
    return value


def _common_flags() -> argparse.ArgumentParser:
    """Parent parser so global flags work both before and after subcommands."""
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Suppress non-error status messages on stderr.",
    )
    parent.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Enable INFO logging for skyinsar and step timings on stderr.",
    )
    parent.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Enable DEBUG logging for skyinsar and full tracebacks on errors.",
    )
    parent.add_argument(
        "--no-color",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Disable ANSI color output (also honours NO_COLOR).",
    )
    return parent


def _add_period_args(parser: argparse.ArgumentParser, *, required: bool = True) -> None:
    parser.add_argument("--start", required=required, help="Start date YYYY-MM-DD.")
    parser.add_argument("--end", required=required, help="End date YYYY-MM-DD.")
    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        default=None,
        metavar=("WEST", "SOUTH", "EAST", "NORTH"),
        help="Area as a bounding box in degrees (give one of --bbox, --point, --aoi).",
    )
    parser.add_argument(
        "--point",
        nargs=2,
        type=float,
        default=None,
        metavar=("LON", "LAT"),
        help="Area as a single point.",
    )
    parser.add_argument(
        "--aoi",
        default=None,
        metavar="FILE.geojson",
        help="Area from a GeoJSON file.",
    )
    parser.add_argument(
        "--polarisation",
        default="VV",
        help="Polarisation channel (default: VV).",
    )


def _add_ranking_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--coverage-tie",
        type=_non_negative_float,
        default=DEFAULT_COVERAGE_TIE,
        metavar="POINTS",
        help="Coverages within this many percentage points of the best count as tied "
        f"when ranking bursts (default: {DEFAULT_COVERAGE_TIE:g}, adjustable).",
    )
    parser.add_argument(
        "--min-coverage",
        type=_percent,
        default=DEFAULT_MIN_COVERAGE,
        metavar="PERCENT",
        help="Suggested bursts covering less than this are flagged, and --yes refuses "
        f"them (default: {DEFAULT_MIN_COVERAGE:g}, adjustable).",
    )


def _get_version() -> str:
    try:
        from skyinsar import __version__

        return __version__
    except ImportError:
        return "unknown"


COMMAND_LIST = """Cloud (CDSE openEO)
  search    List bursts for an area and period (no login)
  submit    Suggest a burst and submit the jobs
  status    Show job status and credits
  download  Download finished jobs
Local (MintPy)
  build     Build MintPy inputs from downloaded GeoTIFFs
  run       Run MintPy on a build folder
  info      Summarise a folder or jobs.json
Other
  doctor    Check the environment
  wizard    Guided mode (interactive terminal)"""

QUICK_START = """Quick start
  skyinsar search --bbox W S E N --start 2026-01-01 --end 2026-03-31
  skyinsar submit --bbox W S E N --start 2026-01-01 --end 2026-03-31 -m jobs.json
  skyinsar download jobs.json -o raw --wait && skyinsar build raw -o out --dem glo30"""

# Options shown by -h/--help; everything else is shown by --help-all only.
_ESSENTIAL: dict[str, set[str]] = {
    "_top": {"quiet", "verbose", "version"},
    "search": {"bbox", "point", "aoi", "start", "end", "as_json"},
    "submit": {
        "bbox", "point", "aoi", "start", "end", "direction", "manifest", "dry_run", "yes",
        "resume", "retry", "max_credits", "track", "burst_id", "sub_swath",
    },
    "status": {"manifest_pos", "wait"},
    "download": {"manifest_pos", "output_dir", "wait"},
    "build": {"input_dir", "out_dir", "dem", "ref_lalo"},
    "run": {"build_dir", "start", "end"},
    "info": {"path"},
    "doctor": set(),
    "wizard": set(),
}

_SEARCH_DESCRIPTION = """List Sentinel-1 bursts for an area and period (public catalogue, no login).

Ranking of the suggested burst (*), per direction: highest AOI coverage first
(coverages within --coverage-tie points of the best count as tied), then the
largest edge margin (km from the AOI boundary to the burst boundary, column
"Margin km"; margins within 1 km count as tied), then the shortest maximum gap
between dates, then the most dates. EW-mode bursts and
bursts with a single date are never suggested."""


def _trim_help(parser: argparse.ArgumentParser, name: str, show_all: bool) -> None:
    """Hide the options that are not essential for ``name`` unless ``show_all``."""
    parser.add_argument("--help-all", action="help", help=argparse.SUPPRESS)
    if show_all:
        parser.epilog = None
        return
    keep = _ESSENTIAL[name]
    for action in parser._actions:
        if action.dest in ("help", "help_all", "command") or action.dest in keep:
            continue
        action.help = argparse.SUPPRESS
    cmd = "skyinsar" if name == "_top" else f"skyinsar {name}"
    parser.epilog = f"More options: {cmd} --help-all"


def build_parser(show_all: bool = False) -> argparse.ArgumentParser:
    """Construct the argument parser with all 9 subcommands.

    ``show_all`` lists every option in the help screens (``--help-all``); the options
    themselves are always accepted.
    """
    from skyinsar.openeo_client import (
        DEFAULT_AUTH_TIMEOUT,
        DEFAULT_MAX_PAIRS_PER_JOB,
        DEFAULT_START_DELAY,
        OFFICIAL_PROCESS_ID,
        OFFICIAL_PROCESS_NAMESPACE,
    )

    parser = argparse.ArgumentParser(
        prog="skyinsar",
        usage="skyinsar [-h] [-q] [-v] COMMAND [options]",
        description=(
            "Sentinel-1 InSAR time series from CDSE openEO."
            f"\n\n{COMMAND_LIST}\n\n{QUICK_START}"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_get_version()}")
    parser.add_argument("-q", "--quiet", action="store_true", help="Errors only.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show progress details.")
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable DEBUG logging for skyinsar and tracebacks on errors.",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI color output (also honours NO_COLOR).",
    )

    subparsers = parser.add_subparsers(
        dest="command", metavar="COMMAND", help=argparse.SUPPRESS
    )

    # --- search ---
    p_search = subparsers.add_parser(
        "search",
        prog="skyinsar search",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_common_flags()],
        help="List bursts for an area and period.",
        description=_SEARCH_DESCRIPTION,
    )
    _add_period_args(p_search, required=True)
    _add_ranking_args(p_search)
    p_search.add_argument(
        "--geojson",
        default=None,
        metavar="PATH",
        help="Export AOI and unique burst footprints to a GeoJSON FeatureCollection.",
    )
    p_search.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print structured results as JSON to stdout.",
    )

    # --- submit ---
    p_submit = subparsers.add_parser(
        "submit",
        prog="skyinsar submit",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_common_flags()],
        help="Suggest a burst and submit the jobs.",
        description=(
            "Suggest the best burst for an area and period, ask for confirmation and submit "
            "the CDSE openEO jobs.\nUse --resume or --retry to continue an existing jobs.json."
        ),
    )
    mode = p_submit.add_mutually_exclusive_group()
    mode.add_argument(
        "--resume",
        nargs="?",
        const=True,
        default=None,
        metavar="JOBS_JSON",
        help="Continue an unfinished jobs.json.",
    )
    mode.add_argument(
        "--retry",
        nargs="?",
        const=True,
        default=None,
        metavar="JOBS_JSON",
        help="Re-submit the failed jobs in jobs.json.",
    )
    _add_period_args(p_submit, required=False)
    _add_ranking_args(p_submit)
    p_submit.add_argument(
        "--track",
        type=int,
        default=None,
        help="Relative orbit number. Leave out --track, --burst-id and --sub-swath to get "
        "a suggested burst that you confirm.",
    )
    p_submit.add_argument("--burst-id", type=int, default=None, help="ESA burst ID.")
    p_submit.add_argument(
        "--direction",
        choices=("ascending", "descending", "both"),
        default=None,
        help="Orbit direction to suggest a burst for (default: both).",
    )
    p_submit.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Accept the suggestion without asking.",
    )
    p_submit.add_argument(
        "--credit-reference",
        default=None,
        metavar="JOBS_JSON",
        help="Earlier jobs.json with recorded costs; used to estimate credits per pair.",
    )
    p_submit.add_argument(
        "--sub-swath",
        default=None,
        choices=("IW1", "IW2", "IW3"),
        help="Sentinel-1 IW sub-swath.",
    )
    p_submit.add_argument(
        "--max-temporal-baseline",
        type=_positive_int,
        default=24,
        help="Maximum temporal baseline in days (default: 24).",
    )
    p_submit.add_argument(
        "--connections",
        type=_positive_int,
        default=2,
        help="Number of subsequent acquisitions to pair per date (default: 2).",
    )
    p_submit.add_argument(
        "--no-bridge",
        dest="bridge",
        action="store_false",
        help="Do not add bridge pairs across gaps or for dates with a single pair.",
    )
    p_submit.add_argument(
        "--max-bridge-days",
        type=_positive_int,
        default=DEFAULT_MAX_BRIDGE_DAYS,
        help=f"Longest temporal baseline of a bridge pair in days (default: "
        f"{DEFAULT_MAX_BRIDGE_DAYS}, four 12-day repeat cycles).",
    )
    p_submit.add_argument(
        "--months",
        type=_int_csv(1, 12),
        default=None,
        metavar="M,M,...",
        help="Use only acquisitions in these calendar months, e.g. 4,5,6,7,8,9 (default: all).",
    )
    p_submit.add_argument(
        "--min-interval",
        type=_positive_int,
        default=None,
        metavar="DAYS",
        help="Thin the dates: keep the earliest, then each next date at least DAYS later "
        "(default: keep all). Pairs stay limited by --max-temporal-baseline, which usually "
        "must be raised to about DAYS x --connections. Not with --date-step.",
    )
    p_submit.add_argument(
        "--date-step",
        type=_positive_int,
        default=None,
        metavar="N",
        help="Thin the dates: keep every Nth date, after --months (default: keep all). "
        "Not with --min-interval. Raise --max-temporal-baseline to match the thinned spacing.",
    )
    p_submit.add_argument(
        "--long-baselines",
        type=_int_csv(1),
        default=None,
        metavar="DAYS,DAYS",
        help="Also pair each date with the nearest later date about DAYS days away "
        "(for example 90,365); needs --long-tolerance.",
    )
    p_submit.add_argument(
        "--long-tolerance",
        type=_nonneg_int,
        default=None,
        metavar="DAYS",
        help="Accepted deviation in days from each --long-baselines value (no default).",
    )
    p_submit.add_argument(
        "--require-connected",
        action="store_true",
        help="Stop before writing a manifest if the planned pairs form more than one group "
        "of dates.",
    )
    p_submit.add_argument(
        "--credits-per-pair",
        type=_positive_float,
        default=None,
        metavar="N",
        help="Credits per pair for the cost estimate (default: taken from a jobs*.json "
        "with recorded costs in the working directory).",
    )
    p_submit.add_argument(
        "--max-credits",
        type=_positive_float,
        default=None,
        metavar="N",
        help="Stop before submitting when the estimated credits exceed N.",
    )
    p_submit.add_argument(
        "--max-pairs-per-job",
        type=_positive_int,
        default=None,
        help=f"Maximum pairs per openEO batch job (default: {DEFAULT_MAX_PAIRS_PER_JOB}).",
    )
    p_submit.add_argument(
        "--rlooks", type=_positive_int, default=None, help="Range looks (default: 4)."
    )
    p_submit.add_argument(
        "--alooks", type=_positive_int, default=None, help="Azimuth looks (default: 1)."
    )
    p_submit.add_argument(
        "--coh-window-rg",
        type=_positive_int,
        default=None,
        help="Coherence estimation window in range (default: 10).",
    )
    p_submit.add_argument(
        "--coh-window-az",
        type=_positive_int,
        default=None,
        help="Coherence estimation window in azimuth (default: 2).",
    )
    p_submit.add_argument(
        "--udp-param",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Set any parameter of the openEO process (repeatable). The value is parsed as "
        "JSON when possible (8, [1,2], {\"west\":..}), else used as text. It replaces "
        "SkyInSAR's default; the names and types are checked against the process. "
        "InSAR_pairs, burst_id, sub_swath and polarization are set by SkyInSAR and "
        "cannot be given here.",
    )
    p_submit.add_argument(
        "--udp-crop-aoi",
        action="store_true",
        help="Pass the area's bounding box (EPSG:4326) as the process parameter "
        "spatial_extent; the outputs may then be cropped to it. Off by default. Whether "
        "this changes the credits is unverified.",
    )
    p_submit.add_argument(
        "--job-option",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="openEO batch-job option sent with create_job (repeatable; value parsed as "
        "JSON when possible), for example executor-memory=4G. The backend defines the names.",
    )
    p_submit.add_argument(
        "--start-delay",
        type=_non_negative_float,
        default=DEFAULT_START_DELAY,
        help=f"Delay in seconds between job starts (default: {DEFAULT_START_DELAY}).",
    )
    p_submit.add_argument(
        "--auth-timeout",
        type=_non_negative_float,
        default=DEFAULT_AUTH_TIMEOUT,
        help=f"OIDC device-code timeout in seconds (default: {DEFAULT_AUTH_TIMEOUT}).",
    )
    p_submit.add_argument(
        "--process-id",
        default=OFFICIAL_PROCESS_ID,
        help=f"openEO UDP process ID (default: {OFFICIAL_PROCESS_ID}).",
    )
    p_submit.add_argument(
        "--process-namespace",
        default=OFFICIAL_PROCESS_NAMESPACE,
        help="openEO UDP process namespace URL.",
    )
    p_submit.add_argument(
        "-m",
        "--manifest",
        default=None,
        help="Manifest file to write, for example jobs.json.",
    )
    p_submit.add_argument(
        "--dry-run",
        action="store_true",
        help="Write the manifest only; nothing is submitted.",
    )
    p_submit.add_argument(
        "--no-start",
        action="store_true",
        help="Create jobs on the backend without starting them (started: false).",
    )
    p_submit.add_argument(
        "--wait-for-slot",
        action="store_true",
        help=(
            "When the server's limit of jobs at the same time is reached, wait for a free "
            "place and send the remaining jobs (default: stop; continue with --resume)."
        ),
    )
    p_submit.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace an existing manifest file on fresh submission.",
    )
    p_submit.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print structured summary as JSON to stdout.",
    )

    # --- status ---
    p_status = subparsers.add_parser(
        "status",
        prog="skyinsar status",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_common_flags()],
        help="Show job status and credits.",
        description="Show the status of the jobs in jobs.json; reported credits are recorded "
        "there, jobs on the server are not changed. Exit 4 while jobs are pending, 1 if a "
        "job failed.",
    )
    p_status.add_argument("manifest_pos", nargs="?", default=None, help="Path to jobs.json.")
    p_status.add_argument("-m", "--manifest", default=None, help="Path to jobs.json.")
    p_status.add_argument(
        "--logs",
        action="store_true",
        help="Fetch and display remote execution logs for active jobs.",
    )
    p_status.add_argument(
        "--wait",
        action="store_true",
        help="Poll until all active jobs finish, fail, or timeout.",
    )
    p_status.add_argument(
        "--poll-seconds",
        type=_non_negative_float,
        default=60.0,
        help="Polling interval in seconds with --wait (default: 60).",
    )
    p_status.add_argument(
        "--timeout",
        type=_non_negative_float,
        default=None,
        help="Maximum time in seconds to wait with --wait.",
    )
    p_status.add_argument(
        "--auth-timeout",
        type=_non_negative_float,
        default=DEFAULT_AUTH_TIMEOUT,
        help=f"OIDC device-code timeout in seconds (default: {DEFAULT_AUTH_TIMEOUT}).",
    )
    p_status.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print structured status report as JSON to stdout.",
    )

    # --- download ---
    p_dl = subparsers.add_parser(
        "download",
        prog="skyinsar download",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_common_flags()],
        help="Download finished jobs.",
        description="Download the results of finished jobs in jobs.json. Existing files are "
        "skipped, so it is safe to run again.",
    )
    p_dl.add_argument("manifest_pos", nargs="?", default=None, help="Path to jobs.json.")
    p_dl.add_argument("-m", "--manifest", default=None, help="Path to jobs.json.")
    p_dl.add_argument(
        "-o",
        "--out",
        "--output-dir",
        required=True,
        dest="output_dir",
        help="Destination directory for downloaded GeoTIFFs and job-results_*.json.",
    )
    p_dl.add_argument(
        "--wait",
        action="store_true",
        help="Poll until active jobs finish or fail before downloading.",
    )
    p_dl.add_argument(
        "--poll-seconds",
        type=_non_negative_float,
        default=60.0,
        help="Polling interval in seconds with --wait (default: 60).",
    )
    p_dl.add_argument(
        "--timeout",
        type=_non_negative_float,
        default=None,
        help="Maximum time in seconds to wait with --wait.",
    )
    p_dl.add_argument(
        "--max-retries",
        type=_non_negative_int,
        default=1,
        metavar="N",
        help="Automatic re-submissions of a job that fails on the server, per job, "
        "with --wait (default: 1; 0 turns it off).",
    )
    p_dl.add_argument(
        "--no-retry",
        action="store_true",
        help="Do not re-submit failed jobs automatically (same as --max-retries 0).",
    )
    p_dl.add_argument(
        "--auth-timeout",
        type=_non_negative_float,
        default=DEFAULT_AUTH_TIMEOUT,
        help=f"OIDC device-code timeout in seconds (default: {DEFAULT_AUTH_TIMEOUT}).",
    )
    p_dl.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print structured download summary as JSON to stdout.",
    )

    # --- build ---
    p_build = subparsers.add_parser(
        "build",
        prog="skyinsar build",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_common_flags()],
        help="Build MintPy inputs from downloaded GeoTIFFs.",
        description="Build the MintPy inputs (ifgramStack.h5, geometryGeo.h5, mintpy.cfg) from "
        "the raw GeoTIFFs of 'skyinsar download'.",
    )
    p_build.add_argument(
        "input_dir",
        help="Directory containing raw 3-band openEO GeoTIFFs.",
    )
    p_build.add_argument(
        "-o",
        "--out",
        required=True,
        dest="out_dir",
        help="Output MintPy working directory.",
    )
    p_build.add_argument(
        "--dem",
        required=True,
        help="DEM source: local DEM file/directory/zip or 'glo30' (Copernicus GLO-30).",
    )
    p_build.add_argument(
        "--dem-datum",
        default=None,
        help="Override DEM_VERTICAL_DATUM attribute (e.g. EGM2008, EGM96, ellipsoid).",
    )
    p_build.add_argument(
        "--orbit-dir",
        default=None,
        help="Cache directory for Sentinel-1 orbit files (default: XDG cache).",
    )
    p_build.add_argument(
        "--cache-dir",
        default=None,
        help="Root XDG cache directory override for orbits, DEMs, and catalogue.",
    )
    p_build.add_argument("--burst-id", type=int, default=None, help="Explicit ESA burst ID.")
    p_build.add_argument(
        "--sub-swath",
        default=None,
        choices=("IW1", "IW2", "IW3"),
        help="Explicit sub-swath override.",
    )
    p_build.add_argument("--polarisation", default=None, help="Explicit polarisation override.")
    p_build.add_argument(
        "--ref-date",
        default=None,
        help="Reference date YYYYMMDD for geometry/baselines (default: earliest date).",
    )
    p_build.add_argument(
        "--manifest",
        default=None,
        help="jobs.json used to check for missing pairs (default: jobs.json next to the "
        "input directory or in its parent).",
    )
    p_build.add_argument(
        "--drop-disconnected",
        action="store_true",
        help="If the interferograms form separate groups of dates, keep only the largest "
        "group instead of stopping.",
    )
    p_build.add_argument(
        "--no-quality",
        dest="quality",
        action="store_false",
        help="Skip the quality report (quality.json, quality.csv).",
    )
    p_build.add_argument(
        "--drop-min-coherence",
        type=float,
        default=None,
        metavar="X",
        help="Set dropIfgram=False for pairs with mean coherence below X (off by default; "
        "never disconnects the network).",
    )
    p_build.add_argument(
        "--drop-max-closure-frac",
        type=float,
        default=None,
        metavar="Y",
        help="Set dropIfgram=False for pairs whose closure fraction (the minimum over their "
        "triplets of the share of pixels off the modal integer closure) is above Y "
        "(off by default; never disconnects the network).",
    )
    p_build.add_argument(
        "--loop-rms-threshold",
        type=float,
        default=None,
        metavar="RAD",
        help="Loop-closure RMS (rad) from which a triplet is bad in the quality report "
        "(default 1.5; Morishita et al. 2020). Changes the suggestions, not the data.",
    )
    p_build.add_argument(
        "--loop-coh-min",
        type=float,
        default=None,
        metavar="C",
        help="Coherence a pixel needs in all three interferograms to enter the loop RMS "
        "(0 to 1, default 0.5; Morishita et al. 2020).",
    )
    p_build.add_argument(
        "--max-dem-nan-fraction",
        type=float,
        default=None,
        metavar="F",
        help="Stop if more than this share of the pixels with valid phase has no DEM height "
        "(0 to 1, default 0.05).",
    )
    p_build.add_argument(
        "--ref-lalo",
        nargs=2,
        type=float,
        default=None,
        metavar=("LAT", "LON"),
        help="Reference point for MintPy (mintpy.reference.lalo), latitude then longitude in "
        "degrees. Must be on the stack grid and on a pixel with valid phase in all "
        "interferograms used (MintPy's own rule). Default: auto (MintPy picks a "
        "high-coherence pixel).",
    )
    p_build.add_argument(
        "--min-unw-ratio",
        type=float,
        default=0.0,
        metavar="R",
        help="Valid-interferogram count rule (Morishita et al. 2020), off by default (0): "
        "keep a pixel only if its number of interferograms with valid unwrapped phase is "
        "greater than int(R x number of acquisition dates); other pixels are set to no-data in all "
        "interferograms. Morishita et al. 2020 use R = 1.0 for the inversion and 1.5 "
        "for the mask (C-band). No universal threshold exists. The build stops if every "
        "pixel would be removed (keep R below kept pairs / dates).",
    )
    p_build.add_argument(
        "--mintpy-opt",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Set any MintPy option in mintpy.cfg (repeatable; the 'mintpy.' prefix is "
        "optional), e.g. --mintpy-opt networkInversion.minTempCoh=0.8. The value replaces "
        "SkyInSAR's line for the same key (network.excludeDate12 is merged with the pairs "
        "dropped by screening). Keys are checked against the installed MintPy.",
    )
    p_build.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing HDF5 outputs and mintpy.cfg.",
    )
    p_build.add_argument(
        "--offline",
        action="store_true",
        help="Forbid all network calls; fail if required cache entries are missing.",
    )
    p_build.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print structured build summary as JSON to stdout.",
    )

    # --- run ---
    p_run = subparsers.add_parser(
        "run",
        prog="skyinsar run",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_common_flags()],
        help="Run MintPy on a build folder.",
        description="Run MintPy smallbaselineApp in a folder made by 'skyinsar build'. "
        "The output is also written to <build_dir>/skyinsar_run.log.",
    )
    p_run.add_argument(
        "build_dir",
        help="Directory produced by 'skyinsar build' (contains mintpy.cfg and inputs/).",
    )
    p_run.add_argument(
        "--start",
        default=None,
        metavar="STEP",
        help="First MintPy step to run (MintPy --start), e.g. load_data.",
    )
    p_run.add_argument(
        "--end",
        default=None,
        metavar="STEP",
        help="Last MintPy step to run (MintPy --end), e.g. velocity.",
    )
    p_run.add_argument(
        "--dostep",
        default=None,
        metavar="STEP",
        help="Run a single MintPy step (MintPy --dostep); not combinable with --start/--end.",
    )
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the MintPy command and exit without running it.",
    )
    p_run.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print structured run summary as JSON to stdout (MintPy output goes to stderr).",
    )

    # --- info ---
    p_info = subparsers.add_parser(
        "info",
        prog="skyinsar info",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_common_flags()],
        help="Summarise a folder or jobs.json.",
        description="Summarise a raw GeoTIFF folder, a build folder or a jobs.json file.",
    )
    p_info.add_argument(
        "path",
        help="Path to a raw openEO folder, MintPy build output folder, or jobs.json.",
    )
    p_info.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print structured info summary as JSON to stdout.",
    )

    # --- doctor ---
    p_doc = subparsers.add_parser(
        "doctor",
        prog="skyinsar doctor",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_common_flags()],
        help="Check the environment.",
        description="Check Python, packages, MintPy, cache and disk (read-only, offline). "
        "Exit 0 when nothing failed.",
    )
    p_doc.add_argument(
        "--path",
        default=None,
        metavar="DIR",
        help="Directory whose free disk space is checked (default: current directory).",
    )
    p_doc.add_argument(
        "--orbit-dir", default=None, metavar="DIR", help="Also check this orbit directory."
    )
    p_doc.add_argument(
        "--dem", default=None, metavar="SRC", help="Also check this DEM file/directory or glo30."
    )
    p_doc.add_argument(
        "--online",
        action="store_true",
        help="Also connect to the CDSE openEO endpoint and test the stored login.",
    )
    p_doc.add_argument(
        "--timeout",
        type=_non_negative_float,
        default=15.0,
        help="Network timeout in seconds for --online (default: 15).",
    )
    p_doc.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print the checks as JSON to stdout.",
    )

    # --- wizard ---
    subparsers.add_parser(
        "wizard",
        prog="skyinsar wizard",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[_common_flags()],
        help="Guided mode (interactive terminal).",
        description="Guided workflow with questions (needs an interactive terminal).",
    )

    for name, sub in subparsers.choices.items():
        _trim_help(sub, name, show_all)
    _trim_help(parser, "_top", show_all)
    return parser


def _report_error(exc: SkyInsarError, *, as_json: bool) -> None:
    """Print a catalogued error to stderr (and the JSON failure document with --json)."""
    print(f"Error [{exc.code}]: {exc.message}", file=sys.stderr)
    if exc.hint:
        print(f"Hint: {exc.hint}", file=sys.stderr)
    if as_json:
        print(json.dumps(error_payload(exc), indent=2))


def _report_uncatalogued(exc: Exception, code: str, *, as_json: bool, debug: bool) -> int:
    """Report an exception that has no catalogue code and return the exit code."""
    hint = "" if debug else "Run again with --debug for the full traceback."
    name = type(exc).__name__
    error = coded(code, f"{name}: {exc}", hint=hint)
    print(f"ERROR: {exc} ({name})", file=sys.stderr)
    if hint:
        print(f"Hint: {hint}", file=sys.stderr)
    if as_json:
        print(json.dumps(error_payload(error), indent=2))
    return error.exit_code


def _resolve_manifest_arg(args: argparse.Namespace) -> Path:
    raw = getattr(args, "manifest", None) or getattr(args, "manifest_pos", None)
    if not raw:
        raise coded(
            "MANIFEST-MISSING",
            "A jobs.json manifest path is required (positional or -m/--manifest).",
        )
    path = Path(raw)
    if not path.is_file():
        raise coded("MANIFEST-MISSING", f"Manifest file not found: {path}")
    return path


def _emit_json(payload: dict[str, Any], *, ok: bool = True) -> None:
    """Print one JSON object with a leading ``"ok"`` flag followed by the result fields."""
    print(json.dumps({"ok": ok, **payload}, indent=2))


def _job_failure(n_failed: int) -> SkyInsarError:
    return coded("JOB-FAILED", f"{n_failed} remote job(s) failed or were canceled.")


def _emit_job_json(report: dict[str, Any], *, n_failed: int) -> None:
    if int(report["exit_code"]) == EXIT_ERROR:
        _emit_json(
            {**report, "error": _job_failure(n_failed).as_payload()},
            ok=False,
        )
    else:
        _emit_json(report)


def _fmt_credits(value: Any) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:g}"
    return "n/a"


def _credits_summary(total: Any, reported: Any, counts: dict[str, Any]) -> str:
    """One credits line for ``status``; the wording depends on whether jobs are unfinished."""
    if total is None:
        if int(counts.get("pending", 0)) > 0:
            return "Credits: reported when jobs finish"
        return "Credits: not reported by the backend"
    n_active = counts.get("total_active")
    scope = f"{reported} of {n_active} jobs" if n_active else f"{reported} jobs"
    return f"Credits: {_fmt_credits(total)} ({scope})"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _finish_jobs(report: dict[str, Any], *, n_failed: int, as_json: bool) -> int:
    """Return the job-based exit code; report JOB-FAILED on stderr (and in JSON) if failed."""
    code = int(report["exit_code"])
    if code == EXIT_ERROR:
        err = _job_failure(n_failed)
        print(f"Error [{err.code}]: {err.message}", file=sys.stderr)
        print(f"Hint: {err.hint}", file=sys.stderr)
    return code


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _aoi_args(args: argparse.Namespace) -> dict[str, Any]:
    return {"bbox": args.bbox, "point": args.point, "aoi": args.aoi}


def _aoi_cli_parts(args: argparse.Namespace) -> list[str]:
    if args.bbox is not None:
        return ["--bbox", *(repr(float(v)) for v in args.bbox)]
    if args.point is not None:
        return ["--point", *(repr(float(v)) for v in args.point)]
    if args.aoi is not None:
        return ["--aoi", str(args.aoi)]
    return []


def _print_burst_table(bursts: list[dict[str, Any]], out: Any) -> None:
    print(
        f"{'Best':>4} {'Track':>6} {'Direction':<11} {'Swath':<6} {'BurstId':>8} "
        f"{'Dates':>6} {'MaxGap':>6} {'Cov%':>6} {'Margin km':>9}",
        file=out,
    )
    for b in bursts:
        cov = f"{b['coverage_pct']:.0f}%" if b.get("coverage_pct") is not None else "n/a"
        gap = b.get("max_gap_days")
        margin = b.get("edge_margin_km")
        margin_s = "n/a" if margin is None else f"{margin:.1f}"
        print(
            f"{'*' if b.get('best') else '':>4} {b['track']:>6} {b['direction']:<11} "
            f"{b['swath']:<6} {b['burst_id']:>8} {b.get('date_count', b['count']):>6} "
            f"{'-' if gap is None else gap:>6} {cov:>6} {margin_s:>9}",
            file=out,
        )


def _search_command(args: argparse.Namespace) -> str:
    parts = ["skyinsar", "search", *_aoi_cli_parts(args), "--start", args.start, "--end", args.end]
    if str(args.polarisation).upper() != "VV":
        parts += ["--polarisation", args.polarisation]
    return shlex.join(parts)


def _next_submit_line(args: argparse.Namespace) -> str:
    parts = ["skyinsar", "submit", *_aoi_cli_parts(args), "--start", args.start, "--end", args.end]
    if str(args.polarisation).upper() != "VV":
        parts += ["--polarisation", args.polarisation]
    parts += ["-m", "jobs.json"]
    return f"Next: {shlex.join(parts)}"


def _cmd_search(args: argparse.Namespace) -> int:
    from skyinsar import api

    payload = api.search(
        **_aoi_args(args),
        start=args.start,
        end=args.end,
        polarisation=args.polarisation,
        geojson=args.geojson,
        coverage_tie=args.coverage_tie,
        min_coverage=args.min_coverage,
    )

    if args.as_json:
        _catalogue_warning(payload.get("catalogue"))
        _emit_json(payload)
        return EXIT_OK

    print(
        f"{_plural(payload['burst_count'], 'burst')}, "
        f"{_plural(payload['total_records'], 'acquisition')}"
    )
    _print_burst_table(payload["bursts"], sys.stdout)
    best = [b for b in payload["bursts"] if b.get("best")]
    if best:
        print("* suggested burst (best coverage, then edge margin, then shortest gap; see --help)")
        print(_next_submit_line(args))
    elif payload["bursts"]:
        print("No burst can be suggested (needs an IW sub-swath and 2 or more dates).")
    if payload.get("geojson"):
        print(f"GeoJSON written: {payload['geojson']}", file=sys.stderr)
    _catalogue_warning(payload.get("catalogue"))
    return EXIT_OK


def _ignored_on_continue(args: argparse.Namespace, mode: str) -> list[str]:
    """``submit`` options that --resume / --retry would not use (those changed from default)."""
    used = {
        "command", "resume", "retry", "manifest", "no_start", "start_delay", "auth_timeout",
        "wait_for_slot", "as_json", "yes", "quiet", "verbose", "debug", "no_color",
    }
    if mode == "resume":
        used.add("max_pairs_per_job")
    defaults = vars(build_parser().parse_args(["submit"]))
    flags = {"bridge": "--no-bridge"}
    return [
        flags.get(name, "--" + name.replace("_", "-"))
        for name, value in vars(args).items()
        if name not in used and value != defaults.get(name)
    ]


def _cmd_submit(args: argparse.Namespace) -> int:
    from skyinsar import api

    common: dict[str, Any] = {
        "no_start": args.no_start,
        "start_delay": args.start_delay,
        "auth_timeout": args.auth_timeout,
        "wait_for_slot": args.wait_for_slot,
    }
    if args.wait_for_slot and args.no_start:  # before any search, login or question
        raise coded(
            "INPUT-CONFLICT", "--wait-for-slot has nothing to wait for with --no-start."
        )

    # --- Resume / retry modes ---
    for mode_name, mode_value in (("resume", args.resume), ("retry", args.retry)):
        if mode_value is None:
            continue
        manifest_raw = args.manifest if mode_value is True else mode_value
        if not manifest_raw:
            raise coded(
                "MANIFEST-MISSING",
                f"--{mode_name} requires a jobs.json path (or -m/--manifest).",
            )
        manifest_path = Path(manifest_raw)
        if not manifest_path.is_file():
            raise coded("MANIFEST-MISSING", f"Manifest file not found: {manifest_path}")
        if args.udp_param or args.udp_crop_aoi or args.job_option:
            raise coded(
                "INPUT-CONFLICT",
                f"--{mode_name} reuses the --udp-param / --job-option values recorded in "
                "the manifest; they cannot be changed here.",
            )
        if any(v not in (None, False) for v in _thinning_args(args).values()):
            raise coded(
                "INPUT-CONFLICT",
                f"--{mode_name} reuses the dates and pairs recorded in the manifest; "
                "--months, --min-interval, --date-step, --long-baselines, --long-tolerance "
                "and --require-connected cannot be given here.",
            )
        ignored = _ignored_on_continue(args, mode_name)
        if ignored:
            raise coded(
                "INPUT-CONFLICT",
                f"--{mode_name} does not use {', '.join(ignored)}; nothing was submitted.",
                hint=api._RESUME_HINT,
            )
        res = api.submit(
            manifest=manifest_path,
            resume=mode_name == "resume",
            retry=mode_name == "retry",
            max_pairs_per_job=args.max_pairs_per_job if mode_name == "resume" else None,
            **common,
        )
        if args.as_json:
            _emit_json(res)
        elif mode_name == "resume":
            print(
                f"Resumed {manifest_path}: {len(res['started_existing'])} started, "
                f"{len(res['created_new'])} created"
            )
            if res.get("already_started"):
                print(f"{_plural(len(res['already_started']), 'job')} had already been started")
            if res.get("not_started"):
                from skyinsar.openeo_client import shell_path

                print(
                    f"Warning: {_plural(len(res['not_started']), 'unstarted job')} failed or "
                    "canceled and not started; send again with `skyinsar submit --retry "
                    f"{shell_path(manifest_path)}`.",
                    file=sys.stderr,
                )
        else:
            print(
                f"Retried {_plural(len(res['retried']), 'failed job')} in {manifest_path}: "
                f"{_plural(len(res['new_jobs']), 'replacement')} created"
            )
        return EXIT_OK

    # --- Fresh submission mode ---
    manual_burst = (args.track, args.burst_id, args.sub_swath)
    if all(v is None for v in manual_burst):
        return _cmd_submit_suggested(args, common)
    if args.direction is not None:
        raise coded(
            "INPUT-CONFLICT",
            "--direction only applies when the burst is suggested; "
            "drop it when you give --track, --burst-id and --sub-swath.",
        )
    required = [
        ("--start", args.start),
        ("--end", args.end),
        ("--bbox/--point/--aoi", args.bbox or args.point or args.aoi),
        ("--track", args.track),
        ("--burst-id", args.burst_id),
        ("--sub-swath", args.sub_swath),
        ("--manifest", args.manifest),
    ]
    missing = [flag for flag, val in required if val is None]
    if missing:
        raise coded(
            "SUBMIT-ARGS-MISSING",
            f"Missing required option(s) for fresh submission: {', '.join(missing)}.",
        )

    manifest_path = Path(args.manifest)
    if manifest_path.exists() and not args.overwrite:
        raise coded(
            "MANIFEST-EXISTS",
            f"Manifest already exists: {manifest_path}. "
            "Pass --overwrite to replace it, or use --resume / --retry.",
        )

    res = api.submit(
        manifest=manifest_path,
        start=args.start,
        end=args.end,
        **_aoi_args(args),
        track=args.track,
        burst_id=args.burst_id,
        sub_swath=args.sub_swath,
        polarisation=args.polarisation,
        max_temporal_baseline=args.max_temporal_baseline,
        connections=args.connections,
        bridge=args.bridge,
        max_bridge_days=args.max_bridge_days,
        credits_per_pair=args.credits_per_pair,
        credit_reference=args.credit_reference,
        max_credits=args.max_credits,
        max_pairs_per_job=args.max_pairs_per_job,
        rlooks=args.rlooks,
        alooks=args.alooks,
        coh_window_rg=args.coh_window_rg,
        coh_window_az=args.coh_window_az,
        **_udp_args(args),
        process_id=args.process_id,
        process_namespace=args.process_namespace,
        dry_run=args.dry_run,
        overwrite=args.overwrite,
        **_thinning_args(args),
        **common,
    )
    _catalogue_warning(res.get("catalogue"))
    if args.as_json:
        _emit_json(res)
        return EXIT_OK

    if res["mode"] == "dry-run":
        print(
            f"{_plural(res['num_dates'], 'date')}, {_plural(res['num_pairs'], 'pair')} in "
            f"{_plural(res['num_jobs'], 'job')} ({res['direction']}) -> {manifest_path}"
        )
        for line in _udp_lines(res):
            print(line)
        for line in _network_lines(res["network_plan"]):
            print(line)
        for line in _yearly_lines(res["network_plan"]):
            print(line)
        print(_credits_text(
            res["network_plan"]["credits_estimate"],
            res["network_plan"]["credits_per_pair"],
            res["network_plan"]["credits_source"],
            res["network_plan"].get("credits_low"),
            res["network_plan"].get("credits_high"),
        ))
        print("Dry run: nothing submitted.")
        return EXIT_OK

    # api.submit logged the planning warnings before creating the jobs (not with --quiet)
    logged = logging.getLogger("skyinsar.api").isEnabledFor(logging.WARNING)
    for line in _network_lines(res["network_plan"], warnings=not logged):
        print(line)
    print(_credits_text(
        res["network_plan"]["credits_estimate"],
        res["network_plan"]["credits_per_pair"],
        res["network_plan"]["credits_source"],
        res["network_plan"].get("credits_low"),
        res["network_plan"].get("credits_high"),
    ))
    print(_submitted_line(res, manifest_path))
    return EXIT_OK



def _stdin_is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


def _fmt_cov(value: Any) -> str:
    return f"{value:.0f}%" if isinstance(value, (int, float)) else "n/a"


def _submitted_line(res: dict[str, Any], manifest: Path) -> str:
    return (
        f"Submitted {_plural(len(res['jobs']), 'job')} ({res['num_pairs']} pairs) "
        f"-> {manifest}"
    )


def _print_plan_block(plan: dict[str, Any], manifest: Path, out: Any) -> None:
    gap = plan["max_gap_days"]
    gap_text = "n/a" if gap is None else f"{gap} days"
    print(
        f"{plan['direction'].capitalize()}: track {plan['track']}, {plan['swath']}, "
        f"burst {plan['burst_id']} (coverage {_fmt_cov(plan['coverage_pct'])}, "
        f"{plan['date_count']} dates, max gap {gap_text})",
        file=out,
    )
    print(
        f"{_plural(plan['num_pairs'], 'pair')} in {_plural(plan['num_jobs'], 'job')} "
        f"-> {manifest}",
        file=out,
    )


def _credits_text(
    estimate: Any, rate: Any, source: Any, low: Any = None, high: Any = None
) -> str:
    """``Credits: ...`` line from an estimate; approximate, with a range and its origin."""
    if estimate is None:
        return "Credits: unknown (give --credits-per-pair, or see 'skyinsar status' later)"
    where = {"option": "--credits-per-pair", "default": "built-in defaults"}.get(
        str(source), str(source).partition(":")[2]
    )
    span = f", range {low:.0f}-{high:.0f}" if low is not None and high is not None else ""
    return (
        f"Credits: about {estimate:.0f} (rough{span}; {rate:.2f} per pair, from {where}; "
        "actual use can differ a lot)"
    )


def _credits_line(plans: list[dict[str, Any]], proposal: dict[str, Any]) -> str:
    estimates = [p["credits_estimate"] for p in plans if p.get("credits_estimate") is not None]
    if not estimates:
        return _credits_text(None, None, None)
    total = sum(estimates)
    pairs = sum(p["num_pairs"] for p in plans if p.get("credits_estimate") is not None)
    lows = [p.get("credits_low") for p in plans if p.get("credits_estimate") is not None]
    highs = [p.get("credits_high") for p in plans if p.get("credits_estimate") is not None]
    have_range = all(v is not None for v in lows + highs)
    rate = proposal["credits_per_pair"]
    if rate is None:
        rate = total / pairs if pairs else 0.0
    return _credits_text(
        total,
        rate,
        proposal.get("credits_source") or "default",
        sum(lows) if have_range else None,
        sum(highs) if have_range else None,
    )


def _thinning_args(args: argparse.Namespace) -> dict[str, Any]:
    """The date-selection arguments of ``api.submit`` / ``api.suggest_submission``."""
    return {
        "months": args.months,
        "min_interval": args.min_interval,
        "date_step": args.date_step,
        "long_baselines": args.long_baselines,
        "long_tolerance": args.long_tolerance,
        "require_connected": args.require_connected,
    }


def _catalogue_warning(cat: dict[str, Any] | None) -> None:
    """Warn on stderr when the catalogue result is known to be incomplete."""
    if cat and cat.get("complete") is False:
        if cat.get("received_records", 0) >= cat.get("expected_records", 0):
            print(
                "Warning: the catalogue result is incomplete: some time intervals returned "
                "fewer records than advertised. Narrow the period or the area and search "
                "again.",
                file=sys.stderr,
            )
            return
        print(
            f"Warning: the catalogue result is incomplete: {cat.get('received_records')} of "
            f"{cat.get('expected_records')} records retrieved. Narrow the period or the "
            "area and search again.",
            file=sys.stderr,
        )


def _yearly_lines(plan: dict[str, Any]) -> list[str]:
    """Per-year table of a ``network_plan`` (empty when the plan has none)."""
    rows = plan.get("yearly") or []
    if not rows:
        return []
    lines = [
        f"{'Year':>6} {'Dates':>6} {'Used':>5} {'Regular':>8} {'Bridge':>7} {'Long':>5} "
        f"{'Pairs':>6}"
    ]
    for r in rows:
        lines.append(
            f"{r['year']:>6} {r['available_dates']:>6} {r['selected_dates']:>5} "
            f"{r['regular_pairs']:>8} {r['bridge_pairs']:>7} {r['long_pairs']:>5} "
            f"{r['total_pairs']:>6}"
        )
    return lines


def _network_lines(plan: dict[str, Any], *, warnings: bool = True) -> list[str]:
    """Compact network summary of a ``network_plan``, with a warning per open gap."""
    bridges = plan["num_bridge_pairs"]
    longs = plan.get("num_long_pairs", 0)
    parts = (
        f"{plan['num_regular_pairs']} regular"
        + (f" + {bridges} bridge" if bridges else "")
        + (f" + {longs} long" if longs else "")
    )
    lines = [
        f"Network: {plan['num_dates']} dates, {plan['num_pairs']} pairs ({parts}), "
        f"{_plural(plan['components'], 'group')}, pairs per date min {plan['min_degree']} / "
        f"median {plan['median_degree']:g}, longest {plan['longest_baseline_days']} days"
    ]
    for gap in plan["unbridged_gaps"]:
        lines.append(
            f"Warning: gap {gap['from']} to {gap['to']} ({gap['days']} days) is not bridged"
            + ("" if plan["bridging"] else " (--no-bridge)")
            + "; the stack will split there."
        )
    if warnings:
        lines.extend(f"Warning: {w}" for w in plan.get("warnings", []))
    return lines


def _udp_args(args: argparse.Namespace) -> dict[str, Any]:
    """The UDP-parameter and job-option arguments of ``api.submit``."""
    return {
        "udp_params": args.udp_param,
        "udp_crop_aoi": args.udp_crop_aoi,
        "job_options": args.job_option,
    }


def _udp_lines(res: dict[str, Any]) -> list[str]:
    """Effective process parameters and job options of a dry run (InSAR_pairs is per job)."""
    lines = [
        "UDP parameters (InSAR_pairs per job): "
        + json.dumps(res["udp_params_effective"], sort_keys=True)
    ]
    if res.get("job_options"):
        lines.append("Job options: " + json.dumps(res["job_options"], sort_keys=True))
    return lines


@contextmanager
def _naming_unsent(
    later: list[dict[str, Any]], paths: dict[str, Path]
) -> Iterator[None]:
    """When one direction ends early (error or Ctrl+C), say which were not submitted at all."""
    from skyinsar.openeo_client import shell_path

    try:
        yield
    except (Exception, KeyboardInterrupt):
        for plan in later:
            print(
                f"{plan['direction'].capitalize()} was not submitted at all. Submit it "
                f"with the same options plus --track {plan['track']} --burst-id "
                f"{plan['burst_id']} --sub-swath {plan['swath']} -m "
                f"{shell_path(paths[plan['direction']])} (without --direction).",
                file=sys.stderr,
            )
        raise


def _cmd_submit_suggested(args: argparse.Namespace, common: dict[str, Any]) -> int:
    """Suggest the best burst per direction, show it, confirm, then submit."""
    from skyinsar import api
    from skyinsar.selection import manifest_paths

    required = [
        ("--start", args.start),
        ("--end", args.end),
        ("--bbox/--point/--aoi", args.bbox or args.point or args.aoi),
        ("--manifest", args.manifest),
    ]
    missing = [flag for flag, val in required if val is None]
    if missing:
        raise coded(
            "SUBMIT-ARGS-MISSING",
            f"Missing required option(s) for fresh submission: {', '.join(missing)}.",
        )

    # fail on bad --udp-param / --job-option before the search and the confirmation
    from skyinsar.selection import aoi_bounds, resolve_aoi

    api.prepare_udp_options(
        udp_params=args.udp_param,
        udp_crop_aoi=args.udp_crop_aoi,
        job_options=args.job_option,
        rlooks=args.rlooks,
        alooks=args.alooks,
        coh_window_rg=args.coh_window_rg,
        coh_window_az=args.coh_window_az,
        process_namespace=args.process_namespace,
        aoi_bbox=aoi_bounds(resolve_aoi(**_aoi_args(args))),
    )
    proposal = api.suggest_submission(
        start=args.start,
        end=args.end,
        **_aoi_args(args),
        polarisation=args.polarisation,
        direction=args.direction or "both",
        max_temporal_baseline=args.max_temporal_baseline,
        connections=args.connections,
        max_pairs_per_job=args.max_pairs_per_job,
        coverage_tie=args.coverage_tie,
        min_coverage=args.min_coverage,
        credit_reference=args.credit_reference,
        credits_per_pair=args.credits_per_pair,
        bridge=args.bridge,
        max_bridge_days=args.max_bridge_days,
        manifest=args.manifest,
        **_thinning_args(args),
    )
    found = proposal["search"]
    _catalogue_warning(found.get("catalogue"))
    plans = proposal["plans"]
    paths = manifest_paths(args.manifest, [p["direction"] for p in plans])
    if not args.overwrite:
        for path in paths.values():
            if path.exists():
                raise coded(
                    "MANIFEST-EXISTS",
                    f"Manifest already exists: {path}. "
                    "Pass --overwrite to replace it, or use --resume / --retry.",
                )

    out = sys.stderr if args.as_json else sys.stdout
    for plan in plans:
        _print_plan_block(plan, paths[plan["direction"]], out)
        for line in _network_lines(plan["network_plan"]):
            print(line, file=out)
        if args.dry_run:
            for line in _yearly_lines(plan["network_plan"]):
                print(line, file=out)
    for d in proposal["missing_directions"]:
        print(f"{d.capitalize()}: no burst can be suggested", file=out)
    if plans:
        print(_credits_line(plans, proposal), file=out)
        estimates = [p["credits_estimate"] for p in plans if p["credits_estimate"] is not None]
        if args.max_credits is not None:
            api.check_budget(sum(estimates) if estimates else None, args.max_credits)
    low_plans = [p for p in plans if p["low_coverage"]]
    if low_plans:
        names = ", ".join(
            f"{p['direction']} burst {p['burst_id']} ({_fmt_cov(p['coverage_pct'])})"
            for p in low_plans
        )
        print(f"Warning: coverage below {args.min_coverage:g}%: {names}", file=out)
    per_direction: dict[str, int] = {}
    for b in found["bursts"]:
        per_direction[b["direction"]] = per_direction.get(b["direction"], 0) + 1
    if any(n > 1 for n in per_direction.values()):
        print(f"All bursts: {_search_command(args)}", file=out)

    conn = None
    known_limit = None if args.no_start else api._known_job_limit(args.manifest)

    def _check_job_limit() -> None:
        """Warn once, for the jobs of all directions; log in only if a limit is known."""
        nonlocal conn
        if known_limit is None:
            return
        if not args.dry_run:
            conn = api.connect(auth_timeout=args.auth_timeout)
        api._warn_job_limit(
            known_limit,
            sum(p["num_jobs"] for p in plans),
            connection=conn,
            wait_for_slot=args.wait_for_slot,
            preview=args.dry_run,
        )

    if args.dry_run:
        confirmation = "dry-run"
        _check_job_limit()
    elif args.yes:
        low = [p for p in plans if p["low_coverage"]]
        if low:
            names = ", ".join(
                f"{p['direction']} burst {p['burst_id']} ({_fmt_cov(p['coverage_pct'])})"
                for p in low
            )
            raise coded(
                "SUBMIT-LOW-COVERAGE",
                f"--yes refused: coverage below --min-coverage {args.min_coverage:g}%: {names}.",
            )
        confirmation = "yes"
        _check_job_limit()
    else:
        if not _stdin_is_tty():
            raise coded(
                "SUBMIT-CONFIRM-REQUIRED",
                "A suggested burst needs confirmation, but stdin is not interactive.",
            )
        if any(p["network_plan"]["components"] > 1 for p in plans):
            print(
                "Warning: the planned network is disconnected and build will refuse it "
                "(see above).",
                file=sys.stderr,
            )
        _check_job_limit()
        print("Submit? [y/N] ", end="", file=sys.stderr, flush=True)
        try:
            answer = input().strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("Nothing submitted.", file=out)
            if args.as_json:
                _emit_json(
                    {"mode": "suggested", "submitted": False, "plans": plans, "submissions": []}
                )
            return EXIT_OK
        confirmation = "interactive"

    if conn is None and not args.dry_run:
        conn = api.connect(auth_timeout=args.auth_timeout)
    results: list[dict[str, Any]] = []
    udp_shown = False
    for number, plan in enumerate(plans):
        manifest_path = paths[plan["direction"]]
        # the plan block above already printed these warnings; the job limit was checked
        shown = [*plan["network_plan"]["warnings"], api.JOB_LIMIT_WARNED]
        with api.warnings_shown(shown), _naming_unsent(plans[number + 1 :], paths):
            res = api.submit(
                manifest=manifest_path,
                start=args.start,
                end=args.end,
                **_aoi_args(args),
                track=plan["track"],
                burst_id=plan["burst_id"],
                sub_swath=plan["swath"],
                polarisation=args.polarisation,
                max_temporal_baseline=args.max_temporal_baseline,
                connections=args.connections,
                bridge=args.bridge,
                max_bridge_days=args.max_bridge_days,
                credits_per_pair=args.credits_per_pair,
                credit_reference=args.credit_reference,
                max_credits=None,  # checked above against the total of all directions
                max_pairs_per_job=args.max_pairs_per_job,
                rlooks=args.rlooks,
                alooks=args.alooks,
                coh_window_rg=args.coh_window_rg,
                coh_window_az=args.coh_window_az,
                **_udp_args(args),
                process_id=args.process_id,
                process_namespace=args.process_namespace,
                dry_run=args.dry_run,
                overwrite=args.overwrite,
                connection=conn,
                selection=api.build_selection(found, plan, confirmation=confirmation),
                records=proposal["_records"],
                **_thinning_args(args),
                **common,
            )
        results.append(res)
        if not args.as_json:
            if res["mode"] != "dry-run":
                print(_submitted_line(res, manifest_path))
            elif not udp_shown:
                for line in _udp_lines(res):
                    print(line)
                udp_shown = True
    if args.dry_run and not args.as_json:
        print("Dry run: nothing submitted.")
    if args.as_json:
        _emit_json(
            {
                "mode": "suggested",
                "submitted": not args.dry_run,
                "confirmation": confirmation,
                "plans": plans,
                "submissions": results,
            }
        )
    return EXIT_OK


_PART_RE = re.compile(r"_MintPy_(Part\d+(?:_TEST)?)$")


def _print_status_table(rows: list[dict[str, Any]], *, show_logs: bool) -> None:
    """Per-job table without the columns that are empty or only repeat information."""
    parts = [_PART_RE.search(str(r.get("title", ""))) for r in rows]
    short_titles = bool(rows) and all(parts)
    labels = [m.group(1) if m else str(r.get("title", "")) for m, r in zip(parts, rows)]
    has_credits = any(r.get("costs") is not None for r in rows)
    has_title = any(labels)
    header = f"{'Job ID':<38} {'Status':<10} {'Pairs':>5}"
    if has_credits:
        header += f" {'Credits':>9}"
    if has_title:
        header += f" {'Part' if short_titles else 'Title'}"
    print(header)
    for row, label in zip(rows, labels):
        line = f"{row['job_id']:<38} {row['status']:<10} {row['pairs_count']:>5}"
        if has_credits:
            line += f" {_fmt_credits(row.get('costs')):>9}"
        if has_title:
            line += f" {label}"
        print(line)
        if show_logs and row.get("logs"):
            for entry in row["logs"]:
                print(f"    [{entry.get('level', '')}] {entry.get('message', '')}")


def _cmd_status(args: argparse.Namespace) -> int:
    from skyinsar import api

    manifest_path = _resolve_manifest_arg(args)
    progress = _DownloadProgress(enabled=not getattr(args, "quiet", False))
    try:
        report = api.status(
            manifest_path,
            logs=args.logs,
            wait=args.wait,
            poll_seconds=args.poll_seconds,
            timeout=args.timeout,
            auth_timeout=args.auth_timeout,
            on_poll=progress.waiting,
        )
    finally:
        progress.close()

    n_failed = int(report.get("counts", {}).get("failed", 0))
    if args.as_json:
        _emit_job_json(report, n_failed=n_failed)
        return _finish_jobs(report, n_failed=n_failed, as_json=True)

    c = report["counts"]
    parts = [
        f"{c[key]} {label}"
        for key, label in (
            ("finished", "finished"),
            ("pending", "pending"),
            ("failed", "failed"),
            ("superseded", "superseded"),
        )
        if c.get(key)
    ]
    print(f"{_plural(c['total_active'], 'job')}" + (f": {', '.join(parts)}" if parts else ""))
    _print_status_table(report["jobs"], show_logs=args.logs)
    print(_credits_summary(report.get("total_credits"), report.get("credits_reported"), c))
    return _finish_jobs(report, n_failed=n_failed, as_json=False)


class _DownloadProgress:
    """Compact progress on stderr: one updating line on a TTY, one line per job otherwise."""

    REPRINT_SECONDS = 600.0
    QUEUE_NOTE_SECONDS = 3600.0
    QUEUE_NOTE = (
        "All pending jobs are still queued on the CDSE server; this is a server-side "
        "queue, nothing is wrong locally."
    )

    def __init__(self, enabled: bool, clock: Callable[[], float] = time.monotonic) -> None:
        self._enabled = enabled
        self._tty = bool(getattr(sys.stderr, "isatty", lambda: False)())
        self._dirty = False
        self._clock = clock
        self._last_counts: dict[str, int] | None = None
        self._last_print = 0.0
        self._queued_since: float | None = None
        self._queue_noted = False

    def _line(self, text: str) -> None:
        if not self._enabled:
            return
        if self._tty:
            print(f"\r{text:<60}", end="", file=sys.stderr, flush=True)
            self._dirty = True
        else:
            print(text, file=sys.stderr, flush=True)

    @staticmethod
    def _duration(seconds: float) -> str:
        minutes = int(seconds // 60)
        hours, minutes = divmod(minutes, 60)
        return f"{hours} h {minutes} min" if hours else f"{minutes} min"

    def waiting(self, progress: Any) -> None:
        """Print state counts when they change, and at least every 10 minutes."""
        counts = {k: v for k, v in progress.counts.items() if v}
        now = self._clock()
        if counts != self._last_counts or now - self._last_print >= self.REPRINT_SECONDS:
            self._last_counts = counts
            self._last_print = now
            parts = ", ".join(f"{v} {k}" for k, v in counts.items())
            self._line(
                f"Jobs: {parts} (of {progress.total}) - "
                f"waiting {self._duration(progress.elapsed)}"
            )
        pending = progress.pending
        if pending > 0 and progress.counts.get("queued", 0) == pending:
            if self._queued_since is None:
                self._queued_since = progress.elapsed
            if (
                not self._queue_noted
                and progress.elapsed - self._queued_since > self.QUEUE_NOTE_SECONDS
            ):
                self._queue_noted = True
                self.note(self.QUEUE_NOTE)
        else:
            self._queued_since = None

    def downloaded(self, done: int, total: int, job_id: str) -> None:
        self._line(f"Downloaded {done} of {total} jobs" if self._tty else f"Downloaded {job_id}")

    def note(self, message: str) -> None:
        self.close()
        print(message, file=sys.stderr)

    def close(self) -> None:
        if self._dirty:
            print(file=sys.stderr)
            self._dirty = False


def _cmd_download(args: argparse.Namespace) -> int:
    from skyinsar import api

    manifest_path = _resolve_manifest_arg(args)
    progress = _DownloadProgress(enabled=not getattr(args, "quiet", False))
    try:
        res = api.download(
            manifest_path,
            args.output_dir,
            wait=args.wait,
            poll_seconds=args.poll_seconds,
            timeout=args.timeout,
            auth_timeout=args.auth_timeout,
            notify=progress.note,
            progress=progress.downloaded,
            on_poll=progress.waiting,
            max_retries=0 if args.no_retry else args.max_retries,
        )
    finally:
        progress.close()
    n_failed = sum(1 for j in res["jobs"] if j.get("status") in ("error", "canceled"))
    if args.as_json:
        _emit_job_json(res, n_failed=n_failed)
        return _finish_jobs(res, n_failed=n_failed, as_json=True)

    skipped = f" ({res['skipped']} existing skipped)" if res["skipped"] else ""
    print(f"Downloaded {_plural(res['downloaded'], 'file')}{skipped} -> {args.output_dir}")
    return _finish_jobs(res, n_failed=n_failed, as_json=False)


def _parse_mintpy_opts(items: list[str]) -> dict[str, str]:
    """``KEY=VALUE`` strings of ``--mintpy-opt`` to a dict (``USAGE-INVALID`` on a bad item)."""
    out: dict[str, str] = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep or not key.strip() or not value.strip():
            raise coded("USAGE-INVALID", f"--mintpy-opt expects KEY=VALUE, got {item!r}.")
        key = key.strip()
        if key in out and out[key] != value.strip():
            raise coded(
                "USAGE-INVALID", f"--mintpy-opt {key} is given twice with different values."
            )
        out[key] = value.strip()
    return out


def _cmd_build(args: argparse.Namespace, *, verbose: bool, raw_args: list[str] | None) -> int:
    from skyinsar import api
    from skyinsar.grid import format_common_area

    cmd = ["skyinsar", *list(raw_args)] if raw_args is not None else list(sys.argv)
    result = api.build(
        args.input_dir,
        args.out_dir,
        dem=args.dem,
        orbit_dir=args.orbit_dir,
        cache_dir=args.cache_dir,
        overwrite=args.overwrite,
        offline=args.offline,
        burst_id=args.burst_id,
        sub_swath=args.sub_swath,
        polarisation=args.polarisation,
        ref_date=args.ref_date,
        dem_datum=args.dem_datum,
        command=cmd,
        manifest=args.manifest,
        drop_disconnected=args.drop_disconnected,
        quality=args.quality,
        drop_min_coherence=args.drop_min_coherence,
        drop_max_closure_frac=args.drop_max_closure_frac,
        ref_lalo=None if args.ref_lalo is None else tuple(args.ref_lalo),
        min_unw_ratio=args.min_unw_ratio,
        mintpy_options=_parse_mintpy_opts(args.mintpy_opt),
        loop_rms_threshold=args.loop_rms_threshold,
        loop_coh_min=args.loop_coh_min,
        max_dem_nan_fraction=args.max_dem_nan_fraction,
    )

    rec = result["record"]
    if verbose:
        print("Step timings (s):", file=sys.stderr)
        for step, sec in rec["step_durations_s"].items():
            print(f"  {step:<26s}: {sec:.4f} s", file=sys.stderr)
        print(
            f"Peak memory ({rec['memory_metric']}): {rec['peak_memory_mb']:.2f} MiB",
            file=sys.stderr,
        )

    if args.as_json:
        _emit_json(
            {
                "ifgram_stack": str(result["ifgram_stack"]),
                "geometry_geo": str(result["geometry_geo"]),
                "config": str(result["config"]),
                "build_record": str(result["build_record"]),
                "record": rec,
            }
        )
        return EXIT_OK

    out_dir = Path(args.out_dir)
    print(
        f"Built {rec['num_pairs']} pairs, {rec['num_dates']} dates, "
        f"grid {rec['grid_shape'][0]}x{rec['grid_shape'][1]} -> {out_dir}"
    )
    area_line = format_common_area(rec["common_area"]) if "common_area" in rec else None
    if area_line:
        print(area_line)
    for line in result.get("quality_lines", []):
        print(line)
    um = rec.get("unw_count_mask") or {}
    if um.get("pixels_set_to_nodata"):
        print(
            f"Unwrapped-count mask: {um['pixels_set_to_nodata']} of {um['pixels_with_data']} "
            f"pixels with at most {um['threshold_count']} valid interferograms "
            f"(--min-unw-ratio {um['min_unw_ratio']:g} x {um['n_dates']} dates) set to no-data."
        )
    ref = rec.get("reference") or {}
    if ref.get("mode") == "user":
        print(
            f"Reference point: {ref['lat']:.5f} N, {ref['lon']:.5f} E "
            f"(y={ref['y']}, x={ref['x']}, data in "
            f"{ref['valid_pairs']}/{ref['total_pairs']} pairs)."
        )
    else:
        print("Reference point: auto (MintPy chooses; printed after 'skyinsar run').")
    if verbose:
        for label in ("ifgram_stack", "geometry_geo", "config", "build_record"):
            print(f"  {result[label]}", file=sys.stderr)
    print(f"Next: skyinsar run {shlex.quote(str(out_dir))}")
    return EXIT_OK


def _cmd_run(args: argparse.Namespace, *, quiet: bool) -> int:
    import shlex

    from skyinsar import api
    from skyinsar.reference import format_reference_line

    stream: Any = False if quiet else (sys.stderr if args.as_json else True)
    result = api.run_mintpy(
        args.build_dir,
        start=args.start,
        end=args.end,
        dostep=args.dostep,
        dry_run=args.dry_run,
        stream=stream,
    )

    if args.as_json:
        _emit_json(result)
        return EXIT_OK

    if args.dry_run:
        print(shlex.join(result["command"]))
        if not quiet:
            print(f"(working directory: {result['cwd']})", file=sys.stderr)
        return EXIT_OK

    print(f"MintPy done in {result['duration_s']:.1f} s")
    print(format_reference_line(result.get("reference")))
    if result["velocity"]:
        print(f"Velocity: {result['velocity']}")
    print(f"Log: {result['log_file']}")
    return EXIT_OK


def _inspect_path(target: Path) -> dict[str, Any]:
    """Auto-detect input type (jobs_manifest, build_output, raw_openeo) and gather info."""
    if not target.exists():
        raise coded("INFO-NOT-FOUND", f"Path does not exist: {target}")

    # 1. File -> jobs.json manifest
    if target.is_file():
        if target.suffix.lower() == ".json":
            doc = json.loads(target.read_text(encoding="utf-8-sig"))
            if isinstance(doc, dict) and "jobs" in doc and "request" in doc:
                return _info_jobs_manifest(target, doc)
        raise coded(
            "INFO-UNRECOGNISED",
            f"Unrecognised file {target}: expected a jobs.json manifest, "
            "raw openEO directory, or MintPy build output directory.",
        )

    # 2. Build output directory (inputs/ifgramStack.h5 or inputs/geometryGeo.h5)
    stack_h5 = target / "inputs" / "ifgramStack.h5"
    geom_h5 = target / "inputs" / "geometryGeo.h5"
    if stack_h5.is_file() or geom_h5.is_file():
        return _info_build_output(target, stack_h5, geom_h5)

    # 3. Raw openEO GeoTIFF directory
    from skyinsar.grid import discover_pair_tiffs

    try:
        pairs = discover_pair_tiffs(target)
    except FileNotFoundError:
        pairs = []
    if pairs:
        return _info_raw_openeo(target, pairs)

    # 4. Directory containing jobs.json
    jobs_file = target / "jobs.json"
    if jobs_file.is_file():
        doc = json.loads(jobs_file.read_text(encoding="utf-8-sig"))
        if isinstance(doc, dict) and "jobs" in doc and "request" in doc:
            return _info_jobs_manifest(jobs_file, doc)

    raise coded(
        "INFO-UNRECOGNISED",
        f"Could not detect input type for {target}: no inputs/*.h5, pair GeoTIFFs, "
        "or jobs.json found.",
    )


def _info_jobs_manifest(path: Path, doc: dict[str, Any]) -> dict[str, Any]:
    req = doc.get("request", {})
    jobs = doc.get("jobs", [])
    act = [j for j in jobs if not j.get("superseded_by")]
    superseded = len(jobs) - len(act)
    unstarted = sum(1 for j in act if not j.get("started", True))
    from skyinsar.openeo_client import total_credits

    credits_total, credits_reported = total_credits(act)
    dates = req.get("dates", [])
    return {
        "type": "jobs_manifest",
        "path": str(path),
        "track": req.get("track"),
        "burst_id": req.get("burst_id"),
        "sub_swath": req.get("sub_swath"),
        "direction": req.get("direction"),
        "polarisation": req.get("polarisation"),
        "num_dates": len(dates),
        "date_range": [dates[0], dates[-1]] if dates else [],
        "num_pairs": len(req.get("pairs", [])),
        "total_jobs": len(jobs),
        "active_jobs": len(act),
        "superseded_jobs": superseded,
        "unstarted_jobs": unstarted,
        "total_credits": credits_total,
        "credits_reported": credits_reported,
    }


def _info_build_output(target: Path, stack_h5: Path, geom_h5: Path) -> dict[str, Any]:
    import h5py

    info: dict[str, Any] = {
        "type": "build_output",
        "path": str(target),
        "has_ifgram_stack": stack_h5.is_file(),
        "has_geometry_geo": geom_h5.is_file(),
        "has_mintpy_cfg": (target / "mintpy.cfg").is_file(),
        "has_build_record": (target / "skyinsar_build.json").is_file(),
    }
    if stack_h5.is_file():
        with h5py.File(stack_h5, "r") as f:
            dates_ds = f["date"][:]
            decoded = [(a.decode("ascii"), b.decode("ascii")) for a, b in dates_ds]
            unique_dates = sorted({d for pair in decoded for d in pair})
            attrs = dict(f.attrs)
            info.update(
                {
                    "num_pairs": len(decoded),
                    "num_dates": len(unique_dates),
                    "date_range": [unique_dates[0], unique_dates[-1]] if unique_dates else [],
                    "grid_shape": [int(attrs.get("LENGTH", 0)), int(attrs.get("WIDTH", 0))],
                    "epsg": attrs.get("EPSG"),
                    "platform": attrs.get("PLATFORM"),
                    "platforms": attrs.get("PLATFORMS"),
                    "orbit_direction": attrs.get("ORBIT_DIRECTION"),
                    "dem_vertical_datum": attrs.get("DEM_VERTICAL_DATUM"),
                    "processor": attrs.get("PROCESSOR"),
                }
            )
    if geom_h5.is_file():
        with h5py.File(geom_h5, "r") as f:
            info["geometry_datasets"] = sorted(f.keys())
    return info


def _info_raw_openeo(target: Path, pairs: list[Any]) -> dict[str, Any]:
    from skyinsar.acquisitions import read_job_context
    from skyinsar.grid import read_grid

    dates = sorted({d for p in pairs for d in (p.date1, p.date2)})
    grid = read_grid(pairs[0].path)
    context: dict[str, Any] = {}
    context_error: str | None = None
    try:
        context = read_job_context(target)
    except ValueError as exc:
        context_error = str(exc)

    job_results_files = sorted(p.name for p in target.glob("job-results*.json"))
    info: dict[str, Any] = {
        "type": "raw_openeo",
        "path": str(target),
        "num_pairs": len(pairs),
        "num_dates": len(dates),
        "date_range": [dates[0], dates[-1]] if dates else [],
        "grid_shape": [grid.length, grid.width],
        "crs": str(grid.crs),
        "epsg": grid.epsg,
        "job_results_files": job_results_files,
        "burst_id": context.get("burst_id"),
        "sub_swath": context.get("sub_swath"),
        "polarization": context.get("polarization"),
        "n_rg_looks": context.get("n_rg_looks"),
        "n_az_looks": context.get("n_az_looks"),
    }
    if context_error:
        info["context_warning"] = context_error
    return info


def _cmd_info(args: argparse.Namespace) -> int:
    try:
        info = _inspect_path(Path(args.path))
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        if isinstance(exc, SkyInsarError) and exc.exit_code == EXIT_USAGE:
            raise
        # Every failure to inspect the path is a usage error (exit 2).
        raise coded("INFO-UNRECOGNISED", str(exc)) from exc

    if args.as_json:
        _emit_json(info)
        return EXIT_OK

    kind = info["type"]
    if kind == "jobs_manifest":
        print(f"Type           : jobs.json manifest ({info['path']})")
        print(
            f"Burst          : track {info['track']}, {info['direction']}, "
            f"{info['sub_swath']}, burst {info['burst_id']} ({info['polarisation']})"
        )
        dr = info["date_range"]
        dr_str = f"{dr[0]} -> {dr[1]}" if dr else "n/a"
        print(f"Acquisitions   : {info['num_dates']} dates ({dr_str}), {info['num_pairs']} pairs")
        jobs_line = _plural(info["active_jobs"], "job")
        for key, label in (("superseded_jobs", "superseded"), ("unstarted_jobs", "unstarted")):
            if info[key]:
                jobs_line += f", {info[key]} {label}"
        print(f"Jobs           : {jobs_line}")
        if info["total_credits"] is None:
            print("Credits        : none reported yet")
        else:
            print(
                f"Credits        : {_fmt_credits(info['total_credits'])} "
                f"({info['credits_reported']} of {info['active_jobs']} jobs)"
            )
    elif kind == "build_output":
        print(f"Type           : MintPy build output ({info['path']})")
        dr = info.get("date_range") or []
        dr_str = f"{dr[0]} -> {dr[1]}" if dr else "n/a"
        print(
            f"Stack          : {info.get('num_pairs', 0)} pairs, "
            f"{info.get('num_dates', 0)} dates ({dr_str})"
        )
        gs = info.get("grid_shape") or [0, 0]
        print(f"Grid           : {gs[0]} x {gs[1]} (EPSG:{info.get('epsg') or 'unknown'})")
        print(
            f"Sensor / Pass  : {info.get('platform')} ({info.get('platforms')}), "
            f"{info.get('orbit_direction')}"
        )
        print(f"DEM datum      : {info.get('dem_vertical_datum')}")
        print(f"Geometry layers: {', '.join(info.get('geometry_datasets', []))}")
        print(
            f"Files          : mintpy.cfg={'yes' if info['has_mintpy_cfg'] else 'no'}, "
            f"skyinsar_build.json={'yes' if info['has_build_record'] else 'no'}"
        )
    else:
        print(f"Type           : Raw openEO GeoTIFF directory ({info['path']})")
        dr = info["date_range"]
        dr_str = f"{dr[0]} -> {dr[1]}" if dr else "n/a"
        print(f"Interferograms : {info['num_pairs']} pairs, {info['num_dates']} dates ({dr_str})")
        gs = info["grid_shape"]
        print(f"Grid           : {gs[0]} x {gs[1]} ({info['crs']})")
        if info.get("burst_id") is not None:
            print(
                f"Job context    : burst {info['burst_id']}, {info['sub_swath']}, "
                f"{info['polarization']}, looks {info['n_rg_looks']}x{info['n_az_looks']}"
            )
        print(f"Job results    : {len(info['job_results_files'])} file(s)")
        if info.get("context_warning"):
            print(f"WARNING: {info['context_warning']}", file=sys.stderr)
    return EXIT_OK


def _cmd_doctor(args: argparse.Namespace) -> int:
    from skyinsar import api

    result = api.doctor(
        path=args.path,
        orbit_dir=args.orbit_dir,
        dem=args.dem,
        online=args.online,
        timeout=args.timeout,
    )
    if args.as_json:
        _emit_json(result, ok=bool(result["ok"]))
        return int(result["exit_code"])

    try:
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        _print_doctor_plain(result)
        return int(result["exit_code"])

    console = Console(
        no_color=_use_no_color(bool(getattr(args, "no_color", False))),
        width=None if sys.stdout.isatty() else 110,
    )
    styles = {"OK": "green", "WARN": "yellow", "FAIL": "red"}
    table = Table(show_header=True, header_style="bold")
    table.add_column("Status")
    table.add_column("Check")
    table.add_column("Details", overflow="fold")
    for row in result["checks"]:
        table.add_row(
            f"[{styles[row['status']]}]{row['status']}[/]", row["name"], row["message"]
        )
    console.print(table)
    for line in _doctor_hints(result):
        console.print(line, markup=False, soft_wrap=True)
    console.print(_doctor_summary(result), markup=False)
    return int(result["exit_code"])


def _doctor_hints(result: dict[str, Any]) -> list[str]:
    return [
        f"Hint ({r['name']}): {r['hint']}"
        for r in result["checks"]
        if r["status"] != "OK" and r["hint"]
    ]


def _doctor_summary(result: dict[str, Any]) -> str:
    c = result["counts"]
    summary = [f"{c['OK']} ok"]
    if c["WARN"]:
        summary.append(_plural(c["WARN"], "warning"))
    if c["FAIL"]:
        summary.append(_plural(c["FAIL"], "failure"))
    return ", ".join(summary)


def _print_doctor_plain(result: dict[str, Any]) -> None:
    """The doctor report without rich, for an environment where rich itself is missing."""
    for row in result["checks"]:
        print(f"{row['status']:<5} {row['name']}: {row['message']}")
    for line in _doctor_hints(result):
        print(line)
    print(_doctor_summary(result))


def _cmd_wizard(args: argparse.Namespace) -> int:
    from skyinsar.wizard import run_wizard

    return run_wizard(
        no_color=_use_no_color(bool(getattr(args, "no_color", False))),
        quiet=bool(getattr(args, "quiet", False)),
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _print_start_screen(parser: argparse.ArgumentParser, *, quiet: bool) -> None:
    """Bare ``skyinsar``: logo banner plus the command list on a terminal, plain help otherwise."""
    from skyinsar.banner import banner_allowed

    if not banner_allowed(quiet=quiet):
        parser.print_help(sys.stdout)
        return

    try:
        from rich.console import Console
    except ImportError:
        parser.print_help(sys.stdout)
        return

    from skyinsar.banner import show_banner

    console = Console(no_color=_use_no_color(False))
    show_banner(console, reserve=COMMAND_LIST.count("\n") + QUICK_START.count("\n") + 6)
    print()
    print(COMMAND_LIST)
    print()
    print(QUICK_START)
    print()
    print("More options: skyinsar COMMAND --help")


def main(args: list[str] | None = None) -> None:
    """Main CLI entry point."""
    argv = list(sys.argv[1:]) if args is None else list(args)

    parser = build_parser(show_all="--help-all" in argv)
    if not argv:
        _print_start_screen(parser, quiet=False)
        sys.exit(EXIT_OK)

    parsed = parser.parse_args(argv)
    quiet = bool(getattr(parsed, "quiet", False))
    verbose = bool(getattr(parsed, "verbose", False))
    debug = bool(getattr(parsed, "debug", False))
    _configure_logging(quiet=quiet, verbose=verbose, debug=debug)

    if parsed.command is None:
        _print_start_screen(parser, quiet=quiet)
        sys.exit(EXIT_OK)

    dispatch = {
        "search": _cmd_search,
        "submit": _cmd_submit,
        "status": _cmd_status,
        "download": _cmd_download,
        "build": lambda p: _cmd_build(p, verbose=verbose, raw_args=argv),
        "run": lambda p: _cmd_run(p, quiet=quiet),
        "info": _cmd_info,
        "doctor": _cmd_doctor,
        "wizard": _cmd_wizard,
    }

    try:
        code = dispatch[parsed.command](parsed)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        sys.exit(EXIT_INTERRUPT)
    except SystemExit:
        raise
    except SkyInsarError as exc:
        if debug:
            traceback.print_exc(file=sys.stderr)
        _report_error(exc, as_json=bool(getattr(parsed, "as_json", False)))
        sys.exit(exc.exit_code)
    except Exception as exc:
        if debug:
            traceback.print_exc(file=sys.stderr)
        kind = "OUTPUT-EXISTS" if isinstance(exc, FileExistsError) else "UNEXPECTED"
        as_json = bool(getattr(parsed, "as_json", False))
        sys.exit(_report_uncatalogued(exc, kind, as_json=as_json, debug=debug))

    if code != EXIT_OK:
        sys.exit(code)


if __name__ == "__main__":
    main()
