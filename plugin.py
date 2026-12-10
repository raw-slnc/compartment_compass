# -*- coding: utf-8 -*-
import os
import sys

from qgis.core import Qgis, QgsProject, QgsVectorLayer
from qgis.PyQt.QtCore import QCoreApplication, QSettings, Qt, QTranslator
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QDialog, QDockWidget, QVBoxLayout

from .panel_widget import (
    CompartmentCompassDockWidget,
    CompartmentCompassWindow,
    restore_plugin_layer_filter,
)
from .ui_fonts import use_plugin_font


class CompartmentCompass:
    """Compartment Compass プラグインのメインクラス。"""

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.actions = []
        self.menu = self.tr('Compartment Compass')
        self.dock = None
        self.dialog = None
        self.window = None
        self._switching_container = False
        self._translator = None
        self._active_locale = 'en'
        self._layerMenuAction = None

    @staticmethod
    def tr(message):
        return QCoreApplication.translate('CompartmentCompass', message)

    def get_active_locale(self):
        return self._active_locale

    def _remove_translator(self):
        if self._translator:
            QCoreApplication.removeTranslator(self._translator)
            self._translator = None

    def set_language(self, locale):
        if locale is None:
            locale = QSettings().value('compartment_compass/language', 'en')
        else:
            QSettings().setValue('compartment_compass/language', locale)

        self._remove_translator()
        loaded_locale = 'en'
        if locale == 'ja':
            qm_path = os.path.join(
                self.plugin_dir, 'i18n', 'compartment_compass_ja.qm'
            )
            if os.path.exists(qm_path):
                translator = QTranslator()
                if translator.load(qm_path):
                    QCoreApplication.installTranslator(translator)
                    self._translator = translator
                    loaded_locale = 'ja'
        if locale in ('en', 'ja'):
            # 選択言語をボタン表示に反映する（ja訳が未整備でも選択状態自体は保持する）
            loaded_locale = locale
        self._active_locale = loaded_locale

        if self.actions:
            self.actions[0].setText(self.tr('Compartment Compass'))
        if self._layerMenuAction is not None:
            self._layerMenuAction.setText(self.tr('Open in Compartment Compass'))
        if self.dock:
            self.dock.setWindowTitle(self.tr('Compartment Compass'))
        if self.dialog:
            self.dialog.setWindowTitle(self.tr('Compartment Compass'))
        if self.window and hasattr(self.window, 'retranslate_ui'):
            self.window.retranslate_ui()

    def initGui(self):
        self.set_language(None)
        # 絞り込み中にQGISが落ちた・絞り込み中のプロジェクトを保存した、などで
        # レイヤーに残ったこのプラグインのフィルターを外す。起動時に開いている
        # レイヤーと、その後に追加されるレイヤー（プロジェクトを開いたとき・
        # レイヤーの複製を含む）が対象。
        for layer in QgsProject.instance().mapLayers().values():
            restore_plugin_layer_filter(layer)
        QgsProject.instance().layersAdded.connect(self._restore_left_filters)
        icon_path = os.path.join(self.plugin_dir, 'icon.svg')
        action = QAction(
            QIcon(icon_path),
            self.tr('Compartment Compass'),
            self.iface.mainWindow(),
        )
        action.triggered.connect(self.run)
        self.iface.addVectorToolBarIcon(action)
        self.iface.addPluginToVectorMenu(self.menu, action)
        self.actions.append(action)

        # レイヤーパネルの右クリックメニュー「Compartment Compass で開く」。
        # プラグインで扱えるレイヤー（ジオメトリのあるベクタ。レイヤー選択の
        # 一覧と同じ条件）にだけ出すため、レイヤーごとに付ける。
        self._layerMenuAction = QAction(
            QIcon(icon_path),
            self.tr('Open in Compartment Compass'),
            self.iface.mainWindow(),
        )
        self._layerMenuAction.triggered.connect(self._open_from_layer_tree)
        self.iface.addCustomActionForLayerType(
            self._layerMenuAction, '', Qgis.LayerType.Vector, False
        )
        self._add_layer_menu_action(QgsProject.instance().mapLayers().values())
        QgsProject.instance().layersAdded.connect(self._add_layer_menu_action)

    @staticmethod
    def _restore_left_filters(layers):
        for layer in layers:
            restore_plugin_layer_filter(layer)

    @staticmethod
    def _can_open_layer(layer):
        return (
            isinstance(layer, QgsVectorLayer)
            and layer.geometryType() != Qgis.GeometryType.Null
        )

    def _add_layer_menu_action(self, layers):
        if self._layerMenuAction is None:
            return
        for layer in layers:
            if self._can_open_layer(layer):
                self.iface.addCustomActionForLayer(self._layerMenuAction, layer)

    def _open_from_layer_tree(self):
        layer = self.iface.layerTreeView().currentLayer()
        if not self._can_open_layer(layer):
            return
        self.run()
        if self.window is not None:
            self.window.select_layer(layer.id())

    def unload(self):
        self._remove_translator()
        try:
            QgsProject.instance().layersAdded.disconnect(
                self._restore_left_filters
            )
        except (TypeError, RuntimeError):
            pass

        if self._layerMenuAction is not None:
            try:
                QgsProject.instance().layersAdded.disconnect(
                    self._add_layer_menu_action
                )
            except (TypeError, RuntimeError):
                pass
            self.iface.removeCustomActionForLayerType(self._layerMenuAction)
            self._layerMenuAction.deleteLater()
            self._layerMenuAction = None

        for action in self.actions:
            self.iface.removePluginVectorMenu(self.menu, action)
            self.iface.removeVectorToolBarIcon(action)
        self.actions = []

        if self.window:
            self.window.cleanup()
        if self.dialog:
            self._save_dialog_geometry()
            self.dialog.hide()
            self.dialog.deleteLater()
            self.dialog = None
        if self.dock:
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
        self.window = None

    def _ensure_window(self):
        if self.window is None:
            self.window = CompartmentCompassWindow(
                self.iface,
                set_language_callback=self.set_language,
                get_language_callback=self.get_active_locale,
            )
            self.window.set_window_mode_callback(self._set_window_mode)

    def _create_dock(self):
        if self.dock is not None:
            return
        self._ensure_window()
        self.dock = CompartmentCompassDockWidget(
            self.tr('Compartment Compass'), self.iface.mainWindow()
        )
        self.dock.setObjectName('CompartmentCompassDock')
        # ドックのタイトルもパネルと同じ文字の大きさにする（ui_fonts）
        use_plugin_font(self.dock)
        self.dock.setWidget(self.window)
        self.window.attach_dock_widget(self.dock)
        self.dock.setAllowedAreas(
            Qt.DockWidgetArea.TopDockWidgetArea
            | Qt.DockWidgetArea.BottomDockWidgetArea
        )
        self.dock.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
        )
        self.iface.addDockWidget(
            Qt.DockWidgetArea.BottomDockWidgetArea, self.dock
        )

    def _create_dialog(self):
        if self.dialog is not None:
            return
        self._ensure_window()
        flags = Qt.WindowType.Window
        if sys.platform == "darwin":
            # macOS: Qt は普通の窓を全画面の「主」窓（NSWindowCollectionBehavior
            # FullScreenPrimary）にするため、QGIS が全画面のとき別ウィンドウが別の
            # 全画面スペースに出る。CustomizeWindowHint を付けると「補助」窓になり、
            # 全画面の QGIS と同じスペースに出る（緑のボタンは全画面でなく拡大）。
            # CustomizeWindowHint を付けるとタイトルバーとボタンの指定が要る。
            # 既定のフラグに足すと WindowFullscreenButtonHint（全画面ボタン）が
            # 残り「主」窓のままになるので、一から組み立てる。
            flags = (
                Qt.WindowType.Window
                | Qt.WindowType.CustomizeWindowHint
                | Qt.WindowType.WindowTitleHint
                | Qt.WindowType.WindowSystemMenuHint
                | Qt.WindowType.WindowMinMaxButtonsHint
                | Qt.WindowType.WindowCloseButtonHint
            )
        self.dialog = QDialog(None, flags)
        self.dialog.setObjectName('CompartmentCompassWindow')
        self.dialog.setWindowTitle(self.tr('Compartment Compass'))
        layout = QVBoxLayout(self.dialog)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.window)
        self.window.attach_window_dialog(self.dialog)
        self.window.show()
        geometry = QSettings().value(
            'compartment_compass/window_geometry', None
        )
        if geometry:
            self.dialog.restoreGeometry(geometry)
        else:
            self.dialog.resize(1200, 600)
        self.dialog.finished.connect(self._on_dialog_finished)

    def _save_dialog_geometry(self):
        if self.dialog is not None:
            QSettings().setValue(
                'compartment_compass/window_geometry',
                self.dialog.saveGeometry(),
            )

    def _set_window_mode(self, enabled):
        self._ensure_window()
        self._switching_container = True
        try:
            if enabled:
                if self.dock is not None:
                    self.dock.setWidget(None)
                    self.iface.removeDockWidget(self.dock)
                    self.dock.deleteLater()
                    self.dock = None
                self._create_dialog()
                self.dialog.show()
                self.dialog.raise_()
                self.dialog.activateWindow()
            else:
                if self.dialog is not None:
                    self._save_dialog_geometry()
                    layout = self.dialog.layout()
                    if layout is not None:
                        layout.removeWidget(self.window)
                    self.window.setParent(None)
                    self.dialog.hide()
                    self.dialog.deleteLater()
                    self.dialog = None
                self._create_dock()
                self.window.show()
                self.dock.show()
                self.dock.raise_()
        finally:
            self._switching_container = False

    def _on_dialog_finished(self, *_args):
        if self._switching_container or self.window is None:
            return
        self._save_dialog_geometry()

    def run(self):
        """プラグインを実行する。ドックまたは別ウィンドウを表示する。"""
        if self.dialog is not None:
            self.dialog.show()
            self.dialog.raise_()
            self.dialog.activateWindow()
            return

        if self.dock is None:
            self._create_dock()

        if self.dock.isVisible():
            self.dock.raise_()
        else:
            self.dock.show()
            self.dock.raise_()
