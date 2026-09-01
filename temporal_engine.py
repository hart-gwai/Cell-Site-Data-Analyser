# -*- coding: utf-8 -*-
"""Temporal controller setup and map HUD for Combined Viewshed groups."""

from datetime import datetime, timedelta

from qgis.core import (
    Qgis,
    QgsDateTimeRange,
    QgsInterval,
    QgsLayerTreeGroup,
    QgsLayerTreeLayer,
    QgsMapLayerType,
    QgsMessageLog,
    QgsProject,
    QgsRasterLayer,
    QgsTemporalNavigationObject,
    QgsUnitTypes,
)
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QObject, Qt, QEvent
from qgis.PyQt.QtWidgets import QAction, QLabel

from .logic_engine import (
    COMBINED_EMPTY_SUBGROUP_SUFFIX,
    GROUP_COMBINED_VIEWSHED,
    GROUP_VIEWSHED_WITH_TA,
    LOG_TAG,
    parse_timestamp_label_range,
)

LABEL_MARGIN_PX = 16

CORNER_TOP_LEFT = "top-left"
CORNER_TOP_RIGHT = "top-right"
CORNER_BOTTOM_LEFT = "bottom-left"
CORNER_BOTTOM_RIGHT = "bottom-right"
CORNER_CHOICES = (
    CORNER_TOP_LEFT,
    CORNER_TOP_RIGHT,
    CORNER_BOTTOM_LEFT,
    CORNER_BOTTOM_RIGHT,
)


def _log(message, level=Qgis.Info):
    QgsMessageLog.logMessage(message, LOG_TAG, level)


def _temporal_navigation_mode(name):
    """Resolve temporal navigation enum across QGIS 3.22+ API changes."""
    if hasattr(QgsTemporalNavigationObject, name):
        return getattr(QgsTemporalNavigationObject, name)
    qgis_mode = getattr(Qgis, "TemporalNavigationMode", None)
    if qgis_mode is not None and hasattr(qgis_mode, name):
        return getattr(qgis_mode, name)
    raise AttributeError(f"Temporal navigation mode '{name}' is unavailable in this QGIS build.")


def _raster_temporal_mode_fixed_range():
    if hasattr(Qgis, "RasterTemporalMode"):
        return Qgis.RasterTemporalMode.FixedTemporalRange
    raise AttributeError("RasterTemporalMode.FixedTemporalRange is unavailable in this QGIS build.")


def _one_minute_frame_duration():
    try:
        return QgsInterval(1, QgsUnitTypes.TemporalMinutes)
    except (AttributeError, TypeError):
        pass
    if hasattr(Qgis, "TemporalUnit"):
        return QgsInterval(1, Qgis.TemporalUnit.Minutes)
    interval = QgsInterval()
    interval.setMinutes(1)
    return interval


def _show_temporal_controller(iface):
    """Open the Temporal Controller panel when supported by this QGIS build."""
    def _trigger(action):
        if action is None:
            return False
        if hasattr(action, "isChecked") and action.isChecked():
            return True
        action.trigger()
        return True

    if hasattr(iface, "actionShowTemporalController"):
        try:
            if _trigger(iface.actionShowTemporalController()):
                return True
        except Exception:
            pass

    main_window = iface.mainWindow()
    if main_window is not None:
        return _trigger(main_window.findChild(QAction, "mActionTemporalController"))

    return False


def _safe_raster_layer(layer):
    """Return layer when it is a live project raster; otherwise None."""
    try:
        if layer is None or layer.type() != QgsMapLayerType.RasterLayer:
            return None
        if not isinstance(layer, QgsRasterLayer):
            return None
        if not layer.isValid():
            return None
        layer_id = layer.id()
        project_layer = QgsProject.instance().mapLayer(layer_id)
        if project_layer is None or not project_layer.isValid():
            return None
        return project_layer
    except RuntimeError:
        return None


def _resolve_entry_layer(entry):
    layer_id = entry.get("layer_id")
    if layer_id:
        layer = QgsProject.instance().mapLayer(layer_id)
        return _safe_raster_layer(layer)
    return _safe_raster_layer(entry.get("layer"))


def list_temporal_viewshed_groups():
    """Return legend group names for time-scrubbable viewshed raster outputs."""
    root = QgsProject.instance().layerTreeRoot()
    names = []
    for child in root.children():
        if not isinstance(child, QgsLayerTreeGroup):
            continue
        name = child.name()
        if name == GROUP_COMBINED_VIEWSHED or name.startswith(f"{GROUP_COMBINED_VIEWSHED}_"):
            names.append(name)
            continue
        if name == GROUP_VIEWSHED_WITH_TA or name.startswith(f"{GROUP_VIEWSHED_WITH_TA}_"):
            names.append(name)
    return sorted(
        names,
        key=lambda n: (
            0 if n.startswith(GROUP_VIEWSHED_WITH_TA) else 1,
            n != GROUP_VIEWSHED_WITH_TA and n != GROUP_COMBINED_VIEWSHED,
            n.lower(),
        ),
    )


