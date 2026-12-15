"""Exercise real Qt controls and worker completion, without dialogs or network."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from pathlib import Path
import json
import sys
import tempfile
import time

import geoquickview
from PySide6 import QtCore, QtGui, QtWidgets as W
from geoquickview.app import MainWindow, MapCrsDialog, directory_writable
from geoquickview.data import inspect, reference, crs_from_file
from geoquickview.samples import create_samples
import numpy as np
from osgeo import gdal


class _FakeSaveDialog:
    """Stand-in for QFileDialog; records the directory the dialog is anchored to."""
    AcceptMode = W.QFileDialog.AcceptMode
    FileMode = W.QFileDialog.FileMode
    anchor_directories = []
    results = []
    last_filename = None

    def __init__(self, parent=None, caption="", directory="", file_filter=""):
        _FakeSaveDialog.anchor_directories.append(Path(directory))

    def setAcceptMode(self, mode):
        pass

    def setFileMode(self, mode):
        pass

    def selectFile(self, name):
        _FakeSaveDialog.last_filename = str(name)

    def exec(self):
        return W.QDialog.DialogCode.Accepted

    def selectedFiles(self):
        return [_FakeSaveDialog.results.pop(0)] if _FakeSaveDialog.results else []

application = W.QApplication([])
for filename in ("msyh.ttc", "segoeui.ttf"):
    path = Path(os.environ.get("WINDIR", "C:/Windows"))/"Fonts"/filename
    if path.is_file():
        QtGui.QFontDatabase.addApplicationFont(str(path))
errors = []
def capture_exception(kind, value, tb):
    errors.append(f"{kind.__name__}: {value}")
    sys.__excepthook__(kind, value, tb)
sys.excepthook = capture_exception
window = MainWindow()
window.show_error = errors.append
window.show()
checks = []

def wait(owner=None):
    owner = owner or window
    deadline = time.monotonic()+25
    while time.monotonic() < deadline:
        application.processEvents()
        time.sleep(.025)  # Release the GIL so Python worker imports can make progress.
        if not owner.jobs and not owner.rendering and not owner.render_timer.isActive():
            return
    import faulthandler
    faulthandler.dump_traceback()
    print("STATE", len(owner.jobs), owner.rendering, owner.render_pending, owner.status.currentMessage(), errors, flush=True)
    raise AssertionError("Qt worker timeout")

wait()
assert window.basemap_enabled.isChecked() and window.basemap_items
assert not window.axes_enabled.isChecked()
assert not window.canvas.getPlotItem().getAxis("bottom").isVisible()
assert not any("离线桌面版" in label.text() for label in window.findChildren(W.QLabel))
from unittest.mock import patch
with patch("geoquickview.app.QtGui.QDesktopServices.openUrl") as open_url:
    window.repository_button.click()
    assert open_url.call_args.args[0].toString() == "https://github.com/E-Golem/GeoQuickView"
checks.append("startup province basemap, no offline badge and GitHub button")
screen = window.screen() or QtGui.QGuiApplication.primaryScreen()
available = screen.availableGeometry()
assert window.width() == available.width()*2//3, (window.size(), available)
assert window.height() == available.height()*2//3, (window.size(), available)
frame = window.frameGeometry()
assert abs(frame.center().x()-available.center().x()) <= 2, (frame, available)
assert abs(frame.center().y()-available.center().y()) <= 2, (frame, available)
checks.append("window opens at two thirds of the screen, centred")
window.resize(1400, 900)
window.findChild(W.QSplitter).setSizes([220, 720, 500])
application.processEvents()
window.axes_enabled.setChecked(True)
wait()
assert window.canvas.getPlotItem().getAxis("bottom").isVisible()
window.axes_enabled.setChecked(False)
wait()
assert not window.canvas.getPlotItem().getAxis("left").isVisible()
checks.append("coordinate axes default off and toggle")

with tempfile.TemporaryDirectory() as directory:
    files = create_samples(directory)
    window.add_layer(inspect(files["raster"]))
    wait()
    assert window.selected()["frame"].data.ndim == 2
    checks.append("raster open and preview")
    item = window.add_property(window.properties, "STATISTICS_STANDARD_DEVIATION_full_name", "1234567890"*100)
    assert item.toolTip(0) == item.text(0) and item.toolTip(1) == item.text(1)
    assert window.properties.textElideMode() == QtCore.Qt.TextElideMode.ElideNone
    def read_dialog(dialog):
        assert dialog.findChild(W.QPlainTextEdit).toPlainText() == item.text(1)
        assert item.text(0) in dialog.windowTitle()
        return W.QDialog.DialogCode.Accepted
    with patch.object(W.QDialog, "exec", new=read_dialog):
        window.property_details(item, 1)
    checks.append("full property names, tooltips and copyable untruncated detail")
    box = window.canvas.getViewBox()
    for factor in (1e-50, 1e50):
        box.scaleBy((factor, factor))
        wait()
        ranges = box.viewRange()
        for axis, limits in zip(ranges, (box.state["limits"]["xRange"], box.state["limits"]["yRange"])):
            span = axis[1]-axis[0]
            assert limits[0]*(1-1e-6) <= span <= limits[1]*(1+1e-6), (span, limits)
    window.fit_current()
    wait()
    checks.append("zoom clamps actual extreme scale attempts")
    window.basemap_enabled.setChecked(False)
    wait()
    assert not window.basemap_items
    window.basemap_enabled.setChecked(True)
    wait()
    assert window.basemap_items
    checks.append("province basemap toggles independently of data")
    window.selector.setCurrentIndex(1)
    wait()
    assert window.selected()["selection"]["bands"] == [2]
    checks.append("band selector")
    window.rgb_enabled.setChecked(True)
    wait()
    assert window.selected()["frame"].data.shape[-1] == 3
    checks.append("RGB")
    window.rgb_enabled.setChecked(False)
    wait()
    window.lower.setValue(280)
    window.upper.setValue(320)
    window.style_changed()
    assert window.selected()["style"]["lower"] == 280
    checks.append("manual colour limits")
    from unittest.mock import patch
    image = window.selected()["items"][0]
    with patch("geoquickview.app.rgba", side_effect=AssertionError("unnecessary recolouring")):
        for opacity in (65, 30, 100):
            window.opacity.setValue(opacity)
            assert window.selected()["items"][0] is image
            assert image.opacity() == window.selected()["style"]["opacity"] == opacity / 100
    checks.append("opacity updates reuse the image without recolouring")
    previous_crs = window.target
    with patch("geoquickview.app.MapCrsDialog.exec", return_value=W.QDialog.DialogCode.Accepted), \
         patch("geoquickview.app.MapCrsDialog.value", return_value="EPSG:3857"), \
         patch("geoquickview.app.change_extent", side_effect=ValueError("test invalid domain")):
        window.choose_crs()
    assert window.target == previous_crs
    assert errors.pop() == "test invalid domain"
    checks.append("failed map projection leaves previous CRS intact")
    with patch("geoquickview.app.MapCrsDialog.exec", return_value=W.QDialog.DialogCode.Accepted), \
         patch("geoquickview.app.MapCrsDialog.value", return_value="EPSG:3857"):
        window.choose_crs()
    wait()
    assert reference(window.target).IsSame(reference("EPSG:3857"))
    assert "3857" in window.crs_label.text() or "Pseudo-Mercator" in window.crs_label.text()
    window.apply_map_crs(previous_crs)
    wait()
    assert reference(window.target).IsSame(reference(previous_crs))
    checks.append("map projection dialog applies a common projection")
    window.layers.currentItem().setCheckState(QtCore.Qt.CheckState.Unchecked)
    wait()
    window.style_changed()
    assert not any(item.isVisible() for item in window.selected()["items"])
    window.layers.currentItem().setCheckState(QtCore.Qt.CheckState.Checked)
    wait()
    checks.append("visibility survives style changes")
    window.add_layer(inspect(files["nc"]))
    wait()
    assert set(window.dimension_spins) == {"time", "level"}
    nc_minimum = window.canvas.getViewBox().state["limits"]["xRange"][0]
    window.layers.setCurrentRow(1)
    wait()
    assert window.canvas.getViewBox().state["limits"]["xRange"][0] < nc_minimum
    window.layers.setCurrentRow(0)
    wait()
    assert window.canvas.getViewBox().state["limits"]["xRange"][0] == nc_minimum
    assert window.selected()["shown_metadata"]["当前变量空间属性"]["X/Y 分辨率"] == [5., 5.]
    window.statistics()
    wait()
    assert window.statistics_property is not None
    window.query_text.setPlainText("old slice")
    window.dimension_spins["time"].setValue(1)
    assert window.statistics_property is None and window.selected()["statistics"] is None
    assert "精确统计（全量，物理值）" not in window.selected()["shown_metadata"]
    assert not window.query_text.toPlainText() and not window.selected()["items"]
    assert window.selected()["frame"] is None
    checks.append("changing a slice immediately invalidates old statistics, query and preview")
    wait()
    window.lower.setValue(250)
    window.upper.setValue(360)
    window.style_changed()
    window.lock_limits.setChecked(True)
    window.dimension_spins["level"].setValue(1)
    wait()
    assert window.selected()["selection"]["indices"] == {"time": 1, "level": 1}
    assert "2026-01-02" in window.dimension_labels["time"].text()
    checks.append("NC slicing and CF time label")
    assert (window.lower.value(), window.upper.value()) == (250, 360)
    from unittest.mock import Mock
    click = Mock()
    click.button.return_value = QtCore.Qt.MouseButton.LeftButton
    click.scenePos.return_value = window.canvas.sceneBoundingRect().center()
    with patch.object(window, "run_job") as submit:
        window.map_clicked(click)
        first = submit.call_args.args[1]
        window.map_clicked(click)
        second = submit.call_args.args[1]
        second({"click": 2})
        first({"click": 1})
        assert json.loads(window.query_text.toPlainText()) == {"click": 2}
        window.statistics()
        late_statistics = submit.call_args.args[1]
        submit.return_value.cancel.is_set.return_value = False
        window.dimension_spins["time"].setValue(2)
        second({"click": 2})
        late_statistics({"old": True})
        assert not window.query_text.toPlainText() and window.selected()["statistics"] is None
    wait()
    checks.append("out-of-order query and statistics callbacks cannot replace current results")
    window.selector.setCurrentText("precipitation")
    wait()
    assert not window.lock_limits.isChecked()
    assert (window.lower.value(), window.upper.value()) != (250, 360)
    checks.append("locked colour limits follow slices and reset on variable changes")
    assert set(window.dimension_spins) == {"time"}
    checks.append("NC variables with different dimensions")
    window.add_layer(inspect(files["vector"]))
    wait()
    window.move_layer(1)
    wait()
    assert window.selected()["layer"].kind == "vector"
    checks.append("layer order")
    window.query_text.setPlainText("仅显示地图单击查询")
    window.statistics()
    wait()
    assert window.query_text.toPlainText() == "仅显示地图单击查询"
    assert window.tabs.currentWidget() is window.properties
    statistics_item = window.statistics_property
    assert statistics_item is not None and statistics_item.text(0) == "精确统计（全量，物理值）"
    assert statistics_item.child(0).text(0) == "要素数"
    assert statistics_item.background(0).style() != QtCore.Qt.BrushStyle.NoBrush
    window.clear_statistics_highlight(statistics_item)
    assert statistics_item.background(0).style() == QtCore.Qt.BrushStyle.NoBrush
    checks.append("exact statistics land in the property tab with a short highlight")

    from unittest.mock import patch
    import geoquickview.app as app_module
    real_render = app_module.render
    cache_calls = []
    def counting_render(*args, **kwargs):
        cache_calls.append(args[0].kind)
        return real_render(*args, **kwargs)
    with patch("geoquickview.app.render", side_effect=counting_render):
        item = window.layers.currentItem()
        item.setCheckState(QtCore.Qt.CheckState.Unchecked)
        wait()
        item.setCheckState(QtCore.Qt.CheckState.Checked)
        wait()
    assert not cache_calls, cache_calls
    checks.append("visibility toggle reuses cached layer previews instead of re-reading")
    # Don't pump Qt events until two identical requests have been queued.
    # Even a very fast worker must still have its completion signal connected.
    old_token = window.basemap_frame_token
    window.canvas.getViewBox().scaleBy((.9, .9))
    window.render_timer.stop()
    window.render_scene()
    pending = window.render_jobs.copy()
    assert "basemap" in pending and window.basemap_frame_token == old_token
    window.render_scene()
    assert window.render_jobs == pending and not any(job.cancel.is_set() for job in pending.values())
    wait()
    assert window.basemap_items and window.basemap_frame_token != old_token
    checks.append("identical pending renders are reused and basemap cache keys follow completed frames")

    independent = MainWindow()
    independent.show_error = errors.append
    independent.show()
    independent.resize(1200, 800)
    application.processEvents()
    independent.add_layer(inspect(files["raster"]))
    independent.add_layer(inspect(files["nc"]))
    def staggered_render(layer, *args, **kwargs):
        time.sleep(1.0 if layer.kind == "raster" else .05)
        return real_render(layer, *args, **kwargs)
    with patch("geoquickview.app.render", side_effect=staggered_render):
        deadline = time.monotonic()+25
        split = None
        while time.monotonic() < deadline:
            application.processEvents()
            time.sleep(.02)
            by_kind = {entry["layer"].kind: entry for entry in independent.entries.values()}
            if by_kind["nc"]["frame"] is not None and by_kind["raster"]["frame"] is None:
                split = by_kind
                break
        assert split is not None, "the NetCDF preview waited for the slow raster layer"
        assert split["raster"]["loading"] and "加载中" in split["raster"]["item"].text()
        wait(independent)
    assert all(entry["frame"] is not None for entry in independent.entries.values())
    independent.close()
    checks.append("layers render in independent jobs with a visible loading state")
    projected = str(Path(directory)/"gui-reprojected.gpkg")
    _FakeSaveDialog.results = [projected]
    with patch("geoquickview.app.W.QDialog.exec", return_value=W.QDialog.DialogCode.Accepted), \
         patch("geoquickview.app.W.QFileDialog", _FakeSaveDialog):
        window.reproject_dialog()
        wait()
    assert Path(projected).is_file()
    opened_path = window.selected()["layer"].path
    assert Path(opened_path).samefile(projected), (opened_path, projected)
    checks.append("reprojection dialog saves and opens result")
    map_file = str(Path(directory)/"gui-map.png")
    _FakeSaveDialog.results = [map_file]
    _FakeSaveDialog.anchor_directories.clear()
    with patch("geoquickview.app.W.QDialog.exec", return_value=W.QDialog.DialogCode.Accepted), \
         patch("geoquickview.app.W.QFileDialog", _FakeSaveDialog), \
         patch("geoquickview.app.W.QMessageBox.information", return_value=W.QMessageBox.StandardButton.Ok):
        window.export_dialog()
        wait()
    assert Path(map_file).stat().st_size > 5000
    assert _FakeSaveDialog.anchor_directories[-1] == window.output_directory
    checks.append("map export anchors the save dialog to a writable folder and writes PNG")
    assert directory_writable(window.output_directory)
    blocker = Path(directory)/"not-a-folder"
    blocker.write_text("x", encoding="utf-8")
    fallback = str(window.output_directory/"fallback.png")
    _FakeSaveDialog.results = [str(blocker/"map.png"), fallback]
    _FakeSaveDialog.anchor_directories.clear()
    with patch("geoquickview.app.W.QFileDialog", _FakeSaveDialog), \
         patch("geoquickview.app.W.QMessageBox.information") as notice:
        chosen = window.choose_save_path("导出地图", str(blocker/"map.png"), "PNG (*.png)")
    assert chosen == fallback and notice.called
    assert _FakeSaveDialog.anchor_directories[-1] == window.output_directory
    existing = window.output_directory/"exists.png"
    existing.write_bytes(b"x")
    fresh = str(window.output_directory/"fresh.png")
    _FakeSaveDialog.results = [str(existing), fresh]
    _FakeSaveDialog.anchor_directories.clear()
    with patch("geoquickview.app.W.QFileDialog", _FakeSaveDialog), \
         patch("geoquickview.app.W.QMessageBox.information") as notice:
        chosen = window.choose_save_path("导出地图", str(existing), "PNG (*.png)")
    assert chosen == fresh and notice.called
    existing.unlink()
    checks.append("existing output names are re-prompted instead of overwriting")
    with patch("geoquickview.app.W.QMessageBox.exec") as exec_box:
        MainWindow.show_error(window, "Traceback (most recent call last):\nPermissionError: [Errno 13] Permission denied: 'C:\\\\Program Files\\\\x.png'")
    assert exec_box.called
    checks.append("unwritable export folder is explained and retried in the default folder")
    from tests.nc_cases import nc_cases
    cases = nc_cases(directory)
    standalone = MainWindow()
    standalone.show_error = errors.append
    standalone.show()
    standalone.resize(560, 540)
    application.processEvents()
    standalone.add_layer(inspect(files["nc"]))
    wait(standalone)
    assert standalone.basemap_items and not standalone.layer_errors
    height = standalone.canvas.height()
    standalone.map_note.setText("正在更新预览…")
    application.processEvents()
    assert standalone.canvas.height() == height
    standalone.remove_layer()
    wait(standalone)
    checks.append("compact worldwide NC preview settles without a resize loop or missing provinces")
    standalone.resize(1200, 800)
    application.processEvents()
    standalone.add_layer(inspect(cases["auxiliary"]))
    wait(standalone)
    assert standalone.selector.currentText() == "temperature"
    standalone.selector.setCurrentText("auxiliary")
    wait(standalone)
    assert not standalone.target and standalone.selected()["frame"] is not None
    standalone.selector.setCurrentText("temperature")
    wait(standalone)
    assert standalone.target and standalone.selected()["frame"] is not None
    standalone.close()
    checks.append("NC variable switching keeps geographic and index coordinates separate")
    window.add_layer(inspect(cases["profile"]))
    wait()
    assert not window.selector.isEnabled()
    assert "temperature" in window.selected()["shown_metadata"]["变量"]
    assert window.selected()["key"] not in window.layer_errors
    assert "仅查看属性" in window.map_note.text()
    checks.append("metadata-only NetCDF opens without a renderable variable")
    dialog = MapCrsDialog(window, window.crs_label.text(), window.basemap.wkt)
    assert dialog.combo.count() >= 5
    dialog.close()
    assert reference(crs_from_file(files["raster"])).IsSame(reference(inspect(files["raster"]).wkt))
    unref = Path(directory)/"no_crs.tif"
    ds = gdal.GetDriverByName("GTiff").Create(str(unref), 32, 24, 1)
    ds.SetGeoTransform((70, .25, 0, 55, 0, -.25))
    ds.GetRasterBand(1).WriteArray(np.arange(32*24, dtype=np.float32).reshape(24, 32))
    ds = None
    window.add_layer(inspect(unref))
    wait()
    unref_entry = window.selected()
    assert unref_entry["layer"].wkt and unref_entry["frame"] is not None
    assumed = unref_entry["layer"].metadata.get("坐标系（假定）", "")
    assert assumed and "未声明" in assumed
    window.fit_current()
    wait()
    assert np.isfinite(window.selected()["frame"].data).any()
    checks.append("map CRS options and file CRS import; unknown CRS assumed for display")
    broken = Path(directory)/"broken-input.tif"
    broken.write_bytes(b"\x00" * 512)
    assert not errors
    window.open_path(str(broken))
    wait()
    assert len(errors) == 1, errors
    last_line = errors.pop().strip().splitlines()[-1]
    assert last_line.strip() and "Traceback" not in last_line, last_line
    assert window.entries, "the window lost its layers after a malformed file"
    checks.append("malformed file reports a readable error and the window stays usable")
    output = Path("artifacts/gui-controls.png")
    output.parent.mkdir(exist_ok=True)
    window.grab().save(str(output))
    while window.entries:
        window.remove_layer()
        wait()
    assert window.stack.currentIndex() == 1 and window.basemap_items
    window.basemap_enabled.setChecked(False)
    wait()
    assert window.stack.currentIndex() == 0
    checks.append("remove all layers")
    window.close()
assert not errors, errors
Path("artifacts/gui-controls.json").write_text(json.dumps({"checks": checks, "errors": errors}, ensure_ascii=False, indent=2), encoding="utf-8")
print(f"GUI: {len(checks)} checks passed")
