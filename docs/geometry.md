# Imaging Geometry and Baseline Reconstruction

SkyInSAR reconstructs all per-pixel viewing geometry, slant range, scene scalars, and per-acquisition perpendicular baselines directly from Sentinel-1 precise orbit state vectors and a digital elevation model (DEM). This document describes the coordinate frames, equations, sign conventions, and the corresponding code functions in `src/skyinsar/`.

## 1. Geodetic Coordinates and Local Frames

### Pixel centres (`grid.py:StackGrid.pixel_centers_lonlat`)

For a north-up grid with affine transform $(x_0, \Delta x, y_0, \Delta y)$ ($\Delta x > 0$, $\Delta y < 0$), pixel $(r, c)$ has centre coordinates:

$$
x_c = x_0 + (c + 0.5)\,\Delta x, \qquad y_r = y_0 + (r + 0.5)\,\Delta y.
$$

If the stack CRS is geographic (`EPSG:4326`), $(\phi, \lambda) = (y_r, x_c)$ directly. For projected grids (such as UTM), `StackGrid.pixel_centers_lonlat` transforms $(x_c, y_r)$ on the fly to WGS84 geodetic $(\phi, \lambda)$ using `pyproj.Transformer`.

### WGS84 geodetic to ECEF (`geometry.py:llh_to_ecef`, `ecef_to_llh`)

Using the WGS84 reference ellipsoid constants in `constants.py` ($a = 6\,378\,137.0\text{ m}$, $e^2 = 6.69437999014\times 10^{-3}$), the prime-vertical radius of curvature at geodetic latitude $\phi$ is:

$$
N(\phi) = \frac{a}{\sqrt{1 - e^2 \sin^2\phi}}.
$$

A ground target at geodetic latitude $\phi$, longitude $\lambda$, and DEM height $h$ maps to Earth-Centred Earth-Fixed (ECEF) coordinates $\mathbf{p} = (X, Y, Z)^\top$:

$$
\mathbf{p} =
\begin{pmatrix}
(N(\phi) + h)\cos\phi\cos\lambda \\
(N(\phi) + h)\cos\phi\sin\lambda \\
(N(\phi)(1 - e^2) + h)\sin\phi
\end{pmatrix}.
$$

The inverse conversion (`ecef_to_llh`) iterates Bowring/Heiskanen's geodetic latitude update up to 12 times until $|\Delta\phi| < 10^{-13}\text{ rad}$.

### DEM heights: orthometric to ellipsoidal (`dem.py:make_height_converter`)

`llh_to_ecef` expects heights above the WGS84 ellipsoid. Copernicus GLO-30 (and NASADEM/SRTM) heights are orthometric (above the EGM2008 or EGM96 geoid), so using them directly would place every ground point $N$ metres too low, where $N$ is the geoid undulation (tens of metres in most regions). `dem.py:prepare_dem` therefore keeps the DEM in its source datum (this is the array written to `geometryGeo.h5:/height`). PyAPS3 interpolates ERA5 delays against geopotential height (geoid-referenced: `pyaps3/era.py:70` reads `gph`, `pyaps3/objects.py:177-180` builds the height scale from `gph` and `pyaps3/objects.py:248-251` evaluates the delay at the DEM heights), so `/height` is written in the DEM's own (orthometric) datum, and the datum is recorded in `DEM_VERTICAL_DATUM`. The default OPERA tropospheric correction also reads `/height`: MintPy's `tropo_opera.py` interpolates the delay cube at those heights. The OPERA TROPO product metadata labels its height axis as WGS84 ellipsoidal (`opera-adt/tropo`, `product_info.py`), but the code that computes the levels (RAiDER `geo_to_ht`, converting ECMWF geopotential height) returns geoid-referenced heights. Writing orthometric `/height` is therefore consistent with how the levels are computed. This reading comes from the source code; it has not been checked against a delay measurement. `geometry.py:compute_stack_geometry` converts the heights only for the geometry computation:

$$
h = H + N(\phi, \lambda),
$$

with $N$ taken from the PROJ geoid grids `us_nga_egm08_25.tif` (EGM2008, `EPSG:3855`) or `us_nga_egm96_15.tif` (EGM96, `EPSG:5773`) through `pyproj.Transformer` (`EPSG:4326+3855` to `EPSG:4979`). The converted height is used for the ground point of every pixel, for the scene centre and for the subsampled baseline grid, so slant range, incidence, azimuth and perpendicular baseline all refer to the same ground point.

