# -*- coding: utf-8 -*-
"""
Core spatial and processing logic for TA Arc & Viewshed Analysis.

Field names below match typical SAR cell-sector CSV exports. Adjust constants
if your CSV uses different column headers.
"""

import hashlib
import json
import math
import os
import re
import traceback
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import processing
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsMapLayerType,
    QgsMessageLog,
    QgsPointXY,
    QgsProcessingFeedback,
    QgsProject,
    QgsRasterLayer,
    QgsTask,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QEventLoop, QVariant

LOG_TAG = "TA Arc Viewshed Analysis"

# --- CRS ---
CRS_WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")
CRS_HK1980 = QgsCoordinateReferenceSystem("EPSG:2326")

# --- CSV attribute names (customize to match your ping CSV) ---
FIELD_TOWER = ("Cell_Site", "Site_ID", "Tower", "Site Name", "eNodeB", "Site")
FIELD_MIN_RADIUS = ("Min of minD", "minD", "Min_minD", "inner_radius")
FIELD_MAX_RADIUS = ("Max of maxD", "maxD", "Max_maxD", "outer_radius")
FIELD_START_AZ = ("Start_Azimuth", "StartAz", "Azimuth_Start", "start_bearing", "Min of Azimuth")
FIELD_END_AZ = ("End_Azimuth", "EndAz", "Azimuth_End", "end_bearing", "Max of Azimuth")
FIELD_AZIMUTH = ("Azimuth", "Bearing", "Direction")
FIELD_BEAM_WIDTH = ("Beam_Width", "BeamWidth", "Sector_Width", "Angle")
FIELD_TIMESTAMP = ("Timestamp", "Event_Time", "DateTime", "Time", "Ping_Time", "Minute")
# Prepared_Ping_Layer OBS_HEIGHT source. Later steps must read only this field.
FIELD_OBSERVER_H = ("observer_height",)
# CSV / operator-sheet Height column names used only for Step 1 mapping guesses.
FIELD_SHEET_HEIGHT = (
    "Height",
    "height",
    "Observer_Height",
    "observer_height",
    "obs_height",
    "Antenna_Height",
    "antenna_height",
)

LAYER_UNIQUE_SITES = "Unique_Cell_Sites"
LAYER_TA_POLYGONS = "Cell Site Arcs"
LAYER_CASCADE = "Overlapped Cell Site Arcs"
LEGACY_LAYER_CASCADE = "TA polygons overlaped"
GROUP_MASTER_VIEWSHEDS = "Master Viewshed"
GROUP_VIEWSHED_WITH_TA = "Viewshed arcs"
GROUP_COMBINED_VIEWSHED = "Combined Viewshed"
GROUP_TIMESTAMPED_VIEWSHEDS = "Timestamped Viewshed Layers"
VIEWSHED_OUTPUT_GROUPS = (
    GROUP_MASTER_VIEWSHEDS,
    GROUP_VIEWSHED_WITH_TA,
    GROUP_COMBINED_VIEWSHED,
)
LEGACY_MASTER_VIEWSHED_GROUPS = (
    "Master Cell Site Viewshed",
    "Master Tower Viewsheds",
)
VIEWSHED_LAYER_PREFIX = "Viewshed_"
MASTER_MANIFEST_FILENAME = "master_viewshed_manifest.json"
MASTER_RADIUS_EPS_M = 0.5
MASTER_OBS_HEIGHT_EPS_M = 0.05

ARC_SEGMENTS = 48
# Default observer height ABOVE the DEM/DSM (AGL) for Visibility Analysis OBS_HEIGHT.
# Must not be absolute elevation — VA adds this to the raster cell.
OBSERVER_HEIGHT = 0.0
TARGET_HEIGHT = 0.0


def _first_matching_field(fields, candidates):
    """Return the first field name from *candidates* present in *fields*."""
    names = {f.name() for f in fields}
    for candidate in candidates:
        if candidate in names:
            return candidate
    return None


def _normalize_numeric_text(value):
    """Strip surrounding spaces and thousands commas before numeric parse."""
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        return value
    text = str(value).strip()
    if not text:
        return None
    return text.replace(",", "")


def _safe_float(value, default=0.0):
    if value is None:
        return default
    try:
        normalized = _normalize_numeric_text(value)
        if normalized is None:
            return default
        return float(normalized)
    except (TypeError, ValueError):
        return default


def parse_numeric_value(value, field_name="value", site_label=None):
    """
    Parse a required numeric CSV / attribute value.

    Thousands commas and surrounding spaces are removed first.
    Raises ValueError on failure; never substitutes 0.
    """
    original = value
    where = f" for {site_label}" if site_label else ""
    try:
        normalized = _normalize_numeric_text(value)
        if normalized is None:
            raise ValueError("blank")
        number = float(normalized)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Could not parse {field_name}{where}: {original!r}"
        ) from exc
    if math.isnan(number) or math.isinf(number):
        raise ValueError(f"Could not parse {field_name}{where}: {original!r}")
    return number


def _normalize_azimuth(angle):
    """Wrap angle to [0, 360)."""
    return angle % 360.0


def _tower_key(value):
    if value is None:
        return ""
    return " ".join(str(value).split()).upper()


def _safe_file_stem(value, fallback="site"):
    """Filesystem-safe stem for temp viewshed output files."""
    stem = re.sub(r"[^\w.-]+", "_", str(value).strip())
    stem = stem.strip("._")
    return (stem[:100] if stem else fallback)


@contextmanager
def _block_project_signals():
    """Batch legend/project updates to reduce UI flicker during layer churn."""
    project = QgsProject.instance()
    project.blockSignals(True)
    try:
        yield
    finally:
        project.blockSignals(False)


class _RepaintFeedback(QgsProcessingFeedback):
    """Allow the UI thread to repaint while processing algorithms run."""

    def setProgress(self, progress):
        super().setProgress(progress)
        QgsApplication.processEvents(
            QEventLoop.ExcludeUserInputEvents | QEventLoop.ExcludeSocketNotifiers
        )


def _dem_fingerprint(dem_layer):
    """Stable id for the DEM used when a master viewshed was generated."""
    if dem_layer is None:
        return ""
    source = ""
    try:
        source = dem_layer.dataProvider().dataSourceUri()
    except Exception:
        source = dem_layer.source() if hasattr(dem_layer, "source") else ""
    source = os.path.normpath(str(source or dem_layer.name()))
    crs = dem_layer.crs().authid() if dem_layer.crs() else ""
    return f"{source}|{crs}"


def _master_coverage_ok(stored, needed_min, needed_max, needed_obs):
    """
    True when an existing master still covers the required radii / observer height.

    Keep when stored max reach is enough, stored inner hole is not larger than
    needed, and stored observer height matches the needed height within the
    existing cache tolerance. A different final observer_height must rebuild.
    """
    if not stored:
        return False
    stored_obs_raw = stored.get("observer_height", None)
    if stored_obs_raw is None:
        return False
    try:
        stored_min = float(stored.get("min_radius", 0))
        stored_max = float(stored.get("max_radius", -1))
        stored_obs = float(stored_obs_raw)
        needed_obs = float(needed_obs)
    except (TypeError, ValueError):
        return False
    if stored_max + MASTER_RADIUS_EPS_M < needed_max:
        return False
    if stored_min - MASTER_RADIUS_EPS_M > needed_min:
        return False
    if abs(stored_obs - needed_obs) > MASTER_OBS_HEIGHT_EPS_M:
        return False
    return True


def _safe_group_name(value, fallback="unknown"):
    """Legend-safe name for layer-tree groups."""
    name = re.sub(r"[^\w\s.-]+", "_", str(value).strip())
    name = " ".join(name.split())
    return (name[:80] if name else fallback)


def _viewshed_layer_names(display_towers, pocket_id):
    """Layer name: SITE or SITE1 x SITE2; file stem includes pocket id."""
    ordered = sorted(display_towers, key=lambda name: name.upper())
    if len(ordered) == 1:
        layer_name = ordered[0]
    else:
        layer_name = " x ".join(ordered)
    file_stem = _safe_file_stem(f"{layer_name}_p{pocket_id}", f"pocket_{pocket_id}")
    return layer_name, file_stem


RASTER_NODATA = -9999.0
COMBINED_EMPTY_SUBGROUP_SUFFIX = " — no line of sight"


def _read_raster_band(path):
    """Read band 1 from a GeoTIFF into a numpy array plus georeferencing."""
    from osgeo import gdal

    ds = gdal.Open(path, gdal.GA_ReadOnly)
    if ds is None:
        raise RuntimeError(f"Cannot open raster: {path}")
    band = ds.GetRasterBand(1)
    arr = band.ReadAsArray()
    if arr is None:
        raise RuntimeError(f"Cannot read raster band: {path}")
    meta = {
        "nodata": band.GetNoDataValue(),
        "geotransform": ds.GetGeoTransform(),
        "projection": ds.GetProjection(),
    }
    ds = None
    return arr, meta


def _write_float32_raster(path, arr, meta, nodata=RASTER_NODATA):
    """Write a single-band Float32 GeoTIFF (internal processing intermediates)."""
    from osgeo import gdal
    import numpy as np

    data = np.asarray(arr, dtype=np.float32)
    driver = gdal.GetDriverByName("GTiff")
    rows, cols = data.shape
    out_ds = driver.Create(
        path, cols, rows, 1, gdal.GDT_Float32, options=["COMPRESS=LZW"]
    )
    if out_ds is None:
        import time, os
        base, ext = os.path.splitext(path)
        path = f"{base}_{int(time.time())}{ext}"
        out_ds = driver.Create(
            path, cols, rows, 1, gdal.GDT_Float32, options=["COMPRESS=LZW"]
        )
        if out_ds is None:
            raise RuntimeError(f"Could not create raster file: {path}")
    out_ds.SetGeoTransform(meta["geotransform"])
    out_ds.SetProjection(meta["projection"])
    out_band = out_ds.GetRasterBand(1)
    out_band.SetNoDataValue(nodata)
    out_band.WriteArray(data)
    out_band.FlushCache()
    out_ds = None


def _write_binary_viewshed_raster(path, arr, meta):
    """Write a compressed single-band Byte GeoTIFF with values 0/1."""
    from osgeo import gdal
    import numpy as np

    data = np.ascontiguousarray(np.asarray(arr), dtype=np.uint8)
    driver = gdal.GetDriverByName("GTiff")
    rows, cols = data.shape
    out_ds = driver.Create(
        path,
        cols,
        rows,
        1,
        gdal.GDT_Byte,
        options=["COMPRESS=LZW", "PREDICTOR=2", "TILED=YES"],
    )
    if out_ds is None:
        import time, os
        base, ext = os.path.splitext(path)
        path = f"{base}_{int(time.time())}{ext}"
        out_ds = driver.Create(
            path,
            cols,
            rows,
            1,
            gdal.GDT_Byte,
            options=["COMPRESS=LZW", "PREDICTOR=2", "TILED=YES"],
        )
        if out_ds is None:
            raise RuntimeError(f"Could not create raster file: {path}")
    out_ds.SetGeoTransform(meta["geotransform"])
    out_ds.SetProjection(meta["projection"])
    out_band = out_ds.GetRasterBand(1)
    out_band.WriteArray(data)
    out_band.FlushCache()
    out_ds = None
    return path


def _array_to_binary(arr, nodata):
    """Convert visibility values to UInt8 0 (not visible) or 1 (visible)."""
    import numpy as np

    data = np.asarray(arr)
    if data.size == 0:
        raise RuntimeError("Raster array is empty.")
    visible = data > 0
    if nodata is not None:
        try:
            visible = visible & (data != nodata)
        except (TypeError, ValueError):
            pass
    return np.where(visible, 1, 0).astype(np.uint8)


def _binary_visibility_digest(binary, meta):
    """Stable hash for deduplicating identical clipped viewshed patterns."""
    import numpy as np

    data = np.ascontiguousarray(np.asarray(binary), dtype=np.uint8)
    gt = meta.get("geotransform") or ()
    gt_bytes = ",".join(f"{v:.6f}" for v in gt).encode("utf-8")
    payload = (
        f"{data.shape[0]}x{data.shape[1]}".encode("utf-8")
        + b"\0"
        + gt_bytes
        + b"\0"
        + data.tobytes()
    )
    return hashlib.sha256(payload).hexdigest()


def _format_timestamp_range_label(start_key, end_key):
    """Build a legend subgroup label for one or more adjacent timestamps."""
    if not start_key:
        return end_key or "unknown"
    if not end_key or start_key == end_key:
        return start_key

    # Extract the absolute start and end times if the keys are already ranges (Rolling Window).
    def _extract_start_end(key):
        parts = key.split("-")
        if len(parts) == 3:  # e.g. "2026-07-17 18_48_00-18_53_00"
            date_part = parts[0] + "-" + parts[1]
            time_parts = parts[2].split(" ", 1)
            if len(time_parts) == 2:
                # date_part = "2026-07", time_parts = ["17", "18_48_00-18_53_00"]
                # Actually, an easier way is just to split by space, then by dash on the second part.
                pass
        
        # simpler parsing:
        # A rolling window key looks like "2026-07-17 18_48_00-18_53_00"
        # A standard key looks like "2026-07-17 18_48_00"
        
        space_parts = key.rsplit(" ", 1)
        if len(space_parts) == 2:
            date_str = space_parts[0]
            time_str = space_parts[1]
            time_ranges = time_str.split("-")
            return f"{date_str} {time_ranges[0]}", f"{date_str} {time_ranges[-1]}"
        return key, key

    actual_start, _ = _extract_start_end(start_key)
    _, actual_end = _extract_start_end(end_key)

    start_parts = actual_start.rsplit(" ", 1)
    end_parts = actual_end.rsplit(" ", 1)

    if (
        len(start_parts) == 2
        and len(end_parts) == 2
        and start_parts[0] == end_parts[0]
    ):
        return _safe_group_name(f"{start_parts[0]} {start_parts[1]}-{end_parts[1]}")
    return _safe_group_name(f"{actual_start}-{actual_end}")


def _timestamps_are_adjacent(previous_key, current_key, ordered_ts_keys):
    """True when current_key immediately follows previous_key in time order."""
    if not previous_key or not current_key:
        return False
    try:
        prev_idx = ordered_ts_keys.index(previous_key)
        curr_idx = ordered_ts_keys.index(current_key)
    except ValueError:
        return False
    return curr_idx == prev_idx + 1


def _timestamp_layer_fingerprint(records):
    """Identity of all visible layers at one timestamp (layer name + pattern hash)."""
    return frozenset((r["layer_name"], r["digest"]) for r in records)


def _timestamp_fingerprints_compatible(fp_a, fp_b):
    """True when overlapping layers share the same pattern at both timestamps."""
    map_a = dict(fp_a)
    map_b = dict(fp_b)
    common = map_a.keys() & map_b.keys()
    if not common:
        return False
    return all(map_a[name] == map_b[name] for name in common)


def _merge_global_timestamp_ranges(all_records, ordered_ts_keys):
    """
    Collapse consecutive timestamps whose visible layer patterns match (#3).

    Fingerprints use layer_name (not pocket-specific file_stem) so the same
    tower or intersection merges across adjacent times even when pocket ids differ.
    """
    from collections import defaultdict

    by_ts = defaultdict(list)
    for rec in all_records:
        by_ts[rec["ts_key"]].append(rec)

    merged = []
    current_start = None
    current_end = None
    current_by_layer = {}

    for ts_key in ordered_ts_keys:
        recs = by_ts.get(ts_key)
        if not recs:
            continue
        layer_map = {r["layer_name"]: r for r in recs}

        if current_start is None:
            current_start = ts_key
            current_end = ts_key
            current_by_layer = dict(layer_map)
            continue

        current_fp = _timestamp_layer_fingerprint(current_by_layer.values())
        new_fp = _timestamp_layer_fingerprint(recs)
        if (
            current_fp == new_fp
            and _timestamps_are_adjacent(current_end, ts_key, ordered_ts_keys)
        ):
            current_end = ts_key
            continue

        if (
            _timestamp_fingerprints_compatible(current_fp, new_fp)
            and _timestamps_are_adjacent(current_end, ts_key, ordered_ts_keys)
        ):
            current_end = ts_key
            for name, rec in layer_map.items():
                current_by_layer.setdefault(name, rec)
            continue

        range_key = _format_timestamp_range_label(current_start, current_end)
        for rec in current_by_layer.values():
            item = dict(rec)
            item["start_key"] = current_start
            item["end_key"] = current_end
            item["range_key"] = range_key
            merged.append(item)

        current_start = ts_key
        current_end = ts_key
        current_by_layer = dict(layer_map)

    if current_start is not None:
        range_key = _format_timestamp_range_label(current_start, current_end)
        for rec in current_by_layer.values():
            item = dict(rec)
            item["start_key"] = current_start
            item["end_key"] = current_end
            item["range_key"] = range_key
            merged.append(item)
    return merged


class _ViewshedPatternRegistry:
    """Dedup identical viewshed rasters to one compressed GeoTIFF on disk."""

    def __init__(self, output_dir):
        self.pattern_dir = os.path.join(output_dir, "_patterns")
        os.makedirs(self.pattern_dir, exist_ok=True)
        self._paths = {}

    def get_or_write(self, digest, binary, meta):
        cached = self._paths.get(digest)
        if cached and os.path.isfile(cached):
            return cached

        path = os.path.join(self.pattern_dir, f"{digest}.tif")
        if not os.path.isfile(path):
            path = _write_binary_viewshed_raster(path, binary, meta)
        self._paths[digest] = path
        return path


def _raster_has_visible_cells(path):
    """True when a clipped viewshed raster contains at least one visible cell."""
    import numpy as np

    arr, meta = _read_raster_band(path)
    binary = _array_to_binary(arr, meta["nodata"])
    return bool(np.any(binary > 0))


def _compress_viewshed_file_in_place(path):
    """Re-encode an on-disk viewshed as compressed Byte 0/1 (#4)."""
    arr, meta = _read_raster_band(path)
    binary = _array_to_binary(arr, meta["nodata"])
    temp_path = f"{path}.compressing.tif"
    temp_path = _write_binary_viewshed_raster(temp_path, binary, meta)
    os.replace(temp_path, path)


def _timestamp_subgroup_key(timestamp):
    """Legend subgroup from the pocket timestamp (first value if merged)."""
    from .csv_prep_engine import _format_timestamp_for_legend

    raw = str(timestamp or datetime.now().strftime("%Y-%m-%d %H:%M"))
    if "|" in raw:
        raw = raw.split("|", 1)[0].strip()
    return _safe_group_name(_format_timestamp_for_legend(raw))


def _timestamp_to_datetime(value):
    from .csv_prep_engine import _parse_timestamp_text

    return _parse_timestamp_text(str(value or "").strip())


def _time_bin_minutes_from_layer(layer):
    if layer is None:
        return 1
    raw = layer.customProperty("cell_site_analyser/time_bin_minutes")
    if raw in (None, "", 0, "0"):
        return 1
    try:
        minutes = int(float(raw))
    except (TypeError, ValueError):
        return 1
    return max(1, minutes)


