# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.1] - unreleased

### Added
- `submit --wait-for-slot`: when the server's limit of jobs at the same time is reached, wait for a free place and send the remaining jobs.
- The limit named by a refusal is recorded in the manifest (`request.job_limit`); later fresh submissions, dry runs and `--resume` warn when the jobs will not fit under it.
- Error codes `SUBMIT-JOB-LIMIT` and `MANIFEST-BUSY`.

### Fixed
- A refusal at the job limit was reported as a network failure (`NET-UNREACHABLE`). It now says what was started and how to continue.
- Two `submit` runs on one manifest at the same time could create, and pay for, the same pairs twice; the second is now refused (`MANIFEST-BUSY`).
- Commands shown after a canceled or unstarted job quote manifest paths with spaces.

## [1.1.0] - 2026-12-25

### Fixed
- **Complete catalogue retrieval:** the CDSE Bursts catalogue refuses `$skip` above 10000 and sends no next link at that point, so a large query silently stopped at 11 000 records. `search`, `submit` and the per-burst acquisition query now request `$count=true`; when the advertised count exceeds what paging can deliver or what was received, the period is split in time (half-open UTC intervals, results deduplicated by `Id`) and the total is verified. Results below the ceiling are unchanged. A `catalogue` block (`expected_records`, `received_records`, `pages`, `intervals`, `complete`) is added to the search payload and the CLI warns when the result is incomplete. Without a count the old behaviour is kept.
- **Stable catalogue paging:** every catalogue request now sets `$orderby=ContentDate/Start asc,Id asc` and repeated records are dropped. Without an order the service returned pages in an unstable order: a 4533-record query delivered 4533 rows but only 3830 distinct records, so some acquisitions were repeated and others never returned once a query exceeded one page (1000 records). Queries of one page were not affected.
- Orbits: `POEORB` files for acquisitions before mid-January 2021, which carry a later production date, are now found (the build stopped with `ORBIT-MISSING`).
- Orbits: `RESORB` files are also searched in the month after the acquisition.
- `build`: `--mintpy-opt network.excludeDate12` no longer replaces the pairs dropped by screening.
- `build`: a bracketed or `#`-commented `excludeDate12` value is read as MintPy reads it.
- `build`: MintPy's words for auto and off (`def`, `default`, `n`, `off`, `false`, `none`) are read as unset, also by `run`.
- `build`: the `--drop-max-closure-frac` help says that the minimum over the triplets of a pair is used, not the mean.
- `build --overwrite --no-quality`: an old quality file that cannot be deleted gives a warning instead of leaving the output folder half rewritten.
- `submit --resume` starts only jobs still `created`, not ones that are queued, running, finished, failed or canceled.
- A retry that failed half way no longer makes the next retry submit, and pay for, the same pairs again.
- Network errors raised through `requests`, including exhausted retries on 429/502/503/504, count as temporary, so `--wait` runs survive them.
- After a partly failed automatic retry, the replacements that started count against the credit cap of the next re-submission in the same run.
- A catalogue result with more records than first advertised is no longer reported as incomplete.
- A thinned burst suggestion reports the maximum gap of the selected dates.
- `--long-tolerance` without `--long-baselines`, and fractional or boolean thinning values in the API, are refused.
- GeoJSON areas and `jobs.json` files with a UTF-8 byte order mark are read.
- `submit` shows each planning warning once.
- The wizard's incomplete-catalogue warning no longer reads like "12 of 10 records".
- The `NET-RATE-LIMIT` hint no longer suggests lowering `--connections`, which changes the interferogram network.
- Notebook: the dry run no longer overwrites `jobs.json`, and re-running the submit cell does not submit a second set of jobs while `jobs.json` exists.
- Notebook: after a runtime reset (no `jobs.json`), the submit cell stops when the CDSE account already has SkyInSAR jobs of the same track (`ALLOW_SECOND_SUBMISSION`); the manifest can be kept on Google Drive and is downloaded after submitting.
- Notebook: the wait cell stops when planned pairs have no job (partly submitted request) instead of downloading an incomplete stack.
- Notebook: before it suggests `resume`, jobs that CDSE no longer reports as `created` are recorded as started, so that the installed 1.0.0 does not start finished or failed jobs again.
- Notebook: the burst map is displayed.
- `skyinsar doctor` and `--help` work when numpy, h5py, rasterio, pyproj or rich is missing or broken. `doctor` imports each required package and reports the ones that fail, and prints a plain-text report without rich.
- Job manifests with a damaged `jobs` list (not a list, an entry that is not an object, or an entry without `job_id`) raise `MANIFEST-INVALID` with the entry number.
- The `INPUT-CONFLICT` hint no longer gives advice about unrelated options, and the `DEM-NAN-FRACTION` hint names `--max-dem-nan-fraction`.
- The `search` footnote names the edge-margin ranking step.
- `build` looks for the geoid grid of the DEM before the long steps, so a missing grid (`GEOID-UNAVAILABLE`, for example with `--offline`) is reported at once.
- pytest imports the package from `src/`, not an installed copy.
- Docs: `docs/geometry.md` no longer says that MintPy does not depend on the datum of `/height`.
- Docs: `status` records credit usage in `jobs.json`; it does not change jobs on the server.
- Docs: the dry-run example matches the real output and the module list of `docs/architecture.md` is complete.

