# -*- coding: utf-8 -*-
"""
PyQt5 dialog: Prepare → Master Viewsheds → Analysis.
"""

from qgis.PyQt import sip
from qgis.PyQt.QtCore import QTimer, pyqtSlot, Qt, QEventLoop
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qgis.gui import QgsMapLayerComboBox
from qgis.core import QgsApplication, QgsMapLayerProxyModel, QgsMessageLog, QgsProject, Qgis

from .logic_engine import (
    TAArcViewshedEngine,
    GROUP_MASTER_VIEWSHEDS,
    LAYER_CASCADE,
    LAYER_TA_POLYGONS,
    LOG_TAG,
)
from .csv_prep_dialog import CsvPrepDialog
from .csv_prep_engine import PREPARED_LAYER_NAME, is_prepared_ping_layer, resolve_step1_dsm
from .quick_time_window import (
    BINNING_OFF_LINE,
    EMPTY_SELECTION_MESSAGE,
    MISSING_ACTUAL_TIMES_LINE,
    NOT_PREPARED_MESSAGE,
    QUICK_HELP_TEXT,
    SELECTION_APPLIES_LINE,
    UNSUPPORTED_BIN_MESSAGE,
    TimelineWidget,
    bin_unit_minutes,
    build_subset_layer,
    build_timeline_model,
    inspect_selected_features,
    is_full_range,
    middle_label,
    quick_button_handles,
    selected_feature_ids,
    selection_clock_range,
    unique_sites_in_ids,
    unsupported_time_bin_minutes,
)

STEP_PREPARE = "Prepare Cell Site Data"


