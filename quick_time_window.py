# -*- coding: utf-8 -*-
"""Quick Time Window selection, labels, subsetting, and timeline widget."""

import json
import math
from datetime import datetime, timedelta

from qgis.PyQt.QtCore import Qt, pyqtSignal, QRect, QPoint
from qgis.PyQt.QtGui import QColor, QPainter, QPen, QFont
from qgis.PyQt.QtWidgets import QWidget
from qgis.core import (
    QgsFeature,
    QgsField,
    QgsVectorLayer,
    QgsWkbTypes,
)

from .csv_prep_engine import (
    ALLOWED_TIME_BIN_MINUTES,
    PROP_BIN_ACTUAL_PING_RANGES,
    _parse_timestamp_text,
    copy_prepared_custom_properties,
)
from .logic_engine import parse_numeric_value

MISSING_ACTUAL_TIMES_LINE = (
    "Actual ping times not stored in this layer — re-run Step 1 to show them."
)
BINNING_OFF_LINE = "Step 1 time bin: off — selecting in 1-minute units"
NOT_PREPARED_MESSAGE = (
    "Target Ping Layer is not the Step 1 prepared layer. "
    "Select Prepared_Ping_Layer..."
)
UNSUPPORTED_BIN_MESSAGE = (
    "This layer was prepared with a Time Bin Size of {0} minutes, which is not "
    "supported. Re-run Step 1 with 0, 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30 or 60 minutes."
)
SELECTION_APPLIES_LINE = "Selection applies to Step 2 and Step 3."
QUICK_HELP_TEXT = (
    "Drag the handles to choose whole time bins. This selection applies to "
    "Step 2 and Step 3. Then press Generate / Update Master Viewsheds, set the "
    "rolling window in Step 3 if you want it, and press Run Analysis."
)
EMPTY_SELECTION_MESSAGE = "Selected bins contain no pings."


def stored_time_bin_minutes(layer):
    """Return the Time Bin Size stored on a prepared layer, or 0 if unset."""
    raw = None if layer is None else layer.customProperty("cell_site_analyser/time_bin_minutes")
    try:
        return int(float(raw)) if raw not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


def unsupported_time_bin_minutes(layer):
    """Return the stored bin size when it is not an allowed value, else None."""
    stored = stored_time_bin_minutes(layer)
    if stored not in ALLOWED_TIME_BIN_MINUTES:
        return stored
    return None


def bin_unit_minutes(layer):
    """Return the selection unit in minutes and whether Step 1 binning is off."""
    stored = stored_time_bin_minutes(layer)
    if stored <= 0:
        return 1, True
    return stored, False


def floor_to_unit(dt, unit_minutes):
    unit = max(1, int(unit_minutes or 1))
    minute_offset = dt.minute % unit
    return dt.replace(second=0, microsecond=0) - timedelta(minutes=minute_offset)


def _load_actual_ranges(layer):
    raw = None if layer is None else layer.customProperty(PROP_BIN_ACTUAL_PING_RANGES)
    if raw in (None, ""):
        return None
    try:
        data = json.loads(str(raw))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _has_nonzero_seconds(ranges):
    if not ranges:
        return False
    for pair in ranges.values():
        if not isinstance(pair, (list, tuple)) or len(pair) < 2:
            continue
        for stamp in pair:
            dt = _parse_timestamp_text(stamp)
            if dt is not None and dt.second:
                return True
    return False


def build_timeline_model(layer):
    """Build bin timeline data from a prepared ping layer."""
    unit, binning_off = bin_unit_minutes(layer)
    ranges = _load_actual_ranges(layer)
    model = {
        "ok": False,
        "reason": "",
        "unit_minutes": unit,
        "binning_off": binning_off,
        "bins": [],
        "features_by_bin": {},
        "unparseable": 0,
        "total": 0 if layer is None else layer.featureCount(),
        "actual_ranges": ranges,
        "has_actual": ranges is not None,
        "has_seconds": _has_nonzero_seconds(ranges),
        "multi_day": False,
        "timestamp_field": None,
    }
    if layer is None or not layer.isValid():
        model["reason"] = "Select a Target Ping Layer."
        return model

    timestamp_field = None
    for candidate in ("Timestamp", "timestamp"):
        if layer.fields().indexOf(candidate) >= 0:
            timestamp_field = candidate
            break
    model["timestamp_field"] = timestamp_field
    if timestamp_field is None:
        model["reason"] = "Prepared layer has no Timestamp field."
        return model

    parsed = []
    for feat in layer.getFeatures():
        dt = _parse_timestamp_text(feat[timestamp_field])
        if dt is None:
            model["unparseable"] += 1
            continue
        bin_start = floor_to_unit(dt, unit)
        parsed.append((feat.id(), bin_start, dt))
        model["features_by_bin"].setdefault(bin_start, []).append(feat.id())

    if not parsed:
        model["reason"] = (
            "No parseable timestamps in Target Ping Layer. "
            f"{model['unparseable']} feature(s) have missing or unparseable timestamps."
        )
        return model

    earliest = min(item[1] for item in parsed)
    latest = max(item[1] for item in parsed)
    bins = []
    cursor = earliest
    step = timedelta(minutes=unit)
    while cursor <= latest:
        bins.append(cursor)
        cursor += step
    model["bins"] = bins
    model["multi_day"] = earliest.date() != (latest + step).date() and earliest.date() != latest.date()
    if earliest.date() != latest.date():
        model["multi_day"] = True
    model["ok"] = True
    return model