### Added
- **Date thinning (off by default)** for `submit` and `suggest_submission`: `--months`, `--min-interval DAYS`, `--date-step N` (not together with `--min-interval`, `INPUT-CONFLICT`), applied before the pairs are generated; recorded as `request.date_selection` in `jobs.json` and not re-applied by `--resume` / `--retry`.
- **Long baselines:** `--long-baselines 90,365` with the required `--long-tolerance DAYS` (`INPUT-LONG-TOLERANCE`) adds a pair to the nearest later date within each target plus or minus the tolerance, after the bridge planning; reported as `long_pairs` in `network_plan`.
- **`--require-connected`:** stops before the manifest is written when the network has more than one component (`SUBMIT-NOT-CONNECTED`).
- The `network_plan` carries a per-year table `yearly` (dates, regular, bridge, long and total pairs per year); `submit --dry-run` prints it.
- `build --loop-rms-threshold`, `--loop-coh-min`, `--max-dem-nan-fraction` (also in the API); defaults unchanged (1.5 rad, 0.5, 0.05), values used are recorded.
- `skyinsar_build.json` and `quality.json` record the common area, looks and their source, the DEM no-data limit, user-set loop limits and MintPy option warnings.
- `build` prints the share of the largest interferogram kept by the common grid when it is below 100 %.
- `build` warns when the looks are assumed (4 x 1).
- `build` warns about `mintpy.subset.*`, `mintpy.load.*` and `unwrapError.method` options that cannot work on the built stack.
- `status --wait` shows progress on stderr; `skyinsar.status` accepts `on_poll`.
- Planning warnings when date thinning leaves `--connections` unreachable or the planned network is disconnected.
- With `--json`, errors without a specific code write a failure document (`UNEXPECTED`, or `OUTPUT-EXISTS` for an existing file). Command-line usage errors stay plain argparse text.
- `submit --help` lists `--max-credits`, `--track`, `--burst-id` and `--sub-swath`.
- `doctor` also checks `rich` and `questionary`.
- CI runs a real MintPy build-to-velocity test and can be started manually (`workflow_dispatch`).
- `network_plan.num_triplets` (number of closed triplets).
- `submit --resume` reports jobs already started or not started (`already_started`, `not_started` in `--json`).
- Notebook: the plan cell shows the credit estimate with its range and warns when the planned network is disconnected.
- Notebook: edge-margin column, quality warnings after `build`, and a temporal-coherence mask on the velocity plot.

