# -*- coding: utf-8 -*-
"""Synthetic tests for the simplified Quick Time Window design."""

from __future__ import print_function

import hashlib
import json
import os
import sys
import tempfile
import time
import traceback

import numpy as np
from osgeo import gdal, osr

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PARENT_DIR = os.path.dirname(PLUGIN_DIR)
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)

from qgis.core import (  # noqa: E402
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QPoint, QVariant  # noqa: E402
from qgis.PyQt.QtWidgets import (  # noqa: E402
    QCheckBox,
    QGroupBox,
    QLabel,
    QPushButton,
    QScrollArea,
    QTabWidget,
)

RESULTS = []
VA_AVAILABLE = False


def record(number, name, passed, detail=""):
    status = "PASS" if passed else "FAIL"
    RESULTS.append((number, name, passed, detail))
    line = "TEST {0}: {1} — {2}".format(number, status, name)
    if detail:
        line += " | " + detail
    print(line)


def _import_plugin():
    plugins_dir = os.path.join(
        os.environ.get("QGIS_PREFIX_PATH", r"C:\Program Files\QGIS 3.34.7\apps\qgis-ltr"),
        "python",
        "plugins",
    )
    if plugins_dir not in sys.path:
        sys.path.insert(0, plugins_dir)
    from processing.core.Processing import Processing

    Processing.initialize()
    global VA_AVAILABLE
    try:
        import processing

        VA_AVAILABLE = processing.algorithmById("visibility:viewshed") is not None
    except Exception:
        VA_AVAILABLE = False


class DummyIface(object):
    def mapCanvas(self):
        raise RuntimeError("no canvas")

    def layerTreeView(self):
        return None


def write_raster(path, value, epsg, origin, pixel, size, nodata=None, dtype=None):
    driver = gdal.GetDriverByName("GTiff")
    gdal_type = dtype if dtype is not None else gdal.GDT_Float64
    dataset = driver.Create(path, size, size, 1, gdal_type)
    dataset.SetGeoTransform([origin[0], pixel, 0.0, origin[1], 0.0, -pixel])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    dataset.SetProjection(srs.ExportToWkt())
    band = dataset.GetRasterBand(1)
    fill = nodata if nodata is not None else value
    np_dtype = np.float64 if gdal_type == gdal.GDT_Float64 else np.uint8
    array = np.full((size, size), value, dtype=np_dtype)
    band.WriteArray(array)
    if nodata is not None:
        band.SetNoDataValue(float(nodata))
    dataset.FlushCache()
    dataset = None


def file_digest(path):
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        hasher.update(handle.read())
    return hasher.hexdigest()


def count_named(name):
    return len(QgsProject.instance().mapLayersByName(name))


def group_count(name):
    found = []

    def walk(node):
        for child in node.children():
            if hasattr(child, "children") and not hasattr(child, "layer"):
                if child.name() == name:
                    found.append(child)
                walk(child)

    walk(QgsProject.instance().layerTreeRoot())
    return len(found)


def list_project_files(root):
    files = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            files.append(os.path.join(dirpath, filename))
    return files


class Harness(object):
    def __init__(self, workdir):
        self.workdir = workdir
        self.project_path = os.path.join(workdir, "qtw_test.qgs")
        project = QgsProject.instance()
        project.clear()
        project.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        if not project.write(self.project_path):
            raise RuntimeError("Could not save test project")
        from cell_site_data_analyser.csv_prep_engine import CsvPrepEngine
        from cell_site_data_analyser.logic_engine import TAArcViewshedEngine

        self.prep = CsvPrepEngine()
        self.engine = TAArcViewshedEngine(None)
        # Step 2/3 masters and DSM use EPSG:2326. Cover the test sites with a wide raster.
        self.dem = self._raster("dem.tif", 10.0, 2326, (830000, 825000), 50, 200)
        self.dsm = self._raster("dsm.tif", 12.0, 2326, (830000, 825000), 50, 200)

    def _raster(self, name, value, epsg, origin, pixel, size):
        path = os.path.join(self.workdir, name)
        write_raster(path, value, epsg, origin, pixel, size)
        layer = QgsRasterLayer(path, name)
        if not layer.isValid():
            raise RuntimeError("Invalid raster: " + path)
        QgsProject.instance().addMapLayer(layer, False)
        return layer

    def source_layer(self, rows):
        layer = QgsVectorLayer("Point?crs=EPSG:4326", "source_pings", "memory")
        provider = layer.dataProvider()
        provider.addAttributes(
            [
                QgsField("Cell_Site", QVariant.String),
                QgsField("Min of minD", QVariant.String),
                QgsField("Max of maxD", QVariant.String),
                QgsField("Start_Azimuth", QVariant.String),
                QgsField("End_Azimuth", QVariant.String),
                QgsField("Height", QVariant.String),
                QgsField("Timestamp", QVariant.String),
                QgsField("Longitude", QVariant.String),
                QgsField("Latitude", QVariant.String),
            ]
        )
        layer.updateFields()
        features = []
        for row in rows:
            feat = QgsFeature(layer.fields())
            lon = row.get("lon", 114.15)
            lat = row.get("lat", 22.28)
            feat.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(lon, lat)))
            feat.setAttributes(
                [
                    row.get("site", "SITE_A"),
                    row.get("min_r", "0"),
                    row.get("max_r", "200"),
                    row.get("start_az", "0"),
                    row.get("end_az", "90"),
                    row.get("height", "10"),
                    row.get("timestamp", "2026-12-14 10:00:00"),
                    str(lon),
                    str(lat),
                ]
            )
            features.append(feat)
        provider.addFeatures(features)
        layer.updateExtents()
        QgsProject.instance().addMapLayer(layer, False)
        return layer

    def mapping(self):
        from cell_site_data_analyser.csv_prep_engine import NONE_CHOICE

        return {
            "tower": "Cell_Site",
            "min_r": "Min of minD",
            "max_r": "Max of maxD",
            "start_az": "Start_Azimuth",
            "end_az": "End_Azimuth",
            "azimuth": NONE_CHOICE,
            "timestamp": "Timestamp",
            "observer_h": "Height",
            "x": "Longitude",
            "y": "Latitude",
        }

    def prepare(self, rows, suffix, bin_minutes=5):
        source = self.source_layer(rows)
        return self.prep.prepare_layer(
            source,
            self.mapping(),
            dem_layer=self.dem,
            dsm_layer=self.dsm,
            time_bin_minutes=bin_minutes,
            suffix=suffix,
        )

    def hk_point(self, lon=114.15, lat=22.28):
        transform = QgsCoordinateTransform(
            QgsCoordinateReferenceSystem("EPSG:4326"),
            QgsCoordinateReferenceSystem("EPSG:2326"),
            QgsProject.instance(),
        )
        return transform.transform(QgsPointXY(lon, lat))

    def plant_master(self, tower, lon=114.15, lat=22.28, epsg=2326, half=2500, pixel=10):
        point = self.hk_point(lon, lat)
        origin = (point.x() - half, point.y() + half)
        size = int((half * 2) / pixel)
        folder = os.path.join(self.workdir, "Master Viewshed")
        os.makedirs(folder, exist_ok=True)
        stem = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in tower)
        path = os.path.join(folder, "{0}_viewshed.tif".format(stem))
        write_raster(path, 1, epsg, origin, pixel, size, nodata=255, dtype=gdal.GDT_Byte)
        self.engine.master_viewshed_paths[tower.upper()] = path
        return path

    def run_analysis(self, ping_layer, suffix, rolling=None, selected_ids=None, full_layer=None):
        from cell_site_data_analyser.quick_time_window import build_subset_layer

        full_layer = full_layer if full_layer is not None else ping_layer
        analysis_layer = ping_layer
        if selected_ids is not None:
            analysis_layer = build_subset_layer(full_layer, selected_ids, full_layer.name())
        unique = self.engine.extract_unique_sites(
            full_layer, dem_layer=self.dsm, suffix=suffix, persist=True
        )
        self.engine.extract_unique_sites(
            analysis_layer, dem_layer=self.dsm, suffix=suffix, persist=False
        )
        self.engine.run_cascade_polygons(
            analysis_layer, unique, rolling_window=rolling, suffix=suffix
        )
        ta = self.engine.find_unique_layer_by_name("Cell Site Arcs{0}".format(suffix))
        cascade = self.engine.find_unique_layer_by_name(
            "Overlapped Cell Site Arcs{0}".format(suffix)
        )
        ok = self.engine.multiply_and_crop_rasters(ta, cascade, self.dsm, suffix=suffix)
        return ok, unique, ta, cascade