def _parse_flexible_date(date_part):
    """Parse ISO or D/M/Y legend date parts with optional zero padding."""
    text = str(date_part or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            return datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            return None
    match = re.fullmatch(r"(\d{1,2})[-_/](\d{1,2})[-_/](\d{4})", text)
    if match:
        day, month, year = (int(match.group(i)) for i in (1, 2, 3))
        try:
            return datetime(year, month, day).date()
        except ValueError:
            return None
    return None


def _parse_flexible_time(time_part):
    """Parse HH:MM or HH:MM:SS from a legend time token."""
    text = str(time_part or "").strip().replace("_", ":")
    if not text:
        return None
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    return None


def _parse_datetime_token(token):
    """Parse one date/time token from a legend label."""
    text = str(token or "").strip()
    if not text:
        return None

    if " " in text:
        date_part, time_part = text.split(" ", 1)
    else:
        date_part = text
        time_part = None

    date_value = _parse_flexible_date(date_part)
    if date_value is None:
        return None
    if time_part is None:
        return datetime.combine(date_value, datetime.min.time())

    time_value = _parse_flexible_time(time_part)
    if time_value is None:
        return None
    return datetime.combine(date_value, time_value)


def _parse_label_datetime_range(text):
    """Parse start/end datetimes from a same-day or cross-day range label."""
    date_token = r"\d{1,2}[-_/]\d{1,2}[-_/]\d{4}|\d{4}-\d{2}-\d{2}"
    time_token = r"\d{1,2}[_:]\d{1,2}(?:[_:]\d{1,2})?"
    range_patterns = (
        (
            rf"^({date_token})\s+({time_token})-({time_token})$",
            "same_day",
        ),
        (
            rf"^({date_token})\s+({time_token})-({date_token})\s+({time_token})$",
            "cross_day",
        ),
    )
    for pattern, mode in range_patterns:
        match = re.match(pattern, text)
        if not match:
            continue
        groups = match.groups()
        if mode == "same_day":
            start = _parse_datetime_token(f"{groups[0]} {groups[1]}")
            end = _parse_datetime_token(f"{groups[0]} {groups[2]}")
        else:
            start = _parse_datetime_token(f"{groups[0]} {groups[1]}")
            end = _parse_datetime_token(f"{groups[2]} {groups[3]}")
        if start and end:
            return [start, end]
    return []


def _extract_timestamp_sort_start(label):
    """
    Parse the chronological start of a legend timestamp label.

    Handles single timestamps, same-day ranges (18_48_00-18_53_00), and
    cross-day rolling-window ranges (2026-07-17 23_50_00-2026-07-18 00_05_00).
    Also supports DD_MM_YYYY labels produced when ping timestamps use slashes.
    """
    text = str(label or "").strip()
    if not text:
        return None
    dts = _parse_datetimes_from_label(label)
    return dts[0] if dts else None


def _parse_datetimes_from_label(label):
    """Return ordered list of datetimes parsed from a legend timestamp label."""
    text = str(label or "").strip()
    if not text:
        return []
    if COMBINED_EMPTY_SUBGROUP_SUFFIX in text:
        text = text.split(COMBINED_EMPTY_SUBGROUP_SUFFIX, 1)[0].strip()

    ranged = _parse_label_datetime_range(text)
    if ranged:
        return ranged

    matches = re.findall(
        r"\d{4}-\d{2}-\d{2}(?:[ T]\d{1,2}[:_]\d{1,2}(?:[:_]\d{1,2})?)?",
        text,
    )
    matches.extend(
        re.findall(
            r"\d{1,2}[-_/]\d{1,2}[-_/]\d{4}(?:[ T]\d{1,2}[:_]\d{1,2}(?:[:_]\d{1,2})?)?",
            text,
        )
    )
    parsed = []
    for token in matches:
        dt = _parse_datetime_token(token)
        if dt is not None:
            parsed.append(dt)
    return parsed


def parse_timestamp_label_range(label):
    """
    Parse a Combined Viewshed subgroup label into start/end datetimes.

    Returns (start_dt, end_dt, display_text) or (None, None, label) when not parseable.
    """
    dts = _parse_datetimes_from_label(label)
    text = str(label or "").strip()
    if COMBINED_EMPTY_SUBGROUP_SUFFIX in text:
        text = text.split(COMBINED_EMPTY_SUBGROUP_SUFFIX, 1)[0].strip()
    if not dts:
        return None, None, text or "Unknown"
    start = dts[0]
    end = dts[-1]
    if len(dts) == 1:
        end = start
    if start == end:
        display = start.strftime("%Y-%m-%d %H:%M:%S")
    else:
        display = (
            f"{start.strftime('%Y-%m-%d %H:%M:%S')} – "
            f"{end.strftime('%Y-%m-%d %H:%M:%S')}"
        )
    return start, end, display


def _timestamp_sort_key(label):
    """Sort timestamp labels chronologically when parseable."""
    parsed = _extract_timestamp_sort_start(label)
    if parsed is not None:
        return (0, parsed)
    return (1, str(label or "").strip())


def _legend_subgroup_sort_key(name):
    """Chronological sort key for Step 4 legend timestamp subgroups."""
    return _timestamp_sort_key(name)


def _repair_geometry(geom):
    """Repair invalid geometries before GEOS boolean ops (avoids hard crashes)."""
    if geom is None or geom.isEmpty():
        return geom
    if hasattr(geom, "isGeosValid") and not geom.isGeosValid():
        repaired = geom.makeValid()
        if repaired and not repaired.isEmpty():
            return repaired
    return geom


def _geometry_is_geos_valid(geom):
    """True when *geom* is non-empty and GEOS-valid."""
    if geom is None or geom.isEmpty():
        return False
    if hasattr(geom, "isGeosValid"):
        return bool(geom.isGeosValid())
    return True


def _extract_polygonal_geometry(geom, depth=0):
    """Keep Polygon/MultiPolygon parts and drop line or point fragments."""
    if geom is None or geom.isEmpty() or depth > 16:
        return QgsGeometry()
    flat = QgsWkbTypes.flatType(geom.wkbType())
    if flat == QgsWkbTypes.Polygon:
        return QgsGeometry(geom)
    if flat == QgsWkbTypes.MultiPolygon:
        return QgsGeometry(geom)
    if flat != QgsWkbTypes.GeometryCollection:
        return QgsGeometry()

    polygons = []
    try:
        parts = list(geom.asGeometryCollection())
    except Exception:
        return QgsGeometry()
    for part in parts:
        if part is None or part.isEmpty():
            continue
        if part.asWkb() == geom.asWkb():
            continue
        extracted = _extract_polygonal_geometry(part, depth + 1)
        if extracted is None or extracted.isEmpty():
            continue
        part_flat = QgsWkbTypes.flatType(extracted.wkbType())
        if part_flat == QgsWkbTypes.Polygon:
            polygons.append(extracted.asPolygon())
        elif part_flat == QgsWkbTypes.MultiPolygon:
            polygons.extend(extracted.asMultiPolygon())
    if not polygons:
        return QgsGeometry()
    if len(polygons) == 1:
        return QgsGeometry.fromPolygonXY(polygons[0])
    return QgsGeometry.fromMultiPolygonXY(polygons)


def _empty_strip_info():
    return {"rings_removed": 0, "exterior_removed": 0, "interior_removed": 0}


def _ring_is_degenerate(ring):
    """
    True when a ring cannot form a cutline component.

    Distinctness uses exact coordinates and ignores only the repeated closing
    point. A ring is degenerate with fewer than 3 distinct points, or with
    area < 1e-6 m² and at most 3 distinct points. A near-zero-area bow-tie
    with 4 or more distinct points stays for the existing makeValid() repair.
    Surviving vertices are not snapped, simplified, buffered, or moved.
    """
    if not ring:
        return True
    pts = list(ring)
    closed = (
        len(pts) >= 2
        and pts[0].x() == pts[-1].x()
        and pts[0].y() == pts[-1].y()
    )
    body = pts[:-1] if closed else pts
    distinct = []
    for point in body:
        key = (point.x(), point.y())
        if key not in distinct:
            distinct.append(key)
    if len(distinct) < 3:
        return True
    try:
        area = QgsGeometry.fromPolygonXY([pts]).area()
    except Exception:
        return True
    return area < 1e-6 and len(distinct) <= 3


def _polygon_parts(geom):
    """Return Polygon parts as lists of rings, or None when *geom* is not polygonal."""
    if geom is None or geom.isEmpty():
        return []
    flat = QgsWkbTypes.flatType(geom.wkbType())
    if flat == QgsWkbTypes.Polygon:
        polygon = geom.asPolygon()
        return [polygon] if polygon else []
    if flat == QgsWkbTypes.MultiPolygon:
        return list(geom.asMultiPolygon() or [])
    return None


def _geometry_from_polygon_parts(parts, as_multi):
    if not parts:
        return QgsGeometry()
    if as_multi or len(parts) > 1:
        return QgsGeometry.fromMultiPolygonXY(parts)
    return QgsGeometry.fromPolygonXY(parts[0])


def strip_degenerate_rings(geom):
    """
    Drop degenerate rings from Polygon/MultiPolygon geometry.

    Degenerate interior rings are removed and every other ring is kept
    vertex-for-vertex. A part whose exterior ring is degenerate is dropped.
    Returns (geometry, exterior_removed, interior_removed). Unchanged input is
    returned as the original object.
    """
    parts = _polygon_parts(geom)
    if parts is None:
        return geom, 0, 0

    kept = []
    exterior_removed = 0
    interior_removed = 0
    for polygon in parts:
        if not polygon:
            exterior_removed += 1
            continue
        exterior = polygon[0]
        if _ring_is_degenerate(exterior):
            exterior_removed += 1
            continue
        kept_rings = [exterior]
        for hole in polygon[1:]:
            if _ring_is_degenerate(hole):
                interior_removed += 1
            else:
                kept_rings.append(hole)
        kept.append(kept_rings)

    if exterior_removed == 0 and interior_removed == 0:
        return geom, 0, 0
    as_multi = QgsWkbTypes.flatType(geom.wkbType()) == QgsWkbTypes.MultiPolygon
    return (
        _geometry_from_polygon_parts(kept, as_multi),
        exterior_removed,
        interior_removed,
    )


def _add_strip_counts(info, exterior_removed, interior_removed):
    info["exterior_removed"] += exterior_removed
    info["interior_removed"] += interior_removed
    info["rings_removed"] += exterior_removed + interior_removed


def _repair_invalid_cutline_geometry(geom):
    """Run the existing makeValid() / buffer(0) repair and keep polygonal parts."""
    candidate = None
    if hasattr(geom, "makeValid"):
        candidate = geom.makeValid()
    if (
        candidate is None
        or candidate.isEmpty()
        or not _geometry_is_geos_valid(candidate)
    ):
        try:
            buffered = geom.buffer(0, 5)
        except Exception:
            buffered = None
        if buffered is not None and not buffered.isEmpty():
            candidate = buffered
    working = candidate if candidate is not None else QgsGeometry()
    extracted = _extract_polygonal_geometry(working)
    if extracted is None or extracted.isEmpty() or extracted.area() <= 0.0:
        return QgsGeometry(), "empty"
    if not _geometry_is_geos_valid(extracted):
        try:
            buffered = extracted.buffer(0, 5)
        except Exception:
            buffered = None
        extracted = _extract_polygonal_geometry(buffered)
        if extracted is None or extracted.isEmpty() or extracted.area() <= 0.0:
            return QgsGeometry(), "empty"
        if not _geometry_is_geos_valid(extracted):
            return extracted, "invalid"
    return extracted, "repaired"


def prepare_cutline_geometry(geom):
    """
    Prepare a crop cutline geometry.

    Degenerate rings are stripped first, even when isGeosValid() is true.
    Remaining invalid geometry is repaired with makeValid(), then buffer(0).
    Rings are stripped again if repair produced a degenerate ring.
    Valid Polygon/MultiPolygon geometry with no degenerate ring is returned
    unchanged. Returns (prepared, status, strip_info) where status is valid,
    repaired, empty, or invalid.
    """
    info = _empty_strip_info()
    if geom is None or geom.isEmpty():
        return QgsGeometry(), "empty", info

    working = geom
    stripped_first = False
    flat = QgsWkbTypes.flatType(working.wkbType())
    if flat in (QgsWkbTypes.Polygon, QgsWkbTypes.MultiPolygon):
        working, ext_n, int_n = strip_degenerate_rings(working)
        _add_strip_counts(info, ext_n, int_n)
        stripped_first = info["rings_removed"] > 0
        if working is None or working.isEmpty():
            return QgsGeometry(), "empty", info
        # Bow-tie exteriors can have area 0; leave those for makeValid()/buffer(0).
        if stripped_first and working.area() <= 0.0:
            return QgsGeometry(), "empty", info

    if (
        not stripped_first
        and _geometry_is_geos_valid(working)
        and flat in (QgsWkbTypes.Polygon, QgsWkbTypes.MultiPolygon)
    ):
        return geom, "valid", info

    repaired = stripped_first
    if not _geometry_is_geos_valid(working):
        working, repair_status = _repair_invalid_cutline_geometry(working)
        if repair_status == "empty":
            return QgsGeometry(), "empty", info
        if repair_status == "invalid":
            stripped, ext_n, int_n = strip_degenerate_rings(working)
            _add_strip_counts(info, ext_n, int_n)
            if stripped is None or stripped.isEmpty() or stripped.area() <= 0.0:
                return QgsGeometry(), "empty", info
            if not _geometry_is_geos_valid(stripped):
                return stripped, "invalid", info
            working = stripped
        else:
            repaired = True
            extracted = _extract_polygonal_geometry(working)
            if extracted is None or extracted.isEmpty() or extracted.area() <= 0.0:
                return QgsGeometry(), "empty", info
            working = extracted

    extracted = _extract_polygonal_geometry(working)
    if extracted is None or extracted.isEmpty() or extracted.area() <= 0.0:
        return QgsGeometry(), "empty", info

    stripped, ext_n, int_n = strip_degenerate_rings(extracted)
    _add_strip_counts(info, ext_n, int_n)
    if stripped is None or stripped.isEmpty() or stripped.area() <= 0.0:
        return QgsGeometry(), "empty", info
    if not _geometry_is_geos_valid(stripped):
        try:
            buffered = stripped.buffer(0, 5)
        except Exception:
            buffered = None
        extracted = _extract_polygonal_geometry(buffered)
        if extracted is None or extracted.isEmpty() or extracted.area() <= 0.0:
            return QgsGeometry(), "empty", info
        stripped, ext_n, int_n = strip_degenerate_rings(extracted)
        _add_strip_counts(info, ext_n, int_n)
        if stripped is None or stripped.isEmpty() or stripped.area() <= 0.0:
            return QgsGeometry(), "empty", info
        if not _geometry_is_geos_valid(stripped):
            return stripped, "invalid", info
        repaired = True
    working = stripped

    if (
        not repaired
        and info["rings_removed"] == 0
        and _geometry_is_geos_valid(geom)
        and flat in (QgsWkbTypes.Polygon, QgsWkbTypes.MultiPolygon)
    ):
        return geom, "valid", info
    return working, "repaired", info


def _arc_timestamp_from_feature(feat, timestamp_field):
    """Normalize ping timestamp values to yyyy-MM-dd HH:mm:ss strings."""
    if not timestamp_field:
        return ""
    from .csv_prep_engine import _format_timestamp

    return _format_timestamp(feat[timestamp_field])


def _normalize_polygon_for_export(geom):
    """
    Reduce cascade intersection results to polygon/multipolygon geometries.

    GEOS intersections often return GeometryCollections (polygons + lines/points).
    The QGIS memory provider silently drops those, which is why only ~122/413
    pockets were being exported before normalization.
    """
    geom = _repair_geometry(geom)
    if geom is None or geom.isEmpty():
        return QgsGeometry()

    if hasattr(geom, "makeValid"):
        valid = geom.makeValid()
        if valid and not valid.isEmpty():
            geom = valid

    flat = QgsWkbTypes.flatType(geom.wkbType())

    if flat == QgsWkbTypes.GeometryCollection:
        polygons = []
        for part in geom.asGeometryCollection():
            part_norm = _normalize_polygon_for_export(part)
            if part_norm.isEmpty():
                continue
            part_flat = QgsWkbTypes.flatType(part_norm.wkbType())
            if part_flat == QgsWkbTypes.Polygon:
                polygons.append(part_norm.asPolygon())
            elif part_flat == QgsWkbTypes.MultiPolygon:
                polygons.extend(part_norm.asMultiPolygon())
        if not polygons:
            return QgsGeometry()
        return QgsGeometry.fromMultiPolygonXY(polygons)

    if flat in (QgsWkbTypes.Polygon, QgsWkbTypes.MultiPolygon):
        return geom

    try:
        buffered = geom.buffer(0, 1)
        if buffered and not buffered.isEmpty():
            return _normalize_polygon_for_export(buffered)
    except Exception:
        pass

    return QgsGeometry()


def _prepare_geometry_for_export(geom):
    """Backward-compatible wrapper for cascade export normalization."""
    return _normalize_polygon_for_export(geom)


def _write_cascade_pockets_to_gpkg(pockets, output_path, layer_name):
    """
    Write cascade pockets with OGR so complex intersection geometries export reliably.
    Returns (written_count, skipped_count).
    """
    from osgeo import ogr, osr

    driver = ogr.GetDriverByName("GPKG")
    if driver is None:
        raise RuntimeError("OGR GeoPackage driver is not available.")

    dataset = driver.CreateDataSource(output_path)
    if dataset is None:
        raise RuntimeError(f"Could not create GeoPackage: {output_path}")

    srs = osr.SpatialReference()
    srs.ImportFromEPSG(int(CRS_HK1980.authid().split(":")[1]))

    ogr_layer = dataset.CreateLayer(layer_name, srs, ogr.wkbMultiPolygon)
    if ogr_layer is None:
        raise RuntimeError(f"Could not create layer '{layer_name}' in GeoPackage.")

    for field_name, field_type, width in (
        ("pocket_id", ogr.OFTInteger, 0),
        ("cascade_rule", ogr.OFTString, 80),
        ("Participating_Towers", ogr.OFTString, 254),
        ("Timestamp", ogr.OFTString, 32),
    ):
        field = ogr.FieldDefn(field_name, field_type)
        if width:
            field.SetWidth(width)
        ogr_layer.CreateField(field)

    layer_defn = ogr_layer.GetLayerDefn()
    written = 0
    skipped = 0

    for pocket_id, pocket in enumerate(pockets, start=1):
        geom = _normalize_polygon_for_export(pocket["geometry"])
        if geom.isEmpty():
            skipped += 1
            continue

        ogr_geom = ogr.CreateGeometryFromWkt(geom.asWkt())
        if ogr_geom is None:
            skipped += 1
            continue

        ogr_geom = ogr.ForceToMultiPolygon(ogr_geom)
        if ogr_geom is None or ogr_geom.IsEmpty():
            skipped += 1
            continue

        ogr_feature = ogr.Feature(layer_defn)
        ogr_feature.SetField("pocket_id", pocket_id)
        ogr_feature.SetField("cascade_rule", pocket.get("rule", ""))
        ogr_feature.SetField(
            "Participating_Towers", "|".join(pocket.get("towers", []))
        )
        ogr_feature.SetField("Timestamp", pocket.get("timestamp", ""))
        ogr_feature.SetGeometry(ogr_geom)

        if ogr_layer.CreateFeature(ogr_feature) != 0:
            skipped += 1
        else:
            written += 1

    dataset = None
    return written, skipped, output_path


def _fallback_isolated_pockets(arcs):
    """One pocket per arc when full cascade logic fails or returns nothing."""
    pockets = []
    for arc in arcs:
        geom = _repair_geometry(arc.get("geometry"))
        if geom is None or geom.isEmpty():
            continue
        pockets.append(
            {
                "geometry": geom,
                "towers": [arc["tower"]],
                "rule": "Rule 1 - No Overlap (fallback)",
                "timestamp": arc.get("timestamp", ""),
            }
        )
    return pockets


def _raster_file_path(layer):
    """Return the on-disk path for a file-backed raster layer."""
    path = layer.source()
    if path and "|" in path:
        path = path.split("|", 1)[0]
    return path


def _require_processing_algorithm(algorithm_id):
    registry = QgsApplication.processingRegistry()
    if registry is None or registry.algorithmById(algorithm_id) is None:
        raise RuntimeError(
            f"Processing algorithm '{algorithm_id}' is not available. "
            "Install the 'Visibility Analysis' plugin from the QGIS plugin manager, "
            "enable it, and restart QGIS."
        )


class TAArcViewshedEngine:
    """Stateful engine holding intermediate layers and master viewshed paths."""

    def __init__(self, iface):
        self.iface = iface
        self.master_viewshed_paths = {}  # Cell_Site -> raster file path
        self.master_viewshed_output_dir = ""
        self.viewshed_with_ta_output_dir = ""
        self.combined_viewshed_output_dir = ""
        self.timestamped_viewshed_output_dir = ""
        self.last_viewshed_ta_count = 0
        self.last_viewshed_combined_count = 0
        self.cutline_repair_count = 0
        self.cutline_empty_after_repair_count = 0
        self.skipped_master_viewsheds = []
        self.last_master_sync_plan = None
        self._transform_wgs84_to_hk = QgsCoordinateTransform(
            CRS_WGS84, CRS_HK1980, QgsProject.instance()
        )
        self._configure_legend_auto_collapse()

    def _configure_legend_auto_collapse(self):
        """Fold symbology legend entries in the layer tree as layers are added."""
        if self.iface is None:
            return
        try:
            view = self.iface.layerTreeView()
            model = view.model() if view else None
            if model is not None:
                model.setAutoCollapseLegendNodes(0)
        except Exception:
            pass

    # ------------------------------------------------------------------ utils
    def log(self, message, level=Qgis.Info):
        QgsMessageLog.logMessage(message, LOG_TAG, level)

    def find_layer_by_name(self, name):
        layers = QgsProject.instance().mapLayersByName(name)
        return layers[0] if layers else None

    def _layer_tree_node_name(self, node):
        if node is None:
            return ""
        name = getattr(node, "name", "")
        if callable(name):
            name = name()
        return str(name or "")

    def find_groups_by_exact_name(self, group_name):
        """Return every layer-tree group whose name matches *group_name* exactly."""
        found = []

        def walk(node):
            for child in node.children():
                if hasattr(child, "children") and not hasattr(child, "layer"):
                    if self._layer_tree_node_name(child) == group_name:
                        found.append(child)
                    walk(child)

        walk(QgsProject.instance().layerTreeRoot())
        return found

    def find_unique_group_by_name(self, group_name):
        matches = self.find_groups_by_exact_name(group_name)
        if len(matches) > 1:
            raise RuntimeError(
                "More than one group named '{0}' exists. Remove the duplicate and try again.".format(
                    group_name
                )
            )
        return matches[0] if matches else None

    def find_unique_layer_by_name(self, name):
        layers = QgsProject.instance().mapLayersByName(name)
        if len(layers) > 1:
            raise RuntimeError(
                "More than one layer named '{0}' exists. Remove the duplicate and try again.".format(
                    name
                )
            )
        return layers[0] if layers else None

    def assert_unique_scenario_outputs(self, suffix=""):
        for name in (
            "Viewshed arcs{0}".format(suffix),
            "Combined Viewshed{0}".format(suffix),
            "Cell Site Arcs{0}".format(suffix),
            "Overlapped Cell Site Arcs{0}".format(suffix),
            "Unique_Cell_Sites{0}".format(suffix),
        ):
            if name.startswith("Viewshed") or name.startswith("Combined"):
                self.find_unique_group_by_name(name)
            else:
                self.find_unique_layer_by_name(name)

    def find_ta_polygons_layer(self):
        """Original TA arc polygon layer from Step 3."""
        return self.find_layer_by_name(LAYER_TA_POLYGONS)

    def find_cascade_layer(self):
        """Step 3 / Step 4 cascade pocket layer (current or legacy name)."""
        for name in (LAYER_CASCADE, LEGACY_LAYER_CASCADE, "Cascade_Polygons"):
            layer = self.find_layer_by_name(name)
            if layer is not None:
                return layer
        return None

    def _scenario_output_dir(self, suffix=""):
        """Directory named after scenario suffix, inside the project folder."""
        project_dir = QgsProject.instance().absolutePath()
        if not project_dir:
            raise RuntimeError(
                "Save the QGIS project before running this step. "
                "Outputs are written next to the project file."
            )
        folder_name = suffix.strip("_ ")
        if not folder_name:
            folder_name = "Default_Scenario"
        scenario_dir = os.path.join(project_dir, folder_name)
        os.makedirs(scenario_dir, exist_ok=True)
        return scenario_dir

    def _project_output_dir(self):
        """Directory containing the saved QGIS project file."""
        project_dir = QgsProject.instance().absolutePath()
        if not project_dir:
            raise RuntimeError(
                "Save the QGIS project before running this step. "
                "Outputs are written next to the project file."
            )
        return project_dir

    def _scenario_output_dir(self, suffix=""):
        """Directory named after scenario suffix, inside the project folder."""
        project_dir = QgsProject.instance().absolutePath()
        if not project_dir:
            raise RuntimeError(
                "Save the QGIS project before running this step. "
                "Outputs are written next to the project file."
            )
        folder_name = suffix.strip("_ ")
        if not folder_name:
            folder_name = "Default_Scenario"
        scenario_dir = os.path.join(project_dir, folder_name)
        os.makedirs(scenario_dir, exist_ok=True)
        return scenario_dir

    def _unique_sites_output_path(self, suffix=""):
        """GeoPackage next to the project file for Step 1 unique sites."""
        return os.path.join(self._scenario_output_dir(suffix), f"{LAYER_UNIQUE_SITES}{suffix}.gpkg")

    def _remove_output_files(self, *paths):
        """Delete prior Step 2 outputs so GDAL/OGR can recreate them."""
        for path in paths:
            if not path or not os.path.isfile(path):
                continue
            try:
                os.remove(path)
            except OSError as exc:
                self.log(f"Could not remove stale file {path}: {exc}", Qgis.Warning)

    def _observer_point_for_dem(self, geometry, source_crs, dem_layer):
        """Return observer location and CRS authid matching the DEM."""
        pt = geometry.asPoint()
        dem_crs = dem_layer.crs()
        if source_crs != dem_crs:
            transform = QgsCoordinateTransform(
                source_crs, dem_crs, QgsProject.instance()
            )
            pt = transform.transform(pt)
        return pt, dem_crs.authid()

    def _log_tower_dem_diagnostics(self, feat, dem_layer, tower, source_crs):
        """Log tower vs DEM details to help diagnose viewshed failures."""
        from .csv_prep_engine import _sample_dem_at_point

        geom = feat.geometry()
        if geom is None or geom.isEmpty():
            return

        pt_source = geom.asPoint()
        pt_dem, _ = self._observer_point_for_dem(geom, source_crs, dem_layer)
        layer_extent = dem_layer.extent()
        provider_extent = dem_layer.dataProvider().extent()
        elev = _sample_dem_at_point(dem_layer, pt_source, source_crs)

        self.log(
            f"DEM check for '{tower}': layer='{dem_layer.name()}', "
            f"crs={dem_layer.crs().authid()}, "
            f"tower=({pt_source.x():.2f}, {pt_source.y():.2f}) {source_crs.authid()}, "
            f"on_dem=({pt_dem.x():.2f}, {pt_dem.y():.2f}), "
            f"sample_elev={elev}, "
            f"layer_extent=({layer_extent.xMinimum():.0f}–{layer_extent.xMaximum():.0f}, "
            f"{layer_extent.yMinimum():.0f}–{layer_extent.yMaximum():.0f}), "
            f"provider_extent=({provider_extent.xMinimum():.0f}–{provider_extent.xMaximum():.0f}, "
            f"{provider_extent.yMinimum():.0f}–{provider_extent.yMaximum():.0f})"
        )

    def _load_processing_layer(self, output, name="temp"):
        """Load a processing OUTPUT value as a vector layer."""
        if isinstance(output, QgsVectorLayer):
            return output
        if isinstance(output, str):
            layer = QgsVectorLayer(output, name, "memory")
            if layer.isValid():
                return layer
            layer = QgsVectorLayer(output, name, "ogr")
            if layer.isValid():
                return layer
            raise RuntimeError(f"Failed to load processing output: {output}")
        raise RuntimeError(f"Unexpected processing output type: {type(output)!r}")

    def _master_viewshed_output_dir(self, suffix="", create=True):
        """
        Shared project-level folder for master viewsheds.

        Masters are tower/DEM coverage assets, not scenario-scoped. The suffix
        argument is ignored and kept only for call-site compatibility.
        Preview Sync and the live summary pass create=False so they write nothing.
        """
        del suffix
        project_dir = self._project_output_dir()
        output_dir = os.path.join(project_dir, GROUP_MASTER_VIEWSHEDS)
        if create:
            os.makedirs(output_dir, exist_ok=True)
        return output_dir

    def _master_viewshed_group_name(self, suffix=""):
        """Legend group for masters — always shared, never scenario-suffixed."""
        del suffix
        return GROUP_MASTER_VIEWSHEDS

    def _ta_polygons_output_path(self, suffix=""):
        """GeoPackage for original arc sectors before cascade (Step 3)."""
        return os.path.join(self._scenario_output_dir(suffix), f"{LAYER_TA_POLYGONS}{suffix}.gpkg")

    def _cascade_polygons_output_path(self, suffix=""):
        """GeoPackage next to the project file for Step 3 cascade pockets."""
        return os.path.join(self._scenario_output_dir(suffix), f"{LAYER_CASCADE}{suffix}.gpkg")

    def _viewshed_with_ta_output_dir(self, suffix=""):
        """Folder next to the project file for Step 4 TA polygon viewsheds."""
        output_dir = os.path.join(self._scenario_output_dir(suffix), f"{GROUP_VIEWSHED_WITH_TA}{suffix}")
        os.makedirs(output_dir, exist_ok=True)
        return output_dir

    def _combined_viewshed_output_dir(self, suffix=""):
        """Folder next to the project file for Step 4 combined viewsheds."""
        output_dir = os.path.join(
            self._scenario_output_dir(suffix), f"{GROUP_COMBINED_VIEWSHED}{suffix}"
        )
        os.makedirs(output_dir, exist_ok=True)
        return output_dir

    def _timestamped_viewshed_output_dir(self):
        """Legacy alias for combined viewshed output folder."""
        return self._combined_viewshed_output_dir()

    def _locked_gpkg_message(self, path):
        return (
            "Cannot write {0}. It may be locked or open in another program. "
            "Close anything using it and press Run Analysis again.".format(path)
        )

    def _release_vector_layer_handle(self, layer):
        import gc

        if layer is None:
            return
        try:
            if layer.isValid():
                layer.reload()
        except Exception:
            pass
        gc.collect()
        QgsApplication.processEvents()

    def _unload_project_layer_for_path(self, layer_name):
        import gc

        existing = self.find_layer_by_name(layer_name)
        placement = None
        visible = False
        if existing is not None and existing.isValid():
            node = QgsProject.instance().layerTreeRoot().findLayer(existing.id())
            if node is not None:
                visible = node.itemVisibilityChecked()
                parent = node.parent()
                placement = parent
            self._release_vector_layer_handle(existing)
            QgsProject.instance().removeMapLayer(existing.id())
        existing = None
        gc.collect()
        QgsApplication.processEvents()
        return placement, visible

    def _gpkg_is_readable(self, path):
        import gc

        if not path or not os.path.isfile(path):
            return False
        layer = QgsVectorLayer(path, "gpkg_check", "ogr")
        ok = bool(layer is not None and layer.isValid())
        self._release_vector_layer_handle(layer)
        layer = None
        gc.collect()
        return ok

    def _replace_gpkg_from_temp(self, temp_path, output_path, layer_name, layer_visible=False):
        """Replace *output_path* with *temp_path*. Never overwrite bytes in place."""
        import gc
        import shutil

        placement = None
        visible = layer_visible
        backup_path = None
        original_existed = os.path.isfile(output_path)
        if original_existed:
            placement, visible = self._unload_project_layer_for_path(layer_name)
            gc.collect()
            backup_path = output_path + ".csa_bak.gpkg"
            shutil.copyfile(output_path, backup_path)
            try:
                os.remove(output_path)
            except OSError:
                restored = QgsVectorLayer(output_path, layer_name, "ogr")
                if restored.isValid():
                    self._add_layer_at_project_root(restored, visible=visible)
                if os.path.isfile(backup_path):
                    try:
                        os.remove(backup_path)
                    except OSError:
                        pass
                raise RuntimeError(self._locked_gpkg_message(output_path))
        try:
            shutil.copyfile(temp_path, output_path)
            if not self._gpkg_is_readable(output_path):
                raise OSError("Replacement GeoPackage is not readable: {0}".format(output_path))
        except Exception:
            if backup_path and os.path.isfile(backup_path):
                try:
                    if os.path.isfile(output_path):
                        os.remove(output_path)
                    shutil.copyfile(backup_path, output_path)
                except OSError:
                    raise RuntimeError(
                        "Cannot write {0}. Restoration failed. Old results are in backup {1}.".format(
                            output_path, backup_path
                        )
                    )
            raise RuntimeError(self._locked_gpkg_message(output_path))
        try:
            os.remove(temp_path)
        except OSError:
            pass
        if backup_path and os.path.isfile(backup_path):
            try:
                os.remove(backup_path)
            except OSError:
                pass
        reloaded = QgsVectorLayer(output_path, layer_name, "ogr")
        if not reloaded.isValid():
            raise RuntimeError("Failed to load saved layer: {0}".format(output_path))
        if placement is not None:
            QgsProject.instance().addMapLayer(reloaded, False)
            placement.addLayer(reloaded)
            node = QgsProject.instance().layerTreeRoot().findLayer(reloaded.id())
            if node is not None:
                node.setItemVisibilityChecked(visible)
        else:
            self._add_layer_at_project_root(reloaded, visible=layer_visible)
        return reloaded, output_path

    def _save_vector_to_gpkg(self, memory_layer, output_path, layer_name):
        """Write a memory vector layer to GeoPackage and return the file layer."""
        expected = memory_layer.featureCount()
        write_path = output_path
        replacing = os.path.isfile(output_path)
        if replacing:
            import uuid

            write_path = os.path.join(
                os.path.dirname(output_path) or ".",
                "csa_tmp_vectors_{0}_{1}.gpkg".format(os.getpid(), uuid.uuid4().hex),
            )
            if os.path.isfile(write_path):
                try:
                    os.remove(write_path)
                except OSError:
                    raise RuntimeError(self._locked_gpkg_message(write_path))

        processing.run(
            "native:savefeatures",
            {
                "INPUT": memory_layer,
                "OUTPUT": write_path,
                "LAYER_NAME": layer_name,
            },
        )
        saved_layer = QgsVectorLayer(write_path, layer_name, "ogr")
        if not saved_layer.isValid():
            raise RuntimeError(f"Failed to load saved layer: {write_path}")

        actual = saved_layer.featureCount()
        if actual != expected:
            raise RuntimeError(
                f"GeoPackage save mismatch for '{layer_name}': wrote "
                f"{expected} feature(s) in memory but loaded {actual} from disk. "
                "Some cascade geometries may be invalid — check the message log."
            )
        if replacing:
            self._release_vector_layer_handle(saved_layer)
            saved_layer = None
            return self._replace_gpkg_from_temp(write_path, output_path, layer_name)
        return saved_layer, output_path

    def _collapse_layer_tree_node(self, node):
        """Fold a group or layer node and collapse expanded symbology legend entries."""
        if node is None:
            return
        from qgis.core import QgsLayerTreeGroup

        node.setCustomProperty("expandedLegendNodes", [])
        # QGIS sometimes ignores the first setExpanded(False) on new nodes.
        node.setExpanded(True)
        node.setExpanded(False)

        if isinstance(node, QgsLayerTreeGroup):
            for child in node.children():
                self._collapse_layer_tree_node(child)

    def _collapse_layer_tree_group(self, group, recursive=True):
        del recursive
        self._collapse_layer_tree_node(group)

    def _ensure_group(self, group_name):
        group = self.find_unique_group_by_name(group_name)
        if group is None:
            group = QgsProject.instance().layerTreeRoot().insertGroup(0, group_name)
            group.setExpanded(False)
        return group

    def _timestamp_subgroup_insert_index(self, parent, child_name):
        """Return insert index for newest-first timestamp subgroup ordering."""
        from qgis.core import QgsLayerTreeGroup

        new_key = _legend_subgroup_sort_key(child_name)
        for index, child in enumerate(parent.children()):
            if isinstance(child, QgsLayerTreeGroup):
                if _legend_subgroup_sort_key(child.name()) < new_key:
                    return index
        return len(parent.children())

    def _insert_timestamp_subgroup(self, parent, child_name):
        """Create a timestamp subgroup at its sorted legend position."""
        child = parent.findGroup(child_name)
        if child is not None:
            child.setExpanded(False)
            return child
        index = self._timestamp_subgroup_insert_index(parent, child_name)
        child = parent.insertGroup(index, child_name)
        child.setExpanded(False)
        return child

    def _ensure_subgroup(self, parent_name, child_name):
        """Return a nested subgroup, creating parent/child groups if needed."""
        parent = self._ensure_group(parent_name)
        return self._insert_timestamp_subgroup(parent, child_name)

    def _prepare_timestamp_subgroups(self, parent_name, ts_keys):
        """Pre-create timestamp subgroups newest-first before adding rasters."""
        if not ts_keys:
            return
        parent = self._ensure_group(parent_name)
        for ts_key in sorted(ts_keys, key=_legend_subgroup_sort_key, reverse=True):
            self._insert_timestamp_subgroup(parent, ts_key)

    def _clear_layer_tree_group(self, group_name):
        """Empty a legend group in place so a nested scenario group is reused, not moved."""
        group = self.find_unique_group_by_name(group_name)
        if group is None:
            return
        for node in list(group.findLayers()):
            layer = node.layer()
            if layer:
                QgsProject.instance().removeMapLayer(layer.id())
        for child in list(group.children()):
            group.removeChildNode(child)

    def _clear_legacy_cascade_groups(self):
        """Remove empty groups left by older Step 4 runs."""
        root = QgsProject.instance().layerTreeRoot()
        for child in list(root.children()):
            if not hasattr(child, "name"):
                continue
            name = child.name()
            if name.startswith("Cascade Viewsheds") or name == GROUP_TIMESTAMPED_VIEWSHEDS:
                root.removeChildNode(child)

    def _towers_from_polygon_feature(self, feat, mode):
        """Return display tower names and lookup keys from a polygon feature."""
        if mode == "ta":
            site = str(feat["Cell_Site"] or "").strip()
            if not site:
                return [], []
            return [site], [_tower_key(site)]

        towers_raw = feat["Participating_Towers"] or ""
        display_towers = [t.strip() for t in towers_raw.split("|") if t.strip()]
        return display_towers, [_tower_key(t) for t in display_towers]

    def _feature_key(self, feat, mode, index):
        """Stable numeric id for temp/output file naming."""
        if mode == "cascade" and feat.fields().indexOf("pocket_id") >= 0:
            return int(feat["pocket_id"])
        if feat.id() >= 0:
            return feat.id()
        return index + 1

    def _timestamp_from_polygon_feature(self, feat):
        """Read timestamp attribute from TA or cascade polygon features."""
        if feat.fields().indexOf("Timestamp") >= 0:
            return feat["Timestamp"]
        ts_field = _first_matching_field(feat.fields(), FIELD_TIMESTAMP)
        if ts_field:
            return feat[ts_field]
        return ""

    def _ensure_empty_combined_subgroups(self, group_name, ts_stats):
        """Legend placeholders for timestamps whose combined viewsheds are all empty."""
        parent = self.find_unique_group_by_name(group_name)
        if parent is None:
            return
        for ts_key, stats in ts_stats.items():
            if stats.get("visible", 0) == 0 and stats.get("empty", 0) > 0:
                label = f"{ts_key}{COMBINED_EMPTY_SUBGROUP_SUFFIX}"
                empty_group = parent.findGroup(ts_key)
                if empty_group is not None and not empty_group.findLayers():
                    parent.removeChildNode(empty_group)
                self._ensure_subgroup(group_name, label)
                self.log(
                    f"{group_name}/{label}: skipped {stats['empty']} empty "
                    "combined viewshed pocket(s)."
                )

    def _hide_viewshed_group(self, group_name):
        """Hide and collapse viewshed output groups and timestamp subgroups."""
        group = self.find_unique_group_by_name(group_name)
        if group is not None:
            self._collapse_layer_tree_group(group, recursive=True)
            group.setItemVisibilityChecked(False)

    def _apply_default_multicolour_symbology(self, group_names):
        """Apply multicoloured symbology to freshly generated viewshed groups."""
        from .symbology_engine import SYMBOL_MODE_MULTI, apply_viewshed_symbology

        root = QgsProject.instance().layerTreeRoot()
        for group_name in group_names:
            try:
                apply_viewshed_symbology(group_name, SYMBOL_MODE_MULTI)
            except ValueError:
                pass
            self._collapse_layer_tree_group(self.find_unique_group_by_name(group_name))
        if self.iface is not None:
            try:
                self.iface.layerTreeView().repaint()
            except Exception:
                pass

    def _gdal_last_error(self):
        from osgeo import gdal

        try:
            return str(gdal.GetLastErrorMsg() or "").strip()
        except Exception:
            return ""

    def _crop_failure_message(self, window, site, path, detail):
        gdal_text = self._gdal_last_error() or "(no GDAL error text)"
        extra = (" " + detail) if detail else ""
        return (
            "Window {0} failed at site {1}: master viewshed {2} could not be cropped."
            "{3} GDAL: {4}. Check the master file, or tick Force rebuild all master "
            "viewsheds in Step 2 and run again.".format(
                window or "unknown",
                site or "unknown",
                path or "(missing master file)",
                extra,
                gdal_text,
            )
        )

    def _expected_dsm_crs_authid(self):
        if hasattr(self, "dem_layer") and self.dem_layer is not None:
            try:
                authid = self.dem_layer.crs().authid()
                if authid:
                    return authid
            except Exception:
                pass
        return "EPSG:2326"

    def _master_raster_extent(self, dataset):
        geotransform = dataset.GetGeoTransform()
        cols = dataset.RasterXSize
        rows = dataset.RasterYSize
        x0 = geotransform[0]
        y0 = geotransform[3]
        x1 = geotransform[0] + cols * geotransform[1] + rows * geotransform[2]
        y1 = geotransform[3] + cols * geotransform[4] + rows * geotransform[5]
        return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)

    def _check_master_for_crop(self, path, geom, window, site):
        """Validate a required master TIFF before cropping. Adopted files get the same checks."""
        from osgeo import gdal, osr

        if not path or not os.path.isfile(path):
            raise RuntimeError(
                self._crop_failure_message(
                    window, site, path, " Master file is missing."
                )
            )
        try:
            size = os.path.getsize(path)
        except OSError as exc:
            raise RuntimeError(
                self._crop_failure_message(
                    window, site, path, " Master file size could not be read: {0}.".format(exc)
                )
            )
        if size <= 0:
            raise RuntimeError(
                self._crop_failure_message(
                    window, site, path, " Master file size is 0."
                )
            )

        dataset = gdal.Open(path, gdal.GA_ReadOnly)
        if dataset is None:
            raise RuntimeError(
                self._crop_failure_message(
                    window, site, path, " Master file could not be opened with GDAL."
                )
            )
        try:
            expected = self._expected_dsm_crs_authid()
            projection = dataset.GetProjection() or ""
            master_srs = osr.SpatialReference()
            if projection:
                master_srs.ImportFromWkt(projection)
            master_auth = ""
            try:
                master_srs.AutoIdentifyEPSG()
                master_auth = master_srs.GetAuthorityCode(None) or ""
            except Exception:
                master_auth = ""
            expected_code = expected.split(":")[-1] if expected else "2326"
            if master_auth != expected_code:
                raise RuntimeError(
                    self._crop_failure_message(
                        window,
                        site,
                        path,
                        " Master CRS {0} does not match DSM CRS {1}.".format(
                            ("EPSG:" + master_auth) if master_auth else (projection or "(none)"),
                            expected,
                        ),
                    )
                )

            if geom is None or geom.isEmpty():
                raise RuntimeError(
                    self._crop_failure_message(
                        window, site, path, " Arc geometry is empty."
                    )
                )
            bbox = geom.boundingBox()
            minx, miny, maxx, maxy = self._master_raster_extent(dataset)
            eps = 1e-6
            if (
                bbox.xMinimum() < minx - eps
                or bbox.yMinimum() < miny - eps
                or bbox.xMaximum() > maxx + eps
                or bbox.yMaximum() > maxy + eps
            ):
                raise RuntimeError(
                    self._crop_failure_message(
                        window,
                        site,
                        path,
                        " Master extent does not cover the arc being cropped.",
                    )
                )
        finally:
            dataset = None

    def _master_pixel_size(self, path):
        """Return absolute pixel width and height of a master raster."""
        from osgeo import gdal

        dataset = gdal.Open(path, gdal.GA_ReadOnly)
        if dataset is None:
            return None
        try:
            geotransform = dataset.GetGeoTransform()
            return abs(geotransform[1]), abs(geotransform[5])
        finally:
            dataset = None

    def _cutline_smaller_than_pixel(self, geom, path):
        """True when the arc bbox cannot cover one master pixel in either axis."""
        if geom is None or geom.isEmpty():
            return False
        pixel = self._master_pixel_size(path)
        if not pixel:
            return False
        bbox = geom.boundingBox()
        return bbox.width() < pixel[0] or bbox.height() < pixel[1]

    def _covering_pixel_output_bounds(self, geom, path):
        """
        Master-grid window covering *geom*, at least one pixel on each axis.

        GDAL Warp cannot create a 0-width or 0-height raster. Cascade overlap
        slivers can be smaller than the DSM pixel, so cropToCutline fails with
        'sizes must be larger than zero' even when the master is valid.
        """
        from osgeo import gdal

        dataset = gdal.Open(path, gdal.GA_ReadOnly)
        if dataset is None:
            raise RuntimeError("Master file could not be opened with GDAL.")
        try:
            geotransform = dataset.GetGeoTransform()
            cols = dataset.RasterXSize
            rows = dataset.RasterYSize
        finally:
            dataset = None

        bbox = geom.boundingBox()
        corners = (
            (bbox.xMinimum(), bbox.yMinimum()),
            (bbox.xMinimum(), bbox.yMaximum()),
            (bbox.xMaximum(), bbox.yMinimum()),
            (bbox.xMaximum(), bbox.yMaximum()),
        )
        pixel_x = []
        pixel_y = []
        det = geotransform[1] * geotransform[5] - geotransform[2] * geotransform[4]
        if det == 0:
            raise RuntimeError("Master geotransform is not invertible.")
        for x, y in corners:
            px = (
                geotransform[5] * (x - geotransform[0])
                - geotransform[2] * (y - geotransform[3])
            ) / det
            py = (
                -geotransform[4] * (x - geotransform[0])
                + geotransform[1] * (y - geotransform[3])
            ) / det
            pixel_x.append(px)
            pixel_y.append(py)

        col0 = int(math.floor(min(pixel_x)))
        col1 = int(math.ceil(max(pixel_x)))
        row0 = int(math.floor(min(pixel_y)))
        row1 = int(math.ceil(max(pixel_y)))
        if col1 <= col0:
            col1 = col0 + 1
        if row1 <= row0:
            row1 = row0 + 1
        col0 = max(0, min(cols - 1, col0))
        row0 = max(0, min(rows - 1, row0))
        col1 = max(col0 + 1, min(cols, col1))
        row1 = max(row0 + 1, min(rows, row1))

        def pixel_to_world(col, row):
            x = geotransform[0] + col * geotransform[1] + row * geotransform[2]
            y = geotransform[3] + col * geotransform[4] + row * geotransform[5]
            return x, y

        x0, y0 = pixel_to_world(col0, row0)
        x1, y1 = pixel_to_world(col1, row1)
        return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)

    def _warp_cutline_to_memory(
        self,
        path,
        mask_vsi_path,
        crs_authid,
        output_bounds,
        crop_to_cutline,
        actual_nodata,
    ):
        """Warp one master through the cutline into an in-memory raster."""
        from osgeo import gdal

        warp_kwargs = {
            "format": "MEM",
            "outputBounds": list(output_bounds),
            "cutlineDSName": mask_vsi_path,
            "cropToCutline": bool(crop_to_cutline),
            "srcSRS": crs_authid,
            "dstSRS": crs_authid,
            "creationOptions": ["COMPRESS=LZW"],
        }
        if actual_nodata is not None:
            warp_kwargs["srcNodata"] = actual_nodata
            warp_kwargs["dstNodata"] = actual_nodata
        return gdal.Warp("", path, **warp_kwargs)

    def _write_cutline_mask(
        self, feat, crs_authid, mask_vsi_path, window, site, path, geom=None
    ):
        """Write a valid non-empty cutline mask. MultiPolygon pockets are stored as MultiPolygon."""
        from osgeo import gdal, ogr, osr

        if geom is None:
            geom = feat.geometry()
        if geom is None or geom.isEmpty():
            raise RuntimeError(
                self._crop_failure_message(
                    window, site, path, " Cutline mask geometry is empty."
                )
            )
        if hasattr(geom, "isGeosValid") and not geom.isGeosValid():
            raise RuntimeError(
                self._crop_failure_message(
                    window, site, path, " Cutline mask geometry is invalid."
                )
            )

        srs = osr.SpatialReference()
        srs.SetFromUserInput(crs_authid)
        driver = ogr.GetDriverByName("GPKG")
        ds_mask = driver.CreateDataSource(mask_vsi_path)
        if ds_mask is None:
            raise RuntimeError(
                self._crop_failure_message(
                    window, site, path, " Could not create in-memory cutline mask."
                )
            )
        try:
            # Cascade pockets may be MultiPolygon while a Polygon mask layer would drop them.
            layer_mask = ds_mask.CreateLayer("mask", srs, ogr.wkbMultiPolygon)
            if layer_mask is None:
                raise RuntimeError(
                    self._crop_failure_message(
                        window, site, path, " Could not create cutline mask layer."
                    )
                )
            ogr_geom = ogr.CreateGeometryFromWkt(geom.asWkt())
            if ogr_geom is None or ogr_geom.IsEmpty():
                raise RuntimeError(
                    self._crop_failure_message(
                        window, site, path, " Cutline mask geometry could not be written."
                    )
                )
            if hasattr(ogr_geom, "IsValid") and not ogr_geom.IsValid():
                raise RuntimeError(
                    self._crop_failure_message(
                        window, site, path, " Cutline mask geometry is invalid."
                    )
                )
            ogr_geom = ogr.ForceToMultiPolygon(ogr_geom)
            if ogr_geom is None or ogr_geom.IsEmpty():
                raise RuntimeError(
                    self._crop_failure_message(
                        window, site, path, " Cutline mask MultiPolygon conversion produced an empty geometry."
                    )
                )
            feature = ogr.Feature(layer_mask.GetLayerDefn())
            feature.SetGeometry(ogr_geom)
            created = layer_mask.CreateFeature(feature)
            feature = None
            if created != 0:
                raise RuntimeError(
                    self._crop_failure_message(
                        window, site, path, " Cutline mask feature was not written."
                    )
                )
            layer_mask.ResetReading()
            written = layer_mask.GetFeatureCount()
            if written < 1:
                raise RuntimeError(
                    self._crop_failure_message(
                        window, site, path, " Cutline mask dataset is empty after write."
                    )
                )
            check = layer_mask.GetNextFeature()
            if check is None or check.GetGeometryRef() is None or check.GetGeometryRef().IsEmpty():
                raise RuntimeError(
                    self._crop_failure_message(
                        window, site, path, " Cutline mask feature geometry is empty."
                    )
                )
            check = None
            layer_mask = None
        finally:
            ds_mask = None
        return mask_vsi_path

    def _compute_clipped_viewshed_binary(
        self,
        feat,
        mode,
        feature_key,
        towers,
        display_towers,
        work_dir,
        window_label="",
        site_label="",
    ):
        """Build a clipped binary viewshed array for one polygon feature using in-memory GDAL and caching."""
        del mode, work_dir
        window = window_label or _timestamp_subgroup_key(
            self._timestamp_from_polygon_feature(feat)
        )
        site = site_label or (
            display_towers[0] if display_towers else (towers[0] if towers else "")
        )
        missing = [t for t in towers if t not in self.master_viewshed_paths]
        if missing:
            missing_site = missing[0]
            raise RuntimeError(
                self._crop_failure_message(
                    window,
                    missing_site,
                    self.master_viewshed_paths.get(missing_site, ""),
                    " Master viewshed is missing.",
                )
            )
        raster_paths = [self.master_viewshed_paths[t] for t in towers]
        if not raster_paths:
            raise RuntimeError(
                self._crop_failure_message(
                    window, site, "", " No master viewshed was available to crop."
                )
            )

        layer_name, file_stem = _viewshed_layer_names(display_towers, feature_key)

        raw_geom = feat.geometry()
        if raw_geom is None or raw_geom.isEmpty():
            raise RuntimeError(
                self._crop_failure_message(
                    window,
                    site,
                    raster_paths[0],
                    " Cutline mask geometry is empty.",
                )
            )
        prepared = prepare_cutline_geometry(raw_geom)
        cut_geom, cut_status = prepared[0], prepared[1]
        cut_info = prepared[2] if len(prepared) > 2 else _empty_strip_info()
        rings_removed = int(cut_info.get("rings_removed") or 0)
        exterior_removed = int(cut_info.get("exterior_removed") or 0)
        interior_removed = int(cut_info.get("interior_removed") or 0)
        if cut_status == "valid":
            cut_geom = raw_geom
        elif cut_status == "repaired":
            self.cutline_repair_count = getattr(self, "cutline_repair_count", 0) + 1
            if rings_removed:
                self.log(
                    "Window {0} site {1}: cutline geometry stripped {2} degenerate "
                    "ring(s) ({3} exterior, {4} interior) and repaired.".format(
                        window, site, rings_removed, exterior_removed, interior_removed
                    )
                )
            else:
                self.log(
                    "Window {0} site {1}: cutline geometry was invalid and repaired.".format(
                        window, site
                    )
                )
        elif cut_status == "empty":
            if rings_removed:
                self.cutline_repair_count = getattr(self, "cutline_repair_count", 0) + 1
                self.log(
                    "Window {0} site {1}: cutline geometry stripped {2} degenerate "
                    "ring(s) ({3} exterior, {4} interior).".format(
                        window, site, rings_removed, exterior_removed, interior_removed
                    )
                )
            self.cutline_empty_after_repair_count = (
                getattr(self, "cutline_empty_after_repair_count", 0) + 1
            )
            self.log(
                "Window {0} site {1}: cutline geometry was empty after repair; "
                "treated as empty / no line of sight.".format(window, site)
            )
            return {
                "binary": None,
                "meta": None,
                "digest": None,
                "layer_name": layer_name,
                "file_stem": file_stem,
                "empty_after_repair": True,
            }
        else:
            raise RuntimeError(
                self._crop_failure_message(
                    window,
                    site,
                    raster_paths[0],
                    " Cutline mask geometry is invalid.",
                )
            )

        # --- Geometry Cache (#2: Eliminates redundant math for stationary/slow targets) ---
        cache_key = (cut_geom.asWkt(), tuple(sorted(towers)))
        if not hasattr(self, "_pocket_cache"):
            self._pocket_cache = {}
            
        if cache_key in self._pocket_cache:
            cached = self._pocket_cache[cache_key]
            return {
                "binary": cached["binary"],
                "meta": cached["meta"],
                "digest": cached["digest"],
                "layer_name": layer_name,
                "file_stem": file_stem,
            }

        # --- In-Memory NumPy Processing (#1: Eliminates disk I/O bottlenecks) ---
        from osgeo import gdal
        import uuid

        bbox = cut_geom.boundingBox()
        # Add 1.0 buffer to ensure crop bounding box encompasses cutline
        bbox.grow(max(bbox.width(), bbox.height()) * 0.01 + 1.0)
        minX, maxX, minY, maxY = bbox.xMinimum(), bbox.xMaximum(), bbox.yMinimum(), bbox.yMaximum()

        # Dynamically inject the correct CRS from the DEM layer
        crs_authid = self.dem_layer.crs().authid() if hasattr(self, 'dem_layer') and self.dem_layer else "EPSG:2326"

        for tower, path in zip(towers, raster_paths):
            self._check_master_for_crop(path, cut_geom, window, tower)

        # Sub-pixel cascade slivers cannot use cropToCutline: GDAL refuses a 0xN raster.
        use_pixel_window = self._cutline_smaller_than_pixel(
            cut_geom, raster_paths[0]
        )
        if use_pixel_window:
            minX, minY, maxX, maxY = self._covering_pixel_output_bounds(
                cut_geom, raster_paths[0]
            )
        
        # Write mask geometry to an in-memory GeoPackage for GDAL Warp cutline
        mask_vsi_path = f"/vsimem/mask_{uuid.uuid4().hex}.gpkg"

        binary_layers = []
        meta = None

        try:
            self._write_cutline_mask(
                feat,
                crs_authid,
                mask_vsi_path,
                window,
                site,
                raster_paths[0],
                geom=cut_geom,
            )

            for tower, path in zip(towers, raster_paths):
                # Open the source dataset to read its exact NoData value
                src_ds = gdal.Open(path)
                if src_ds is None:
                    raise RuntimeError(
                        self._crop_failure_message(
                            window,
                            tower,
                            path,
                            " Master file could not be opened with GDAL.",
                        )
                    )
                src_band = src_ds.GetRasterBand(1)
                actual_nodata = src_band.GetNoDataValue()
                src_ds = None

                ds = None
                warp_error = None
                try:
                    ds = self._warp_cutline_to_memory(
                        path,
                        mask_vsi_path,
                        crs_authid,
                        [minX, minY, maxX, maxY],
                        not use_pixel_window,
                        actual_nodata,
                    )
                except Exception as exc:
                    warp_error = exc
                    ds = None

                if (not ds) and (not use_pixel_window):
                    last = self._gdal_last_error().lower()
                    err_text = "{0} {1}".format(warp_error or "", last).lower()
                    if "larger than zero" in err_text:
                        pix_bounds = self._covering_pixel_output_bounds(
                            feat.geometry(), path
                        )
                        try:
                            ds = self._warp_cutline_to_memory(
                                path,
                                mask_vsi_path,
                                crs_authid,
                                pix_bounds,
                                False,
                                actual_nodata,
                            )
                            warp_error = None
                        except Exception as exc:
                            warp_error = exc
                            ds = None
                
                if not ds:
                    raise RuntimeError(
                        self._crop_failure_message(
                            window,
                            tower,
                            path,
                            " In-memory warp failed using cutline {0}.".format(mask_vsi_path),
                        )
                    )
                    
                band = ds.GetRasterBand(1)
                arr = band.ReadAsArray()
                
                if meta is None:
                    meta = {
                        "nodata": band.GetNoDataValue(),
                        "geotransform": ds.GetGeoTransform(),
                        "projection": ds.GetProjection(),
                    }
                    
                binary_layers.append(_array_to_binary(arr, meta["nodata"]))
                ds = None

            if not binary_layers:
                raise RuntimeError(
                    self._crop_failure_message(
                        window, site, raster_paths[0], " Crop produced no raster data."
                    )
                )

            # Multiply all tower visibility grids together
            combined = binary_layers[0].copy()
            for layer_arr in binary_layers[1:]:
                if layer_arr.shape != combined.shape:
                    min_rows = min(combined.shape[0], layer_arr.shape[0])
                    min_cols = min(combined.shape[1], layer_arr.shape[1])
                    combined = combined[:min_rows, :min_cols] * layer_arr[:min_rows, :min_cols]
                else:
                    combined = combined * layer_arr

            digest = _binary_visibility_digest(combined, meta)

            # Save to cache
            self._pocket_cache[cache_key] = {
                "binary": combined,
                "meta": meta,
                "digest": digest
            }

            return {
                "binary": combined,
                "meta": meta,
                "digest": digest,
                "layer_name": layer_name,
                "file_stem": file_stem,
            }

        finally:
            gdal.Unlink(mask_vsi_path)

    def _finalize_viewshed_pass_results(
        self,
        group_name,
        output_dir,
        pending_records,
        ordered_ts_keys,
        merge_timestamp_ranges,
        skip_empty_combined,
        ts_combined_stats,
    ):
        """
        Dedupe (#1), merge adjacent timestamp ranges (#3), write compressed TIFs (#4).
        """
        registry = _ViewshedPatternRegistry(output_dir)
        created_count = 0
        range_layers = defaultdict(list)

        if merge_timestamp_ranges:
            ranged = _merge_global_timestamp_ranges(pending_records, ordered_ts_keys)
        else:
            ranged = []
            for rec in sorted(
                pending_records, key=lambda item: _timestamp_sort_key(item["ts_key"])
            ):
                item = dict(rec)
                item["start_key"] = rec["ts_key"]
                item["end_key"] = rec["ts_key"]
                item["range_key"] = rec["ts_key"]
                ranged.append(item)

        for item in ranged:
            if skip_empty_combined and not item["binary"].any():
                ts_combined_stats[item["range_key"]]["empty"] += 1
                continue

            canonical_path = registry.get_or_write(
                item["digest"], item["binary"], item["meta"]
            )
            range_layers[item["range_key"]].append(
                {
                    "layer_name": item["layer_name"],
                    "path": canonical_path,
                    "file_stem": item["file_stem"],
                }
            )

        if range_layers:
            self._prepare_timestamp_subgroups(group_name, range_layers.keys())

        for range_key in sorted(range_layers.keys(), key=_legend_subgroup_sort_key):
            subgroup = self._ensure_subgroup(group_name, range_key)
            for layer_info in range_layers[range_key]:
                raster_layer = QgsRasterLayer(
                    layer_info["path"], layer_info["layer_name"], "gdal"
                )
                if not raster_layer.isValid():
                    raise RuntimeError(
                        f"Failed to load clipped viewshed: {layer_info['path']}"
                    )
                    
                if hasattr(self, 'dem_layer') and self.dem_layer is not None:
                    raster_layer.setCrs(self.dem_layer.crs())
                    
                QgsProject.instance().addMapLayer(raster_layer, False)
                subgroup.addLayer(raster_layer)
                created_count += 1
                if skip_empty_combined:
                    ts_combined_stats[range_key]["visible"] += 1
                self.log(
                    f"{layer_info['layer_name']}: reused pattern {layer_info['path']} "
                    f"under {group_name}/{range_key}"
                )

        unique_patterns = len(registry._paths)
        if unique_patterns and len(pending_records) > unique_patterns:
            self.log(
                f"{group_name}: stored {unique_patterns} unique compressed pattern(s) "
                f"for {len(pending_records)} timestamp feature(s)."
            )
        return created_count

    def _compute_viewshed_pass_records(
        self,
        polygon_layer,
        group_name,
        output_dir,
        mode,
        work_subdir,
        progress_callback=None,
        cancel_fn=None,
    ):
        """Clip every polygon in memory. Does not write legend groups."""
        self._pocket_cache = {}  # Clear geometry cache per pass

        features = list(polygon_layer.getFeatures())
        total = len(features) or 1
        skip_empty_combined = mode == "cascade"
        ts_combined_stats = defaultdict(lambda: {"visible": 0, "empty": 0})
        work_dir = os.path.join(output_dir, work_subdir)
        os.makedirs(work_dir, exist_ok=True)

        ordered_ts_keys = sorted(
            {
                _timestamp_subgroup_key(self._timestamp_from_polygon_feature(feat))
                for feat in features
            }
            - {""},
            key=_timestamp_sort_key,
        )

        pending_records = []
        for idx, feat in enumerate(features):
            if cancel_fn and cancel_fn():
                break

            if progress_callback:
                progress_callback(int(100 * idx / total))

            display_towers, towers = self._towers_from_polygon_feature(feat, mode)
            if not towers:
                continue

            feature_key = self._feature_key(feat, mode, idx)
            ts_key = _timestamp_subgroup_key(self._timestamp_from_polygon_feature(feat))
            site_label = display_towers[0] if display_towers else towers[0]

            missing = [t for t in towers if t not in self.master_viewshed_paths]
            if missing:
                raise RuntimeError(
                    self._crop_failure_message(
                        ts_key,
                        missing[0],
                        "",
                        " Master viewshed is missing.",
                    )
                )

            computed = self._compute_clipped_viewshed_binary(
                feat,
                mode,
                feature_key,
                towers,
                display_towers,
                work_dir,
                window_label=ts_key,
                site_label=site_label,
            )
            if computed is None:
                raise RuntimeError(
                    self._crop_failure_message(
                        ts_key,
                        site_label,
                        self.master_viewshed_paths.get(towers[0], ""),
                        " Viewshed crop returned no result.",
                    )
                )

            if computed.get("empty_after_repair"):
                ts_combined_stats[ts_key]["empty"] += 1
                continue

            if skip_empty_combined and not computed["binary"].any():
                ts_combined_stats[ts_key]["empty"] += 1
                self.log(
                    f"{computed['layer_name']}: no visible cells in combined viewshed; "
                    f"skipped ({group_name}/{ts_key})."
                )
                continue

            pending_records.append(
                {
                    "ts_key": ts_key,
                    "layer_name": computed["layer_name"],
                    "file_stem": computed["file_stem"],
                    "binary": computed["binary"],
                    "meta": computed["meta"],
                    "digest": computed["digest"],
                }
            )

        if progress_callback:
            progress_callback(100)
        return {
            "pending_records": pending_records,
            "ordered_ts_keys": ordered_ts_keys,
            "ts_combined_stats": ts_combined_stats,
            "skip_empty_combined": skip_empty_combined,
        }

    def _run_viewshed_analysis_pass(
        self,
        polygon_layer,
        group_name,
        output_dir,
        mode,
        work_subdir,
        progress_callback=None,
        cancel_fn=None,
    ):
        """
        Multiply master viewsheds per polygon feature and clip to its geometry.

        mode='ta' uses original TA polygons (single tower per feature).
        mode='cascade' uses TA polygon overlapped pockets.
        """
        records = self._compute_viewshed_pass_records(
            polygon_layer,
            group_name,
            output_dir,
            mode,
            work_subdir,
            progress_callback=progress_callback,
            cancel_fn=cancel_fn,
        )
        created_count = self._finalize_viewshed_pass_results(
            group_name,
            output_dir,
            records["pending_records"],
            records["ordered_ts_keys"],
            False,
            records["skip_empty_combined"],
            records["ts_combined_stats"],
        )

        if records["skip_empty_combined"]:
            self._ensure_empty_combined_subgroups(group_name, records["ts_combined_stats"])

        if progress_callback:
            progress_callback(100)
        return created_count

    def _add_vector_to_project(self, layer, group_name=None):
        if group_name:
            group = self._ensure_group(group_name)
            QgsProject.instance().addMapLayer(layer, False)
            group.addLayer(layer)
        else:
            self._add_layer_at_project_root(layer)
        return layer

    def _add_layer_at_project_root(self, layer, visible=True):
        """Add a layer at the top level of the legend, outside any group."""
        QgsProject.instance().addMapLayer(layer, False)
        node = QgsProject.instance().layerTreeRoot().insertLayer(0, layer)
        if node is not None and not visible:
            node.setItemVisibilityChecked(False)
        return layer

    def _add_raster_to_project(self, path, layer_name, group_name=None, crs=None):
        layer = QgsRasterLayer(path, layer_name)
        if not layer.isValid():
            raise RuntimeError(f"Failed to load raster: {path}")
            
        if crs is not None:
            layer.setCrs(crs)
            
        if group_name:
            group = self._ensure_group(group_name)
            QgsProject.instance().addMapLayer(layer, False)
            group.addLayer(layer)
        else:
            self._add_layer_at_project_root(layer)
        return layer

    def resolve_master_viewshed_paths(self, suffix=""):
        """
        Build Cell_Site -> viewshed file path mapping from the current project.

        Uses in-memory paths from Step 2 when available, otherwise loads rasters
        from the shared Master Viewshed group/folder, then legacy scenario folders.
        """
        if self.master_viewshed_paths:
            return self.master_viewshed_paths

        resolved = {}
        root = QgsProject.instance().layerTreeRoot()
        group_names = [GROUP_MASTER_VIEWSHEDS] + list(LEGACY_MASTER_VIEWSHED_GROUPS)
        # Include older scenario-suffixed master groups as a fallback.
        for child in root.children():
            if not hasattr(child, "name"):
                continue
            name = child.name()
            if name.startswith(GROUP_MASTER_VIEWSHEDS) and name not in group_names:
                group_names.append(name)

        for group_name in group_names:
            group = root.findGroup(group_name)
            if group is None:
                continue
            for node in group.findLayers():
                layer = node.layer()
                if layer is None or layer.type() != QgsMapLayerType.RasterLayer:
                    continue
                name = layer.name()
                if not name.startswith(VIEWSHED_LAYER_PREFIX):
                    continue
                tower = _tower_key(name[len(VIEWSHED_LAYER_PREFIX):])
                path = _raster_file_path(layer)
                if tower and path and os.path.isfile(path) and tower not in resolved:
                    resolved[tower] = path

        if not resolved:
            try:
                project_dir = self._project_output_dir()
            except RuntimeError:
                project_dir = ""

            output_dirs = []
            if project_dir:
                shared = os.path.join(project_dir, GROUP_MASTER_VIEWSHEDS)
                if os.path.isdir(shared):
                    output_dirs.append(shared)
                for name in LEGACY_MASTER_VIEWSHED_GROUPS:
                    path = os.path.join(project_dir, name)
                    if os.path.isdir(path):
                        output_dirs.append(path)
                # Legacy scenario-nested Master Viewshed_* folders.
                for root_dir, dirnames, _filenames in os.walk(project_dir):
                    depth = root_dir[len(project_dir):].count(os.sep)
                    if depth > 2:
                        dirnames[:] = []
                        continue
                    for dirname in list(dirnames):
                        if dirname.startswith(GROUP_MASTER_VIEWSHEDS):
                            path = os.path.join(root_dir, dirname)
                            if path not in output_dirs:
                                output_dirs.append(path)

            sites_layer = self.find_layer_by_name(LAYER_UNIQUE_SITES)
            # Also try scenario-suffixed unique sites layers.
            if sites_layer is None and suffix:
                sites_layer = self.find_layer_by_name(f"{LAYER_UNIQUE_SITES}{suffix}")

            for output_dir in output_dirs:
                if not sites_layer:
                    break
                tower_field = _first_matching_field(
                    sites_layer.fields(), FIELD_TOWER
                )
                if not tower_field:
                    break
                for idx, feat in enumerate(sites_layer.getFeatures()):
                    tower = _tower_key(feat[tower_field])
                    if not tower or tower in resolved:
                        continue
                    file_stem = _safe_file_stem(tower, f"site_{idx}")
                    viewshed_path = os.path.join(
                        output_dir, f"{file_stem}_viewshed.tif"
                    )
                    if os.path.isfile(viewshed_path):
                        resolved[tower] = viewshed_path

        if resolved:
            self.master_viewshed_paths.update(resolved)
            try:
                self.master_viewshed_output_dir = self._master_viewshed_output_dir()
            except RuntimeError:
                self.master_viewshed_output_dir = os.path.dirname(
                    next(iter(resolved.values()))
                )
            self.log(
                f"Resolved {len(resolved)} master viewshed(s) for analysis."
            )
        return self.master_viewshed_paths

    def _transform_point_to_hk(self, point_wgs84):
        """Transform a QgsPointXY in WGS84 to HK1980."""
        return self._transform_wgs84_to_hk.transform(point_wgs84)

    def _resolve_field_map(self, layer):
        fields = layer.fields()
        field_map = {
            "tower": _first_matching_field(fields, FIELD_TOWER),
            "min_r": _first_matching_field(fields, FIELD_MIN_RADIUS),
            "max_r": _first_matching_field(fields, FIELD_MAX_RADIUS),
            "start_az": _first_matching_field(fields, FIELD_START_AZ),
            "end_az": _first_matching_field(fields, FIELD_END_AZ),
            "azimuth": _first_matching_field(fields, FIELD_AZIMUTH),
            "beam": _first_matching_field(fields, FIELD_BEAM_WIDTH),
            "timestamp": _first_matching_field(fields, FIELD_TIMESTAMP),
            "observer_h": _first_matching_field(fields, FIELD_OBSERVER_H),
        }
        missing = [k for k in ("tower", "min_r", "max_r") if field_map[k] is None]
        if missing:
            raise ValueError(
                "Ping layer is missing required fields. Expected tower ID and radius columns. "
                f"Could not resolve: {missing}. "
                f"Available fields: {[f.name() for f in fields]}"
            )
        return field_map

    def _centroid_xy(self, points):
        """Mean location of one or more HK1980 points."""
        if not points:
            return QgsPointXY(0, 0)
        if len(points) == 1:
            return points[0]
        xs = [pt.x() for pt in points]
        ys = [pt.y() for pt in points]
        return QgsPointXY(sum(xs) / len(xs), sum(ys) / len(ys))

    def _site_lookup(self, sites_layer):
        """Build Cell_Site -> {point_hk, min_radius, max_radius} from unique sites layer."""
        tower_field = _first_matching_field(sites_layer.fields(), FIELD_TOWER)
        if not tower_field:
            raise ValueError("Unique sites layer is missing a Cell_Site field.")

        lookup = {}
        for feat in sites_layer.getFeatures():
            tower = _tower_key(feat[tower_field])
            if not tower:
                continue
            lookup[tower] = {
                "point": feat.geometry().asPoint(),
                "min_radius": float(feat["min_radius"]),
                "max_radius": float(feat["max_radius"]),
            }
        return lookup

    # --------------------------------------------------------- arc geometry
    @staticmethod
    def build_arc_sector_polygon(center, inner_r, outer_r, start_deg, end_deg, segments=ARC_SEGMENTS):
        """
        Build an annular sector polygon in projected coordinates (metres).

        Azimuth convention: 0° = North, clockwise positive (survey/GIS standard).
        """
        if outer_r <= 0:
            return QgsGeometry()
        inner_r = max(0.0, inner_r)
        if inner_r >= outer_r:
            inner_r = 0.0

        start_deg = _normalize_azimuth(start_deg)
        end_deg = _normalize_azimuth(end_deg)
        if end_deg <= start_deg:
            end_deg += 360.0

        sweep = end_deg - start_deg
        steps = max(3, int(round(segments * sweep / 360.0)))

        def _ring(radius, angle_start, angle_end, step_count, reverse=False):
            pts = []
            for i in range(step_count + 1):
                t = i / step_count
                ang = math.radians(angle_start + t * (angle_end - angle_start))
                # North-based clockwise: x = sin(az), y = cos(az)
                x = center.x() + radius * math.sin(ang)
                y = center.y() + radius * math.cos(ang)
                pts.append(QgsPointXY(x, y))
            if reverse:
                pts.reverse()
            return pts

        outer_pts = _ring(outer_r, start_deg, end_deg, steps, reverse=False)
        if inner_r > 0:
            inner_pts = _ring(inner_r, start_deg, end_deg, steps, reverse=True)
            ring = outer_pts + inner_pts + [outer_pts[0]]
        else:
            ring = [QgsPointXY(center.x(), center.y())] + outer_pts + [QgsPointXY(center.x(), center.y())]

        return QgsGeometry.fromPolygonXY([ring])

    def _arc_angles_from_feature(self, feat, field_map):
        """Resolve start/end azimuth for one ping feature."""
        if field_map["start_az"] and field_map["end_az"]:
            start_az = _safe_float(feat[field_map["start_az"]])
            end_az = _safe_float(feat[field_map["end_az"]])
            return start_az, end_az

        az = _safe_float(feat[field_map["azimuth"]]) if field_map["azimuth"] else 0.0
        beam = _safe_float(feat[field_map["beam"]], 120.0) if field_map["beam"] else 120.0
        half = beam / 2.0
        return _normalize_azimuth(az - half), _normalize_azimuth(az + half)

    def _build_arc_from_ping(self, feat, field_map, site_lookup):
        tower = _tower_key(feat[field_map["tower"]])
        if tower not in site_lookup:
            raise ValueError(f"Ping references unknown tower '{tower}'. Run Prepare Cell Site Data first.")

        site = site_lookup[tower]
        min_r = _safe_float(feat[field_map["min_r"]], site["min_radius"])
        max_r = _safe_float(feat[field_map["max_r"]], site["max_radius"])
        start_az, end_az = self._arc_angles_from_feature(feat, field_map)

        geom = self.build_arc_sector_polygon(
            site["point"], min_r, max_r, start_az, end_az
        )
        timestamp = _arc_timestamp_from_feature(feat, field_map["timestamp"])

        return {
            "tower": tower,
            "geometry": geom,
            "timestamp": timestamp,
            "min_r": min_r,
            "max_r": max_r,
            "start_az": start_az,
            "end_az": end_az,
        }

    # ----------------------------------------------------------- Step 1
    def extract_unique_sites(
        self, ping_layer, dem_layer=None, progress_callback=None, suffix="", persist=True
    ):
        """
        Parse ping layer, transform tower coordinates to EPSG:2326, and
        aggregate global Min_Radius / Max_Radius / observer AGL per unique Cell_Site.

        observer_height on the prepared layer is metres above the DSM cell.
        Later steps read only observer_height and never recalculate it from
        sheet_height, dem_ground or dsm_roof. A manual edit of observer_height
        is used as stored.
        """
        from .csv_prep_engine import _is_null_value

        field_map = self._resolve_field_map(ping_layer)
        tower_field = field_map["tower"]
        if not field_map.get("observer_h"):
            raise ValueError(
                "Prepared_Ping_Layer is missing observer_height. Re-run Prepare Cell Site Data."
            )

        aggregates = {}
        total = ping_layer.featureCount() or 1
        for i, feat in enumerate(ping_layer.getFeatures()):
            if progress_callback and i % 50 == 0:
                progress_callback(int(100 * i / total))

            tower = _tower_key(feat[tower_field])
            if not tower:
                continue

            pt_wgs84 = feat.geometry().asPoint()
            pt_hk = self._transform_point_to_hk(pt_wgs84)
            try:
                min_r = parse_numeric_value(feat[field_map["min_r"]], field_map["min_r"], tower)
                max_r = parse_numeric_value(feat[field_map["max_r"]], field_map["max_r"], tower)
            except ValueError as exc:
                self.log(str(exc), Qgis.Critical)
                raise
            # Prepared observer_height is already metres above the DSM cell.
            # 0 is valid. Do not read sheet_height / dem_ground / dsm_roof.
            raw_obs = feat[field_map["observer_h"]]
            if _is_null_value(raw_obs):
                obs_h = 0.0
            else:
                try:
                    obs_h = parse_numeric_value(raw_obs, "observer_height", tower)
                except ValueError as exc:
                    self.log(str(exc), Qgis.Critical)
                    raise

            if tower not in aggregates:
                aggregates[tower] = {
                    "points": [pt_hk],
                    "min_radius": min_r,
                    "max_radius": max_r,
                    "observer_height": obs_h,
                }
            else:
                aggregates[tower]["points"].append(pt_hk)
                aggregates[tower]["min_radius"] = min(
                    aggregates[tower]["min_radius"], min_r
                )
                aggregates[tower]["max_radius"] = max(
                    aggregates[tower]["max_radius"], max_r
                )
                if obs_h is not None:
                    existing_obs = aggregates[tower].get("observer_height")
                    aggregates[tower]["observer_height"] = (
                        max(existing_obs, obs_h) if existing_obs is not None else obs_h
                    )

        # dem_layer kept for call-site compatibility; height is never resampled here.
        _ = dem_layer

        for data in aggregates.values():
            if data.get("observer_height") is None:
                data["observer_height"] = 0.0

        if not aggregates:
            raise ValueError("No valid ping features found for unique site extraction.")

        layer_name = f"{LAYER_UNIQUE_SITES}{suffix}"

        layer = QgsVectorLayer(
            f"Point?crs={CRS_HK1980.authid()}", layer_name, "memory"
        )
        provider = layer.dataProvider()
        provider.addAttributes(
            [
                QgsField(tower_field, QVariant.String),
                QgsField("min_radius", QVariant.Double),
                QgsField("max_radius", QVariant.Double),
                QgsField("observer_height", QVariant.Double),
            ]
        )
        layer.updateFields()

        features = []
        for tower, data in sorted(aggregates.items()):
            centroid = self._centroid_xy(data["points"])
            feat = QgsFeature(layer.fields())
            feat.setGeometry(QgsGeometry.fromPointXY(centroid))
            feat.setAttributes(
                [
                    tower,
                    data["min_radius"],
                    data["max_radius"],
                    data.get("observer_height"),
                ]
            )
            features.append(feat)

        provider.addFeatures(features)
        layer.updateExtents()

        if not persist:
            if progress_callback:
                progress_callback(100)
            self.log(
                f"Unique sites preview: {len(features)} towers; no project layer written."
            )
            return layer

        output_path = self._unique_sites_output_path(suffix)
        saved_layer, output_path = self._save_vector_to_gpkg(layer, output_path, layer_name)
        if self.find_layer_by_name(layer_name) is None:
            self._add_vector_to_project(saved_layer)
        self.log(f"Saved unique sites to: {output_path}")

        if progress_callback:
            progress_callback(100)

        self.log(
            f"Unique sites: {len(features)} towers; "
            f"global min radius range computed per tower."
        )
        return saved_layer

    # ----------------------------------------------------------- Step 2
    def _master_manifest_path(self, output_dir):
        return os.path.join(output_dir, MASTER_MANIFEST_FILENAME)

    def _load_master_manifest(self, output_dir):
        path = self._master_manifest_path(output_dir)
        if not os.path.isfile(path):
            return {"dem_id": "", "towers": {}}
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict):
                return {"dem_id": "", "towers": {}}
            towers = data.get("towers") or {}
            if not isinstance(towers, dict):
                towers = {}
            return {"dem_id": str(data.get("dem_id") or ""), "towers": towers}
        except (OSError, json.JSONDecodeError) as exc:
            self.log(f"Could not read master manifest {path}: {exc}", Qgis.Warning)
            return {"dem_id": "", "towers": {}}

    def _write_master_manifest(self, output_dir, dem_id, tower_entries):
        payload = {
            "dem_id": dem_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "towers": tower_entries,
        }
        path = self._master_manifest_path(output_dir)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)

    def _site_tower_specs(self, sites_layer):
        """Return ordered list of tower requirement dicts from unique sites."""
        tower_field = _first_matching_field(sites_layer.fields(), FIELD_TOWER)
        if not tower_field:
            raise ValueError("Unique sites layer is missing a Cell_Site field.")

        specs = []
        for idx, feat in enumerate(sites_layer.getFeatures()):
            tower = _tower_key(feat[tower_field])
            if not tower:
                continue
            min_radius = float(feat["min_radius"])
            max_radius = float(feat["max_radius"])
            # Metres above the DSM cell; 0 is valid. Read only observer_height.
            observer_height = OBSERVER_HEIGHT
            if feat.fields().indexOf("observer_height") >= 0:
                val = feat["observer_height"]
                if val is not None:
                    try:
                        candidate = parse_numeric_value(val, "observer_height", tower)
                        if candidate >= 0:
                            observer_height = candidate
                    except ValueError as exc:
                        self.log(str(exc), Qgis.Critical)
                        raise
            if min_radius >= max_radius:
                min_radius = 0.0
            specs.append(
                {
                    "tower": tower,
                    "idx": idx,
                    "feat": feat,
                    "file_stem": _safe_file_stem(tower, f"site_{idx}"),
                    "min_radius": min_radius,
                    "max_radius": max_radius,
                    "observer_height": observer_height,
                }
            )
        return specs

    def _collect_master_candidates(self, suffix=""):
        """
        Gather reusable master metadata from the shared Master Viewshed cache,
        legacy scenario folders, and Master Viewshed layers already in the project.
        """
        del suffix  # masters are shared; suffix kept for call-site compatibility
        candidates = {}

        def _register(tower, entry, prefer=False):
            if not tower or not entry:
                return
            path = entry.get("path")
            if not path or not os.path.isfile(path):
                return
            existing = candidates.get(tower)
            if existing is None or prefer:
                candidates[tower] = dict(entry)
                return
            # Prefer the larger max_radius coverage when both are valid files.
            try:
                if float(entry.get("max_radius", -1)) > float(existing.get("max_radius", -1)):
                    candidates[tower] = dict(entry)
            except (TypeError, ValueError):
                pass

        try:
            project_dir = self._project_output_dir()
        except RuntimeError:
            project_dir = ""

        search_dirs = []
        try:
            shared_dir = self._master_viewshed_output_dir(create=False)
            if shared_dir and os.path.isdir(shared_dir):
                search_dirs.append(shared_dir)
        except RuntimeError:
            shared_dir = ""

        if project_dir and os.path.isdir(project_dir):
            for root, dirnames, _filenames in os.walk(project_dir):
                depth = root[len(project_dir):].count(os.sep)
                if depth > 2:
                    dirnames[:] = []
                    continue
                for dirname in list(dirnames):
                    if dirname.startswith(GROUP_MASTER_VIEWSHEDS) or dirname in LEGACY_MASTER_VIEWSHED_GROUPS:
                        search_dirs.append(os.path.join(root, dirname))

        seen_dirs = set()
        for output_dir in search_dirs:
            norm = os.path.normpath(output_dir)
            if norm in seen_dirs or not os.path.isdir(norm):
                continue
            seen_dirs.add(norm)
            manifest = self._load_master_manifest(norm)
            prefer = bool(shared_dir) and norm == os.path.normpath(shared_dir)
            for tower, meta in (manifest.get("towers") or {}).items():
                key = _tower_key(tower)
                path = meta.get("path") or os.path.join(
                    norm, f"{meta.get('file_stem') or _safe_file_stem(key)}_viewshed.tif"
                )
                _register(
                    key,
                    {
                        "path": os.path.normpath(path),
                        "min_radius": meta.get("min_radius", 0),
                        "max_radius": meta.get("max_radius", -1),
                        "observer_height": meta.get("observer_height"),
                        "dem_id": manifest.get("dem_id") or meta.get("dem_id") or "",
                        "file_stem": meta.get("file_stem") or _safe_file_stem(key),
                    },
                    prefer=prefer,
                )

        root = QgsProject.instance().layerTreeRoot()
        group_names = [GROUP_MASTER_VIEWSHEDS] + list(LEGACY_MASTER_VIEWSHED_GROUPS)
        for child in root.children():
            if not hasattr(child, "name"):
                continue
            name = child.name()
            if name.startswith(GROUP_MASTER_VIEWSHEDS) and name not in group_names:
                group_names.append(name)

        for group_name in group_names:
            group = root.findGroup(group_name)
            if group is None:
                continue
            for node in group.findLayers():
                layer = node.layer()
                if layer is None or layer.type() != QgsMapLayerType.RasterLayer:
                    continue
                name = layer.name()
                if not name.startswith(VIEWSHED_LAYER_PREFIX):
                    continue
                tower = _tower_key(name[len(VIEWSHED_LAYER_PREFIX):])
                path = _raster_file_path(layer)
                if not tower or not path or not os.path.isfile(path):
                    continue
                if tower in candidates:
                    continue
                _register(
                    tower,
                    {
                        "path": os.path.normpath(path),
                        "min_radius": 0,
                        "max_radius": float("inf"),
                        "observer_height": None,
                        "dem_id": "",
                        "file_stem": _safe_file_stem(tower),
                        "unverified": True,
                    },
                )

        return candidates

    def plan_master_viewshed_sync(self, sites_layer, dem_layer, suffix="", force_rebuild=False):
        """
        Compare unique-site requirements to reusable masters.

        Returns a plan dict: keep / rebuild / new lists and a summary string.
        """
        specs = self._site_tower_specs(sites_layer)
        dem_id = _dem_fingerprint(dem_layer)
        candidates = {} if force_rebuild else self._collect_master_candidates(suffix=suffix)

        keep = []
        rebuild = []
        new = []

        try:
            output_dir = self._master_viewshed_output_dir(create=False)
        except RuntimeError:
            output_dir = ""

        # Also accept TIFFs still sitting in older scenario-scoped master folders.
        legacy_dirs = []
        if output_dir:
            legacy_dirs.append(output_dir)
        try:
            project_dir = self._project_output_dir()
        except RuntimeError:
            project_dir = ""
        if project_dir and os.path.isdir(project_dir):
            for root, dirnames, _filenames in os.walk(project_dir):
                depth = root[len(project_dir):].count(os.sep)
                if depth > 2:
                    dirnames[:] = []
                    continue
                for dirname in list(dirnames):
                    if dirname.startswith(GROUP_MASTER_VIEWSHEDS) or dirname in LEGACY_MASTER_VIEWSHED_GROUPS:
                        path = os.path.join(root, dirname)
                        if path not in legacy_dirs:
                            legacy_dirs.append(path)

        for spec in specs:
            tower = spec["tower"]
            if spec["max_radius"] <= 0:
                continue
            candidate = candidates.get(tower)

            # Raster exists but has no usable manifest (pre-sync projects, or
            # a layer in the Master Viewshed group). Adopt current radii so
            # we keep instead of rebuilding everything on first run.
            if not force_rebuild:
                legacy_path = None
                for folder in legacy_dirs:
                    probe = os.path.normpath(
                        os.path.join(folder, f"{spec['file_stem']}_viewshed.tif")
                    )
                    if os.path.isfile(probe):
                        # Prefer the shared cache path when present.
                        legacy_path = probe
                        if output_dir and os.path.normpath(folder) == os.path.normpath(output_dir):
                            break
                if legacy_path and (
                    candidate is None or candidate.get("unverified")
                ):
                    stored_obs = None
                    if candidate is not None:
                        stored_obs = candidate.get("observer_height")
                    candidate = {
                        "path": legacy_path,
                        "min_radius": spec["min_radius"],
                        "max_radius": spec["max_radius"],
                        "observer_height": stored_obs,
                        "dem_id": dem_id,
                        "file_stem": spec["file_stem"],
                    }
                elif candidate and (
                    candidate.get("unverified")
                    or candidate.get("max_radius") in (None, -1)
                ):
                    candidate = {
                        "path": candidate["path"],
                        "min_radius": spec["min_radius"],
                        "max_radius": spec["max_radius"],
                        "observer_height": candidate.get("observer_height"),
                        "dem_id": dem_id or candidate.get("dem_id") or "",
                        "file_stem": spec["file_stem"],
                    }

            dem_ok = bool(candidate and dem_id and candidate.get("dem_id") == dem_id)
            can_keep = (
                not force_rebuild
                and dem_ok
                and _master_coverage_ok(
                    candidate,
                    spec["min_radius"],
                    spec["max_radius"],
                    spec["observer_height"],
                )
            ) if candidate else False

            item = dict(spec)
            if can_keep:
                item["path"] = candidate["path"]
                item["stored"] = candidate
                keep.append(item)
            elif candidate and os.path.isfile(candidate.get("path", "")):
                item["path"] = candidate["path"]
                item["stored"] = candidate
                item["reason"] = "coverage or DEM no longer adequate"
                rebuild.append(item)
            else:
                item["reason"] = "no existing master"
                new.append(item)

        summary = (
            f"{len(keep)} keep · {len(rebuild)} rebuild · {len(new)} new"
        )
        plan = {
            "keep": keep,
            "rebuild": rebuild,
            "new": new,
            "summary": summary,
            "dem_id": dem_id,
            "force_rebuild": force_rebuild,
        }
        self.last_master_sync_plan = plan
        return plan

    def _remove_raster_layers_named(self, layer_name):
        """Remove all project layers with the given name."""
        for layer in list(QgsProject.instance().mapLayersByName(layer_name)):
            QgsProject.instance().removeMapLayer(layer.id())

    def _generate_one_master_viewshed(
        self,
        spec,
        dem_layer,
        sites_crs,
        output_dir,
        group_name,
        dem_crs=None,
    ):
        """Create one master viewshed TIFF and add it to the project."""
        tower = spec["tower"]
        min_radius = spec["min_radius"]
        max_radius = spec["max_radius"]
        observer_height = spec["observer_height"]
        file_stem = spec["file_stem"]
        feat = spec["feat"]

        viewshed_path = os.path.normpath(
            os.path.join(output_dir, f"{file_stem}_viewshed.tif")
        )
        feedback = _RepaintFeedback()
        with _block_project_signals():
            self._remove_output_files(viewshed_path)
            self._remove_raster_layers_named(f"{VIEWSHED_LAYER_PREFIX}{tower}")

        self._log_tower_dem_diagnostics(feat, dem_layer, tower, sites_crs)

        obs_pt, obs_crs = self._observer_point_for_dem(
            feat.geometry(), sites_crs, dem_layer
        )
        vp_input = None
        last_error = None
        radius_attempts = [min_radius]
        if min_radius > 0:
            radius_attempts.append(0.0)

        for attempt_min_r in radius_attempts:
            if attempt_min_r != min_radius:
                self.log(
                    f"Retrying '{tower}' with RADIUS_IN=0 "
                    f"(original inner radius {min_radius} m failed).",
                    Qgis.Warning,
                )

            attempt_layer = QgsVectorLayer(
                f"Point?crs={obs_crs}", f"vp_{file_stem}_{attempt_min_r}", "memory"
            )
            attempt_provider = attempt_layer.dataProvider()
            attempt_provider.addAttributes([QgsField("radius_in", QVariant.Double)])
            attempt_layer.updateFields()
            attempt_feat = QgsFeature(attempt_layer.fields())
            attempt_feat.setGeometry(QgsGeometry.fromPointXY(obs_pt))
            attempt_feat.setAttributes([attempt_min_r])
            attempt_provider.addFeatures([attempt_feat])
            attempt_layer.updateExtents()

            try:
                # OBS_HEIGHT = metres above DEM/DSM cell (AGL). Do not pass AMSL.
                create_params = {
                    "OBSERVER_POINTS": attempt_layer,
                    "DEM": dem_layer,
                    "RADIUS": max_radius,
                    "OBS_HEIGHT": observer_height,
                    "TARGET_HEIGHT": TARGET_HEIGHT,
                    "OUTPUT": "memory:",
                }
                if attempt_min_r > 0:
                    create_params["RADIUS_IN_FIELD"] = "radius_in"

                vp_result = processing.run(
                    "visibility:createviewpoints",
                    create_params,
                    feedback=feedback,
                )

                candidate = self._load_processing_layer(
                    vp_result.get("OUTPUT"), f"viewpoints_{file_stem}"
                )
                if candidate.featureCount() == 0:
                    raise RuntimeError(
                        "No viewpoints in the chosen area (outside DEM or nodata)."
                    )
                vp_input = candidate
                break
            except Exception as exc:
                last_error = exc

        if vp_input is None:
            raise last_error or RuntimeError(
                "Could not create viewpoints for this tower."
            )

        processing.run(
            "visibility:viewshed",
            {
                "DEM": dem_layer,
                "OBSERVER_POINTS": vp_input,
                "OUTPUT": viewshed_path,
                "ANALYSIS_TYPE": 0,
                "OPERATOR": 0,
                "USE_CURVATURE": False,
                "REFRACTION": 0.13,
            },
            feedback=feedback,
        )

        if not os.path.isfile(viewshed_path):
            raise RuntimeError("viewshed output file was not created")

        try:
            _compress_viewshed_file_in_place(viewshed_path)
        except Exception as exc:
            self.log(
                f"Could not compress master viewshed for '{tower}': {exc}",
                Qgis.Warning,
            )

        with _block_project_signals():
            self._add_raster_to_project(
                viewshed_path,
                f"{VIEWSHED_LAYER_PREFIX}{tower}",
                group_name,
                crs=dem_crs,
            )
        self.log(
            f"Master viewshed for {tower}: RADIUS_IN={min_radius}, RADIUS_OBS={max_radius}"
        )
        return viewshed_path

    def begin_master_viewshed_sync(
        self,
        sites_layer,
        dem_layer,
        suffix="",
        force_rebuild=False,
        plan=None,
    ):
        """
        Prepare master viewshed sync: validate inputs and register kept towers.

        Returns a state dict for build_next_master_viewshed().
        """
        self.skipped_master_viewsheds = []
        output_dir = self._master_viewshed_output_dir()
        self.master_viewshed_output_dir = output_dir
        group_name = self._master_viewshed_group_name()
        dem_id = _dem_fingerprint(dem_layer)

        if plan is None:
            plan = self.plan_master_viewshed_sync(
                sites_layer, dem_layer, suffix=suffix, force_rebuild=force_rebuild
            )
        self.last_master_sync_plan = plan
        self.log(f"Master viewshed sync: {plan['summary']} → {output_dir}")

        _require_processing_algorithm("visibility:createviewpoints")
        _require_processing_algorithm("visibility:viewshed")
        if dem_layer.crs().mapUnits() != 0:
            raise ValueError(
                "DEM must use a projected CRS in metres (e.g. EPSG:2326). "
                f"Current DEM CRS: {dem_layer.crs().authid()}"
            )

        sites_crs = sites_layer.crs()
        dem_crs = dem_layer.crs()
        paths = {}
        manifest_towers = {}

        with _block_project_signals():
            for item in plan["keep"]:
                tower = item["tower"]
                path = os.path.normpath(item["path"])
                paths[tower] = path
                layer_name = f"{VIEWSHED_LAYER_PREFIX}{tower}"
                self._remove_raster_layers_named(layer_name)
                self._add_raster_to_project(path, layer_name, group_name, crs=dem_crs)
                stored = item.get("stored") or {}
                manifest_towers[tower] = {
                    "path": path,
                    "file_stem": item["file_stem"],
                    "min_radius": float(stored.get("min_radius", item["min_radius"])),
                    "max_radius": float(stored.get("max_radius", item["max_radius"])),
                    "observer_height": float(
                        stored.get("observer_height", item["observer_height"])
                    ),
                    "dem_id": stored.get("dem_id") or dem_id,
                }
                self.log(
                    f"Keeping master viewshed for {tower} "
                    f"(stored max={manifest_towers[tower]['max_radius']}, "
                    f"needed max={item['max_radius']})"
                )

        to_build = list(plan["rebuild"]) + list(plan["new"])
        return {
            "sites_layer": sites_layer,
            "dem_layer": dem_layer,
            "sites_crs": sites_crs,
            "dem_crs": dem_crs,
            "output_dir": output_dir,
            "group_name": group_name,
            "dem_id": dem_id,
            "paths": paths,
            "manifest_towers": manifest_towers,
            "to_build": to_build,
            "index": 0,
            "total": len(to_build) or 1,
        }

    def _cancel_master_viewshed_sync(self, state):
        idx = state["index"]
        total = state["total"]
        self.master_viewshed_paths = dict(state["paths"])
        manifest_towers = state["manifest_towers"]
        if manifest_towers:
            self._write_master_manifest(
                state["output_dir"], state["dem_id"], manifest_towers
            )
        self.log(
            f"Master viewshed generation cancelled after {len(manifest_towers)} "
            f"tower(s); {total - idx} remaining.",
            Qgis.Warning,
        )
        return False

    def _finalize_master_viewshed_sync(self, state):
        paths = state["paths"]
        manifest_towers = state["manifest_towers"]
        output_dir = state["output_dir"]
        dem_id = state["dem_id"]
        group_name = state["group_name"]

        self.master_viewshed_paths = dict(paths)
        existing_manifest = self._load_master_manifest(output_dir)
        for tower, meta in (existing_manifest.get("towers") or {}).items():
            key = _tower_key(tower)
            if key in manifest_towers:
                continue
            path = meta.get("path") or os.path.join(
                output_dir, f"{meta.get('file_stem') or _safe_file_stem(key)}_viewshed.tif"
            )
            if os.path.isfile(path):
                manifest_towers[key] = {
                    "path": os.path.normpath(path),
                    "file_stem": meta.get("file_stem") or _safe_file_stem(key),
                    "min_radius": meta.get("min_radius", 0),
                    "max_radius": meta.get("max_radius", -1),
                    "observer_height": meta.get("observer_height", OBSERVER_HEIGHT),
                    "dem_id": meta.get("dem_id") or existing_manifest.get("dem_id") or dem_id,
                }

        self._write_master_manifest(output_dir, dem_id, manifest_towers)

        if not self.master_viewshed_paths:
            details = "; ".join(
                f"{name} ({reason})" for name, reason in self.skipped_master_viewsheds[:5]
            )
            if len(self.skipped_master_viewsheds) > 5:
                details += f"; …and {len(self.skipped_master_viewsheds) - 5} more"
            raise RuntimeError(
                "No master viewsheds were available. "
                f"All {len(self.skipped_master_viewsheds)} tower(s) were skipped. {details}"
            )

        if self.skipped_master_viewsheds:
            self.log(
                f"Master sync finished with {len(self.master_viewshed_paths)} viewshed(s); "
                f"skipped {len(self.skipped_master_viewsheds)} tower(s).",
                Qgis.Warning,
            )

        self._apply_default_multicolour_symbology([group_name])
        self._hide_viewshed_group(group_name)
        return True

    def build_next_master_viewshed(self, state, cancel_fn=None):
        """
        Build one queued master viewshed.

        Returns (status, progress_percent) where status is continue, done,
        cancelled, or failed.
        """
        to_build = state["to_build"]
        idx = state["index"]
        total = state["total"]

        if idx >= len(to_build):
            try:
                self._finalize_master_viewshed_sync(state)
            except RuntimeError:
                return "failed", 100
            return "done", 100

        if cancel_fn and cancel_fn():
            self._cancel_master_viewshed_sync(state)
            return "cancelled", int(100 * idx / total)

        progress = int(100 * idx / total)
        item = to_build[idx]
        state["index"] = idx + 1

        tower = item["tower"]
        if item["max_radius"] <= 0:
            self.skipped_master_viewsheds.append(
                (tower, f"invalid max_radius {item['max_radius']}")
            )
            self.log(
                f"Skipping tower '{tower}': invalid max_radius {item['max_radius']}.",
                Qgis.Warning,
            )
        else:
            try:
                viewshed_path = self._generate_one_master_viewshed(
                    item,
                    state["dem_layer"],
                    state["sites_crs"],
                    state["output_dir"],
                    state["group_name"],
                    dem_crs=state["dem_crs"],
                )
            except Exception as exc:
                self.skipped_master_viewsheds.append((tower, str(exc)))
                self.log(
                    f"Skipping tower '{tower}' "
                    f"(RADIUS_IN={item['min_radius']}, RADIUS_OBS={item['max_radius']}): {exc}",
                    Qgis.Warning,
                )
            else:
                state["paths"][tower] = viewshed_path
                state["manifest_towers"][tower] = {
                    "path": viewshed_path,
                    "file_stem": item["file_stem"],
                    "min_radius": item["min_radius"],
                    "max_radius": item["max_radius"],
                    "observer_height": item["observer_height"],
                    "dem_id": state["dem_id"],
                }

        if state["index"] >= len(to_build):
            try:
                self._finalize_master_viewshed_sync(state)
            except RuntimeError:
                return "failed", 100
            return "done", 100
        return "continue", progress

    def sync_master_viewsheds(
        self,
        sites_layer,
        dem_layer,
        progress_callback=None,
        cancel_fn=None,
        suffix="",
        force_rebuild=False,
        plan=None,
    ):
        """
        Keep reusable masters, rebuild invalidated ones, and generate new sites.

        Writes a manifest next to the shared project Master Viewshed folder.
        """
        state = self.begin_master_viewshed_sync(
            sites_layer,
            dem_layer,
            suffix=suffix,
            force_rebuild=force_rebuild,
            plan=plan,
        )
        if not state["to_build"]:
            try:
                self._finalize_master_viewshed_sync(state)
            except RuntimeError:
                return False
            if progress_callback:
                progress_callback(100)
            return True

        status = "continue"
        while status == "continue":
            status, progress = self.build_next_master_viewshed(state, cancel_fn=cancel_fn)
            if progress_callback:
                progress_callback(progress)
        return status == "done"

    def generate_master_viewsheds(
        self,
        sites_layer,
        dem_layer,
        progress_callback=None,
        cancel_fn=None,
        suffix="",
        force_rebuild=False,
    ):
        """
        Sync or generate 360° master viewsheds per tower.

        By default reuses existing rasters whose coverage is still adequate.
        Pass force_rebuild=True to regenerate every tower.
        """
        return self.sync_master_viewsheds(
            sites_layer,
            dem_layer,
            progress_callback=progress_callback,
            cancel_fn=cancel_fn,
            suffix=suffix,
            force_rebuild=force_rebuild,
        )

    def ensure_master_viewsheds(
        self,
        sites_layer,
        dem_layer,
        suffix="",
        auto_update=False,
        progress_callback=None,
        cancel_fn=None,
    ):
        """
        Ensure every unique site has an adequate master viewshed.

        If auto_update is False and work is needed, raises RuntimeError.
        """
        plan = self.plan_master_viewshed_sync(
            sites_layer, dem_layer, suffix=suffix, force_rebuild=False
        )
        needed = len(plan["rebuild"]) + len(plan["new"])
        if needed == 0:
            # Register kept paths for later clip/multiply.
            self.master_viewshed_paths = {
                item["tower"]: os.path.normpath(item["path"]) for item in plan["keep"]
            }
            try:
                self.master_viewshed_output_dir = self._master_viewshed_output_dir()
            except RuntimeError:
                pass
            self.log(f"Master viewsheds already adequate ({plan['summary']}).")
            return plan

        if not auto_update:
            raise RuntimeError(
                f"Master viewsheds need updating ({plan['summary']}). "
                "Run Step 2 — Generate / Update Master Viewsheds, "
                "or enable 'Auto-update masters if needed'."
            )

        self.sync_master_viewsheds(
            sites_layer,
            dem_layer,
            progress_callback=progress_callback,
            cancel_fn=cancel_fn,
            suffix=suffix,
            force_rebuild=False,
            plan=plan,
        )
        return plan

    def _apply_rolling_window_to_arcs(self, arcs, rolling_window, ping_layer=None):
        """
        Group arcs by sequential timestamps, applying a rolling window
        (e.g., window size 3 bins, step 1 bin) and combining arcs of the same tower.

        Window size is measured in clock time using the Step 1 time-bin size.
        A 3-bin / 1-minute setup spans three calendar minutes from each window
        start, even when some minutes have no pings.
        """
        if not rolling_window or rolling_window.get("window_size", 1) <= 1:
            return arcs

        from .csv_prep_engine import _format_timestamp_for_legend

        window_size = int(rolling_window["window_size"])
        # Step Size control removed: rolling window always steps 1 bin, equal to Time Bin Size, so quick/full windows align.
        step_size = 1
        bin_minutes = int(rolling_window.get("bin_minutes") or 0)
        if bin_minutes <= 0:
            bin_minutes = _time_bin_minutes_from_layer(ping_layer)

        unique_times = sorted(
            {str(arc.get("timestamp") or "").strip() or "Unknown" for arc in arcs},
            key=_timestamp_sort_key,
        )
        parsed_times = []
        for ts in unique_times:
            dt = _timestamp_to_datetime(ts)
            if dt is not None:
                parsed_times.append((ts, dt))

        if not parsed_times:
            return arcs

        window_duration = timedelta(minutes=bin_minutes * max(window_size - 1, 0))
        step_duration = timedelta(minutes=bin_minutes * step_size)

        arcs_by_time = defaultdict(list)
        for arc in arcs:
            ts = str(arc.get("timestamp") or "").strip() or "Unknown"
            arcs_by_time[ts].append(arc)

        rolled_arcs = []
        i = 0
        while i < len(parsed_times):
            start_t, start_dt = parsed_times[i]
            end_dt = start_dt + window_duration
            range_label = _format_timestamp_range_label(
                _timestamp_subgroup_key(start_t),
                _timestamp_subgroup_key(_format_timestamp_for_legend(end_dt)),
            )

            window_arcs_by_tower = defaultdict(list)
            for ts, dt in parsed_times:
                if start_dt <= dt <= end_dt:
                    for arc in arcs_by_time[ts]:
                        window_arcs_by_tower[arc["tower"]].append(arc)

            for tower, tower_arcs in window_arcs_by_tower.items():
                if len(tower_arcs) == 1:
                    new_arc = dict(tower_arcs[0])
                    new_arc["timestamp"] = range_label
                    rolled_arcs.append(new_arc)
                else:
                    unique_geometries = {}
                    for arc in tower_arcs:
                        geom = arc["geometry"]
                        wkt = geom.asWkt()
                        if wkt not in unique_geometries:
                            unique_geometries[wkt] = geom

                    combined_geom = QgsGeometry.unaryUnion(list(unique_geometries.values()))
                    combined_geom = _repair_geometry(combined_geom)

                    new_arc = dict(tower_arcs[0])
                    new_arc["geometry"] = combined_geom
                    new_arc["timestamp"] = range_label
                    rolled_arcs.append(new_arc)

            target = start_dt + step_duration
            i += 1
            while i < len(parsed_times) and parsed_times[i][1] < target:
                i += 1

        self.log(
            f"Rolling window ({window_size} bin(s) x {bin_minutes} min, "
            f"step 1 bin) generated {len(rolled_arcs)} "
            f"dissolved arc(s) from {len(arcs)} base arc(s)."
        )
        return rolled_arcs

    # ----------------------------------------------------------- Step 3
    def run_cascade_polygons(self, ping_layer, sites_layer, rolling_window=None, progress_callback=None, suffix=""):
        """
        Translate CSV arcs to curved polygons and apply 3-tier cascade logic:

        Rule 1 — Only when no arc polygons overlap in the timestamp: keep every arc.
        Rule 2 — When at least one overlap exists: keep pairwise overlap pockets only.
        Rule 3 — When multiple overlap pockets intersect: add mutual-core pockets;
                 lone non-overlapping arc areas are discarded so overlap data is kept.
        """
        self.assert_unique_scenario_outputs(suffix=suffix)
        field_map = self._resolve_field_map(ping_layer)
        site_lookup = self._site_lookup(sites_layer)
        ping_count = ping_layer.featureCount()
        self.log(f"Step 3 input: {ping_count} ping feature(s) in '{ping_layer.name()}'.")

        arcs = []
        unknown_towers = set()
        total = ping_layer.featureCount() or 1
        for i, feat in enumerate(ping_layer.getFeatures()):
            if progress_callback and i % 25 == 0:
                progress_callback(int(30 * i / total))
            tower = _tower_key(feat[field_map["tower"]])
            if tower not in site_lookup:
                unknown_towers.add(str(feat[field_map["tower"]] or tower))
                continue
            arc = self._build_arc_from_ping(feat, field_map, site_lookup)
            if arc["geometry"] and not arc["geometry"].isEmpty():
                arc["geometry"] = _repair_geometry(arc["geometry"])
                if not arc["geometry"].isEmpty():
                    arcs.append(arc)

        if unknown_towers:
            sample = ", ".join(sorted(unknown_towers)[:8])
            extra = "" if len(unknown_towers) <= 8 else f" (+{len(unknown_towers) - 8} more)"
            raise ValueError(
                f"{len(unknown_towers)} ping(s) reference tower(s) not in Unique Cell Sites "
                f"({sample}{extra}). Re-run Prepare Cell Site Data (Step 1) after updating the CSV."
            )

        if not arcs:
            raise ValueError("No arc geometries could be built from ping layer.")

        arcs = self._apply_rolling_window_to_arcs(arcs, rolling_window, ping_layer=ping_layer)

        arc_timestamps = sorted(
            {str(arc.get("timestamp") or "").strip() or "Unknown" for arc in arcs},
            key=_timestamp_sort_key,
        )
        self.log(
            f"Built {len(arcs)} arc(s); timestamp range "
            f"{arc_timestamps[0]} -> {arc_timestamps[-1]} ({len(arc_timestamps)} groups)."
        )

        if progress_callback:
            progress_callback(35)

        by_timestamp = defaultdict(list)
        for arc in arcs:
            ts = str(arc.get("timestamp") or "").strip() or "Unknown"
            by_timestamp[ts].append(arc)

        ts_groups = sorted(by_timestamp.items(), key=lambda item: _timestamp_sort_key(item[0]))
        self.log(
            f"Cascade analysis: {len(arcs)} arc(s) across {len(ts_groups)} timestamp group(s)."
        )

        pockets = []
        failed_groups = []
        for gi, (ts_label, ts_arcs) in enumerate(ts_groups):
            if progress_callback:
                progress_callback(40 + int(30 * (gi + 1) / max(len(ts_groups), 1)))
            try:
                group_pockets = self._apply_cascade_logic(ts_arcs)
                if not group_pockets:
                    self.log(
                        f"  {ts_label}: cascade returned 0 pockets for "
                        f"{len(ts_arcs)} arc(s); using fallback.",
                        Qgis.Warning,
                    )
                    group_pockets = _fallback_isolated_pockets(ts_arcs)
            except Exception as exc:
                failed_groups.append(ts_label)
                self.log(
                    f"  {ts_label}: cascade failed ({exc}); using fallback for "
                    f"{len(ts_arcs)} arc(s).",
                    Qgis.Critical,
                )
                self.log(traceback.format_exc(), Qgis.Warning)
                group_pockets = _fallback_isolated_pockets(ts_arcs)

            pockets.extend(group_pockets)
            self.log(
                f"  {ts_label}: {len(ts_arcs)} arc(s) -> {len(group_pockets)} pocket(s)."
            )

        if failed_groups:
            self.log(
                f"Cascade used fallback for {len(failed_groups)} timestamp group(s): "
                f"{', '.join(failed_groups[:5])}"
                + (f" (+{len(failed_groups) - 5} more)" if len(failed_groups) > 5 else ""),
                Qgis.Warning,
            )

        pocket_timestamps = sorted(
            {str(p.get("timestamp") or "").strip() or "Unknown" for p in pockets},
            key=_timestamp_sort_key,
        )
        if pocket_timestamps:
            self.log(
                f"Cascade output timestamps: {pocket_timestamps[0]} -> "
                f"{pocket_timestamps[-1]} ({len(pocket_timestamps)} distinct value(s))."
            )

        if progress_callback:
            progress_callback(70)

        ta_layer_name = f"{LAYER_TA_POLYGONS}{suffix}"
        cascade_layer_name = f"{LAYER_CASCADE}{suffix}"

        original_layer = self._build_original_ta_polygons_layer(arcs, ta_layer_name)
        original_path = self._ta_polygons_output_path(suffix)
        ta_existed = os.path.isfile(original_path)
        saved_original, original_path = self._save_vector_to_gpkg(
            original_layer, original_path, ta_layer_name
        )
        if not ta_existed:
            self._add_layer_at_project_root(saved_original, visible=False)
        self.log(f"Saved original TA polygons to: {original_path}")

        output_path = self._cascade_polygons_output_path(suffix)
        cascade_existed = os.path.isfile(output_path)
        write_path = output_path
        if cascade_existed:
            import uuid

            write_path = os.path.join(
                os.path.dirname(output_path) or ".",
                "csa_tmp_cascade_{0}_{1}.gpkg".format(os.getpid(), uuid.uuid4().hex),
            )
        written, skipped, write_path = _write_cascade_pockets_to_gpkg(
            pockets, write_path, cascade_layer_name
        )
        if skipped:
            self.log(
                f"Skipped {skipped} cascade pocket(s) that could not be converted "
                "to exportable polygons.",
                Qgis.Warning,
            )

        if cascade_existed:
            saved_layer, output_path = self._replace_gpkg_from_temp(
                write_path, output_path, cascade_layer_name, layer_visible=False
            )
        else:
            saved_layer = QgsVectorLayer(output_path, cascade_layer_name, "ogr")
            if not saved_layer.isValid():
                raise RuntimeError(f"Failed to load saved cascade layer: {output_path}")
            self._add_layer_at_project_root(saved_layer, visible=False)

        loaded_count = saved_layer.featureCount()
        if loaded_count != written:
            raise RuntimeError(
                f"Cascade GeoPackage mismatch: wrote {written} feature(s) but "
                f"loaded {loaded_count} from {output_path}."
            )

        self.log(f"Saved cascade polygons to: {output_path}")

        for name in (LAYER_TA_POLYGONS, LAYER_CASCADE, LEGACY_LAYER_CASCADE, "Cascade_Polygons"):
            if name in (ta_layer_name, cascade_layer_name):
                continue
            existing = self.find_layer_by_name(name)
            if existing:
                QgsProject.instance().removeMapLayer(existing.id())

        if progress_callback:
            progress_callback(100)

        self.log(
            f"Cascade polygons: {loaded_count} pocket(s) exported; "
            f"{len(arcs)} original arc polygon(s)."
        )
        return saved_layer

    def _build_original_ta_polygons_layer(self, arcs, layer_name):
        """One feature per ping arc before cascade intersection."""
        layer = QgsVectorLayer(
            f"Polygon?crs={CRS_HK1980.authid()}", layer_name, "memory"
        )
        provider = layer.dataProvider()
        provider.addAttributes(
            [
                QgsField("Cell_Site", QVariant.String),
                QgsField("Timestamp", QVariant.String),
                QgsField("min_radius", QVariant.Double),
                QgsField("max_radius", QVariant.Double),
                QgsField("start_azimuth", QVariant.Double),
                QgsField("end_azimuth", QVariant.Double),
            ]
        )
        layer.updateFields()

        features = []
        for arc in arcs:
            feat = QgsFeature(layer.fields())
            feat.setGeometry(arc["geometry"])
            feat.setAttributes(
                [
                    arc["tower"],
                    arc.get("timestamp", ""),
                    arc["min_r"],
                    arc["max_r"],
                    arc["start_az"],
                    arc["end_az"],
                ]
            )
            features.append(feat)

        provider.addFeatures(features)
        layer.updateExtents()
        return layer

    def _apply_cascade_logic(self, arcs):
        """
        Build pocket list from arc sectors using 3-tier cascade rules.

        Rule 1 applies only when no overlaps exist in the timestamp (keep all arcs).
        When any overlap exists, only Rule 2/3 overlap pockets are kept; lone arcs
        and non-overlapping arc remnants are discarded.
        """
        n = len(arcs)
        for arc in arcs:
            arc["geometry"] = _repair_geometry(arc["geometry"])

        def _intersection_geom(indices):
            geom = QgsGeometry(arcs[indices[0]]["geometry"])
            for idx in indices[1:]:
                geom = _repair_geometry(geom.intersection(arcs[idx]["geometry"]))
                if geom.isEmpty():
                    break
            return geom

        # --- Rule 2: primary pairwise intersections ---
        primary_pockets = []
        for i in range(n):
            for j in range(i + 1, n):
                inter = _repair_geometry(
                    arcs[i]["geometry"].intersection(arcs[j]["geometry"])
                )
                if inter.isEmpty():
                    continue
                towers = sorted({arcs[i]["tower"], arcs[j]["tower"]})
                primary_pockets.append(
                    {
                        "geometry": inter,
                        "towers": towers,
                        "rule": "Rule 2 - Primary Overlap",
                        "timestamp": self._merge_timestamps(arcs[i], arcs[j]),
                        "arc_indices": [i, j],
                    }
                )

        # --- Rule 3: overlapping primaries collapse to mutual core ---
        absorbed_primary = set()
        secondary_pockets = []

        for i in range(len(primary_pockets)):
            if i in absorbed_primary:
                continue
            cluster = {i}
            changed = True
            while changed:
                changed = False
                for j in range(len(primary_pockets)):
                    if j in cluster or j in absorbed_primary:
                        continue
                    for k in cluster:
                        if primary_pockets[j]["geometry"].intersects(
                            primary_pockets[k]["geometry"]
                        ):
                            cluster.add(j)
                            changed = True
                            break

            if len(cluster) < 2:
                continue

            # Collect all unique towers and arc indices in this primary cluster
            all_towers = set()
            arc_indices = set()
            timestamps = []
            for k in cluster:
                all_towers.update(primary_pockets[k]["towers"])
                arc_indices.update(primary_pockets[k]["arc_indices"])
                if primary_pockets[k]["timestamp"]:
                    timestamps.append(primary_pockets[k]["timestamp"])

            core = _intersection_geom(sorted(arc_indices))
            if core.isEmpty():
                continue

            secondary_pockets.append(
                {
                    "geometry": core,
                    "towers": sorted(all_towers),
                    "rule": "Rule 3 - Secondary Overlap",
                    "timestamp": "|".join(sorted(set(timestamps))),
                }
            )
            absorbed_primary.update(cluster)

        surviving_primaries = [
            p for idx, p in enumerate(primary_pockets) if idx not in absorbed_primary
        ]

        if not primary_pockets:
            # Rule 1 — no overlaps in this timestamp: keep every full arc.
            isolated_pockets = []
            for arc in arcs:
                geom = _repair_geometry(arc["geometry"])
                if geom.isEmpty():
                    continue
                isolated_pockets.append(
                    {
                        "geometry": geom,
                        "towers": [arc["tower"]],
                        "rule": "Rule 1 - No Overlap",
                        "timestamp": arc.get("timestamp", ""),
                    }
                )
            return isolated_pockets

        # Rule 2 + Rule 3 — overlaps exist: keep overlap pockets only, discard lone arcs.
        return surviving_primaries + secondary_pockets

    @staticmethod
    def _merge_timestamps(arc_a, arc_b):
        ts = sorted({arc_a.get("timestamp", ""), arc_b.get("timestamp", "")} - {""})
        return "|".join(ts)

    def _vector_mask_from_feature(self, feat, pocket_id):
        """In-memory clip mask — avoids Windows file-lock issues with GeoPackage."""
        mask = QgsVectorLayer(
            f"Polygon?crs={CRS_HK1980.authid()}", f"mask_{pocket_id}", "memory"
        )
        mask.dataProvider().addFeatures([QgsFeature(feat)])
        mask.updateExtents()
        if mask.featureCount() == 0:
            raise RuntimeError(f"Clip mask for pocket {pocket_id} has no geometry.")
        return mask

    def _run_processing(self, algorithm, params):
        """Run a processing algorithm and surface useful errors."""
        try:
            return processing.run(algorithm, params)
        except Exception as exc:
            raise RuntimeError(str(exc)) from exc

    def _clip_raster_to_extent(self, input_path, projwin, output_path):
        self._run_processing(
            "gdal:cliprasterbyextent",
            {
                "INPUT": input_path,
                "PROJWIN": projwin,
                "NODATA": -9999,
                "OUTPUT": output_path,
            },
        )
        if not os.path.isfile(output_path):
            raise RuntimeError(f"Extent clip failed: {input_path}")

    def _normalize_to_binary(self, input_path, output_path):
        """Convert any viewshed raster to compressed Byte 0/1 GeoTIFF."""
        arr, meta = _read_raster_band(input_path)
        binary = _array_to_binary(arr, meta["nodata"])
        output_path = _write_binary_viewshed_raster(output_path, binary, meta)
        if not os.path.isfile(output_path):
            raise RuntimeError(f"Binary normalization failed: {input_path}")

    def _combine_viewsheds(self, raster_paths, pocket_id, projwin, work_dir, output_path):
        """Intersect viewsheds within a pocket extent as Float32 0/1."""
        binary_layers = []
        meta = None
        for i, path in enumerate(raster_paths):
            clipped = os.path.join(work_dir, f"p{pocket_id}_src{i}.tif")
            self._clip_raster_to_extent(path, projwin, clipped)
            arr, clip_meta = _read_raster_band(clipped)
            binary = _array_to_binary(arr, clip_meta["nodata"])
            binary_layers.append(binary)
            if meta is None:
                meta = clip_meta

        if meta is None:
            raise RuntimeError("No viewshed rasters were clipped for combination.")

        combined = binary_layers[0].copy()
        for layer_arr in binary_layers[1:]:
            if layer_arr.shape != combined.shape:
                raise RuntimeError(
                    f"Pocket {pocket_id}: clipped viewshed dimensions do not match."
                )
            combined = combined * layer_arr

        output_path = _write_binary_viewshed_raster(output_path, combined, meta)

    def _clip_viewshed_to_binary_array(self, input_path, mask_layer):
        """Clip a viewshed raster to a polygon mask; return UInt8 array and georef meta."""
        clipped_temp = f"{input_path}.clip.tif"
        self._run_processing(
            "gdal:cliprasterbymasklayer",
            {
                "INPUT": input_path,
                "MASK": mask_layer,
                "SOURCE_CRS": CRS_HK1980,
                "TARGET_CRS": CRS_HK1980,
                "NODATA": -9999,
                "ALPHA_BAND": False,
                "CROP_TO_CUTLINE": True,
                "KEEP_RESOLUTION": True,
                "OPTIONS": "",
                "DATA_TYPE": 5,  # Float32 intermediate for GDAL clip
                "OUTPUT": clipped_temp,
            },
        )

        if not os.path.isfile(clipped_temp):
            raise RuntimeError(f"Clip did not create output: {clipped_temp}")

        arr, meta = _read_raster_band(clipped_temp)
        binary = _array_to_binary(arr, meta["nodata"])
        try:
            os.remove(clipped_temp)
        except OSError:
            pass
        return binary, meta

    def _clip_viewshed_to_mask(self, input_path, mask_layer, output_path):
        clipped_temp = f"{output_path}.clip.tif"
        self._run_processing(
            "gdal:cliprasterbymasklayer",
            {
                "INPUT": input_path,
                "MASK": mask_layer,
                "SOURCE_CRS": CRS_HK1980,
                "TARGET_CRS": CRS_HK1980,
                "NODATA": -9999,
                "ALPHA_BAND": False,
                "CROP_TO_CUTLINE": True,
                "KEEP_RESOLUTION": True,
                "OPTIONS": "",
                "DATA_TYPE": 5,  # Float32
                "OUTPUT": clipped_temp,
            },
        )

        if not os.path.isfile(clipped_temp):
            raise RuntimeError(f"Clip did not create output: {clipped_temp}")

        self._normalize_to_binary(clipped_temp, output_path)
        if os.path.isfile(clipped_temp):
            try:
                os.remove(clipped_temp)
            except OSError:
                pass

        clipped = QgsRasterLayer(output_path, os.path.basename(output_path), "gdal")
        if not clipped.isValid():
            raise RuntimeError(f"Clipped raster is invalid: {output_path}")

    # ----------------------------------------------------------- Step 4
    def multiply_and_crop_rasters(
        self,
        ta_polygons_layer,
        cascade_layer,
        dem_layer,
        progress_callback=None,
        cancel_fn=None,
        suffix="",
    ):
        """
        Run viewshed analysis twice:

        1. Clip/combine master viewsheds to each original TA polygon →
           group ``Viewshed with TA`` (timestamp subgroups).
        2. Clip/combine master viewsheds to each overlapped cascade pocket →
           group ``Combined Viewshed`` (timestamp subgroups).
        """
        self.dem_layer = dem_layer
        self.cutline_repair_count = 0
        self.cutline_empty_after_repair_count = 0
        self.assert_unique_scenario_outputs(suffix=suffix)

        self.resolve_master_viewshed_paths(suffix=suffix)
        if not self.master_viewshed_paths:
            raise RuntimeError(
                f"No master viewshed rasters found. Run Step 2 or load rasters "
                f"from '{GROUP_MASTER_VIEWSHEDS}'."
            )

        self.viewshed_with_ta_output_dir = self._viewshed_with_ta_output_dir(suffix)
        self.combined_viewshed_output_dir = self._combined_viewshed_output_dir(suffix)
        self.timestamped_viewshed_output_dir = self.combined_viewshed_output_dir

        ta_group_name = f"{GROUP_VIEWSHED_WITH_TA}{suffix}"
        combined_group_name = f"{GROUP_COMBINED_VIEWSHED}{suffix}"

        self.log(
            f"Viewshed analysis: writing TA outputs to {self.viewshed_with_ta_output_dir} "
            f"and combined outputs to {self.combined_viewshed_output_dir}"
        )

        def _scaled_progress(offset, scale):
            def _emit(value):
                if progress_callback:
                    progress_callback(offset + int(value * scale / 100))

            return _emit

        ta_records = self._compute_viewshed_pass_records(
            ta_polygons_layer,
            ta_group_name,
            self.viewshed_with_ta_output_dir,
            mode="ta",
            work_subdir="_work_ta",
            progress_callback=_scaled_progress(0, 50),
            cancel_fn=cancel_fn,
        )
        if cancel_fn and cancel_fn():
            return False

        combined_records = self._compute_viewshed_pass_records(
            cascade_layer,
            combined_group_name,
            self.combined_viewshed_output_dir,
            mode="cascade",
            work_subdir="_work_combined",
            progress_callback=_scaled_progress(50, 50),
            cancel_fn=cancel_fn,
        )
        if cancel_fn and cancel_fn():
            return False

        for group_name in (
            ta_group_name,
            combined_group_name,
            GROUP_TIMESTAMPED_VIEWSHEDS,
        ):
            self._clear_layer_tree_group(group_name)
        self._clear_legacy_cascade_groups()

        ta_count = self._finalize_viewshed_pass_results(
            ta_group_name,
            self.viewshed_with_ta_output_dir,
            ta_records["pending_records"],
            ta_records["ordered_ts_keys"],
            False,
            False,
            ta_records["ts_combined_stats"],
        )
        combined_count = self._finalize_viewshed_pass_results(
            combined_group_name,
            self.combined_viewshed_output_dir,
            combined_records["pending_records"],
            combined_records["ordered_ts_keys"],
            False,
            True,
            combined_records["ts_combined_stats"],
        )
        if combined_count is not None:
            self._ensure_empty_combined_subgroups(
                combined_group_name, combined_records["ts_combined_stats"]
            )

        if progress_callback:
            progress_callback(100)

        if ta_count == 0 and combined_count == 0:
            raise RuntimeError(
                "No viewshed layers were created. "
                "Check the QGIS message log for per-feature errors."
            )

        self.last_viewshed_ta_count = ta_count
        self.last_viewshed_combined_count = combined_count
        self.log(
            f"Viewshed analysis complete: {ta_count} layer(s) in "
            f"'{ta_group_name}', {combined_count} layer(s) in "
            f"'{combined_group_name}'."
        )
        self.log(
            "Cutline geometry repairs: {0}; empty after repair: {1}.".format(
                self.cutline_repair_count,
                self.cutline_empty_after_repair_count,
            )
        )
        self._apply_default_multicolour_symbology(
            [ta_group_name, combined_group_name]
        )
        for group_name in (ta_group_name, combined_group_name):
            self._hide_viewshed_group(group_name)
        return True