### Behaviour changes
- Uncatalogued errors print `ERROR: <message> (<ExceptionType>)` followed by a `--debug` hint.
- `doctor` shows two more rows, and reports FAIL for an installed package that cannot be imported.
- `build`: DEM mosaic bounds are snapped to the source pixel lattice, so `height`, the viewing geometry and baselines differ slightly from 1.0.0 (the DEM could be shifted by up to half a pixel).
- `build`: 0 m heights of a DEM without a nodata value (Copernicus GLO-30) are used as heights, not as missing data. In 1.0.0 such pixels had no geometry, so MintPy skipped them in the DEM-error step and wrote a velocity of exactly 0 for coherent pixels at sea level. Baseline averages still leave out pixels at exactly 0 m (open sea). Set a nodata tag if 0 means void.
- `build`: screening and `--mintpy-opt network.excludeDate12` together exclude both lists.
- `build` stops for `--ref-lalo` contradicted by `reference.lalo` / `reference.yx`, a `--min-unw-ratio` that removes every pixel, screening values outside [0, 1], and a malformed `excludeDate12` pair when screening dropped pairs.
- `build --overwrite --no-quality` removes the quality files of the earlier build.
- `run` stops before MintPy when unwrapping-error correction is set and there is no `connectComponent` dataset.
- `submit --resume` / `--retry` exit 2 (`INPUT-CONFLICT`) for options they do not use, such as `--dry-run` or `--max-credits` (1.0.0 ignored them and submitted jobs).
- `submit --retry` submits only the pairs that no other active job holds.
- `--overwrite` keeps a `jobs.json.bak-<time>` copy of a manifest that lists jobs or cannot be read.
- `download --wait` does not re-submit a canceled job unless its log names a backend cause.
- `status --wait` and `download --wait` no longer wait for jobs that were never started; they exit 4 and point to `submit --resume`.
- Invalid dates, reversed periods and out-of-range coordinates exit 2 with a coded error.
- Notebook: submitting needs `CONFIRM_SUBMIT = True`, and download and build are not reached unless every job finished.
- Notebook: the velocity colour scale follows the data (0.5 to 99.5 percentile) instead of being symmetric.

## [1.0.0] - 2026-12-08

First public release.

