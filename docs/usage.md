# Usage Guide

This guide covers global options, every `skyinsar` subcommand with examples and sample outputs, cache management, offline execution, and running MintPy on the generated stack.

## Global Options and Output Streams

```bash
skyinsar [GLOBAL_OPTIONS] COMMAND [ARGS...]
# or equivalently:
python -m skyinsar [GLOBAL_OPTIONS] COMMAND [ARGS...]
```

Global flags work either before or after a subcommand:

| Flag | Behaviour |
| :--- | :--- |
| `-q`, `--quiet` | Suppress non-error messages on `stderr` |
| `-v`, `--verbose` | Enable `INFO` logging for `skyinsar` and step timings / peak memory on `stderr` (third-party loggers remain capped at `WARNING`) |
| `--debug` | Enable `DEBUG` logging for `skyinsar` and full tracebacks on errors |
| `--no-color` | Disable ANSI colour output (also honours the `NO_COLOR` environment variable) |
| `--version` | Print version and exit `0` |
| `-h`, `--help` | Print help to `stdout` and exit `0`. Each command lists only its essential options |
| `--help-all` | Same as `--help`, but lists every option. All options work whether or not the short help shows them (for example `skyinsar submit --help-all`) |

**Stream separation:** command results (tables, summaries, and `--json` payloads) are always written to `stdout`. Logs, progress messages, OIDC device-code login prompts, and errors are written to `stderr`. You can safely pipe any `--json` command directly into `jq` or `python -m json.tool`.

**Login.** A stored CDSE login is used silently (`-v` prints `Using stored CDSE login.`). Otherwise the device-code login prints a short block on `stderr`:

```text
CDSE login: open this link and approve access
  https://identity.dataspace.copernicus.eu/auth/realms/CDSE/device?user_code=XXXX-XXXX
Waiting for approval...
Logged in.
```

**Start screen.** `skyinsar` with no command on an interactive terminal shows the logo and name, the version and the command list; `skyinsar wizard` shows the logo first and continues after a key press or 3 seconds. Nothing is drawn on a non-terminal, with `-q`, or when the terminal cannot print block characters (`NO_COLOR` keeps the logo but drops the colours).

---

## Cloud Commands (CDSE openEO)

### `skyinsar search`

Queries the public CDSE OData Bursts catalogue (`S1A`, `S1B`, `S1C`, `S1D`) for a date range and an area of interest, ranks the bursts and suggests one per orbit direction. No CDSE account is needed.

The area of interest is given by exactly one of:

| Option | Meaning |
| :--- | :--- |
| `--bbox WEST SOUTH EAST NORTH` | bounding box in WGS84 degrees |
| `--point LON LAT` | a single point; the coverage of a burst is `100%` when its footprint contains the point and `0%` otherwise |
| `--aoi FILE.geojson` | a Polygon or MultiPolygon in WGS84, as a bare geometry, a Feature or a FeatureCollection (several polygons are merged). Keep it simple (at most a few hundred vertices): it travels in the catalogue request URL |

```bash
skyinsar search \
    --start 2025-11-20 --end 2026-05-20 \
    --bbox MIN_LON MIN_LAT MAX_LON MAX_LAT \
    --polarisation VV \
    --geojson bursts.geojson
```

Example output (`stdout`, made-up numbers):

```text
4 bursts, 88 acquisitions
Best  Track Direction   Swath   BurstId  Dates MaxGap   Cov% Margin km
   *      1 ASCENDING   IW2      123456     22      6   100%       6.2
          2 ASCENDING   IW1      345678     22      6    97%       0.0
          1 ASCENDING   IW3      456789      9     36   100%      11.5
   *      2 DESCENDING  IW1      234567     22      6    94%       0.0
* suggested burst (best coverage, then edge margin, then shortest gap; see --help)
Next: skyinsar submit --bbox MIN_LON MIN_LAT MAX_LON MAX_LAT --start 2025-11-20 --end 2026-05-20 -m jobs.json
```

`Best` marks the suggested burst with `*` (plain text, no colour). `Dates` is the number of acquisition dates in the period and `MaxGap` is the largest gap in days between consecutive dates. `Margin km` is the edge margin: the shortest distance in km from the AOI boundary to the burst footprint boundary (0.0 when the AOI is not completely inside the footprint, `n/a` without a footprint). A burst that covers the AOI 100 % but with the AOI on its edge has a small margin; MintPy results degrade towards burst edges. The `Next:` line is a ready-to-paste `submit` command; `submit` suggests the burst again and asks before it sends anything.

**Ranking rule.** Bursts are ranked separately for `ASCENDING` and `DESCENDING`:

1. Coverage first, but coverages within `--coverage-tie` points of the best coverage of that direction count as tied (default `5`).
2. Among the tied bursts the larger edge margin wins; margins within 1 km of the best margin count as tied (`edge_margin_tie` of `rank_bursts`, adjustable in the Python API).
3. Among those the smaller `MaxGap` wins.
4. Then the burst with more dates wins.

The edge margin is computed in a local azimuthal equidistant projection centred on the AOI (metres on the WGS84 ellipsoid) from the footprints the catalogue returns; no land or sea information is used. The coverage criterion is not changed, so a burst whose coverage is below the tie window never wins on its margin.

Only IW1, IW2 and IW3 bursts with at least two dates are ranked. EW-mode records and single-date bursts are listed but never suggested. The defaults (`--coverage-tie 5`, `--min-coverage 90`) are proposals and adjustable: `--coverage-tie POINTS` widens or narrows the tie window, and `--min-coverage PERCENT` sets the coverage below which a suggested burst is flagged (see `submit`).

Pass `--json` for machine-readable output (`rank` is `null` and `best` is `false` for bursts that are not ranked):

```json
{
  "total_records": 88,
  "burst_count": 4,
  "aoi": {"type": "bbox", "bbox": [10.3, 44.8, 10.6, 45.0], "geometry": {"type": "Polygon", "coordinates": ["..."]}},
  "ranking": {"coverage_tie": 5.0, "min_coverage": 90.0},
  "bursts": [
    {
      "track": 1,
      "direction": "ASCENDING",
      "swath": "IW2",
      "burst_id": 123456,
      "count": 22,
      "platforms": ["S1A", "S1C"],
      "dates": ["2025-11-25", "2025-12-07", "..."],
      "date_count": 22,
      "coverage_pct": 100.0,
      "max_gap_days": 6,
      "rank": 1,
      "best": true,
      "low_coverage": false
    }
  ],
  "geojson": "bursts.geojson"
}
```

The `--geojson` export holds the AOI and one feature per burst footprint, with `rank`, `best`, `max_gap_days` and `coverage_pct` as properties, so it can be drawn on a map.

### `skyinsar submit`

Generates chronological SBAS pairs for a chosen or suggested burst, splits them into balanced batches (default max `6` pairs per job, never repeating a primary date within the same job), and submits CDSE openEO batch jobs using the published `sentinel1_sar_interferogram` process.

**Suggested burst with confirmation (no `--track`, `--burst-id`, `--sub-swath`).** Leave the three burst options out and `submit` runs the search, prints a compact block per suggested burst before anything is sent:

```bash
skyinsar submit \
    --start 2025-11-20 --end 2026-05-20 \
    --bbox MIN_LON MIN_LAT MAX_LON MAX_LAT \
    --manifest jobs.json
```

```text
Ascending: track 1, IW2, burst 123456 (coverage 100%, 22 dates, max gap 6 days)
41 pairs in 7 jobs -> jobs_asc.json
Descending: track 2, IW1, burst 234567 (coverage 94%, 22 dates, max gap 6 days)
38 pairs in 7 jobs -> jobs_dsc.json
Credits: about 293 (rough, range 190-366; 3.71 per pair, from built-in defaults; actual use can differ a lot)
All bursts: skyinsar search --bbox MIN_LON MIN_LAT MAX_LON MAX_LAT --start 2025-11-20 --end 2026-05-20
Submit? [y/N]
```

