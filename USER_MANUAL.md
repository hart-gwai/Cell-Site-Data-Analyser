# Cell Site Data Analyser — User Manual (v2.5.0)

## Table of contents

1. [What this plugin does](#1-what-this-plugin-does)
2. [Installation](#2-installation)
3. [QGIS prerequisites](#3-qgis-prerequisites)
4. [Prerequisite layers — structure and how to obtain them](#4-prerequisite-layers--structure-and-how-to-obtain-them)
5. [Workflow overview](#5-workflow-overview)
6. [Opening the plugin](#6-opening-the-plugin)
7. [Main dialog — Input Setup](#7-main-dialog--input-setup)
8. [Step 1 — Prepare Cell Site Data](#8-step-1--prepare-cell-site-data)
9. [Step 2 — Select Time Window and Generate Master Viewsheds](#9-step-2--select-time-window-and-generate-master-viewsheds)
10. [Step 3 — Analysis](#10-step-3--analysis)
11. [Methodology — geometry, cascade, and viewsheds](#11-methodology--geometry-cascade-and-viewsheds)
12. [Manage Viewshed Symbology](#12-manage-viewshed-symbology)
13. [Viewshed Time Viewer](#13-viewshed-time-viewer)
14. [Outputs and folder structure](#14-outputs-and-folder-structure)
15. [Interpreting results](#15-interpreting-results)
16. [Tips and troubleshooting](#16-tips-and-troubleshooting)

---

## 1. What this plugin does

The **Cell Site Data Analyser** is a QGIS plugin for Search & Rescue (SAR), law enforcement, and spatial analysts working with mobile network ping data (Call Detail Records / CDRs).

**The problem:** Raw cell pings describe theoretical coverage wedges — pie slices or donut bands from a tower, based on azimuth and estimated distance (Timing Advance). These ignore terrain and do not automatically combine evidence across time.

**The solution:** This plugin combines three ideas:

1. **Geometry** — Build arc polygons from ping parameters (azimuth + inner/outer radius).
2. **Topography** — Use a Digital Elevation Model (DEM) and the Visibility Analysis plugin to compute line-of-sight viewsheds from each tower.
3. **Temporal cascade** — Group pings by time and intersect overlapping arcs to find the highest-probability location where multiple towers agree.

The final **Combined Viewshed** rasters show ground that is both **inside the cascaded geometric overlap** and **topographically visible from all involved towers**.

---

## 2. Installation

### From GitHub Release (recommended)

1. Go to [GitHub Releases](https://github.com/hart-gwai/Cell-Site-Data-Analyser/releases) and open the latest stable release (e.g. **v2.5.0**).
2. Download **`Cell_Site_Data_Analyser_v2.5.0.zip`**.
3. In QGIS: **Plugins → Manage and Install Plugins → Install from ZIP**.
4. Select the zip file and confirm.
5. Enable **Cell Site Data Analyser** under the **Installed** tab.

### Requirements

- **QGIS 3.22** or newer
- **Visibility Analysis** plugin (see [Section 3](#3-qgis-prerequisites))

---

## 3. QGIS prerequisites

Before using the plugin, set up the following in QGIS.

### 3.1 Visibility Analysis plugin (required)

The Cell Site Data Analyser does **not** compute viewsheds itself. It calls algorithms from the **Visibility Analysis** plugin by Zoran Čučković:

- `visibility:createviewpoints`
- `visibility:viewshed`

**Install:**

1. **Plugins → Manage and Install Plugins**
2. Search for **Visibility Analysis**
3. Install and enable it
4. Restart QGIS if Step 2 reports missing algorithms

Without this plugin, master viewshed generation will fail immediately.

### 3.2 Digital Elevation Model — DEM (required)

| Requirement | Detail |
|-------------|--------|
| **Format** | GeoTIFF or other QGIS-readable raster |
| **CRS** | **Projected, in metres** (e.g. Hong Kong 1980 / **EPSG:2326**) |
| **Must NOT be** | Geographic degrees (e.g. WGS84 / EPSG:4326 as the DEM CRS) |

Step 1 asks you to select two rasters:

- **DEM (ground)** — ground level at the site
- **DSM (roof/surface)** — roof level on a building, or ground/surface level where there is no building

The main window also has **DEM (ground)** and **DSM (roof/surface)** selectors. Step 1 starts with those choices. Step 2 uses the DSM selected in Step 1 for master viewshed generation.

Visibility Analysis treats observer height as metres **above the raster cell**, not as absolute elevation.

**Load the DEM and DSM** into your QGIS project before running Step 1.

### 3.3 Save your QGIS project first

All outputs are written to folders **next to your saved project file** (`.qgs` / `.qgz`). If the project is unsaved, the plugin cannot determine where to write files and will error.

### 3.4 Optional layers

| Layer | Used in | Purpose |
|-------|---------|---------|
| **Building footprints** (polygons) | Step 1 | Assign tower names when CSV has no Site ID |
| **Search Area / AOI** (polygon) | Step 1 | Estimate min/max radius when Timing Advance is unavailable |

These are described in [Section 4](#4-prerequisite-layers--structure-and-how-to-obtain-them).

---

## 4. Prerequisite layers — structure and how to obtain them

### 4.1 DEM (Digital Elevation Model)

**Structure:** Single-band raster where each cell value = ground elevation in metres.

**Typical sources:**

- National or regional survey agencies (e.g. Hong Kong Lands Department 5 m or 20 m DTM)
- SRTM, Copernicus DEM, or LiDAR-derived products reprojected to your local projected CRS
- Local SAR team terrain holdings

**Preparation in QGIS:**

1. **Layer → Add Layer → Add Raster Layer**
2. Verify CRS is projected metres: **Layer Properties → Information → CRS**
3. If needed: **Raster → Projections → Warp (Reproject)** to e.g. EPSG:2326

**Quality tips:** Ensure the DEM covers all tower locations and your search area. NoData gaps at tower sites will cause viewshed generation to skip or fail for those towers.

---

### 4.2 Building footprints (optional)

**Structure:** Polygon layer with at least one name/text field.

| Field (examples) | Purpose |
|------------------|---------|
| `BuildingNameEN` | Default auto-guessed name field |
| `BuildingNameTC`, `BuildingName` | Alternatives auto-detected |

**Typical sources:**

- Government open data (building polygons with bilingual names)
- OSM building extracts
- Internal agency GIS holdings

**How Step 1 uses it:** When **Fill Cell_Site from building polygons** is enabled, each ping point is spatially joined to the building it falls inside. The building name becomes the `Cell_Site` tower ID. If no building intersects the ping, an ID like `UNLOCATED_22.12345_114.56789` is assigned.

---

### 4.3 Search Area / AOI polygon (optional)

**Structure:** Single or multi-part polygon defining the operational search area.

**Typical sources:**

- Drawn in QGIS (**Layer → Create Layer → New Shapefile Layer** or memory layer)
- Imported from KML, GeoPackage, or agency boundary datasets
- Buffer around last known position, trail, or incident point

**How Step 1 uses it (No Timing Advance + AOI mode):**

For each ping at tower location **T**:

- **Min radius** = shortest distance from **T** to the AOI polygon boundary (metres, in EPSG:2326)
- **Max radius** = greatest distance from **T** to any vertex of the AOI polygon

This creates a wedge that spans from the nearest edge of the search area to the farthest corner — a reasonable geometric bound when distance-from-tower data is unavailable.

---

### 4.4 CSV ping data (your primary input)

**Structure:** Table with one row per ping/event. Minimum requirements depend on mode — see [Step 1](#8-step-1--prepare-cell-site-data).

**Typical sources:**

- Mobile network operator CDR exports
- Law enforcement cell-site dumps
- Processed SAR ping spreadsheets

**Coordinate note:** Longitude/Latitude are typically WGS84 (EPSG:4326). The plugin converts internally to EPSG:2326 for geometric analysis in Hong Kong workflows.

**Timestamp formats supported:** `YYYY-MM-DD HH:MM:SS`, `DD/MM/YYYY HH:MM:SS`, `DD-MM-YYYY HH:MM:SS`, and similar variants.

---

## 5. Workflow overview

```
CSV file
   │
   ▼
┌─────────────────────────────────────┐
│  Step 1 — Prepare Cell Site Data    │  → Prepared_Ping_Layer (points, WGS84)
└─────────────────────────────────────┘
   │
   ▼
┌─────────────────────────────────────┐
│  Step 2 — Select Time Window and Generate Master Viewsheds │  → Master Viewshed/ (360° rasters, shared)
└─────────────────────────────────────┘
   │
   ▼
┌─────────────────────────────────────┐
│  Step 3 — Analysis                  │  → Arc polygons + Combined Viewshed rasters
└─────────────────────────────────────┘
   │
   ├── Manage Viewshed Symbology (optional styling)
   └── Viewshed Time Viewer (optional time scrubbing / video)
```

**Important:** Step 2 masters are **shared across all scenarios** in the project (one `Master Viewshed` folder). Step 1 and Step 3 outputs are **scenario-specific** (suffix derived from TA/AOI/fixed-radius mode).

---

## 6. Opening the plugin

**Menu:** Plugins → **Cell Site Data Analyser**  
**Toolbar:** **Cell Site Analyser** button

Additional menu items:

| Menu item | Purpose |
|-----------|---------|
| **Manage Viewshed Symbology** | Apply mono or multi colour styling to viewshed groups |
| **Viewshed Time Viewer** | Scrub Combined Viewshed / Viewshed arcs rasters over time |

All dialogs are **non-modal** — you can keep them open while working on the map.

---

## 7. Main dialog — Input Setup

Before any step, configure:

| Control | Description |
|---------|-------------|
| **DEM (ground)** | Ground-level elevation raster used by Step 1 |
| **DSM (roof/surface)** | Roof/surface raster used by Step 1 and by Step 2 viewsheds |
| **Target Ping Layer** | The prepared point layer from Step 1 (required for Steps 2–3) |
| **Progress bar** | Shows operation progress (0–100%) |
| **Cancel** | Active during Step 2 generation only — stops after the current tower finishes |

---

## 8. Step 1 — Prepare Cell Site Data

**Button:** Step 1 — Prepare Cell Site Data  
**Requires:** DEM (ground) and DSM (roof/surface) selected in the Step 1 dialog

Opens the **Prepare Cell Site Data** dialog. Converts a raw CSV into a standardized GeoPackage point layer.

### 8.1 Data Source

| Control | Effect |
|---------|--------|
| **CSV file** | Browse to your raw ping CSV or text file |
| **Reload columns from source** | Re-reads column headers after you change the file |

Column dropdowns are auto-populated and auto-guessed from common header names.

---

### 8.2 Location Source

| Field | Maps to | Effect on calculations |
|-------|---------|------------------------|
| **X / Longitude** | Easting coordinate | Ping point location (WGS84) |
| **Y / Latitude** | Northing coordinate | Ping point location (WGS84) |

Both are **required**. Invalid or empty coordinates are skipped.

---

### 8.3 Time Stamp

| Field | Effect on calculations |
|-------|--------------------------|
| **Timestamp column** | Optional. If mapped, each ping gets a normalized timestamp (`yyyy-MM-dd HH:mm:ss`). Required for temporal cascade and rolling window in Step 3. |
| **Time Bin Size** | Allowed values: **0, 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60**. Default: **1**. Any other value stops Step 1 and prepares nothing. **0** disables binning. |

**Time Bin Size — how it changes the data:**

When **> 0**, pings are grouped before output:

- Group key: `(Cell_Site, binned time, Start_Azimuth, End_Azimuth)`
- Within each group: `Min_Radius` = minimum of all min values; `Max_Radius` = maximum of all max values; `observer_height` = maximum height
- Binning floors each timestamp to the start of its bin within the hour (e.g. with 5-minute bins, `18:07` and `18:09` both become `18:05`)

When **0**, binning is disabled — every ping row is kept individually.

The bin size is stored on the output layer as metadata and used by Step 3 rolling window calculations.

---

### 8.4 Tower Site ID

| Control | Effect on calculations |
|---------|------------------------|
| **Tower / Site ID column** | Maps to `Cell_Site` in output. Normalized to uppercase. |
| **Fill Cell_Site from building polygons** | When tower column is unmapped or empty, assign name from building layer |

When building fill is enabled:

| Sub-control | Effect |
|-------------|--------|
| **Building layer** | Polygon layer for spatial join |
| **Building name field** | Text field used as tower name (default guesses: `BuildingNameEN`, `BuildingNameTC`, `BuildingName`) |

- Ping **inside** a building → `Cell_Site` = building name
- Same building name at different coordinates → coordinates appended to disambiguate
- No intersection → `UNLOCATED_{lat}_{lon}` (5 decimal places)

---

### 8.5 Distance / Radius Source

Choose **one** of two modes. This fundamentally changes how arc wedge size is determined.

#### Mode 1: Timing Advance data available (default)

| Field | Effect |
|-------|--------|
| **Min radius (inner)** | Inner edge of donut arc in **metres** from tower. TA > 0 creates a ring (donut). |
| **Max radius (outer)** | Outer edge of arc in **metres** from tower. |

**Scenario suffix:** `_with TA`

#### Mode 2: No Timing Advance data

Choose one sub-mode:

**A) Calculate from Search Area (AOI) polygon**

| Field | Effect |
|-------|--------|
| **Search Area (AOI)** | Polygon defining search boundary |

Per ping at tower **T** (computed in EPSG:2326):

- `min_radius` = distance from **T** to nearest point on AOI boundary
- `max_radius` = maximum distance from **T** to any AOI vertex (or min + 1000 m if no vertices)

**Scenario suffix:** `_{AOI_layer_name}` (sanitized)

**B) Input a max radius from cell sites (min = 0)**

| Field | Effect |
|-------|--------|
| **Fixed Max Radius** | Outer radius in metres (default 5000 m). Inner radius = 0 (solid wedge from tower). |

**Scenario suffix:** `_{N}m cell site radius`

---

### 8.6 Azimuth

Choose **one** of two modes:

#### Mode A: Start + End azimuth columns (default)

| Field | Effect |
|-------|--------|
| **Start azimuth** | Left edge of wedge in degrees (0° = North, clockwise) |
| **End azimuth** | Right edge of wedge in degrees |

#### Mode B: Bearing / Azimuth + Delta

| Field | Effect |
|-------|--------|
| **Bearing / Azimuth column** | Centre direction of sector |
| **Delta (+/- degrees)** | Half-width of sector (default 45° → ±45° from bearing) |

**Formula:** `start = bearing − delta`, `end = bearing + delta` (normalized to 0–360°)

---

### 8.7 Observer Height

In Step 1, select **DEM (ground)** and **DSM (roof/surface)**.

Sheet **Height** means antenna height in metres above ground at the site or building base.

The plugin calculates:

`observer_height = DEM + sheet Height − DSM`

That stored `observer_height` is metres above the DSM cell. Step 2 passes it to Visibility Analysis as `OBS_HEIGHT`.

- If the result is negative, `observer_height` is set to 0 and a warning is written to the plugin log.
- If sheet Height is blank, `observer_height` is set to 0 and a warning is written to the plugin log.
- Sheet Height `0` is a real value, not a blank.

After Step 1, open `Prepared_Ping_Layer` and inspect `sheet_height`, `dem_ground`, `dsm_roof` and `observer_height`. You can edit `observer_height` before Step 2. Step 2 uses the edited `observer_height` and does not recalculate it from the other height fields.

**After upgrading:** re-run Step 1 → Step 2 → Step 3. Older prepared layers and cached master viewsheds may still use the previous height values.

---

### 8.8 Step 1 output

**Layer name:** `Prepared_Ping_Layer{suffix}`  
**Format:** GeoPackage in scenario folder next to project file  
**CRS:** EPSG:4326 (WGS84)

**Fields written:**

| Field | Description |
|-------|-------------|
| `Cell_Site` | Tower / site identifier |
| `Min of minD` | Inner radius (m) |
| `Max of maxD` | Outer radius (m) |
| `Start_Azimuth` | Wedge start (degrees) |
| `End_Azimuth` | Wedge end (degrees) |
| `Timestamp` | Normalized datetime string |
| `observer_height` | Metres above the DSM cell, passed to Visibility Analysis as OBS_HEIGHT |
| `sheet_height` | Sheet Height from the operator CSV (blank if missing) |
| `dem_ground` | DEM value sampled at the site |
| `dsm_roof` | DSM value sampled at the site |

After Step 1, **Target Ping Layer** is set automatically to the new `Prepared_Ping_Layer`.

---

## 8.9 Time Window

Inside **Step 2 — Select Time Window and Generate Master Viewsheds**, drag the two handles on the timeline to choose whole time bins. Handles snap to bin boundaries, keep at least one bin, and cannot cross. **Last ping**, **Last 10 min**, **Last 30 min**, **Last 60 min**, and **Full analysis** move the handles. The default after Step 1 is **Full analysis**.

This control is selection only. There is no separate run button. The live summary under the dragger is calculated in memory and states that the selection applies to Step 2 and Step 3. Then run Step 2 and Step 3 as usual. A later Full analysis **Run Analysis** replaces the previous scenario results completely.

---

## 9. Step 2 — Select Time Window and Generate Master Viewsheds

**Purpose:** Generate or reuse **360-degree topographic viewsheds** — one per unique cell site. These are expensive to compute and are cached project-wide.

### 9.1 What happens internally

1. **Extract unique cell sites** from the ping layer:
   - One point per `Cell_Site` (centroid of all ping locations for that tower, in EPSG:2326)
   - **Global min radius** = minimum of all ping min radii for that tower
   - **Global max radius** = maximum of all ping max radii for that tower
   - **Observer height** = maximum `observer_height` across pings for that tower

2. **Sync plan** — compare each tower's requirements against existing master rasters:

   | Bucket | Meaning |
   |--------|---------|
   | **keep** | Existing raster still covers needed radius, observer height, and same DEM |
   | **rebuild** | Raster exists but coverage or DEM is inadequate |
   | **new** | No existing master for this tower |

   Preview shows e.g. `8 keep · 2 rebuild · 1 new`

3. **Generate** missing/inadequate masters using Visibility Analysis algorithms.

### 9.2 Controls

| Control | Effect |
|---------|--------|
| **Sync preview** | Label showing last plan summary |
| **Preview Sync** | Runs site extraction + plan only (no generation) |
| **Force rebuild all master viewsheds** | Ignores cache — regenerates every tower |
| **Generate / Update Master Viewsheds** | Runs full sync |
| **Cancel** | Stops after current tower; partial results kept |

### 9.3 Master viewshed parameters

Each master viewshed is a **full 360°** raster (not limited to the ping azimuth wedge):

| Parameter | Source |
|-----------|--------|
| Observer location | Unique site point |
| Observer height | Aggregated `observer_height` from pings (metres above the DSM cell) |
| Inner radius (`RADIUS_IN`) | Global min radius (donut hole); retried with 0 if algorithm fails |
| Outer radius (`RADIUS`) | Global max radius |
| Target height | 0 m (ground level) |
| Curvature / refraction | Curvature off; refraction 0.13 |

**Raster values:** `1` = topographically visible from tower; `0` / NoData = blocked by terrain.

### 9.4 Output location

```
{project_folder}/Master Viewshed/
├── {tower_stem}_viewshed.tif
├── ...
└── master_viewshed_manifest.json
```

**Legend group:** `Master Viewshed` (collapsed and hidden after generation)

Masters are **shared** — not duplicated per scenario. If you run Step 1 with a new AOI but the same towers, Step 2 reuses existing masters when radii still fit.

---

## 10. Step 3 — Analysis

**Purpose:** Build arc polygons, apply cascade logic, and produce clipped/multiplied viewshed rasters.

### 10.1 Controls

| Control | Effect |
|---------|--------|
| **Apply rolling time window across sequential time bins** | Enables temporal windowing before cascade (see [11.4](#114-rolling-time-window)) |
| **Window Size** | Number of time bins spanned (default **3**) |
| **Auto-update masters if needed before analysis** | If masters are missing or inadequate, regenerate automatically instead of erroring |
| **Run Analysis** | Execute cascade + viewshed synthesis |

### 10.2 What Step 3 does (in order)

1. Extract unique cell sites (same as Step 2)
2. Check masters exist (or auto-update if enabled)
3. **Build arc polygons** from each ping → `Cell Site Arcs{suffix}`
4. **Apply rolling window** (if enabled)
5. **Apply cascade logic** per timestamp group → `Overlapped Cell Site Arcs{suffix}`
6. **Clip and multiply viewsheds:**
   - Pass 1: individual arcs → **Viewshed arcs{suffix}** group
   - Pass 2: cascade pockets → **Combined Viewshed{suffix}** group

---

## 11. Methodology — geometry, cascade, and viewsheds

### 11.1 Arc polygon geometry

Each ping produces one **annular sector** (wedge or donut segment):

```
Tower site (from Unique Cell Sites lookup, EPSG:2326)
    │
    ├── Inner radius (min) ── hole of donut; 0 = solid wedge from tower
    ├── Outer radius (max) ── far edge of wedge
    ├── Start azimuth ────── left bearing (0° = North, clockwise)
    └── End azimuth ──────── right bearing
```

- Arcs are built with 48 segments per 360° (scaled to wedge width)
- Arcs for the same timestamp are fed into cascade logic
- Raw arcs are saved as **Cell Site Arcs** (hidden by default in legend)

---

### 11.2 Three-tier cascade logic

Cascade runs **separately for each timestamp** (or rolling-window time range label). Given a set of arc polygons at one moment in time:

#### Rule 1 — No Overlap

**Condition:** Zero pairwise intersections between any arcs in this timestamp.

**Result:** Keep **every full arc** unchanged.

**Interpretation:** Towers do not geometrically agree at this time — no single overlap pocket exists, so all individual wedges are retained.

---

#### Rule 2 — Primary Pairwise Overlap

**Condition:** At least one pair of arcs intersects.

**Result:** For every intersecting pair, compute the **intersection polygon** (the overlap pocket). **Discard all lone arcs** that do not participate in any overlap.

**Interpretation:** If the phone pinged multiple towers simultaneously, the target must lie where those coverage wedges overlap. Non-overlapping wedges from the same timestamp are excluded as inconsistent with multi-tower evidence.

---

#### Rule 3 — Secondary Overlap (Mutual Core)

**Condition:** Two or more Rule 2 primary pockets **intersect each other** (e.g. three towers creating overlapping pairwise pockets that themselves overlap).

**Result:** Collapse the cluster into one **mutual core** — the geometric intersection of **all** involved arcs (not just pairs). The contributing primary pockets are absorbed; non-overlapping primaries survive as separate pockets.

**Interpretation:** When three or more towers all agree, the highest-confidence location is the smallest area visible to **all** of them simultaneously.

---

#### Cascade output fields

| Field | Content |
|-------|---------|
| `pocket_id` | Sequential identifier |
| `cascade_rule` | `Rule 1 - No Overlap`, `Rule 2 - Primary Overlap`, or `Rule 3 - Secondary Overlap` |
| `Participating_Towers` | Comma-separated tower names |
| `Timestamp` | Time or time-range label |

Output CRS: **EPSG:2326** (metres)

---

### 11.3 Viewshed synthesis (clip and multiply)

For each polygon pocket (arc or cascade):

1. **Identify towers** involved (`Participating_Towers` or single arc tower)
2. **Look up master viewshed** raster for each tower from `Master Viewshed`
3. **Clip** each master to the pocket geometry (GDAL warp to pocket extent)
4. **Multiply** clipped rasters together:
   - `1 × 1 = 1` → visible from **all** towers
   - Any `0` → excluded (blocked from at least one tower)
5. Write compressed GeoTIFF to scenario folder
6. Load into timestamp subgroup in legend

**Two output passes:**

| Pass | Input polygons | Output group | Meaning |
|------|----------------|--------------|---------|
| 1 | Cell Site Arcs (pre-cascade) | `Viewshed arcs{suffix}` | Topographic visibility for each individual arc wedge |
| 2 | Overlapped Cell Site Arcs | `Combined Viewshed{suffix}` | Visibility within cascade overlap pockets |

Empty combined results (terrain blocks all signal in pocket) may appear in subgroups suffixed **` — no line of sight`**.

---

### 11.4 Rolling time window

**Optional Step 3 pre-processing** before cascade. Useful when a moving target produces pings over several minutes and you want overlap assessed across a **time span**, not a single instant.

| Parameter | Default | Effect |
|-----------|---------|--------|
| **Window Size** | 3 bins | Calendar span = `(window_size − 1) × bin_minutes` from each window start |

Rolling always steps 1 bin, equal to Time Bin Size.

**Uses Step 1 Time Bin Size** (from layer metadata; defaults to 1 minute if unset).

**Example:** Bin size = 1 min, Window = 3:

- Window 1: minutes 18:00–18:02
- Window 2: minutes 18:01–18:03
- Window 3: minutes 18:02–18:04
- …

**Within each window:**

- Arcs from **different towers** stay separate (for cascade cross-tower overlap)
- Arcs from the **same tower** are **dissolved** (union) into one combined geometry
- Timestamp label becomes a range string (e.g. `2026-07-17 18_00_00-18_02_00`)

Cascade logic then runs on these windowed arc sets instead of single instant timestamps.

**Disabled when** Window Size ≤ 1.

---

## 12. Manage Viewshed Symbology

**Menu:** Plugins → Manage Viewshed Symbology

| Control | Effect |
|---------|--------|
| **Viewshed group** | Select `Master Viewshed`, `Viewshed arcs`, or `Combined Viewshed` (including suffixed variants) |
| **Colour pattern — Monocoloured** | Single colour: blue (masters) or red (TA/combined) |
| **Colour pattern — Multicoloured** | Masters: distinct hue per layer. TA/Combined: time ramp (blue → magenta, oldest to newest) |

**Renderer rule:** Pixel value `0` = transparent; value `1` = visible at **60% opacity**.

---

## 13. Viewshed Time Viewer

**Menu:** Plugins → Viewshed Time Viewer

Scrubs viewshed rasters over time using the QGIS **Temporal Controller**, with a timestamp label fixed on the map canvas (useful for screen recording).

| Control | Effect |
|---------|--------|
| **Viewshed group** | `Combined Viewshed` or `Viewshed arcs` (and suffixed variants) |
| **Timestamp label position** | Corner of map canvas for HUD label |
| **Open Temporal Controller panel** | Opens QGIS temporal panel when enabled |
| **Enable Time Viewer** | Activates scrubbing |
| **Disable** | Turns off temporal mode |

**Requires:** Rasters organized in **timestamp subgroups** within the selected group (created automatically by Step 3).

---

## 14. Outputs and folder structure

```
{your_project_folder}/
│
├── Master Viewshed/                          ← SHARED across scenarios
│   ├── TOWER_A_viewshed.tif
│   ├── TOWER_B_viewshed.tif
│   └── master_viewshed_manifest.json
│
├── with TA/                                  ← Example scenario (TA mode)
│   ├── Prepared_Ping_Layer_with TA.gpkg
│   ├── Unique_Cell_Sites_with TA.gpkg
│   ├── Cell Site Arcs_with TA.gpkg
│   ├── Overlapped Cell Site Arcs_with TA.gpkg
│   ├── Viewshed arcs_with TA/
│   │   └── {timestamp subgroups}/*.tif
│   └── Combined Viewshed_with TA/
│       └── {timestamp subgroups}/*.tif
│
└── {AOI_name}/                               ← Example scenario (AOI mode)
    └── ...
```

**QGIS legend (typical):**

| Layer / group | Default visibility |
|---------------|-------------------|
| `Master Viewshed` | Hidden, collapsed |
| `Viewshed arcs{suffix}` | Visible, timestamp subgroups |
| `Combined Viewshed{suffix}` | Visible, timestamp subgroups |
| `Overlapped Cell Site Arcs{suffix}` | Hidden |
| `Cell Site Arcs{suffix}` | Hidden |
| `Unique_Cell_Sites{suffix}` | Visible |
| `Prepared_Ping_Layer{suffix}` | Visible (you loaded this) |

---

## 15. Interpreting results

### Combined Viewshed rasters

Each coloured pixel represents ground that is:

1. **Inside** the cascade overlap polygon for that timestamp, **and**
2. **Line-of-sight visible** from **every** participating tower simultaneously

Darker or absent areas = terrain blocking, or outside geometric overlap.

### Viewshed arcs rasters

Per-tower clipped viewshed for each **individual arc wedge** (before cascade). Useful for inspecting single-tower topography constraints.

### Cascade polygons (Overlapped Cell Site Arcs)

Pure **geometric** overlap — **no terrain applied yet**. Compare with Combined Viewshed to see where topography further narrows probability.

### Rule labels in cascade layer

| Rule | Meaning |
|------|---------|
| Rule 1 | No tower agreement — all arcs kept separately |
| Rule 2 | Two-tower (or pairwise) overlap pocket |
| Rule 3 | Multi-tower mutual core |

---

## 16. Tips and troubleshooting

| Issue | Likely cause | Fix |
|-------|--------------|-----|
| "DEM must use projected CRS in metres" | DEM is WGS84 or geographic | Reproject DEM to EPSG:2326 or local metre CRS |
| "visibility:createviewpoints not found" | Visibility Analysis not installed | Install plugin, restart QGIS |
| "Save project first" | Unsaved project | Save `.qgs` / `.qgz` before running |
| Master viewsheds need updating | New towers or larger radii | Run Step 2, or enable **Auto-update masters** in Step 3 |
| Rolling window not working | Time Bin Size = 0 on ping layer | Re-run Step 1 with bin size ≥ 1 |
| Empty Combined Viewshed subgroup `— no line of sight` | Terrain blocks all signal in pocket | Expected — geometric overlap exists but no mutual visibility |
| Step 2 dialog flickers | Long viewshed computation on UI thread | Normal during heavy generation; Cancel works between towers |
| Timestamp parse errors | Non-standard date format in CSV | Use `YYYY-MM-DD`, `DD/MM/YYYY`, or `DD-MM-YYYY` |

**Recommended workflow for new datasets:**

1. Save project, load DEM, install Visibility Analysis
2. Step 1 — Prepare (verify ping count and suffix)
3. Step 2 — Preview Sync, then Generate masters
4. Step 3 — Run Analysis (enable rolling window if target is moving)
5. Apply symbology and/or Time Viewer as needed

---

*Cell Site Data Analyser v2.5.0 — hart-gwai*