### Added
- **Cloud workflow (CDSE openEO):** `search` lists Sentinel-1 IW bursts for an area and period (`S1A/B/C/D`, AOI coverage `Cov%`, burst edge margin, `--geojson` export) and ranks them per orbit direction; `submit` proposes a burst for confirmation, plans the SBAS pair network (bridge pairs across acquisition gaps, credit estimate, `--max-credits`), and submits balanced batch jobs (`--max-pairs-per-job`, `--resume`, `--retry`, `--dry-run`, `--udp-param`, `--job-option`); `status` reports job states and credits read-only (`--wait`, `--logs`); `download` fetches finished results idempotently and atomically and re-submits a failed job once (`--max-retries`, `--no-retry`). HTTP 429/5xx are retried with exponential backoff and `jobs.json` is written atomically.
- **Approximate credit estimate:** `submit` estimates openEO credits per planned job (`scale x (2.25 + pairs)`) from a reference `jobs.json` (`--credit-reference` or a manifest found), from `--credits-per-pair`, or from built-in default coefficients calibrated on measured CDSE credit use (rough guide only), and always reports a low-high range next to the point estimate (`credits_low`, `credits_high`, `credits_model` in `network_plan`). `--max-credits` compares the point estimate.
- **Geometry and baselines:** per-pixel `incidenceAngle`, `azimuthAngle` and `slantRangeDistance`, scene heading, and per-acquisition perpendicular baselines (linear cross-track projection, sign `Bperp = +B_geom` as MintPy's DEM-error model requires) from Sentinel-1 `AUX_POEORB` / `AUX_RESORB` orbits and a local or Copernicus GLO-30 DEM, with no SLC download. DEM heights are converted to WGS84 ellipsoidal heights with the PROJ geoid grids (EGM2008 or EGM96) for the geometry, while the `height` layer for MintPy keeps the DEM datum; a missing grid stops with `GEOID-UNAVAILABLE`. Optional cross-check of the pair baselines against the SNAP DIMAP header (TIFF tag 65000).
- **Direct MintPy HDF5 builder (`skyinsar build`):** streams the raw 3-band GeoTIFFs in row chunks into `inputs/ifgramStack.h5`, `inputs/geometryGeo.h5` and `mintpy.cfg` with `h5py`, `numpy`, `rasterio` and `pyproj` only. Valid phase comes from NaN/NoData, not from `== 0`. Includes an interferogram network check (`NETWORK-DISCONNECTED`, `--drop-disconnected`), `--ref-lalo` with validation of the reference pixel, an optional valid-interferogram count mask (`--min-unw-ratio`, off by default) and CRS and pixel-lattice checks (UTM and geographic).
- **Pre-inversion quality checks:** `quality.json` and `quality.csv` with per-pair valid-pixel fraction, coherence, wrapped/unwrapped congruence (RMS, median and 95th percentile of the residual), phase-jump fraction, and per-triplet closure (`median_abs_closure`, `frac_nonzero`, `modal_k`, `frac_off_mode`). A triplet loop-closure check (Morishita et al. 2020, Remote Sensing 12(3):424, doi:10.3390/rs12030424; loop RMS over pixels with coherence >= 0.5 in all three interferograms, bad at >= 1.5 rad) marks bad interferograms and suggests suspect acquisition dates together with the `--mintpy-opt network.excludeDate=...` option; when every date fails, no date is suggested and the warning points to unwrapping errors across the stack. Nothing is dropped automatically. Optional screening is off by default (`--drop-min-coherence`, `--drop-max-closure-frac`, both with user-supplied values and always keeping the network connected); `--no-quality` skips the step.
- **`--mintpy-opt KEY=VALUE`** (repeatable; API `build(mintpy_options={...})`): sets any MintPy option in `mintpy.cfg`, with or without the `mintpy.` prefix; keys are checked against the installed MintPy's `smallbaselineApp.cfg`. MintPy's own defaults are kept for options SkyInSAR does not set, except the tropospheric correction: SkyInSAR defaults to `troposphericDelay.method = opera` (NASA OPERA L4 TROPO-ZENITH via ASF; no Copernicus CDS queue) and `skyinsar run` checks for `asf_search`, `fsspec` and a NASA Earthdata `~/.netrc` entry (`RUN-TROPO-OPERA-DEPS`, `RUN-TROPO-NO-EARTHDATA`; `skyinsar doctor` reports it too); `pyaps` still gets its CDS check (`RUN-TROPO-NO-CDS`). `asf_search` and `fsspec` are in the `mintpy` extra.
- **Run record and provenance:** `skyinsar_build.json` stores the SkyInSAR version, command, step timings, peak memory, orbit files, DEM source and tiles, geoid model, network check, reference point, MintPy options and a quality summary. Every submission stores a `process_provenance` block (process namespace, UTC fetch time, SHA-256 of the process definition, best-effort GitHub commit, `openeo` and `skyinsar` versions) in `jobs.json`, copied into the build record.
- **`skyinsar run`:** runs MintPy's `smallbaselineApp` on a build directory with the current interpreter (`--start`, `--end`, `--dostep`, `--dry-run`), streams the output to `skyinsar_run.log` and prints the reference point MintPy used.
- **`skyinsar doctor`:** read-only check of Python, packages, MintPy, cache, orbit directory, DEM source and free disk space (`--online` adds a CDSE login test).
- **`skyinsar wizard` and `skyinsar info`:** a guided terminal workflow (`questionary`, `rich`) that proposes a burst and prints the matching `submit` command, and a summary of a raw folder, a build folder or a `jobs.json`.
- **Error codes:** every user-facing failure carries a stable code, a hint and an exit code (`0/1/2/3/4/130`); `--json` prints a failure document; the reference is generated into `docs/errors.md`.
- **Python API and notebook:** `skyinsar.search`, `submit`, `status`, `download`, `build`, `run_mintpy`, `doctor` and `connect` return plain dictionaries and raise exceptions instead of exiting; `examples/skyinsar_colab.ipynb` runs the full workflow in Jupyter or Google Colab.
- **Offline mode and cache:** `--offline` forbids all network calls (including the PROJ geoid network) and fails if a required cache entry is missing; orbits and DEM tiles are cached in the XDG cache directory.