After you answer `y` the last line is `Submitted 14 jobs (79 pairs) -> jobs_asc.json` (one line per manifest). The `All bursts:` line appears only when a direction has more than one candidate. A burst below `--min-coverage` adds one `Warning:` line.

- `--direction ascending|descending|both` (default `both`) chooses the orbit direction(s). The pair and job counts come from the same code as the real submission, so they are exact.
- The prompt defaults to No. Without an interactive terminal and without `--yes`, nothing is submitted and the command stops with `SUBMIT-CONFIRM-REQUIRED` (use `--yes` or `--dry-run`).
- `--yes` skips the prompt, but it refuses (`SUBMIT-LOW-COVERAGE`) when a suggested burst covers less than `--min-coverage` percent (default `90`). Lower `--min-coverage` explicitly to accept it, or give the burst yourself with `--track`, `--burst-id` and `--sub-swath`.
- `--dry-run` shows the same blocks, writes the planned pairs and asks nothing.
- With more than one burst (`--direction both` and both directions have a suggestion) one manifest per direction is written: `-m jobs.json` becomes `jobs_asc.json` and `jobs_dsc.json`. With a single burst the path is used unchanged. The blocks print the exact paths, and an existing file needs `--overwrite`.
- `--credit-reference JOBS_JSON` (optional) points at an earlier manifest with recorded costs; the block then shows an approximate estimate calibrated on that file (see the credit estimate below). Without a reference the built-in default model gives a rougher estimate; `skyinsar status` shows the real credits when jobs finish.
- The manual path (all three burst options given) is unchanged: no search table, no prompt.

**Pair network plan (before anything is paid for).** `submit` (also with `--dry-run`) analyses the planned pair graph before it logs in. The regular rule pairs each date with the next `--connections` dates within `--max-temporal-baseline` days. If an acquisition gap is longer than that, the network would split into separate groups and the stack could not be inverted as one time series, so `submit` adds *bridge* pairs: one pair across each gap (the shortest temporal baseline available) plus, when one fits the limit, a second different pair across the same gap (so one failed pair does not split the stack), and one pair for every date that would otherwise have fewer than two pairs, never longer than `--max-bridge-days` (default `48`; the limit is exactly this value, `--max-temporal-baseline` does not raise it, and a warning is printed when it is below the baseline; four 12-day Sentinel-1 repeat cycles; beyond that decorrelation usually leaves little usable signal). A gap wider than the limit is left open and printed as a warning. `--no-bridge` turns bridging off. Perpendicular baselines are not considered here. Illustrative output:

```text
Network: 30 dates, 60 pairs (58 regular + 2 bridge), 1 group, pairs per date min 2 / median 4, longest 24 days
Credits: about 120 (rough, range 66-216; 2.00 per pair, from jobs_old.json; actual use can differ a lot)
```

- The credit estimate is approximate and always shown with a range (low-high). Its form is per job: a job costs `scale x (2.25 + pairs)`, so jobs with few pairs cost more per pair. The scale comes from `--credit-reference`, else from the most recent `jobs*.json` with recorded costs in the working directory or next to `--manifest` (superseded jobs and jobs without a cost are left out). With `--credits-per-pair N` the estimate is the flat `N x pairs`. With none of these, built-in default coefficients are used (calibrated on measured CDSE credit use of three 6-month Sentinel-1 burst stacks (2026); rough guide only) and the source reads `built-in defaults`. The range is 0.55-1.8 times the estimate when it rests on one reference or on `--credits-per-pair`, and 0.65-1.25 times with the defaults: the credits per pair differed by up to about 1.8 times between stacks of similar size, and that difference is not explained by the number of pairs, dates, period or sub-swath. A reference from the same area and settings gives the best estimate, and the range stays wide even then.
- `--max-credits N` stops before anything is submitted (`SUBMIT-OVER-BUDGET`, exit 2) when the estimate is higher. With several directions the total is compared. The point estimate is compared, not the upper end of the range.
- The plan is stored as `request.network_plan` in `jobs.json`: `num_dates`, `num_pairs`, `num_regular_pairs`, `num_bridge_pairs`, `bridge_pairs` (the pairs marked as bridges; each job also lists its own `bridge_pairs`), `components`, `min_degree`, `median_degree`, `dates_below_degree_2`, `longest_baseline_days`, `unbridged_gaps`, `credits_per_pair`, `credits_source` (`option`, `reference:<path>`, `manifest:<path>` or `default`), `credits_estimate`, `credits_low`, `credits_high` and `credits_model` (`per-job`, `per-pair` or `default`). It also holds `num_long_pairs`, `long_pairs`, `num_triplets` (number of closed triplets), the per-year table `yearly` and `warnings`. `request.pairs` holds regular, bridge and long pairs together.
- Two planning warnings are shown before any job is created (the second one is repeated at the confirmation prompt of a suggested burst): date thinning that leaves `--connections` unreachable within `--max-temporal-baseline`, and a planned network with more than one group (`build` would stop with `NETWORK-DISCONNECTED`; `--require-connected` stops `submit` itself).

The choice is recorded in the manifest under `request.selection`: `method` (`suggested` or `manual`), the ranking parameters, the candidate list with its metrics, the chosen burst, `confirmation` (`interactive`, `yes`, `dry-run`, `notebook` or `none`) and a timestamp. The manifest also keeps the area of interest (`request.aoi`: type and geometry), the period, polarisation, `connections`, `max_temporal_baseline`, `max_pairs_per_job`, looks, coherence windows, process id and namespace, and the `skyinsar_version`.

**Dry run (inspect dates, pairs, and job batches without logging in or submitting):**

```bash
skyinsar submit \
    --start 2025-11-20 --end 2026-05-20 \
    --bbox MIN_LON MIN_LAT MAX_LON MAX_LAT \
    --track TRACK --burst-id BURST_ID --sub-swath IW2 \
    --max-temporal-baseline 24 --connections 2 \
    --max-pairs-per-job 6 \
    --manifest jobs.json --dry-run
```

Example output (made-up acquisitions):

```text
15 dates, 27 pairs in 5 jobs (ascending) -> jobs.json
UDP parameters (InSAR_pairs per job): {"burst_id": 123456, "coherence_window_az": 2, "coherence_window_rg": 10, "n_az_looks": 1, "n_rg_looks": 4, "polarization": "VV", "sub_swath": "IW2"}
Network: 15 dates, 27 pairs (27 regular), 1 group, pairs per date min 2 / median 4, longest 24 days
  Year  Dates  Used  Regular  Bridge  Long  Pairs
  2025      4     4        8       0     0      8
  2026     11    11       19       0     0     19
Credits: about 101 (rough, range 66-127; 3.75 per pair, from built-in defaults; actual use can differ a lot)
Dry run: nothing submitted.
```

The manifest of a dry run holds the planned pairs and no jobs. Like a real submission, a dry run refuses an existing manifest (`MANIFEST-EXISTS`, exit `3`) unless `--overwrite` is given.

**Fresh submission** (remove `--dry-run`, add `--overwrite` if replacing an existing manifest):

```bash
skyinsar submit \
    --start 2025-11-20 --end 2026-05-20 \
    --bbox MIN_LON MIN_LAT MAX_LON MAX_LAT \
    --track TRACK --burst-id BURST_ID --sub-swath IW2 \
    --max-temporal-baseline 24 --connections 2 \
    --rlooks 4 --alooks 1 --coh-window-rg 10 --coh-window-az 2 \
    --manifest jobs.json
```

