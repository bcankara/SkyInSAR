> [!NOTE]
> This is the development branch (`develop`, 1.1.1, not released). The released version is
> 1.1.0, on `main` and on PyPI. Changes are listed in the [changelog](CHANGELOG.md).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-name-dark.svg">
    <img src="https://raw.githubusercontent.com/bcankara/SkyInSAR/main/docs/assets/logo-name.svg" alt="SkyInSAR" width="320">
  </picture>
</p>

<h1 align="center">SkyInSAR</h1>

<p align="center">
  The InSAR time-series engine, from sky to ground<br>
  <sub>Sentinel-1 · CDSE openEO · MintPy</sub>
</p>

<p align="center">
  <a href="https://github.com/bcankara/SkyInSAR/actions/workflows/ci.yml"><img src="https://github.com/bcankara/SkyInSAR/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10%E2%80%933.13-3776AB.svg" alt="Python 3.10-3.13"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0--or--later-blue.svg" alt="License: GPL-3.0-or-later"></a>
  <a href="https://sky.insar.tr"><img src="https://img.shields.io/badge/website-sky.insar.tr-C41818.svg" alt="Website: sky.insar.tr"></a>
  <a href="https://colab.research.google.com/github/bcankara/SkyInSAR/blob/main/examples/skyinsar_colab.ipynb"><img src="https://colab.research.google.com/assets/colab-badge.svg" alt="Open in Colab"></a>
</p>

<p align="center">
  <a href="https://sky.insar.tr"><b>sky.insar.tr</b></a> — documentation and an interactive walk through the Sky, Cloud and Ground stages
</p>

<p align="center">
  <a href="https://colab.research.google.com/github/bcankara/SkyInSAR/blob/main/examples/skyinsar_colab.ipynb"><b>Run SkyInSAR in Google Colab</b></a> — no local installation: search, submit, download, build and run MintPy from the browser
</p>