def two_site_rows():
    rows = []
    for minute in range(0, 120, 5):
        hour = 10 + (minute // 60)
        mins = minute % 60
        stamp = "2026-12-14 {0:02d}:{1:02d}:15".format(hour, mins)
        site = "SITE_A" if minute < 60 else "SITE_B"
        lon = 114.15 if site == "SITE_A" else 114.16
        rows.append({"site": site, "timestamp": stamp, "lon": lon, "lat": 22.28})
    rows.append(
        {"site": "SITE_A", "timestamp": "not-a-time", "lon": 114.15, "lat": 22.28}
    )
    return rows


def run_tests():
    QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX_PATH", ""), True)
    app = QgsApplication([], True)
    app.initQgis()
    _import_plugin()

    from cell_site_data_analyser.csv_prep_engine import (
        TIME_BIN_SIZE_ERROR,
        validate_time_bin_minutes,
    )
    from cell_site_data_analyser.logic_engine import TAArcViewshedEngine
    from cell_site_data_analyser.quick_time_window import (
        QUICK_HELP_TEXT,
        build_timeline_model,
        clamp_handles,
        is_full_range,
        selected_feature_ids,
        snap_handle_index,
    )
    from cell_site_data_analyser.ui_dialog import TAArcViewshedDialog

    workdir = tempfile.mkdtemp(prefix="csa_qtw_")
    harness = Harness(workdir)

    try:
        before_layers = set(QgsProject.instance().mapLayers().keys())
        stopped = []
        for bad in (7, 90):
            try:
                validate_time_bin_minutes(bad)
                stopped.append(False)
            except ValueError as exc:
                stopped.append(str(exc) == TIME_BIN_SIZE_ERROR)
            try:
                harness.prepare(
                    [{"timestamp": "2026-12-14 10:00:00"}],
                    "_bad{0}".format(bad),
                    bin_minutes=bad,
                )
                stopped.append(False)
            except ValueError as exc:
                stopped.append(str(exc) == TIME_BIN_SIZE_ERROR)
        after_layers = set(QgsProject.instance().mapLayers().keys())
        prepared_created = False
        for lid in after_layers - before_layers:
            layer = QgsProject.instance().mapLayer(lid)
            if layer is not None and layer.name().startswith("Prepared_Ping_Layer_bad"):
                prepared_created = True
        record(
            1,
            "Time Bin Size 7 and 90 stop Step 1 and prepare nothing",
            all(stopped) and not prepared_created,
            "stopped={0}; prepared_created={1}".format(stopped, prepared_created),
        )

        rows = two_site_rows()
        prepared = harness.prepare(rows, "_qtw", bin_minutes=5)
        ranges_raw = prepared.customProperty("cell_site_analyser/bin_actual_ping_ranges")
        record(
            2,
            "Step 1 stores cell_site_analyser/bin_actual_ping_ranges",
            bool(ranges_raw) and "2026-12-14 10:00" in str(ranges_raw),
            str(ranges_raw)[:120],
        )

        dialog = TAArcViewshedDialog(DummyIface())
        dialog.combo_pings.setLayer(prepared)
        dialog._on_ping_layer_changed(prepared)
        buttons = [btn.text() for btn in dialog.findChildren(QPushButton)]
        left, right = dialog.timeline.handles()
        model = dialog._quick_model
        record(
            3,
            "Dragger is selection only; no Run Quick Time Window button; default is full range",
            "Run Quick Time Window" not in buttons
            and model is not None
            and is_full_range(model, left, right)
            and left == 0
            and right == len(model["bins"]),
            "handles={0},{1}; bins={2}".format(
                left, right, 0 if model is None else len(model["bins"])
            ),
        )

        snapped = snap_handle_index(1.4, len(model["bins"]), is_right=False)
        crossed = clamp_handles(5, 5, len(model["bins"]))
        dialog.timeline.set_handles(3, 3)
        after_cross = dialog.timeline.handles()
        record(
            4,
            "Handles snap to bins, keep at least one bin, and cannot cross",
            snapped == 1
            and crossed[1] > crossed[0]
            and after_cross[1] > after_cross[0]
            and (after_cross[1] - after_cross[0]) >= 1,
            "snap={0}; clamp={1}; after={2}".format(snapped, crossed, after_cross),
        )

        expected = {
            "Last ping": (len(model["bins"]) - 1, len(model["bins"])),
            "Last 10 min": (max(0, len(model["bins"]) - 2), len(model["bins"])),
            "Last 30 min": (max(0, len(model["bins"]) - 6), len(model["bins"])),
            "Last 60 min": (max(0, len(model["bins"]) - 12), len(model["bins"])),
            "Full analysis": (0, len(model["bins"])),
        }
        button_ok = True
        details = []
        for name, want in expected.items():
            dialog._apply_quick_button(name)
            got = dialog.timeline.handles()
            details.append("{0}={1}".format(name, got))
            if got != want:
                button_ok = False
        record(
            5,
            "Each quick button moves handles the right number of bins; Full analysis resets",
            button_ok,
            "; ".join(details),
        )

        before_files = set(list_project_files(workdir))
        before_layer_ids = set(QgsProject.instance().mapLayers().keys())
        master_dir = os.path.join(workdir, "Master Viewshed")
        master_existed = os.path.isdir(master_dir)
        dialog._apply_quick_button("Last 60 min")
        dialog._refresh_quick_summary()
        summary = dialog.lbl_quick_summary.text()
        after_files = set(list_project_files(workdir))
        after_layer_ids = set(QgsProject.instance().mapLayers().keys())
        record(
            6,
            "Live summary updates on drag/button and creates no masters, layers, files, or folders",
            "Selection applies to Step 2 and Step 3." in summary
            and "Ping count:" in summary
            and after_files == before_files
            and after_layer_ids == before_layer_ids
            and os.path.isdir(master_dir) == master_existed,
            summary.replace("\n", " | ")[:240],
        )

        dialog._apply_quick_button("Last 60 min")
        kept_before = dialog.timeline.handles()
        dummy = QgsVectorLayer("Point?crs=EPSG:4326", "step2_side_effect", "memory")
        QgsProject.instance().addMapLayer(dummy, False)
        dialog._set_busy(True)
        dialog._set_busy(False)
        dialog._on_ping_layer_changed(prepared)
        kept_after = dialog.timeline.handles()
        record(
            34,
            "Time Window selection stays the same after Step 2 layer refresh",
            kept_before == kept_after
            and kept_after != (0, len(model["bins"]))
            and "Ping count:" in dialog.lbl_quick_summary.text(),
            "before={0}; after={1}".format(kept_before, kept_after),
        )

        dialog._apply_quick_button("Last 60 min")
        analysis_layer, ids, full, unparseable = dialog._current_selection(prepared)
        selected_sites = harness.engine.extract_unique_sites(
            analysis_layer, dem_layer=harness.dsm, suffix="_qtw", persist=False
        )
        selected_names = sorted(
            {str(feat["Cell_Site"]) for feat in selected_sites.getFeatures()}
        )
        unique_full = harness.engine.extract_unique_sites(
            prepared, dem_layer=harness.dsm, suffix="_qtw", persist=True
        )
        unique_names = sorted(
            {str(feat["Cell_Site"]) for feat in unique_full.getFeatures()}
        )
        plan = harness.engine.plan_master_viewshed_sync(
            selected_sites, harness.dsm, suffix="_qtw"
        )
        plan_towers = sorted(
            [item["tower"] for item in (plan["keep"] + plan["rebuild"] + plan["new"])]
        )
        record(
            7,
            "Step 2 plans masters only for sites in the selected bins; Unique_Cell_Sites not shrunk",
            (not full)
            and selected_names == ["SITE_B"]
            and unique_names == ["SITE_A", "SITE_B"]
            and plan_towers == ["SITE_B"]
            and unique_full.featureCount() == 2,
            "selected={0}; unique={1}; plan={2}; unparseable={3}; VA={4}".format(
                selected_names, unique_names, plan_towers, unparseable, VA_AVAILABLE
            ),
        )

        empty_rows = [
            {"site": "SITE_A", "timestamp": "2026-12-14 10:00:10"},
            {"site": "SITE_A", "timestamp": "2026-12-14 10:20:10"},
        ]
        empty_layer = harness.prepare(empty_rows, "_empty", bin_minutes=5)
        empty_model = build_timeline_model(empty_layer)
        gap_index = None
        for index, bin_start in enumerate(empty_model["bins"]):
            if not empty_model["features_by_bin"].get(bin_start):
                gap_index = index
                break
        empty_stopped = False
        empty_detail = "no gap bin"
        if gap_index is not None:
            dialog.combo_pings.setLayer(empty_layer)
            dialog._on_ping_layer_changed(empty_layer)
            dialog.timeline.set_handles(gap_index, gap_index + 1)
            before = set(QgsProject.instance().mapLayers().keys())
            try:
                dialog._current_selection(empty_layer)
            except ValueError as exc:
                empty_stopped = "no pings" in str(exc).lower()
                empty_detail = str(exc)
            gap_ids = selected_feature_ids(empty_model, gap_index, gap_index + 1)
            if gap_ids:
                empty_stopped = False
                empty_detail += " | gap still had features"
            after = set(QgsProject.instance().mapLayers().keys())
            created = []
            for lid in after - before:
                layer = QgsProject.instance().mapLayer(lid)
                if layer is not None:
                    created.append(layer.name())
            empty_stopped = empty_stopped and not created
        record(
            8,
            "Empty selected bins stop Step 2 and Step 3 and create nothing",
            empty_stopped,
            empty_detail,
        )

        dialog.combo_pings.setLayer(prepared)
        dialog._on_ping_layer_changed(prepared)
        path_a = harness.plant_master("SITE_A", lon=114.15)
        path_b = harness.plant_master("SITE_B", lon=114.16)
        digest_a = file_digest(path_a)
        digest_b = file_digest(path_b)
        mtime_a = os.path.getmtime(path_a)
        mtime_b = os.path.getmtime(path_b)

        dialog._apply_quick_button("Last 60 min")
        _layer, quick_ids, _full, _unp = dialog._current_selection(prepared)
        ok_quick, unique_quick, ta_quick, cascade_quick = harness.run_analysis(
            prepared, "_qtw", selected_ids=quick_ids, full_layer=prepared
        )
        record(
            9,
            "Quick Last 60 min analysis with planted masters completes",
            bool(ok_quick) and unique_quick.featureCount() == 2,
            "ok={0}; unique={1}; VA installed={2}".format(
                ok_quick, unique_quick.featureCount(), VA_AVAILABLE
            ),
        )

        time.sleep(1.1)
        dialog._apply_quick_button("Full analysis")
        ok_full, unique_full2, ta_full, cascade_full = harness.run_analysis(
            prepared, "_qtw"
        )
        counts = {
            "Cell Site Arcs": count_named("Cell Site Arcs_qtw"),
            "Overlapped": count_named("Overlapped Cell Site Arcs_qtw"),
            "Viewshed arcs": group_count("Viewshed arcs_qtw"),
            "Combined": group_count("Combined Viewshed_qtw"),
        }
        reused = (
            file_digest(path_a) == digest_a
            and file_digest(path_b) == digest_b
            and os.path.getmtime(path_a) == mtime_a
            and os.path.getmtime(path_b) == mtime_b
        )
        record(
            10,
            "Full analysis replaces quick results completely; masters reused",
            bool(ok_full)
            and counts["Cell Site Arcs"] == 1
            and counts["Overlapped"] == 1
            and counts["Viewshed arcs"] == 1
            and counts["Combined"] == 1
            and reused
            and unique_full2.featureCount() == 2,
            "counts={0}; reused={1}; planted masters used because VA installed={2}".format(
                counts, reused, VA_AVAILABLE
            ),
        )

        ta_count = ta_full.featureCount()
        cascade_count = cascade_full.featureCount()
        ok_rerun, _u, ta_rerun, cascade_rerun = harness.run_analysis(prepared, "_qtw")
        record(
            11,
            "Exact re-run replaces results with identical counts and no duplicates",
            bool(ok_rerun)
            and ta_rerun.featureCount() == ta_count
            and cascade_rerun.featureCount() == cascade_count
            and count_named("Cell Site Arcs_qtw") == 1
            and group_count("Viewshed arcs_qtw") == 1
            and group_count("Combined Viewshed_qtw") == 1,
            "ta {0}->{1}; cascade {2}->{3}".format(
                ta_count,
                ta_rerun.featureCount(),
                cascade_count,
                cascade_rerun.featureCount(),
            ),
        )

        rolling = {"window_size": 3, "step_size": 9, "bin_minutes": 5}
        ok_roll, _u, ta_roll, _c = harness.run_analysis(
            prepared, "_qtw", rolling=rolling
        )
        record(
            12,
            "Window Size change then Run Analysis replaces results; old Step Size ignored",
            bool(ok_roll)
            and count_named("Cell Site Arcs_qtw") == 1
            and ta_roll.featureCount() != ta_count,
            "rolling ta count={0}; previous={1}".format(ta_roll.featureCount(), ta_count),
        )

        has_step_control = hasattr(dialog, "spin_step_size")
        comment = (
            "# Step Size control removed: rolling window always steps 1 bin, "
            "equal to Time Bin Size, so quick/full windows align."
        )
        ui_text = open(os.path.join(PLUGIN_DIR, "ui_dialog.py"), encoding="utf-8").read()
        engine_text = open(
            os.path.join(PLUGIN_DIR, "logic_engine.py"), encoding="utf-8"
        ).read()
        manual = open(os.path.join(PLUGIN_DIR, "USER_MANUAL.md"), encoding="utf-8").read()
        readme = open(os.path.join(PLUGIN_DIR, "README.md"), encoding="utf-8").read()
        dialog.combo_pings.setLayer(prepared)
        dialog._on_ping_layer_changed(prepared)
        label_5 = dialog.lbl_rolling_step.text()
        prepared_1 = harness.prepare(rows, "_bin1", bin_minutes=1)
        dialog.combo_pings.setLayer(prepared_1)
        dialog._on_ping_layer_changed(prepared_1)
        label_1 = dialog.lbl_rolling_step.text()
        record(
            13,
            "No Step Size control; rolling labels step 1 bin; comment present; docs have no Step Size",
            (not has_step_control)
            and "steps 1 bin" in label_5
            and "5 min" in label_5
            and "steps 1 bin" in label_1
            and "1 min" in label_1
            and comment in ui_text
            and comment in engine_text
            and "Step Size" not in manual
            and "Step Size" not in readme,
            "label5={0}; label1={1}".format(label_5, label_1),
        )

        old_layer = harness.prepare(rows, "_old7", bin_minutes=5)
        old_layer.setCustomProperty("cell_site_analyser/time_bin_minutes", 7)
        dialog.combo_pings.setLayer(old_layer)
        dialog._on_ping_layer_changed(old_layer)
        analysis_layer, ids, full, _unp = dialog._current_selection(old_layer)
        record(
            14,
            "Old prepared layer with bin size 7 disables the dragger; full-range run drops no pings",
            dialog._quick_force_full
            and full
            and analysis_layer is old_layer
            and analysis_layer.featureCount() == old_layer.featureCount(),
            "force_full={0}; pings={1}".format(
                dialog._quick_force_full, analysis_layer.featureCount()
            ),
        )

        root = QgsProject.instance().layerTreeRoot()
        nest = root.addGroup("User Nested Folder")
        existing = harness.engine.find_unique_group_by_name("Viewshed arcs_qtw")
        if existing is not None:
            cloned = existing.clone()
            nest.insertChildNode(0, cloned)
            existing.parent().removeChildNode(existing)
        ok_nested, _u, _ta, _c = harness.run_analysis(prepared, "_qtw")
        nested_group = harness.engine.find_unique_group_by_name("Viewshed arcs_qtw")
        nested_parent = nested_group.parent().name() if nested_group is not None else ""
        record(
            15,
            "Nested scenario groups are reused in place; no duplicate top-level groups",
            bool(ok_nested)
            and group_count("Viewshed arcs_qtw") == 1
            and nested_parent == "User Nested Folder",
            "parent={0}; count={1}".format(
                nested_parent, group_count("Viewshed arcs_qtw")
            ),
        )

        gpkg = None
        for dirpath, _d, filenames in os.walk(workdir):
            for filename in filenames:
                if filename == "Cell Site Arcs_qtw.gpkg":
                    gpkg = os.path.join(dirpath, filename)
        original_bytes = open(gpkg, "rb").read()
        layer = harness.engine.find_unique_layer_by_name("Cell Site Arcs_qtw")
        source_before = layer.source() if layer is not None else ""
        lock_handle = open(gpkg, "r+b")
        locked_error = ""
        try:
            harness.run_analysis(prepared, "_qtw")
        except Exception as exc:
            locked_error = str(exc)
        finally:
            lock_handle.close()
        after_bytes = open(gpkg, "rb").read()
        upd_files = [
            path
            for path in list_project_files(workdir)
            if "_upd" in os.path.basename(path).lower()
        ]
        layer_after = harness.engine.find_unique_layer_by_name("Cell Site Arcs_qtw")
        source_after = layer_after.source() if layer_after is not None else source_before
        expected_tail = (
            "It may be locked or open in another program. "
            "Close anything using it and press Run Analysis again."
        )
        locked_path_ok = False
        if locked_error.startswith("Cannot write ") and expected_tail in locked_error:
            written_path = locked_error[len("Cannot write ") :].split(". It may be locked", 1)[0]
            locked_path_ok = os.path.normpath(written_path) == os.path.normpath(gpkg)
        record(
            16,
            "Locked GeoPackage stops with the exact error; bytes, source, and no _upd file",
            locked_path_ok
            and after_bytes == original_bytes
            and not upd_files
            and os.path.normpath(source_after.split("|")[0])
            == os.path.normpath(source_before.split("|")[0]),
            "error={0}; upd={1}".format(locked_error, upd_files),
        )

        def fail_case(mutate):
            harness.engine.master_viewshed_paths = {}
            path = harness.plant_master("SITE_A", lon=114.15)
            harness.plant_master("SITE_B", lon=114.16)
            mutate(path)
            try:
                harness.run_analysis(prepared, "_fail")
                return False, "run succeeded"
            except Exception as exc:
                text = str(exc)
                ok = (
                    "failed at site" in text
                    and "SITE_A" in text
                    and path in text
                    and "GDAL:" in text
                )
                return ok, text

        def corrupt(path):
            with open(path, "wb") as handle:
                handle.write(b"not-a-tiff")

        def missing(path):
            os.remove(path)
            harness.engine.master_viewshed_paths["SITE_A"] = path

        def wrong_crs(path):
            write_raster(
                path,
                1,
                4326,
                (114.14, 22.29),
                0.001,
                40,
                nodata=255,
                dtype=gdal.GDT_Byte,
            )

        def wrong_extent(path):
            write_raster(
                path,
                1,
                2326,
                (800000, 800000),
                10,
                5,
                nodata=255,
                dtype=gdal.GDT_Byte,
            )

        ok_corrupt, detail_corrupt = fail_case(corrupt)
        record(
            17,
            "Corrupt/truncated master TIFF stops Run Analysis loudly",
            ok_corrupt,
            detail_corrupt[:240],
        )
        ok_missing, detail_missing = fail_case(missing)
        record(
            18,
            "Missing master file stops Run Analysis loudly",
            ok_missing,
            detail_missing[:240],
        )
        ok_crs, detail_crs = fail_case(wrong_crs)
        record(
            19,
            "Master with wrong CRS stops Run Analysis loudly",
            ok_crs,
            detail_crs[:240],
        )
        ok_ext, detail_ext = fail_case(wrong_extent)
        record(
            20,
            "Master extent not covering the arc stops Run Analysis loudly",
            ok_ext,
            detail_ext[:240],
        )

        engine = harness.engine
        engine.master_viewshed_paths = {}
        harness.plant_master("SITE_A", lon=114.15)
        engine.dem_layer = harness.dsm
        empty_feat = QgsFeature()
        empty_feat.setGeometry(QgsGeometry())
        empty_ok = False
        empty_msg = ""
        try:
            engine._compute_clipped_viewshed_binary(
                empty_feat,
                "ta",
                1,
                ["SITE_A"],
                ["SITE_A"],
                workdir,
                "2026-12-14 10_00",
                "SITE_A",
            )
        except Exception as exc:
            empty_msg = str(exc)
            empty_ok = "SITE_A" in empty_msg and "GDAL:" in empty_msg
        record(
            21,
            "Empty cutline mask is caught and never silently skipped",
            empty_ok,
            empty_msg[:240],
        )

        point = harness.hk_point()
        multi = QgsGeometry.fromWkt(
            "MULTIPOLYGON((({0} {1}, {2} {1}, {2} {3}, {0} {3}, {0} {1})),"
            "(({4} {5}, {6} {5}, {6} {7}, {4} {7}, {4} {5})))".format(
                point.x() - 40,
                point.y() - 40,
                point.x() - 10,
                point.y() - 10,
                point.x() + 10,
                point.y() + 10,
                point.x() + 40,
                point.y() + 40,
            )
        )
        multi_layer = QgsVectorLayer("MultiPolygon?crs=EPSG:2326", "multi", "memory")
        provider = multi_layer.dataProvider()
        provider.addAttributes(
            [
                QgsField("Participating_Towers", QVariant.String),
                QgsField("Timestamp", QVariant.String),
            ]
        )
        multi_layer.updateFields()
        multi_feat = QgsFeature(multi_layer.fields())
        multi_feat.setGeometry(multi)
        multi_feat.setAttributes(["SITE_A", "2026-12-14 10:00:00"])
        provider.addFeature(multi_feat)
        multi_feat = next(multi_layer.getFeatures())
        multi_ok = False
        multi_msg = ""
        try:
            computed = engine._compute_clipped_viewshed_binary(
                multi_feat,
                "cascade",
                1,
                ["SITE_A"],
                ["SITE_A"],
                workdir,
                "2026-12-14 10_00",
                "SITE_A",
            )
            multi_ok = computed is not None and computed["binary"].size > 0
            multi_msg = "cells={0}".format(computed["binary"].size)
        except Exception as exc:
            multi_msg = str(exc)
        record(
            22,
            "MultiPolygon cascade pocket writes a non-empty mask and crops",
            multi_ok,
            multi_msg,
        )

        crop_dir = tempfile.mkdtemp(prefix="csa_crop_")
        crop_master = os.path.join(crop_dir, "SITE_A_viewshed.tif")
        write_raster(
            crop_master,
            1,
            2326,
            (836000, 820800),
            10,
            80,
            nodata=255,
            dtype=gdal.GDT_Byte,
        )
        ds = gdal.Open(crop_master, gdal.GA_Update)
        band = ds.GetRasterBand(1)
        arr = np.ones((80, 80), dtype=np.uint8)
        arr[0:10, :] = 0
        band.WriteArray(arr)
        band.SetNoDataValue(255)
        ds.FlushCache()
        ds = None
        crop_engine = TAArcViewshedEngine(None)
        crop_engine.master_viewshed_paths = {"SITE_A": crop_master}

        class Dummy(object):
            def crs(self):
                return QgsCoordinateReferenceSystem("EPSG:2326")

        crop_engine.dem_layer = Dummy()
        crop_layer = QgsVectorLayer("Polygon?crs=EPSG:2326", "arc", "memory")
        crop_provider = crop_layer.dataProvider()
        crop_provider.addAttributes(
            [
                QgsField("Cell_Site", QVariant.String),
                QgsField("Timestamp", QVariant.String),
            ]
        )
        crop_layer.updateFields()
        crop_feat = QgsFeature(crop_layer.fields())
        crop_feat.setGeometry(
            QgsGeometry.fromWkt(
                "POLYGON((836200 820400, 836400 820400, 836400 820600, "
                "836200 820600, 836200 820400))"
            )
        )
        crop_feat.setAttributes(["SITE_A", "2026-12-14 21:39:00"])
        crop_provider.addFeature(crop_feat)
        crop_feat = next(crop_layer.getFeatures())
        computed = crop_engine._compute_clipped_viewshed_binary(
            crop_feat, "ta", "1", ["SITE_A"], ["SITE_A"], crop_dir
        )
        baseline = {
            "shape": [20, 20],
            "visible": 400,
            "cells": 400,
            "nodata": 255.0,
            "geotransform": [836200.0, 10.0, 0.0, 820600.0, 0.0, -10.0],
            "digest": "0079d2325677ad3cfaaddbfbdb147eb14846330f2d791fe64f9d9480cb97a798",
        }
        got = {
            "shape": list(computed["binary"].shape),
            "visible": int(computed["binary"].sum()),
            "cells": int(computed["binary"].size),
            "nodata": computed["meta"]["nodata"],
            "geotransform": list(computed["meta"]["geotransform"]),
            "digest": computed["digest"],
        }
        record(
            23,
            "Valid masters crop identically to v2.4.0 bounds, nodata, and cell counts",
            got == baseline,
            json.dumps(got),
        )

        sliver_layer = QgsVectorLayer("MultiPolygon?crs=EPSG:2326", "sliver", "memory")
        sliver_provider = sliver_layer.dataProvider()
        sliver_provider.addAttributes(
            [
                QgsField("Participating_Towers", QVariant.String),
                QgsField("Timestamp", QVariant.String),
            ]
        )
        sliver_layer.updateFields()
        sliver_feat = QgsFeature(sliver_layer.fields())
        sliver_feat.setGeometry(
            QgsGeometry.fromWkt(
                "MULTIPOLYGON(((836250.0 820450.0, 836250.7 820450.0, "
                "836250.7 820450.5, 836250.0 820450.5, 836250.0 820450.0)))"
            )
        )
        sliver_feat.setAttributes(["SITE_A", "2026-12-14 21:39:00"])
        sliver_provider.addFeature(sliver_feat)
        sliver_feat = next(sliver_layer.getFeatures())
        sliver_ok = False
        sliver_msg = ""
        try:
            sliver_computed = crop_engine._compute_clipped_viewshed_binary(
                sliver_feat,
                "cascade",
                6,
                ["SITE_A"],
                ["SITE_A"],
                crop_dir,
                "2026-12-14 21_39",
                "SITE_A",
            )
            sliver_ok = (
                sliver_computed is not None
                and sliver_computed["binary"].size > 0
                and sliver_computed["binary"].shape[0] >= 1
                and sliver_computed["binary"].shape[1] >= 1
            )
            sliver_msg = "shape={0}".format(list(sliver_computed["binary"].shape))
        except Exception as exc:
            sliver_msg = str(exc)
        record(
            26,
            "Sub-pixel cascade sliver crops to the covering master pixel",
            sliver_ok,
            sliver_msg[:240],
        )

        joined = []
        for name in (
            "logic_engine.py",
            "ui_dialog.py",
            "quick_time_window.py",
            "csv_prep_engine.py",
        ):
            joined.append(
                open(os.path.join(PLUGIN_DIR, name), encoding="utf-8").read()
            )
        joined = "\n".join(joined)
        record(
            24,
            "No sidecar, fingerprint, skip-overlap, settings-changed dialog, _upd fallback, or silent warp skip",
            "bin_actual_ping_ranges" in joined
            and "settings fingerprint" not in joined.lower()
            and "skip overlap" not in joined.lower()
            and "settings-changed" not in joined.lower()
            and "_upd.gpkg" not in joined
            and "_upd_" not in joined
            and "actual_nodata = -9999" not in joined
            and "except Exception as exc:" not in joined.split("def _compute_viewshed_pass_records")[1].split("def _run_viewshed_analysis_pass")[0],
            "source scan",
        )

        dialog.combo_pings.setLayer(prepared)
        dialog._on_ping_layer_changed(prepared)
        dialog.check_rolling_window.setChecked(True)
        dialog._refresh_quick_summary()
        dialog.show()
        QgsApplication.processEvents()
        content_h = dialog.content_height()
        dialog._fit_normal_state_size()
        QgsApplication.processEvents()
        measured_w = dialog.width()
        measured_h = dialog.height()
        hint_h = content_h
        input_pos = dialog.input_group.mapTo(dialog, QPoint(0, 0))
        step1_pos = dialog.step1_group.mapTo(dialog, QPoint(0, 0))
        step2_pos = dialog.step2_group.mapTo(dialog, QPoint(0, 0))
        step3_pos = dialog.step3_group.mapTo(dialog, QPoint(0, 0))
        footer_pos = dialog.footer.mapTo(dialog, QPoint(0, 0))
        scroll_pos = dialog.scroll_area.mapTo(dialog, QPoint(0, 0))
        input_full = dialog.input_group.width() >= int(dialog.width() * 0.85)
        step1_full = dialog.step1_group.width() >= int(dialog.width() * 0.85)
        step1_below = step1_pos.y() >= input_pos.y() + dialog.input_group.height() - 2
        no_overlap_top = (
            input_pos.y() + dialog.input_group.height() <= step1_pos.y() + 2
        )
        step2_left_of_3 = step2_pos.x() < step3_pos.x()
        bottom_overlap = not (
            step2_pos.y() + dialog.step2_group.height() <= step3_pos.y()
            or step3_pos.y() + dialog.step3_group.height() <= step2_pos.y()
        )
        bottom_below_step1 = (
            step2_pos.y() >= step1_pos.y() + dialog.step1_group.height() - 2
            and step3_pos.y() >= step1_pos.y() + dialog.step1_group.height() - 2
        )
        footer_below = footer_pos.y() >= scroll_pos.y() + dialog.scroll_area.height() - 2
        step1_help_above_btn = (
            dialog.lbl_step1_help.mapTo(dialog.step1_group, QPoint(0, 0)).y()
            < dialog.btn_step1.mapTo(dialog.step1_group, QPoint(0, 0)).y()
        )
        step1_btn_full = dialog.btn_step1.width() >= int(dialog.step1_group.width() * 0.85)
        record(
            27,
            "Layout A dialog is compact, stacked, and keeps the progress footer visible",
            measured_h <= 650
            and hint_h <= 650
            and measured_w <= 1100
            and input_full
            and step1_full
            and step1_below
            and no_overlap_top
            and step2_left_of_3
            and bottom_overlap
            and bottom_below_step1
            and footer_below
            and step1_help_above_btn
            and step1_btn_full
            and dialog.scroll_area.widget() is not None
            and dialog.findChildren(QTabWidget) == [],
            "size={0}x{1}; input_w={2}; step1_w={3}; footer_y={4}".format(
                measured_w,
                measured_h,
                dialog.input_group.width(),
                dialog.step1_group.width(),
                footer_pos.y(),
            ),
        )

        labels = [lab.text() for lab in dialog.findChildren(QLabel)]
        buttons = [btn.text() for btn in dialog.findChildren(QPushButton)]
        checks = [box.text() for box in dialog.findChildren(QCheckBox)]
        groups = [box.title() for box in dialog.findChildren(QGroupBox)]
        required_buttons = [
            "Prepare Cell Site Data",
            "Last ping",
            "Last 10 min",
            "Last 30 min",
            "Last 60 min",
            "Full analysis",
            "Preview Sync",
            "Generate / Update Master Viewsheds",
            "Run Analysis",
            "Cancel",
        ]
        required_groups = [
            "Input Setup",
            "Step 1 — Prepare Cell Site Data",
            "Step 2 — Select Time Window and Generate Master Viewsheds",
            "Step 3 — Analysis",
        ]
        time_window_inside = dialog.timeline.parent() is not None and dialog.step2_group.isAncestorOf(
            dialog.timeline
        )
        summary_inside = dialog.step2_group.isAncestorOf(dialog.lbl_quick_summary)
        buttons_inside = all(
            dialog.step2_group.isAncestorOf(dialog.quick_buttons[name])
            for name in ("Last ping", "Last 10 min", "Last 30 min", "Last 60 min", "Full analysis")
        )
        visible_ok = all(
            widget.isVisible()
            for widget in (
                dialog.dem_layer_combo,
                dialog.dsm_layer_combo,
                dialog.combo_pings,
                dialog.btn_step1,
                dialog.timeline,
                dialog.lbl_quick_summary,
                dialog.btn_preview_sync,
                dialog.btn_step2,
                dialog.check_rolling_window,
                dialog.spin_window_size,
                dialog.btn_step3,
                dialog.btn_cancel,
                dialog.progress_bar,
            )
        )
        record(
            28,
            "Required controls exist once with exact names and Time Window sits in Step 2",
            all(groups.count(name) == 1 for name in required_groups)
            and all(buttons.count(name) == 1 for name in required_buttons)
            and labels.count("DEM (ground):") == 1
            and labels.count("DSM (roof/surface):") == 1
            and labels.count("Target Ping Layer:") == 1
            and labels.count("Time Window") == 1
            and checks.count("Force rebuild all master viewsheds") == 1
            and checks.count("Apply rolling time window across sequential time bins") == 1
            and checks.count("Auto-update masters if needed before analysis") == 1
            and time_window_inside
            and summary_inside
            and buttons_inside
            and visible_ok
            and not hasattr(dialog, "spin_step_size")
            and "Run Time Window" not in buttons
            and "Step Size" not in labels,
            "groups={0}".format(groups),
        )

        visible_blobs = []
        for widget in dialog.findChildren(QLabel) + dialog.findChildren(QPushButton) + dialog.findChildren(QCheckBox) + dialog.findChildren(QGroupBox):
            visible_blobs.append(widget.text() if hasattr(widget, "text") else "")
            visible_blobs.append(widget.title() if hasattr(widget, "title") else "")
            visible_blobs.append(widget.toolTip())
        visible_blobs.append(dialog.lbl_quick_summary.text())
        visible_blobs.append(dialog.windowTitle())
        docs = []
        for name in ("README.md", "USER_MANUAL.md", "ui_dialog.py", "logic_engine.py"):
            docs.append(open(os.path.join(PLUGIN_DIR, name), encoding="utf-8").read())
        user_text = "\n".join(visible_blobs + docs)
        forbidden = (
            "Quick Time Window",
            "Quick",
            "(frontline)",
            "frontline",
            "front line",
        )
        hits = [token for token in forbidden if token in user_text]
        exempt_internal = []
        for path, text in (
            ("ui_dialog.py", docs[2]),
            ("logic_engine.py", docs[3]),
        ):
            if "Quick_Summary_Subset" in text:
                exempt_internal.append(path + ":Quick_Summary_Subset")
        # User-visible scan ignores the internal subset layer name.
        scanned = user_text.replace("Quick_Summary_Subset", "")
        hits = [token for token in forbidden if token in scanned]
        record(
            29,
            "User-visible strings contain no Quick Time Window, Quick, or frontline wording",
            not hits,
            "hits={0}; exempt={1}".format(hits, exempt_internal),
        )

        record(
            30,
            "Help wordings are tooltips; each group shows at most one visible help line",
            QUICK_HELP_TEXT in dialog.step2_group.toolTip()
            and "Selection applies to Step 2 and Step 3." in dialog.lbl_time_window_help.text()
            and dialog.lbl_step1_help.text().startswith("Import a CSV")
            and dialog.lbl_step3_help.text().startswith("Build TA / cascade")
            and dialog.step1_group.toolTip().startswith("Import a CSV")
            and "Extract unique cell sites" in dialog.step2_group.toolTip()
            and dialog.step3_group.toolTip().startswith("Build TA / cascade"),
            dialog.lbl_time_window_help.text(),
        )

        bow = QgsGeometry.fromWkt(
            "POLYGON((836200 820400, 836400 820600, 836200 820600, "
            "836400 820400, 836200 820400))"
        )
        bow_layer = QgsVectorLayer("Polygon?crs=EPSG:2326", "bow", "memory")
        bow_provider = bow_layer.dataProvider()
        bow_provider.addAttributes(
            [
                QgsField("Participating_Towers", QVariant.String),
                QgsField("Timestamp", QVariant.String),
            ]
        )
        bow_layer.updateFields()
        bow_feat = QgsFeature(bow_layer.fields())
        bow_feat.setGeometry(bow)
        bow_feat.setAttributes(["SITE_A", "2026-12-14 10:00-10:10"])
        bow_provider.addFeature(bow_feat)
        bow_feat = next(bow_layer.getFeatures())
        repair_logs = []
        original_log = crop_engine.log

        def capture_log(message, level=None):
            repair_logs.append(str(message))
            if level is None:
                return original_log(message)
            return original_log(message, level)

        crop_engine.log = capture_log
        crop_engine.cutline_repair_count = 0
        crop_engine.cutline_empty_after_repair_count = 0
        repair_ok = False
        repair_msg = ""
        try:
            repaired = crop_engine._compute_clipped_viewshed_binary(
                bow_feat,
                "cascade",
                9,
                ["SITE_A"],
                ["SITE_A"],
                crop_dir,
                "2026-12-14 10_00-10_10",
                "SITE_A",
            )
            repair_ok = (
                repaired is not None
                and not repaired.get("empty_after_repair")
                and repaired["binary"] is not None
                and repaired["binary"].size > 0
                and crop_engine.cutline_repair_count == 1
                and any(
                    "invalid and repaired" in item and "SITE_A" in item
                    for item in repair_logs
                )
            )
            repair_msg = "count={0}; logs={1}".format(
                crop_engine.cutline_repair_count, repair_logs[:2]
            )
        except Exception as exc:
            repair_msg = str(exc)
        record(
            31,
            "Invalid bow-tie cascade mask is repaired, cropped, logged, and counted",
            repair_ok,
            repair_msg[:240],
        )

        empty_geom = QgsGeometry.fromWkt(
            "POLYGON((836250 820450, 836251 820450, 836252 820450, 836250 820450))"
        )
        empty_layer = QgsVectorLayer("Polygon?crs=EPSG:2326", "emptyfix", "memory")
        empty_provider = empty_layer.dataProvider()
        empty_provider.addAttributes(
            [
                QgsField("Cell_Site", QVariant.String),
                QgsField("Timestamp", QVariant.String),
            ]
        )
        empty_layer.updateFields()
        empty_feat = QgsFeature(empty_layer.fields())
        empty_feat.setGeometry(empty_geom)
        empty_feat.setAttributes(["SITE_A", "2026-12-14 10:00:00"])
        empty_provider.addFeature(empty_feat)
        empty_feat = next(empty_layer.getFeatures())
        crop_engine.cutline_repair_count = 0
        crop_engine.cutline_empty_after_repair_count = 0
        repair_logs[:] = []
        empty_ok = False
        empty_msg = ""
        try:
            empty_computed = crop_engine._compute_clipped_viewshed_binary(
                empty_feat,
                "ta",
                10,
                ["SITE_A"],
                ["SITE_A"],
                crop_dir,
                "2026-12-14 10_00",
                "SITE_A",
            )
            empty_ok = (
                empty_computed is not None
                and empty_computed.get("empty_after_repair")
                and crop_engine.cutline_empty_after_repair_count == 1
                and any("empty after repair" in item and "SITE_A" in item for item in repair_logs)
            )
            empty_msg = "status={0}; count={1}".format(
                empty_computed.get("empty_after_repair") if empty_computed else None,
                crop_engine.cutline_empty_after_repair_count,
            )
        except Exception as exc:
            empty_msg = str(exc)
        record(
            32,
            "Geometry that repairs to empty is logged and counted as empty-after-repair",
            empty_ok,
            empty_msg[:240],
        )

        crop_engine.log = original_log
        still_bad = QgsGeometry.fromWkt(
            "POLYGON((836200 820400, 836400 820600, 836200 820600, "
            "836400 820400, 836200 820400))"
        )
        bad_layer = QgsVectorLayer("Polygon?crs=EPSG:2326", "stillbad", "memory")
        bad_provider = bad_layer.dataProvider()
        bad_provider.addAttributes(
            [
                QgsField("Cell_Site", QVariant.String),
                QgsField("Timestamp", QVariant.String),
            ]
        )
        bad_layer.updateFields()
        bad_feat = QgsFeature(bad_layer.fields())
        bad_feat.setGeometry(still_bad)
        bad_feat.setAttributes(["SITE_A", "2026-12-14 10:00:00"])
        bad_provider.addFeature(bad_feat)
        bad_feat = next(bad_layer.getFeatures())
        import cell_site_data_analyser.logic_engine as logic_mod

        original_prepare = logic_mod.prepare_cutline_geometry

        def leave_invalid(geom):
            return geom, "invalid", {
                "rings_removed": 0,
                "exterior_removed": 0,
                "interior_removed": 0,
            }

        logic_mod.prepare_cutline_geometry = leave_invalid
        loud_ok = False
        loud_msg = ""
        try:
            crop_engine._compute_clipped_viewshed_binary(
                bad_feat,
                "ta",
                11,
                ["SITE_A"],
                ["SITE_A"],
                crop_dir,
                "2026-12-14 10_00",
                "SITE_A",
            )
        except Exception as exc:
            loud_msg = str(exc)
            loud_ok = (
                "SITE_A" in loud_msg
                and "2026-12-14 10_00" in loud_msg
                and "GDAL:" in loud_msg
                and crop_master in loud_msg
            )
        finally:
            logic_mod.prepare_cutline_geometry = original_prepare
        record(
            33,
            "Geometry that stays invalid after repair stops loudly with window, site, and file",
            loud_ok,
            loud_msg[:240],
        )

        def make_crop_feature(geom, site, timestamp):
            layer = QgsVectorLayer("Polygon?crs=EPSG:2326", "cutline", "memory")
            provider = layer.dataProvider()
            provider.addAttributes(
                [
                    QgsField("Cell_Site", QVariant.String),
                    QgsField("Timestamp", QVariant.String),
                ]
            )
            layer.updateFields()
            feat = QgsFeature(layer.fields())
            feat.setGeometry(geom)
            feat.setAttributes([site, timestamp])
            provider.addFeature(feat)
            return next(layer.getFeatures())

        def ring_xy(ring):
            return [(point.x(), point.y()) for point in ring]

        crop_engine.log = capture_log
        # Real Pok Fu Lam 21_52-21_54 / UNLOCATED_22.25257_114.13710 polygon:
        # GEOS-valid, two interior spikes, each 4 points and 3 distinct.
        # One hole area 0.0; the other area 1.28e-9 m².
        exact = QgsGeometry.fromWkt(
            "POLYGON((832012.7801318928 812630.8722675949, 831934.9524211043 812624.0632251927, "
            "831934.2836265364 812654.713646313, 831937.6212363574 812685.1891440399, "
            "831944.9081431379 812714.968274158, 831956.0196658828 812743.5415074946, "
            "831970.7656833571 812770.4199481055, 831988.8938871135 812795.1436984194, "
            "832010.0940985597 812817.289728214, 832027.6214801694 812831.3569391834, "
            "832027.3851574183 812831.6705500665, 832030.8098527242 812833.9158786974, "
            "832034.0035761998 812836.4791127794, 832043.6184167442 812842.3135412474, "
            "832053.0237815704 812848.4799686351, 832056.7122523295 812850.2590757306, "
            "832060.2132222427 812852.3835164254, 832070.5073522244 812856.9130420238, "
            "832080.6371331377 812861.7990683133, 832084.5262685933 812863.0815128577, "
            "832088.2745823776 812864.7308103959, 832099.0718663797 812867.8779316862, "
            "832109.7527400194 812871.3999556128, 832113.7759959846 812872.1637946242, "
            "832117.7075189528 812873.309729068, 832128.8232124522 812875.0205979323, "
            "832139.872426109 812877.1183566902, 832143.9609635597 812877.3505206715, "
            "832148.0084262631 812877.9734847645, 832148.0426508739 812877.5822956738, "
            "832170.4808352271 812878.8564281174, 832201.0542490071 812876.5844310105, "
            "832231.0695478629 812870.34123987, 832260.0131617093 812860.233677427, "
            "832287.3898572885 812846.4346868776, 832312.731211749 812829.1803727758, "
            "832335.6036274901 812808.7659612194, 832355.6157511369 812785.5407484504, "
            "832293.2223519145 812738.5239497666, 832279.88093615 812754.0074249461, "
            "832264.6326589892 812767.6170326503, 832247.7384226822 812779.1199087182, "
            "832229.487292296 812788.3192357512, 832210.1915497318 812795.0576107131, "
            "832190.1813504946 812799.21973814, 832169.7990746412 812800.734402878, "
            "832154.8402850725 812799.8849812489, 832168.4355534696 812644.4903523992, "
            "832012.7801318928 812630.8722675949),"
            "(832076.6850863065 812770.7740365985, 832076.6850863061 812770.7740365982, "
            "832062.8745835297 812759.6899362757, 832076.6850863065 812770.7740365985),"
            "(832112.4960302181 812790.2177927046, 832112.4960302176 812790.2177927045, "
            "832106.2521683407 812787.4704277252, 832112.4960302181 812790.2177927046))"
        )
        no_holes = QgsGeometry.fromPolygonXY([exact.asPolygon()[0]])
        hole_areas = [
            QgsGeometry.fromPolygonXY([ring]).area() for ring in exact.asPolygon()[1:]
        ]
        spike_master = os.path.join(crop_dir, "SITE_A_spike_viewshed.tif")
        write_raster(
            spike_master,
            1,
            2326,
            (831900, 812900),
            10,
            50,
            nodata=255,
            dtype=gdal.GDT_Byte,
        )
        previous_master = crop_engine.master_viewshed_paths["SITE_A"]
        crop_engine.master_viewshed_paths["SITE_A"] = spike_master
        exact_feat = make_crop_feature(exact, "SITE_A", "2026-12-14 21:52-21:54")
        clean_feat = make_crop_feature(no_holes, "SITE_A", "2026-12-14 21:52-21:54")
        crop_engine.cutline_repair_count = 0
        crop_engine.cutline_empty_after_repair_count = 0
        repair_logs[:] = []
        exact_ok = False
        exact_msg = ""
        try:
            from cell_site_data_analyser.logic_engine import prepare_cutline_geometry

            prepared, status, info = prepare_cutline_geometry(exact)
            exact_crop = crop_engine._compute_clipped_viewshed_binary(
                exact_feat,
                "ta",
                12,
                ["SITE_A"],
                ["SITE_A"],
                crop_dir,
                "2026-12-14 21_52-21_54",
                "SITE_A",
            )
            clean_crop = crop_engine._compute_clipped_viewshed_binary(
                clean_feat,
                "ta",
                13,
                ["SITE_A"],
                ["SITE_A"],
                crop_dir,
                "2026-12-14 21_52-21_54",
                "SITE_A",
            )
            exterior_same = ring_xy(prepared.asPolygon()[0]) == ring_xy(exact.asPolygon()[0])
            exact_ok = (
                exact.isGeosValid()
                and len(exact.asPolygon()) == 3
                and hole_areas[0] == 1.280568540096283e-09
                and hole_areas[1] == 0.0
                and status == "repaired"
                and info.get("interior_removed") == 2
                and info.get("exterior_removed") == 0
                and prepared.isGeosValid()
                and len(prepared.asPolygon()) == 1
                and exterior_same
                and exact_crop is not None
                and exact_crop["binary"] is not None
                and exact_crop["digest"] == clean_crop["digest"]
                and list(exact_crop["meta"]["geotransform"])
                == list(clean_crop["meta"]["geotransform"])
                and crop_engine.cutline_repair_count == 1
                and any(
                    "SITE_A" in item
                    and "2026-12-14 21_52-21_54" in item
                    and "degenerate" in item
                    and "2" in item
                    for item in repair_logs
                )
            )
            exact_msg = "geos={0}; areas={1}; status={2}; info={3}; rings={4}; count={5}; logs={6}".format(
                exact.isGeosValid(),
                hole_areas,
                status,
                info,
                None if prepared.isEmpty() else len(prepared.asPolygon()),
                crop_engine.cutline_repair_count,
                repair_logs[:2],
            )
        except Exception as exc:
            exact_msg = str(exc)
        crop_engine.master_viewshed_paths["SITE_A"] = previous_master
        record(
            35,
            "GEOS-valid polygon with two degenerate interior rings crops after both holes are stripped",
            exact_ok,
            exact_msg[:240],
        )

        multi = QgsGeometry.fromWkt(
            "MULTIPOLYGON("
            "((836210 820410, 836210 820410, 836230 820430, 836210 820410)),"
            "((836250 820450, 836350 820450, 836350 820550, 836250 820550, 836250 820450))"
            ")"
        )
        survivor = QgsGeometry.fromWkt(
            "POLYGON((836250 820450, 836350 820450, 836350 820550, "
            "836250 820550, 836250 820450))"
        )
        multi_layer = QgsVectorLayer("MultiPolygon?crs=EPSG:2326", "multibad", "memory")
        multi_provider = multi_layer.dataProvider()
        multi_provider.addAttributes(
            [
                QgsField("Participating_Towers", QVariant.String),
                QgsField("Timestamp", QVariant.String),
            ]
        )
        multi_layer.updateFields()
        multi_feat = QgsFeature(multi_layer.fields())
        multi_feat.setGeometry(multi)
        multi_feat.setAttributes(["SITE_A", "2026-12-14 10:00:00"])
        multi_provider.addFeature(multi_feat)
        multi_feat = next(multi_layer.getFeatures())
        survivor_feat = make_crop_feature(survivor, "SITE_A", "2026-12-14 10:00:00")
        crop_engine.cutline_repair_count = 0
        crop_engine.cutline_empty_after_repair_count = 0
        repair_logs[:] = []
        multi_ok = False
        multi_msg = ""
        try:
            from cell_site_data_analyser.logic_engine import prepare_cutline_geometry

            prepared, status, info = prepare_cutline_geometry(multi)
            multi_crop = crop_engine._compute_clipped_viewshed_binary(
                multi_feat,
                "cascade",
                14,
                ["SITE_A"],
                ["SITE_A"],
                crop_dir,
                "2026-12-14 10_00",
                "SITE_A",
            )
            survivor_crop = crop_engine._compute_clipped_viewshed_binary(
                survivor_feat,
                "ta",
                15,
                ["SITE_A"],
                ["SITE_A"],
                crop_dir,
                "2026-12-14 10_00",
                "SITE_A",
            )
            multi_ok = (
                status == "repaired"
                and info.get("exterior_removed") == 1
                and multi_crop is not None
                and multi_crop["digest"] == survivor_crop["digest"]
                and list(multi_crop["binary"].shape) == list(survivor_crop["binary"].shape)
                and crop_engine.cutline_repair_count == 1
                and any("SITE_A" in item and "degenerate" in item for item in repair_logs)
            )
            multi_msg = "status={0}; info={1}; count={2}; logs={3}".format(
                status, info, crop_engine.cutline_repair_count, repair_logs[:2]
            )
        except Exception as exc:
            multi_msg = str(exc)
        record(
            36,
            "Degenerate exterior MultiPolygon part is dropped and the surviving part crops unchanged",
            multi_ok,
            multi_msg[:240],
        )

        empty_ext = QgsGeometry.fromWkt(
            "POLYGON((836250 820450, 836250 820450, 836270 820470, 836250 820450))"
        )
        empty_ext_feat = make_crop_feature(empty_ext, "SITE_A", "2026-12-14 10:00:00")
        crop_engine.cutline_repair_count = 0
        crop_engine.cutline_empty_after_repair_count = 0
        repair_logs[:] = []
        empty_ext_ok = False
        empty_ext_msg = ""
        try:
            empty_ext_crop = crop_engine._compute_clipped_viewshed_binary(
                empty_ext_feat,
                "ta",
                16,
                ["SITE_A"],
                ["SITE_A"],
                crop_dir,
                "2026-12-14 10_00",
                "SITE_A",
            )
            empty_ext_ok = (
                empty_ext_crop is not None
                and empty_ext_crop.get("empty_after_repair")
                and empty_ext_crop.get("binary") is None
                and crop_engine.cutline_empty_after_repair_count == 1
                and any(
                    "empty after repair" in item and "SITE_A" in item
                    for item in repair_logs
                )
                and any("degenerate" in item and "SITE_A" in item for item in repair_logs)
            )
            empty_ext_msg = "empty={0}; empty_count={1}; repair_count={2}; logs={3}".format(
                empty_ext_crop.get("empty_after_repair") if empty_ext_crop else None,
                crop_engine.cutline_empty_after_repair_count,
                crop_engine.cutline_repair_count,
                repair_logs[:3],
            )
        except Exception as exc:
            empty_ext_msg = str(exc)
        record(
            37,
            "Polygon whose only exterior ring is degenerate is logged and counted as empty-after-repair",
            empty_ext_ok,
            empty_ext_msg[:240],
        )

        crop_engine.log = original_log

        RESULTS.append(
            (
                25,
                "Known answers",
                None,
                "not run — Wu Kau Tang and Tate's Cairn fixtures are not in this repository",
            )
        )
        print(
            "TEST 25: NOT RUN — Known answers | Wu Kau Tang and Tate's Cairn fixtures are not in this repository"
        )

        dialog.close()
    except Exception:
        traceback.print_exc()
        record(99, "Unhandled test exception", False, traceback.format_exc())
    finally:
        print("")
        print("Visibility Analysis installed: {0}".format(VA_AVAILABLE))
        if not VA_AVAILABLE:
            print(
                "Visibility Analysis is not installed. Step 2 master generation was not run. "
                "Step 3 paths used planted EPSG:2326 master rasters."
            )
        failed = [item for item in RESULTS if item[2] is False]
        print(
            "QTW tests: {0} passed, {1} failed, {2} not run".format(
                sum(1 for item in RESULTS if item[2] is True),
                len(failed),
                sum(1 for item in RESULTS if item[2] is None),
            )
        )
        app.exitQgis()
        return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(run_tests())