**Passing any UDP parameter.** SkyInSAR does not restrict the openEO process. SkyInSAR's values (`--rlooks 4`, `--alooks 1`, `--coh-window-rg 10`, `--coh-window-az 2`) are defaults; yours override them, and everything is recorded in `jobs.json`.

- `--udp-param NAME=VALUE` (repeatable) sets any parameter of the process. The value is parsed as JSON when possible (`8`, `[1,2]`, `{"west":10.3,...}`), else it is text. Names and basic types (JSON type and enum) are checked against the parameter list in the process JSON fetched from `--process-namespace`; when that cannot be fetched a warning is printed and the values are passed on unvalidated (`udp_params_validated: false`). The process currently lists `coherence_window_rg`, `coherence_window_az`, `n_rg_looks`, `n_az_looks`, `spatial_extent`, `temporal_extent` and `temporal_baseline` besides the four below.
- `InSAR_pairs`, `burst_id`, `sub_swath` and `polarization` are computed by SkyInSAR and cannot be set this way (`INPUT-CONFLICT`, with the flag to use). A parameter given by both its dedicated flag and `--udp-param` is also an `INPUT-CONFLICT`.
- `--udp-crop-aoi` passes the area's bounding box (`west`, `south`, `east`, `north`, EPSG:4326) as `spatial_extent`. It is off by default (nothing is passed, as before). It can shrink the outputs to the area; whether it changes the credits is unverified, and `build` has not been tested with cropped outputs. It cannot be combined with `--udp-param spatial_extent=...`.
- `--job-option NAME=VALUE` (repeatable, same value parsing) is sent as `create_job(job_options=...)`. The backend defines the names; they are not validated.
- `--dry-run` prints the effective parameters (`InSAR_pairs` differs per job and is omitted) and the job options.
- `request` in `jobs.json` records `udp_params_user` (exactly what you gave), `udp_crop_aoi`, `udp_params_effective` (what is sent, without `InSAR_pairs`), `udp_params_validated` and `job_options`; each job records `udp_params_effective` and `job_options`. `--resume` and `--retry` reuse the recorded values and refuse new ones. The Python API takes `udp_params` (dict or `["NAME=VALUE"]`), `udp_crop_aoi` and `job_options` in `skyinsar.submit`; `skyinsar.api.prepare_udp_options` runs the checks alone.

```bash
skyinsar submit ... --manifest jobs.json --dry-run     --udp-param n_rg_looks=8 --udp-param temporal_baseline=24     --udp-crop-aoi --job-option executor-memory=4G
```

```json
"request": {
  "udp_params_user": {"n_rg_looks": 8, "temporal_baseline": 24},
  "udp_crop_aoi": true,
  "udp_params_effective": {"burst_id": 123456, "polarization": "VV", "sub_swath": "IW2",
    "coherence_window_rg": 10, "coherence_window_az": 2, "n_rg_looks": 8, "n_az_looks": 1,
    "temporal_baseline": 24,
    "spatial_extent": {"west": 10.3, "south": 44.8, "east": 10.6, "north": 45.0, "crs": "EPSG:4326"}},
  "udp_params_validated": true,
  "job_options": {"executor-memory": "4G"}
}
```

**Process provenance.** The default process namespace is a file on a moving `main` branch (and the UDP points at a CWL workflow on another moving branch), so it cannot be pinned. Each submission therefore records a `process_provenance` block in `request` and in every job it creates: the namespace URL, the UTC fetch time, the SHA-256 of the UDP JSON bytes fetched from that URL, the latest commit (SHA and date, from the unauthenticated GitHub REST API) of the UDP file and of each `raw.githubusercontent.com` `.cwl` file named inside it, and the `openeo` and `skyinsar` versions. It is a record, not a pin, and the UDP is fetched a second time by the openEO client, so the hash is a best-effort witness. Any network failure is non-fatal: the value is `null`, a short `reason` is stored and a warning is logged. `skyinsar build` copies the distinct blocks of the `jobs.json` it finds into `process_provenance` (a list) in `skyinsar_build.json`.

```json
{
  "process_id": "sentinel1_sar_interferogram",
  "namespace": "https://raw.githubusercontent.com/ESA-APEx/apex_algorithms/refs/heads/main/algorithm_catalog/eurac/sentinel1_sar_interferogram/openeo_udp/sentinel1_sar_interferogram.json",
  "fetched_utc": "2026-12-03T09:15:02Z",
  "udp_sha256": "9f2c...e1",
  "udp_fetch_reason": null,
  "udp_commit": {"url": "https://raw.githubusercontent.com/ESA-APEx/apex_algorithms/refs/heads/main/...json", "commit_sha": "ab12...", "commit_date": "2026-11-20T10:00:00Z", "reason": null},
  "cwl": [{"url": "https://raw.githubusercontent.com/cloudinsar/s1-workflows/refs/heads/main/cwl/sar_interferogram.cwl", "commit_sha": null, "commit_date": null, "reason": "URLError: timed out"}],
  "skyinsar_version": "1.1.0",
  "openeo_version": "0.39.0"
}
```

Each job is recorded atomically in `jobs.json` with `started: false` immediately after creation and updated to `started: true` once `job.start()` succeeds, protecting against orphaned jobs on network interruptions.

**Recovering from interrupted or failed jobs:**

```bash
# Start any unstarted jobs and submit remaining pairs from an interrupted run:
skyinsar submit --resume jobs.json

# Re-submit failed/canceled jobs in smaller chunks (old entries kept with superseded_by):
skyinsar submit --retry jobs.json
```

`--resume` and `--retry` work from the manifest only. Options they would not use (`--dry-run`, `--max-credits`, `--overwrite`, period, area, burst, pairing, looks, ...) are refused with `INPUT-CONFLICT`; `--no-start`, `--start-delay`, `--auth-timeout`, `--wait-for-slot` and, for `--resume`, `--max-pairs-per-job` are accepted. `--resume` reads the status of each job recorded as not started and starts only those still `created`. `--retry` does not send pairs that another active job already holds (for example after a retry that failed half way).

`--resume` also reports jobs that had been started elsewhere, and unstarted jobs that have failed or were canceled (send those with `--retry`); with `--json` these are `already_started` and `not_started`, present only when not empty. `--max-pairs-per-job` cannot be combined with `--retry`.

When `--overwrite` (also together with `--dry-run`) replaces a manifest that lists jobs or cannot be read, a copy `jobs.json.bak-<time>` is kept first.

**Input checks.** Dates must be `YYYY-MM-DD` with start not after end, and longitudes and latitudes of `--bbox` and GeoJSON areas must be in range; otherwise the command stops with a coded error and exit `2`. GeoJSON areas and `jobs.json` files may start with a UTF-8 byte order mark. `--long-tolerance` needs `--long-baselines`. Network errors of the openEO client (including HTTP 429/502/503/504) count as temporary; job creation is repeated after a connect timeout and after HTTP 429 or 5xx answers, but not after other network errors (after a 5xx answer the server may already hold the job, so an unstarted duplicate that is not in `jobs.json` can remain), and a job start only while the job is still `created`.

Key options: `--bbox` / `--point` / `--aoi` (exactly one), `--direction`, `--yes`, `--min-coverage` (`90`), `--coverage-tie` (`5`), `--credit-reference`, `--credits-per-pair`, `--max-credits`, `--no-bridge`, `--max-bridge-days` (default `48` days), `--months 4,5,6` (only these calendar months), `--min-interval DAYS` or `--date-step N` (thin the dates before pairing; not together; see the note on thinning below), `--long-baselines 90,365` with the required `--long-tolerance DAYS` (extra long pairs), `--require-connected` (stop if the network has more than one group), `--max-temporal-baseline` (default `24` days), `--connections` (default `2`), `--max-pairs-per-job` (default `6`), `--rlooks` (`4`), `--alooks` (`1`), `--coh-window-rg` (`10`), `--coh-window-az` (`2`), `--udp-param`, `--udp-crop-aoi`, `--job-option`, `--start-delay` (`5.0` s), `--auth-timeout` (`600.0` s), `--no-start`, `--overwrite`, `--json`.