- The datum comes from the `vertical_datum` attribute of the array returned by `prepare_dem` or from the `dem_datum` argument. `ellipsoid` needs no conversion. An `unknown` datum is not corrected (a warning is logged and `GEOID_CORRECTION` says so); pass `--dem-datum` to fix it.
- Unless `offline` is set, the PROJ network is enabled for the lookup, so pyproj fetches only the needed grid tiles and caches them in its user data directory. With `offline`, or when the grid cannot be found, the build stops with `GEOID-UNAVAILABLE` (install the grid with `projsync --file us_nga_egm08_25`). PROJ otherwise falls back silently to a no-op "ballpark" transformation, so `make_height_converter` probes the grid and refuses that case. `apply_geoid=False` in `compute_stack_geometry` is the explicit opt-out.
- `compute_stack_geometry` returns the applied model in `result["geoid"]` and in `scene["GEOID_MODEL"]` / `scene["GEOID_CORRECTION"]`.
- Effect of the correction: the slant range shortens by about $N\cos\theta$, the incidence angle changes only marginally, and the azimuth angle and the mean perpendicular baselines are practically unaffected. The slant range is the quantity that matters in practice.

### Local ENU basis (`geometry.py:enu_basis`)

At geodetic $(\phi, \lambda)$, the orthonormal East, North, and Up unit vectors in ECEF are:

$$
\hat{\mathbf{e}} =
\begin{pmatrix}
-\sin\lambda \\
\cos\lambda \\
0
\end{pmatrix}, \qquad
\hat{\mathbf{n}} =
\begin{pmatrix}
-\sin\phi\cos\lambda \\
-\sin\phi\sin\lambda \\
\cos\phi
\end{pmatrix}, \qquad
\hat{\mathbf{u}} =
\begin{pmatrix}
\cos\phi\cos\lambda \\
\cos\phi\sin\lambda \\
\sin\phi
\end{pmatrix}.
$$

### Ellipsoidal `EARTH_RADIUS`, `HEIGHT`, and geodetic `HEADING`

At the scene-centre zero-Doppler satellite state $(\mathbf{r}_c, \mathbf{v}_c)$:

- `ecef_to_llh(pos_c)` returns the satellite's geodetic latitude $\phi_{\text{sat}}$ and ellipsoidal height $H = \text{HEIGHT}$ above the $h = 0$ WGS84 surface.
- `ellipsoid_radius_at_lat(lat_sat)` computes $\text{EARTH\_RADIUS} = \|\mathbf{p}(\phi_{\text{sat}}, 0, 0)\|_2$ on the $h = 0$ ellipsoid, independent of terrain elevation.
- `heading_at(pos_c, vel_c)` evaluates the ground-track heading clockwise from geodetic north using the geodetic ENU frame at $(\phi_{\text{sat}}, \lambda_{\text{sat}})$:

$$
\psi = \operatorname{atan2}(\mathbf{v}_c \cdot \hat{\mathbf{e}}_{\text{sat}},\; \mathbf{v}_c \cdot \hat{\mathbf{n}}_{\text{sat}}).
$$

## 2. Eight-Point Lagrange Orbit Interpolation

Sentinel-1 `AUX_POEORB` (and fallback `AUX_RESORB`) orbit files store ECEF state vectors $(\mathbf{r}_k, \mathbf{v}_k)$ at 10-second intervals (`orbit.py:Orbit.from_eof`). Times are stored in `float64` seconds relative to the first loaded state vector (`Orbit.epoch`) to preserve sub-microsecond precision.

For any query time $t \in [t_0, t_{M-1}]$, `orbit.py:Orbit.interpolate` selects a centered window of $n = 8$ consecutive state vectors (`Orbit.ORDER = 8`) starting at $i_0 = \operatorname{clip}(\operatorname{searchsorted}(t) - 4,\; 0,\; M - 8)$, and evaluates the Lagrange basis weights:

$$
w_j(t) = \prod_{\substack{m = 0 \\ m \neq j}}^{7} \frac{t - t_{i_0 + m}}{t_{i_0 + j} - t_{i_0 + m}}, \qquad j = 0, \dots, 7.
$$

The interpolated satellite position and velocity are:

$$
\mathbf{r}(t) = \sum_{j=0}^{7} w_j(t)\,\mathbf{r}_{i_0 + j}, \qquad
\mathbf{v}(t) = \sum_{j=0}^{7} w_j(t)\,\mathbf{v}_{i_0 + j}.
$$

On a 10-second Sentinel-1 orbit sampled from an analytic circular orbit, 8-point Lagrange interpolation reproduces satellite position to better than $10^{-3}\text{ m}$.

## 3. Zero-Doppler Solver

