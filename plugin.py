# -*- coding: utf-8 -*-
"""
Main plugin entry: toolbar button and dockable dialog launcher.
"""

import os

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction

from .ui_dialog import TAArcViewshedDialog
from .symbology_dialog import ViewshedSymbologyDialog
from .temporal_dialog import CombinedViewshedTemporalDialog
from .temporal_engine import CombinedViewshedTemporalViewer


class TAArcViewshedAnalysisPlugin:
    """QGIS plugin interface for Cell Site Data Analyser."""

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.actions = []
        self.menu = "&Cell Site Data Analyser"
        self.toolbar = self.iface.addToolBar("Cell Site Analyser")
        self.toolbar.setObjectName("CellSiteAnalyserToolbar")
        self.dialog = None
        self.symbology_dialog = None
        self.temporal_dialog = None
        self.temporal_viewer = None

    def tr(self, message):
        return self.iface.mapCanvas().tr(message) if hasattr(self.iface.mapCanvas(), "tr") else message

    def add_action(
        self,
        icon,
        text,
        callback,
        enabled_flag=True,
        add_to_menu=True,
        add_to_toolbar=True,
        status_tip=None,
        whats_this=None,
        parent=None,
    ):
        action = QAction(icon, text, parent or self.iface.mainWindow())
        action.triggered.connect(callback)
        action.setEnabled(enabled_flag)

        if status_tip:
            action.setStatusTip(status_tip)
        if whats_this:
            action.setWhatsThis(whats_this)

        if add_to_toolbar:
            self.toolbar.addAction(action)
        if add_to_menu:
            self.iface.addPluginToMenu(self.menu, action)

        self.actions.append(action)
        return action

    def initGui(self):
        icon_path_main = os.path.join(self.plugin_dir, "icons", "icon_analyser.svg")
        icon_path_symb = os.path.join(self.plugin_dir, "icons", "icon_symbology.svg")
        icon_path_time = os.path.join(self.plugin_dir, "icons", "icon_time_viewer.svg")
        
        icon_main = QIcon(icon_path_main) if os.path.exists(icon_path_main) else QIcon()
        icon_symb = QIcon(icon_path_symb) if os.path.exists(icon_path_symb) else QIcon()
        icon_time = QIcon(icon_path_time) if os.path.exists(icon_path_time) else QIcon()

        self.add_action(
            icon_main,
            text=self.tr("Cell Site Data Analyser"),
            callback=self.run,
            parent=self.iface.mainWindow(),
            status_tip=self.tr("Open Cell Site Data Analyser workflow"),
        )

        self.add_action(
            icon_symb,
            text=self.tr("Manage Viewshed Symbology"),
            callback=self.run_symbology,
            add_to_toolbar=False,
            parent=self.iface.mainWindow(),
            status_tip=self.tr("Apply viewshed raster symbology to layer groups"),
        )

        self.add_action(
            icon_time,
            text=self.tr("Viewshed Time Viewer"),
            callback=self.run_temporal_viewer,
            add_to_toolbar=False,
            parent=self.iface.mainWindow(),
            status_tip=self.tr(
                "Scrub Viewshed arcs and Combined Viewshed layers over time "
                "with a map timestamp label"
            ),
        )

        # Apply the main icon to the parent menu item created in the Plugins dropdown
        plugin_menu = self.iface.pluginMenu()
        if plugin_menu:
            for action in plugin_menu.actions():
                if action.text().replace("&", "") == self.menu.replace("&", ""):
                    action.setIcon(icon_main)
                    break

    def unload(self):
        for action in list(getattr(self, "actions", [])):
            try:
                self.iface.removePluginMenu(self.menu, action)
            except Exception:
                pass
            try:
                self.iface.removeToolBarIcon(action)
            except Exception:
                pass
        self.actions = []

        toolbar = getattr(self, "toolbar", None)
        if toolbar is not None:
            try:
                toolbar.setParent(None)
                toolbar.deleteLater()
            except (RuntimeError, AttributeError):
                pass
            self.toolbar = None

        if getattr(self, "dialog", None) is not None:
            try:
                self.dialog.close()
            except Exception:
                pass
            self.dialog = None

        if getattr(self, "symbology_dialog", None) is not None:
            try:
                self.symbology_dialog.close()
            except Exception:
                pass
            self.symbology_dialog = None

        if getattr(self, "temporal_viewer", None) is not None:
            try:
                self.temporal_viewer.disable()
            except Exception:
                pass
            self.temporal_viewer = None

        if getattr(self, "temporal_dialog", None) is not None:
            try:
                self.temporal_dialog.close()
            except Exception:
                pass
            self.temporal_dialog = None

    def run(self):
        if self.dialog is None:
            self.dialog = TAArcViewshedDialog(self.iface, parent=None)
            self.dialog.setWindowModality(Qt.NonModal)
            self.dialog.setWindowFlag(Qt.Window, True)

        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def run_symbology(self):
        if self.symbology_dialog is None:
            self.symbology_dialog = ViewshedSymbologyDialog(
                self.iface, self.iface.mainWindow()
            )

        self.symbology_dialog.show()
        self.symbology_dialog.raise_()
        self.symbology_dialog.activateWindow()

    def run_temporal_viewer(self):
        if self.temporal_viewer is None:
            self.temporal_viewer = CombinedViewshedTemporalViewer(self.iface)

        if self.temporal_dialog is None:
            self.temporal_dialog = CombinedViewshedTemporalDialog(
                self.iface,
                self.temporal_viewer,
                self.iface.mainWindow(),
            )
            self.temporal_dialog.setWindowModality(Qt.NonModal)

        self.temporal_dialog.show()
        self.temporal_dialog.raise_()
        self.temporal_dialog.activateWindow()