**Thinning and the temporal baseline.** `--min-interval` and `--date-step` do not change `--max-temporal-baseline` (`24` days). When the thinned dates are too far apart for `--connections` pairs per date within that limit, the plan warns and the network has few or no closed triplets (`num_triplets` in `network_plan`), so loop closure cannot check the pairs. Raising `--max-temporal-baseline` to about spacing times `--connections` (for example 96 days for 48-day spacing) restores them and adds pairs and credits. Above `48` days the plan also notes that `--max-bridge-days` is below the baseline; raise it too if bridge pairs should reach as far.

### The limit of jobs at the same time

The server lets one account have only a limited number of jobs queued or running. On CDSE the limit is set per account and is named only when the server refuses to start a job (for example `concurrent job limit (30) is reached`). Creating jobs is not limited, only starting them.

By default `submit` (also `--resume` and `--retry`) stops at the refusal with `SUBMIT-JOB-LIMIT` and exit code `1`. The message tells how many jobs were started, how many are created but not started and how many pairs have no job yet. When places are free again, continue:

```bash
skyinsar submit --resume jobs.json
```

After a stopped `--retry`, run `--resume` first (it starts the replacements already created) and then `--retry` for the other failed jobs. With two orbit directions, a direction that was not reached has no manifest; the command names it and the options that submit it, also after Ctrl+C.

To wait for free places instead and send the remaining jobs:

```bash
skyinsar submit --resume jobs.json --wait-for-slot
```

- The refused job is tried again every 120 s, for as long as it takes. A job started elsewhere meanwhile is not started again; if it was canceled, the run ends with `JOB-FAILED`.
- Ctrl+C is safe: the job ids are in the manifest and `--resume` continues.
- `--wait-for-slot` cannot be combined with `--no-start` (`INPUT-CONFLICT`). The automatic retry of `download --wait` does not wait.
- `skyinsar status` may be run during the wait.

`--wait-for-slot` is listed by `skyinsar submit --help-all`; in Python it is `skyinsar.submit(..., wait_for_slot=True)`.

**Warning before submitting.** A named limit is recorded in the manifest as `request.job_limit` (`max_concurrent`, `seen`). Later fresh submissions, dry runs and `--resume` use the newest record found in the manifest or in a `jobs*.json` of the working directory or the manifest's folder, and warn when the jobs to start, plus those already queued or running, will not fit. Without a record there is no warning.

**One submission per manifest.** While a fresh submission, `--resume` or `--retry` works on a manifest, a second one (or a dry run that would overwrite it) of the same user on the same computer is refused with `MANIFEST-BUSY`, so that the same pairs are not created and paid for twice. The lock is a small file in `~/.cache/skyinsar/locks` and is released when the process ends. It does not reach across computers (nor between Windows and WSL).

The codes are listed in [errors.md](errors.md).

### `skyinsar status`

Status check for all active (non-superseded) jobs in `jobs.json`. Jobs on the server are not changed; the credits and usage the server reports are recorded in `jobs.json`. With `--wait`, progress goes to `stderr`, and jobs that were never started (`started: false` and still `created`) are not waited for: start them with `skyinsar submit --resume jobs.json`; the command then ends with exit `4`.

```bash
skyinsar status jobs.json
skyinsar status jobs.json --logs
skyinsar status jobs.json --wait --poll-seconds 60 --timeout 3600
skyinsar status jobs.json --json
```

Example output:

```text
5 jobs: 3 finished, 2 pending
Job ID                                 Status     Pairs Part
j-251201a1b2c3d4e5f6                   finished       6 Part01
j-251201b2c3d4e5f6a1                   running        6 Part02
...
Credits: reported when jobs finish
```

Counts that are zero are left out, and so are the `Credits` column (until a job reports costs) and the `Part` column (when titles are empty). When every job has finished and the backend still reports no costs, the last line is `Credits: not reported by the backend`.

Exit codes of `status`:
- `0` when all active jobs are `finished`
- `4` when no job has failed, but at least one job is still `created` / `queued` / `running`
- `1` when any active job is `error` or `canceled`

### `skyinsar download`

Downloads all finished active job outputs into `--out`. Safe to re-run: valid existing GeoTIFFs are skipped, every file is written via a PID-tagged `.part` file + `os.replace`, and each job's STAC metadata is saved separately as `job-results_<job_id>.json`.

```bash
skyinsar download jobs.json --out ./raw --wait
```

Example output:

```text
Downloaded 29 files -> ./raw
```

With `--wait`, jobs that were never started are not waited for (same message and exit `4` as `status --wait`). Progress goes to `stderr`. SkyInSAR asks the server for the state of all pending jobs with one request per polling round (`GET /jobs`; jobs missing from that listing are asked for individually), so several parallel `--wait` runs stay clear of HTTP 429. The line shows the number of jobs per state, for example `Jobs: 3 queued, 2 running, 6 finished (of 11) - waiting 1 h 32 min`. It is printed when the counts change and at least every 10 minutes otherwise, so a long queue is visibly alive; if every pending job has been queued for more than 60 minutes, a note says once that the queue is on the CDSE server and nothing is wrong locally. A polling round that keeps failing with HTTP 429, 5xx or a network error is logged as a warning and tried again after the poll interval (`--timeout` still applies); authentication errors and 404 stop the command as before. Through the Python API, `on_poll` receives a `JobProgress` (`counts`, `done`, `total`, `elapsed`) instead of `(finished, total)`.

**Automatic retry.** With `--wait`, a job that fails on the server (`error`) is re-submitted once, unattended: its pairs go out again as smaller jobs (the old entry gets `superseded_by`; the new ones get `auto_retry`, `retry_attempt`, `retry_reason`, `retry_at` in `jobs.json`, so the limit holds across restarts), and the replacements are waited for and downloaded. A `canceled` job is re-submitted only when its error log names a backend cause (timeout, no space left, remote process failure); otherwise it may have been canceled on purpose and is only reported, and `skyinsar submit --retry jobs.json` sends it again. One line per decision is printed, for example `Job Part1 failed on the server (No space left on device); re-submitting its 6 pairs as 2 smaller jobs (automatic retry 1 of 1).` Nothing is retried when the error log shows missing credits, an authentication or authorization failure (401/403) or invalid process parameters, or when the estimated cost of the automatic retries would exceed 25 % of the submission's credits (estimated from the credits per pair of the finished jobs; without credit data the single attempt is allowed). Set `--max-retries N` or `--no-retry` (shown by `--help-all`) to change or turn this off. If the replacements fail too, the command ends with `JOB-FAILED`; run `skyinsar submit --retry jobs.json` to try again by hand. The JSON summary lists the retries under `auto_retries`.

---

## Local Commands (MintPy)

### `skyinsar build`

Builds MintPy inputs directly from raw 3-band openEO GeoTIFFs:

```bash
# Automatic Copernicus GLO-30 DEM download (EGM2008):
skyinsar build ./raw --out ./out --dem glo30 -v

# Local DEM file, tile directory, or .zip archive:
skyinsar build ./raw --out ./out --dem ./dem_tiles/

# Fully offline build (zero network calls; uses cached orbits, DEM, and acquisitions):
skyinsar build ./raw --out ./out --dem ./dem.tif --orbit-dir ./orbits --offline
```

Example output (`stdout`, made-up numbers). Summary lines of the quality check (not shown) come before the reference point line. Run `skyinsar search` first: its `Track` and `BurstId` columns give the `--track` and `--burst-id` values for `skyinsar submit`.

