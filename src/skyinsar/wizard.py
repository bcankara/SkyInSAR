# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Burak Can Kara
"""
Interactive guided terminal wizard for SkyInSAR.

Uses ``questionary`` and ``rich`` via lazy imports inside :func:`run_wizard`
so non-interactive CLI commands incur zero import overhead. In non-TTY
environments :func:`run_wizard` exits immediately with status 2.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path
from typing import Any

from skyinsar.constants import (
    EXIT_ERROR,
    EXIT_EXISTS,
    EXIT_INTERRUPT,
    EXIT_OK,
    EXIT_USAGE,
)
from skyinsar.errors import coded
from skyinsar.selection import aoi_wkt as aoi_wkt_of
from skyinsar.selection import direction_label, manifest_paths, rank_bursts, resolve_aoi


def _fmt_margin(value: Any) -> str:
    return "n/a" if value is None else f"{value:.1f}"


def is_interactive_tty(
    stdin: Any = None,
    stdout: Any = None,
    environ: dict[str, str] | None = None,
) -> bool:
    """Return True when stdin/stdout are interactive terminals and TERM is usable."""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    env = os.environ if environ is None else environ

    try:
        if not (in_stream.isatty() and out_stream.isatty()):
            return False
    except (AttributeError, ValueError):
        return False

    term = str(env.get("TERM", "")).strip().lower()
    if term == "dumb":
        return False
    return True


def _ask(prompt: Any) -> Any:
    """Execute a questionary prompt and translate cancellation into KeyboardInterrupt."""
    answer = prompt.ask()
    if answer is None:
        raise KeyboardInterrupt
    return answer


def _wizard_build(questionary: Any, console: Any) -> int:
    from skyinsar.writer import build_stack

    raw_dir = _ask(questionary.path("Raw openEO GeoTIFF directory:", only_directories=True))
    out_dir = _ask(questionary.path("MintPy output directory:", default="./mintpy_out"))

    dem_mode = _ask(
        questionary.select(
            "Select DEM source:",
            choices=[
                questionary.Choice(
                    "Copernicus GLO-30 (automatic AWS download, EGM2008)",
                    value="glo30",
                ),
                questionary.Choice("Local DEM file, directory, or .zip archive", value="local"),
            ],
        )
    )
    if dem_mode == "glo30":
        dem_value = "glo30"
    else:
        dem_value = _ask(questionary.path("Path to local DEM file/directory/zip:"))

    offline = _ask(questionary.confirm("Run in --offline mode (cache only)?", default=False))
    overwrite = _ask(questionary.confirm("Overwrite existing outputs if present?", default=False))

    cmd_parts = [
        "skyinsar",
        "build",
        raw_dir,
        "--out",
        out_dir,
        "--dem",
        dem_value,
    ]
    if offline:
        cmd_parts.append("--offline")
    if overwrite:
        cmd_parts.append("--overwrite")

    console.print(f"\n[bold]Equivalent command:[/bold]\n  {shlex.join(cmd_parts)}\n")
    if not _ask(questionary.confirm("Run build now?", default=True)):
        return EXIT_OK

    try:
        result = build_stack(
            input_dir=raw_dir,
            output_dir=out_dir,
            dem=dem_value,
            overwrite=overwrite,
            offline=offline,
            command=cmd_parts,
        )
    except FileExistsError as exc:
        console.print(f"[red]ERROR:[/red] {exc}")
        return EXIT_EXISTS
    except Exception as exc:
        console.print(f"[red]ERROR:[/red] {exc}")
        return EXIT_ERROR

    rec = result["record"]
    console.print(
        f"[green]Done.[/green] {rec['num_pairs']} pairs, {rec['num_dates']} dates, "
        f"grid {rec['grid_shape'][0]}x{rec['grid_shape'][1]}"
    )
    console.print(f"Next step: skyinsar run {shlex.quote(str(out_dir))}")
    return EXIT_OK


def _wizard_search(questionary: Any, console: Any) -> int:
    from rich.table import Table

    from skyinsar import openeo_client as oc

    start = _ask(questionary.text("Start date (YYYY-MM-DD):"))
    end = _ask(questionary.text("End date (YYYY-MM-DD):"))
    bbox_str = _ask(questionary.text("Bounding box (west south east north):"))
    pol = _ask(questionary.select("Polarisation:", choices=["VV", "VH"], default="VV"))
    geojson_path = _ask(
        questionary.text("Optional GeoJSON export path (leave blank to skip):", default="")
    ).strip()

    try:
        bbox = [float(x) for x in bbox_str.replace(",", " ").split()]
        if len(bbox) != 4:
            raise ValueError("Expected 4 numbers: west south east north.")
        from skyinsar.api import check_period

        start, end = check_period(start, end)
        aoi_wkt = aoi_wkt_of(resolve_aoi(bbox=bbox))
    except ValueError as exc:
        console.print(f"[red]ERROR:[/red] {exc}")
        return EXIT_USAGE

    report: dict[str, Any] = {}
    records = oc.query_burst_acquisitions(start, end, pol, aoi_wkt, report=report)
    if report.get("complete") is False:
        if report.get("received_records", 0) >= report.get("expected_records", 0):
            found = "some time intervals returned fewer records than advertised"
        else:
            found = (
                f"{report.get('received_records')} of {report.get('expected_records')} records"
            )
        console.print(
            f"[yellow]Warning:[/yellow] the catalogue result is incomplete: {found}. "
            "Narrow the period or the area and search again."
        )
    bursts = rank_bursts(oc.extract_unique_bursts(records, aoi_wkt=aoi_wkt))

    table = Table(title=f"Sentinel-1 Bursts ({len(bursts)} unique / {len(records)} records)")
    columns = ("Rank", "Track", "Direction", "Swath", "BurstId", "Dates", "MaxGap", "Cov%",
               "Margin km")
    for col in columns:
        table.add_column(col)
    for b in bursts:
        cov = f"{b['coverage_pct']:.0f}%" if b.get("coverage_pct") is not None else "n/a"
        gap = b.get("max_gap_days")
        table.add_row(
            (f"{b['rank']} *" if b.get("best") else str(b["rank"])) if b["rank"] else "-",
            str(b["track"]),
            str(b["direction"]),
            str(b["swath"]),
            str(b["burst_id"]),
            str(b["date_count"]),
            "-" if gap is None else str(gap),
            cov,
            _fmt_margin(b.get("edge_margin_km")),
        )
    console.print(table)
    if geojson_path:
        saved = oc.export_bursts_geojson(geojson_path, bursts, aoi_wkt=aoi_wkt)
        console.print(f"GeoJSON written: {saved}")

    # Proposal + confirmation: per direction the top-ranked burst is preselected.
    chosen = _confirm_bursts(questionary, console, bursts)
    if chosen:
        # A submit with --track/--burst-id/--sub-swath sends the jobs without a prompt,
        # so the commands are printed as dry runs.
        console.print("\nDry-run commands (nothing is sent):")
        names = manifest_paths("jobs.json", [str(b["direction"]) for b in chosen])
        for b in chosen:
            parts = [
                "skyinsar", "submit", "--bbox", *(repr(v) for v in bbox),
                "--start", start, "--end", end,
                "--track", str(b["track"]), "--burst-id", str(b["burst_id"]),
                "--sub-swath", str(b["swath"]).upper(),
                "-m", str(names[direction_label(b["direction"])]),
                "--dry-run",
            ]
            if pol != "VV":
                parts += ["--polarisation", pol]
            console.print(f"  {shlex.join(parts)}", markup=False, highlight=False)
        console.print(
            "Remove --dry-run to submit (this spends CDSE credits).", markup=False
        )
    elif bursts:
        console.print("No burst can be suggested (needs an IW sub-swath and 2 or more dates).")
    return EXIT_OK


MAX_BURST_CHOICES = 4
_SKIP = "skip"


def _confirm_bursts(questionary: Any, console: Any, bursts: list[dict[str, Any]]) -> list[dict]:
    """Ask per orbit direction which burst to use; the top-ranked one is the default.

    Offers at most ``MAX_BURST_CHOICES`` ranked bursts per direction and a ``Skip`` entry.
    """
    chosen: list[dict[str, Any]] = []
    for direction in dict.fromkeys(str(b["direction"]) for b in bursts):
        ranked = [b for b in bursts if str(b["direction"]) == direction and b.get("rank")]
        if not ranked:
            continue
        ranked = ranked[:MAX_BURST_CHOICES]
        choices = []
        for b in ranked:
            gap = b.get("max_gap_days")
            label = (
                f"#{b['rank']}{' (suggested)' if b.get('best') else ''}  track {b['track']}  "
                f"{b['swath']}  burst {b['burst_id']}  {b['date_count']} dates  "
                f"gap {'-' if gap is None else gap} d  cov {b.get('coverage_pct') or 0:.0f}%  "
                f"margin {_fmt_margin(b.get('edge_margin_km'))} km"
            )
            choices.append(questionary.Choice(label, value=b))
        choices.append(questionary.Choice(f"Skip {direction}", value=_SKIP))
        pick = _ask(
            questionary.select(
                f"Burst for {direction} (the suggested one is preselected):",
                choices=choices,
                default=choices[0],
            )
        )
        if isinstance(pick, dict):
            chosen.append(pick)
    return chosen


def _wizard_status(questionary: Any, console: Any) -> int:
    from rich.table import Table

    from skyinsar import openeo_client as oc

    manifest = _ask(questionary.path("Path to jobs.json:"))
    if not Path(manifest).is_file():
        console.print(f"[red]ERROR:[/red] File not found: {manifest}")
        return EXIT_USAGE

    connection = oc.connect_and_auth()
    report = oc.get_jobs_status(connection, manifest)
    table = Table(title=f"Job Status ({manifest})")
    for col in ("Job ID", "Status", "Pairs", "Title"):
        table.add_column(col)
    for row in report["jobs"]:
        table.add_row(
            row["job_id"], row["status"], str(row["pairs_count"]), row["title"]
        )
    console.print(table)
    return int(report["exit_code"])


def _wizard_info(questionary: Any, console: Any) -> int:
    from skyinsar.cli import _inspect_path

    target = _ask(questionary.path("Path to inspect (raw folder, build folder, or jobs.json):"))
    try:
        info = _inspect_path(Path(target))
    except Exception as exc:
        console.print(f"[red]ERROR:[/red] {exc}")
        return EXIT_USAGE
    for key, val in info.items():
        console.print(f"  [bold]{key}[/bold]: {val}")
    return EXIT_OK


def run_wizard(*, no_color: bool = False, quiet: bool = False) -> int:
    """Launch the interactive terminal workflow and return an exit status."""
    if not is_interactive_tty():
        err = coded(
            "WIZARD-NO-TTY",
            "'skyinsar wizard' requires an interactive terminal (TTY). "
            "Use subcommands such as 'skyinsar build' or 'skyinsar search' in scripts.",
        )
        print(f"Error [{err.code}]: {err.message}", file=sys.stderr)
        print(f"Hint: {err.hint}", file=sys.stderr)
        return EXIT_USAGE

    # Lazy imports: questionary and rich are only loaded when the wizard actually runs.
    import questionary
    from rich.console import Console

    console = Console(stderr=True, no_color=no_color or bool(os.environ.get("NO_COLOR", "")))
    if quiet:
        console.print("[bold]SkyInSAR: guided mode[/bold]\n")
    else:
        from skyinsar.banner import show_banner, wait_for_key

        show_banner(console, reserve=4)
        console.print("\n[dim]Press any key to continue[/dim]")
        wait_for_key()
        console.print()

    try:
        action = _ask(
            questionary.select(
                "What would you like to do?",
                choices=[
                    questionary.Choice(
                        "Build MintPy HDF5 stack from raw openEO GeoTIFFs (build)",
                        value="build",
                    ),
                    questionary.Choice(
                        "Search Sentinel-1 bursts on CDSE (search)",
                        value="search",
                    ),
                    questionary.Choice(
                        "Check openEO job status (status)",
                        value="status",
                    ),
                    questionary.Choice(
                        "Inspect local directory or jobs.json (info)",
                        value="info",
                    ),
                    questionary.Choice("Exit", value="exit"),
                ],
            )
        )
        if action == "exit":
            return EXIT_OK
        if action == "build":
            return _wizard_build(questionary, console)
        if action == "search":
            return _wizard_search(questionary, console)
        if action == "status":
            return _wizard_status(questionary, console)
        if action == "info":
            return _wizard_info(questionary, console)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return EXIT_INTERRUPT

    return EXIT_OK