class TAArcViewshedDialog(QDialog):
    """Main workflow dialog for the TA Arc & Viewshed Analysis plugin."""

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.engine = TAArcViewshedEngine(iface)
        self._raster_task = None
        self._step2_running = False
        self._step2_cancel_requested = False
        self._step2_state = None
        self._step2_plan = None
        self._step2_timer_active = False
        self._step2_canvas_frozen = False
        self._step2_had_on_top = False

        self.setWindowTitle("Cell Site Data Analyser")
        self.setMinimumSize(980, 520)
        self.resize(1040, 640)
        self._build_ui()
        self._fit_normal_state_size()

    def content_height(self):
        """Return the height needed to show every control without scrolling."""
        body = self.scroll_area.widget()
        body_h = body.sizeHint().height() if body is not None else 0
        footer_h = self.footer.sizeHint().height()
        margins = self.layout().contentsMargins()
        spacing = self.layout().spacing()
        return body_h + footer_h + margins.top() + margins.bottom() + spacing

    def _fit_normal_state_size(self):
        needed = self.content_height()
        height = min(650, max(520, needed))
        self.resize(1040, height)

    def showEvent(self, event):
        super().showEvent(event)
        self._fit_normal_state_size()

    def _compact_layout(self, layout):
        layout.setContentsMargins(6, 4, 6, 4)
        layout.setSpacing(4)
        return layout

    def _field_column(self, label_text, widget):
        column = QVBoxLayout()
        self._compact_layout(column)
        column.addWidget(QLabel(label_text))
        widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        column.addWidget(widget)
        return column

    def _build_ui(self):
        layout = QVBoxLayout(self)
        self._compact_layout(layout)

        body = QWidget()
        body_layout = QVBoxLayout(body)
        self._compact_layout(body_layout)

        step1_help = (
            f"Import a CSV, map columns, and create '{PREPARED_LAYER_NAME}' (EPSG:4326). "
            f"Outputs go to a scenario folder next to the project file."
        )
        step2_help = (
            "Extract unique cell sites and sync 360° master viewsheds into a "
            "shared project folder (Master Viewshed) — not per scenario. "
            "Reuses existing rasters when coverage is still adequate."
        )
        step3_help = (
            "Build TA / cascade polygons and clip-combine master viewsheds. "
            "Does not regenerate masters unless auto-update is enabled."
        )

        self.input_group = QGroupBox("Input Setup")
        input_layout = QHBoxLayout(self.input_group)
        self._compact_layout(input_layout)
        self.dem_layer_combo = QgsMapLayerComboBox()
        self.dem_layer_combo.setFilters(QgsMapLayerProxyModel.RasterLayer)
        self.dem_layer_combo.setAllowEmptyLayer(True)
        self.dem_layer_combo.setLayer(None)
        self.dsm_layer_combo = QgsMapLayerComboBox()
        self.dsm_layer_combo.setFilters(QgsMapLayerProxyModel.RasterLayer)
        self.dsm_layer_combo.setAllowEmptyLayer(True)
        self.dsm_layer_combo.setLayer(None)
        self.combo_pings = QgsMapLayerComboBox()
        self.combo_pings.setFilters(QgsMapLayerProxyModel.PointLayer)
        input_layout.addLayout(self._field_column("DEM (ground):", self.dem_layer_combo), 1)
        input_layout.addLayout(
            self._field_column("DSM (roof/surface):", self.dsm_layer_combo), 1
        )
        input_layout.addLayout(
            self._field_column("Target Ping Layer:", self.combo_pings), 1
        )
        body_layout.addWidget(self.input_group)

        self.step1_group = QGroupBox(f"Step 1 — {STEP_PREPARE}")
        self.step1_group.setToolTip(step1_help)
        step1_layout = QVBoxLayout(self.step1_group)
        self._compact_layout(step1_layout)
        self.lbl_step1_help = QLabel(step1_help)
        self.lbl_step1_help.setWordWrap(True)
        self.lbl_step1_help.setToolTip(step1_help)
        step1_layout.addWidget(self.lbl_step1_help)
        self.btn_step1 = QPushButton(STEP_PREPARE)
        self.btn_step1.setToolTip(step1_help)
        self.btn_step1.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.btn_step1.clicked.connect(self._open_prepare_cell_site_data)
        step1_layout.addWidget(self.btn_step1)
        body_layout.addWidget(self.step1_group)

        bottom_row = QHBoxLayout()
        self._compact_layout(bottom_row)

        self.step2_group = QGroupBox("Step 2 — Select Time Window and Generate Master Viewsheds")
        self.quick_group = self.step2_group
        self.step2_group.setToolTip(QUICK_HELP_TEXT + "\n\n" + step2_help)
        step2_layout = QVBoxLayout(self.step2_group)
        self._compact_layout(step2_layout)

        self.lbl_time_window = QLabel("Time Window")
        self.lbl_time_window.setToolTip(QUICK_HELP_TEXT)
        step2_layout.addWidget(self.lbl_time_window)
        self.lbl_time_window_help = QLabel(SELECTION_APPLIES_LINE)
        self.lbl_time_window_help.setToolTip(QUICK_HELP_TEXT)
        step2_layout.addWidget(self.lbl_time_window_help)

        self.timeline = TimelineWidget()
        self.timeline.setToolTip(QUICK_HELP_TEXT)
        self.timeline.selectionChanged.connect(self._refresh_quick_summary)
        step2_layout.addWidget(self.timeline)

        quick_btn_row = QHBoxLayout()
        self._compact_layout(quick_btn_row)
        self.quick_buttons = {}
        for label in (
            "Last ping",
            "Last 10 min",
            "Last 30 min",
            "Last 60 min",
            "Full analysis",
        ):
            button = QPushButton(label)
            button.clicked.connect(lambda _checked=False, name=label: self._apply_quick_button(name))
            quick_btn_row.addWidget(button)
            self.quick_buttons[label] = button
        step2_layout.addLayout(quick_btn_row)

        self.lbl_quick_summary = QLabel("Select Prepared_Ping_Layer to choose a time window.")
        self.lbl_quick_summary.setWordWrap(True)
        step2_layout.addWidget(self.lbl_quick_summary)

        self.lbl_sync_preview = QLabel("Sync preview: (run to plan)")
        self.lbl_sync_preview.setToolTip(step2_help)
        self.lbl_sync_preview.setWordWrap(True)
        step2_layout.addWidget(self.lbl_sync_preview)

        self.check_force_rebuild = QCheckBox("Force rebuild all master viewsheds")
        step2_layout.addWidget(self.check_force_rebuild)

        btn_row = QHBoxLayout()
        self._compact_layout(btn_row)
        self.btn_preview_sync = QPushButton("Preview Sync")
        self.btn_preview_sync.clicked.connect(self._preview_master_sync)
        btn_row.addWidget(self.btn_preview_sync)
        self.btn_step2 = QPushButton("Generate / Update Master Viewsheds")
        self.btn_step2.clicked.connect(self._run_step2_masters)
        btn_row.addWidget(self.btn_step2, stretch=1)
        step2_layout.addLayout(btn_row)
        bottom_row.addWidget(self.step2_group, 128)

        self.step3_group = QGroupBox("Step 3 — Analysis")
        self.step3_group.setToolTip(step3_help)
        step3_layout = QVBoxLayout(self.step3_group)
        self._compact_layout(step3_layout)
        self.lbl_step3_help = QLabel(
            "Build TA / cascade polygons and clip-combine master viewsheds."
        )
        self.lbl_step3_help.setWordWrap(True)
        self.lbl_step3_help.setToolTip(step3_help)
        step3_layout.addWidget(self.lbl_step3_help)

        self.check_rolling_window = QCheckBox(
            "Apply rolling time window across sequential time bins"
        )
        self.check_rolling_window.toggled.connect(self._on_rolling_toggled)
        step3_layout.addWidget(self.check_rolling_window)

        self.rolling_options = QWidget()
        rolling_form = QFormLayout(self.rolling_options)
        rolling_form.setContentsMargins(12, 0, 0, 0)
        rolling_form.setSpacing(4)
        self.spin_window_size = QDoubleSpinBox()
        self.spin_window_size.setDecimals(0)
        self.spin_window_size.setRange(1, 100)
        self.spin_window_size.setValue(3)
        self.spin_window_size.setSuffix(" bin(s)")
        rolling_form.addRow("Window Size:", self.spin_window_size)
        # Step Size control removed: rolling window always steps 1 bin, equal to Time Bin Size, so quick/full windows align.
        self.lbl_rolling_step = QLabel("Rolling always steps 1 bin, equal to Time Bin Size.")
        self.lbl_rolling_step.setWordWrap(True)
        rolling_form.addRow("", self.lbl_rolling_step)
        self.spin_window_size.valueChanged.connect(self._refresh_quick_summary)
        step3_layout.addWidget(self.rolling_options)
        self.rolling_options.setVisible(False)

        self.check_auto_update_masters = QCheckBox(
            "Auto-update masters if needed before analysis"
        )
        step3_layout.addWidget(self.check_auto_update_masters)

        self.btn_step3 = QPushButton("Run Analysis")
        self.btn_step3.clicked.connect(self._run_step3_analysis)
        step3_layout.addWidget(self.btn_step3)
        step3_layout.addStretch()
        bottom_row.addWidget(self.step3_group, 100)
        body_layout.addLayout(bottom_row)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QScrollArea.NoFrame)
        self.scroll_area.setWidget(body)
        layout.addWidget(self.scroll_area, 1)

        self.footer = QWidget()
        footer_layout = QHBoxLayout(self.footer)
        self._compact_layout(footer_layout)
        self.progress_label = QLabel("")
        footer_layout.addWidget(self.progress_label, 1)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")
        footer_layout.addWidget(self.progress_bar, 2)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setToolTip(
            "Stop master viewshed generation after the current tower finishes."
        )
        self.btn_cancel.clicked.connect(self._on_cancel_step2)
        footer_layout.addWidget(self.btn_cancel)
        layout.addWidget(self.footer)

        self.combo_pings.layerChanged.connect(self._on_ping_layer_changed)
        self.dem_layer_combo.layerChanged.connect(self._refresh_layer_combo_tooltips)
        self.dsm_layer_combo.layerChanged.connect(self._refresh_layer_combo_tooltips)
        self.combo_pings.layerChanged.connect(self._refresh_layer_combo_tooltips)
        self._quick_model = None
        self._quick_force_full = False
        self._quick_layer_id = None

        self.check_rolling_window.toggled.connect(self._refresh_quick_summary)
        self.check_force_rebuild.toggled.connect(self._refresh_quick_summary)
        self._refresh_layer_combo_tooltips()
        self._on_ping_layer_changed()

    def _refresh_layer_combo_tooltips(self, _layer=None):
        for combo in (self.dem_layer_combo, self.dsm_layer_combo, self.combo_pings):
            layer = combo.currentLayer()
            combo.setToolTip("" if layer is None else layer.name())

    def _log(self, message, level=Qgis.Info):
        QgsMessageLog.logMessage(message, LOG_TAG, level)

    def _on_rolling_toggled(self, checked):
        self.rolling_options.setVisible(checked)

    def _set_busy(self, busy, cancellable=False):
        for btn in (
            self.btn_step1,
            self.btn_step2,
            self.btn_step3,
            self.btn_preview_sync,
        ):
            btn.setEnabled(not busy)
        self.dem_layer_combo.setEnabled(not busy)
        self.dsm_layer_combo.setEnabled(not busy)
        self.combo_pings.setEnabled(not busy)
        self.check_force_rebuild.setEnabled(not busy)
        self.check_rolling_window.setEnabled(not busy)
        self.check_auto_update_masters.setEnabled(not busy)
        self.timeline.set_interactive(not busy and not self._quick_force_full)
        for button in self.quick_buttons.values():
            button.setEnabled(not busy and not self._quick_force_full)
        self.btn_cancel.setEnabled(busy and cancellable)

    def _validate_dem(self):
        """Return the DSM used for Visibility Analysis."""
        return self._resolve_step2_dsm()

    def _resolve_step2_dsm(self, ping_layer=None):
        """
        Use the DSM remembered from Step 1.

        If the main-window DSM selector points at a different raster, set it to
        the Step 1 DSM and log the automatic change.
        """
        from .csv_prep_engine import (
            STEP1_DSM_MISSING_MESSAGE,
            resolve_step1_dsm,
        )
        from .logic_engine import _dem_fingerprint

        if ping_layer is None:
            ping_layer = self.combo_pings.currentLayer()
        try:
            dsm_layer = resolve_step1_dsm(ping_layer)
        except ValueError:
            QMessageBox.warning(self, "Missing Input", STEP1_DSM_MISSING_MESSAGE)
            self._log(STEP1_DSM_MISSING_MESSAGE, Qgis.Critical)
            return None

        current = self.dsm_layer_combo.currentLayer()
        if current is None or _dem_fingerprint(current) != _dem_fingerprint(dsm_layer):
            self.dsm_layer_combo.setLayer(dsm_layer)
            self._log(f"Step 2 DSM set to Step 1 DSM: {dsm_layer.name()}")
        return dsm_layer

    def _validate_ping(self):
        ping_layer = self.combo_pings.currentLayer()
        if ping_layer is None:
            QMessageBox.warning(self, "Missing Input", "Please select a Target Ping Layer.")
            return None
        return ping_layer

    def _suffix_from_ping(self, ping_layer):
        return ping_layer.name().replace(PREPARED_LAYER_NAME, "")

    def _task_is_active(self, task):
        if task is None:
            return False
        try:
            if sip.isdeleted(task):
                return False
            return task.isActive()
        except RuntimeError:
            return False

    def _take_raster_task(self):
        task = self._raster_task
        self._raster_task = None
        if task is None or sip.isdeleted(task):
            return None
        return task

    def _step2_cancel_requested_fn(self):
        return self._step2_cancel_requested

    def _pulse_dialog_repaint(self):
        """Keep the modeless dialog painted while long work runs on the UI thread."""
        self.raise_()
        self.activateWindow()
        QgsApplication.processEvents(
            QEventLoop.ExcludeUserInputEvents | QEventLoop.ExcludeSocketNotifiers
        )

    def _set_step2_map_canvas_frozen(self, frozen):
        if frozen == self._step2_canvas_frozen:
            return
        try:
            canvas = self.iface.mapCanvas()
            if frozen:
                canvas.freeze(True)
            else:
                canvas.freeze(False)
                canvas.refresh()
        except Exception:
            pass
        self._step2_canvas_frozen = frozen

    def _set_step2_dialog_pinned(self, pinned):
        has_on_top = bool(self.windowFlags() & Qt.WindowStaysOnTopHint)
        if pinned:
            self._step2_had_on_top = has_on_top
            if not has_on_top:
                self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
                self.show()
        elif not self._step2_had_on_top and has_on_top:
            self.setWindowFlag(Qt.WindowStaysOnTopHint, False)
            self.show()

    def _step2_enter_busy_ui(self):
        self._set_step2_map_canvas_frozen(True)
        self._set_step2_dialog_pinned(True)
        self._pulse_dialog_repaint()

    def _step2_leave_busy_ui(self):
        self._set_step2_dialog_pinned(False)
        self._set_step2_map_canvas_frozen(False)
        self._pulse_dialog_repaint()

    @pyqtSlot(int)
    def _on_progress(self, value):
        self.progress_bar.setValue(max(0, min(100, value)))

    @pyqtSlot()
    def _on_cancel_step2(self):
        if not self._step2_running:
            return
        self._step2_cancel_requested = True
        self.btn_cancel.setEnabled(False)
        self.progress_label.setText("Cancelling after current tower finishes…")

    def _step2_cleanup(self):
        self._step2_running = False
        self._step2_cancel_requested = False
        self._step2_timer_active = False
        self._step2_state = None
        self._step2_leave_busy_ui()
        self.progress_label.setText("")
        self._set_busy(False)
        self.progress_bar.setValue(100)

    def _show_step2_success(self, plan):
        count = len(self.engine.master_viewshed_paths)
        skipped = getattr(self.engine, "skipped_master_viewsheds", [])
        skip_note = ""
        if skipped:
            skip_note = (
                f"\n\nSkipped {len(skipped)} tower(s):\n"
                + "\n".join(f"  • {name}" for name, _ in skipped[:8])
            )
            if len(skipped) > 8:
                skip_note += f"\n  …and {len(skipped) - 8} more (see QGIS log)"

        folder = self.engine.master_viewshed_output_dir or GROUP_MASTER_VIEWSHEDS
        QMessageBox.information(
            self,
            "Master Viewsheds Updated",
            f"{plan['summary']}\n"
            f"Active masters: {count}\n\n"
            f"Folder: {folder}\n"
            f"Layer group: {GROUP_MASTER_VIEWSHEDS}"
            f"{skip_note}",
        )

    @pyqtSlot()
    def _step2_build_next(self):
        if not self._step2_running or self._step2_state is None:
            return

        self._pulse_dialog_repaint()
        status = "continue"
        try:
            status, progress = self.engine.build_next_master_viewshed(
                self._step2_state,
                cancel_fn=self._step2_cancel_requested_fn,
            )
            self._on_progress(progress)
            self._pulse_dialog_repaint()

            if status == "continue":
                QTimer.singleShot(0, self._step2_build_next)
                return

            plan = self._step2_plan or {}
            if status == "cancelled":
                count = len(self.engine.master_viewshed_paths)
                QMessageBox.information(
                    self,
                    "Master Viewshed Generation Cancelled",
                    f"Stopped after the current tower finished.\n\n"
                    f"{plan.get('summary', 'sync complete')}\n"
                    f"Masters available now: {count}\n\n"
                    "Re-run Step 2 later to build any remaining towers.",
                )
            elif status == "failed":
                QMessageBox.critical(
                    self,
                    "Step 2 Failed",
                    "Master viewshed generation did not complete. Check the QGIS message log.",
                )
            else:
                self._show_step2_success(plan)
        except Exception as exc:
            self._log(str(exc), Qgis.Critical)
            QMessageBox.critical(self, "Step 2 Failed", str(exc))
        finally:
            if status != "continue":
                self._step2_cleanup()

    @pyqtSlot()
    def _open_prepare_cell_site_data(self):
        dem_layer = self.dem_layer_combo.currentLayer()
        dsm_layer = self.dsm_layer_combo.currentLayer()
        dialog = CsvPrepDialog(
            self.iface,
            viewshed_engine=self.engine,
            dem_layer=dem_layer,
            dsm_layer=dsm_layer,
            parent=self,
        )
        if dialog.exec_():
            if dialog.dem_layer_combo.currentLayer() is not None:
                self.dem_layer_combo.setLayer(dialog.dem_layer_combo.currentLayer())
            if dialog.dsm_layer_combo.currentLayer() is not None:
                self.dsm_layer_combo.setLayer(dialog.dsm_layer_combo.currentLayer())
            prepared = getattr(dialog, "prepared_layer", None)
            if prepared is not None:
                self.combo_pings.setLayer(prepared)
                self._on_ping_layer_changed(prepared)

    def _on_ping_layer_changed(self, layer=None):
        if layer is None:
            layer = self.combo_pings.currentLayer()
        self._rebuild_quick_timeline(layer)
        self._refresh_rolling_step_label(layer)
        self._refresh_quick_summary()

    def _rebuild_quick_timeline(self, layer):
        previous_layer_id = self._quick_layer_id
        previous_handles = self.timeline.handles()
        keep_selection = (
            self._quick_model is not None
            and layer is not None
            and previous_layer_id
            and layer.id() == previous_layer_id
        )
        self._quick_force_full = False
        unsupported = unsupported_time_bin_minutes(layer) if layer is not None else None
        if layer is None or not is_prepared_ping_layer(layer):
            self._quick_model = None
            self._quick_layer_id = None
            self.timeline.set_model(None)
            self.timeline.set_interactive(False)
            for button in self.quick_buttons.values():
                button.setEnabled(False)
            return
        if unsupported is not None:
            self._quick_force_full = True
            self._quick_model = None
            self._quick_layer_id = None
            self.timeline.set_model(None)
            self.timeline.set_interactive(False)
            for button in self.quick_buttons.values():
                button.setEnabled(False)
            return
        model = build_timeline_model(layer)
        self._quick_model = model if model.get("ok") else None
        self._quick_layer_id = layer.id() if self._quick_model else None
        if keep_selection and self._quick_model:
            left, right = previous_handles
        else:
            left, right = quick_button_handles(model if model.get("ok") else {}, "Full analysis")
        self.timeline.set_model(model if model.get("ok") else None, left, right)
        enabled = bool(self._quick_model)
        self.timeline.set_interactive(enabled)
        for button in self.quick_buttons.values():
            button.setEnabled(enabled)

    def _apply_quick_button(self, name):
        if not self._quick_model:
            return
        left, right = quick_button_handles(self._quick_model, name)
        self.timeline.set_handles(left, right)

    def _refresh_rolling_step_label(self, layer=None):
        if layer is None:
            layer = self.combo_pings.currentLayer()
        unit, binning_off = bin_unit_minutes(layer) if layer is not None else (1, True)
        if binning_off:
            self.lbl_rolling_step.setText(
                "Rolling always steps 1 bin (1 min), equal to Time Bin Size."
            )
        else:
            self.lbl_rolling_step.setText(
                "Rolling always steps 1 bin ({0} min), equal to Time Bin Size.".format(unit)
            )

    def _current_selection(self, ping_layer):
        """Return analysis layer, selected ids, and whether the selection is full range."""
        unsupported = unsupported_time_bin_minutes(ping_layer)
        if unsupported is not None or not is_prepared_ping_layer(ping_layer):
            return ping_layer, None, True, 0
        model = self._quick_model or build_timeline_model(ping_layer)
        if not model.get("ok"):
            return ping_layer, None, True, int(model.get("unparseable") or 0)
        left, right = self.timeline.handles()
        full = is_full_range(model, left, right)
        ids = selected_feature_ids(model, left, right)
        unparseable = int(model.get("unparseable") or 0)
        if not ids:
            raise ValueError(EMPTY_SELECTION_MESSAGE)
        if full:
            return ping_layer, ids, True, unparseable
        subset = build_subset_layer(ping_layer, ids, ping_layer.name())
        return subset, ids, False, unparseable

    def _refresh_quick_summary(self):
        ping_layer = self.combo_pings.currentLayer()
        if ping_layer is None:
            self.lbl_quick_summary.setText("Select Prepared_Ping_Layer to choose a time window.")
            return
        if not is_prepared_ping_layer(ping_layer):
            self.lbl_quick_summary.setText(NOT_PREPARED_MESSAGE)
            return
        unsupported = unsupported_time_bin_minutes(ping_layer)
        if unsupported is not None:
            self.lbl_quick_summary.setText(
                UNSUPPORTED_BIN_MESSAGE.format(unsupported)
                + " Full-range Step 2 and Step 3 still use every ping."
            )
            return
        model = self._quick_model or build_timeline_model(ping_layer)
        if not model.get("ok"):
            self.lbl_quick_summary.setText(model.get("reason") or "Timeline is not available.")
            return

        left, right = self.timeline.handles()
        ids = selected_feature_ids(model, left, right)
        line1 = "Selected range: {0} | {1} | Ping count: {2} | Unique site count: {3}".format(
            selection_clock_range(model, left, right),
            middle_label(model, left, right),
            len(ids),
            len(unique_sites_in_ids(ping_layer, ids)),
        )
        extras = []
        if model.get("binning_off"):
            extras.append(BINNING_OFF_LINE)
        if not model.get("has_actual"):
            extras.append(MISSING_ACTUAL_TIMES_LINE)
        if model.get("unparseable"):
            if is_full_range(model, left, right):
                extras.append(
                    "{0} ping(s) have unparseable timestamps and stay in a full-range run.".format(
                        model["unparseable"]
                    )
                )
            else:
                extras.append(
                    "{0} ping(s) with unparseable timestamps are excluded from this selection.".format(
                        model["unparseable"]
                    )
                )
        anomalies = inspect_selected_features(ping_layer, ids)
        if anomalies["missing_site"]:
            extras.append("{0} selected ping(s) have no Cell_Site.".format(anomalies["missing_site"]))
        if anomalies["invalid_geometry"]:
            extras.append(
                "{0} selected ping(s) have invalid geometry.".format(anomalies["invalid_geometry"])
            )
        if anomalies["rejected_fields"]:
            extras.append(
                "{0} selected ping(s) have unreadable radius or observer_height.".format(
                    anomalies["rejected_fields"]
                )
            )
        if not ids:
            extras.append(EMPTY_SELECTION_MESSAGE)

        dsm_name = ""
        try:
            dsm_layer = resolve_step1_dsm(ping_layer)
            dsm_name = dsm_layer.name() if dsm_layer is not None else ""
        except Exception:
            dsm_layer = self.dsm_layer_combo.currentLayer()
            dsm_name = dsm_layer.name() if dsm_layer is not None else "(DSM not selected)"

        if self.check_rolling_window.isChecked():
            rolling_text = "Rolling window: on, Window Size {0} bin(s), step 1 bin.".format(
                int(self.spin_window_size.value())
            )
        else:
            rolling_text = "Rolling window: off."

        keep = rebuild = new = None
        master_text = ""
        if ids and dsm_layer is not None:
            try:
                subset = ping_layer if is_full_range(model, left, right) else build_subset_layer(
                    ping_layer, ids, "Quick_Summary_Subset"
                )
                sites = self.engine.extract_unique_sites(
                    subset, dem_layer=dsm_layer, persist=False
                )
                plan = self.engine.plan_master_viewshed_sync(
                    sites,
                    dsm_layer,
                    suffix=self._suffix_from_ping(ping_layer),
                    force_rebuild=self.check_force_rebuild.isChecked(),
                )
                keep = len(plan.get("keep") or [])
                rebuild = len(plan.get("rebuild") or [])
                new = len(plan.get("new") or [])
            except Exception as exc:
                master_text = "Masters: plan unavailable ({0}).".format(exc)
        if keep is not None:
            master_text = "Masters: {0} keep · {1} rebuild · {2} new".format(keep, rebuild, new)

        line2_parts = [
            "DSM: {0}".format(dsm_name or "(DSM not selected)"),
            rolling_text,
        ]
        if master_text:
            line2_parts.append(master_text)
        line2 = " | ".join(line2_parts)
        line3_parts = extras + [SELECTION_APPLIES_LINE]
        self.lbl_quick_summary.setText("\n".join([line1, line2, " | ".join(line3_parts)]))

    def _extract_sites(self, ping_layer, dem_layer, suffix, persist=True):
        self.progress_label.setText("Extracting Unique Cell Sites...")
        QgsApplication.processEvents()
        return self.engine.extract_unique_sites(
            ping_layer,
            dem_layer=dem_layer,
            suffix=suffix,
            persist=persist,
        )

    @pyqtSlot()
    def _preview_master_sync(self):
        ping_layer = self._validate_ping()
        if ping_layer is None:
            return
        dem_layer = self._resolve_step2_dsm(ping_layer)
        if dem_layer is None:
            return

        suffix = self._suffix_from_ping(ping_layer)
        self._set_busy(True)
        try:
            analysis_layer, _ids, _full, _unparseable = self._current_selection(ping_layer)
            sites_layer = self._extract_sites(
                analysis_layer, dem_layer, suffix, persist=False
            )
            plan = self.engine.plan_master_viewshed_sync(
                sites_layer,
                dem_layer,
                suffix=suffix,
                force_rebuild=self.check_force_rebuild.isChecked(),
            )
            self.lbl_sync_preview.setText(f"Sync preview: {plan['summary']}")
            self._log(f"Master sync preview: {plan['summary']}")
        except Exception as exc:
            self._log(str(exc), Qgis.Critical)
            QMessageBox.critical(self, "Preview Failed", str(exc))
        finally:
            self.progress_label.setText("")
            self._set_busy(False)

    @pyqtSlot()
    def _run_step2_masters(self):
        ping_layer = self._validate_ping()
        if ping_layer is None:
            return
        dem_layer = self._resolve_step2_dsm(ping_layer)
        if dem_layer is None:
            return

        if self._step2_running:
            QMessageBox.information(
                self,
                "Busy",
                "Master viewshed generation is already running.",
            )
            return

        suffix = self._suffix_from_ping(ping_layer)
        force_rebuild = self.check_force_rebuild.isChecked()

        self._step2_cancel_requested = False
        self._step2_running = True
        self._set_busy(True)
        self.progress_bar.setValue(0)

        try:
            self._step2_enter_busy_ui()
            analysis_layer, _ids, _full, unparseable = self._current_selection(ping_layer)
            if unparseable and analysis_layer is not ping_layer:
                self._log(
                    "{0} ping(s) with unparseable timestamps are excluded from this selection.".format(
                        unparseable
                    )
                )
            self._extract_sites(ping_layer, dem_layer, suffix, persist=True)
            sites_layer = self._extract_sites(
                analysis_layer, dem_layer, suffix, persist=False
            )

            plan = self.engine.plan_master_viewshed_sync(
                sites_layer,
                dem_layer,
                suffix=suffix,
                force_rebuild=force_rebuild,
            )
            self.lbl_sync_preview.setText(f"Sync preview: {plan['summary']}")

            needed = len(plan["rebuild"]) + len(plan["new"])
            if needed == 0 and not force_rebuild:
                self.progress_label.setText("Registering existing Master Viewsheds...")
                self._pulse_dialog_repaint()
                self.engine.sync_master_viewsheds(
                    sites_layer,
                    dem_layer,
                    progress_callback=self._on_progress,
                    suffix=suffix,
                    force_rebuild=False,
                    plan=plan,
                )
                QMessageBox.information(
                    self,
                    "Master Viewsheds Up To Date",
                    f"No generation needed ({plan['summary']}).\n\n"
                    f"Layer group: {GROUP_MASTER_VIEWSHEDS}",
                )
                return

            self._set_busy(True, cancellable=True)
            self.progress_label.setText("Syncing Master Viewsheds…")
            self._step2_plan = plan
            self._step2_state = self.engine.begin_master_viewshed_sync(
                sites_layer,
                dem_layer,
                suffix=suffix,
                force_rebuild=force_rebuild,
                plan=plan,
            )
            self._step2_timer_active = True
            QTimer.singleShot(0, self._step2_build_next)
        except Exception as exc:
            self._log(str(exc), Qgis.Critical)
            QMessageBox.critical(self, "Step 2 Failed", str(exc))
        finally:
            if not self._step2_timer_active:
                self._step2_cleanup()

    def _find_polygon_layers(self, suffix):
        ta_polygons_layer = self.engine.find_unique_layer_by_name(
            "{0}{1}".format(LAYER_TA_POLYGONS, suffix)
        )
        cascade_layer = self.engine.find_unique_layer_by_name(
            "{0}{1}".format(LAYER_CASCADE, suffix)
        )
        return ta_polygons_layer, cascade_layer

    @pyqtSlot()
    def _run_step3_analysis(self):
        ping_layer = self._validate_ping()
        if ping_layer is None:
            return
        dem_layer = self._resolve_step2_dsm(ping_layer)
        if dem_layer is None:
            return

        suffix = self._suffix_from_ping(ping_layer)

        if self._step2_running:
            QMessageBox.information(
                self,
                "Busy",
                "Master viewshed generation is already running.",
            )
            return

        if self._task_is_active(self._raster_task):
            QMessageBox.information(self, "Busy", "Analysis is already running.")
            return

        self._set_busy(True)
        self.progress_bar.setValue(0)

        rolling_window_opts = None
        if self.check_rolling_window.isChecked():
            bin_minutes = ping_layer.customProperty("cell_site_analyser/time_bin_minutes")
            # Step Size control removed: rolling window always steps 1 bin, equal to Time Bin Size, so quick/full windows align.
            rolling_window_opts = {
                "window_size": int(self.spin_window_size.value()),
                "step_size": 1,
                "bin_minutes": int(float(bin_minutes)) if bin_minutes not in (None, "", 0, "0") else 0,
            }

        try:
            analysis_layer, _ids, full_range, unparseable = self._current_selection(ping_layer)
            if unparseable and not full_range:
                self._log(
                    "{0} ping(s) with unparseable timestamps are excluded from this selection.".format(
                        unparseable
                    )
                )
            unique_layer = self._extract_sites(ping_layer, dem_layer, suffix, persist=True)
            selected_sites = self._extract_sites(
                analysis_layer, dem_layer, suffix, persist=False
            )

            self.progress_label.setText("Checking Master Viewsheds...")
            QgsApplication.processEvents()
            self.engine.ensure_master_viewsheds(
                selected_sites,
                dem_layer,
                suffix=suffix,
                auto_update=self.check_auto_update_masters.isChecked(),
                progress_callback=self._on_progress,
            )

            self.progress_label.setText("Building Cascade Polygons...")
            QgsApplication.processEvents()
            self._log(f"Starting cascade polygons with suffix '{suffix}'...")

            self.engine.run_cascade_polygons(
                analysis_layer,
                unique_layer,
                rolling_window=rolling_window_opts,
                progress_callback=self._on_progress,
                suffix=suffix,
            )

            ta_polygons_layer, cascade_layer = self._find_polygon_layers(suffix)
            if not (ta_polygons_layer and cascade_layer):
                QMessageBox.critical(
                    self,
                    "Analysis Failed",
                    "Could not find output polygon layers. Check message log.",
                )
                return

            self.progress_bar.setValue(0)
            self.progress_label.setText("Multiplying and Cropping Viewsheds...")
            QgsApplication.processEvents()
            self._log("Cascade complete. Starting viewshed analysis...")

            success = self.engine.multiply_and_crop_rasters(
                ta_polygons_layer,
                cascade_layer,
                dem_layer,
                progress_callback=self._on_progress,
                suffix=suffix,
            )

            if success:
                QMessageBox.information(
                    self,
                    "Analysis Complete",
                    f"Generated arc polygons and clipped viewsheds "
                    f"using suffix '{suffix}'.\n"
                    f"Cutline geometry repairs: {self.engine.cutline_repair_count}; "
                    f"empty after repair: {self.engine.cutline_empty_after_repair_count}.",
                )
            else:
                QMessageBox.critical(
                    self,
                    "Analysis Failed",
                    "Raster combination failed. Check message log.",
                )

        except Exception as exc:
            self._log(str(exc), Qgis.Critical)
            QMessageBox.critical(self, "Analysis Failed", str(exc))
        finally:
            self.progress_label.setText("")
            self._set_busy(False)
            self.progress_bar.setValue(100)

    @pyqtSlot()
    def _on_raster_finished(self):
        """Legacy task callback — analysis now runs on the main thread."""
        self._take_raster_task()
        self._set_busy(False)

    @pyqtSlot()
    def _on_raster_terminated(self):
        """Legacy task callback — analysis now runs on the main thread."""
        self._take_raster_task()
        self._set_busy(False)