```text
Built 29 pairs, 16 dates, grid 640x920 -> ./out
Reference point: auto (MintPy chooses; printed after 'skyinsar run').
Next: skyinsar run ./out
```

With `-v`, step timings and peak memory are also printed to `stderr`:

```text
Step timings (s):
  discover_pairs            : 0.0021 s
  compute_grid              : 0.0412 s
  acquisitions              : 0.0014 s
  orbits                    : 0.1850 s
  dem                       : 0.3420 s
  ifgram_stack              : 1.4210 s
  dem_check                 : 0.0043 s
  geometry                  : 1.8940 s
  write_geometry_and_commit : 0.2130 s
  config                    : 0.0011 s
  total                     : 4.1051 s
Peak memory (ru_maxrss): 184.20 MiB
```

Key options for `build`:

| Option | Description |
| :--- | :--- |
| `input_dir` | Directory containing raw 3-band CDSE openEO GeoTIFFs |
| `-o`, `--out` | Output MintPy working directory (must differ from `input_dir`) |
| `--dem` | Required: local DEM file / directory / `.zip`, or `glo30` |
| `--dem-datum` | Override `DEM_VERTICAL_DATUM` attribute (e.g. `EGM2008`, `EGM96`, `ellipsoid`) |
| `--orbit-dir` | Explicit directory for Sentinel-1 `.EOF` orbit files (default: XDG cache) |
| `--cache-dir` | Override root cache directory for orbits, DEMs, and catalogue |
| `--no-quality` | Skip the quality report (`quality.json`, `quality.csv`). With `--overwrite`, the quality files of the earlier build are deleted (a warning names a file that cannot be deleted) |
| `--drop-min-coherence X` | Screening, off by default: set `dropIfgram = False` for pairs with mean coherence below `X` |
| `--drop-max-closure-frac Y` | Screening, off by default: set `dropIfgram = False` for pairs whose closure fraction (the minimum `frac_off_mode` over their triplets) is above `Y`. `X` and `Y` must be fractions in [0, 1] (not percent) |
| `--loop-rms-threshold RAD` | Loop-closure RMS from which a triplet is bad in the quality report (default `1.5` rad). Changes the suggestion, not the data |
| `--loop-coh-min C` | Coherence a pixel needs in all three interferograms to enter the loop RMS (0 to 1, default `0.5`) |
| `--max-dem-nan-fraction F` | Stop when more than this share of the pixels with valid phase has no DEM height (0 to 1, default `0.05`) |
| `--burst-id`, `--sub-swath`, `--polarisation` | Explicit overrides when `job-results*.json` is absent |
| `--ref-date` | Reference date `YYYYMMDD` for geometry/baselines (default: earliest date) |
| `--ref-lalo LAT LON` | MintPy reference point, written as `mintpy.reference.lalo` (default `auto`: MintPy picks a random pixel with coherence above 0.85). The point must lie on the stack grid (`REF-OUTSIDE-GRID`, exit `2`) and its pixel must have valid phase in **all** the interferograms used (the pairs kept in the network), which is MintPy's own rule (`reference_point.py`: temporal average of `unwrapPhase` not NaN and not 0, error "reference y/x have nan value in some dataset"). SkyInSAR stores no-data as 0, so MintPy's temporal average alone would only catch a pixel with no data in any pair; `build` therefore checks every pair (`REF-INVALID-PIXEL`, exit `1`, message e.g. "valid in 58 of 60 interferograms; MintPy requires all"). The pixel, its valid pair count and the mode are recorded as `reference` in `skyinsar_build.json` |
| `--min-unw-ratio R` | Valid-interferogram count rule, **off by default** (`0`). A pixel is kept only if its number of interferograms with valid unwrapped phase is greater than `int(R x number of acquisition dates)`; other pixels are set to no-data (`0`) in `unwrapPhase` and `coherence` of all pairs. Only pairs kept in the network (`dropIfgram` True) and the dates of those pairs are counted. Definition and example values: Morishita et al. 2020, Remote Sensing 12(3):424, doi:10.3390/rs12030424 (R = 1.0 for the inversion and 1.5 for the mask, C-band); no universal threshold exists, so SkyInSAR applies none unless asked. A value that would set every pixel with data to no-data stops the build (`USAGE-INVALID`). Rule, `R`, `n_dates`, threshold count, `pixels_with_data`, `pixels_set_to_nodata` and the source are recorded as `unw_count_mask` in `skyinsar_build.json` |
| `--mintpy-opt KEY=VALUE` | Set any MintPy option in `mintpy.cfg` (repeatable; the `mintpy.` prefix is optional). The value replaces SkyInSAR's line for the same key, so each key appears once; keys SkyInSAR does not write are appended under "Custom Options". Keys are checked against `defaults/smallbaselineApp.cfg` of the installed MintPy (unknown key: `USAGE-INVALID` with close matches; accepted with a warning when MintPy is not importable); values are not checked, except as described under **MintPy options and `build`** below. Recorded as `mintpy_options_user` and `mintpy_options_effective` in `skyinsar_build.json`. Examples: `--mintpy-opt mintpy.networkInversion.minRedundancy=2`, `--mintpy-opt networkInversion.minTempCoh=0.8` |
| `--overwrite` | Replace existing HDF5 files and `mintpy.cfg` (otherwise exit `3`) |
| `--offline` | Forbid all network calls; fail if any required cache entry is missing |
| `--manifest` | `jobs.json` for the network check (default: the one next to `input_dir` or in its parent) |
| `--drop-disconnected` | Keep only the largest group of dates if the interferograms fall apart (see below) |
| `--json` | Emit structured build summary as JSON to `stdout` |

**MintPy options and `build`.**

- `network.excludeDate12` is merged with the pairs dropped by `--drop-min-coherence` / `--drop-max-closure-frac` (bracketed and `#`-commented values are read as MintPy reads them); a warning is logged when the merged list disconnects the network. A malformed pair stops the build when screening dropped pairs.
- A `reference.lalo` or `reference.yx` that contradicts `--ref-lalo` stops the build with `INPUT-CONFLICT`.
- `build` warns that `mintpy.subset.*` and `mintpy.load.*` options have no effect (the inputs are pre-built) and that `unwrapError.method` cannot run on the built stack.
- MintPy's words for auto and off (`auto`, `def`, `default`, `no`, `n`, `off`, `false`, `none`) count as unset in these checks.

**Grid, looks and DEM notes.** When the common grid is smaller than the largest interferogram, `build` prints `Common area: <percent>% of the largest interferogram (limited by <files>)`. When no `job-results*.json` gives the looks, `build` warns that it assumes 4 x 1. The DEM mosaic bounds are snapped to the source pixel lattice. A DEM without a nodata value keeps 0 m as a real height; for an untagged local DEM a warning reports the share of 0 m pixels, so set a nodata tag if 0 means void. `skyinsar_build.json` records `common_area`, `rlooks`, `alooks`, `looks_source`, `max_dem_nan_fraction`, and `mintpy_option_warnings` (only when there are any); `quality.json` records `thresholds.max_dem_nan_fraction`, and `loop_closure.user_set` when a loop threshold differs from the default.

**Orbits.** `POEORB` files are searched by month; for acquisitions older than 60 days the whole `POEORB` listing of the platform is searched when the month finds nothing (files for dates before mid-January 2021 carry a later production date). `RESORB` files are also searched in the month after the acquisition.