def list_combined_viewshed_groups():
    """Backward-compatible alias for temporal group listing."""
    return list_temporal_viewshed_groups()


def collect_timestamped_rasters(group_name):
    """
    Return list of dicts for raster layers under timestamp subgroups.

    Each entry: layer, subgroup_label, start_dt, end_dt, display_text

    Matches the Combined Viewshed legend layout used by symbology: timestamp
    subgroups as direct children, with optional deeper nesting.
    """
    root = QgsProject.instance().layerTreeRoot()
    group = root.findGroup(group_name)
    if group is None:
        return []

    collected = []
    seen_ids = set()

    def append_layer(layer, label_hint):
        layer = _safe_raster_layer(layer)
        if layer is None or layer.id() in seen_ids:
            return
        seen_ids.add(layer.id())

        label = label_hint or layer.name()
        start_dt, end_dt, display = parse_timestamp_label_range(label)
        if start_dt is None and label_hint is None:
            start_dt, end_dt, display = parse_timestamp_label_range(layer.name())

        collected.append(
            {
                "layer_id": layer.id(),
                "subgroup_label": label,
                "start_dt": start_dt,
                "end_dt": end_dt,
                "display_text": display,
            }
        )

    for child in group.children():
        if isinstance(child, QgsLayerTreeLayer):
            append_layer(child.layer(), None)
            continue
        if not isinstance(child, QgsLayerTreeGroup):
            continue

        label_hint = child.name()
        for layer_node in child.findLayers():
            append_layer(layer_node.layer(), label_hint)

    return collected


def _python_to_qdatetime(value):
    from qgis.PyQt.QtCore import QDateTime

    qdt = QDateTime(
        value.year,
        value.month,
        value.day,
        value.hour,
        value.minute,
        value.second,
    )
    qdt.setTimeSpec(Qt.UTC)
    return qdt


def _temporal_end_instant(start_dt, end_dt):
    """Ensure point timestamps still intersect the temporal controller."""
    if end_dt > start_dt:
        return end_dt
    return start_dt + timedelta(seconds=59)


def _resolve_temporal_navigation(iface):
    """
    Return (canvas_controller, navigation_object) for the active map canvas.

    QGIS 3.22 exposes temporal control on QgsMapCanvas, not QgsProject.
    Navigation settings live on QgsTemporalNavigationObject; the canvas
    controller emits updateTemporalRange when the slider moves.
    """
    canvas = iface.mapCanvas()
    controller = canvas.temporalController()
    if controller is None:
        raise RuntimeError("Map canvas has no temporal controller.")

    nav = None
    project = QgsProject.instance()
    if hasattr(project, "temporalNavigation"):
        try:
            nav = project.temporalNavigation()
        except Exception:
            nav = None

    if nav is None:
        nav = sip.cast(controller, QgsTemporalNavigationObject)

    if nav is None:
        nav = controller

    return controller, nav


class _CanvasResizeFilter(QObject):
    """Reposition the HUD when the map canvas is resized."""

    def __init__(self, controller):
        super().__init__()
        self._controller = controller

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Resize:
            self._controller.reposition_label()
        return False


