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

| Code | Exit | Meaning | What to do |
| --- | --- | --- | --- |
| `USAGE-INVALID` | 2 | Invalid or inconsistent input | Check the command arguments; run `skyinsar <command> --help`. |
| `INPUT-BBOX` | 2 | Invalid bounding box | Pass four numbers with west < east and south < north, in degrees: `--bbox WEST SOUTH EAST NORTH`. |
| `SUBMIT-ARGS-MISSING` | 2 | Required options for a fresh submission are missing | A new submission needs --start, --end, one area (--bbox, --point or --aoi) and --manifest. Pass --track, --burst-id and --sub-swath together, or leave all three out to get a suggested burst. Use `--resume jobs.json` to continue an existing manifest. |
| `INPUT-AOI` | 2 | Invalid or ambiguous area of interest | Give exactly one of --bbox WEST SOUTH EAST NORTH, --point LON LAT or --aoi FILE.geojson (Polygon or MultiPolygon in WGS84, as geometry, Feature or FeatureCollection). |
| `SUBMIT-NO-CANDIDATE` | 2 | No burst can be suggested | Only IW1, IW2 and IW3 bursts with at least two dates are suggested for the chosen direction. Widen the period or the area, try another --direction, or run `skyinsar search` and pass --track, --burst-id and --sub-swath yourself. |
| `SUBMIT-CONFIRM-REQUIRED` | 2 | Confirmation needed but stdin is not interactive | Nothing was submitted. Add --yes to accept the suggested burst(s), use --dry-run to only write the planned pairs, or give --track, --burst-id and --sub-swath yourself. |
| `SUBMIT-LOW-COVERAGE` | 2 | Suggested burst covers too little of the area | Nothing was submitted. Check the table, lower --min-coverage explicitly if the partial coverage is acceptable, or choose a burst yourself with --track, --burst-id and --sub-swath. |
| `SUBMIT-OVER-BUDGET` | 2 | Estimated credits exceed --max-credits | Nothing was submitted. Raise --max-credits, or plan fewer pairs with a shorter period, fewer --connections or --no-bridge. |
| `INPUT-CONFLICT` | 2 | Conflicting options | Remove one of the conflicting options named in the message; see `skyinsar <command> --help-all`. |
| `INPUT-LONG-TOLERANCE` | 2 | --long-baselines needs --long-tolerance | Give the accepted deviation in days with --long-tolerance DAYS (there is no default), for example `--long-baselines 90,365 --long-tolerance 12`. |
| `SUBMIT-NOT-CONNECTED` | 2 | The planned pair network is not connected | Nothing was written or submitted because --require-connected is set and the planned pairs form more than one group of dates. Use fewer or different thinning options, a larger --max-bridge-days, or drop --require-connected. |
| `INPUT-FEW-ACQUISITIONS` | 2 | Fewer than two acquisitions for this burst | Widen the period, or check --track, --burst-id and --sub-swath against `skyinsar search --bbox ... --start ... --end ...`. |
| `INPUT-NO-PAIRS` | 2 | No pairs within the temporal baseline | Increase --max-temporal-baseline or widen the period so consecutive acquisitions fall within the limit. |
| `MANIFEST-MISSING` | 2 | jobs.json manifest not given or not found | Pass the manifest path, positional or with -m/--manifest, for example `skyinsar status jobs.json`. |
| `MANIFEST-NO-JOBS` | 2 | Manifest lists no active jobs | The manifest has no active (non-superseded) jobs. Submit first with `skyinsar submit ... -m jobs.json`. |
| `RUN-DIR-MISSING` | 2 | Build directory not found | Pass the output directory of `skyinsar build`: `skyinsar run <build_dir>`. |
| `CFG-MISSING` | 2 | mintpy.cfg not found in the build directory | Run `skyinsar build RAW_DIR -o OUT --dem glo30` first, or pass the directory that contains mintpy.cfg. |
| `RUN-INPUTS-MISSING` | 2 | inputs/ directory not found | The build directory has no inputs/. Run `skyinsar build` first. |
| `RUN-TROPO-NO-CDS` | 2 | ERA5 tropospheric correction needs Copernicus CDS credentials | mintpy.cfg uses troposphericDelay.method = pyaps, which downloads ERA5 from the Copernicus Climate Data Store. Create ~/.cdsapirc (https://cds.climate.copernicus.eu/how-to-api) or set CDSAPI_URL and CDSAPI_KEY, or choose another method with `skyinsar build --mintpy-opt troposphericDelay.method=opera\|gacos\|height_correlation\|no`. |
| `RUN-TROPO-NO-EARTHDATA` | 2 | OPERA tropospheric correction needs NASA Earthdata credentials | mintpy.cfg uses troposphericDelay.method = opera (SkyInSAR's default), which downloads NASA OPERA L4 TROPO-ZENITH products from ASF. Create a free Earthdata account at https://urs.earthdata.nasa.gov, add the line `machine urs.earthdata.nasa.gov login USER password PASSWORD` to ~/.netrc (chmod 600), or choose another method with `skyinsar build --mintpy-opt troposphericDelay.method=pyaps\|no`. |
| `RUN-TROPO-OPERA-DEPS` | 2 | OPERA tropospheric correction needs asf_search and fsspec | mintpy.cfg uses troposphericDelay.method = opera, which needs the Python packages asf_search and fsspec. Install them with `pip install asf_search fsspec` (or `conda install -c conda-forge asf_search fsspec`), or choose another method with `skyinsar build --mintpy-opt troposphericDelay.method=pyaps\|no`. |
| `INFO-NOT-FOUND` | 2 | Path to inspect does not exist | Check the path passed to `skyinsar info`. |
| `INFO-UNRECOGNISED` | 2 | Input type could not be detected | `skyinsar info` accepts a raw openEO GeoTIFF folder, a build output folder (inputs/*.h5) or a jobs.json manifest. |
| `WIZARD-NO-TTY` | 2 | The wizard needs an interactive terminal | Run the wizard in a terminal, or use subcommands such as `skyinsar build` and `skyinsar search` in scripts. |
| `OUTPUT-EXISTS` | 3 | Output files already exist | Re-run with --overwrite to replace them, or choose another output directory: `skyinsar build RAW_DIR -o OUT --dem glo30 --overwrite`. |
| `MANIFEST-EXISTS` | 3 | Manifest already exists | Pass --overwrite to replace it, or continue with `--resume jobs.json` or `--retry jobs.json`. |
| `MANIFEST-INVALID` | 1 | Manifest is not valid JSON | The jobs.json file is unreadable or damaged. Restore it from a backup or re-create it with `skyinsar submit --dry-run ... --overwrite`. |
| `AUTH-FAILED` | 1 | CDSE authentication failed | Run again and complete the device-code login shown on stderr; check your Copernicus Data Space account. Verify with `skyinsar doctor --online`. |
| `NET-UNREACHABLE` | 1 | Network request failed | Check the internet connection and proxy settings, then retry. For builds with cached data use --offline. Verify with `skyinsar doctor --online`. |
| `NET-RATE-LIMIT` | 1 | Server rate limit (HTTP 429) | Wait a few minutes and run the same command again. If a submission was interrupted, continue it with `skyinsar submit --resume jobs.json`, optionally with a larger --start-delay. |
| `NET-CATALOGUE` | 1 | CDSE catalogue query failed | The public burst catalogue returned an error. Retry later; the catalogue needs no login. |
| `JOB-FAILED` | 1 | One or more remote jobs failed or were canceled | Inspect the logs with `skyinsar status jobs.json --logs`, then re-submit the failed jobs in smaller batches with `skyinsar submit --retry jobs.json`. |
| `SUBMIT-JOB-LIMIT` | 1 | The server's limit of jobs at the same time is reached | Continue later with `skyinsar submit --resume jobs.json`, or add --wait-for-slot to wait for free places. |
| `MANIFEST-BUSY` | 1 | Another `skyinsar submit` is working on this manifest | Let it finish or stop it, then run the command again. |
| `MINTPY-MISSING` | 1 | MintPy is not installed | Install it with `pip install "skyinsar[mintpy]"` or `conda install -c conda-forge mintpy`. |
| `MINTPY-FAILED` | 1 | MintPy exited with an error | Read skyinsar_run.log in the build directory; re-run a single step with `skyinsar run <build_dir> --dostep <step>`. |
| `BUILD-SAME-DIR` | 1 | Output directory equals the input directory | Use a separate directory: `skyinsar build RAW_DIR -o OUT_DIR ...`. |
| `INPUT-DIR-MISSING` | 1 | Input directory does not exist | Check the raw GeoTIFF directory path (the output of `skyinsar download`). |
| `INPUT-EMPTY` | 1 | No openEO pair GeoTIFFs in the input directory | The folder must hold files named like phase_coh_<date1>_<date2>.tif. Fetch them with `skyinsar download jobs.json -o RAW_DIR`. |
| `INPUT-PAIR-ORDER` | 1 | Pair dates are not in increasing order | A file name has date1 >= date2. Remove or rename the offending file. |
| `INPUT-PAIR-DUPLICATE` | 1 | Duplicate interferogram pair | Two files carry the same date pair. Keep one of them. |
| `INPUT-BANDS` | 1 | GeoTIFF has too few bands | Pair files must be 3-band openEO products (phase, unwrapped phase, coherence). Re-download the product. |
| `INPUT-NO-TIMES` | 1 | No acquisition times in the file names | File names must contain timestamps like 20251125T153521. Do not rename the downloaded files. |
| `INPUT-MIXED-BURSTS` | 1 | Job-results files disagree on burst, swath or looks | The folder mixes products of different bursts or processing settings. Build each burst from its own directory. |
| `NETWORK-DISCONNECTED` | 1 | Interferograms form separate groups of dates | Pairs between the groups are missing, so one time series cannot be built. Run `skyinsar submit --retry jobs.json`, download again with `skyinsar download jobs.json -o RAW_DIR --wait`, then build. To use only the largest group now, add `--drop-disconnected`. |
| `INPUT-MIXED-DIRECTIONS` | 1 | Stack mixes orbit directions | Ascending and descending acquisitions cannot be stacked. Use one track per build. |
| `INPUT-BURST-UNKNOWN` | 1 | Burst id or sub-swath unknown | Pass --burst-id and --sub-swath, or keep the job-results*.json files next to the GeoTIFFs. |
| `ACQ-TIME-CONFLICT` | 1 | One date has two different start times | File names disagree on the acquisition time of a date; remove the inconsistent files. |
| `ACQ-NO-MATCH` | 1 | No catalogue record matches an acquisition time | Check --burst-id, --sub-swath and --polarisation; the files must belong to that burst. |
| `ACQ-METADATA-OFFLINE` | 1 | Acquisition metadata not cached (offline) | Run once without --offline to fill the catalogue cache, or place acquisitions.json next to the GeoTIFFs. |
| `ACQ-METADATA-MISSING` | 1 | Acquisition metadata incomplete | A pair date has no catalogue record or azimuth time. Re-run without --offline. |
| `RASTER-UNSUPPORTED` | 1 | GeoTIFF is not a supported geocoded raster | Products must be north-up, geocoded GeoTIFFs with a CRS. Re-download the product; do not reproject or edit it. |
| `GRID-MISMATCH` | 1 | Rasters do not share a CRS or pixel grid | All pairs must come from the same burst and processing run. Build mixed sets separately. |
| `GRID-NO-OVERLAP` | 1 | Rasters have no common footprint | The pair files do not overlap. Check that they belong to one burst. |
| `ORBIT-MISSING` | 1 | No orbit file covers the acquisition | Precise orbits appear about 20 days after acquisition (restituted earlier). Retry later, or supply .EOF files with --orbit-dir. |
| `ORBIT-OFFLINE` | 1 | Orbit file not cached (offline) | Run once without --offline, or place the .EOF files in --orbit-dir. |
| `ORBIT-INVALID` | 1 | Orbit file has too few or unordered state vectors | Delete the damaged .EOF file from the orbit cache and run again. |
| `ORBIT-RANGE` | 1 | Time lies outside the orbit state vectors | The orbit file does not span the acquisition. Remove it from the cache so a covering file is fetched. |
| `ORBIT-NO-CONVERGE` | 1 | Zero-Doppler solution did not converge | Check the DEM and the orbit file for the acquisition date. |
| `DEM-REQUIRED` | 1 | No DEM source given | Pass `--dem glo30` (Copernicus GLO-30) or a local DEM path. |
| `DEM-MISSING` | 1 | DEM source or tiles not found | Check the --dem path; it may be a .tif/.hgt/.dem file, a folder or a .zip. |
| `DEM-OFFLINE` | 1 | DEM data not cached (offline) | Run once without --offline to cache GLO-30 tiles, or pass a local DEM. |
| `DEM-DOWNLOAD` | 1 | Copernicus GLO-30 download failed | Check the connection and retry, or pass a local DEM with `--dem PATH`. |
| `DEM-COVERAGE` | 1 | DEM does not cover the stack footprint | Use a DEM that spans the whole footprint, or `--dem glo30`. |
| `DEM-NAN-FRACTION` | 1 | Too many invalid DEM pixels on the stack grid | Fill voids or use a DEM that covers the footprint. The limit is set with `--max-dem-nan-fraction` (default 0.05). |
| `DEM-CRS` | 1 | DEM has a missing or inconsistent CRS | All DEM tiles need the same defined CRS. Reproject the tiles first. |
| `DEM-GRID-MISMATCH` | 1 | DEM does not match the stack grid | Pass the DEM through `skyinsar build --dem`, which resamples it onto the stack grid. |
| `DEM-EMPTY` | 1 | DEM has no finite elevation values on the grid | Check that the DEM covers the area and is not all nodata. |
| `GEOID-UNAVAILABLE` | 1 | Geoid grid for the DEM heights not available | Allow the PROJ network (run without --offline) so pyproj fetches the grid, or install it with `projsync --file us_nga_egm08_25` (EGM2008) / `us_nga_egm96_15` (EGM96). |
| `UNEXPECTED` | 1 | Unexpected error | Run again with --debug for the full traceback. |
| `REF-OUTSIDE-GRID` | 2 | Reference point is outside the stack grid | Give --ref-lalo LAT LON inside the area covered by the interferograms (the error message lists the grid bounds). |
| `REF-INVALID-PIXEL` | 1 | Reference pixel is not valid in every interferogram used | MintPy needs valid phase in all pairs kept in the network. Pick a stable, coherent pixel with data in every pair, or leave --ref-lalo out so MintPy chooses one automatically. |
| `GEOM-NONFINITE` | 1 | Non-finite geometry or baseline value | Check the orbit files and DEM; delete cached orbits and re-run with `--overwrite`. |
| `GEOM-REF-DATE` | 1 | Reference date is not in the acquisition table | Pass --ref-date as YYYYMMDD of an acquisition in the stack. |
