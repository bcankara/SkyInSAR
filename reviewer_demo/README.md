# Quick end-to-end test (temporary, for the review of the SkyInSAR paper)

This folder lets anyone run SkyInSAR from openEO interferograms to a MintPy time series in a few minutes, without a CDSE, NASA Earthdata or Copernicus CDS account. It will be removed from the repository after the review of the paper; it is not part of the PyPI package.

```bash
pip install "skyinsar[mintpy]==1.1.0" mintpy==1.6.4
git clone https://github.com/bcankara/SkyInSAR.git
bash SkyInSAR/reviewer_demo/run_demo.sh            # output: SkyInSAR/reviewer_demo/demo_out
```

In Google Colab, run the same three lines with a leading `!`.

The script runs `skyinsar build` (orbit files and Copernicus DEM tiles are downloaded from their public buckets) and `skyinsar run` (MintPy `smallbaselineApp.py`), then checks that the stack, the geometry, the run record and the MintPy products exist. It ends with `DEMO PASSED` or `DEMO FAILED` and the run times. On a laptop it took about 1 min for `build` and 3 min for MintPy, with a peak memory of about 5 GB.

## Data

`data/` holds 7 interferograms (5 dates, 2026-05-02 to 2026-05-20) of one Sentinel-1 burst (track 44, ascending, burst 92601, sub-swath IW1, VV). They are the unmodified GeoTIFFs produced by the CDSE openEO process `sentinel1_sar_interferogram` for the first five dates of one of the test stacks of the paper, as downloaded by `skyinsar download`. The job metadata files (`job-results_*.json`) are not included, because they contain time-limited download links; the script therefore passes the burst ID and sub-swath to `skyinsar build`.

The stack is cut to 5 dates to keep the test short. Its velocities are not comparable to the results of the paper, which use the full stacks; the full data of the paper are in the verification package on Zenodo (https://doi.org/10.5281/zenodo.24974244).

Tropospheric correction is off (`troposphericDelay.method=no`) so that no account is needed. To try the default OPERA correction, add a NASA Earthdata login to `~/.netrc` and remove that option from the script.

## Attribution and terms

Contains modified Copernicus Sentinel data (2026), processed with the openEO service of the Copernicus Data Space Ecosystem. Copernicus Sentinel data are free to use under the Copernicus data licence (Commission Delegated Regulation (EU) No 1159/2013). The script and this text are covered by the licence of the repository (GPL-3.0-or-later).
