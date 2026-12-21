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
from .csv_prep_engine import PREPARED_LAYER_NAME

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
        self.setMinimumWidth(540)
        self._build_ui()

    def showEvent(self, event):
        super().showEvent(event)

    def _build_ui(self):
        layout = QVBoxLayout(self)

        input_group = QGroupBox("Input Setup")
        input_layout = QVBoxLayout(input_group)

        dem_row = QHBoxLayout()
        dem_row.addWidget(QLabel("DEM (ground):"))
        self.dem_layer_combo = QgsMapLayerComboBox()
        self.dem_layer_combo.setFilters(QgsMapLayerProxyModel.RasterLayer)
        self.dem_layer_combo.setAllowEmptyLayer(True)
        self.dem_layer_combo.setLayer(None)
        dem_row.addWidget(self.dem_layer_combo, stretch=1)
        input_layout.addLayout(dem_row)

        dsm_row = QHBoxLayout()
        dsm_row.addWidget(QLabel("DSM (roof/surface):"))
        self.dsm_layer_combo = QgsMapLayerComboBox()
        self.dsm_layer_combo.setFilters(QgsMapLayerProxyModel.RasterLayer)
        self.dsm_layer_combo.setAllowEmptyLayer(True)
        self.dsm_layer_combo.setLayer(None)
        dsm_row.addWidget(self.dsm_layer_combo, stretch=1)
        input_layout.addLayout(dsm_row)

        ping_form = QFormLayout()
        self.combo_pings = QgsMapLayerComboBox()
        self.combo_pings.setFilters(QgsMapLayerProxyModel.PointLayer)
        ping_form.addRow("Target Ping Layer:", self.combo_pings)
        input_layout.addLayout(ping_form)

        self.progress_label = QLabel("")
        input_layout.addWidget(self.progress_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")

        progress_row = QHBoxLayout()
        progress_row.addWidget(self.progress_bar, stretch=1)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setToolTip(
            "Stop master viewshed generation after the current tower finishes."
        )
        self.btn_cancel.clicked.connect(self._on_cancel_step2)
        progress_row.addWidget(self.btn_cancel)
        input_layout.addLayout(progress_row)

        layout.addWidget(input_group)

        # --- Step 1 ---
        step1_group = QGroupBox(f"Step 1 — {STEP_PREPARE}")
        step1_layout = QVBoxLayout(step1_group)
        step1_layout.addWidget(
            QLabel(
                f"Import a CSV, map columns, and create '{PREPARED_LAYER_NAME}' (EPSG:4326). "
                f"Outputs go to a scenario folder next to the project file."
            )
        )
        self.btn_step1 = QPushButton(STEP_PREPARE)
        self.btn_step1.clicked.connect(self._open_prepare_cell_site_data)
        step1_layout.addWidget(self.btn_step1)
        layout.addWidget(step1_group)

        # --- Step 2: Master Viewsheds ---
        step2_group = QGroupBox("Step 2 — Master Viewsheds")
        step2_layout = QVBoxLayout(step2_group)
        step2_layout.addWidget(
            QLabel(
                "Extract unique cell sites and sync 360° master viewsheds into a "
                "shared project folder (Master Viewshed) — not per scenario. "
                "Reuses existing rasters when coverage is still adequate."
            )
        )
        self.lbl_sync_preview = QLabel("Sync preview: (run to plan)")
        self.lbl_sync_preview.setWordWrap(True)
        step2_layout.addWidget(self.lbl_sync_preview)

        self.check_force_rebuild = QCheckBox("Force rebuild all master viewsheds")
        step2_layout.addWidget(self.check_force_rebuild)

        btn_row = QHBoxLayout()
        self.btn_preview_sync = QPushButton("Preview Sync")
        self.btn_preview_sync.clicked.connect(self._preview_master_sync)
        btn_row.addWidget(self.btn_preview_sync)
        self.btn_step2 = QPushButton("Generate / Update Master Viewsheds")
        self.btn_step2.clicked.connect(self._run_step2_masters)
        btn_row.addWidget(self.btn_step2, stretch=1)
        step2_layout.addLayout(btn_row)
        layout.addWidget(step2_group)

        # --- Step 3: Analysis ---
        step3_group = QGroupBox("Step 3 — Analysis")
        step3_layout = QVBoxLayout(step3_group)
        step3_layout.addWidget(
            QLabel(
                "Build TA / cascade polygons and clip-combine master viewsheds. "
                "Does not regenerate masters unless auto-update is enabled."
            )
        )

        self.check_rolling_window = QCheckBox(
            "Apply rolling time window across sequential time bins"
        )
        self.check_rolling_window.toggled.connect(self._on_rolling_toggled)
        step3_layout.addWidget(self.check_rolling_window)

        self.rolling_options = QWidget()
        rolling_form = QFormLayout(self.rolling_options)
        rolling_form.setContentsMargins(20, 0, 0, 0)
        self.spin_window_size = QDoubleSpinBox()
        self.spin_window_size.setDecimals(0)
        self.spin_window_size.setRange(1, 100)
        self.spin_window_size.setValue(3)
        self.spin_window_size.setSuffix(" bin(s)")
        rolling_form.addRow("Window Size:", self.spin_window_size)
        self.spin_step_size = QDoubleSpinBox()
        self.spin_step_size.setDecimals(0)
        self.spin_step_size.setRange(1, 100)
        self.spin_step_size.setValue(1)
        self.spin_step_size.setSuffix(" bin(s) forward")
        rolling_form.addRow("Step Size:", self.spin_step_size)
        step3_layout.addWidget(self.rolling_options)
        self.rolling_options.setVisible(False)

        self.check_auto_update_masters = QCheckBox(
            "Auto-update masters if needed before analysis"
        )
        step3_layout.addWidget(self.check_auto_update_masters)

        self.btn_step3 = QPushButton("Run Analysis")
        self.btn_step3.clicked.connect(self._run_step3_analysis)
        step3_layout.addWidget(self.btn_step3)
        layout.addWidget(step3_group)

        layout.addStretch()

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

    def _extract_sites(self, ping_layer, dem_layer, suffix):
        self.progress_label.setText("Extracting Unique Cell Sites...")
        QgsApplication.processEvents()
        return self.engine.extract_unique_sites(
            ping_layer,
            dem_layer=dem_layer,
            suffix=suffix,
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
            sites_layer = self._extract_sites(ping_layer, dem_layer, suffix)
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
            sites_layer = self._extract_sites(ping_layer, dem_layer, suffix)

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
        ta_polygons_layer = None
        cascade_layer = None
        for layer in QgsProject.instance().mapLayers().values():
            name = layer.name()
            if name.startswith(LAYER_TA_POLYGONS) and name.endswith(suffix):
                ta_polygons_layer = layer
            if name.startswith(LAYER_CASCADE) and name.endswith(suffix):
                cascade_layer = layer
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
            rolling_window_opts = {
                "window_size": int(self.spin_window_size.value()),
                "step_size": int(self.spin_step_size.value()),
                "bin_minutes": int(float(bin_minutes)) if bin_minutes not in (None, "", 0, "0") else 0,
            }

        try:
            sites_layer = self._extract_sites(ping_layer, dem_layer, suffix)

            self.progress_label.setText("Checking Master Viewsheds...")
            QgsApplication.processEvents()
            self.engine.ensure_master_viewsheds(
                sites_layer,
                dem_layer,
                suffix=suffix,
                auto_update=self.check_auto_update_masters.isChecked(),
                progress_callback=self._on_progress,
            )

            self.progress_label.setText("Building Cascade Polygons...")
            QgsApplication.processEvents()
            self._log(f"Starting cascade polygons with suffix '{suffix}'...")

            self.engine.run_cascade_polygons(
                ping_layer,
                sites_layer,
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
                    f"using suffix '{suffix}'.",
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
