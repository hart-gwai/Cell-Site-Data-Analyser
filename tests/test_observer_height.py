# -*- coding: utf-8 -*-
"""Synthetic tests for Step 1 observer-height calculation and related rules."""

from __future__ import print_function

import json
import os
import sys
import tempfile
import traceback

from osgeo import gdal, osr

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PARENT_DIR = os.path.dirname(PLUGIN_DIR)
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)

from qgis.core import (  # noqa: E402
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsFeature,
    QgsField,
    QgsGeometry,
    QgsMessageLog,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QSettings, QVariant  # noqa: E402
from qgis.PyQt.QtWidgets import QLabel, QRadioButton  # noqa: E402

CsvPrepDialog = None
CsvPrepEngine = None
NONE_CHOICE = None
OUT_DEM_GROUND = None
OUT_DSM_ROOF = None
OUT_OBSERVER_H = None
OUT_SHEET_H = None
calculate_observer_height = None
height_check_popup_lines = None
GROUP_MASTER_VIEWSHEDS = None
MASTER_MANIFEST_FILENAME = None
TAArcViewshedEngine = None
_master_coverage_ok = None
_safe_float = None
parse_numeric_value = None


def _import_plugin_modules():
    global CsvPrepDialog, CsvPrepEngine, NONE_CHOICE
    global OUT_DEM_GROUND, OUT_DSM_ROOF, OUT_OBSERVER_H, OUT_SHEET_H
    global calculate_observer_height, height_check_popup_lines
    global GROUP_MASTER_VIEWSHEDS, MASTER_MANIFEST_FILENAME, TAArcViewshedEngine
    global _master_coverage_ok, _safe_float, parse_numeric_value

    plugins_dir = os.path.join(
        os.environ.get("QGIS_PREFIX_PATH", r"C:\Program Files\QGIS 3.34.7\apps\qgis-ltr"),
        "python",
        "plugins",
    )
    if plugins_dir not in sys.path:
        sys.path.insert(0, plugins_dir)

    from cell_site_data_analyser.csv_prep_dialog import CsvPrepDialog as _Dialog
    from cell_site_data_analyser.csv_prep_engine import (
        CsvPrepEngine as _Engine,
        NONE_CHOICE as _None,
        OUT_DEM_GROUND as _Dem,
        OUT_DSM_ROOF as _Dsm,
        OUT_OBSERVER_H as _Obs,
        OUT_SHEET_H as _Sheet,
        calculate_observer_height as _Calc,
        height_check_popup_lines as _Popup,
    )
    from cell_site_data_analyser.logic_engine import (
        GROUP_MASTER_VIEWSHEDS as _Group,
        MASTER_MANIFEST_FILENAME as _Manifest,
        TAArcViewshedEngine as _Viewshed,
        _master_coverage_ok as _Coverage,
        _safe_float as _Safe,
        parse_numeric_value as _Parse,
    )

    CsvPrepDialog = _Dialog
    CsvPrepEngine = _Engine
    NONE_CHOICE = _None
    OUT_DEM_GROUND = _Dem
    OUT_DSM_ROOF = _Dsm
    OUT_OBSERVER_H = _Obs
    OUT_SHEET_H = _Sheet
    calculate_observer_height = _Calc
    height_check_popup_lines = _Popup
    GROUP_MASTER_VIEWSHEDS = _Group
    MASTER_MANIFEST_FILENAME = _Manifest
    TAArcViewshedEngine = _Viewshed
    _master_coverage_ok = _Coverage
    _safe_float = _Safe
    parse_numeric_value = _Parse


SITE_LON = 114.15
SITE_LAT = 22.28
RESULTS = []


def record(number, name, passed, detail=""):
    status = "PASS" if passed else "FAIL"
    RESULTS.append((number, name, passed, detail))
    line = "TEST {0}: {1} — {2}".format(number, status, name)
    if detail:
        line += " | " + detail
    print(line)


def write_raster(path, value, nodata=None, origin=(114.14, 22.29), pixel=0.001, size=20):
    driver = gdal.GetDriverByName("GTiff")
    dataset = driver.Create(path, size, size, 1, gdal.GDT_Float64)
    dataset.SetGeoTransform([origin[0], pixel, 0.0, origin[1], 0.0, -pixel])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    dataset.SetProjection(srs.ExportToWkt())
    band = dataset.GetRasterBand(1)
    fill = nodata if nodata is not None else value
    array = [[float(fill) for _ in range(size)] for _ in range(size)]
    if nodata is None:
        array = [[float(value) for _ in range(size)] for _ in range(size)]
    band.WriteArray(__import__("numpy").array(array, dtype="float64"))
    if nodata is not None:
        band.SetNoDataValue(float(nodata))
    dataset.FlushCache()
    dataset = None


def make_source_layer(rows):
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
        ]
    )
    layer.updateFields()
    features = []
    for row in rows:
        feat = QgsFeature(layer.fields())
        feat.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(row.get("lon", SITE_LON), row.get("lat", SITE_LAT))))
        feat.setAttributes(
            [
                row.get("site", "SITE_A"),
                row.get("min_r", "0"),
                row.get("max_r", "500"),
                row.get("start_az", "0"),
                row.get("end_az", "90"),
                row.get("height", ""),
            ]
        )
        features.append(feat)
    provider.addFeatures(features)
    layer.updateExtents()
    return layer


