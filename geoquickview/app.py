"""Native Qt desktop UI. Expensive I/O stays in a bounded worker pool."""
from __future__ import annotations
from copy import deepcopy
from pathlib import Path
import json
import os
import tempfile
import threading
import traceback

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets as W
import pyqtgraph as pg

from . import __version__

from .data import (inspect, render, query, layer_space, change_extent, crs_name,
                   reference, band_info, exact_statistics, reproject, Cancelled, coordinate_unit,
                   crs_from_file)
from .display import limits, rgba, geometry_parts

REPOSITORY_URL = "https://github.com/E-Golem/GeoQuickView"

pg.setConfigOptions(imageAxisOrder="row-major", background="#edf2f5", foreground="#607183", antialias=True)


def text_json(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=lambda v: v.item() if isinstance(v, np.generic) else str(v))


class Signals(QtCore.QObject):
    result = QtCore.Signal(object)
    error = QtCore.Signal(str)
    progress = QtCore.Signal(float)
    finished = QtCore.Signal()


class Worker(QtCore.QRunnable):
    def __init__(self, fn):
        super().__init__()
        self.fn, self.signals, self.cancel = fn, Signals(), threading.Event()

    @QtCore.Slot()
    def run(self):
        try:
            self.signals.result.emit(self.fn(self.cancel, self.signals.progress.emit))
        except Cancelled as exc:
            self.signals.error.emit(str(exc))
        except Exception:
            self.signals.error.emit(traceback.format_exc())
        finally:
            self.signals.finished.emit()


def directory_writable(directory):
    """True when a probe file can be created in the directory (ACL-aware)."""
    directory = Path(directory)
    if not directory.is_dir():
        return False
    probe = directory/f".geoquickview-write-{os.getpid()}-{threading.get_ident()}"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        try:
            probe.unlink()
        except OSError:
            pass
        return False


def unique_output_path(directory, stem, suffix):
    """A non-existing file name so the no-overwrite rule never blocks the first try."""
    candidate = Path(directory)/(stem+suffix)
    index = 1
    while candidate.exists():
        candidate = Path(directory)/f"{stem}_{index}{suffix}"
        index += 1
    return candidate


def default_output_directory():
    """A folder the current user can write to, preferring Documents."""
    candidates = []
    try:
        documents = QtCore.QStandardPaths.writableLocation(
            QtCore.QStandardPaths.StandardLocation.DocumentsLocation)
    except Exception:
        documents = ""
    if documents:
        candidates.append(Path(documents)/"GeoQuickView 导出")
    try:
        candidates.append(Path.home()/"GeoQuickView 导出")
    except RuntimeError:
        pass
    candidates.append(Path(tempfile.gettempdir())/"GeoQuickView 导出")
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        if directory_writable(candidate):
            return candidate
    return Path(tempfile.gettempdir())


class MapCrsDialog(W.QDialog):
    """Pick a common projection, type a custom one, or read it from a file."""

    def __init__(self, parent, current, basemap_wkt):
        super().__init__(parent)
        self.setWindowTitle("地图坐标系")
        self.resize(640, 260)
        layout = W.QVBoxLayout(self)
        form = W.QFormLayout()
        self.combo = W.QComboBox()
        self.combo.setEditable(True)
        for label, value in (
            ("中国省界默认坐标系", basemap_wkt),
            ("WGS 84 地理坐标 (EPSG:4326)", "EPSG:4326"),
            ("Web Mercator (EPSG:3857)", "EPSG:3857"),
            ("CGCS2000 地理坐标 (EPSG:4490)", "EPSG:4490"),
            ("CGCS2000 / 3° 高斯-克吕格 CM 114E (EPSG:4547)", "EPSG:4547"),
            ("WGS 84 / UTM 50N (EPSG:32650)", "EPSG:32650"),
            ("WGS 84 / UTM 51N (EPSG:32651)", "EPSG:32651"),
        ):
            self.combo.addItem(label, value)
        self.combo.setToolTip("可直接输入 EPSG 代码、PROJ 字符串或 WKT")
        form.addRow("地图坐标系", self.combo)
        self.current = W.QLabel("当前：" + current)
        self.current.setWordWrap(True)
        self.current.setObjectName("muted")
        form.addRow(self.current)
        self.preview = W.QLabel("")
        self.preview.setWordWrap(True)
        form.addRow(self.preview)
        layout.addLayout(form)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok | W.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        read = W.QPushButton("从文件读取坐标系…")
        read.setToolTip("读取栅格、矢量（.prj）或 NetCDF 文件的坐标系作为地图坐标系")
        read.clicked.connect(self.read_from_file)
        row = W.QHBoxLayout()
        row.addWidget(read)
        row.addStretch()
        row.addWidget(buttons)
        layout.addLayout(row)
        self.combo.currentIndexChanged.connect(self.refresh)
        self.combo.editTextChanged.connect(self.refresh)
        self.refresh()

    def value(self):
        text = self.combo.currentText().strip()
        index = self.combo.currentIndex()
        if index >= 0 and text == self.combo.itemText(index):
            return self.combo.itemData(index) or text
        return text

    def refresh(self, *_):
        try:
            self.preview.setText("将使用：" + crs_name(self.value()))
        except Exception as exc:
            self.preview.setText("无法解析该坐标系：" + str(exc).splitlines()[-1])

    def read_from_file(self):
        path, _ = W.QFileDialog.getOpenFileName(
            self, "选择带坐标系的文件", "",
            "栅格/矢量/NetCDF (*.tif *.tiff *.img *.vrt *.shp *.gpkg *.geojson *.json *.nc *.nc4 *.cdf);;所有文件 (*)")
        if not path:
            return
        try:
            wkt = crs_from_file(path)
        except Exception as exc:
            W.QMessageBox.warning(self, "读取坐标系失败", str(exc))
            return
        label = f"来自文件：{Path(path).name}（{crs_name(wkt)}）"
        self.combo.addItem(label, wkt)
        self.combo.setCurrentIndex(self.combo.count()-1)
        self.refresh()


