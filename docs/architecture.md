# Architecture

## Overview

SkyInSAR sits between the Copernicus Data Space Ecosystem (CDSE) openEO Sentinel-1 interferogram service and [MintPy](https://github.com/insarlab/MintPy). It does not perform SLC coregistration, phase unwrapping, or time-series inversion. Instead, it:

1. Manages the CDSE openEO burst search, SBAS pair generation, batch job submission, monitoring, and download lifecycle.
2. Reconstructs per-pixel viewing geometry, slant range distance, scene metadata, and per-acquisition perpendicular baselines from Sentinel-1 precise orbits and a DEM.
3. Streams raw 3-band openEO GeoTIFFs directly into MintPy's `inputs/ifgramStack.h5` and `inputs/geometryGeo.h5` using pure `h5py` and `numpy`, together with `mintpy.cfg` and a build run record (`skyinsar_build.json`).

![SkyInSAR method overview](assets/method-overview.svg)

## Modules

All package modules live under `src/skyinsar/`:

| Module | Role |
| :--- | :--- |
| `__init__.py` | Package version (`__version__`) and public Python API exports (the workflow functions of `api.py`, the error classes, and `build_stack`, `compute_stack_geometry`, `prepare_dem`, `write_mintpy_config`). |
| `__main__.py` | Entry point enabling `python -m skyinsar`. |
| `cli.py` | Argument parser and dispatch for all 9 subcommands (`search`, `submit`, `status`, `download`, `build`, `run`, `info`, `doctor`, `wizard`), logging setup (third-party loggers capped at `WARNING`), `stdout`/`stderr` separation, and exit-code mapping. |
| `api.py` | Keyword-argument functions behind the commands (`search`, `suggest_submission`, `submit`, `status`, `download`, `build`, `run_mintpy`, `doctor`, `connect`): input checks, date thinning, manifest backup, MintPy pre-run checks. |
| `errors.py` | Error codes with hints and exit codes (`REGISTRY`); `docs/errors.md` is generated from it. |
| `selection.py` | Area of interest reading and checks, edge margin, burst ranking and manifest path naming. |
| `network.py` | SBAS pair planning: date selection, bridge and long pairs, triplet count, per-year table, warnings. |
| `catalogue.py` | Complete retrieval from the CDSE Bursts catalogue (stable order, time splitting, record count check). |
| `quality.py` | Pre-inversion quality report, triplet loop-closure check and optional pair screening. |
| `diagnostics.py` | The read-only checks of `skyinsar doctor`. |
| `banner.py` | Terminal start screen. |
| `art.py` | Logo pixel grid shared by the start screen and the docs. |
| `wizard.py` | Interactive guided terminal workflow built with lazy-imported `questionary` and `rich`; exits with status `2` in non-TTY environments without loading interactive dependencies. |
| `openeo_client.py` | CDSE OData burst catalogue search (`@odata.nextLink` pagination, `S1A/B/C/D`, Shapely `Cov%`, GeoJSON export), HTTP 429/5xx exponential backoff (`with_retry`), chronologically balanced pair batching (`split_pairs_into_groups`), orphan-safe atomic `jobs.json` submission (`started: false -> true`), `--resume`, `--retry` (`superseded_by`), `status` (remote jobs unchanged; reported credits recorded in `jobs.json`), and idempotent atomic `download` (`job-results_<job_id>.json`). |
| `acquisitions.py` | Parses acquisition start timestamps from openEO file names, merges and cross-checks `job-results*.json` parameters across multi-job downloads, and matches timestamps against the public CDSE burst catalogue. |
| `cache.py` | XDG cache directory resolution (`--cache-dir` > `SKYINSAR_CACHE_DIR` > `$XDG_CACHE_HOME/skyinsar` > `~/.cache/skyinsar`) and race-free atomic file writes via PID-tagged `.part` siblings + `os.replace`. |
| `constants.py` | Physical, WGS84, and Sentinel-1 IW mission constants (`S1_WAVELENGTH`, `S1_PRF`, `S1_IW_RESOLUTION`, band indices) and CLI exit codes (`EXIT_*`). |
| `grid.py` | Pure `rasterio` + `pyproj` pair discovery (`discover_pair_tiffs`), `StackGrid` abstraction (geographic EPSG:4326 and projected UTM), CRS and common pixel-lattice enforcement (`compute_common_grid`), on-the-fly UTM-to-WGS84 pixel-centre projection (`pixel_centers_lonlat`), and chunked band reading (`read_band_chunk`). |
| `dem.py` | DEM mosaic and reprojection (`prepare_dem`) for local files/directories/`.zip` archives and AWS Copernicus GLO-30 COG tiles (`tileList.txt` ocean/void filtering, `rasterio.merge.merge` + single bilinear `reproject` to `float32`), vertical datum inference (`detect_dem_vertical_datum`), and DEM NaN fraction guard (`check_dem_nan`). |
| `orbit.py` | Sentinel-1 `AUX_POEORB` / `AUX_RESORB` discovery and download from the public ASF AWS `s1-orbits` bucket with in-memory prefix-listing cache, local cache precedence, `--offline` enforcement, 8-point Lagrange interpolation (`Orbit.interpolate`), and Newton zero-Doppler solver (`Orbit.geo2rdr`). |
| `geometry.py` | Geodetic/ECEF/ENU transforms, ellipsoidal `EARTH_RADIUS`/`HEIGHT` at $h=0$, geodetic `heading_at`, `compute_ncorrlooks`, per-pixel `incidenceAngle` / `azimuthAngle` / `slantRangeDistance`, azimuth-time-ordered TOP/BOTTOM baselines, and per-acquisition perpendicular baselines (`perpendicular_baseline`, MintPy DEM-error sign convention `Bperp = +B_geom`). |
| `snap_header.py` | Lightweight TIFF/BigTIFF reader for private tag 65000 (SNAP DIMAP XML), reading `Baselines` and `geolocationGridPoint` while filtering `99999` placeholder sentinels, and cross-checking reconstructed pair baselines (`crosscheck_baselines`). |
| `provenance.py` | `process_provenance` record taken at every submission (namespace, UTC fetch time, SHA-256 of the UDP JSON, best-effort GitHub commit of the UDP and `.cwl` files, library versions); network failures are non-fatal. `build` copies the blocks of `jobs.json` into `skyinsar_build.json`. |
| `writer.py` | Pure `h5py` + `numpy` direct HDF5 writer (`write_ifgram_stack_h5`, `write_geometry_geo_h5`), MintPy root-attribute assembly (`build_root_attributes`), `build_stack` orchestrator, and wall-clock timing / peak-memory run record (`skyinsar_build.json`). |
| `reference.py` | `--ref-lalo` handling: `lalo_to_yx` (MintPy's pixel rule), `check_reference_lalo` (`REF-OUTSIDE-GRID`, `REF-INVALID-PIXEL`), `read_reference_used`. |
| `config.py` | Writes `mintpy.cfg` (`write_mintpy_config`) configured for pre-built HDF5 inputs with `--overwrite` protection. |

## Data Flow

### Cloud stage (`search` -> `submit` -> `status` -> `download`)

```text
CDSE OData Bursts API (public, no login)
        │  search (--geojson, Cov%)
        ▼
CDSE openEO backend (OIDC login, sentinel1_sar_interferogram)
        │  submit (--max-pairs-per-job 6, atomic jobs.json, --resume / --retry)
        │  status (records credits, --logs, --wait, exit 4 while pending)
        │  download (idempotent, atomic .part, job-results_<job_id>.json)
        ▼
raw/ directory: 3-band GeoTIFFs (wrapped, unwrapped, coherence) + job-results_*.json
```

### Local build stage (`skyinsar build`)

```text
raw/ (3-band GeoTIFFs + job-results_*.json)
  1. discover_pair_tiffs()       sort (date1, date2), reject date1 >= date2 & duplicates
  2. compute_common_grid()       verify >= 3 bands, identical CRS, common pixel lattice;
                                 compute exact integer read Windows (zero resampling)
  3. _resolve_acquisitions()     acquisitions.json / XDG cache / CDSE burst catalogue
  4. load_orbits()               local cache / ASF s1-orbits bucket (AUX_POEORB > RESORB)
  5. prepare_dem()               local or Copernicus GLO-30 -> merge + single bilinear reproject
  6. write_ifgram_stack_h5()     stream Band 2 (unwrapPhase) & Band 3 (coherence) in row chunks
                                 into staged inputs/ifgramStack.h5; record valid_phase_mask and
                                 the per-pixel count of valid pairs (pairs kept in the network);
                                 mask_by_unw_count() then sets pixels with count <=
                                 int(--min-unw-ratio x n_dates) to 0 (count rule, off by default)
     (before 6, right after step 2: compute_quality() reads one triplet's three files at a
      time, GDAL cache capped at 256 MB, and screening fixes dropIfgram; then
      check_reference_lalo() validates --ref-lalo against the pairs kept in the network)
  7. check_dem_nan()             enforce DEM NaN <= 5% on valid_phase_mask (abort on failure)
  8. compute_stack_geometry()    per-pixel incidence, azimuth, slantRangeDistance;
                                 per-date perpendicular baselines & scene attributes
  9. finalize & atomic commit    write bperp & root attrs, write staged geometryGeo.h5 (LZF),
                                 atomically os.replace() both HDF5 files into <out>/inputs/
 10. write_mintpy_config()       write <out>/mintpy.cfg
 11. crosscheck_baselines()      optional SNAP tag 65000 baseline comparison (99999 guarded)
 12. skyinsar_build.json         write wall-clock step timings, peak memory, orbits, DEM tiles
```

## Key Design Decisions

### Direct HDF5 writing without MintPy import

`writer.py` writes `inputs/ifgramStack.h5` and `inputs/geometryGeo.h5` directly with `h5py` and `numpy`. This removes the need to split raw openEO GeoTIFFs into separate unwrapped/coherence files, eliminates `.rsc` sidecars, keeps disk usage low via row-chunk streaming, and lets `skyinsar` run in lightweight `pip` environments where MintPy is not installed.

### How MintPy loads pre-built stacks

`skyinsar run` starts `smallbaselineApp` at `modify_network` when `inputs/ifgramStack.h5` and `inputs/geometryGeo.h5` exist, so MintPy's `load_data` step (which has no files to load for pre-built inputs and prints "No data files found" warnings) is skipped; MintPy finds the files through `check_loaded_dataset()`. `mintpy.cfg` still sets `mintpy.load.processor = hyp3`, `mintpy.load.autoPath = no`, and `auto` for every `mintpy.load.*File` key (both HDF5 files carry root attribute `PROCESSOR = "isce"`) so a hand-started `smallbaselineApp.py mintpy.cfg` also works. `reference.py` holds the `--ref-lalo` checks and reads the reference point MintPy stored (`REF_LAT`/`REF_LON`) for `skyinsar run`.

### Value-preserving integer windowing

Burst interferograms belonging to one stack share a CRS and pixel lattice and differ only slightly in outer extent. `grid.py:compute_common_grid` computes their exact spatial intersection and reads every pair with an integer `rasterio.windows.Window`, so unwrapped phase and coherence values are never resampled. Only non-finite / NoData pixels are mapped to `0.0` as expected by MintPy.

### Mandatory internal checks during `build`

Rather than relying on a separate post-hoc validator, `build` enforces five invariants before committing outputs:

1. **Grid & CRS consistency:** all pairs share the same CRS, pixel spacing, integer pixel lattice, and have at least 3 bands (`grid.py`).
2. **Acquisition & orbit completeness:** every date present in any pair has both burst acquisition metadata (including `azimuth_time`) and a covering orbit file (`writer.py`, `geometry.py`).
3. **DEM coverage guard:** the fraction of NaN DEM pixels over valid unwrapped-phase pixels must not exceed `5%` (`dem.py:check_dem_nan`).
4. **Finite geometry and baselines:** all computed incidence angles, azimuth angles, slant ranges, scene scalars, and pair `bperp` values are checked for finiteness (`geometry.py`, `writer.py`).
5. **SNAP sentinel filtering:** `99999` placeholder values in SNAP DIMAP headers are ignored with a warning (`snap_header.py`).

If any check fails, staged `.part` files are deleted and `skyinsar build` exits with code `1` without leaving partial HDF5 outputs behind.

### Offline reproducibility and atomic I/O

Every cache write, manifest update, downloaded GeoTIFF, and HDF5 output is written to a PID-and-nonce-tagged `.part` file in the destination directory and committed via `os.replace`. Passing `--offline` to `skyinsar build` guarantees zero network calls; any missing orbit, DEM tile, or acquisition table fails explicitly with an informative error.

## Exit Codes

| Code | Constant | Meaning |
| :---: | :--- | :--- |
| `0` | `EXIT_OK` | Success (including bare invocation and `--help`) |
| `1` | `EXIT_ERROR` | Data/operational error (internal build check failed, remote job failed/canceled) |
| `2` | `EXIT_USAGE` | Invalid CLI usage/arguments, or `wizard` run without a TTY |
| `3` | `EXIT_EXISTS` | Target output or manifest already exists without `--overwrite` |
| `4` | `EXIT_PENDING` | No errors, but remote openEO jobs are still pending/running |
| `130` | `EXIT_INTERRUPT` | Interrupted by `Ctrl-C` |

## Tests

The test suite under `tests/` runs completely offline using mocked network calls and synthetic `rasterio` GeoTIFF / `.EOF` fixtures (`tests/conftest.py`):

- Cloud side: catalogue search and paging, burst selection, network planning and date thinning, credit estimate and safety, job submission, waiting and retries.
- Build side: grid, DEM and geoid, orbits, geometry, HDF5 writer, `mintpy.cfg`, quality report and build checks.
- Interface: CLI, Python API, `run`, `doctor`, wizard, error codes and the example notebook.
- Tests requiring real CDSE openEO data are marked `@pytest.mark.realdata` and skipped unless `SKYINSAR_REALDATA` is set.