# ====================================================================== Tasks
class ViewshedGenerationTask(QgsTask):
    """
    Legacy wrapper — do not use for master viewshed sync.

    sync_master_viewsheds() modifies QgsProject and must run on the main thread.
    """

    def __init__(self, description, sites_layer, dem_layer, engine, progress_callback=None):
        super().__init__(description, QgsTask.CanCancel)
        self.sites_layer = sites_layer
        self.dem_layer = dem_layer
        self.engine = engine
        self.progress_callback = progress_callback
        self.success = False
        self.error_message = ""

    def run(self):
        try:
            self.success = self.engine.generate_master_viewsheds(
                self.sites_layer,
                self.dem_layer,
                progress_callback=self._emit_progress,
                cancel_fn=self.isCanceled,
            )
            return self.success
        except Exception as exc:
            self.error_message = str(exc)
            self.engine.log(traceback.format_exc(), Qgis.Critical)
            return False

    def _emit_progress(self, value):
        if self.progress_callback:
            self.progress_callback(value)

    def finished(self, result):
        if result and self.success:
            self.engine.log("Master viewshed generation completed.")
        elif not self.isCanceled():
            self.engine.log("Master viewshed generation failed.", Qgis.Warning)


class RasterMultiplyTask(QgsTask):
    """Background task wrapper for Step 4 raster multiply and clip."""

    def __init__(self, description, cascade_layer, dem_layer, engine, progress_callback=None, ta_polygons_layer=None):
        super().__init__(description, QgsTask.CanCancel)
        self.ta_polygons_layer = ta_polygons_layer
        self.cascade_layer = cascade_layer
        self.dem_layer = dem_layer
        self.engine = engine
        self.progress_callback = progress_callback
        self.success = False
        self.error_message = ""

    def run(self):
        try:
            self.success = self.engine.multiply_and_crop_rasters(
                self.ta_polygons_layer,
                self.cascade_layer,
                self.dem_layer,
                progress_callback=self._emit_progress,
                cancel_fn=self.isCanceled,
            )
            return self.success
        except Exception as exc:
            self.error_message = str(exc)
            self.engine.log(traceback.format_exc(), Qgis.Critical)
            return False

    def _emit_progress(self, value):
        if self.progress_callback:
            self.progress_callback(value)

    def finished(self, result):
        if result and self.success:
            self.engine.log("Raster multiply and crop completed.")
        elif not self.isCanceled():
            self.engine.log("Raster multiply and crop failed.", Qgis.Warning)