def clamp_handles(left_index, right_index, bin_count):
    """Keep handles on bin boundaries, at least one bin, and uncrossed."""
    if bin_count <= 0:
        return 0, 0
    left = max(0, min(int(left_index), bin_count - 1))
    right = max(1, min(int(right_index), bin_count))
    if right <= left:
        right = min(bin_count, left + 1)
        left = max(0, right - 1)
    return left, right


def snap_handle_index(raw_index, bin_count, is_right=False):
    """Snap a fractional handle position to a bin boundary index."""
    if bin_count <= 0:
        return 0
    snapped = int(round(float(raw_index)))
    if is_right:
        return max(1, min(snapped, bin_count))
    return max(0, min(snapped, bin_count - 1))


def quick_button_handles(model, button_name):
    """Return (left, right) handle indexes for a quick button."""
    bins = model.get("bins") or []
    count = len(bins)
    if count <= 0:
        return 0, 0
    if button_name == "Full analysis":
        return 0, count
    if button_name == "Last ping":
        return count - 1, count
    duration = {"Last 10 min": 10, "Last 30 min": 30, "Last 60 min": 60}.get(button_name)
    if duration is None:
        return max(0, count - 1), count
    needed = max(1, int(math.ceil(float(duration) / float(model["unit_minutes"]))))
    left = max(0, count - needed)
    return left, count


def selected_bin_starts(model, left_index, right_index):
    bins = model.get("bins") or []
    left, right = clamp_handles(left_index, right_index, len(bins))
    return bins[left:right]


def selected_feature_ids(model, left_index, right_index):
    ids = []
    for bin_start in selected_bin_starts(model, left_index, right_index):
        ids.extend(model.get("features_by_bin", {}).get(bin_start, []))
    return ids


def _format_clock(dt, multi_day, with_seconds):
    if dt is None:
        return ""
    if multi_day and with_seconds:
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    if multi_day:
        return dt.strftime("%Y-%m-%d %H:%M")
    if with_seconds:
        return dt.strftime("%H:%M:%S")
    return dt.strftime("%H:%M")


def _bin_label(bin_start, model):
    return "bin " + _format_clock(bin_start, model["multi_day"], False)


def _actual_pair(model, bin_start):
    ranges = model.get("actual_ranges") or {}
    key = bin_start.strftime("%Y-%m-%d %H:%M")
    pair = ranges.get(key)
    if not pair or len(pair) < 2:
        return None, None
    return _parse_timestamp_text(pair[0]), _parse_timestamp_text(pair[1])


def handle_label(model, left_index, right_index, which):
    """Honest handle label for the left or right handle."""
    bins = selected_bin_starts(model, left_index, right_index)
    if not bins:
        return ""
    bin_start = bins[0] if which == "left" else bins[-1]
    bin_text = _bin_label(bin_start, model)
    has_pings = bool(model.get("features_by_bin", {}).get(bin_start))
    if not model.get("has_actual"):
        return bin_text
    if not has_pings:
        return f"no pings ({bin_text})"
    first_dt, last_dt = _actual_pair(model, bin_start)
    actual = first_dt if which == "left" else last_dt
    if actual is None:
        return bin_text
    return f"{_format_clock(actual, model['multi_day'], model['has_seconds'])} ({bin_text})"