**Network check.** `build` compares the downloaded pairs with the pairs of the active jobs in `jobs.json` and warns about: dates without any interferogram (they are not in the stack, so the time series starts, ends or skips there; for example `2025-01-01 has no interferograms; the time series starts at 2025-01-13.`), missing pairs, and dates with only one interferogram (no redundancy). Without a `jobs.json` only the single-pair dates and the connectivity are checked. If the pairs form more than one connected group of dates, one time series cannot be built and the build stops with `NETWORK-DISCONNECTED`, naming each group; re-submit the failed jobs with `skyinsar submit --retry jobs.json`, or pass `--drop-disconnected` to keep only the largest group (ties: more pairs, then the later group). The dropped dates are named in a warning. The summary (counts, missing pairs, groups, dropped dates, warnings) is written to `network` in `skyinsar_build.json` and in the `--json` output.

**Quality report.** Unless `--no-quality` is given, `build` reads the GeoTIFFs once more (row chunks, no network, no extra CDSE credits) and writes `quality.json` and `quality.csv` next to `mintpy.cfg`; a few summary lines are printed and the summary is stored as `quality` in `skyinsar_build.json`. Validity comes from the NaN/NoData values of the GeoTIFFs before any fill, never from `== 0`.

Per pair: `valid_fraction` (finite unwrapped pixels over the common grid), `coh_mean` / `coh_median` over valid pixels, the wrapped/unwrapped congruence (`cong_rms`, the RMS in rad of `r = wrap(unw - wrapped)`, plus `cong_median_abs` and `cong_p95_abs`, the median and the 95th percentile of `|r|` in rad, taken from a 2000-bin histogram over `[0, pi]`; all near 0 for an ideal unwrapping, larger when geocoding smeared the wrapped phase; no pixel is classified as good or bad) and `jump_frac` (share of valid neighbouring pixels, row and column differences, with `|dunw| > pi`).

Per triplet `(d1,d2), (d2,d3), (d1,d3)` present in the pair network: the closure `c = unw12 + unw23 - unw13` on pixels valid in all three, with `median_abs_closure`, `frac_nonzero` (share with `round(c / 2 pi) != 0`, an integer unwrapping ambiguity), `modal_k` (the dominant integer, found over the whole range of cycles without clipping) and `frac_off_mode` (share of pixels that differ from `modal_k`); `median_abs_closure` is the median of `|c - 2 pi modal_k|`, `k_min` / `k_max` give the range of cycles seen. Every unwrapped interferogram is only defined up to a constant multiple of 2 pi, so a scene-wide offset (`modal_k != 0`, `frac_nonzero` near 1) is not an unwrapping error inside the scene; no triplet is labelled pass or fail from these numbers. Per pair the CSV and JSON give `n_triplets` and `closure_frac`: the minimum `frac_off_mode` over the triplets the pair belongs to, so a pair is only affected when every triplet containing it is; a pair in no triplet has `null` and is never dropped for closure. Closure cannot say which pair of a triplet carries the error: a pair seen in only one triplet is indistinguishable from the other two pairs of that triplet (ties go to the lower coherence).

**Suspect acquisition dates (triplet loop-closure rule, a suggestion only).** Following Morishita et al. 2020 (Remote Sensing 12(3):424, doi:10.3390/rs12030424) each triplet gets `loop_rms_rad`: the RMS of `c - 2 pi * round(median(c) / 2 pi)`, with `c = unw12 + unw23 - unw13`, over the pixels that are valid in all three interferograms and have coherence >= 0.5 in all three (`LOOP_CLOSURE_COH_MIN`, adjustable with `--loop-coh-min`; Morishita et al. 2020, Sec. 2.2, mask the interferograms where the phase noise coherence estimate is below 0.5). `loop_px_frac` in `triplets` is the share of the all-valid pixels that passed this mask; a triplet with no such pixel has no RMS and is bad. There is no bias removal and no reference point; the median cycle comes from per-cycle counts of the same pixels and the RMS from running sums, so memory stays bounded. A loop is bad when `loop_rms_rad >= 1.5` rad (`LOOP_CLOSURE_THRE_RAD`, the threshold of Morishita et al. 2020, adjustable with `--loop-rms-threshold`; `loop_bad` in `triplets`). A pair gets `loop_status` (CSV and JSON): `bad` if it lies in at least one bad loop and in no good loop, `good` if it lies in a good loop, `no_loop` if it lies in no loop (those are kept). A date is **suspect** when every interferogram that touches it is `bad` (`no_loop` pairs count as kept). `quality.json` holds a `loop_closure` block (`rule`, `source`, `loop_thre_rad`, `coh_min`, `num_bad_loops`, `bad_pairs`, `suspect_dates`, `all_dates_fail`) and `thresholds.loop_rms_rad` / `thresholds.loop_coh_min`; `skyinsar_build.json` stores `quality.loop_closure`. When `suspect_dates` is not empty, `build` prints a warning such as

```
WARNING: Suspect acquisition date: 20250130 - all of its interferograms fail the triplet loop-closure check (RMS >= 1.5 rad). The acquisition may be corrupted. Dates at the start or end of the stack enter only one loop, so a single bad loop is enough to make them suspect; the evidence for such dates is weaker than for dates in several loops. To leave it out: --mintpy-opt network.excludeDate=20250130
```

When every date of the stack is suspect, no date is listed: `suspect_dates` is empty, `all_dates_fail` is `true`, and `build` prints instead

```
WARNING: The triplet loop-closure check fails for every acquisition date (RMS >= 1.5 rad on pixels with coherence >= 0.5 in all loops). This points to unwrapping errors throughout the stack rather than a corrupted acquisition, so no date is suggested for exclusion. Inspect numTriNonzeroIntAmbiguity.h5 after the MintPy run.
```

Nothing is removed automatically; the screening options below are unchanged and independent. Only the first, reference-free closure pass is applied (no repeat with a reference area, which `build` does not have at this point), and the interferograms are those of the build, without any prior filtering. A closure error that is the same on every pair of a date cancels in the loops, so the check finds dates whose pairs carry different errors. Dates at the start or end of the stack enter only one loop, so a single bad loop is enough to make them suspect; the evidence for such dates is weaker than for dates in several loops.

```json
{"version": 1, "grid_shape": [L, W], "thresholds": {...},
 "pairs": [{"date1": "...", "date2": "...", "valid_fraction": 0.07, "coh_mean": 0.48,
            "coh_median": 0.45, "cong_rms": 0.67, "cong_median_abs": 0.30, "cong_p95_abs": 1.20,
            "jump_frac": 0.007, "n_triplets": 2, "closure_frac": 0.1,
            "dropped": false, "drop_reason": null}],
 "triplets": [{"dates": ["...", "...", "..."], "valid_pixels": 600000,
               "median_abs_closure": 0.21, "frac_nonzero": 0.078, "modal_k": 0,
               "frac_off_mode": 0.078}],
 "screening": {"enabled": false, "dropped": [], "kept_for_connectivity": []}}
```

By default every pair is kept and the report is informational. `--drop-min-coherence X` and `--drop-max-closure-frac Y` set `dropIfgram = False` in `ifgramStack.h5` for pairs that exceed the value you give (the data stay in the file); pairs are tried worst first and a pair is never dropped if the remaining pairs would no longer form one connected network covering every date (those pairs are listed in `screening.kept_for_connectivity`). Dropped pairs and reasons are in `screening.dropped`, and they are also written to `mintpy.cfg` as `mintpy.network.excludeDate12 = YYYYMMDD_YYYYMMDD,...` because MintPy's `modify_network` step otherwise resets `dropIfgram` to all True when the template names no drop option. Limitations: the thresholds are static (closure is not re-evaluated after a drop), the median values come from histograms (error below 5e-4 for coherence, 0.01 rad for closure), and in `ifgramStack.h5` NaN/NoData pixels are stored as `0.0` as MintPy expects, so inside MintPy a genuine `0.0` phase cannot be told from NoData (the quality metrics and the DEM NaN guard mask do count it as valid).