For each ground target $\mathbf{p}$ in ECEF, the zero-Doppler acquisition time $t^*$ satisfies the orthogonality of the range vector $\mathbf{d}(t) = \mathbf{r}(t) - \mathbf{p}$ and the satellite velocity $\mathbf{v}(t)$:

$$
f(t) = (\mathbf{r}(t) - \mathbf{p}) \cdot \mathbf{v}(t) = 0.
$$

Its time derivative is:

$$
f'(t) = \|\mathbf{v}(t)\|^2 + (\mathbf{r}(t) - \mathbf{p}) \cdot \mathbf{a}(t),
$$

where the satellite acceleration is approximated by the two-body Earth gravity term ($\mu = \text{GM\_EARTH} = 3.986004418\times 10^{14}\text{ m}^3\text{s}^{-2}$):

$$
\mathbf{a}(t) = -\frac{\mu}{\|\mathbf{r}(t)\|^3}\,\mathbf{r}(t).
$$

`orbit.py:Orbit.geo2rdr` solves $f(t) = 0$ via vectorized Newton iteration starting from the burst azimuth time $t_0$:

$$
t_{k+1} = t_k - \frac{f(t_k)}{f'(t_k)},
$$

until $\max_i |t_{k+1,i} - t_{k,i}| < 10^{-9}\text{ s}$ (default `tol = 1e-9`, `max_iter = 30`). In `geometry.py:compute_stack_geometry`, `geo2rdr` is evaluated in row chunks and only on pixels with finite DEM heights; pixels where the DEM is `NaN` remain `NaN` in all geometry rasters.

## 4. Slant Range Distance

At the converged zero-Doppler time $t^*$ (`orbit.py:Orbit.geo2rdr`), the per-pixel slant range distance is:

$$
R = \|\mathbf{r}(t^*) - \mathbf{p}\|_2.
$$

`writer.py:write_geometry_geo_h5` writes the full 2D array to `inputs/geometryGeo.h5:/slantRangeDistance` (`float32`, unit `m`, LZF-compressed). Two scene-level scalar attributes are also recorded in HDF5 root metadata (`geometry.py:compute_stack_geometry`):

- `STARTING_RANGE`: $\min R$ over all valid stack pixels.
- `SLANT_RANGE_DISTANCE`: $R$ at the centre pixel $(L/2, W/2)$.

## 5. Viewing Angle Definitions

Let the unit ground-to-satellite line-of-sight (LOS) vector at target $\mathbf{p}$ be:

$$
\hat{\mathbf{l}} = \frac{\mathbf{r}(t^*) - \mathbf{p}}{\|\mathbf{r}(t^*) - \mathbf{p}\|_2}.
$$

`geometry.py:los_angles` computes two angles in degrees:

1. **Incidence angle** (`geometryGeo.h5:/incidenceAngle`), measured from the WGS84 ellipsoid normal $\hat{\mathbf{u}}$:

$$
\theta_{\text{inc}} = \arccos\!\left(\operatorname{clip}(\hat{\mathbf{l}} \cdot \hat{\mathbf{u}},\;-1,\;1)\right) \cdot \frac{180}{\pi}.
$$

2. **LOS azimuth angle** (`geometryGeo.h5:/azimuthAngle`), following the MintPy convention: measured from geographic north, **positive anti-clockwise** (toward west):

$$
\alpha_{\text{az}} = \operatorname{atan2}\!\left(-\hat{\mathbf{l}} \cdot \hat{\mathbf{e}},\;\hat{\mathbf{l}} \cdot \hat{\mathbf{n}}\right) \cdot \frac{180}{\pi}.
$$

For right-looking Sentinel-1 passes, an ascending pass (satellite flying roughly north, looking east, so ground-to-satellite points roughly west) gives $\alpha_{\text{az}} \approx +100^\circ$, and a descending pass (satellite flying roughly south, looking west, so ground-to-satellite points roughly east) gives $\alpha_{\text{az}} \approx -100^\circ$. This matches MintPy's `heading2azimuth_angle` relation $\alpha_{\text{az}} = -(\psi - 90^\circ)$ wrapped to $(-180^\circ, 180^\circ]$.

## 6. Perpendicular Baseline and Sign Convention

For a ground target $\mathbf{p}$ imaged at reference state $(\mathbf{r}_1, \mathbf{v}_1)$ and secondary zero-Doppler position $\mathbf{r}_2$, define the reference look vector and orbit separation vector:

$$
\mathbf{L} = \mathbf{p} - \mathbf{r}_1, \qquad
\hat{\mathbf{L}} = \frac{\mathbf{L}}{\|\mathbf{L}\|_2}, \qquad
\mathbf{B} = \mathbf{r}_2 - \mathbf{r}_1.
$$

`geometry.py:perpendicular_baseline` returns the linear projections of $\mathbf{B}$ on the look direction and on the cross-track direction perpendicular to it:

$$
B_\parallel = \mathbf{B} \cdot \hat{\mathbf{L}}, \qquad
\hat{\mathbf{n}}_\perp = \frac{\hat{\mathbf{L}} \times \hat{\mathbf{v}}_1}{\|\hat{\mathbf{L}} \times \hat{\mathbf{v}}_1\|}, \qquad
B_\perp = \mathbf{B} \cdot \hat{\mathbf{n}}_\perp .
$$

This is not $\sqrt{\|\mathbf{B}\|^2 - B_\parallel^2}$: that value also contains the along-track component $B_\text{along} = \mathbf{B}\cdot\hat{\mathbf{v}}_1$ (tens of metres between Sentinel-1 zero-Doppler positions), which does not change the topographic phase sensitivity and biases MintPy's DEM-error estimate (synthetic ray-trace with $\mathbf{B} = [30, 40, 60]$ m: 8.28 m recovered instead of 10 m; with the projection, exactly 10 m). $B_\text{along}$ is stored per date as `balong_mean`; MintPy receives only $B_\perp$. The sign of $\hat{\mathbf{L}}\times\hat{\mathbf{v}}_1$ gives $B_\perp = +B_{\text{geom}}$ with $B_{\text{geom}} = \mathbf{B}\cdot\hat{\mathbf{n}}_\perp$, where $\hat{\mathbf{n}}_\perp$ is perpendicular to the look direction, in the plane of look and local up, pointing away from the ground.

SNAP's DIMAP `Baselines` element reports $\operatorname{sign}(B_\perp)\sqrt{B_\perp^2 + B_\text{along}^2}$. The SNAP cross-check (`snap_header.crosscheck_baselines`) therefore compares SNAP with this value built from the pair differences $B(d_2) - B(d_1)$ of both components (both are linear, hence additive); the reconstructed value is meant to reproduce SNAP's up to the effects listed below. The record keeps `reconstructed_bperp_m`, `reconstructed_balong_m` and `reconstructed_snap_equivalent_m` per pair.

**Derivation.** MintPy models the topographic residual as

$$
d_{\text{LOS}} = \frac{B_\perp}{R\sin\theta}\,\Delta z
$$

(`mintpy/dem_error.py:372`, `G_geom = pbase / (range_dist * sin_inc_angle)`; `ts_cor = ts0 - G0[:, 0] * delta_z` at line 267), with LOS displacement $d = -(R_2 - R_1)$, positive toward the satellite (`mintpy/ifgram_inversion.py:910-911`, `phase2range = -wavelength / (4 pi)`), and $\Delta z$ = true height minus DEM height (`mintpy/cli/dem_error.py:31-34`: `add.py demErr_msk.h5 dem.h5 -o demNew.h5`). A target raised by $\Delta z$ moves by $\Delta z/\sin\theta$ along $\hat{\mathbf{n}}_\perp$, so $R_2$ decreases relative to $R_1$ by $\Delta z\,B_{\text{geom}}/(R\sin\theta)$:

$$
d = +\frac{\Delta z\,B_{\text{geom}}}{R\sin\theta}.
$$

MintPy recovers $+\Delta z$ only if $B_\perp = +B_{\text{geom}}$.

### Pair baselines and triangle closure

`geometry.py:compute_stack_geometry` computes the mean perpendicular baseline $B_\perp(d)$ of every acquisition date $d$ relative to the stack reference date $d_{\text{ref}}$ (earliest date by default, or `--ref-date`). The mean leaves out pixels at exactly 0 m (open sea in the global DEMs) unless there is no other pixel. In `writer.py:write_ifgram_stack_h5` / `_finalize_ifgram_stack_h5`, each interferogram pair $(d_1, d_2)$ receives:

$$
B_\perp(d_1, d_2) = B_\perp(d_2) - B_\perp(d_1)
$$

with no secondary sign flip. Forming pair baselines from single-reference date baselines guarantees exact triangle closure:

$$
B_\perp(d_1, d_2) + B_\perp(d_2, d_3) - B_\perp(d_1, d_3) = 0.
$$

### Sign convention status and SNAP cross-check

Status: **verified** by (i) the derivation above, (ii) agreement with SNAP's own baselines and (iii) an orbit ray-trace. The sign is locked by synthetic unit tests (`tests/test_geometry.py:TestPerpendicularBaselineSignConvention`).

- SNAP's DIMAP baselines (tag 65000) have this sign: the pair baseline reconstructed here equals $+B_{\text{SNAP}}$, not $-B_{\text{SNAP}}$.
- A ray-trace with real precise orbits and an iso-range height error of $+50\text{ m}$ recovers a height error of the same sign and size with this sign.

The sign affects only `demErr.h5`, not LOS velocity.

When input GeoTIFFs carry SNAP's DIMAP XML header in private TIFF tag 65000, `snap_header.py:crosscheck_baselines` optionally compares $B_\perp(d_1, d_2)$ with SNAP's `Baselines` entry, without negation (filtering `99999` placeholders) and records the comparison in `skyinsar_build.json` (`snap_crosscheck`: every pair with `reconstructed_m`, `snap_m`, `difference_m`, its `tolerance_m` and `within_tolerance`, plus `ratio_median`/`ratio_min`/`ratio_max` of SNAP over reconstructed baselines for `|B| >= 20` m).

A pair is flagged (and a warning printed) only when $|\Delta B| > \max(2\ \text{m},\ 3\,\%\ |B_\perp|)$ (constants `DEFAULT_TOLERANCE_ABS_M`, `DEFAULT_TOLERANCE_REL`). SNAP reports one baseline per product, evaluated at the scene centre, whereas `bperp_mean` averages over all valid DEM pixels, so a constant offset of a few metres and a small scale difference are expected. The scale difference comes from the evaluation point: SNAP uses the scene centre at zero height, which may lie over the sea (no DEM) at a smaller incidence angle than the land pixels, so the ratio SNAP / reconstructed is expected to differ from 1 by a few per cent. Evaluated at the centre pixel at $h = 0$ the two should agree more closely. The baseline computation is unchanged; the explanation is stored as `note` in the record.

## 7. TOP / BOTTOM Azimuth-Time Row Ordering

To compute `bperp_top` and `bperp_bottom` per acquisition, `geometry.py:compute_stack_geometry` evaluates the reference zero-Doppler time $t_{\text{ref}}(r, c)$ on a subsampled grid (`baseline_step = 50`, always including the last row and column).

For each sampled row $r$ with valid DEM pixels, the mean zero-Doppler azimuth time is $\bar{t}_r = \operatorname{mean}_c t_{\text{ref}}(r, c)$. The TOP and BOTTOM rows are selected strictly by **azimuth acquisition time**, not geographic north/south:

$$
r_{\text{top}} = \arg\min_r \bar{t}_r, \qquad
r_{\text{bottom}} = \arg\max_r \bar{t}_r.
$$

- On an **ascending** pass (satellite flying south to north), the earliest azimuth-time row $r_{\text{top}}$ lies at the **southern** edge of the geocoded raster (largest row index) and $r_{\text{bottom}}$ lies at the northern edge (row 0).
- On a **descending** pass (satellite flying north to south), $r_{\text{top}}$ lies at the **northern** edge (row 0) and $r_{\text{bottom}}$ lies at the southern edge.

## 8. Independent Looks (`NCORRLOOKS`) and Scene Corner Order

MintPy uses `NCORRLOOKS` to weight coherence variance (`weightFunc = var`). `geometry.py:compute_ncorrlooks` computes the number of independent looks for Sentinel-1 IW mode from the openEO range/azimuth look factors ($L_{\text{rg}}, L_{\text{az}}$) and sub-swath single-look spatial resolutions (`constants.py:S1_IW_RESOLUTION`):

$$
N_{\text{corr}} = \max\!\left(1.0,\;\frac{L_{\text{rg}}\,L_{\text{az}}}{f_{\text{rg}}(\text{swath})\,f_{\text{az}}(\text{swath})}\right),
$$

where $f_{\text{rg}} = \Delta r_{\text{res}} / \Delta r_{\text{px}}$ ($\Delta r_{\text{px}} = 2.329562\text{ m}$) and $f_{\text{az}} = \Delta a_{\text{res}} / \Delta a_{\text{px}}$ ($\Delta a_{\text{px}} = 13.932898\text{ m}$).

Corner reference attributes `LAT_REF1..4` and `LON_REF1..4` (`writer.py:_corner_ref_attrs`) follow the MintPy `prep_hyp3` / `save_hdfeos5` convention: `(SW, SE, NW, NE)` for ascending passes and `(NE, NW, SE, SW)` for descending passes, expressed in native grid units (degrees for `EPSG:4326`, metres for UTM).