def middle_label(model, left_index, right_index):
    """Consistent middle selection label used in dragger, summary, and messages."""
    bins = selected_bin_starts(model, left_index, right_index)
    count = len(bins)
    noun = "bin" if count == 1 else "bins"
    if not bins:
        return f"0 {noun}"
    if model.get("has_actual"):
        start_has = bool(model.get("features_by_bin", {}).get(bins[0]))
        end_has = bool(model.get("features_by_bin", {}).get(bins[-1]))
        first_dt, _ = _actual_pair(model, bins[0])
        _, last_dt = _actual_pair(model, bins[-1])
        if start_has and first_dt is not None:
            start_text = f"{_format_clock(first_dt, model['multi_day'], model['has_seconds'])} first ping"
        else:
            start_text = _bin_label(bins[0], model)
        if end_has and last_dt is not None:
            end_text = f"{_format_clock(last_dt, model['multi_day'], model['has_seconds'])} last ping"
        else:
            end_text = _bin_label(bins[-1], model)
        return f"{count} {noun} · {start_text} – {end_text}"
    return (
        f"{count} {noun} · {_bin_label(bins[0], model)} – {_bin_label(bins[-1], model)}"
    )


def selection_clock_range(model, left_index, right_index):
    bins = selected_bin_starts(model, left_index, right_index)
    if not bins:
        return ""
    end = bins[-1] + timedelta(minutes=model["unit_minutes"])
    return (
        f"{_format_clock(bins[0], model['multi_day'], False)} to "
        f"{_format_clock(end, model['multi_day'], False)}"
    )


def end_label(model, which):
    bins = model.get("bins") or []
    if not bins:
        return ""
    if which == "left":
        return _format_clock(bins[0], model["multi_day"], False)
    end = bins[-1] + timedelta(minutes=model["unit_minutes"])
    return _format_clock(end, model["multi_day"], False)


def inspect_selected_features(layer, feature_ids):
    """Count selected-feature anomalies that later steps would reject."""
    counts = {
        "missing_site": 0,
        "invalid_geometry": 0,
        "rejected_fields": 0,
    }
    if layer is None:
        return counts
    id_set = set(feature_ids)
    site_field = "Cell_Site" if layer.fields().indexOf("Cell_Site") >= 0 else None
    for feat in layer.getFeatures():
        if feat.id() not in id_set:
            continue
        geom = feat.geometry()
        if geom is None or geom.isEmpty():
            counts["invalid_geometry"] += 1
        site = "" if site_field is None else str(feat[site_field] or "").strip()
        if not site:
            counts["missing_site"] += 1
        try:
            parse_numeric_value(feat["Min of minD"], "Min of minD")
            parse_numeric_value(feat["Max of maxD"], "Max of maxD")
            parse_numeric_value(feat["observer_height"], "observer_height")
        except Exception:
            counts["rejected_fields"] += 1
    return counts


def build_subset_layer(source_layer, feature_ids, name="Quick_Ping_Subset"):
    """Copy selected prepared features into a memory layer. Source is unchanged."""
    subset = QgsVectorLayer(
        f"{QgsWkbTypes.displayString(source_layer.wkbType())}?crs={source_layer.crs().authid()}",
        name,
        "memory",
    )
    provider = subset.dataProvider()
    provider.addAttributes([QgsField(field) for field in source_layer.fields()])
    subset.updateFields()
    id_set = set(feature_ids)
    copies = []
    for feat in source_layer.getFeatures():
        if feat.id() not in id_set:
            continue
        copy = QgsFeature(subset.fields())
        copy.setGeometry(feat.geometry())
        copy.setAttributes(feat.attributes())
        copies.append(copy)
    provider.addFeatures(copies)
    subset.updateExtents()
    copy_prepared_custom_properties(source_layer, subset)
    return subset


def unique_sites_in_ids(layer, feature_ids):
    sites = set()
    if layer is None or layer.fields().indexOf("Cell_Site") < 0:
        return sites
    id_set = set(feature_ids)
    for feat in layer.getFeatures():
        if feat.id() not in id_set:
            continue
        site = str(feat["Cell_Site"] or "").strip()
        if site:
            sites.add(site.upper())
    return sites


def is_full_range(model, left_index, right_index):
    """True when the handles cover every timeline bin."""
    bins = (model or {}).get("bins") or []
    if not bins:
        return True
    left, right = clamp_handles(left_index, right_index, len(bins))
    return left == 0 and right == len(bins)


def selection_end_datetime(model, left_index, right_index):
    """Exclusive clock end of the selected bins."""
    bins = selected_bin_starts(model, left_index, right_index)
    if not bins:
        return None
    return bins[-1] + timedelta(minutes=model["unit_minutes"])