SkyInSAR turns cloud-processed Sentinel-1 interferograms into analysis-ready InSAR time series: it orchestrates the Copernicus Data Space Ecosystem (CDSE) openEO jobs, reconstructs the geometry and baselines the products lack from Sentinel-1 precise orbits and a digital elevation model (DEM), checks quality before inversion, and drives the [MintPy](https://github.com/insarlab/MintPy) time-series inversion.

<p align="center">
  <a href="https://sky.insar.tr"><img src="https://raw.githubusercontent.com/bcankara/SkyInSAR/main/docs/assets/screenshots/site_home.png" alt="sky.insar.tr: the measurement followed from orbit through the Sky, Cloud and Ground stops" width="49%"></a>
  <a href="https://sky.insar.tr"><img src="https://raw.githubusercontent.com/bcankara/SkyInSAR/main/docs/assets/screenshots/site_inside.png" alt="sky.insar.tr Ground stop: MintPy time series and velocity map of a synthetic subsidence bowl" width="49%"></a>
</p>
<p align="center"><sub>Screenshots of <a href="https://sky.insar.tr">sky.insar.tr</a>. All data shown on the site are synthetic.</sub></p>

## What it does

- **Cloud burst workflow:** searches the public CDSE Sentinel-1 burst catalogue (`S1A/B/C/D`, with AOI coverage percentage and GeoJSON export), submits balanced openEO batch jobs with resilient retry/resume support (`--resume` / `--retry` refuse options they would not use), inspects job status and records credit usage without changing remote jobs, and downloads results idempotently and atomically.
- **Orbit-derived geometry and baselines:** reconstructs per-pixel incidence angle, line-of-sight azimuth angle, zero-Doppler slant range distance, scene heading, centre-line UTC time, and per-acquisition perpendicular baselines directly from Sentinel-1 precise orbits (`AUX_POEORB` / `AUX_RESORB`) and a local or Copernicus GLO-30 DEM, with no SLC downloads required.
- **Direct MintPy HDF5 builder:** streams raw 3-band openEO GeoTIFFs in row chunks straight into `inputs/ifgramStack.h5`, `inputs/geometryGeo.h5`, and `mintpy.cfg` using pure `h5py`, `numpy`, `rasterio`, and `pyproj`, without intermediate raster splitting, `.rsc` sidecars, or a MintPy import.
- **Pre-inversion quality check:** `skyinsar build` also reads the GeoTIFFs once more (no extra CDSE credits, `--no-quality` skips it) and writes `quality.csv` and `quality.json` with per-pair coherence, valid-pixel, congruence and phase-jump metrics and per-triplet closure metrics. A triplet loop-closure check suggests acquisition dates whose interferograms all fail it, together with the `--mintpy-opt network.excludeDate=...` option to leave them out; nothing is dropped automatically. The loop-closure limits and the DEM no-data limit can be set (`--loop-rms-threshold`, `--loop-coh-min`, `--max-dem-nan-fraction`); the defaults are 1.5 rad, 0.5 and 0.05.
- **Run record:** `skyinsar_build.json` stores the SkyInSAR version, command, step timings, peak memory, orbit files, DEM source and tiles, network check, reference point, MintPy options and a summary of the quality check, so a build can be traced and repeated.

## Installation

### In Google Colab (no installation)

[![Open in Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/bcankara/SkyInSAR/blob/main/examples/skyinsar_colab.ipynb)

The notebook [`examples/skyinsar_colab.ipynb`](https://github.com/bcankara/SkyInSAR/blob/main/examples/skyinsar_colab.ipynb) installs SkyInSAR from PyPI in the Colab runtime and runs the whole workflow there: burst search, job submission, download, build and MintPy. Its **Accounts and logins** section collects every login in one place (CDSE, and NASA Earthdata or Copernicus CDS for the tropospheric correction); nothing typed there is saved in the notebook. It submits jobs (which uses credits) only after you set `CONFIRM_SUBMIT = True`, and does not replace a `jobs.json` that already lists jobs. The disk space and RAM of free Colab limit the stack size; start with a small area.

### On your own computer

SkyInSAR requires **Python 3.10 or newer**. It runs on Linux and macOS; on Windows use WSL2 (MintPy does not run natively on Windows).

#### With `pip`

```bash
pip install skyinsar
```

With MintPy and the packages of the default tropospheric correction, for `skyinsar run`:

```bash
pip install "skyinsar[mintpy]"
```

For development and tests:

```bash
git clone https://github.com/bcankara/SkyInSAR.git
cd SkyInSAR
pip install -e ".[dev]"
```

#### With `conda-forge` (recommended when installing `rasterio` alongside MintPy)

```bash
mamba create -n skyinsar -c conda-forge python=3.11 rasterio pyproj shapely h5py numpy openeo rich questionary mintpy asf_search fsspec
mamba activate skyinsar
pip install --no-deps skyinsar
```

MintPy is optional for running `skyinsar` itself; install it (`pip install "skyinsar[mintpy]"` or `conda env create -f environment.yml`) when you are ready to run `skyinsar run` on the generated stack.

The default tropospheric correction (`troposphericDelay.method = opera`, NASA OPERA data via ASF) needs a free NASA Earthdata account (https://urs.earthdata.nasa.gov) with a `machine urs.earthdata.nasa.gov login ... password ...` line in `~/.netrc`; or switch the method with `--mintpy-opt troposphericDelay.method=pyaps|gacos|height_correlation|no` (see `docs/usage.md`).

## Quick start

### Five-minute test without accounts

[`reviewer_demo/`](reviewer_demo/) holds seven openEO interferograms of one burst and a script that runs `build` and MintPy on them and checks the outputs (temporary, for the review of the SkyInSAR paper):

```bash
bash reviewer_demo/run_demo.sh
```

### End-to-end CDSE openEO workflow

```bash
# 1. Find Sentinel-1 bursts covering your area of interest (no CDSE login needed).
#    The table lists the Track and BurstId values used in step 2 (submit can also
#    propose the best-ranked burst per orbit direction when they are omitted)
skyinsar search --start 2025-11-20 --end 2026-05-20 --bbox MIN_LON MIN_LAT MAX_LON MAX_LAT

# 2. Generate SBAS pairs and submit openEO batch jobs (CDSE account required)
skyinsar submit --start 2025-11-20 --end 2026-05-20 \
    --bbox MIN_LON MIN_LAT MAX_LON MAX_LAT \
    --track TRACK --burst-id BURST_ID --sub-swath IW2 \
    --max-temporal-baseline 24 --manifest jobs.json

# 3. Monitor jobs and credit usage (exit 4 while pending, 0 when all finished)
skyinsar status jobs.json

# 4. Download finished GeoTIFFs and per-job metadata atomically
skyinsar download jobs.json --out ./raw --wait

# 5. Build MintPy HDF5 inputs directly from raw GeoTIFFs (Copernicus GLO-30 or local DEM)
skyinsar build ./raw --out ./out --dem glo30

# 6. Run the MintPy small-baseline time-series inversion
skyinsar run ./out
```

For an interactive terminal prompt flow (TTY required), run `skyinsar wizard`.

### Python API and notebook

Every command except `info` and `wizard` is also available as a Python function (`skyinsar.search`, `skyinsar.submit`, `skyinsar.status`, `skyinsar.download`, `skyinsar.build`, `skyinsar.run_mintpy`, `skyinsar.doctor`). The notebook [`examples/skyinsar_colab.ipynb`](https://github.com/bcankara/SkyInSAR/blob/main/examples/skyinsar_colab.ipynb) runs the full CDSE workflow in Jupyter or Google Colab. See [docs/usage.md](https://github.com/bcankara/SkyInSAR/blob/main/docs/usage.md).

## Commands

| Command | Group | Purpose |
| :--- | :--- | :--- |
| `skyinsar search` | Cloud | Query the public CDSE burst catalogue (`S1A/B/C/D`), print `Cov%` table, optional `--geojson` / `--json` |
| `skyinsar submit` | Cloud | Generate SBAS pairs and submit balanced openEO batch jobs (`--dry-run`, `--resume`, `--retry`) |
| `skyinsar status` | Cloud | Status of the active jobs in `jobs.json`; reported credits are recorded there (`--logs`, `--wait`, `--json`) |
| `skyinsar download` | Cloud | Download finished job GeoTIFFs and `job-results_<job_id>.json` idempotently and atomically |
| `skyinsar build` | Local | Build `inputs/ifgramStack.h5`, `inputs/geometryGeo.h5`, `mintpy.cfg`, and `skyinsar_build.json` |
| `skyinsar run` | Local | Run MintPy `smallbaselineApp` on a build directory (`--start`, `--end`, `--dostep`, `--dry-run`) |
| `skyinsar info` | Local | Auto-detect and summarise a raw openEO folder, a build output folder, or a `jobs.json` manifest |
| `skyinsar doctor` | Local | Read-only environment check (Python, packages, MintPy, cache, disk; `--orbit-dir`, `--dem`, `--online` login test, `--json`) |
| `skyinsar wizard` | Interactive | Guided terminal workflow using `questionary` and `rich` (requires an interactive TTY) |

Run `skyinsar` with no arguments (or `skyinsar <command> --help`) for full option documentation, or see [docs/usage.md](https://github.com/bcankara/SkyInSAR/blob/main/docs/usage.md).

## Output files

`skyinsar build <input_dir> --out <out> --dem <path|glo30>` writes:

```text
out/
├── inputs/
│   ├── ifgramStack.h5      # unwrapPhase, coherence, date (S8), bperp, dropIfgram + MintPy attributes
│   └── geometryGeo.h5      # height, incidenceAngle, azimuthAngle, slantRangeDistance (float32, LZF)
├── mintpy.cfg              # MintPy configuration ready for smallbaselineApp.py
├── quality.csv             # Pre-inversion quality metrics per pair (not written with --no-quality)
├── quality.json            # Same metrics plus per-triplet closure and suspect-date suggestion
└── skyinsar_build.json     # Run record: version, command, step timings, peak memory, orbits, DEM tiles
```

`skyinsar run` appends the MintPy output to `skyinsar_run.log` in the same directory.

Existing outputs are never overwritten unless `--overwrite` is passed (exit code `3`).

## Geometry and baselines

CDSE openEO interferograms do not include per-pixel viewing angles or valid scene incidence metadata (SNAP DIMAP tag 65000 sets unset incidence fields to `99999`). SkyInSAR reconstructs the full imaging geometry from open inputs:

1. Acquisition timestamps in file names are matched against the public CDSE burst catalogue (`acquisitions.py`).
2. Sentinel-1 precise orbits (`AUX_POEORB`, falling back to `AUX_RESORB`) are fetched from the public ASF AWS `s1-orbits` bucket and cached locally (`orbit.py`).
3. Satellite positions and velocities are interpolated with an 8-point Lagrange polynomial, and each target's zero-Doppler time is solved by Newton iteration on the WGS84 ellipsoid plus the DEM height converted to ellipsoidal height (`geometry.py`).
4. Per-pixel `incidenceAngle`, `azimuthAngle`, and `slantRangeDistance` are written to `inputs/geometryGeo.h5`, and per-acquisition perpendicular baselines (`B(d2) - B(d1)`) are written to `inputs/ifgramStack.h5`.

Full equations, frame definitions, and code references are documented in [docs/geometry.md](https://github.com/bcankara/SkyInSAR/blob/main/docs/geometry.md). Module layout and data flow are described in [docs/architecture.md](https://github.com/bcankara/SkyInSAR/blob/main/docs/architecture.md).

## Exit codes

| Code | Meaning |
| :---: | :--- |
| `0` | Success (also bare invocation and `--help`) |
| `1` | Operational or data error (build internal check failed, DEM NaN above `--max-dem-nan-fraction`, default 5%, remote job `error`/`canceled`) |
| `2` | CLI usage / invalid input error, or `wizard` invoked without a TTY |
| `3` | Target output files already exist (`--overwrite` required) |
| `4` | No errors, but one or more remote openEO jobs are still queued/running (or were never started) |
| `130` | Interrupted by user (`Ctrl-C`) |

## Limitations

- **Scope:** SkyInSAR supports **CDSE openEO Sentinel-1 IW burst interferograms** (raw 3-band GeoTIFFs with wrapped phase, unwrapped phase, and coherence on a common CRS and pixel lattice). Multi-burst mosaicking, radar-coordinate stacks, and other SAR sensors are not supported.
- **Perpendicular baseline sign convention:** `perpendicular_baseline` returns `Bperp = +B_geom`, the sign MintPy's DEM-error model requires (derivation in `docs/geometry.md` section 6; it affects only the sign of `demErr.h5`, not LOS velocity). Checked by derivation, by agreement with SNAP's baselines and by an orbit ray-trace.
- **DEM vertical datum:** `height` in `geometryGeo.h5` keeps the orthometric DEM elevations and records the datum in `DEM_VERTICAL_DATUM` (`EGM2008` for Copernicus GLO-30, `EGM96` for NASADEM/SRTM, or user-supplied `--dem-datum`). For the geometry computation only, the heights are converted to WGS84 ellipsoidal heights with the PROJ geoid grid (`GEOID_MODEL`, `GEOID_CORRECTION`); a missing grid stops the build with `GEOID-UNAVAILABLE`.

## Affiliation notice

SkyInSAR is an independent open-source project and is **not affiliated with, maintained by, or officially endorsed by the MintPy project**.

## License

Released under the GNU General Public License v3.0 or later (GPL-3.0-or-later); see [LICENSE](https://github.com/bcankara/SkyInSAR/blob/main/LICENSE).

## Citation

If you use SkyInSAR in your research, please cite it using the metadata in [CITATION.cff](https://github.com/bcankara/SkyInSAR/blob/main/CITATION.cff):

```bibtex
@software{kara_skyinsar,
  author  = {Kara, Burak Can},
  title   = {{SkyInSAR}},
  year    = {2026},
  version = {1.1.0},
  url     = {https://github.com/bcankara/SkyInSAR}
}
```
