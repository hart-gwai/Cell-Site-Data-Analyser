# -*- coding: utf-8 -*-
"""
Step 1 logic: import raw CSV, map columns via user selections, optional building
spatial join, and output a standardized ping point layer for the main workflow.
"""

import csv
import math
import os
import re
from collections import defaultdict
from datetime import date, datetime

import processing
from qgis.core import (
    NULL,
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsFeatureRequest,
    QgsField,
    QgsGeometry,
    QgsMessageLog,
    QgsPointXY,
    QgsProcessingContext,
    QgsMapLayerType,
    QgsProject,
    QgsRaster,
    QgsVariantUtils,
    QgsVectorLayer,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QDate, QDateTime, QTime, QVariant

from .logic_engine import (
    FIELD_AZIMUTH,
    FIELD_BEAM_WIDTH,
    FIELD_END_AZ,
    FIELD_MAX_RADIUS,
    FIELD_MIN_RADIUS,
    FIELD_SHEET_HEIGHT,
    FIELD_START_AZ,
    FIELD_TIMESTAMP,
    FIELD_TOWER,
    LOG_TAG,
    _first_matching_field,
    _normalize_azimuth,
    _safe_float,
    parse_numeric_value,
)

PREPARED_LAYER_NAME = "Prepared_Ping_Layer"
DEFAULT_CRS = QgsCoordinateReferenceSystem("EPSG:4326")

# Sheet Height is antenna height above ground at the site/building base.
# observer_height = DEM + sheet Height - DSM, then clamped at 0.
PROP_STEP1_DSM_LAYER_ID = "cell_site_analyser/step1_dsm_layer_id"
PROP_STEP1_DSM_SOURCE = "cell_site_analyser/step1_dsm_source"
PROP_STEP1_DSM_NAME = "cell_site_analyser/step1_dsm_name"
STEP1_DSM_MISSING_MESSAGE = (
    "Step 1 DSM layer is missing. Re-run Step 1 and select DSM (roof/surface)."
)
PROP_BIN_ACTUAL_PING_RANGES = "cell_site_analyser/bin_actual_ping_ranges"
PROP_ACTUAL_FIRST_PING = "cell_site_analyser/actual_first_ping"
PROP_ACTUAL_LAST_PING = "cell_site_analyser/actual_last_ping"
PREPARED_CUSTOM_PROPERTIES = (
    "cell_site_analyser/time_bin_minutes",
    PROP_BIN_ACTUAL_PING_RANGES,
    PROP_ACTUAL_FIRST_PING,
    PROP_ACTUAL_LAST_PING,
    PROP_STEP1_DSM_LAYER_ID,
    PROP_STEP1_DSM_SOURCE,
    PROP_STEP1_DSM_NAME,
)
ALLOWED_TIME_BIN_MINUTES = (0, 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60)
TIME_BIN_SIZE_ERROR = (
    "Time Bin Size must be 0, 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30 or 60 minutes."
)


def validate_time_bin_minutes(time_bin_minutes):
    """Return the integer bin size, or raise if it is not an allowed value."""
    try:
        value = int(time_bin_minutes)
    except (TypeError, ValueError):
        raise ValueError(TIME_BIN_SIZE_ERROR)
    if value not in ALLOWED_TIME_BIN_MINUTES:
        raise ValueError(TIME_BIN_SIZE_ERROR)
    return value


def _scenario_output_dir(suffix=""):
    """Folder next to the project file named after the scenario suffix."""
    project_dir = QgsProject.instance().absolutePath()
    if not project_dir:
        raise RuntimeError(
            "Save the QGIS project before running Prepare Cell Site Data. "
            "Outputs are written next to the project file."
        )
    folder_name = suffix.strip("_ ")
    if not folder_name:
        folder_name = "Default_Scenario"
    scenario_dir = os.path.join(project_dir, folder_name)
    os.makedirs(scenario_dir, exist_ok=True)
    return scenario_dir

def _prepared_ping_output_path(suffix=""):
    """GeoPackage inside the scenario folder for Prepare Cell Site Data."""
    return os.path.join(_scenario_output_dir(suffix), f"{PREPARED_LAYER_NAME}{suffix}.gpkg")

# Standard field names written to the prepared layer (match logic_engine lookups).
OUT_TOWER = "Cell_Site"
OUT_MIN_R = "Min of minD"
OUT_MAX_R = "Max of maxD"
OUT_START_AZ = "Start_Azimuth"
OUT_END_AZ = "End_Azimuth"
OUT_TIMESTAMP = "Timestamp"
OUT_OBSERVER_H = "observer_height"
OUT_SHEET_H = "sheet_height"
OUT_DEM_GROUND = "dem_ground"
OUT_DSM_ROOF = "dsm_roof"

NONE_CHOICE = "(none — skip)"
UNLOCATED_PREFIX = "UNLOCATED"
COORD_PRECISION = 5  # decimal degrees (~1 m) for grouping colocated pings
DEFAULT_BUILDING_NAME_FIELD = "BuildingNameEN"


def _normalize_tower_name(name):
    """Normalize tower / building names for consistent matching (case, spacing)."""
    if name is None:
        return ""
    return " ".join(str(name).split()).upper()


def _coord_tower_key(point, prefix=UNLOCATED_PREFIX):
    """Stable key for one WGS84 coordinate (~1 m precision)."""
    return f"{prefix}_{point.y():.{COORD_PRECISION}f}_{point.x():.{COORD_PRECISION}f}"


def _collect_ping_locations(source_layer):
    """
    Map each source feature to a coordinate key and collect unique locations.

    Returns (feat_to_coord_key, coord_key_to_point) or ({}, {}) when no valid points.
    """
    feat_to_coord_key = {}
    coord_key_to_point = {}

    for feat in source_layer.getFeatures():
        geom = feat.geometry()
        if geom is None or geom.isEmpty():
            continue
        if QgsWkbTypes.geometryType(geom.wkbType()) != QgsWkbTypes.PointGeometry:
            continue

        point = geom.asPoint()
        coord_key = _coord_tower_key(point)
        feat_to_coord_key[feat.id()] = coord_key
        coord_key_to_point[coord_key] = point

    return feat_to_coord_key, coord_key_to_point


def _unique_locations_layer(coord_key_to_point):
    """One point per unique coordinate for a single building lookup pass."""
    layer = QgsVectorLayer(
        f"Point?crs={DEFAULT_CRS.authid()}", "unique_ping_locations", "memory"
    )
    provider = layer.dataProvider()
    provider.addAttributes([QgsField("coord_key", QVariant.String)])
    layer.updateFields()

    features = []
    for coord_key, point in coord_key_to_point.items():
        feat = QgsFeature(layer.fields())
        feat.setGeometry(QgsGeometry.fromPointXY(point))
        feat.setAttributes([coord_key])
        features.append(feat)

    provider.addFeatures(features)
    layer.updateExtents()
    return layer


def building_join_field_list(building_layer, building_field):
    """Field to pull from the building layer during spatial join (name only)."""
    names = {f.name() for f in building_layer.fields()}
    if building_field in names:
        return [building_field]
    return []


def tower_from_joined_feature(feat, building_field):
    """
    Return the building display name from a spatial join result.

    Empty when the name field is NULL — treated the same as no building match.
    """
    if not building_field:
        return ""
    col = f"bldg_{building_field}"
    names = {f.name() for f in feat.fields()}
    if col in names and not _is_null_value(feat[col]):
        return _normalize_tower_name(feat[col])
    return ""


def _cell_site_label(label, point):
    """Append coordinates so each physical site location has a distinct Cell_Site."""
    lat = f"{point.y():.{COORD_PRECISION}f}"
    lon = f"{point.x():.{COORD_PRECISION}f}"
    if not label or str(label).startswith(UNLOCATED_PREFIX):
        return _coord_tower_key(point)
    return f"{label} ({lat}, {lon})"


def _ensure_unique_cell_sites(cell_sites, coord_key_to_point):
    """
    Guarantee one distinct Cell_Site per unique lat/lon.

    Different coordinates can receive the same building name when they fall inside
    the same building polygon. Append coordinates to disambiguate collisions.
    Single-location building names are kept as-is.
    """
    label_to_keys = defaultdict(list)
    for coord_key, label in cell_sites.items():
        label_to_keys[label].append(coord_key)

    for label, coord_keys in label_to_keys.items():
        if len(coord_keys) <= 1:
            continue
        for coord_key in coord_keys:
            point = coord_key_to_point[coord_key]
            cell_sites[coord_key] = _cell_site_label(label, point)

    return cell_sites


def guess_delimiter(path):
    """Guess CSV delimiter from the first line."""
    with open(path, newline="", encoding="utf-8-sig") as handle:
        sample = handle.readline()
    if sample.count("\t") >= sample.count(",") and sample.count("\t") > 0:
        return "\t"
    if sample.count(";") > sample.count(","):
        return ";"
    return ","


def read_csv_column_names(path):
    """Return column names from the first row of a CSV file."""
    delimiter = guess_delimiter(path)
    with open(path, newline="", encoding="utf-8-sig") as handle:
        reader = csv.reader(handle, delimiter=delimiter)
        row = next(reader, [])
    return [col.strip() for col in row if col.strip()]


def auto_guess_mapping(column_names):
    """
    Build default dropdown selections from raw CSV headers.
    Returns dict of role -> column name or NONE_CHOICE.
    """
    fake_fields = [QgsField(name, QVariant.String) for name in column_names]

    def _pick(candidates):
        match = _first_matching_field(fake_fields, candidates)
        return match or NONE_CHOICE

    lon_candidates = ("Longitude", "longitude", "Lon", "lon", "X", "x", "lng", "LNG")
    lat_candidates = ("Latitude", "latitude", "Lat", "lat", "Y", "y")

    lon = next((c for c in column_names if c in lon_candidates), NONE_CHOICE)
    lat = next((c for c in column_names if c in lat_candidates), NONE_CHOICE)

    return {
        "tower": _pick(FIELD_TOWER),
        "min_r": _pick(FIELD_MIN_RADIUS),
        "max_r": _pick(FIELD_MAX_RADIUS),
        "start_az": _pick(FIELD_START_AZ),
        "end_az": _pick(FIELD_END_AZ),
        "azimuth": _pick(FIELD_AZIMUTH),
        "beam": _pick(FIELD_BEAM_WIDTH),
        "timestamp": _pick(FIELD_TIMESTAMP),
        "observer_h": _pick(FIELD_SHEET_HEIGHT),
        "x": lon,
        "y": lat,
    }


def _file_uri(path, x_field, y_field, crs_authid, delimiter=","):
    clean_path = path.replace("\\", "/")
    delim = "%09" if delimiter == "\t" else delimiter
    return (
        f"file:///{clean_path}"
        f"?delimiter={delim}"
        f"&detectTypes=yes"
        f"&xField={x_field}"
        f"&yField={y_field}"
        f"&crs={crs_authid}"
    )


def load_csv_as_layer(path, x_field, y_field, crs_authid="EPSG:4326"):
    """Load a CSV file as a temporary point layer."""
    delimiter = guess_delimiter(path)
    uri = _file_uri(path, x_field, y_field, crs_authid, delimiter)
    layer = QgsVectorLayer(uri, "csv_import_temp", "delimitedtext")
    if layer.isValid():
        return layer

    # Fallback: try comma explicitly if auto-guess delimiter failed.
    if delimiter != ",":
        uri = _file_uri(path, x_field, y_field, crs_authid, ",")
        layer = QgsVectorLayer(uri, "csv_import_temp", "delimitedtext")
    return layer


def _is_none_choice(value):
    return not value or value == NONE_CHOICE


def _is_null_value(value):
    """Return True when a feature attribute is NULL / empty."""
    if value is None:
        return True
    try:
        if QgsVariantUtils.isNull(value):
            return True
    except Exception:
        pass
    if isinstance(value, str) and not value.strip():
        return True
    return False


def _format_timestamp(value):
    """Convert QDateTime and other date types to a plain string."""
    if _is_null_value(value):
        return ""

    if isinstance(value, QDateTime):
        return value.toString("yyyy-MM-dd HH:mm:ss") if value.isValid() else ""

    if isinstance(value, QDate):
        return value.toString("yyyy-MM-dd") if value.isValid() else ""

    if isinstance(value, QTime):
        return value.toString("HH:mm:ss") if value.isValid() else ""

    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")

    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")

    if isinstance(value, QVariant):
        if value.type() == QVariant.DateTime:
            return _format_timestamp(value.toDateTime())
        if value.type() == QVariant.Date:
            return _format_timestamp(value.toDate())
        if value.type() == QVariant.Time:
            return _format_timestamp(value.toTime())

    text = str(value).strip()

    # Repair timestamps saved as Python repr strings from an earlier bug.
    dt_match = re.match(
        r"PyQt5\.QtCore\.QDateTime\((\d+),\s*(\d+),\s*(\d+),\s*(\d+),\s*(\d+)(?:,\s*(\d+))?\)",
        text,
    )
    if dt_match:
        parts = [int(dt_match.group(i)) for i in range(1, 7)]
        y, mo, d, h, mi = parts[:5]
        sec = parts[5] if parts[5] is not None else 0
        return QDateTime(y, mo, d, h, mi, sec).toString("yyyy-MM-dd HH:mm:ss")

    date_match = re.match(r"PyQt5\.QtCore\.QDate\((\d+),\s*(\d+),\s*(\d+)\)", text)
    if date_match:
        y, mo, d = (int(date_match.group(i)) for i in range(1, 4))
        return QDate(y, mo, d).toString("yyyy-MM-dd")

    dt = _parse_timestamp_text(text)
    if dt is not None:
        return dt.strftime("%Y-%m-%d %H:%M:%S")

    return text


def _floor_timestamp_to_bin(dt, bin_minutes):
    """Floor a datetime to the Step 1 fixed-clock bin start."""
    from datetime import timedelta

    unit = int(bin_minutes) if bin_minutes else 1
    if unit <= 0:
        unit = 1
    minute_offset = dt.minute % unit
    return dt - timedelta(
        minutes=minute_offset,
        seconds=dt.second,
        microseconds=dt.microsecond,
    )


def compute_bin_actual_ping_ranges(features, bin_minutes):
    """
    Map each bin-start 'yyyy-MM-dd HH:mm' to [first_ping, last_ping].

    Uses the same fixed-clock flooring rule as Step 1 time binning.
    When binning is off, ranges are stored in 1-minute units.
    """
    ranges = {}
    first_all = None
    last_all = None
    for feat in features:
        raw = feat[OUT_TIMESTAMP] if hasattr(feat, "__getitem__") else None
        dt = _parse_timestamp_text(raw)
        if dt is None:
            continue
        key = _floor_timestamp_to_bin(dt, bin_minutes).strftime("%Y-%m-%d %H:%M")
        stamp = dt.strftime("%Y-%m-%d %H:%M:%S")
        current = ranges.get(key)
        if current is None:
            ranges[key] = [stamp, stamp]
        else:
            if stamp < current[0]:
                current[0] = stamp
            if stamp > current[1]:
                current[1] = stamp
        if first_all is None or stamp < first_all:
            first_all = stamp
        if last_all is None or stamp > last_all:
            last_all = stamp
    return ranges, first_all, last_all


def store_actual_ping_ranges(layer, features, bin_minutes):
    """Write actual ping-time ranges onto a prepared layer as custom properties."""
    import json

    ranges, first_all, last_all = compute_bin_actual_ping_ranges(features, bin_minutes)
    layer.setCustomProperty(PROP_BIN_ACTUAL_PING_RANGES, json.dumps(ranges, sort_keys=True))
    if first_all:
        layer.setCustomProperty(PROP_ACTUAL_FIRST_PING, first_all)
    if last_all:
        layer.setCustomProperty(PROP_ACTUAL_LAST_PING, last_all)
    return ranges


def copy_prepared_custom_properties(source_layer, target_layer):
    """Copy Step 1 custom properties onto an internal subset layer."""
    if source_layer is None or target_layer is None:
        return
    for key in PREPARED_CUSTOM_PROPERTIES:
        value = source_layer.customProperty(key)
        if value not in (None, ""):
            target_layer.setCustomProperty(key, value)


def is_prepared_ping_layer(layer):
    """True when *layer* looks like a Step 1 Prepared_Ping_Layer."""
    if layer is None or not layer.isValid():
        return False
    if not str(layer.name() or "").startswith(PREPARED_LAYER_NAME):
        return False
    return layer.fields().indexOf(OUT_OBSERVER_H) >= 0


def _parse_timestamp_text(text):
    """Parse common CSV / QGIS timestamp strings to a datetime."""
    raw = str(text or "").strip()
    if not raw:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _format_timestamp_for_legend(value):
    """Normalize timestamps for legend subgroup labels (minute precision when exact)."""
    if isinstance(value, datetime):
        dt = value
    else:
        dt = _parse_timestamp_text(str(value or "").strip())
        if dt is None:
            return str(value or "").strip()
    if dt.second == 0 and dt.microsecond == 0:
        return dt.strftime("%Y-%m-%d %H:%M")
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse_sample_result(result):
    """
    Parse provider.sample() return value.

    QGIS Python bindings differ by version:
    - (success, value)
    - (value, success)
    """
    if not isinstance(result, tuple) or len(result) < 2:
        return None

    a, b = result[0], result[1]

    def _is_success_flag(v):
        if isinstance(v, bool):
            return True
        if isinstance(v, (int, float)) and v in (0, 1):
            return True
        return False

    def _to_float(v):
        try:
            if isinstance(v, bool):
                return None
            return float(v)
        except (TypeError, ValueError):
            return None

    # (success, value)
    if _is_success_flag(a):
        if a in (True, 1, 1.0):
            return _to_float(b)
        return None

    # (value, success)
    if _is_success_flag(b):
        if b in (True, 1, 1.0):
            return _to_float(a)
        return None

    # Both numeric — use the value that looks like an elevation, not a flag
    fa, fb = _to_float(a), _to_float(b)
    if fa is None and fb is None:
        return None
    if fa is None:
        return fb
    if fb is None:
        return fa
    if fa in (0.0, 1.0) and fb not in (0.0, 1.0):
        return fb
    if fb in (0.0, 1.0) and fa not in (0.0, 1.0):
        return fa
    return max(fa, fb, key=abs)


def _raster_value_at_point(provider, point, band=1):
    """
    Read a single raster band value at *point* using the most compatible API
    available in the running QGIS version.
    """
    # identify() has a stable {band: value} result dict across QGIS versions
    fmt = None
    try:
        fmt = QgsRaster.IdentifyFormatValue
    except AttributeError:
        pass
    if fmt is None:
        try:
            from qgis.core import Qgis

            fmt = Qgis.RasterIdentifyFormat.Value
        except AttributeError:
            fmt = 0

    try:
        ident = provider.identify(point, fmt)
        if ident.isValid():
            value = ident.results().get(band)
            if not _is_null_value(value):
                return float(value)
    except (TypeError, ValueError, AttributeError):
        pass

    # Fallback: sample()
    try:
        result = provider.sample(point, band)
        parsed = _parse_sample_result(result)
        if parsed is not None:
            return parsed
        if result is not None and not isinstance(result, tuple) and not _is_null_value(result):
            return float(result)
    except (TypeError, ValueError, AttributeError):
        pass

    return None


def _raster_source_key(layer):
    """Stable source/path key for a raster layer."""
    if layer is None:
        return ""
    source = ""
    try:
        source = layer.dataProvider().dataSourceUri()
    except Exception:
        source = layer.source() if hasattr(layer, "source") else ""
    source = str(source or "").split("|")[0]
    return os.path.normpath(source) if source else ""


def remember_step1_dsm(prepared_layer, dsm_layer):
    """Store the Step 1 DSM layer id and source on Prepared_Ping_Layer."""
    if prepared_layer is None or dsm_layer is None:
        return
    prepared_layer.setCustomProperty(PROP_STEP1_DSM_LAYER_ID, dsm_layer.id())
    prepared_layer.setCustomProperty(PROP_STEP1_DSM_SOURCE, _raster_source_key(dsm_layer))
    prepared_layer.setCustomProperty(PROP_STEP1_DSM_NAME, dsm_layer.name())


def resolve_step1_dsm(prepared_layer):
    """
    Return the DSM remembered from Step 1.

    Raises ValueError with STEP1_DSM_MISSING_MESSAGE when it cannot be loaded.
    Does not fall back to DEM or any other raster.
    """
    if prepared_layer is None:
        raise ValueError(STEP1_DSM_MISSING_MESSAGE)

    layer_id = str(prepared_layer.customProperty(PROP_STEP1_DSM_LAYER_ID) or "")
    source = str(prepared_layer.customProperty(PROP_STEP1_DSM_SOURCE) or "")
    project = QgsProject.instance()

    layer = project.mapLayer(layer_id) if layer_id else None
    if (
        layer is not None
        and layer.isValid()
        and layer.type() == QgsMapLayerType.RasterLayer
    ):
        return layer

    if source:
        source_key = os.path.normpath(source)
        for candidate in project.mapLayers().values():
            if candidate.type() != QgsMapLayerType.RasterLayer or not candidate.isValid():
                continue
            if _raster_source_key(candidate) == source_key:
                return candidate

    raise ValueError(STEP1_DSM_MISSING_MESSAGE)


def _sample_dem_at_point(dem_layer, point, source_crs):
    """Sample band 1 of *dem_layer* at *point* (in *source_crs*)."""
    if dem_layer is None or not dem_layer.isValid():
        return None

    sample_point = QgsPointXY(point.x(), point.y())
    dem_crs = dem_layer.crs()
    if source_crs != dem_crs:
        transform = QgsCoordinateTransform(source_crs, dem_crs, QgsProject.instance())
        sample_point = transform.transform(sample_point)

    provider = dem_layer.dataProvider()
    value = _raster_value_at_point(provider, sample_point, band=1)
    if value is None:
        return None

    nodata = provider.sourceNoDataValue(1)
    if nodata is not None and float(value) == float(nodata):
        return None

    return float(value)


def _format_height_number(value):
    """Format a height for log lines without trailing zeros."""
    text = f"{float(value):.10f}".rstrip("0").rstrip(".")
    return text if text else "0"


def _site_label(tower, point):
    """Human label for warnings: site name, otherwise coordinate."""
    coord = f"{point.y():.5f}, {point.x():.5f}"
    name = str(tower or "").strip()
    if name:
        return f"{name} ({coord})"
    return coord


def _require_raster(layer, label):
    if layer is None or not layer.isValid():
        raise ValueError(f"{label} is not selected.")
    return layer


def _sample_required_raster(layer, point, source_crs, label, site_label):
    value = _sample_dem_at_point(layer, point, source_crs)
    if value is None:
        raise ValueError(
            f"{label} returned NoData or is outside extent for site {site_label}."
        )
    return float(value)


def calculate_observer_height(dem_ground, sheet_height, dsm_roof):
    """
    observer_height = DEM + sheet Height - DSM.

    Any negative calculated value is stored as 0. No threshold is applied.
    """
    calculated = float(dem_ground) + float(sheet_height) - float(dsm_roof)
    observer_height = calculated if calculated >= 0.0 else 0.0
    below_m = float(dsm_roof) - float(dem_ground) - float(sheet_height)
    building_height = float(dsm_roof) - float(dem_ground)
    return {
        "calculated": calculated,
        "observer_height": observer_height,
        "below_m": below_m,
        "building_height": building_height,
    }


def _below_roof_band_counts(below_values):
    """Reporting-only severity bands. Counts must add up to the below-roof total."""
    bands = [0, 0, 0, 0, 0]
    for below_m in below_values:
        if below_m <= 10:
            bands[0] += 1
        elif below_m <= 20:
            bands[1] += 1
        elif below_m <= 50:
            bands[2] += 1
        elif below_m <= 100:
            bands[3] += 1
        else:
            bands[4] += 1
    return tuple(bands)


def _parse_sheet_height(raw_value, site_label):
    """
    Return float sheet height, or None when blank/missing.

    0 is a valid height. Non-numeric text raises and is never converted to 0.
    """
    if _is_null_value(raw_value):
        return None
    try:
        return parse_numeric_value(raw_value, "sheet height", site_label)
    except ValueError as exc:
        raise ValueError(
            f"Invalid sheet height for site {site_label}: {raw_value!r}"
        ) from exc


def _parse_optional_radius(raw_value, field_name, site_label):
    """Parse a mapped radius. Blank stays None so AOI / fixed radius can apply."""
    if _is_null_value(raw_value):
        return None
    try:
        return parse_numeric_value(raw_value, field_name, site_label)
    except ValueError as exc:
        raise ValueError(
            f"Could not parse {field_name} for site {site_label}: {raw_value!r}"
        ) from exc


def height_check_popup_lines(summary):
    """Lines appended to the existing Step 1 completion popup when counts > 0."""
    if not summary:
        return []
    lines = []
    below = int(summary.get("below_roof") or 0)
    if below > 0:
        a, b, c, d, e = summary.get("bands") or (0, 0, 0, 0, 0)
        lines.append(
            f"⚠ Height check: {below} site(s) had negative calculated observer height "
            f"and were set to 0: {a} within 10 m below roof, {b} >10–20 m, "
            f"{c} >20–50 m, {d} >50–100 m, {e} >100 m. See log / Prepared_Ping_Layer."
        )
    no_height = int(summary.get("no_height") or 0)
    if no_height > 0:
        lines.append(
            f"⚠ Height check: {no_height} site(s) had no sheet height and were set to 0. "
            "See log / Prepared_Ping_Layer."
        )
    return lines


def _arc_angles_from_bearing(bearing, delta):
    """Build start/end azimuth as bearing ± delta degrees."""
    bearing = _safe_float(bearing)
    delta = abs(_safe_float(delta, 45.0))
    return _normalize_azimuth(bearing - delta), _normalize_azimuth(bearing + delta)


def _arc_angles_from_attrs(attrs, use_azimuth_mode, azimuth_delta=45.0):
    """Return (start_az, end_az) from mapped attribute dict."""
    if not use_azimuth_mode:
        return (
            _safe_float(attrs.get(OUT_START_AZ)),
            _safe_float(attrs.get(OUT_END_AZ)),
        )

    return _arc_angles_from_bearing(attrs.get("_azimuth_raw"), azimuth_delta)


def _processing_output_layer(output, name="temp"):
    if isinstance(output, str):
        layer = QgsVectorLayer(output, name, "memory")
        if not layer.isValid():
            raise RuntimeError(f"Failed to load processing output: {output}")
        return layer
    return output


class CsvPrepEngine:
    """Prepare raw CSV / table data into a standardized ping layer."""

    def log(self, message, level=Qgis.Info):
        QgsMessageLog.logMessage(message, LOG_TAG, level)

    def _processing_context_skip_invalid(self):
        """Processing context that skips invalid geometries instead of aborting."""
        context = QgsProcessingContext()
        skip_invalid = getattr(QgsFeatureRequest, "InvalidGeometryCheckSkipInvalid", None)
        if skip_invalid is None:
            skip_invalid = getattr(QgsFeatureRequest, "GeometrySkipInvalid", None)
        if skip_invalid is not None and hasattr(context, "setInvalidGeometryCheck"):
            context.setInvalidGeometryCheck(skip_invalid)
        return context

    def _buildings_near_points(self, buildings, points, buffer_metres=1000):
        """
        Clip the building layer to the ping area only.

        The full HK building outline has hundreds of thousands of polygons; spatial
        joins only need buildings near the cell-site coordinates.
        """
        if buildings is None or points is None or points.featureCount() == 0:
            return buildings

        extent = points.extent()
        if extent.isEmpty():
            return buildings

        total = buildings.featureCount()
        extent.grow(buffer_metres)
        result = processing.run(
            "native:extractbyextent",
            {
                "INPUT": buildings,
                "EXTENT": extent,
                "CLIP": True,
                "OUTPUT": "memory:",
            },
            context=self._processing_context_skip_invalid(),
        )
        subset = _processing_output_layer(result["OUTPUT"], "buildings_near_pings")
        self.log(
            f"Building layer clipped to ping area (+{buffer_metres} m): "
            f"{subset.featureCount()} of {total} feature(s)."
        )
        return subset

    def _clean_vector_layer(self, layer, label="layer"):
        """
        Repair and remove invalid geometries before spatial processing.

        Uses native:fixgeometries when available, then copies only valid features
        in Python so we do not depend on algorithms missing in some QGIS builds.
        """
        if layer is None or not layer.isValid():
            return layer

        input_count = layer.featureCount()
        source = layer

        try:
            source = _processing_output_layer(
                processing.run(
                    "native:fixgeometries",
                    {"INPUT": layer, "OUTPUT": "memory:"},
                )["OUTPUT"],
                f"{label}_fixed",
            )
        except Exception as exc:
            self.log(
                f"{label}: fix geometries skipped ({exc}); filtering invalid features only.",
                Qgis.Warning,
            )

        wkb_name = QgsWkbTypes.displayString(source.wkbType())
        cleaned = QgsVectorLayer(
            f"{wkb_name}?crs={source.crs().authid()}",
            f"{label}_clean",
            "memory",
        )
        provider = cleaned.dataProvider()
        provider.addAttributes(source.fields())
        cleaned.updateFields()

        kept = []
        dropped = 0
        request = QgsFeatureRequest()
        skip_invalid = getattr(QgsFeatureRequest, "InvalidGeometryCheckSkipInvalid", None)
        if skip_invalid is None:
            skip_invalid = getattr(QgsFeatureRequest, "GeometrySkipInvalid", None)
        if skip_invalid is not None:
            request.setInvalidGeometryCheck(skip_invalid)

        for feat in source.getFeatures(request):
            geom = feat.geometry()
            if geom is None or geom.isEmpty():
                dropped += 1
                continue

            if hasattr(geom, "isGeosValid") and not geom.isGeosValid():
                if hasattr(geom, "makeValid"):
                    geom = geom.makeValid()
                if geom is None or geom.isEmpty():
                    dropped += 1
                    continue
                if hasattr(geom, "isGeosValid") and not geom.isGeosValid():
                    dropped += 1
                    continue

            out_feat = QgsFeature(cleaned.fields())
            out_feat.setGeometry(QgsGeometry(geom))
            out_feat.setAttributes(feat.attributes())
            kept.append(out_feat)

        provider.addFeatures(kept)
        cleaned.updateExtents()

        removed = input_count - len(kept)
        if removed:
            self.log(
                f"{label}: skipped {removed} feature(s) with invalid geometry "
                f"({input_count} -> {len(kept)}).",
                Qgis.Warning,
            )
        return cleaned

    def _apply_time_binning(self, features, bin_minutes, fields):
        """
        Group features by (Cell_Site, Rounded_Timestamp, Start_Azimuth, End_Azimuth)
        and aggregate TA ranges: min(Min_Radius), max(Max_Radius).
        """
        from datetime import timedelta

        grouped = defaultdict(list)
        for feat in features:
            tower = feat[OUT_TOWER]
            start_az = feat[OUT_START_AZ]
            end_az = feat[OUT_END_AZ]
            timestamp_str = feat[OUT_TIMESTAMP]

            dt = _parse_timestamp_text(timestamp_str)
            if dt is None:
                binned_ts = timestamp_str
            else:
                minute_offset = dt.minute % bin_minutes if bin_minutes else 0
                floored_dt = dt - timedelta(
                    minutes=minute_offset,
                    seconds=dt.second,
                    microseconds=dt.microsecond,
                )
                binned_ts = floored_dt.strftime("%Y-%m-%d %H:%M")

            group_key = (tower, binned_ts, start_az, end_az)
            grouped[group_key].append(feat)

        binned_features = []
        for (tower, binned_ts, start_az, end_az), group_feats in grouped.items():
            if not group_feats:
                continue

            min_r = min(f[OUT_MIN_R] for f in group_feats)
            max_r = max(f[OUT_MAX_R] for f in group_feats)
            obs_values = [
                f[OUT_OBSERVER_H]
                for f in group_feats
                if f[OUT_OBSERVER_H] is not None and not _is_null_value(f[OUT_OBSERVER_H])
            ]
            observer_h = max(obs_values) if obs_values else group_feats[0][OUT_OBSERVER_H]
            geom = group_feats[0].geometry()
            first = group_feats[0]

            out_feat = QgsFeature(fields)
            out_feat.setGeometry(QgsGeometry(geom))
            out_feat.setAttributes([
                tower,
                min_r,
                max_r,
                start_az,
                end_az,
                binned_ts,
                observer_h,
                first[OUT_SHEET_H],
                first[OUT_DEM_GROUND],
                first[OUT_DSM_ROOF],
            ])
            binned_features.append(out_feat)

        self.log(f"Time binning ({bin_minutes} mins) reduced {len(features)} raw records to {len(binned_features)} aggregated points.")
        return binned_features

    def prepare_layer(
        self,
        source_layer,
        mapping,
        use_azimuth_mode=False,
        building_layer=None,
        building_field=None,
        fill_tower_from_buildings=False,
        dem_layer=None,
        dsm_layer=None,
        azimuth_delta=45.0,
        time_bin_minutes=0,
        aoi_layer=None,
        suffix="",
        fixed_max_r=None,
        observer_height_mode=None,
        default_observer_agl=None,
    ):
        """
        Build Prepared_Ping_Layer from *source_layer* using column *mapping*.

        Sheet Height is antenna height above ground at the site/building base.
        observer_height = DEM + sheet Height - DSM, clamped at 0.
        Old observer_height_mode / default_observer_agl arguments are ignored.
        """
        del observer_height_mode, default_observer_agl
        self.last_height_check = None
        time_bin_minutes = validate_time_bin_minutes(time_bin_minutes)

        if source_layer is None or not source_layer.isValid():
            raise ValueError("Source layer is invalid.")

        dem_layer = _require_raster(dem_layer, "DEM (ground)")
        dsm_layer = _require_raster(dsm_layer, "DSM (roof/surface)")

        if _is_none_choice(mapping.get("min_r")) or _is_none_choice(mapping.get("max_r")):
            if (aoi_layer is None or not aoi_layer.isValid()) and fixed_max_r is None:
                raise ValueError("Min radius and Max radius columns are required unless a Search Area (AOI) layer or Fixed Radius is provided.")

        if not use_azimuth_mode:
            if _is_none_choice(mapping.get("start_az")) or _is_none_choice(mapping.get("end_az")):
                raise ValueError("Start and End azimuth columns are required in this mode.")
        else:
            if _is_none_choice(mapping.get("azimuth")):
                raise ValueError("Bearing / Azimuth column is required in this mode.")
            if azimuth_delta <= 0:
                raise ValueError("Azimuth delta must be greater than zero.")

        feat_to_coord_key, coord_key_to_point = _collect_ping_locations(source_layer)
        if not coord_key_to_point:
            raise ValueError("No valid point features found in the source layer.")

        join_fields = []
        if building_layer is not None and building_field and not _is_none_choice(building_field):
            join_fields = building_join_field_list(building_layer, building_field)

        if _is_none_choice(mapping.get("tower")):
            if not fill_tower_from_buildings or not join_fields:
                raise ValueError(
                    "Tower ID column is not mapped. Either map a tower column, or enable "
                    "'Fill Tower ID from buildings' with a building polygon layer."
                )

        cell_sites_by_location = self._resolve_cell_sites_by_location(
            source_layer=source_layer,
            feat_to_coord_key=feat_to_coord_key,
            coord_key_to_point=coord_key_to_point,
            mapping=mapping,
            building_layer=building_layer,
            building_field=building_field,
            join_fields=join_fields,
            fill_tower_from_buildings=fill_tower_from_buildings,
        )

        out_layer = QgsVectorLayer(
            f"Point?crs={DEFAULT_CRS.authid()}", PREPARED_LAYER_NAME, "memory"
        )
        provider = out_layer.dataProvider()
        provider.addAttributes(
            [
                QgsField(OUT_TOWER, QVariant.String),
                QgsField(OUT_MIN_R, QVariant.Double),
                QgsField(OUT_MAX_R, QVariant.Double),
                QgsField(OUT_START_AZ, QVariant.Double),
                QgsField(OUT_END_AZ, QVariant.Double),
                QgsField(OUT_TIMESTAMP, QVariant.String),
                QgsField(OUT_OBSERVER_H, QVariant.Double),
                QgsField(OUT_SHEET_H, QVariant.Double),
                QgsField(OUT_DEM_GROUND, QVariant.Double),
                QgsField(OUT_DSM_ROOF, QVariant.Double),
            ]
        )
        out_layer.updateFields()

        input_count = source_layer.featureCount()
        out_features = []
        skipped_geom = 0
        sample_cache = {}
        below_roof_keys = {}
        no_height_keys = {}
        unique_site_keys = set()

        # --- AOI Fallback Setup ---
        aoi_geom = None
        aoi_vertices = []
        point_transform = None
        if aoi_layer and aoi_layer.isValid():
            projected_crs = QgsCoordinateReferenceSystem("EPSG:2326")
            aoi_transform = QgsCoordinateTransform(aoi_layer.crs(), projected_crs, QgsProject.instance())
            geoms = []
            for aoi_f in aoi_layer.getFeatures():
                g = QgsGeometry(aoi_f.geometry())
                if not g.isEmpty():
                    g.transform(aoi_transform)
                    geoms.append(g)
            if geoms:
                aoi_geom = QgsGeometry.unaryUnion(geoms)
                aoi_vertices = [QgsPointXY(v) for v in aoi_geom.vertices()]
            point_transform = QgsCoordinateTransform(source_layer.crs(), projected_crs, QgsProject.instance())

        for feat in source_layer.getFeatures():
            geom = feat.geometry()
            if geom is None or geom.isEmpty():
                skipped_geom += 1
                continue

            if QgsWkbTypes.geometryType(geom.wkbType()) != QgsWkbTypes.PointGeometry:
                skipped_geom += 1
                continue

            coord_key = feat_to_coord_key.get(feat.id())
            if not coord_key:
                skipped_geom += 1
                continue

            tower_val = cell_sites_by_location[coord_key]

            site_label = _site_label(tower_val, geom.asPoint())

            min_r = None
            if not _is_none_choice(mapping.get("min_r")):
                try:
                    min_r = _parse_optional_radius(
                        feat[mapping.get("min_r")], mapping.get("min_r"), site_label
                    )
                except ValueError as exc:
                    self.log(str(exc), Qgis.Critical)
                    raise
                
            max_r = None
            if not _is_none_choice(mapping.get("max_r")):
                try:
                    max_r = _parse_optional_radius(
                        feat[mapping.get("max_r")], mapping.get("max_r"), site_label
                    )
                except ValueError as exc:
                    self.log(str(exc), Qgis.Critical)
                    raise
                
            if min_r is None or max_r is None or math.isnan(min_r) or math.isnan(max_r):
                if aoi_geom is not None and point_transform is not None:
                    pt_geom = QgsGeometry(geom)
                    pt_geom.transform(point_transform)
                    min_r = pt_geom.distance(aoi_geom)
                    if aoi_vertices:
                        max_r = max([pt_geom.distance(QgsGeometry.fromPointXY(v)) for v in aoi_vertices])
                    else:
                        max_r = min_r + 1000
                elif fixed_max_r is not None:
                    min_r = 0.0
                    max_r = float(fixed_max_r)
                else:
                    skipped_geom += 1
                    continue

            attrs = {
                OUT_START_AZ: feat[mapping["start_az"]] if not _is_none_choice(mapping.get("start_az")) else 0,
                OUT_END_AZ: feat[mapping["end_az"]] if not _is_none_choice(mapping.get("end_az")) else 0,
                "_azimuth_raw": feat[mapping["azimuth"]] if not _is_none_choice(mapping.get("azimuth")) else 0,
            }
            start_az, end_az = _arc_angles_from_attrs(attrs, use_azimuth_mode, azimuth_delta)

            timestamp = ""
            if not _is_none_choice(mapping.get("timestamp")):
                timestamp = _format_timestamp(feat[mapping["timestamp"]])

            if coord_key not in sample_cache:
                try:
                    dem_ground = _sample_required_raster(
                        dem_layer,
                        geom.asPoint(),
                        source_layer.crs(),
                        "DEM (ground)",
                        site_label,
                    )
                except ValueError as exc:
                    self.log(str(exc), Qgis.Critical)
                    raise
                try:
                    dsm_roof = _sample_required_raster(
                        dsm_layer,
                        geom.asPoint(),
                        source_layer.crs(),
                        "DSM (roof/surface)",
                        site_label,
                    )
                except ValueError as exc:
                    self.log(str(exc), Qgis.Critical)
                    raise
                sample_cache[coord_key] = (dem_ground, dsm_roof)
            else:
                dem_ground, dsm_roof = sample_cache[coord_key]

            sheet_height = None
            if not _is_none_choice(mapping.get("observer_h")):
                raw_obs = feat[mapping["observer_h"]]
                try:
                    sheet_height = _parse_sheet_height(raw_obs, site_label)
                except ValueError as exc:
                    self.log(str(exc), Qgis.Critical)
                    raise

            unique_site_keys.add((tower_val, coord_key))
            if sheet_height is None:
                observer_h = 0.0
                no_height_keys[(tower_val, coord_key)] = site_label
            else:
                result = calculate_observer_height(dem_ground, sheet_height, dsm_roof)
                observer_h = result["observer_height"]
                if result["calculated"] < 0.0:
                    below_roof_keys[(tower_val, coord_key, sheet_height)] = {
                        "site_label": site_label,
                        "below_m": result["below_m"],
                        "building_height": result["building_height"],
                    }

            out_feat = QgsFeature(out_layer.fields())
            out_feat.setGeometry(QgsGeometry(geom))
            out_feat.setAttributes(
                [
                    tower_val,
                    min_r,
                    max_r,
                    start_az,
                    end_az,
                    timestamp,
                    observer_h,
                    NULL if sheet_height is None else sheet_height,
                    dem_ground,
                    dsm_roof,
                ]
            )
            out_features.append(out_feat)

        raw_features_for_ranges = list(out_features)
        if time_bin_minutes > 0:
            out_features = self._apply_time_binning(out_features, time_bin_minutes, out_layer.fields())

        if not out_features:
            raise ValueError(
                "No valid point features were created. Check column mapping, coordinates, "
                "and tower ID / building join settings."
            )

        provider.addFeatures(out_features)
        out_layer.updateExtents()

        for warning in below_roof_keys.values():
            below_m = warning["below_m"]
            building_height = warning["building_height"]
            x_text = _format_height_number(below_m)
            if building_height > 0:
                percent = below_m / building_height * 100.0
                self.log(
                    f"HEIGHT WARNING: {warning['site_label']} antenna is {x_text} m "
                    f"below DSM roof ({_format_height_number(percent)}% of building height); "
                    f"observer_height set to 0.",
                    Qgis.Warning,
                )
            else:
                self.log(
                    f"HEIGHT WARNING: {warning['site_label']} antenna is {x_text} m "
                    f"below DSM roof; observer_height set to 0.",
                    Qgis.Warning,
                )

        for site_label in no_height_keys.values():
            self.log(
                f"HEIGHT WARNING: {site_label} has no sheet height; observer_height set to 0.",
                Qgis.Warning,
            )

        below_values = [item["below_m"] for item in below_roof_keys.values()]
        bands = _below_roof_band_counts(below_values)
        height_summary = {
            "total_sites": len(unique_site_keys),
            "below_roof": len(below_roof_keys),
            "bands": bands,
            "no_height": len(no_height_keys),
        }
        self.last_height_check = height_summary
        a, b, c, d, e = bands
        self.log(
            f"Height check: {height_summary['total_sites']} sites, "
            f"{height_summary['below_roof']} below roof set to 0 "
            f"({a} within 10 m, {b} >10–20 m, {c} >20–50 m, {d} >50–100 m, {e} >100 m), "
            f"{height_summary['no_height']} with no sheet height set to 0."
        )

        layer_name = f"{PREPARED_LAYER_NAME}{suffix}"
        
        existing = QgsProject.instance().mapLayersByName(layer_name)
        for old in existing:
            QgsProject.instance().removeMapLayer(old.id())

        output_path = _prepared_ping_output_path(suffix)
        if os.path.isfile(output_path):
            try:
                os.remove(output_path)
            except OSError:
                raise RuntimeError(
                    "Cannot write {0}. It may be locked or open in another program. "
                    "Close anything using it and press Run Analysis again.".format(output_path)
                )

        processing.run(
            "native:savefeatures",
            {
                "INPUT": out_layer,
                "OUTPUT": output_path,
                "LAYER_NAME": layer_name,
            },
        )
        saved_layer = QgsVectorLayer(output_path, layer_name, "ogr")
        if not saved_layer.isValid():
            raise RuntimeError(f"Failed to load saved prepared ping layer: {output_path}")

        saved_layer.setCustomProperty(
            "cell_site_analyser/time_bin_minutes",
            int(time_bin_minutes or 0),
        )
        store_actual_ping_ranges(saved_layer, raw_features_for_ranges, time_bin_minutes)
        remember_step1_dsm(saved_layer, dsm_layer)

        QgsProject.instance().addMapLayer(saved_layer, False)
        QgsProject.instance().layerTreeRoot().insertLayer(0, saved_layer)
        self.log(f"Saved prepared ping layer to: {output_path}")
        unique_locations = len(coord_key_to_point)
        unique_sites = len({f[OUT_TOWER] for f in out_features})
        unmatched_locations = sum(
            1
            for coord_key in coord_key_to_point
            if str(cell_sites_by_location.get(coord_key, coord_key)).startswith(UNLOCATED_PREFIX)
        )
        self.log(
            f"Prepared {len(out_features)}/{input_count} ping feature(s) in "
            f"'{PREPARED_LAYER_NAME}' from {unique_locations} unique location(s) "
            f"({unique_sites} unique Cell_Site value(s), "
            f"{unmatched_locations} location(s) without building match, "
            f"{skipped_geom} skipped geometry)."
        )
        if len(out_features) < input_count:
            self.log(
                f"Warning: {input_count - len(out_features)} input row(s) were not exported. "
                "Check for invalid coordinates.",
                Qgis.Warning,
            )
        if unmatched_locations:
            self.log(
                f"{unmatched_locations} unique location(s) had no building match — assigned "
                f"'{UNLOCATED_PREFIX}_…' Cell_Site IDs. Check that ping coordinates fall on building footprints.",
                Qgis.Warning,
            )
        return saved_layer

    def _resolve_cell_sites_by_location(
        self,
        source_layer,
        feat_to_coord_key,
        coord_key_to_point,
        mapping,
        building_layer,
        building_field,
        join_fields,
        fill_tower_from_buildings,
    ):
        """
        Resolve one Cell_Site name per unique lat/lon, then reuse it for every ping.

        Building spatial join runs once on deduplicated locations — not per CSV row.
        """
        cell_sites = {}

        if not _is_none_choice(mapping.get("tower")):
            for feat in source_layer.getFeatures():
                coord_key = feat_to_coord_key.get(feat.id())
                if not coord_key or coord_key in cell_sites:
                    continue
                tower_val = str(feat[mapping["tower"]] or "").strip()
                if tower_val:
                    cell_sites[coord_key] = _normalize_tower_name(tower_val)

        if fill_tower_from_buildings and join_fields and building_layer is not None:
            unique_layer = _unique_locations_layer(coord_key_to_point)
            join_input = unique_layer
            if unique_layer.crs() != building_layer.crs():
                reproj = processing.run(
                    "native:reprojectlayer",
                    {
                        "INPUT": unique_layer,
                        "TARGET_CRS": building_layer.crs(),
                        "OUTPUT": "memory:",
                    },
                )
                join_input = reproj["OUTPUT"]
                if isinstance(join_input, str):
                    join_input = QgsVectorLayer(join_input, "join_input", "memory")

            joined = self._join_buildings(
                join_input,
                building_layer,
                join_fields,
                building_field,
            )

            matched = 0
            for feat in joined.getFeatures():
                coord_key = feat["coord_key"]
                if coord_key in cell_sites:
                    continue
                tower_val = tower_from_joined_feature(feat, building_field)
                if tower_val:
                    cell_sites[coord_key] = tower_val
                    matched += 1

            self.log(
                f"Building join: matched {matched}/{len(coord_key_to_point)} unique location(s)."
            )

        for coord_key in coord_key_to_point:
            cell_sites.setdefault(coord_key, coord_key)

        return _ensure_unique_cell_sites(cell_sites, coord_key_to_point)

    def _join_buildings(self, points, buildings, join_fields, building_field=None):
        """Join building attributes where ping intersects a building polygon."""
        context = self._processing_context_skip_invalid()
        buildings_subset = self._buildings_near_points(buildings, points)

        for attempt in range(2):
            building_layer = buildings_subset
            if attempt == 1:
                self.log(
                    "Building join hit invalid geometry — cleaning nearby buildings and retrying.",
                    Qgis.Warning,
                )
                building_layer = self._clean_vector_layer(buildings_subset, buildings.name())

            try:
                return self._run_building_join(
                    points,
                    building_layer,
                    join_fields,
                    building_field,
                    context,
                )
            except Exception as exc:
                if attempt == 0 and "invalid geometry" in str(exc).lower():
                    continue
                raise

    def _run_building_join(self, points, buildings, join_fields, building_field, context):
        joined = self._spatial_join_buildings(points, buildings, join_fields, context)

        unmatched = sum(
            1
            for feat in joined.getFeatures()
            if not tower_from_joined_feature(feat, building_field)
        )
        if unmatched:
            self.log(
                f"Building join (intersects): {unmatched} location(s) did not match "
                f"a building polygon.",
                Qgis.Warning,
            )

        return joined

    def _spatial_join_buildings(self, points, buildings, join_fields, context=None):
        """Spatial join: ping intersects building polygon."""
        result = processing.run(
            "native:joinattributesbylocation",
            {
                "INPUT": points,
                "JOIN": buildings,
                "PREDICATE": [0],  # intersects
                "JOIN_FIELDS": join_fields,
                "METHOD": 1,
                "DISCARD_NONMATCHING": False,
                "PREFIX": "bldg_",
                "OUTPUT": "memory:",
            },
            context=context or self._processing_context_skip_invalid(),
        )
        joined = result["OUTPUT"]
        return _processing_output_layer(joined, "joined_temp")
