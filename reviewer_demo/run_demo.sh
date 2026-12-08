#!/usr/bin/env bash
# End-to-end test of SkyInSAR on a small stack, without any account.
#
#   bash reviewer_demo/run_demo.sh [OUTPUT_DIR]
#
# Needs: skyinsar with MintPy (pip install "skyinsar[mintpy]==1.0.0" mintpy==1.6.4)
# and internet access for the public Sentinel-1 orbit files and Copernicus DEM tiles.
# The openEO step (search/submit/download) is skipped: the 7 interferograms it
# would produce are stored in reviewer_demo/data.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="$HERE/data"
OUT="${1:-$HERE/demo_out}"

command -v skyinsar >/dev/null || { echo "skyinsar not found. Install: pip install \"skyinsar[mintpy]==1.0.0\" mintpy==1.6.4"; exit 1; }
command -v smallbaselineApp.py >/dev/null || { echo "MintPy not found. Install: pip install mintpy==1.6.4"; exit 1; }

echo "== SkyInSAR $(skyinsar --version 2>&1 | awk '{print $NF}'), input: $(ls "$DATA"/*.tif | wc -l) GeoTIFFs"
skyinsar doctor || true
t0=$(date +%s)

# 1. MintPy inputs from the openEO GeoTIFFs (burst ID and sub-swath are given
#    because the job metadata files are not stored with the demo data).
#    Tropospheric correction is off, so no NASA Earthdata account is needed.
skyinsar build "$DATA" -o "$OUT" --dem glo30 --overwrite \
    --burst-id 92601 --sub-swath IW1 \
    --ref-lalo 40.83714 14.24755 \
    --mintpy-opt troposphericDelay.method=no
t1=$(date +%s)

# 2. MintPy time series
skyinsar run "$OUT"
t2=$(date +%s)

# 3. Checks
python - "$OUT" <<'EOF'
import json, sys
from pathlib import Path
import h5py, numpy as np

out = Path(sys.argv[1])
fails = []
need = ["inputs/ifgramStack.h5", "inputs/geometryGeo.h5", "mintpy.cfg", "quality.json",
        "skyinsar_build.json", "timeseries.h5", "temporalCoherence.h5", "velocity.h5"]
for n in need:
    if not (out / n).is_file():
        fails.append(f"missing {n}")
if not fails:
    with h5py.File(out / "inputs/ifgramStack.h5") as f:
        n_pairs = f["date"].shape[0]
        dates = sorted({d.decode() for d in f["date"][:].ravel()})
    if (n_pairs, len(dates)) != (7, 5):
        fails.append(f"stack has {n_pairs} pairs and {len(dates)} dates, expected 7 and 5")
    with h5py.File(out / "inputs/geometryGeo.h5") as f:
        for k in ("height", "incidenceAngle", "azimuthAngle", "slantRangeDistance"):
            if k not in f:
                fails.append(f"geometryGeo.h5 has no {k}")
    with h5py.File(out / "velocity.h5") as f:
        v = f["velocity"][:]
    if not np.isfinite(v).any():
        fails.append("velocity.h5 has no finite pixel")
    rec = json.loads((out / "skyinsar_build.json").read_text())
    for k in ("command", "orbit_files", "dem_tiles"):
        if k not in rec:
            fails.append(f"skyinsar_build.json has no key {k}")
if fails:
    print("DEMO FAILED:\n  " + "\n  ".join(fails))
    sys.exit(1)
print(f"DEMO PASSED: {n_pairs} pairs, {len(dates)} dates, all outputs present in {out}")
EOF

echo "Time: build $((t1 - t0)) s, MintPy $((t2 - t1)) s"
echo "Records: $OUT/skyinsar_build.json, $OUT/quality.json, $OUT/skyinsar_run.log"