### `skyinsar run`

Runs MintPy's `smallbaselineApp` on a directory produced by `skyinsar build` (it must contain `mintpy.cfg` and `inputs/`). MintPy is started as `<python> -m mintpy.cli.smallbaselineApp mintpy.cfg` with the same Python interpreter that runs `skyinsar` and the build directory as working directory. Output is streamed to the console and appended to `<build_dir>/skyinsar_run.log`.

```bash
skyinsar run ./out                                   # all MintPy steps
skyinsar run ./out --start load_data --end velocity  # a step range
skyinsar run ./out --dostep velocity                 # a single step
skyinsar run ./out --dry-run                         # print the command only
```

| Option | Description |
| :--- | :--- |
| `build_dir` | Directory produced by `skyinsar build` |
| `--start STEP`, `--end STEP` | First and last MintPy step (MintPy `--start` / `--end`) |
| `--dostep STEP` | Run one step (MintPy `--dostep`); cannot be combined with `--start` / `--end` |
| `--dry-run` | Print the MintPy command and exit without running it |
| `--json` | Emit a run summary as JSON to `stdout`; MintPy output then goes to `stderr` |
| `-q`, `--quiet` | Do not echo MintPy output (it is still written to the log file) |

When `inputs/ifgramStack.h5` and `inputs/geometryGeo.h5` exist and neither `--start` nor `--dostep` is given, MintPy is started at `modify_network` (`--start modify_network`): the inputs are pre-built, so `load_data` has nothing to load and would only print the warnings "No reqired height data files found" and "No data files found for the required dataset". An explicit `--start load_data` still runs it. After a successful run the reference point MintPy used (`REF_LAT` / `REF_LON` of `velocity.h5`, or of `inputs/ifgramStack.h5`) is printed as `Reference point used by MintPy: ...` and returned as `reference` in the API and `--json` result.

When `mintpy.cfg` sets `unwrapError.method` and `inputs/ifgramStack.h5` has no `connectComponent` dataset (stacks from `skyinsar build` have none), `run` stops before MintPy starts (`USAGE-INVALID`, exit `2`), unless the chosen steps do not reach that correction.

MintPy must be installed in the same environment: `pip install "skyinsar[mintpy]"` or a conda environment (`conda install -c conda-forge mintpy`). Exit codes: `2` when `build_dir` or `mintpy.cfg` is missing or the options conflict, `1` when MintPy is not installed or exits with an error, `130` on `Ctrl-C` (the MintPy process is terminated). MintPy runs with the non-interactive `Agg` plotting backend.

### `skyinsar info`

Auto-detects whether `path` is a raw openEO directory, a MintPy build output directory, or a `jobs.json` manifest (or a directory containing one) and prints a concise summary:

```bash
skyinsar info ./raw
skyinsar info ./out
skyinsar info ./jobs.json --json
```

Example output for a build output directory:

```text
Type           : MintPy build output (/data/work/out)
Stack          : 29 pairs, 16 dates (20250101 -> 20250601)
Grid           : 640 x 920 (EPSG:4326)
Sensor / Pass  : Sen (S1A,S1C), ASCENDING
DEM datum      : EGM2008
Geometry layers: azimuthAngle, height, incidenceAngle, slantRangeDistance
Files          : mintpy.cfg=yes, skyinsar_build.json=yes
```

### `skyinsar doctor`

Read-only check of Python, packages, MintPy, the cache and free disk space (offline by default). `--path DIR` sets the directory whose disk space is checked, `--orbit-dir DIR` and `--dem SRC` add checks for an orbit directory and a DEM, `--online` also connects to the CDSE openEO endpoint and tests the stored login (`--timeout`), `--json` prints the checks to stdout. Exit `0` when nothing failed.

```bash
skyinsar doctor
skyinsar doctor --online --json
```

---

## Interactive Workflow

### `skyinsar wizard`

Launches a guided terminal workflow powered by `questionary` and `rich` covering `build`, `search`, `status`, and `info`. Before running `build`, the wizard prints the equivalent CLI command so you can reproduce or script it later.

```bash
skyinsar wizard
```

If invoked without an interactive terminal (e.g., inside a CI job, pipe, or `TERM=dumb`), `skyinsar wizard` prints an error to `stderr` and exits immediately with code `2`.

---

## Python API

Every workflow step is also available as a keyword-argument function, so a notebook or script does not need the command line. The functions return plain dictionaries (the same structure as the `--json` output), print nothing beyond `logging`, and raise exceptions instead of exiting. A ready-to-run notebook is in `examples/skyinsar_colab.ipynb`. It writes its dry run to `plan.json`, submits only after you set `CONFIRM_SUBMIT = True`, submits nothing when `jobs.json` already lists jobs or (without that file) when the account already has SkyInSAR jobs of the same track, and stops before download and build unless every planned pair has a job and every job finished.

```python
import skyinsar

# Cloud steps (CDSE account needed for connect/submit/status/download)
found = skyinsar.search(bbox=(MIN_LON, MIN_LAT, MAX_LON, MAX_LAT), start="2025-11-20", end="2026-05-20")
conn = skyinsar.connect()          # device-code login; reuse the connection below
burst = next(b for b in found["bursts"] if b["best"])   # suggested burst; edit to choose another
skyinsar.submit(manifest="jobs.json", start="2025-11-20", end="2026-05-20",
                bbox=(MIN_LON, MIN_LAT, MAX_LON, MAX_LAT), track=burst["track"],
                burst_id=burst["burst_id"], sub_swath=burst["swath"], connection=conn,
                selection=skyinsar.build_selection(found, burst, confirmation="notebook"))
report = skyinsar.status("jobs.json", connection=conn)       # report["exit_code"] == 4: pending
skyinsar.download("jobs.json", "raw", connection=conn)

# Local steps
skyinsar.build("raw", "out", dem="glo30")
result = skyinsar.run_mintpy("out", end="velocity")           # result["velocity"] -> velocity.h5
```

| Function | CLI equivalent | Returns |
| :--- | :--- | :--- |
| `search(*, start, end, bbox=None, point=None, aoi=None, polarisation="VV", geojson=None, coverage_tie=5, min_coverage=90)` | `search` | `total_records`, `burst_count`, `aoi`, `ranking`, `bursts` (with `rank`, `best`, `max_gap_days`) |
| `rank_bursts(bursts, *, coverage_tie=5, min_coverage=90)` | ranking of `search` | the bursts sorted by direction and rank, with `rank`, `best`, `max_gap_days`, `low_coverage` |
| `suggest_submission(*, start, end, bbox/point/aoi, direction="both", ..., credit_reference=None)` | the plan shown by `submit` without burst options | `plans` (burst, pairs, jobs, approximate credit estimate with `credits_low` / `credits_high`), `search`; submits nothing |
| `build_selection(found, chosen, *, confirmation="none")` | the `selection` block of the manifest | dict to pass as `submit(selection=...)` |
| `submit(*, manifest, start, end, bbox/point/aoi, track, burst_id, sub_swath, ..., dry_run, overwrite, resume, retry, connection, selection)` | `submit` with a burst | `mode` and the `--json` payload of that mode |
| `status(manifest, *, logs, wait, poll_seconds, timeout, connection, on_poll)` | `status` | report with `jobs`, `counts`, `exit_code` |
| `download(manifest, output_dir, *, wait, poll_seconds, timeout, connection)` | `download` | `downloaded`, `skipped`, `jobs`, `exit_code` |
| `build(input_dir, output_dir, *, dem, orbit_dir, offline, overwrite, loop_rms_threshold, loop_coh_min, max_dem_nan_fraction, ...)` | `build` | paths and `record` (same as `build_stack`) |
| `run_mintpy(build_dir, *, start, end, dostep, dry_run, stream, log)` | `run` | `command`, `returncode`, `log_file`, `velocity` |
| `connect(*, auth_timeout, url)` | (done inside each cloud command) | authenticated openEO connection |