class CombinedViewshedTemporalViewer(QObject):
    """Enable temporal scrubbing on a Combined Viewshed group with a map HUD."""

    def __init__(self, iface):
        super().__init__()
        self.iface = iface
        self._active = False
        self._group_name = ""
        self._corner = CORNER_BOTTOM_LEFT
        self._entries = []
        self._label = None
        self._resize_filter = None
        self._controller = None
        self._nav = None

    @property
    def is_active(self):
        return self._active

    def disable(self):
        if self._label is not None:
            self._label.hide()
            self._label.setParent(None)
            self._label.deleteLater()
            self._label = None

        if self._resize_filter is not None:
            canvas = self.iface.mapCanvas()
            canvas.removeEventFilter(self._resize_filter)
            self._resize_filter = None

        self._disconnect_temporal_signals()

        for entry in self._entries:
            layer = _resolve_entry_layer(entry)
            if layer is None:
                continue
            try:
                props = layer.temporalProperties()
                props.setIsActive(False)
            except RuntimeError:
                continue

        if self._nav is not None:
            try:
                self._nav.setNavigationMode(_temporal_navigation_mode("NavigationOff"))
            except Exception:
                pass

        self._controller = None
        self._nav = None
        self._entries = []
        self._group_name = ""
        self._active = False
        self.iface.mapCanvas().refresh()

    def enable(self, group_name, corner=CORNER_BOTTOM_LEFT, show_controller=True):
        self.disable()

        self._controller, self._nav = _resolve_temporal_navigation(self.iface)

        entries = collect_timestamped_rasters(group_name)
        if not entries:
            raise ValueError(
                f"No raster layers with timestamp subgroups found in '{group_name}'."
            )

        parseable = [e for e in entries if e["start_dt"] is not None]
        if not parseable:
            sample_labels = sorted({e["subgroup_label"] for e in entries})[:6]
            tree_group = QgsProject.instance().layerTreeRoot().findGroup(group_name)
            subgroup_names = []
            if tree_group is not None:
                subgroup_names = [
                    child.name()
                    for child in tree_group.children()
                    if isinstance(child, QgsLayerTreeGroup)
                ]
            sample_subgroups = ", ".join(repr(name) for name in subgroup_names[:6])
            sample_text = ", ".join(repr(label) for label in sample_labels)
            raise ValueError(
                f"Could not parse timestamps from subgroup names in '{group_name}'. "
                f"Found {len(entries)} raster(s) but none had a parseable timestamp "
                f"subgroup label. Raster labels: {sample_text or 'none'}. "
                f"Legend subgroups: {sample_subgroups or 'none'}. "
                "Viewshed rasters should sit inside timestamp subgroups "
                "named like '2026-08-25 21_53_04', '25_08_2026 21_53_04', "
                "or '4_10_2025 17_16-17_18'."
            )

        dated = []
        for entry in parseable:
            layer = _resolve_entry_layer(entry)
            if layer is None:
                continue
            dated.append(dict(entry, layer_id=layer.id()))

        if not dated:
            raise ValueError(
                f"Found {len(parseable)} timestamped raster(s) in '{group_name}', "
                "but none are valid in the current project. "
                "Re-run analysis or reload the project, then try again."
            )

        overall_start = min(e["start_dt"] for e in dated)
        overall_end = max(_temporal_end_instant(e["start_dt"], e["end_dt"]) for e in dated)

        frame_ranges = []
        for entry in dated:
            layer = _resolve_entry_layer(entry)
            if layer is None:
                continue
            start_dt = entry["start_dt"]
            end_dt = _temporal_end_instant(entry["start_dt"], entry["end_dt"])
            q_start = _python_to_qdatetime(start_dt)
            q_end = _python_to_qdatetime(end_dt)
            frame_range = QgsDateTimeRange(q_start, q_end, True)
            frame_ranges.append(frame_range)

            try:
                props = layer.temporalProperties()
                props.setMode(_raster_temporal_mode_fixed_range())
                props.setFixedTemporalRange(frame_range)
                props.setIsActive(True)
                layer.triggerRepaint()
            except RuntimeError:
                continue

        if not frame_ranges:
            raise ValueError(
                f"No usable raster layers remain in '{group_name}'. "
                "Reload the project or re-run analysis, then try again."
            )

        q_overall_start = _python_to_qdatetime(overall_start)
        q_overall_end = _python_to_qdatetime(overall_end)
        overall_range = QgsDateTimeRange(q_overall_start, q_overall_end, True)

        self._nav.setNavigationMode(_temporal_navigation_mode("Animated"))
        self._nav.setTemporalExtents(overall_range)
        if hasattr(self._nav, "setAvailableTemporalRanges"):
            self._nav.setAvailableTemporalRanges(frame_ranges)
        self._nav.setFrameDuration(_one_minute_frame_duration())
        self._nav.setCurrentFrameNumber(0)
        self._connect_temporal_signals()

        root = QgsProject.instance().layerTreeRoot()
        group = root.findGroup(group_name)
        if group is not None:
            group.setItemVisibilityChecked(True)

        self._entries = dated
        self._group_name = group_name
        self._corner = corner
        self._active = True

        self._create_label()
        self._on_temporal_changed()

        if show_controller:
            if not _show_temporal_controller(self.iface):
                _log(
                    "Temporal viewer enabled, but this QGIS build could not "
                    "open the Temporal Controller automatically. "
                    "Use View -> Panels -> Temporal Controller.",
                    Qgis.Warning,
                )

        self.iface.mapCanvas().refresh()
        _log(
            f"Temporal viewer enabled on '{group_name}' "
            f"({len(dated)} raster(s), {overall_start} → {overall_end})."
        )

    def _create_label(self):
        canvas = self.iface.mapCanvas()
        self._label = QLabel(canvas)
        self._label.setObjectName("CombinedViewshedTemporalHud")
        self._label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._label.setStyleSheet(
            "QLabel {"
            "background-color: rgba(0, 0, 0, 180);"
            "color: white;"
            "padding: 8px 12px;"
            "border-radius: 4px;"
            "font-size: 13px;"
            "font-weight: bold;"
            "}"
        )
        self._label.raise_()
        self._label.show()

        self._resize_filter = _CanvasResizeFilter(self)
        canvas.installEventFilter(self._resize_filter)
        self.reposition_label()

    def reposition_label(self):
        if self._label is None:
            return
        canvas = self.iface.mapCanvas()
        self._label.adjustSize()
        width = self._label.width()
        height = self._label.height()
        canvas_w = canvas.width()
        canvas_h = canvas.height()
        margin = LABEL_MARGIN_PX

        if self._corner == CORNER_TOP_LEFT:
            x, y = margin, margin
        elif self._corner == CORNER_TOP_RIGHT:
            x, y = canvas_w - width - margin, margin
        elif self._corner == CORNER_BOTTOM_RIGHT:
            x, y = canvas_w - width - margin, canvas_h - height - margin
        else:
            x, y = margin, canvas_h - height - margin

        self._label.move(max(margin, x), max(margin, y))

    def _connect_temporal_signals(self):
        if self._controller is not None:
            try:
                self._controller.updateTemporalRange.connect(self._on_temporal_changed)
            except (TypeError, RuntimeError, AttributeError):
                pass
        if self._nav is not None and hasattr(self._nav, "temporalExtentsChanged"):
            try:
                self._nav.temporalExtentsChanged.connect(self._on_temporal_changed)
            except (TypeError, RuntimeError, AttributeError):
                pass

    def _disconnect_temporal_signals(self):
        if self._controller is not None:
            try:
                self._controller.updateTemporalRange.disconnect(self._on_temporal_changed)
            except (TypeError, RuntimeError, AttributeError):
                pass
        if self._nav is not None and hasattr(self._nav, "temporalExtentsChanged"):
            try:
                self._nav.temporalExtentsChanged.disconnect(self._on_temporal_changed)
            except (TypeError, RuntimeError, AttributeError):
                pass

    def _current_controller_time(self):
        if self._nav is None:
            return None
        try:
            extent = self._nav.dateTimeRangeForFrameNumber(
                self._nav.currentFrameNumber()
            )
        except Exception:
            extent = self._nav.temporalExtents()
        if extent.isEmpty():
            return None
        qdt = extent.begin()
        if not qdt.isValid():
            return None
        return datetime(
            qdt.date().year(),
            qdt.date().month(),
            qdt.date().day(),
            qdt.time().hour(),
            qdt.time().minute(),
            qdt.time().second(),
        )

    def _label_for_time(self, current_dt):
        if current_dt is None:
            return self._group_name

        matches = []
        for entry in self._entries:
            start_dt = entry["start_dt"]
            end_dt = _temporal_end_instant(entry["start_dt"], entry["end_dt"])
            if start_dt <= current_dt <= end_dt:
                matches.append(entry)

        if not matches:
            return current_dt.strftime("%Y-%m-%d %H:%M:%S")

        labels = sorted({m["display_text"] for m in matches})
        if len(labels) == 1:
            return labels[0]
        return labels[0]

    def _on_temporal_changed(self, extent=None):
        if not self._active or self._label is None or self._nav is None:
            return
        try:
            if extent is None or (hasattr(extent, "isEmpty") and extent.isEmpty()):
                try:
                    extent = self._nav.dateTimeRangeForFrameNumber(
                        self._nav.currentFrameNumber()
                    )
                except Exception:
                    extent = self._nav.temporalExtents()
            current = None
            if extent and not extent.isEmpty():
                qdt = extent.begin()
                if qdt.isValid():
                    current = datetime(
                        qdt.date().year(),
                        qdt.date().month(),
                        qdt.date().day(),
                        qdt.time().hour(),
                        qdt.time().minute(),
                        qdt.time().second(),
                    )
            if current is None:
                current = self._current_controller_time()
            text = self._label_for_time(current)
            if COMBINED_EMPTY_SUBGROUP_SUFFIX in text:
                text = text.split(COMBINED_EMPTY_SUBGROUP_SUFFIX, 1)[0].strip()
            self._label.setText(text)
            self.reposition_label()
        except RuntimeError:
            self.disable()