def dataset_end_datetime(model):
    """Exclusive clock end of the full prepared timeline."""
    bins = (model or {}).get("bins") or []
    if not bins:
        return None
    return bins[-1] + timedelta(minutes=model["unit_minutes"])


class TimelineWidget(QWidget):
    """Horizontal two-handle timeline that snaps to whole bins."""

    selectionChanged = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(56)
        self.setMouseTracking(True)
        self._model = None
        self._left = 0
        self._right = 0
        self._drag = None
        self._enabled = False

    def set_model(self, model, left_index=None, right_index=None):
        self._model = model if model and model.get("ok") else None
        count = len(self._model["bins"]) if self._model else 0
        if left_index is None or right_index is None:
            left_index, right_index = quick_button_handles(self._model or {}, "Full analysis")
        self._left, self._right = clamp_handles(left_index, right_index, count)
        self._enabled = bool(self._model)
        self.update()
        self.selectionChanged.emit()

    def set_handles(self, left_index, right_index):
        count = len(self._model["bins"]) if self._model else 0
        self._left, self._right = clamp_handles(left_index, right_index, count)
        self.update()
        self.selectionChanged.emit()

    def handles(self):
        return self._left, self._right

    def set_interactive(self, enabled):
        self._enabled = bool(enabled) and self._model is not None
        self.update()

    def _track_rect(self):
        return QRect(16, 26, max(40, self.width() - 32), 10)

    def _index_from_x(self, x):
        track = self._track_rect()
        count = len(self._model["bins"]) if self._model else 0
        if count <= 0 or track.width() <= 0:
            return 0.0
        ratio = (x - track.left()) / float(track.width())
        return max(0.0, min(float(count), ratio * count))

    def _x_from_index(self, index):
        track = self._track_rect()
        count = len(self._model["bins"]) if self._model else 1
        return track.left() + int(round(track.width() * float(index) / float(count)))

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        track = self._track_rect()
        painter.fillRect(track, QColor("#c8c8c8"))
        if not self._model:
            painter.setPen(QColor("#666666"))
            painter.drawText(self.rect(), Qt.AlignCenter, "No timeline")
            return

        left_x = self._x_from_index(self._left)
        right_x = self._x_from_index(self._right)
        selected = QRect(left_x, track.top(), max(2, right_x - left_x), track.height())
        painter.fillRect(selected, QColor("#2b7cff"))

        handle_w = 12
        handle_h = 22
        for index in (self._left, self._right):
            x = self._x_from_index(index)
            handle = QRect(x - handle_w // 2, track.center().y() - handle_h // 2, handle_w, handle_h)
            painter.fillRect(handle, QColor("#1b4f9c"))

        painter.setPen(QColor("#222222"))
        font = QFont(self.font())
        font.setPointSize(max(8, font.pointSize() - 1))
        painter.setFont(font)
        painter.drawText(4, 52, end_label(self._model, "left"))
        right_end = end_label(self._model, "right")
        painter.drawText(self.width() - 8 - painter.fontMetrics().horizontalAdvance(right_end), 52, right_end)

        mid = middle_label(self._model, self._left, self._right)
        painter.drawText(self.rect().adjusted(0, 1, 0, 0), Qt.AlignHCenter | Qt.AlignTop, mid)

        if self._drag == "left":
            text = handle_label(self._model, self._left, self._right, "left")
            painter.drawText(max(4, left_x - 20), 22, text)
        elif self._drag == "right":
            text = handle_label(self._model, self._left, self._right, "right")
            painter.drawText(max(4, right_x - 20), 22, text)

    def mousePressEvent(self, event):
        if not self._enabled or self._model is None:
            return
        left_x = self._x_from_index(self._left)
        right_x = self._x_from_index(self._right)
        if abs(event.x() - left_x) <= abs(event.x() - right_x):
            self._drag = "left"
        else:
            self._drag = "right"
        self._move_drag(event.x())

    def mouseMoveEvent(self, event):
        if self._drag:
            self._move_drag(event.x())

    def mouseReleaseEvent(self, _event):
        self._drag = None
        self.update()

    def _move_drag(self, x):
        raw = self._index_from_x(x)
        count = len(self._model["bins"])
        if self._drag == "left":
            left = snap_handle_index(raw, count, is_right=False)
            if left >= self._right:
                left = self._right - 1
            self._left = left
        elif self._drag == "right":
            right = snap_handle_index(raw, count, is_right=True)
            if right <= self._left:
                right = self._left + 1
            self._right = right
        self.update()
        self.selectionChanged.emit()