Errors: `skyinsar.UsageError` (a `ValueError`) for missing or invalid input, `FileExistsError` when outputs exist and `overwrite` is false, `skyinsar.MintPyNotInstalledError`, and `skyinsar.MintPyError` (non-zero MintPy exit, with `returncode`). Remote job failures are reported through `exit_code` in the returned dictionaries (0 finished, 1 failed, 4 pending), not raised.

---

## Caching and Offline Mode

Cache directory precedence:

1. `--cache-dir <PATH>` (or `--orbit-dir <PATH>` for orbits only)
2. `SKYINSAR_CACHE_DIR` environment variable
3. `$XDG_CACHE_HOME/skyinsar`
4. `~/.cache/skyinsar`

Subdirectories inside the cache root:

- `orbits/`: Sentinel-1 `AUX_POEORB` / `AUX_RESORB` `.EOF` files
- `dem/glo30/`: Copernicus GLO-30 `tileList.txt` index and downloaded COG tiles
- `catalogue/`: cached CDSE burst acquisition tables (`acquisitions_<burst>_<swath>_<pol>.json`)

For offline operation (`skyinsar build ... --offline`), ensure that:
- Orbits covering every acquisition date are present in `--orbit-dir` or `<cache>/orbits/`.
- Either a local `--dem <path>` is supplied or the required GLO-30 tiles and `tileList.txt` are cached under `<cache>/dem/glo30/`.
- An acquisition table covering all pair dates exists at `<input_dir>/acquisitions.json` or in `<cache>/catalogue/`.

---

## Running MintPy

Once `skyinsar build` finishes, run MintPy with `skyinsar run out` (see above), or call MintPy directly:

```bash
cd out
smallbaselineApp.py mintpy.cfg
```

### Defaults and their sources

Every MintPy-related default SkyInSAR writes into `mintpy.cfg`, against MintPy 1.6.4's own default (lines quoted from the installed `mintpy/defaults/smallbaselineApp.cfg`; `smallbaselineApp_auto.cfg` gives the resolved value). SkyInSAR changes no MintPy default except where marked "differs"; `--mintpy-opt` overrides any of them.

| Key | SkyInSAR | MintPy default (quoted) | Differs |
| :--- | :--- | :--- | :--- |
| `mintpy.networkInversion.weightFunc` | `var` | `mintpy.networkInversion.weightFunc      = auto #[var / fim / coh / no], auto for var` | no |
| `mintpy.networkInversion.maskDataset` | `no` | `mintpy.networkInversion.maskDataset   = auto #[coherence / connectComponent / rangeOffsetStd / azimuthOffsetStd / no], auto for no` | no |
| `mintpy.networkInversion.minTempCoh` | `0.7` | `mintpy.networkInversion.minTempCoh  = auto #[0.0-1.0], auto for 0.7, min temporal coherence for mask` (Yunjun, Fattahi & Amelung 2019, Computers & Geosciences 133:104331, doi:10.1016/j.cageo.2019.104331: "A threshold for temporal coherence (0.7 by default) is used to select pixels with reliable network inversion") | no |
| `mintpy.troposphericDelay.method` | `opera` | `mintpy.troposphericDelay.method = auto  #[pyaps / height_correlation / gacos / opera / no], auto for pyaps` | **differs** (by design, for accessibility: no Copernicus CDS queue) |
| `mintpy.topographicResidual` | `yes` | `mintpy.topographicResidual                   = auto  #[yes / no], auto for yes` | no |
| `mintpy.deramp` | `no` | `mintpy.deramp          = auto  #[no / linear / quadratic], auto for no - no ramp will be removed` | no |
| `mintpy.reference.yx`, `mintpy.reference.lalo` | `auto` (or `LAT, LON` with `--ref-lalo`) | `mintpy.reference.yx            = auto   #[257,151 / auto]` and `mintpy.reference.lalo          = auto   #[31.8,130.8 / auto]` | no (with `--ref-lalo` the point is user-chosen) |

`mintpy.load.*`, `mintpy.save.hdfEos5 = no`, `mintpy.save.kmz = yes` and `mintpy.network.excludeDate12` (only when screening drops pairs) are SkyInSAR's wiring of the pre-built inputs, not analysis thresholds. SkyInSAR's own build-time options (`--min-unw-ratio`, `--drop-min-coherence`, `--drop-max-closure-frac`) are off by default; the first follows Morishita et al. 2020 (see above).

Notes on generated `mintpy.cfg` defaults:

- `skyinsar run` starts MintPy at `modify_network` because the inputs are pre-built. `mintpy.load.processor = hyp3` with `mintpy.load.autoPath = no` and `auto` file paths only matter when `smallbaselineApp.py` is started by hand from `load_data`: it then finds nothing to load (and prints "No data files found" warnings) and uses the existing `inputs/ifgramStack.h5` and `inputs/geometryGeo.h5`.
- `mintpy.reference.lalo = auto` by default; `skyinsar build --ref-lalo LAT LON` writes `LAT, LON` instead. With `auto` MintPy chooses a random pixel above coherence 0.85 (printed after `skyinsar run`).
- `mintpy.networkInversion.weightFunc = var` and `mintpy.networkInversion.maskDataset = no` are MintPy's own defaults (see the table above); CDSE openEO products carry no connected-component mask. `mintpy.networkInversion.minTempCoh = 0.7` is MintPy's default too (Yunjun et al. 2019).
- Tropospheric correction is on by default with `mintpy.troposphericDelay.method = opera`, which differs from MintPy's own default (`pyaps`) by design: ERA5 via the Copernicus CDS is often queued for hours, while `opera` uses the NASA OPERA L4 TROPO-ZENITH products from ASF. It needs the Python packages `asf_search` and `fsspec` (part of the `mintpy` extra) and NASA Earthdata credentials: a free account at https://urs.earthdata.nasa.gov and a line `machine urs.earthdata.nasa.gov login USER password PASSWORD` in `~/.netrc` (`chmod 600`; MintPy reads this file, so the `NETRC` environment variable is not used). The products are stored in `OPERA/` of the work directory (MintPy's `operaDir`). `skyinsar run` checks the packages and the netrc entry before MintPy starts (it never prints credentials) and stops with `RUN-TROPO-OPERA-DEPS` or `RUN-TROPO-NO-EARTHDATA`; `skyinsar doctor` reports the same readiness in its `tropo-default` row. To switch, rebuild with `--mintpy-opt troposphericDelay.method=pyaps|gacos|height_correlation|no`. `pyaps` (ERA5) needs Copernicus CDS credentials (`~/.cdsapirc`, or `CDSAPI_URL` and `CDSAPI_KEY`) and is checked the same way (`RUN-TROPO-NO-CDS`); with `pyaps`, `CENTER_LINE_UTC` is populated from the zero-Doppler solution, so PyAPS has the acquisition time it needs.
- On short stacks (fewer than ~12 months), topographic-residual estimates can be poorly constrained; set `mintpy.topographicResidual = no` in `mintpy.cfg` if needed.

## Exit Codes

| Code | Meaning |
| :---: | :--- |
| `0` | Success (also bare invocation and `--help`) |
| `1` | Operational / data error (build check failed, DEM NaN > 5%, remote job failed/canceled, MintPy missing or failed) |
| `2` | CLI usage / invalid input error, or non-TTY `wizard` |
| `3` | Output or manifest already exists (`--overwrite` required) |
| `4` | No errors, but remote jobs are still pending/running (with `--wait`: jobs that were never started) |
| `130` | Interrupted by `Ctrl-C` |
