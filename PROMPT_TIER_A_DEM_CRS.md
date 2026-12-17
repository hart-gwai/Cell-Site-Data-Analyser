# Implementation prompt — Tier A: DEM CRS everywhere (international support)

Copy everything below the line into a new Cursor chat when you are ready to implement this.

---

## Prompt (copy from here)

You are working on the QGIS plugin **Cell Site Data Analyser** at:

`D:\cursor projects\cell_site_data_analyser`

**Current stable version:** v2.2.4  
**Goal:** Tier A international support — remove hardcoded **EPSG:2326 (Hong Kong 1980)** and make **all geometric / vector analysis use the selected DEM’s CRS** automatically.

**Do NOT add an explicit CRS picker (that is Tier B).** The rule is simple:

> **Working CRS = DEM CRS** (must be projected, units = metres).  
> Pings remain **EPSG:4326** in Step 1 output. Everything else that uses metre distances or vector geometry for Steps 2–3 follows the DEM CRS.

### Background / problem

The plugin currently hardcodes `CRS_HK1980 = EPSG:2326` in `logic_engine.py` and one place in `csv_prep_engine.py`. That means:

- Unique cell sites, arc wedges, cascade polygons, and GDAL clip masks are built in HK grid
- International users with a local projected DEM (UTM, BNG, etc.) get wrong geometry or misaligned clip/multiply
- Master viewshed **rasters** already use DEM CRS; the **vector pipeline** does not

Viewshed generation already transforms observer points to DEM CRS via `_observer_point_for_dem`. The refactor is mainly unifying the vector side.

### Implementation rules

1. When the user selects a **DEM Layer** in the main dialog, set `engine.working_crs = dem_layer.crs()` (or equivalent) before any Step 1/2/3 work that needs projected geometry.
2. **Validate** before running Steps 2–3 (and Step 1 AOI mode):
   - DEM CRS must be **projected** (`mapUnits() == 0` / metres) — keep existing check
   - Reject geographic DEM (WGS84 degrees) with a clear error
3. **Replace all uses** of `CRS_HK1980`, `_transform_wgs84_to_hk`, `_transform_point_to_hk`, and hardcoded `"EPSG:2326"` in geometry paths with `working_crs`.
4. **Clip / multiply** (`gdal:cliprasterbymasklayer`): `SOURCE_CRS` and `TARGET_CRS` must be **DEM CRS** (same as mask polygon CRS), not 2326.
5. **Step 1 AOI mode** (`csv_prep_engine.py` ~line 855): replace hardcoded `EPSG:2326` with DEM/working CRS passed from dialog.
6. Rename helpers for clarity (e.g. `_transform_point_to_working_crs`) — remove “hk” from names where touched.
7. Update error messages / docstrings that say “EPSG:2326” or “Hong Kong” as the only example — say “projected CRS in metres (e.g. EPSG:2326, UTM zone, local grid)”.
8. Update `USER_MANUAL.md` — note international support via DEM CRS; HK is no longer assumed.
9. **Do not change** cascade logic, rolling window, temporal viewer, symbology, or master sync algorithm — only CRS plumbing.
10. **Minimize scope** — no Tier B CRS picker, no migration of old project outputs.

### Files to change (search first — line numbers may shift)

| File | What to fix |
|------|-------------|
| `logic_engine.py` | `CRS_HK1980` constant; engine init transform; `extract_unique_sites`; arc/cascade memory layers; `_clip_viewshed_to_binary_array` / `_clip_viewshed_to_mask` SOURCE/TARGET CRS; OGR mask SRS ~line 799; fallback `"EPSG:2326"` ~line 1324 |
| `csv_prep_engine.py` | AOI distance calc uses hardcoded `EPSG:2326` — pass working CRS from prep dialog |
| `csv_prep_dialog.py` | Pass `dem_layer.crs()` (or engine working CRS) into `CsvPrepEngine.prepare_layer` for AOI mode |
| `ui_dialog.py` | Set/sync `engine.working_crs` when DEM combo changes or before Step 1/2/3; validate projected metres |
| `USER_MANUAL.md` | Prerequisites / CRS section |

### Suggested approach

1. Grep for: `2326`, `HK1980`, `CRS_HK`, `_transform_point_to_hk`, `_transform_wgs84_to_hk`
2. Add `working_crs` property on `TAArcViewshedEngine` — set from DEM when validated
3. Build `QgsCoordinateTransform(CRS_WGS84, working_crs, QgsProject.instance())` once per engine update (invalidate when DEM changes)
4. Thread `working_crs` through `CsvPrepEngine` constructor or `prepare_layer(..., working_crs=...)`
5. Replace memory layer creation: `f"Point?crs={working_crs.authid()}"` etc.
6. Run `python -m py_compile` on all modified files
7. Summarize changes for the user

### Testing checklist (user will run in QGIS — document in commit message)

- [ ] Hong Kong workflow still works (EPSG:2326 DEM) — regression
- [ ] Non-HK test: projected DEM in local CRS + WGS84 CSV pings
- [ ] Step 1 AOI mode: radii computed correctly in DEM CRS
- [ ] Step 2: masters generate; legend group loads
- [ ] Step 3: arc polygons align with towers on map; Combined Viewshed aligns with cascade pockets (no offset)
- [ ] Clip/multiply: no empty combined layers due to CRS mismatch

### Out of scope

- Explicit CRS picker (Tier B)
- Automatic reprojection of legacy 2326 outputs
- Geographic DEM support
- Changing prepared ping layer from WGS84

### Commit guidance

- Bump `metadata.txt` to **2.3.0** (minor feature)
- Commit message focus: *Use DEM CRS for all vector geometry so the plugin works outside Hong Kong*
- Tag stable + update GitHub release workflow zip if user asks

Implement Tier A now. Read the codebase before editing. Match existing code style. Keep the diff focused.

---

## Quick reference — current hardcoded touchpoints

```
logic_engine.py:
  CRS_HK1980 = EPSG:2326
  self._transform_wgs84_to_hk  (engine __init__)
  _transform_point_to_hk()
  extract_unique_sites → Point layer in CRS_HK1980
  cascade / mask memory layers → Polygon in CRS_HK1980
  gdal:cliprasterbymasklayer → SOURCE_CRS / TARGET_CRS = CRS_HK1980
  OGR mask srs.ImportFromEPSG(2326)

csv_prep_engine.py:
  AOI fallback → projected_crs = EPSG:2326
```

## Context from prior discussion

- **Tier A** = auto from DEM, ~2–4 hours agent work + user QGIS test
- **Tier B** = explicit CRS picker — do NOT implement unless asked separately
- Master viewshed rasters already stored in DEM CRS; observer points already transform to DEM CRS
- Project CRS (QGIS project) should NOT be used as the working CRS — DEM CRS only
