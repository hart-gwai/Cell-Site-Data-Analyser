# -*- coding: utf-8 -*-
"""Dialog to enable Combined Viewshed temporal scrubbing with a map timestamp HUD."""

from qgis.PyQt.QtCore import pyqtSlot
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QMessageBox,
    QVBoxLayout,
)
from qgis.core import Qgis, QgsMessageLog

from .logic_engine import GROUP_COMBINED_VIEWSHED, GROUP_VIEWSHED_WITH_TA, LOG_TAG
from .temporal_engine import (
    CORNER_BOTTOM_LEFT,
    CORNER_BOTTOM_RIGHT,
    CORNER_CHOICES,
    CORNER_TOP_LEFT,
    CORNER_TOP_RIGHT,
    CombinedViewshedTemporalViewer,
    list_temporal_viewshed_groups,
)


class CombinedViewshedTemporalDialog(QDialog):
    """Configure temporal viewing for Combined Viewshed raster groups."""

    CORNER_LABELS = {
        CORNER_TOP_LEFT: "Top left",
        CORNER_TOP_RIGHT: "Top right",
        CORNER_BOTTOM_LEFT: "Bottom left",
        CORNER_BOTTOM_RIGHT: "Bottom right",
    }

    def __init__(self, iface, viewer, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.viewer = viewer
        self.setWindowTitle("Viewshed Time Viewer")
        self.setMinimumWidth(460)
        self._build_ui()
        self._refresh_groups()

    def _log(self, message, level=Qgis.Info):
        QgsMessageLog.logMessage(message, LOG_TAG, level)

    def _build_ui(self):
        layout = QVBoxLayout(self)

        intro = QLabel(
            "Scrub Viewshed arcs or Combined Viewshed rasters with the QGIS "
            "Temporal Controller while a timestamp label stays fixed on the map "
            "canvas. Record the map window to create a shareable video."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        self.group_combo = QComboBox()
        form.addRow("Viewshed group:", self.group_combo)

        self.corner_combo = QComboBox()
        for corner in CORNER_CHOICES:
            self.corner_combo.addItem(self.CORNER_LABELS[corner], corner)
        default_index = self.corner_combo.findData(CORNER_BOTTOM_LEFT)
        if default_index >= 0:
            self.corner_combo.setCurrentIndex(default_index)
        form.addRow("Timestamp label position:", self.corner_combo)

        self.check_show_controller = QCheckBox("Open Temporal Controller panel")
        self.check_show_controller.setChecked(True)
        form.addRow("", self.check_show_controller)

        layout.addLayout(form)

        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        buttons = QDialogButtonBox()
        self.btn_enable = buttons.addButton("Enable Time Viewer", QDialogButtonBox.AcceptRole)
        self.btn_disable = buttons.addButton("Disable", QDialogButtonBox.ActionRole)
        buttons.addButton(QDialogButtonBox.Close)
        buttons.accepted.connect(self._enable_viewer)
        buttons.rejected.connect(self.reject)
        self.btn_disable.clicked.connect(self._disable_viewer)
        layout.addWidget(buttons)

        self._update_status()

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_groups()

    def _refresh_groups(self):
        current = self.group_combo.currentData()
        self.group_combo.clear()
        groups = list_temporal_viewshed_groups()
        if not groups:
            self.group_combo.addItem(GROUP_COMBINED_VIEWSHED, GROUP_COMBINED_VIEWSHED)
            self.group_combo.addItem(GROUP_VIEWSHED_WITH_TA, GROUP_VIEWSHED_WITH_TA)
        else:
            for name in groups:
                self.group_combo.addItem(name, name)
            if current:
                index = self.group_combo.findData(current)
                if index >= 0:
                    self.group_combo.setCurrentIndex(index)

    def _update_status(self):
        if self.viewer.is_active:
            self.status_label.setText(
                f"Active on '{self.viewer._group_name}'. "
                "Use the Temporal Controller slider or animation controls."
            )
        else:
            self.status_label.setText("Time viewer is not active.")

    @pyqtSlot()
    def _enable_viewer(self):
        group_name = self.group_combo.currentData()
        corner = self.corner_combo.currentData()
        try:
            self.viewer.enable(
                group_name,
                corner=corner,
                show_controller=self.check_show_controller.isChecked(),
            )
            self._update_status()
            QMessageBox.information(
                self,
                "Time Viewer Enabled",
                f"Temporal viewing is active for '{group_name}'.\n\n"
                "Move the Temporal Controller slider or press Play, then record "
                "the map window to capture a video.",
            )
        except Exception as exc:
            self._log(str(exc), Qgis.Critical)
            QMessageBox.critical(self, "Time Viewer Failed", str(exc))

    @pyqtSlot()
    def _disable_viewer(self):
        self.viewer.disable()
        self._update_status()