class MainWindow(W.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"GeoQuickView  {__version__}")
        self.setAcceptDrops(True)
        self._center_on_screen = False
        self.output_directory = default_output_directory()
        self.pool = QtCore.QThreadPool(self)
        # Layers render independently: keep enough workers that one slow read
        # cannot hold back the others (the early view is what matters).
        self.pool.setMaxThreadCount(max(4, min(8, os.cpu_count() or 4)))
        self.jobs = set()
        self.entries = {}
        self.basemap = inspect(Path(__file__).with_name("assets") / "china_provinces.gpkg")
        self.basemap_items = []
        self.basemap_frame = None
        self.basemap_frame_token = None
        self.target = ""
        self.generation = 0
        self.render_jobs = {}
        self.layer_errors = {}
        self.render_pending = False
        self.operation = None
        self.query_token = None
        self.demo_directory = None
        self.render_timer = QtCore.QTimer(self)
        self.render_timer.setSingleShot(True)
        self.render_timer.setInterval(240)
        self.render_timer.timeout.connect(self.render_scene)
        self._build()
        self._style()
        # A wrapping status message must never resize the canvas and trigger
        # another range change while switching between loading and ready.
        self.map_note.ensurePolished()
        self.map_note.setFixedHeight(2 * self.map_note.fontMetrics().lineSpacing() + 4)
        self.map_note.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Fixed)
        self._menus()
        self.apply_default_geometry()
        self.populate_selection()
        self.show_basemap_home()

    @property
    def rendering(self):
        """True while any layer preview is still being produced."""
        return bool(self.render_jobs)

    @staticmethod
    def _default_screen():
        """The screen under the pointer, falling back to the primary screen."""
        screen = QtGui.QGuiApplication.screenAt(QtGui.QCursor.pos())
        return screen or QtGui.QGuiApplication.primaryScreen()

    def apply_default_geometry(self):
        """Open at two thirds of the available screen area, centred on that screen."""
        screen = self._default_screen()
        if screen is None:
            self.resize(960, 640)
            return
        available = screen.availableGeometry()
        width = max(1, available.width()*2//3)
        height = max(1, available.height()*2//3)
        hint = self.minimumSizeHint()
        self.setMinimumSize(min(width, hint.width()), min(height, hint.height()))
        geometry = QtCore.QRect(0, 0, width, height)
        geometry.moveCenter(available.center())
        self.setGeometry(geometry)
        self._center_on_screen = True

    def showEvent(self, event):
        super().showEvent(event)
        if not self._center_on_screen:
            return
        # Recentre once the native frame exists, so the whole window (title bar
        # included) sits in the middle of the screen rather than its client area.
        self._center_on_screen = False
        screen = self.screen() or self._default_screen()
        if screen is None:
            return
        frame = self.frameGeometry()
        frame.moveCenter(screen.availableGeometry().center())
        self.move(frame.topLeft())

    def _build(self):
        root = W.QWidget()
        self.setCentralWidget(root)
        outer = W.QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        header = W.QWidget()
        header.setObjectName("header")
        bar = W.QHBoxLayout(header)
        bar.setContentsMargins(24, 16, 24, 16)
        brand = W.QLabel("GeoQuickView")
        brand.setObjectName("brand")
        bar.addWidget(brand)
        sub = W.QLabel("地理数据，轻松查看")
        sub.setObjectName("subtitle")
        bar.addWidget(sub)
        bar.addStretch()
        self.repository_button = W.QPushButton("GitHub ↗")
        self.repository_button.setObjectName("repository")
        self.repository_button.setToolTip(REPOSITORY_URL)
        self.repository_button.clicked.connect(lambda: QtGui.QDesktopServices.openUrl(QtCore.QUrl(REPOSITORY_URL)))
        bar.addWidget(self.repository_button)
        outer.addWidget(header)
        toolbar = W.QWidget()
        tools = W.QHBoxLayout(toolbar)
        tools.setContentsMargins(20, 12, 20, 12)
        self.open_button = W.QPushButton("＋  打开数据")
        self.open_button.setObjectName("primary")
        self.open_button.clicked.connect(self.choose_files)
        tools.addWidget(self.open_button)
        for title, callback in (("适配图层  F", self.fit_current), ("精确统计", self.statistics),
                                ("重投影", self.reproject_dialog), ("导出地图", self.export_dialog)):
            button = W.QPushButton(title)
            button.clicked.connect(callback)
            tools.addWidget(button)
        tools.addStretch()
        hint = W.QLabel("拖入文件即可查看")
        hint.setObjectName("muted")
        tools.addWidget(hint)
        outer.addWidget(toolbar)
        splitter = W.QSplitter()
        outer.addWidget(splitter, 1)
        left = W.QWidget()
        left.setObjectName("sidebar")
        left_layout = W.QVBoxLayout(left)
        left_layout.setContentsMargins(16, 14, 16, 14)
        left_title = W.QLabel("数据图层")
        left_title.setObjectName("section")
        left_layout.addWidget(left_title)
        self.layers = W.QListWidget()
        self.layers.setSpacing(5)
        self.layers.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.layers.setTextElideMode(QtCore.Qt.TextElideMode.ElideMiddle)
        self.layers.currentItemChanged.connect(lambda *_: self.populate_selection())
        self.layers.itemChanged.connect(lambda *_: self.request_render())
        left_layout.addWidget(self.layers, 1)
        layer_tools = W.QHBoxLayout()
        for name, callback in (("上移", lambda: self.move_layer(-1)), ("下移", lambda: self.move_layer(1)), ("移除", self.remove_layer)):
            button = W.QPushButton(name)
            button.clicked.connect(callback)
            layer_tools.addWidget(button)
        left_layout.addLayout(layer_tools)
        demo = W.QPushButton("加载合成演示数据")
        demo.clicked.connect(self.open_demo)
        left_layout.addWidget(demo)
        description = W.QLabel("支持 GeoTIFF、NetCDF\nShapefile、GeoJSON、GeoPackage\n\n勾选显示 · 单击选择 · 地图单击查询")
        description.setObjectName("muted")
        description.setWordWrap(True)
        left_layout.addWidget(description)
        splitter.addWidget(left)
        center = W.QWidget()
        center_layout = W.QVBoxLayout(center)
        center_layout.setContentsMargins(12, 12, 12, 12)
        map_bar = W.QHBoxLayout()
        self.crs_label = W.QLabel("地图视图")
        self.crs_label.setObjectName("section")
        map_bar.addWidget(self.crs_label)
        map_bar.addStretch()
        self.basemap_enabled = W.QCheckBox("中国省界")
        self.basemap_enabled.setChecked(True)
        self.basemap_enabled.setToolTip("内置用户提供的省界；无空间参照的数据不叠加底图。")
        self.basemap_enabled.toggled.connect(self.basemap_changed)
        map_bar.addWidget(self.basemap_enabled)
        self.axes_enabled = W.QCheckBox("坐标轴")
        self.axes_enabled.toggled.connect(self.toggle_axes)
        map_bar.addWidget(self.axes_enabled)
        crs_button = W.QPushButton("地图坐标系…")
        crs_button.clicked.connect(self.choose_crs)
        map_bar.addWidget(crs_button)
        center_layout.addLayout(map_bar)
        self.stack = W.QStackedWidget()
        welcome = W.QWidget()
        welcome_layout = W.QVBoxLayout(welcome)
        welcome_layout.addStretch()
        glyph = W.QLabel("GQ")
        glyph.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        glyph.setStyleSheet("font-size: 70px; color: #0d9488;")
        welcome_layout.addWidget(glyph)
        title = W.QLabel("从一个数据文件开始")
        title.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet("font-size: 25px; font-weight: 600;")
        welcome_layout.addWidget(title)
        message = W.QLabel("拖入栅格、气象 NC 或矢量文件\n快速了解属性、数值与空间分布")
        message.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        message.setStyleSheet("font-size: 15px; color: #718096; line-height: 150%;")
        welcome_layout.addWidget(message)
        welcome_layout.addStretch()
        self.stack.addWidget(welcome)
        self.canvas = pg.PlotWidget()
        self.canvas.setAspectLocked(True)
        self.canvas.showGrid(x=False, y=False)
        self.canvas.setMenuEnabled(False)
        self.canvas.getPlotItem().hideButtons()
        self.canvas.setLabel("bottom", "X")
        self.canvas.setLabel("left", "Y")
        self.toggle_axes(False)
        self.canvas.getViewBox().sigRangeChanged.connect(lambda *_: self.request_render())
        self.canvas.scene().sigMouseClicked.connect(self.map_clicked)
        self.canvas.scene().sigMouseMoved.connect(self.mouse_moved)
        self.stack.addWidget(self.canvas)
        center_layout.addWidget(self.stack, 1)
        self.legend = W.QLabel("")
        self.legend.setMinimumHeight(25)
        self.legend.setTextFormat(QtCore.Qt.TextFormat.RichText)
        center_layout.addWidget(self.legend)
        self.map_note = W.QLabel("数据保留在本机，查看不会改写源文件。")
        self.map_note.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.map_note.setObjectName("muted")
        self.map_note.setWordWrap(True)
        center_layout.addWidget(self.map_note)
        splitter.addWidget(center)
        right = W.QWidget()
        right.setObjectName("sidebar")
        right_layout = W.QVBoxLayout(right)
        right_layout.setContentsMargins(16, 14, 16, 14)
        self.active_label = W.QLabel("数据详情")
        self.active_label.setObjectName("section")
        self.active_label.setWordWrap(True)
        right_layout.addWidget(self.active_label)
        self.selector = W.QComboBox()
        self.selector.currentIndexChanged.connect(self.selection_changed)
        right_layout.addWidget(self.selector)
        self.rgb_widget = W.QWidget()
        rgb_layout = W.QHBoxLayout(self.rgb_widget)
        rgb_layout.setContentsMargins(0, 0, 0, 0)
        self.rgb_enabled = W.QCheckBox("RGB")
        self.rgb_enabled.toggled.connect(self.selection_changed)
        rgb_layout.addWidget(self.rgb_enabled)
        self.rgb_bands = []
        for _ in range(3):
            combo = W.QSpinBox()
            combo.setMinimum(1)
            combo.valueChanged.connect(self.selection_changed)
            rgb_layout.addWidget(combo)
            self.rgb_bands.append(combo)
        right_layout.addWidget(self.rgb_widget)
        self.dimensions = W.QWidget()
        self.dimension_form = W.QFormLayout(self.dimensions)
        self.dimension_form.setContentsMargins(0, 0, 0, 0)
        self.dimension_spins = {}
        self.dimension_labels = {}
        right_layout.addWidget(self.dimensions)
        self.tabs = W.QTabWidget()
        self.properties = W.QTreeWidget()
        self.properties.setHeaderLabels(["属性", "值"])
        self.properties.header().setStretchLastSection(False)
        self.properties.header().setMinimumSectionSize(160)
        self.properties.header().setSectionResizeMode(W.QHeaderView.ResizeMode.Interactive)
        self.properties.setColumnWidth(0, 260)
        self.properties.setColumnWidth(1, 360)
        self.properties.setTextElideMode(QtCore.Qt.TextElideMode.ElideNone)
        self.properties.setHorizontalScrollMode(W.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.properties.setAlternatingRowColors(True)
        self.properties.setWordWrap(False)
        self.properties.itemExpanded.connect(lambda _: self.properties.resizeColumnToContents(0))
        self.properties.itemDoubleClicked.connect(self.property_details)
        self.tabs.addTab(self.properties, "属性")
        appearance = W.QWidget()
        style_layout = W.QVBoxLayout(appearance)
        form = W.QFormLayout()
        self.cmap = W.QComboBox()
        self.cmap.addItems(["viridis", "plasma", "inferno", "magma", "terrain", "RdBu_r", "gray"])
        self.cmap.currentTextChanged.connect(self.style_changed)
        form.addRow("色带", self.cmap)
        self.lower, self.upper = W.QDoubleSpinBox(), W.QDoubleSpinBox()
        for control in (self.lower, self.upper):
            control.setDecimals(6)
            control.setRange(-1e30, 1e30)
            control.editingFinished.connect(self.style_changed)
        form.addRow("下限", self.lower)
        form.addRow("上限", self.upper)
        self.lock_limits = W.QCheckBox("切换时间或层次时固定色标范围")
        self.lock_limits.setToolTip("沿用当前上下限，方便对比同一变量的切片。切换变量后自动解除。")
        self.lock_limits.toggled.connect(self.lock_limits_changed)
        form.addRow(self.lock_limits)
        self.opacity = W.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.opacity.setRange(0, 100)
        self.opacity.setValue(100)
        self.opacity.valueChanged.connect(self.opacity_changed)
        form.addRow("透明度", self.opacity)
        style_layout.addLayout(form)
        auto = W.QPushButton("按预览的 2–98% 重设拉伸")
        auto.clicked.connect(self.auto_stretch)
        style_layout.addWidget(auto)
        colour = W.QPushButton("矢量线条颜色…")
        colour.clicked.connect(self.vector_colour)
        style_layout.addWidget(colour)
        self.histogram = pg.PlotWidget()
        self.histogram.setMouseEnabled(x=False, y=False)
        self.histogram.setMaximumHeight(160)
        self.histogram.setLabel("bottom", "物理值（预览抽样）")
        style_layout.addWidget(self.histogram)
        style_layout.addWidget(W.QLabel("此处是预览抽样。\n全量值范围请使用“精确统计”。"))
        style_layout.addStretch()
        # Scroll the style controls so a smaller window can still reach them.
        appearance_scroll = W.QScrollArea()
        appearance_scroll.setWidgetResizable(True)
        appearance_scroll.setFrameShape(W.QFrame.Shape.NoFrame)
        appearance_scroll.setWidget(appearance)
        self.tabs.addTab(appearance_scroll, "显示")
        self.query_text = W.QPlainTextEdit()
        self.query_text.setReadOnly(True)
        self.query_text.setPlaceholderText("单击地图，读取原始分辨率的像元值或附近要素。")
        self.tabs.addTab(self.query_text, "查询")
        right_layout.addWidget(self.tabs, 1)
        details_button = W.QPushButton("查看选中属性全文…")
        details_button.clicked.connect(self.property_details)
        right_layout.addWidget(details_button)
        copy_button = W.QPushButton("复制完整属性")
        copy_button.clicked.connect(self.copy_properties)
        right_layout.addWidget(copy_button)
        splitter.addWidget(right)
        splitter.setSizes([220, 720, 500])
        splitter.setStretchFactor(1, 1)
        self.status = W.QStatusBar()
        self.setStatusBar(self.status)
        self.coordinate = W.QLabel("")
        self.status.addPermanentWidget(self.coordinate)
        self.progress = W.QProgressBar()
        self.progress.setFixedWidth(150)
        self.progress.hide()
        self.status.addPermanentWidget(self.progress)
        self.cancel_button = W.QPushButton("取消任务")
        self.cancel_button.clicked.connect(self.cancel_operation)
        self.cancel_button.hide()
        self.status.addPermanentWidget(self.cancel_button)
        self.status.showMessage("就绪")

    def _style(self):
        self.setStyleSheet("""
        QWidget {font-family: 'Microsoft YaHei UI', 'Segoe UI'; font-size: 12px; color: #243748;}
        QMainWindow, QWidget#sidebar {background: #ffffff;}
        QWidget#header {background: #122c3b;}
        QLabel#brand {color: #f2fbfb; font-size: 23px; font-weight: 700;}
        QLabel#subtitle {color: #b4c7cf; padding-left: 15px;}
        QPushButton#repository {color: #d7f6ee; background: #204151; border-color: #356071;}
        QLabel#section {font-size: 14px; font-weight: 600; padding: 4px 0 9px;}
        QLabel#muted {color: #718397; font-size: 11px;}
        QPushButton {background: #f4f7fa; border: 1px solid #dce5ec; border-radius: 6px; padding: 8px 12px;}
        QPushButton:hover {background: #e6f4f1; border-color: #6cbab1;}
        QPushButton:pressed {background: #d2e9e4;}
        QPushButton#primary {background: #0d9488; border-color: #0d9488; color: white; font-weight: 600;}
        QPushButton#primary:hover {background: #087c73;}
        QComboBox, QSpinBox, QDoubleSpinBox {padding: 6px; border: 1px solid #d8e2ea; border-radius: 5px; background: white;}
        QListWidget {border: none; background: white;}
        QListWidget::item {padding: 10px 5px; border-radius: 6px; background: #f4f7fa;}
        QListWidget::item:selected {background: #dff3ed; color: #075f57;}
        QTreeWidget {border: none; alternate-background-color: #f7f9fb;}
        QTreeWidget::item {padding: 4px 1px;}
        QHeaderView::section {background: #f3f6f9; padding: 7px; border: none; font-weight: 600;}
        QTabWidget::pane {border: 1px solid #e2e8ef; border-radius: 4px;}
        QTabBar::tab {padding: 9px 15px; background: #f5f8fa; border: none;}
        QTabBar::tab:selected {color: #0d8176; background: #e4f4ef;}
        QPlainTextEdit {border: none; background: #f8fafc; padding: 6px; selection-background-color: #a7ddd2;}
        QStatusBar {background: #f5f8fa; border-top: 1px solid #e2e8ef;}
        QSplitter::handle {background: #edf2f6; width: 1px;}
        """)

    def _menus(self):
        menu = self.menuBar().addMenu("文件")
        for name, shortcut, fn in (("打开数据", "Ctrl+O", self.choose_files), ("导出地图", "Ctrl+E", self.export_dialog),
                                    ("加载合成演示数据", "", self.open_demo), ("退出", "Ctrl+Q", self.close)):
            action = menu.addAction(name)
            if shortcut:
                action.setShortcut(shortcut)
            action.triggered.connect(fn)
        fit = QtGui.QShortcut(QtGui.QKeySequence("F"), self)
        fit.activated.connect(self.fit_current)
        about = self.menuBar().addMenu("帮助").addAction("关于 GeoQuickView")
        about.triggered.connect(lambda: W.QMessageBox.about(self, "关于",
            f"GeoQuickView {__version__}\n离线地理数据快看工具\n\n源码：github.com/E-Golem/GeoQuickView\n"
            "本项目 MIT；依赖库保留各自许可，详见发行包 THIRD_PARTY_NOTICES。\n演示数据为合成数据，不是观测数据。"))

    def selected(self):
        item = self.layers.currentItem()
        return self.entries.get(item.data(QtCore.Qt.ItemDataRole.UserRole)) if item else None

    def ordered(self):
        return [self.entries[self.layers.item(i).data(QtCore.Qt.ItemDataRole.UserRole)] for i in range(self.layers.count())]

    def visible(self):
        return [self.entries[self.layers.item(i).data(QtCore.Qt.ItemDataRole.UserRole)]
                for i in reversed(range(self.layers.count()))
                if self.layers.item(i).checkState() == QtCore.Qt.CheckState.Checked]

    def run_job(self, fn, callback, label="", heavy=False, error=None, scene=None):
        worker = Worker(fn)
        self.jobs.add(worker)
        connection = QtCore.Qt.ConnectionType.QueuedConnection
        if scene is None:
            worker.signals.result.connect(callback, connection)
            worker.signals.error.connect(error or self.show_error, connection)
        else:
            # Register before start, including for previews that finish immediately.
            render_key, worker.scene_token = scene
            self.render_jobs[render_key] = worker

            def current():
                return self.render_jobs.get(render_key) is worker and not worker.cancel.is_set()

            worker.signals.result.connect(lambda frame: current() and callback(frame), connection)
            worker.signals.error.connect(lambda message: current() and error(message), connection)
            worker.signals.finished.connect(lambda: self.render_finished(render_key, worker), connection)
        worker.signals.finished.connect(lambda: self.finish_job(worker), connection)
        if heavy:
            if self.operation:
                self.jobs.remove(worker)
                self.status.showMessage("请先完成或取消当前任务。", 4000)
                return
            self.operation = worker
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self.progress.show()
            self.cancel_button.show()
            worker.signals.progress.connect(lambda p: self.progress.setValue(round(p*100)), connection)
        if label:
            self.status.showMessage(label)
        self.pool.start(worker)
        return worker

    def finish_job(self, worker):
        self.jobs.discard(worker)
        if self.operation is worker:
            self.operation = None
            self.progress.hide()
            self.cancel_button.hide()

    def show_error(self, message):
        if "已取消" in message:
            self.status.showMessage("任务已取消", 5000)
            return
        lowered = message.lower()
        if "permission denied" in lowered or "拒绝访问" in message or "errno 13" in lowered:
            box = W.QMessageBox(
                W.QMessageBox.Icon.Warning, "无法写入文件",
                "没有写入所选文件夹的权限。\n"
                "请改选“文档”或桌面下的文件夹，或使用默认导出文件夹：\n"
                f"{self.output_directory}", parent=self)
            box.setDetailedText(message)
            box.exec()
            return
        box = W.QMessageBox(W.QMessageBox.Icon.Warning, "未能完成", message.splitlines()[-1], parent=self)
        box.setDetailedText(message)
        box.exec()

    def choose_save_path(self, title, suggestion, file_filter):
        """Ask for an output path, anchoring the native dialog to a writable directory.

        The static getSaveFileName helper can fall back to the process working
        directory (the exe folder) when its directory argument is not honoured,
        so the dialog is built explicitly and pointed at the folder every time.
        """
        suggestion = Path(suggestion)
        directory = suggestion.parent if suggestion.parent.is_dir() else self.output_directory
        filename = suggestion.name
        for _ in range(3):
            dialog = W.QFileDialog(self, title, str(directory), file_filter)
            dialog.setAcceptMode(W.QFileDialog.AcceptMode.AcceptSave)
            dialog.setFileMode(W.QFileDialog.FileMode.AnyFile)
            dialog.selectFile(filename)
            if dialog.exec() != W.QDialog.DialogCode.Accepted:
                return ""
            selected = dialog.selectedFiles()
            if not selected or not Path(selected[0]).name:
                return ""
            chosen = Path(selected[0])
            if chosen.exists():
                W.QMessageBox.information(
                    self, "文件已存在",
                    f"{chosen.name} 已存在。为避免覆盖已保存的文件，请换一个文件名。")
                directory = chosen.parent
                filename = unique_output_path(chosen.parent, chosen.stem, chosen.suffix).name
                continue
            if directory_writable(chosen.parent):
                return str(chosen)
            W.QMessageBox.information(
                self, "该文件夹不可写",
                f"没有写入权限：\n{chosen.parent}\n\n"
                "请改选“文档”或桌面下的文件夹。\n"
                f"程序默认导出文件夹：\n{self.output_directory}")
            directory = self.output_directory
            filename = chosen.name
        return ""

    def choose_files(self):
        paths, _ = W.QFileDialog.getOpenFileNames(self, "打开地理数据", "",
            "地理数据 (*.tif *.tiff *.nc *.nc4 *.cdf *.shp *.geojson *.json *.gpkg *.vrt *.img *.jp2 *.hdf *.h5);;"
            "所有文件（含无后缀的 WRF/NetCDF） (*)")
        for path in paths:
            self.open_path(path)

    def open_path(self, path):
        self.run_job(lambda *_: inspect(path), self.add_layer, f"正在读取属性：{Path(path).name}")

    def open_demo(self):
        if self.demo_directory is None:
            self.demo_directory = tempfile.TemporaryDirectory(prefix="geoquickview-demo-")
        from .samples import create_samples
        def ready(files):
            for kind in ("raster", "vector"):
                self.open_path(files[kind])
        self.run_job(lambda *_: create_samples(self.demo_directory.name), ready, "正在创建合成演示数据…")

    def assumed_crs(self, layer):
        """Default CRS for files that declare none: geographic if plausible, else the province basemap."""
        bounds = layer.extent
        if bounds and -180 <= bounds[0] and bounds[2] <= 360 and -90 <= bounds[1] and bounds[3] <= 90:
            return reference("EPSG:4326").ExportToWkt()
        return self.basemap.wkt

    def add_layer(self, layer):
        assumed_note = ""
        if not layer.wkt and layer.extent and not layer.metadata.get("索引坐标"):
            assumed = self.assumed_crs(layer)
            layer.wkt = assumed
            layer.metadata["坐标系（假定）"] = crs_name(assumed) + "（原文件未声明坐标系）"
            assumed_note = "坐标系未知，已按" + crs_name(assumed) + "假定显示"
        key = id(layer)
        entry = {"key": key, "layer": layer, "selection": deepcopy(layer.selection),
                 "style": {"cmap": "viridis", "lower": None, "upper": None, "opacity": 1., "line": "#d88720"},
                 "frame": None, "frame_token": None, "want_token": None,
                 "loading": False, "items": [], "statistics": None}
        self.entries[key] = entry
        item = W.QListWidgetItem(self.layer_label(layer))
        item.setToolTip(layer.path)
        item.setData(QtCore.Qt.ItemDataRole.UserRole, key)
        item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(QtCore.Qt.CheckState.Checked)
        entry["item"] = item
        self.layers.insertItem(0, item)
        self.layers.setCurrentItem(item)
        self.stack.setCurrentIndex(1)
        if len(self.entries) == 1:
            self.target = layer.wkt
            self.fit_current()
        self.crs_label.setText("地图视图 · "+crs_name(self.target))
        self.status.showMessage(f"已打开 {layer.name}" + (f"（{assumed_note}）" if assumed_note else ""), 6000)
        if assumed_note:
            self.set_map_note(assumed_note + "；可用“地图坐标系…”修正")
        self.request_render()

    def populate_selection(self):
        self.clear_query()
        entry = self.selected()
        controls = [self.selector, self.rgb_enabled, *self.rgb_bands, self.cmap, self.lower, self.upper,
                    self.lock_limits, self.opacity]
        blockers = [QtCore.QSignalBlocker(control) for control in controls]
        self.selector.clear()
        while self.dimension_form.rowCount():
            self.dimension_form.removeRow(0)
        self.dimension_spins = {}
        self.dimension_labels = {}
        self.nc_grid = None
        self.nc_grid_error = ""
        self.lock_limits.hide()
        self.rgb_widget.hide()
        if not entry:
            self.selector.setEnabled(False)
            self.active_label.setText("数据详情")
            self.populate_properties()
            self.update_histogram()
            self.update_legend()
            return
        layer, selection, style = entry["layer"], entry["selection"], entry["style"]
        self.active_label.setText(layer.name)
        self.selector.addItems(layer.choices)
        self.selector.setEnabled(bool(layer.choices))
        self.selector.setPlaceholderText("" if layer.choices else "无二维变量，仅查看属性")
        if layer.kind == "raster":
            self.selector.setCurrentIndex(selection["bands"][0]-1)
            self.rgb_widget.show()
            self.rgb_enabled.setChecked(len(selection["bands"]) == 3)
            for i, spin in enumerate(self.rgb_bands):
                spin.setMaximum(len(layer.choices))
                spin.setValue(selection["bands"][i] if len(selection["bands"]) == 3 else min(i+1, len(layer.choices)))
        elif layer.kind == "vector":
            self.selector.setCurrentText(selection["layer"])
        else:
            self.selector.setCurrentText(selection.get("variable") or "")
            try:
                from .nc import dimension_label, grid_info
                grid = grid_info(layer.path, selection["variable"]) if selection.get("variable") else {"extra": {}}
                self.nc_grid = grid
                for dim, size in grid["extra"].items():
                    spin = W.QSpinBox()
                    spin.setRange(0, size-1)
                    spin.setValue(selection.get("indices", {}).get(dim, 0))
                    spin.valueChanged.connect(lambda value, dim=dim: self.dimension_changed(dim, value))
                    box = W.QWidget()
                    row = W.QHBoxLayout(box)
                    row.setContentsMargins(0, 0, 0, 0)
                    spin.setKeyboardTracking(False)
                    coordinate = W.QLabel(dimension_label(layer.path, selection["variable"], dim, spin.value()))
                    coordinate.setWordWrap(True)
                    coordinate.setObjectName("muted")
                    row.addWidget(spin, 1)
                    row.addWidget(coordinate, 2)
                    self.dimension_form.addRow(f"{dim} [0…{size-1}]", box)
                    self.dimension_spins[dim] = spin
                    self.dimension_labels[dim] = coordinate
            except ValueError as exc:
                self.nc_grid_error = str(exc)
            self.lock_limits.setVisible(bool(self.dimension_spins))
            self.lock_limits.setChecked(entry.get("lock_limits", False))
        self.cmap.setCurrentText(style["cmap"])
        self.lower.setValue(style["lower"] or 0)
        self.upper.setValue(style["upper"] if style["upper"] is not None else 1)
        self.opacity.setValue(round(style["opacity"]*100))
        del blockers
        self.populate_properties()
        self.update_histogram()
        self.update_legend()
        try:
            if layer.kind == "nc":
                if not self.nc_grid or not selection.get("variable"):
                    return
                wkt, bounds = self.nc_grid["wkt"], self.nc_grid["extent"]
            else:
                wkt, bounds = layer_space(layer, selection)
            if bounds and bool(wkt) == bool(self.target):
                self.update_zoom_limits(change_extent(bounds, wkt, self.target))
        except ValueError:
            pass

    def populate_properties(self):
        self.properties.clear()
        self.preview_property = None
        self.statistics_property = None
        entry = self.selected()
        if not entry:
            return
        md = deepcopy(entry["layer"].metadata)
        if entry["layer"].kind == "raster":
            md["当前波段属性"] = band_info(entry["layer"].path, entry["selection"]["bands"][0])
        if entry["layer"].kind == "nc" and entry["selection"].get("variable"):
            md["当前变量属性"] = md["变量"][entry["selection"]["variable"]]
            md["当前切片索引"] = entry["selection"].get("indices", {})
            # The spatial grid belongs to the variable, not to a time/level index.
            spatial = self.nc_grid
            if spatial is not None:
                md["当前变量空间属性"] = {
                    "坐标系": crs_name(spatial["wkt"]), "坐标系 WKT": spatial["wkt"],
                    "范围": spatial["extent"], "空间坐标单位": coordinate_unit(spatial["wkt"]),
                    "X/Y 分辨率": [spatial["dx"], spatial["dy"]],
                    "宽 × 高": [len(spatial["x"]), len(spatial["y"])],
                    "网格类型": "规则网格" if spatial["regular"] else
                                "非均匀网格：预览按等间距近似显示，查询与统计使用原始坐标"}
            else:
                md["当前变量空间属性"] = {"定位状态": self.nc_grid_error}
            md["当前切片坐标"] = {d: label.text() for d, label in self.dimension_labels.items()}
        if entry["layer"].kind == "nc" and not entry["selection"].get("variable"):
            md["地图预览"] = "没有二维数值变量；全部文件属性仍可查看和复制。"
        if entry.get("statistics") is not None:
            md["精确统计（全量，物理值）"] = entry["statistics"]
        frame = entry["frame"]
        summary = self.preview_summary(entry)
        if entry["layer"].kind != "vector":
            md["当前预览抽样值范围（物理值）"] = summary
        entry["shown_metadata"] = md
        for key, value in md.items():
            self.add_property(self.properties, key, value)
        self.properties.expandToDepth(0)
        # Exact statistics and the preview sample are the two value summaries the
        # user looks for; keep them together at the top of the property tree.
        for index in range(self.properties.topLevelItemCount() - 1, -1, -1):
            item = self.properties.topLevelItem(index)
            if item.text(0) == "当前预览抽样值范围（物理值）":
                self.preview_property = self.properties.takeTopLevelItem(index)
            elif item.text(0) == "精确统计（全量，物理值）":
                self.statistics_property = self.properties.takeTopLevelItem(index)
        if self.preview_property is not None:
            self.preview_property.setExpanded(True)
            self.properties.insertTopLevelItem(0, self.preview_property)
        if self.statistics_property is not None:
            self.statistics_property.setExpanded(True)
            self.properties.insertTopLevelItem(0, self.statistics_property)
        self.properties.resizeColumnToContents(0)

    def add_property(self, parent, key, value):
        if isinstance(value, dict):
            text = text_json(value)
        elif isinstance(value, (list, tuple)):
            text = json.dumps(value, ensure_ascii=False, default=str)
        else:
            text = str(value if value is not None else "未提供")
        item = W.QTreeWidgetItem(parent, [str(key), f"{len(value)} 项" if isinstance(value, dict) else text])
        item.setToolTip(0, str(key))
        item.setToolTip(1, text)
        item.setData(0, QtCore.Qt.ItemDataRole.UserRole, text)
        if isinstance(value, dict):
            for k, v in value.items():
                self.add_property(item, k, v)
        return item

    def property_details(self, item=None, column=0):
        item = item if isinstance(item, W.QTreeWidgetItem) else self.properties.currentItem()
        entry = self.selected()
        if item is None and not entry:
            return
        dialog = W.QDialog(self)
        dialog.setWindowTitle("属性全文 · "+(item.text(0) if item else "全部属性"))
        dialog.resize(800, 520)
        layout = W.QVBoxLayout(dialog)
        name = W.QLabel(item.text(0) if item else entry["layer"].name)
        name.setWordWrap(True)
        layout.addWidget(name)
        content = W.QPlainTextEdit()
        content.setReadOnly(True)
        content.setLineWrapMode(W.QPlainTextEdit.LineWrapMode.NoWrap)
        content.setPlainText(item.data(0, QtCore.Qt.ItemDataRole.UserRole) if item else text_json(entry["shown_metadata"]))
        layout.addWidget(content)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    def invalidate_selection(self, entry):
        """Drop results immediately, before the debounced render can start."""
        entry["statistics"] = None
        if self.operation and getattr(self.operation, "statistics_key", None) == entry["key"]:
            self.cancel_operation()
        entry["frame"] = entry["frame_token"] = entry["want_token"] = None
        worker = self.render_jobs.get(entry["key"])
        if worker:
            worker.cancel.set()
        self.clear_entry(entry)
        if not entry.get("lock_limits"):
            entry["style"]["lower"] = entry["style"]["upper"] = None

    def selection_changed(self, *_):
        entry = self.selected()
        if not entry or self.selector.currentIndex() < 0:
            return
        kind = entry["layer"].kind
        if kind == "raster":
            entry["selection"] = {"bands": [s.value() for s in self.rgb_bands] if self.rgb_enabled.isChecked()
                                  else [self.selector.currentIndex()+1]}
        elif kind == "vector":
            entry["selection"] = {"layer": self.selector.currentText()}
        else:
            old = entry["selection"]
            entry["selection"] = {"variable": self.selector.currentText(),
                                  "indices": old.get("indices", {}) if old["variable"] == self.selector.currentText() else {}}
        entry["lock_limits"] = False
        self.invalidate_selection(entry)
        self.populate_selection()
        if kind == "nc" and len(self.entries) == 1:
            try:
                if not self.nc_grid:
                    raise ValueError(self.nc_grid_error)
                wkt = self.nc_grid["wkt"]
                if bool(wkt) != bool(self.target):
                    self.target = wkt
                    self.crs_label.setText("地图视图 · "+crs_name(self.target))
                self.fit_current()
            except ValueError as exc:
                self.set_map_note(str(exc))
        self.request_render()

    def dimension_changed(self, dim, value):
        entry = self.selected()
        if entry:
            self.clear_query()
            self.invalidate_selection(entry)
            entry["selection"].setdefault("indices", {})[dim] = value
            from .nc import dimension_label
            self.dimension_labels[dim].setText(dimension_label(entry["layer"].path, entry["selection"]["variable"], dim, value))
            self.populate_properties()
            self.update_histogram()
            self.update_legend()
            self.request_render()

    def current_extent(self):
        ranges = self.canvas.getViewBox().viewRange()
        return (ranges[0][0], ranges[1][0], ranges[0][1], ranges[1][1])

    def fit_current(self):
        entry = self.selected()
        if not entry:
            if self.basemap_enabled.isChecked():
                self.show_basemap_home()
            return
        try:
            wkt, bounds = layer_space(entry["layer"], entry["selection"])
            if bounds is None:
                raise ValueError("该图层只有属性可用，无法确定可绘制的空间范围。")
            if bool(wkt) != bool(self.target):
                raise ValueError("未知坐标系图层不能与已定位的地图叠加。请单独打开或核实源坐标系。")
            bounds = change_extent(bounds, wkt, self.target)
            if bounds[0] == bounds[2] or bounds[1] == bounds[3]:
                pad = max(abs(bounds[0]), abs(bounds[1]), 1)*.01
                bounds = (bounds[0]-pad, bounds[1]-pad, bounds[2]+pad, bounds[3]+pad)
            self.update_zoom_limits(bounds)
            self.canvas.disableAutoRange()
            self.canvas.setRange(xRange=(bounds[0], bounds[2]), yRange=(bounds[1], bounds[3]), padding=.025)
            self.request_render()
        except Exception as exc:
            self.set_map_note(str(exc))

    def update_zoom_limits(self, bounds):
        span = max(bounds[2]-bounds[0], bounds[3]-bounds[1], 1e-9)
        entry = self.selected()
        pixels = 4096
        if entry and entry["layer"].kind == "raster":
            pixels = max(entry["layer"].metadata["宽 × 高"])
        elif entry and entry["layer"].kind == "nc" and self.nc_grid and entry["selection"].get("variable"):
            pixels = max(len(self.nc_grid["x"]), len(self.nc_grid["y"]))
        minimum = span / max(pixels, 64) * 4
        maximum = span * 4
        if self.target and self.basemap_enabled.isChecked():
            try:
                base = change_extent(self.basemap.extent, self.basemap.wkt, self.target)
                maximum = max(maximum, (base[2]-base[0])*4, (base[3]-base[1])*4)
            except ValueError:
                pass
        self.canvas.getViewBox().setLimits(minXRange=minimum, minYRange=minimum,
                                           maxXRange=maximum, maxYRange=maximum)

    def toggle_axes(self, enabled):
        for axis in ("bottom", "left"):
            self.canvas.getPlotItem().showAxis(axis, enabled)
        self.canvas.showGrid(x=enabled, y=enabled, alpha=.1)

    def show_basemap_home(self):
        self.target = self.basemap.wkt
        self.stack.setCurrentIndex(1 if self.basemap_enabled.isChecked() else 0)
        self.crs_label.setText("地图视图 · "+crs_name(self.target))
        self.update_zoom_limits(self.basemap.extent)
        x0, y0, x1, y1 = self.basemap.extent
        self.canvas.disableAutoRange()
        self.canvas.setRange(xRange=(x0, x1), yRange=(y0, y1), padding=.025)
        self.request_render()

    def basemap_changed(self, enabled):
        for item in self.basemap_items:
            item.setVisible(enabled and bool(self.target))
        if not self.entries:
            self.show_basemap_home()
        elif self.selected():
            try:
                wkt, bounds = layer_space(self.selected()["layer"], self.selected()["selection"])
                if bounds:
                    self.update_zoom_limits(change_extent(bounds, wkt, self.target))
            except ValueError:
                pass
        self.request_render()

    def paint_basemap(self, frame):
        for item in self.basemap_items:
            self.canvas.removeItem(item)
        self.basemap_items = []
        if frame is None:
            return
        path = QtGui.QPainterPath()
        path.setFillRule(QtCore.Qt.FillRule.OddEvenFill)
        for geometry in frame.geometries:
            for kind, values in geometry_parts(geometry):
                if kind != "point" and len(values):
                    path.moveTo(float(values[0, 0]), float(values[0, 1]))
                    for x, y in values[1:]:
                        path.lineTo(float(x), float(y))
                    path.closeSubpath()
        # Background fill stays below data; thin province boundaries remain visible above rasters.
        fill = W.QGraphicsPathItem(path)
        fill.setPen(pg.mkPen(None))
        fill.setBrush(pg.mkBrush("#e4e9ed"))
        fill.setZValue(-100)
        border = W.QGraphicsPathItem(path)
        border.setPen(pg.mkPen("#64748b", width=1))
        border.setZValue(1000000)
        for item in (fill, border):
            self.canvas.addItem(item)
            item.setVisible(self.basemap_enabled.isChecked() and bool(self.target))
            self.basemap_items.append(item)

    def choose_crs(self):
        dialog = MapCrsDialog(self, crs_name(self.target), self.basemap.wkt)
        if dialog.exec() == W.QDialog.DialogCode.Accepted:
            self.apply_map_crs(dialog.value())

    def apply_map_crs(self, value):
        """Validate and switch the map CRS; returns True when it was applied."""
        try:
            candidate = reference(value).ExportToWkt()
            entry = self.selected()
            if entry:
                source, bounds = layer_space(entry["layer"], entry["selection"])
                if not source or bounds is None:
                    raise ValueError("当前图层的空间参照未知，无法转换地图坐标系。")
                change_extent(bounds, source, candidate)
            elif self.basemap_enabled.isChecked():
                change_extent(self.basemap.extent, self.basemap.wkt, candidate)
            self.clear_query()
            self.target = candidate
            self.crs_label.setText("地图视图 · "+crs_name(self.target))
            if entry:
                self.fit_current()
            else:
                bounds = change_extent(self.basemap.extent, self.basemap.wkt, candidate)
                self.update_zoom_limits(bounds)
                self.canvas.setRange(xRange=(bounds[0], bounds[2]), yRange=(bounds[1], bounds[3]), padding=.025)
                self.request_render()
            return True
        except Exception as exc:
            self.show_error(str(exc))
            return False

    def is_visible(self, entry):
        """Identity check: entry dicts contain arrays and must not be compared by value."""
        return any(candidate is entry for candidate in self.visible())

    def layer_label(self, layer):
        return f"{layer.kind.upper()}  {layer.name}"

    def set_layer_loading(self, entry, loading):
        """Mark a layer as busy in the layer list so 'not ready' reads as busy."""
        item = entry.get("item")
        if item is None:
            return
        blocker = QtCore.QSignalBlocker(self.layers)
        item.setText(self.layer_label(entry["layer"]) + ("  ·  加载中…" if loading else ""))
        del blocker

    def clear_entry(self, entry):
        for item in entry["items"]:
            self.canvas.removeItem(item)
        entry["items"] = []

    def scene_token(self, entry, extent, target):
        """Identity of one rendered preview: viewport, CRS and slice/band choice."""
        return (target, tuple(round(float(value), 9) for value in extent),
                json.dumps(entry["selection"], sort_keys=True, default=str))

    def request_render(self):
        self.generation += 1
        self.render_pending = True
        if self.entries:
            self.set_map_note("正在更新预览…")
        self.render_timer.start()

    def render_scene(self):
        self.render_pending = False
        extent, target = self.current_extent(), self.target
        self.layer_errors = {}
        visible = self.visible()
        tokens = {entry["key"]: self.scene_token(entry, extent, target) for entry in visible}
        if self.basemap_enabled.isChecked() and target:
            tokens["basemap"] = (target, tuple(round(float(value), 9) for value in extent))
        # A visibility or order change need not restart unrelated reads.
        for key, worker in list(self.render_jobs.items()):
            if worker.cancel.is_set() or worker.scene_token != tokens.get(key):
                worker.cancel.set()
                del self.render_jobs[key]
        for entry in self.entries.values():
            if entry["key"] not in tokens:
                entry["loading"] = False
                self.set_layer_loading(entry, False)
                for item in entry["items"]:
                    item.hide()
        for entry in visible:
            if entry["layer"].kind == "nc" and not entry["selection"].get("variable"):
                continue  # Metadata-only datasets have no preview job.
            token = tokens[entry["key"]]
            entry["want_token"] = token
            if entry["frame"] is not None and entry["frame_token"] == token:
                entry["loading"] = False
                self.set_layer_loading(entry, False)
                if entry["items"]:
                    for item in entry["items"]:
                        item.show()
                else:
                    self.paint_entry(entry)
                continue
            if entry["key"] in self.render_jobs:
                continue
            # Never present a previous viewport or slice as if it were current;
            # show the loading state until this layer's own render arrives.
            self.clear_entry(entry)
            entry["frame"] = entry["frame_token"] = None
            entry["loading"] = True
            self.set_layer_loading(entry, True)
            self.start_layer_render(entry, token, extent, target)
        if "basemap" in tokens:
            self.start_basemap_render(tokens["basemap"], extent, target)
        else:
            self.paint_basemap(None)
        self.apply_order()
        self.update_loading_state()
        self.update_legend()
        entry = self.selected()
        if entry and entry["loading"]:
            self.update_histogram()
            self.refresh_preview_property(entry)

    def start_layer_render(self, entry, token, extent, target):
        key = entry["key"]
        layer, selection = entry["layer"], deepcopy(entry["selection"])

        def calculate(cancel, progress):
            return render(layer, selection, target, extent, 1536, cancel=cancel)

        self.run_job(calculate, lambda frame: self.layer_rendered(key, token, frame),
                     error=lambda message: self.layer_failed(key, token, message), scene=(key, token))

    def start_basemap_render(self, token, extent, target):
        if self.basemap_frame_token == token and self.basemap_frame is not None:
            if not self.basemap_items:
                self.paint_basemap(self.basemap_frame)
            return
        if "basemap" in self.render_jobs:
            return
        self.paint_basemap(None)

        def calculate(cancel, progress):
            return render(self.basemap, self.basemap.selection, target, extent, 1536, cancel=cancel)

        def completed(frame):
            self.basemap_frame_token = token
            self.basemap_frame = frame
            self.paint_basemap(frame)
            self.update_loading_state()

        self.run_job(calculate, completed, error=self.basemap_failed, scene=("basemap", token))

    def layer_rendered(self, key, token, frame):
        entry = self.entries.get(key)
        if entry is None or entry["want_token"] != token:
            return
        entry["frame"] = frame
        entry["frame_token"] = token
        entry["loading"] = False
        self.set_layer_loading(entry, False)
        if self.is_visible(entry):
            self.paint_entry(entry)
        self.after_render_update(entry)

    def layer_failed(self, key, token, message):
        entry = self.entries.get(key)
        if entry is None or entry["want_token"] != token:
            return
        if "已取消" in message:
            return  # superseded by a newer render of the same scene
        entry["frame"] = None
        entry["frame_token"] = token
        entry["loading"] = False
        self.set_layer_loading(entry, False)
        self.clear_entry(entry)
        self.layer_errors[key] = message.splitlines()[-1]
        self.after_render_update(entry)

    def basemap_failed(self, message):
        self.layer_errors["basemap"] = "中国省界暂不可绘制：" + message.splitlines()[-1]
        self.update_loading_state()

    def render_finished(self, key, worker):
        if self.render_jobs.get(key) is worker:
            del self.render_jobs[key]
        self.update_loading_state()

    def apply_order(self):
        order = {entry["key"]: index for index, entry in enumerate(self.ordered())}
        count = len(order)
        for entry in self.entries.values():
            for item in entry["items"]:
                item.setZValue(count - order.get(entry["key"], 0) - 1)

    def set_map_note(self, text):
        self.map_note.setText(text)
        self.map_note.setToolTip(text)

    def update_loading_state(self):
        busy = [entry["layer"].name for entry in self.visible() if entry["loading"]]
        if busy:
            self.set_map_note(f"正在加载 {len(busy)} 个图层：" + "、".join(busy))
            return
        notes = [entry["frame"].note for entry in self.visible() if entry["frame"] is not None]
        for entry in self.visible():
            if entry["layer"].kind == "nc" and not entry["selection"].get("variable"):
                notes.append(f'{entry["layer"].name}：没有二维数值变量，当前仅查看属性。')
        for key, message in self.layer_errors.items():
            if key == "basemap":
                notes.append(message)
            elif key in self.entries:
                notes.append(f'{self.entries[key]["layer"].name}：{message}')
        self.set_map_note("  ·  ".join(dict.fromkeys(notes)) or "没有勾选可见图层")

    def after_render_update(self, entry):
        self.update_loading_state()
        self.update_legend()
        if self.selected() is entry:
            self.update_histogram()
            self.refresh_preview_property(entry)

    def refresh_preview_property(self, entry):
        summary = self.preview_summary(entry)
        if "shown_metadata" not in entry:
            return
        entry["shown_metadata"]["当前预览抽样值范围（物理值）"] = summary
        item = getattr(self, "preview_property", None)
        if item is not None:
            item.setText(1, f"{len(summary)} 项")
            item.takeChildren()
            for key, value in summary.items():
                self.add_property(item, key, value)
            item.setToolTip(1, text_json(summary))
            item.setData(0, QtCore.Qt.ItemDataRole.UserRole, text_json(summary))

    def paint_entry(self, entry):
        for item in entry["items"]:
            self.canvas.removeItem(item)
        entry["items"] = []
        frame = entry["frame"]
        if frame is None:
            return
        style = entry["style"]
        order = list(reversed(self.ordered())).index(entry)
        if frame.data is not None:
            style["lower"], style["upper"] = limits(frame.data, style["lower"], style["upper"])
            image = pg.ImageItem(rgba(frame.data, style["cmap"], style["lower"], style["upper"]))
            nx, ny = frame.data.shape[1], frame.data.shape[0]
            x0, y0, x1, y1 = frame.extent
            transform = QtGui.QTransform()
            transform.translate(x0, y1)
            transform.scale((x1-x0)/nx, -(y1-y0)/ny)
            image.setTransform(transform)
            image.setZValue(order)
            image.setOpacity(style["opacity"])
            self.canvas.addItem(image)
            entry["items"].append(image)
            image.setVisible(self.is_visible(entry))
        else:
            path = QtGui.QPainterPath()
            point_x, point_y = [], []
            for geometry in frame.geometries:
                for kind, values in geometry_parts(geometry):
                    if not len(values):
                        continue
                    if kind == "point":
                        point_x.extend(values[:, 0])
                        point_y.extend(values[:, 1])
                    else:
                        path.moveTo(float(values[0, 0]), float(values[0, 1]))
                        for x, y in values[1:]:
                            path.lineTo(float(x), float(y))
            item = W.QGraphicsPathItem(path)
            item.setPen(pg.mkPen(style["line"], width=1.6))
            item.setZValue(order)
            item.setOpacity(style["opacity"])
            self.canvas.addItem(item)
            entry["items"].append(item)
            item.setVisible(self.is_visible(entry))
            if point_x:
                points = pg.ScatterPlotItem(point_x, point_y, size=6, brush=style["line"], pen=None)
                points.setZValue(order)
                points.setOpacity(style["opacity"])
                self.canvas.addItem(points)
                entry["items"].append(points)
                points.setVisible(self.is_visible(entry))
        if self.selected() is entry and frame.data is not None:
            blockers = [QtCore.QSignalBlocker(self.lower), QtCore.QSignalBlocker(self.upper)]
            self.lower.setValue(style["lower"])
            self.upper.setValue(style["upper"])

    def lock_limits_changed(self, checked):
        entry = self.selected()
        if entry:
            entry["lock_limits"] = checked

    def opacity_changed(self, value):
        entry = self.selected()
        if entry:
            entry["style"]["opacity"] = value / 100
            for item in entry["items"]:
                item.setOpacity(value / 100)

    def style_changed(self, *_):
        entry = self.selected()
        if not entry:
            return
        entry["style"].update(cmap=self.cmap.currentText(), lower=self.lower.value(),
                              upper=self.upper.value())
        self.paint_entry(entry)
        self.update_legend()

    def auto_stretch(self):
        entry = self.selected()
        if entry and entry["frame"] and entry["frame"].data is not None:
            entry["style"]["lower"] = entry["style"]["upper"] = None
            self.paint_entry(entry)
            self.update_legend()

    def vector_colour(self):
        entry = self.selected()
        if entry:
            colour = W.QColorDialog.getColor(QtGui.QColor(entry["style"]["line"]), self, "矢量线条颜色")
            if colour.isValid():
                entry["style"]["line"] = colour.name()
                self.paint_entry(entry)

    def update_histogram(self):
        self.histogram.clear()
        entry = self.selected()
        if not entry or entry["frame"] is None or entry["frame"].data is None:
            return
        data = entry["frame"].data
        finite = data[np.isfinite(data)]
        if finite.size:
            values, edges = np.histogram(finite[::max(1, finite.size//200000)], bins=64)
            self.histogram.plot(edges, values, stepMode="center", fillLevel=0,
                                pen="#0d9488", brush=pg.mkBrush(13, 148, 136, 80))

    def move_layer(self, direction):
        row = self.layers.currentRow()
        new = row+direction
        if 0 <= new < self.layers.count():
            item = self.layers.takeItem(row)
            self.layers.insertItem(new, item)
            self.layers.setCurrentItem(item)
            self.request_render()

    def remove_layer(self):
        item = self.layers.currentItem()
        if item is None:
            return
        blocker = QtCore.QSignalBlocker(self.layers)
        key = item.data(QtCore.Qt.ItemDataRole.UserRole)
        entry = self.entries[key]
        self.layers.takeItem(self.layers.row(item))
        self.entries.pop(key)
        worker = self.render_jobs.pop(key, None)
        if worker is not None:
            worker.cancel.set()
        self.layer_errors.pop(key, None)
        self.clear_entry(entry)
        del blocker
        self.populate_selection()
        self.request_render()
        if not self.entries:
            self.show_basemap_home()

    def mouse_moved(self, position):
        if self.canvas.sceneBoundingRect().contains(position):
            point = self.canvas.getViewBox().mapSceneToView(position)
            self.coordinate.setText(f"X  {point.x():.5f}    Y  {point.y():.5f}")

    def clear_query(self):
        self.query_token = None
        self.query_text.clear()
        if self.status.currentMessage() == "正在读取原始分辨率数据…":
            self.status.clearMessage()

    def map_clicked(self, event):
        entry = self.selected()
        if not entry or event.button() != QtCore.Qt.MouseButton.LeftButton:
            return
        point = self.canvas.getViewBox().mapSceneToView(event.scenePos())
        layer, selection, target = entry["layer"], deepcopy(entry["selection"]), self.target
        self.query_text.clear()
        token = self.query_token = object()

        def ready(value):
            if token is self.query_token:
                self.query_text.setPlainText(text_json(value))
                self.tabs.setCurrentWidget(self.query_text)
                self.status.showMessage("查询完成", 3000)

        def failed(message):
            if token is self.query_token:
                self.show_error(message)

        self.run_job(lambda *_: query(layer, selection, point.x(), point.y(), target), ready,
                     "正在读取原始分辨率数据…", error=failed)

    def copy_properties(self):
        entry = self.selected()
        if entry:
            W.QApplication.clipboard().setText(text_json(entry.get("shown_metadata", entry["layer"].metadata)))
            self.status.showMessage("属性已复制", 3000)

    def statistics(self):
        entry = self.selected()
        if not entry:
            return
        layer, selection, key = entry["layer"], deepcopy(entry["selection"]), entry["key"]

        def ready(value):
            target = self.entries.get(key)
            if worker.cancel.is_set():
                self.status.showMessage("统计已取消", 3000)
                return
            if target is None or target["selection"] != selection:
                return
            target["statistics"] = value
            if self.selected() is target:
                self.populate_properties()
                self.reveal_statistics()
            self.status.showMessage("精确统计完成，结果位于“属性”标签页", 6000)

        worker = self.run_job(lambda cancel, progress: exact_statistics(layer, selection, cancel, progress),
                              ready, "正在全量计算当前选择的统计…", heavy=True)
        if worker:
            worker.statistics_key = key

    def reveal_statistics(self):
        """Switch to the property tab and point at the fresh exact statistics."""
        self.tabs.setCurrentWidget(self.properties)
        item = getattr(self, "statistics_property", None)
        if item is None:
            return
        self.properties.scrollToItem(item, W.QAbstractItemView.ScrollHint.PositionAtCenter)
        for column in (0, 1):
            item.setBackground(column, QtGui.QBrush(QtGui.QColor("#fff3b0")))
            item.setForeground(column, QtGui.QBrush(QtGui.QColor("#7c4a03")))
        QtCore.QTimer.singleShot(2400, lambda: self.clear_statistics_highlight(item))

    @staticmethod
    def clear_statistics_highlight(item):
        try:
            for column in (0, 1):
                item.setBackground(column, QtGui.QBrush())
                item.setForeground(column, QtGui.QBrush())
        except RuntimeError:
            pass  # The tree was rebuilt before the highlight expired.

    def cancel_operation(self):
        if self.operation:
            self.operation.cancel.set()
            self.status.showMessage("正在取消，等待当前数据块结束…")

    def reproject_dialog(self):
        entry = self.selected()
        if not entry:
            return
        dialog = W.QDialog(self)
        dialog.setWindowTitle("重投影 · 保存为新文件")
        dialog.resize(500, 300)
        layout = W.QFormLayout(dialog)
        source = W.QLabel(crs_name(layer_space(entry["layer"], entry["selection"])[0]))
        source.setWordWrap(True)
        layout.addRow("源坐标系", source)
        target = W.QComboBox()
        target.setEditable(True)
        target.addItems(["EPSG:4326", "EPSG:3857", "EPSG:4490"])
        layout.addRow("目标坐标系", target)
        method = W.QComboBox()
        for label, value in (("最近邻（保留类别/原始值）", "near"), ("双线性（连续量）", "bilinear"), ("三次卷积（连续量）", "cubic")):
            method.addItem(label, value)
        layout.addRow("重采样", method)
        all_bands = W.QCheckBox("处理全部波段（大文件可能耗时较长）")
        all_bands.setVisible(entry["layer"].kind == "raster")
        layout.addRow(all_bands)
        suffix = ".gpkg" if entry["layer"].kind == "vector" else ".tif"
        info = W.QLabel(f"输出 {suffix}；NC 输出当前变量和切片。\n源文件不会改写。")
        info.setWordWrap(True)
        layout.addRow(info)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok | W.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec() != W.QDialog.DialogCode.Accepted:
            return
        source = Path(entry["layer"].path)
        folder = source.parent if directory_writable(source.parent) else self.output_directory
        destination = self.choose_save_path(
            "选择新输出文件", unique_output_path(folder, source.stem+"_reprojected", suffix),
            f"输出文件 (*{suffix})")
        if not destination:
            return
        if not Path(destination).suffix:
            destination += suffix
        layer, selection = entry["layer"], deepcopy(entry["selection"])
        if layer.kind == "raster" and all_bands.isChecked():
            selection["bands"] = list(range(1, len(layer.choices)+1))
        target_value, resampling = target.currentText(), method.currentData()
        def ready(path):
            self.open_path(path)
            self.status.showMessage("重投影完成："+path, 8000)
        self.run_job(lambda cancel, progress: reproject(layer, selection, destination, target_value, resampling, cancel, progress),
                     ready, "正在重投影…", heavy=True)

    def export_dialog(self):
        if not self.visible() and not (self.basemap_enabled.isChecked() and self.target):
            W.QMessageBox.information(self, "没有可导出的图层",
                                      "请先打开数据并勾选可见图层，或启用中国省界底图。")
            self.status.showMessage("没有可导出的图层", 6000)
            return
        dialog = W.QDialog(self)
        dialog.setWindowTitle("通用研究区地图")
        dialog.resize(520, 580)
        form = W.QFormLayout(dialog)
        title = W.QLineEdit(Path(self.selected()["layer"].name).stem if self.selected() else "研究区地图")
        form.addRow("标题", title)
        width, height = W.QDoubleSpinBox(), W.QDoubleSpinBox()
        for control, value in ((width, 20), (height, 15)):
            control.setRange(5, 100)
            control.setValue(value)
        form.addRow("宽度（cm）", width)
        form.addRow("高度（cm）", height)
        dpi, font = W.QSpinBox(), W.QSpinBox()
        dpi.setRange(72, 1200)
        dpi.setValue(300)
        font.setRange(6, 36)
        font.setValue(10)
        form.addRow("DPI", dpi)
        form.addRow("字体大小（pt）", font)
        bounds = self.current_extent()
        extent_fields = []
        for label, value in zip(("最小 X", "最小 Y", "最大 X", "最大 Y"), bounds):
            control = W.QDoubleSpinBox()
            control.setRange(-1e30, 1e30)
            control.setDecimals(6)
            control.setValue(value)
            form.addRow(label, control)
            extent_fields.append(control)
        grid, scale, boundaries = W.QCheckBox("经纬网"), W.QCheckBox("比例尺"), W.QCheckBox("包含可见矢量边界")
        for control in (grid, scale, boundaries):
            control.setChecked(True)
            form.addRow(control)
        note = W.QLabel("采用当前可见图层、变量/切片、色带与拉伸。\n未知坐标系不绘制地理比例尺。")
        note.setWordWrap(True)
        form.addRow(note)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.StandardButton.Ok | W.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != W.QDialog.DialogCode.Accepted:
            return
        selected = self.selected()
        stem = Path(selected["layer"].name).stem if selected else "map"
        destination = self.choose_save_path(
            "导出地图", unique_output_path(self.output_directory, stem or "map", ".png"),
            "PNG (*.png);;PDF (*.pdf)")
        if not destination:
            return
        if not Path(destination).suffix:
            destination += ".png"
        entries = [(entry["layer"], deepcopy(entry["selection"]), deepcopy(entry["style"]))
                   for entry in self.visible() if boundaries.isChecked() or entry["layer"].kind != "vector"]
        if boundaries.isChecked() and self.basemap_enabled.isChecked() and self.target:
            entries.append((self.basemap, self.basemap.selection, {"line": "#64748b", "opacity": 1.}))
        if not entries:
            self.show_error("没有可导出的图层。")
            return
        from .export import export_map
        arguments = dict(extent=tuple(control.value() for control in extent_fields), wkt=self.target,
                         destination=destination, title=title.text(), width_cm=width.value(), height_cm=height.value(),
                         dpi=dpi.value(), font_size=font.value(), grid=grid.isChecked(), scalebar=scale.isChecked())
        def ready(path):
            self.status.showMessage("地图已保存："+path, 10000)
            W.QMessageBox.information(self, "地图已导出", path)
        self.run_job(lambda cancel, progress: export_map(entries, **arguments, cancel=cancel, progress=progress),
                     ready, "正在生成地图…", heavy=True)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        for url in event.mimeData().urls():
            if url.isLocalFile():
                self.open_path(url.toLocalFile())
        event.acceptProposedAction()

    def closeEvent(self, event):
        self.render_timer.stop()
        for job in self.jobs:
            job.cancel.set()
        if not self.pool.waitForDone(3000):
            self.status.showMessage("正在结束后台任务，请稍后关闭。")
            event.ignore()
            return
        if self.demo_directory:
            self.demo_directory.cleanup()
        event.accept()

    def update_legend(self):
        entry = self.selected()
        candidates = ([entry] if entry and self.is_visible(entry) else []) + list(reversed(self.visible()))
        entry = next((e for e in candidates if e["frame"] is not None and e["frame"].data is not None
                      and e["frame"].data.ndim == 2), None)
        if not entry:
            self.legend.clear()
            return
        from matplotlib import colormaps
        import html
        style, frame = entry["style"], entry["frame"]
        lo, hi = limits(frame.data, style["lower"], style["upper"])
        colours = [QtGui.QColor.fromRgbF(*colormaps[style["cmap"]](x)[:3]).name() for x in np.linspace(0, 1, 16)]
        blocks = "".join(f'<span style="background:{colour};">&nbsp;&nbsp;</span>' for colour in colours)
        self.legend.setText(f'{html.escape(entry["layer"].name)} &nbsp; {lo:.5g} &nbsp; {blocks} &nbsp; {hi:.5g} '
                            f'&nbsp; {html.escape(frame.unit)}')


    def preview_summary(self, entry):
        frame = entry["frame"]
        if frame is None or frame.data is None:
            return {"状态": "未生成栅格预览"}
        values = frame.data[np.isfinite(frame.data)]
        count = np.isfinite(frame.data).all(axis=-1).sum() if frame.data.ndim == 3 else values.size
        return {"模式": "预览图像统计，未扫描源数据全量", "有效预览像素": int(count),
                "最小值": float(values.min()) if values.size else None,
                "最大值": float(values.max()) if values.size else None}