def mapping(height_mapped=True):
    return {
        "tower": "Cell_Site",
        "min_r": "Min of minD",
        "max_r": "Max of maxD",
        "start_az": "Start_Azimuth",
        "end_az": "End_Azimuth",
        "azimuth": NONE_CHOICE,
        "timestamp": NONE_CHOICE,
        "observer_h": "Height" if height_mapped else NONE_CHOICE,
    }


def first_feature(layer):
    for feat in layer.getFeatures():
        return feat
    return None


def almost_equal(actual, expected, tol=1e-6):
    return abs(float(actual) - float(expected)) <= tol


class Harness(object):
    def __init__(self, workdir):
        self.workdir = workdir
        self.project_path = os.path.join(workdir, "height_test.qgs")
        self.logs = []
        project = QgsProject.instance()
        project.clear()
        project.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        if not project.write(self.project_path):
            raise RuntimeError("Could not save test project")
        self.engine = CsvPrepEngine()
        self.engine.log = self._log
        self.viewshed = TAArcViewshedEngine(None)
        self.viewshed.log = self._log

    def _log(self, message, level=QgsMessageLog):
        del level
        self.logs.append(str(message))

    def raster(self, name, value, nodata=None, origin=(114.14, 22.29)):
        path = os.path.join(self.workdir, name)
        write_raster(path, value, nodata=nodata, origin=origin)
        layer = QgsRasterLayer(path, name)
        if not layer.isValid():
            raise RuntimeError("Invalid raster: " + path)
        QgsProject.instance().addMapLayer(layer, False)
        return layer

    def prepare(self, rows, dem, dsm, suffix, height_mapped=True):
        source = make_source_layer(rows)
        QgsProject.instance().addMapLayer(source, False)
        return self.engine.prepare_layer(
            source,
            mapping(height_mapped=height_mapped),
            dem_layer=dem,
            dsm_layer=dsm,
            time_bin_minutes=0,
            suffix=suffix,
        )


def run_tests():
    QgsApplication.setPrefixPath(os.environ.get("QGIS_PREFIX_PATH", ""), True)
    app = QgsApplication([], True)
    app.initQgis()
    _import_plugin_modules()
    from processing.core.Processing import Processing
    Processing.initialize()

    workdir = tempfile.mkdtemp(prefix="csa_height_")
    harness = Harness(workdir)

    try:
        # Tests 1-3: formula examples through Step 1 sampling.
        cases = [
            (1, 7.0, 188.0, 194.8, 0.2, "_t1"),
            (2, 175.0, 6.0, 175.0, 6.0, "_t2"),
            (3, 7.0, 159.0, 163.7, 2.3, "_t3"),
        ]
        for number, dem_v, sheet, dsm_v, expected, suffix in cases:
            harness.logs = []
            dem = harness.raster("dem{0}.tif".format(suffix), dem_v)
            dsm = harness.raster("dsm{0}.tif".format(suffix), dsm_v)
            layer = harness.prepare(
                [{"height": str(sheet)}], dem, dsm, suffix
            )
            feat = first_feature(layer)
            calc = calculate_observer_height(dem_v, sheet, dsm_v)
            ok = (
                feat is not None
                and almost_equal(feat[OUT_OBSERVER_H], expected)
                and almost_equal(calc["observer_height"], expected)
                and almost_equal(feat[OUT_SHEET_H], sheet)
                and almost_equal(feat[OUT_DEM_GROUND], dem_v)
                and almost_equal(feat[OUT_DSM_ROOF], dsm_v)
            )
            record(
                number,
                "DEM {0}, sheet_height {1}, DSM {2} -> observer_height {3}".format(
                    dem_v, sheet, dsm_v, expected
                ),
                ok,
                "observer_height={0}".format(None if feat is None else feat[OUT_OBSERVER_H]),
            )

        # Test 4: negative calculated height, 2 m below, 4% of building height.
        harness.logs = []
        dem = harness.raster("dem_t4.tif", 10.0)
        dsm = harness.raster("dsm_t4.tif", 60.0)
        layer = harness.prepare([{"height": "48"}], dem, dsm, "_t4")
        feat = first_feature(layer)
        warning = [line for line in harness.logs if line.startswith("HEIGHT WARNING:")]
        ok = (
            feat is not None
            and almost_equal(feat[OUT_OBSERVER_H], 0.0)
            and any("2 m below" in line and "4% of building height" in line for line in warning)
        )
        record(
            4,
            "DEM 10, sheet_height 48, DSM 60 -> observer_height 0 and 2 m / 4% warning",
            ok,
            "; ".join(warning) if warning else "no HEIGHT WARNING",
        )

        # Test 5: large negative, severity bands, one completion popup payload.
        harness.logs = []
        dem = harness.raster("dem_t5.tif", 4.0)
        dsm = harness.raster("dsm_t5.tif", 173.4)
        layer = harness.prepare([{"height": "6"}], dem, dsm, "_t5")
        feat = first_feature(layer)
        summary = harness.engine.last_height_check or {}
        bands = summary.get("bands") or (0, 0, 0, 0, 0)
        popup_lines = height_check_popup_lines(summary)
        warning = [line for line in harness.logs if line.startswith("HEIGHT WARNING:")]
        complete_text = "Created Prepared_Ping_Layer.\n\n" + "\n".join(popup_lines)
        ok = (
            feat is not None
            and almost_equal(feat[OUT_OBSERVER_H], 0.0)
            and any("below DSM roof" in line for line in warning)
            and summary.get("below_roof") == 1
            and sum(bands) == summary.get("below_roof")
            and bands[4] == 1
            and len(popup_lines) == 1
            and "1 site(s) had negative calculated observer height" in complete_text
            and "1 >100 m" in complete_text
            and complete_text.count("Height check:") == 1
        )
        record(
            5,
            "DEM 4, sheet_height 6, DSM 173.4 -> 0, below-roof log, popup counts, no second popup",
            ok,
            "bands={0}; popup={1}".format(bands, popup_lines),
        )

        # Test 6: blank sheet height.
        harness.logs = []
        dem = harness.raster("dem_t6.tif", 12.0)
        dsm = harness.raster("dsm_t6.tif", 20.0)
        layer = harness.prepare([{"height": ""}], dem, dsm, "_t6")
        feat = first_feature(layer)
        sheet_blank = feat is not None and (
            feat[OUT_SHEET_H] is None or str(feat[OUT_SHEET_H]) in ("", "NULL")
        )
        popup_lines = height_check_popup_lines(harness.engine.last_height_check)
        warning = [line for line in harness.logs if "has no sheet height" in line]
        ok = (
            sheet_blank
            and almost_equal(feat[OUT_DEM_GROUND], 12.0)
            and almost_equal(feat[OUT_DSM_ROOF], 20.0)
            and almost_equal(feat[OUT_OBSERVER_H], 0.0)
            and warning
            and any("no sheet height" in line for line in popup_lines)
        )
        record(
            6,
            "Blank sheet_height stays blank, rasters written, observer_height 0, log and popup",
            ok,
            "sheet_height={0}; popup={1}".format(
                None if feat is None else feat[OUT_SHEET_H], popup_lines
            ),
        )

        # Test 7: sheet_height 0 is valid.
        harness.logs = []
        dem = harness.raster("dem_t7.tif", 10.0)
        dsm = harness.raster("dsm_t7.tif", 10.0)
        layer = harness.prepare([{"height": "0"}], dem, dsm, "_t7")
        feat = first_feature(layer)
        ok = (
            feat is not None
            and almost_equal(feat[OUT_SHEET_H], 0.0)
            and almost_equal(feat[OUT_OBSERVER_H], 0.0)
            and not any("has no sheet height" in line for line in harness.logs)
        )
        record(
            7,
            "sheet_height 0 is valid and is not treated as blank",
            ok,
            "sheet_height={0}; observer_height={1}".format(
                None if feat is None else feat[OUT_SHEET_H],
                None if feat is None else feat[OUT_OBSERVER_H],
            ),
        )

        # Test 8: invalid sheet height stops and does not write a layer.
        harness.logs = []
        dem = harness.raster("dem_t8.tif", 10.0)
        dsm = harness.raster("dsm_t8.tif", 12.0)
        suffix = "_t8"
        out_name = "Prepared_Ping_Layer{0}".format(suffix)
        raised = ""
        try:
            harness.prepare([{"site": "SITE_BAD", "height": "abc"}], dem, dsm, suffix)
        except Exception as exc:
            raised = str(exc)
        created = QgsProject.instance().mapLayersByName(out_name)
        ok = (
            "SITE_BAD" in raised
            and "abc" in raised
            and not created
            and "converted" not in raised.lower()
        )
        record(
            8,
            "Invalid sheet_height text stops Step 1 with named error",
            ok,
            raised or "no error raised",
        )

        # Tests 9-10: missing DEM / DSM do not create or overwrite the layer.
        sentinel_suffix = "_sentinel"
        dem = harness.raster("dem_sentinel.tif", 10.0)
        dsm = harness.raster("dsm_sentinel.tif", 10.0)
        sentinel = harness.prepare([{"height": "5"}], dem, dsm, sentinel_suffix)
        sentinel_count = sentinel.featureCount()
        sentinel_path = sentinel.source().split("|")[0]

        raised = ""
        try:
            harness.engine.prepare_layer(
                make_source_layer([{"height": "5"}]),
                mapping(),
                dem_layer=None,
                dsm_layer=dsm,
                time_bin_minutes=0,
                suffix=sentinel_suffix,
            )
        except Exception as exc:
            raised = str(exc)
        still = QgsProject.instance().mapLayersByName(
            "Prepared_Ping_Layer{0}".format(sentinel_suffix)
        )
        ok = (
            raised == "DEM (ground) is not selected."
            and still
            and still[0].featureCount() == sentinel_count
            and os.path.isfile(sentinel_path)
        )
        record(
            9,
            "Missing DEM selection stops Step 1 and does not overwrite Prepared_Ping_Layer",
            ok,
            raised or "no error raised",
        )

        raised = ""
        try:
            harness.engine.prepare_layer(
                make_source_layer([{"height": "5"}]),
                mapping(),
                dem_layer=dem,
                dsm_layer=None,
                time_bin_minutes=0,
                suffix=sentinel_suffix,
            )
        except Exception as exc:
            raised = str(exc)
        still = QgsProject.instance().mapLayersByName(
            "Prepared_Ping_Layer{0}".format(sentinel_suffix)
        )
        ok = (
            raised == "DSM (roof/surface) is not selected."
            and still
            and still[0].featureCount() == sentinel_count
        )
        record(
            10,
            "Missing DSM selection stops Step 1 and does not overwrite Prepared_Ping_Layer",
            ok,
            raised or "no error raised",
        )

        # Test 11: NoData / outside extent.
        harness.logs = []
        dem = harness.raster("dem_t11.tif", 10.0)
        dsm = harness.raster("dsm_t11_nodata.tif", 10.0, nodata=-9999.0)
        raised = ""
        try:
            harness.prepare([{"site": "SITE_ND", "height": "5"}], dem, dsm, "_t11")
        except Exception as exc:
            raised = str(exc)
        created = QgsProject.instance().mapLayersByName("Prepared_Ping_Layer_t11")
        ok = (
            "SITE_ND" in raised
            and "DSM (roof/surface)" in raised
            and not created
        )
        record(
            11,
            "DEM or DSM NoData at a site stops Step 1 and names site and raster",
            ok,
            raised or "no error raised",
        )

        # Test 12: field names.
        dem = harness.raster("dem_t12.tif", 7.0)
        dsm = harness.raster("dsm_t12.tif", 7.0)
        layer = harness.prepare([{"height": "6"}], dem, dsm, "_t12")
        names = [field.name() for field in layer.fields()]
        required = [
            "Cell_Site",
            "Min of minD",
            "Max of maxD",
            "Start_Azimuth",
            "End_Azimuth",
            "Timestamp",
            "observer_height",
            "sheet_height",
            "dem_ground",
            "dsm_roof",
        ]
        forbidden = ["height", "obs_height", "Observer_Height"]
        ok = all(name in names for name in required) and not any(
            name in names for name in forbidden
        )
        record(
            12,
            "Prepared_Ping_Layer keeps existing fields plus the three audit fields",
            ok,
            ", ".join(names),
        )

        # Test 13: manual observer_height edit is used by Step 2.
        dem = harness.raster("dem_t13.tif", 7.0)
        dsm = harness.raster("dsm_t13.tif", 194.8)
        layer = harness.prepare([{"height": "188"}], dem, dsm, "_t13")
        feat = first_feature(layer)
        original = float(feat[OUT_OBSERVER_H])
        layer.startEditing()
        idx = layer.fields().indexOf(OUT_OBSERVER_H)
        layer.changeAttributeValue(feat.id(), idx, 12.5)
        layer.commitChanges()
        sites = harness.viewshed.extract_unique_sites(layer, dem_layer=dsm, suffix="_t13")
        site_feat = first_feature(sites)
        ok = (
            almost_equal(original, 0.2)
            and site_feat is not None
            and almost_equal(site_feat["observer_height"], 12.5)
        )
        record(
            13,
            "Step 2 uses a manually edited observer_height and does not recalculate it",
            ok,
            "prepared={0}; unique={1}".format(
                original, None if site_feat is None else site_feat["observer_height"]
            ),
        )

        # Test 14: extra audit fields do not change Step 2/3/4 inputs.
        dem = harness.raster("dem_t14.tif", 175.0)
        dsm = harness.raster("dsm_t14.tif", 175.0)
        layer = harness.prepare([{"height": "6"}], dem, dsm, "_t14")
        sites_with = harness.viewshed.extract_unique_sites(
            layer, dem_layer=dsm, suffix="_t14a"
        )
        stripped = QgsVectorLayer("Point?crs=EPSG:4326", "stripped", "memory")
        provider = stripped.dataProvider()
        keep = [
            "Cell_Site",
            "Min of minD",
            "Max of maxD",
            "Start_Azimuth",
            "End_Azimuth",
            "Timestamp",
            "observer_height",
        ]
        provider.addAttributes([layer.fields().field(name) for name in keep])
        stripped.updateFields()
        copies = []
        for feat in layer.getFeatures():
            copy = QgsFeature(stripped.fields())
            copy.setGeometry(QgsGeometry(feat.geometry()))
            copy.setAttributes([feat[name] for name in keep])
            copies.append(copy)
        provider.addFeatures(copies)
        stripped.updateExtents()
        sites_without = harness.viewshed.extract_unique_sites(
            stripped, dem_layer=dsm, suffix="_t14b"
        )
        a = first_feature(sites_with)
        b = first_feature(sites_without)
        field_map = harness.viewshed._resolve_field_map(layer)
        arc = harness.viewshed._build_arc_from_ping(
            first_feature(layer),
            field_map,
            {
                "SITE_A": {
                    "point": harness.viewshed._transform_point_to_hk(
                        first_feature(layer).geometry().asPoint()
                    ),
                    "min_radius": 0.0,
                    "max_radius": 500.0,
                }
            },
        )
        ok = (
            a is not None
            and b is not None
            and almost_equal(a["observer_height"], b["observer_height"])
            and almost_equal(a["min_radius"], b["min_radius"])
            and almost_equal(a["max_radius"], b["max_radius"])
            and arc is not None
            and arc.get("geometry") is not None
            and field_map.get("observer_h") == "observer_height"
        )
        record(
            14,
            "Extra audit fields do not change Step 2/3/4 behaviour",
            ok,
            "with={0}; without={1}".format(
                None if a is None else a["observer_height"],
                None if b is None else b["observer_height"],
            ),
        )

        # Test 15: thousands separator.
        parsed = parse_numeric_value("1,718.75", "Max of maxD")
        safe = _safe_float("1,718.75")
        dem = harness.raster("dem_t15.tif", 10.0)
        dsm = harness.raster("dsm_t15.tif", 10.0)
        layer = harness.prepare(
            [{"height": "6", "min_r": "0", "max_r": "1,718.75"}],
            dem,
            dsm,
            "_t15",
        )
        feat = first_feature(layer)
        ok = (
            almost_equal(parsed, 1718.75)
            and almost_equal(safe, 1718.75)
            and feat is not None
            and almost_equal(feat["Max of maxD"], 1718.75)
        )
        record(
            15,
            '"1,718.75" parses as 1718.75',
            ok,
            "parse={0}; prepared max={1}".format(
                parsed, None if feat is None else feat["Max of maxD"]
            ),
        )

        # Test 16: cache must not reuse a master built at a different observer height.
        coverage_same = _master_coverage_ok(
            {"min_radius": 0, "max_radius": 500, "observer_height": 0.0},
            0,
            500,
            0.0,
        )
        coverage_diff = _master_coverage_ok(
            {"min_radius": 0, "max_radius": 500, "observer_height": 0.0},
            0,
            500,
            6.0,
        )
        sites_layer = QgsVectorLayer(
            "Point?crs=EPSG:2326", "Unique_Cell_Sites_t16", "memory"
        )
        provider = sites_layer.dataProvider()
        provider.addAttributes(
            [
                QgsField("Cell_Site", QVariant.String),
                QgsField("min_radius", QVariant.Double),
                QgsField("max_radius", QVariant.Double),
                QgsField("observer_height", QVariant.Double),
            ]
        )
        sites_layer.updateFields()
        site_feat = QgsFeature(sites_layer.fields())
        site_feat.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(832000, 815000)))
        site_feat.setAttributes(["SITE_A", 0.0, 500.0, 6.0])
        provider.addFeatures([site_feat])
        sites_layer.updateExtents()

        master_dir = os.path.join(workdir, GROUP_MASTER_VIEWSHEDS)
        os.makedirs(master_dir, exist_ok=True)
        master_path = os.path.join(master_dir, "SITE_A_viewshed.tif")
        write_raster(master_path, 1.0)
        manifest = {
            "dem_id": "",
            "towers": {
                "SITE_A": {
                    "path": master_path,
                    "min_radius": 0.0,
                    "max_radius": 500.0,
                    "observer_height": 0.0,
                    "file_stem": "SITE_A",
                }
            },
        }
        with open(os.path.join(master_dir, MASTER_MANIFEST_FILENAME), "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
        dem = harness.raster("dem_t16.tif", 10.0)
        plan = harness.viewshed.plan_master_viewshed_sync(sites_layer, dem, suffix="_t16")
        reused = any(item.get("tower") == "SITE_A" for item in plan.get("keep") or [])
        rebuilt = any(item.get("tower") == "SITE_A" for item in plan.get("rebuild") or [])
        ok = coverage_same and (not coverage_diff) and (not reused) and rebuilt
        record(
            16,
            "Same site with observer_height 0 then 6 does not reuse the wrong cached master",
            ok,
            "keep={0}; rebuild={1}".format(reused, rebuilt),
        )

        # Test 17: old modes gone; old saved setting does not crash startup.
        QSettings().setValue("cell_site_analyser/observer_height_mode", "altitude")
        dialog = CsvPrepDialog(None, viewshed_engine=harness.viewshed, parent=None)
        widget_text = []
        for child in dialog.findChildren(QRadioButton) + dialog.findChildren(QLabel):
            widget_text.append(child.text())
        joined = "\n".join(widget_text)
        docs = ""
        for name in ("README.md", "USER_MANUAL.md"):
            with open(os.path.join(PLUGIN_DIR, name), "r", encoding="utf-8") as handle:
                docs += handle.read()
        labels = []
        for form_label in dialog.findChildren(QLabel):
            labels.append(form_label.text())
        # Form row labels are QLabel children of the dialog.
        has_dem = any(text == "DEM (ground)" for text in labels)
        has_dsm = any(text == "DSM (roof/surface)" for text in labels)
        forbidden_ui = (
            "Tower height" in joined
            or "Altitude" in joined
            or hasattr(dialog, "radio_obs_tower")
            or hasattr(dialog, "radio_obs_altitude")
        )
        forbidden_docs = (
            "tower mode" in docs.lower()
            or "altitude mode" in docs.lower()
            or "Tower height" in docs
        )
        dialog.close()
        ok = has_dem and has_dsm and (not forbidden_ui) and (not forbidden_docs)
        record(
            17,
            "Tower/altitude modes and selector are gone; old saved mode does not crash startup",
            ok,
            "DEM label={0}; DSM label={1}".format(has_dem, has_dsm),
        )

    except Exception:
        traceback.print_exc()
        record(0, "Unhandled test harness error", False, traceback.format_exc())
    finally:
        QgsProject.instance().clear()
        app.exitQgis()

    failed = [item for item in RESULTS if not item[2]]
    print("")
    print("{0} passed, {1} failed, {2} recorded".format(
        len(RESULTS) - len(failed), len(failed), len(RESULTS)
    ))
    return 0 if not failed and len(RESULTS) == 17 else 1


if __name__ == "__main__":
    sys.exit(run_tests())
