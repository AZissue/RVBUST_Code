import json
import os
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import open3d as o3d
import pytest
from PySide6.QtCore import QPoint, QTimer, Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QFileDialog, QMenu, QMessageBox, QPushButton

from src.project.derived_geometry import (
    DerivedGeometryStore, export_derived_asset, load_metric_geometry, load_registered_overlap, write_metric_geometry,
)
from src.project.geometry import Asset
from src.project.library import ProjectLibrary
from src.pointcloud.processing import process_cloud
from src.reconstruction.marker_scan import FrameStore, stitch_records
from src.ui.derived_geometry import GeometryParameters, PARAMETERS
from src.ui.main_window import MainWindow
from src.ui.point_cloud_roi import cropped_cloud
from src.project.geometry import PointVisibility
from src.ui.render_settings import RenderSettings


def plate():
    x, y = np.meshgrid(np.arange(12.0), np.arange(12.0))
    valid = (x - 6) ** 2 + (y - 6) ** 2 > 4
    points = np.column_stack((x[valid] + 10, y[valid] + 20, np.full(valid.sum(), 30)))
    cloud = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(np.vstack((points, points[0]))))
    cloud.paint_uniform_color((0.2, 0.4, 0.6))
    return cloud


def test_ghost_preview_switches_layers_and_saves_only_selected_points(tmp_path):
    app = QApplication.instance() or QApplication([])
    x, y = np.meshgrid(np.arange(15) * .18, np.arange(15) * .18)
    xy = np.column_stack((x.ravel(), y.ravel()))
    base = np.column_stack((xy, np.zeros(len(xy))))
    points = np.vstack((base, base + [0, 0, .083], [[5, 5, 1]]))
    source = tmp_path / "bands.ply"
    write_metric_geometry(source, o3d.geometry.PointCloud(o3d.utility.Vector3dVector(points)), "point_cloud")
    project, geometry = ProjectLibrary(tmp_path / "projects").import_asset(source, "point_cloud")
    window = MainWindow(project, geometry=geometry, render_settings=RenderSettings("cpu"))
    editor = window.geometry_edit

    def wait(predicate):
        deadline = monotonic() + 8
        while not predicate() and monotonic() < deadline:
            QTest.qWait(5)
        assert predicate(), window.message_output.toPlainText()

    try:
        window.show()
        window.show_stage(2)
        window.tree.setCurrentItem(window.sample_item)
        history = window.viewport.roi.history
        selection = np.arange(len(points)) < len(points) - 1
        history.current = cropped_cloud(history.source, selection)
        editor.start_candidate(window.sample_item, project.asset, "mm", "点云去重影", "ghost_cleanup",
                               {"max_gap_mm": .12, "keep_layer": "positive"})
        wait(lambda: editor.state == "preview")
        np.testing.assert_allclose(np.asarray(editor.candidate[-1].geometry.points)[:, 2], .083)
        editor.preview_other_ghost_layer()
        wait(lambda: editor.state == "preview")
        np.testing.assert_allclose(np.asarray(editor.candidate[-1].geometry.points)[:, 2], 0)
        editor.confirm()
        wait(lambda: len(editor.store.entries()) == 1 and window.scan_task is None)
        assert len(load_metric_geometry(editor.store.entries()[0].asset).points) == len(base)
        assert len(load_metric_geometry(project.asset).points) == len(points)
    finally:
        window.close()


def test_publication_failure_leaves_no_visible_asset(tmp_path):
    source = tmp_path / "input.ply"
    cloud = plate()
    write_metric_geometry(source, cloud, "point_cloud")
    project, _ = ProjectLibrary(tmp_path / "projects").import_asset(source, "point_cloud")
    store = DerivedGeometryStore.for_project(project)
    with patch("src.project.derived_geometry.write_metric_geometry", side_effect=OSError("写入失败")):
        with pytest.raises(OSError, match="写入失败"):
            store.publish(project.asset, cloud, "point_cloud", "结果", "mm", "voxel", {}, {})
    assert store.entries() == []
    assert list(store.directory.iterdir()) == []
    np.testing.assert_array_equal(np.asarray(load_metric_geometry(project.asset).points), np.asarray(cloud.points))


def test_simplify_dialog_applies_shared_interaction_budget(tmp_path):
    app = QApplication.instance() or QApplication([])
    source = Asset("model", tmp_path / "source.ply", "网格")
    dialog = GeometryParameters(None, "减面", source, "mm", PARAMETERS["simplify"])
    try:
        assert dialog.values()[1] == {"target_triangles": 10000}
        dialog.findChild(QPushButton, "interactionMeshPreset").click()
        assert dialog.values()[1] == {"target_triangles": 1600, "interaction_preset": True}
        dialog.fields["target_triangles"].setValue(2500)
        assert dialog.values()[1] == {"target_triangles": 2500, "interaction_preset": True}
    finally:
        dialog.close()


def test_bpa_small_hole_option_defaults_on_and_preserves_disabled_retry(tmp_path):
    app = QApplication.instance() or QApplication([])
    source = Asset("point_cloud", tmp_path / "source.ply", "点云")
    selector = ("method", "封装算法", [("BPA 滚球", "bpa"), ("Poisson", "poisson")])
    fields = PARAMETERS["reconstruct"]
    first = GeometryParameters(None, "生成网格", source, "mm", fields, selector=selector)
    assert first.values()[1]["auto_fill_small_holes"] is True
    first.fields["auto_fill_small_holes"].setChecked(False)
    retry = GeometryParameters(None, "生成网格", source, "mm", fields, selector=selector,
                               previous=first.values()[1])
    assert retry.values()[1]["auto_fill_small_holes"] is False
    retry.fields["method"].setCurrentIndex(1)
    assert "auto_fill_small_holes" not in retry.values()[1]
    assert retry.fields["auto_fill_small_holes"].isHidden()
    retry.fields["method"].setCurrentIndex(0)
    assert retry.values()[1]["auto_fill_small_holes"] is False
    first.close()
    retry.close()


def test_fill_session_collapses_mode_and_saves_only_one_result(tmp_path):
    app = QApplication.instance() or QApplication([])
    mesh = o3d.geometry.TriangleMesh.create_box()
    mesh.remove_triangles_by_index([8, 9])
    mesh += o3d.geometry.TriangleMesh(mesh).translate([3, 0, 0])
    source = tmp_path / "boxes.ply"
    write_metric_geometry(source, mesh, "model")
    project, preview = ProjectLibrary(tmp_path / "projects").import_asset(source, "model")
    window = MainWindow(project, geometry=preview, render_settings=RenderSettings("cpu"))
    window.show()
    window.show_stage(2)
    window.tree.setCurrentItem(window.sample_item)

    def wait(predicate):
        deadline = monotonic() + 12
        while not predicate() and monotonic() < deadline:
            QTest.qWait(5)
        assert predicate(), window.message_output.toPlainText()

    editor = window.geometry_edit
    try:
        assert window.fill_mode.isHidden()
        window.deferred_stage_tools["fillMeshHoles"].click()
        wait(lambda: editor.fill_session is not None)
        assert not window.fill_mode.isHidden()
        assert [window.fill_mode.itemText(index) for index in range(window.fill_mode.count())] == ["平面", "曲面"]
        for _ in range(2):
            editor.preview.boundary_clicked.emit(1)
            wait(lambda: window.scan_task is None)
        assert len(editor.fill_session.history) == 2
        assert not editor.store.entries()
        editor.preview.boundary_clicked.emit(9999)
        wait(lambda: window.scan_task is None)
        assert len(editor.fill_session.history) == 2 and "未补全" in editor.control_label.text()
        editor.undo_fill()
        wait(lambda: window.scan_task is None)
        assert len(editor.fill_session.history) == 1
        entered, release = Event(), Event()
        compute_fill = editor.compute_fill

        def blocked(*args, **kwargs):
            entered.set()
            assert release.wait(5)
            return compute_fill(*args, **kwargs)

        with patch.object(editor, "compute_fill", blocked):
            editor.preview.boundary_clicked.emit(1)
            try:
                wait(entered.is_set)
                editor.cancel_fill_task()
            finally:
                release.set()
            wait(lambda: window.scan_task is None)
        assert len(editor.fill_session.history) == 1 and "已取消" in editor.control_label.text()
        with patch.object(editor, "fill_exit_choice", return_value="save"), \
                patch.object(editor, "fill_save_unit", return_value="mm"):
            with patch.object(editor.store, "publish", side_effect=OSError("disk full")):
                editor.finish_fill()
                wait(lambda: window.scan_task is None)
            assert len(editor.fill_session.history) == 1 and "保存失败" in editor.control_label.text()
            editor.finish_fill()
            wait(lambda: len(editor.entries) == 1 and window.scan_task is None)
        assert window.fill_mode.isHidden()
        saved, = editor.store.entries()
        assert len(load_metric_geometry(saved.asset).triangles) == len(mesh.triangles) + 2
        assert len(load_metric_geometry(project.asset).triangles) == len(mesh.triangles)
    finally:
        window.close()


def test_trash_preserves_same_name_source_export_and_diagnostics(tmp_path):
    source = tmp_path / "input.ply"
    cloud = plate()
    write_metric_geometry(source, cloud, "point_cloud")
    project, _ = ProjectLibrary(tmp_path / "projects").import_asset(source, "point_cloud")
    store = DerivedGeometryStore.for_project(project)
    mesh = o3d.geometry.TriangleMesh.create_box()
    first = store.publish(project.asset, mesh, "model", "生成网格", "mm", "reconstruct", {}, {},
                          diagnostics=np.arange(8))
    other = store.publish(project.asset, mesh, "model", "生成网格", "mm", "reconstruct", {}, {})
    child = store.publish(first.asset, mesh, "model", "下游补洞", "mm", "fill", {}, {})
    export = tmp_path / "export.ply"
    write_metric_geometry(export, mesh, "model")
    snapshot = {path: path.read_bytes() for path in (project.asset.path, other.asset.path, export, child.asset.path)}
    payload = {file.name: file.read_bytes() for file in first.asset.path.parent.iterdir()}

    with pytest.raises(ValueError):
        store.trash("../../geometry")
    store.trash(first.id)
    archived = store.directory / ".trash" / first.id
    assert not first.asset.path.exists()
    assert {file.name: file.read_bytes() for file in archived.iterdir()} == payload
    assert {path: path.read_bytes() for path in snapshot} == snapshot
    assert {entry.id for entry in DerivedGeometryStore.for_project(project).entries()} == {other.id, child.id}
    export_derived_asset(child, tmp_path / "child.ply")
    assert (tmp_path / "child.ply").is_file()
    assert store.publish(child.asset, mesh, "model", "子资产新结果", "mm", "fill", {}, {}).asset.path.is_file()
    with pytest.raises(ValueError):
        store.trash(first.id)
    with pytest.raises(ValueError, match="源"):
        store.publish(first.asset, mesh, "model", "过期结果", "mm", "fill", {}, {})


def test_direct_asset_references_preserve_selection_and_refresh(tmp_path):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "input.ply"
    cloud = plate()
    write_metric_geometry(source, cloud, "point_cloud")
    project, display = ProjectLibrary(tmp_path / "projects").import_asset(source, "point_cloud")
    store = DerivedGeometryStore.for_project(project)
    first = store.publish(project.asset, cloud, "point_cloud", "A", "mm", "voxel", {}, {})
    child = store.publish(first.asset, cloud, "point_cloud", "同名", "mm", "voxel", {}, {})
    leaf = store.publish(child.asset, cloud, "point_cloud", "末端", "mm", "voxel", {}, {})
    other = store.publish(first.asset, cloud, "point_cloud", "同名", "mm", "voxel", {}, {})
    window = MainWindow(project, geometry=display, render_settings=RenderSettings("cpu"))
    try:
        window.show()
        app.processEvents()
        edit = window.geometry_edit
        tree = window.tree
        original = tree.currentItem()
        parent_item, child_item, leaf_item = (edit.items[e.id] for e in (first, child, leaf))
        assert parent_item.parent() is edit.group and not parent_item.isExpanded()
        assert child_item.parent() is parent_item and leaf_item.parent() is child_item
        assert "下游 2" in edit.items[first.id].toolTip(0)
        assert "下游 1" in edit.items[child.id].toolTip(0)
        assert leaf.id[:8] not in edit.items[first.id].toolTip(0)
        edit.locate_item(edit.items[other.id])
        assert tree.currentItem() is original and window.scan_task is None
        assert "已定位" in window.message_output.toPlainText()
        edit.finish_trash(other.id, store.trash(other.id))
        assert "下游 1" in edit.items[first.id].toolTip(0)
        scene = window.project_scene
        reference = scene.source(original)
        assert scene.related(scene.source(leaf_item), reference)
        tree.setCurrentItem(leaf_item)
        window.activate_preview(leaf_item, force=True)
        deadline = monotonic() + 10
        while window.sample_item is not leaf_item and monotonic() < deadline:
            QTest.qWait(5)
        assert window.sample_item is leaf_item
        archived = store.trash(first.id)
        edit.finish_trash(first.id, archived)
        assert child_item.parent() is edit.group and leaf_item.parent() is child_item
        assert tree.currentItem() is leaf_item and window.sample_item is leaf_item
        assert leaf_item.checkState(0) == Qt.CheckState.Checked
        assert "来源已回收" in child_item.toolTip(0)
        assert scene.related(scene.source(leaf_item), reference)
        (archived / "asset.json").unlink()
        assert not scene.related(scene.source(leaf_item), reference)
        assert not scene.related(scene.source(child_item), scene.source(leaf_item))
    finally:
        window.close()


@pytest.mark.parametrize("wait_before_release", [False, True])
def test_selected_child_checkbox_changes_once(tmp_path, wait_before_release):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "input.ply"
    cloud = plate()
    write_metric_geometry(source, cloud, "point_cloud")
    project, display = ProjectLibrary(tmp_path / "projects").import_asset(source, "point_cloud")
    store = DerivedGeometryStore.for_project(project)
    parent = store.publish(project.asset, cloud, "point_cloud", "清理结果", "mm", "voxel", {}, {})
    child = store.publish(parent.asset, cloud, "point_cloud", "体素降采样", "mm", "voxel", {}, {})
    window = MainWindow(project, geometry=display, render_settings=RenderSettings("cpu"))
    tree = window.tree
    scene = window.project_scene
    child_item = window.geometry_edit.items[child.id]
    parent_item = window.geometry_edit.items[parent.id]
    checked, unchecked = Qt.CheckState.Checked, Qt.CheckState.Unchecked

    def wait_for_load():
        deadline = monotonic() + 5
        while scene.load_task is not None and monotonic() < deadline:
            QTest.qWait(5)
        assert scene.load_task is None

    try:
        window.show()
        window.sample_item.setCheckState(0, unchecked)
        window.geometry_edit.reveal_item(child_item)
        app.processEvents()
        row = tree.visualItemRect(child_item)
        viewport = tree.viewport()
        hit = next(QPoint(x, row.center().y()) for x in range(row.left(), row.right())
                   if tree.checkbox_at(QPoint(x, row.center().y())) is child_item)
        label = hit + QPoint(34, 0)
        QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=label)
        assert tree.currentItem() is child_item

        with patch.object(scene, "request", wraps=scene.request) as request:
            QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=hit)
            if wait_before_release:
                wait_for_load()
                assert window.viewport.sample_visible
            QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=hit)
            assert [call.args[1] for call in request.call_args_list] == [True]
            wait_for_load()
            assert child_item.checkState(0) == checked and parent_item.checkState(0) == unchecked
            assert window.sample_item is child_item and window.viewport.sample_visible
            QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=hit)
            assert [call.args[1] for call in request.call_args_list] == [True, False]
            assert child_item.checkState(0) == unchecked and not window.viewport.sample_visible

            request.reset_mock()
            QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=hit)
            QTest.mouseMove(viewport, label)
            QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=label)
            assert [call.args[1] for call in request.call_args_list] == [True]
            wait_for_load()
            QTest.keyClick(tree, Qt.Key.Key_Space)
            assert child_item.checkState(0) == unchecked

            request.reset_mock()
            QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, pos=hit)
            QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, pos=hit)
            QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=hit)
            assert [call.args[1] for call in request.call_args_list] == [True]
            wait_for_load()
        for message in ("正在读取", "已加入视图", "已隐藏"):
            assert any(message in line and child.id[:8] in line
                       for line in window.message_output.toPlainText().splitlines())
    finally:
        window.close()


def test_preview_diagnostics_explain_cancellation_and_failure(tmp_path):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "input.ply"
    cloud = plate()
    write_metric_geometry(source, cloud, "point_cloud")
    project, display = ProjectLibrary(tmp_path / "projects").import_asset(source, "point_cloud")
    store = DerivedGeometryStore.for_project(project)
    parent = store.publish(project.asset, cloud, "point_cloud", "清理结果", "mm", "voxel", {}, {})
    child = store.publish(parent.asset, cloud, "point_cloud", "体素降采样", "mm", "voxel", {}, {})
    window = MainWindow(project, geometry=display, render_settings=RenderSettings("cpu"))
    scene = window.project_scene
    parent_item, child_item = (window.geometry_edit.items[entry.id] for entry in (parent, child))
    checked, unchecked = Qt.CheckState.Checked, Qt.CheckState.Unchecked

    def wait_for_load():
        deadline = monotonic() + 5
        while scene.load_task is not None and monotonic() < deadline:
            QTest.qWait(5)
        assert scene.load_task is None

    def assert_result(message, level):
        assert child_item.checkState(0) == unchecked
        assert parent_item.checkState(0) == checked and window.viewport.sample_visible
        lines = window.message_output.toPlainText().splitlines()
        assert any(message in line and level in line and child.id[:8] in line for line in lines), lines

    try:
        window.show()
        app.processEvents()
        window.sample_item.setCheckState(0, unchecked)
        parent_item.setCheckState(0, checked)
        wait_for_load()

        child_item.setCheckState(0, checked)
        child_item.setCheckState(0, unchecked)
        wait_for_load()
        assert_result("已取消读取", "[调试]")
        assert "读取失败" not in window.message_output.toPlainText()

        with patch("src.ui.project_scene.read_geometry", return_value=((), ())):
            child_item.setCheckState(0, checked)
            wait_for_load()
        assert_result("没有可用于预览的几何", "[错误]")

        parent_record = window.geometry_edit.entries[parent.id].metadata
        child_record = window.geometry_edit.entries[child.id].metadata
        parent_item.setCheckState(0, unchecked)
        parent_record["coordinate_system"] = "parent-frame"
        parent_item.setCheckState(0, checked)
        wait_for_load()
        child_record["coordinate_system"] = "child-frame"
        child_item.setCheckState(0, checked)
        wait_for_load()
        assert_result("坐标系不兼容", "[警告]")

        child_record["coordinate_system"] = "source"
        child_record["source_id"] = "data/missing.ply"
        with patch.object(QMessageBox, "exec"):
            child_item.setCheckState(0, checked)
            wait_for_load()
        assert_result("叠加坐标未确认", "[调试]")

        child.asset.path.unlink()
        child_item.setCheckState(0, checked)
        wait_for_load()
        assert_result("几何文件不存在", "[错误]")
    finally:
        window.close()


def test_deep_branches_and_invalid_sources_remain_accessible(tmp_path):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "input.ply"
    cloud = plate()
    write_metric_geometry(source, cloud, "point_cloud")
    project, display = ProjectLibrary(tmp_path / "projects").import_asset(source, "point_cloud")
    store = DerivedGeometryStore.for_project(project)
    chain = []
    for index in range(14):
        asset = chain[-1].asset if chain else project.asset
        chain.append(store.publish(asset, cloud, "point_cloud", f"结果 {index}", "mm", "voxel", {}, {}))
    cycle = [store.publish(project.asset, cloud, "point_cloud", "环路", "mm", "voxel", {}, {}) for _ in range(2)]
    for item, source_entry in zip(cycle, reversed(cycle)):
        record = {**item.metadata, "source_id": store.source_id(source_entry.asset)}
        item.asset.path.with_name("asset.json").write_text(json.dumps(record), encoding="utf-8")
    window = MainWindow(project, geometry=display, render_settings=RenderSettings("cpu"))
    try:
        window.show()
        edit = window.geometry_edit
        leaf = edit.items[chain[-1].id]
        edit.locate_item(leaf)
        app.processEvents()
        assert window.tree.horizontalScrollBar().maximum() > 0
        window.tree.horizontalScrollBar().setValue(window.tree.horizontalScrollBar().maximum())
        rect = window.tree.visualItemRect(leaf)
        assert window.tree.viewport().rect().contains(rect.center())
        assert all(edit.items[entry.id].parent() is edit.group for entry in cycle)
        assert all("来源记录异常" in edit.items[entry.id].toolTip(0) for entry in cycle)
    finally:
        window.close()


def test_trash_conflict_and_move_failure_leave_asset_visible(tmp_path):
    source = tmp_path / "input.ply"
    cloud = plate()
    write_metric_geometry(source, cloud, "point_cloud")
    project, _ = ProjectLibrary(tmp_path / "projects").import_asset(source, "point_cloud")
    store = DerivedGeometryStore.for_project(project)
    entry = store.publish(project.asset, cloud, "point_cloud", "体素降采样", "mm", "voxel", {}, {})
    conflict = store.directory / ".trash" / entry.id
    conflict.mkdir(parents=True)
    with pytest.raises(ValueError, match="回收"):
        store.trash(entry.id)
    assert [asset.id for asset in store.entries()] == [entry.id]
    conflict.rmdir()
    with patch.object(Path, "rename", side_effect=PermissionError("locked")):
        with pytest.raises(PermissionError, match="locked"):
            store.trash(entry.id)
    assert entry.asset.path.is_file() and not conflict.exists()


def test_workbench_trash_context_menu_preserves_preview_and_falls_back(tmp_path):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "input.ply"
    cloud = plate()
    write_metric_geometry(source, cloud, "point_cloud")
    library = ProjectLibrary(tmp_path / "projects")
    project, display = library.import_asset(source, "point_cloud")
    store = DerivedGeometryStore.for_project(project)
    first = store.publish(project.asset, cloud, "point_cloud", "体素降采样", "mm", "voxel", {}, {})
    dependent = store.publish(first.asset, cloud, "point_cloud", "下游", "mm", "voxel", {}, {})
    second = store.publish(project.asset, cloud, "point_cloud", "体素降采样", "mm", "voxel", {}, {})
    last = store.publish(project.asset, cloud, "point_cloud", "体素降采样", "mm", "voxel", {}, {})
    window = MainWindow(project, geometry=display, render_settings=RenderSettings("cpu"))
    window.show()
    edit = window.geometry_edit
    original = window.sample_item

    def wait_for(predicate):
        deadline = monotonic() + 10
        while not predicate() and monotonic() < deadline:
            QTest.qWait(5)
        assert predicate(), window.message_output.toPlainText()

    def context_at(item):
        point = window.tree.visualItemRect(item).center()
        QTest.mouseClick(window.tree.viewport(), Qt.MouseButton.RightButton, pos=point)
        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, point, window.tree.viewport().mapToGlobal(point))
        QApplication.sendEvent(window.tree.viewport(), event)

    def choose(asset, accept):
        dialogs = []

        def answer():
            dialog = app.activeModalWidget()
            if not isinstance(dialog, QMessageBox):
                return
            dialogs.append((dialog.text() + dialog.informativeText(),
                            dialog.defaultButton() is dialog.button(QMessageBox.StandardButton.Cancel)))
            button = next(b for b in dialog.buttons() if b.text() == "移到回收目录") if accept else dialog.defaultButton()
            button.click()

        class ControlledMenu(QMenu):
            def exec(self, _position):
                QTimer.singleShot(0, answer)
                action = next(action for action in self.actions() if "删除派生资产" in action.text())
                assert action.isEnabled()
                return action

        with patch("src.ui.derived_geometry.QMenu", ControlledMenu):
            context_at(edit.items[asset.id])
        assert len(dialogs) == 1
        message, default_cancel = dialogs[0]
        assert asset.id[:8] in message and default_cancel
        if asset is first:
            assert "下游" in message

    try:
        window.tree.setCurrentItem(original)
        app.processEvents()
        with patch("src.ui.derived_geometry.QMenu") as menu:
            context_at(original)
            context_at(edit.group)
            menu.assert_not_called()
            edit.state = "selecting_boundary"
            try:
                context_at(edit.items[first.id])
                menu.assert_not_called()
            finally:
                edit.state = None
        window.tree.setCurrentItem(original)
        viewport = window.viewport
        choose(first, False)
        assert window.viewport is viewport and window.tree.currentItem() is original
        assert first.id in edit.entries and first.asset.path.is_file()
        choose(first, True)
        wait_for(lambda: window.scan_task is None and first.id not in edit.entries)
        assert window.viewport is viewport and window.tree.currentItem() is original
        assert second.asset.path.is_file() and dependent.asset.path.is_file()
        assert edit.items[dependent.id].parent() is edit.group
        choose(dependent, True)
        wait_for(lambda: window.scan_task is None and dependent.id not in edit.entries)
        original.setCheckState(0, Qt.CheckState.Unchecked)
        window.tree.setCurrentItem(edit.items[second.id])
        window.activate_preview(edit.items[second.id], force=True)
        wait_for(lambda: window.scan_task is None and window.sample_item is edit.items[second.id])
        choose(second, True)
        wait_for(lambda: window.scan_task is None and window.sample_item is original)
        assert window.toggle.isEnabled()
        original.setCheckState(0, Qt.CheckState.Unchecked)
        window.tree.setCurrentItem(edit.items[last.id])
        window.activate_preview(edit.items[last.id], force=True)
        wait_for(lambda: window.scan_task is None and window.sample_item is edit.items[last.id])
        project.asset.path.unlink()
        choose(last, True)
        wait_for(lambda: window.scan_task is None and window.sample_item is None)
        assert edit.group.isHidden() and not edit.entries and not edit.items
        assert not window.viewport.sample_visible and not window.toggle.isChecked()
        assert not DerivedGeometryStore.for_project(project).entries()
    finally:
        window.close()


def test_marker_archive_retains_rgb_for_valid_aligned_points(tmp_path):
    path = tmp_path / "marker-frame.npz"
    points = np.array([[[5, 10, 20], [0, 0, 0]], [[7, 9, 12], [np.nan, 0, 1]]], dtype=np.float32)
    bgr = np.array([[[255, 0, 0], [0, 0, 0]], [[0, 0, 255], [0, 0, 0]]], dtype=np.uint8)
    np.savez(path, points=points, image=bgr)
    raw = load_metric_geometry(Asset("point_cloud", path, "frame"))
    np.testing.assert_array_equal(np.asarray(raw.points), [[5, 10, 20], [7, 9, 12]])
    np.testing.assert_array_equal(np.asarray(raw.colors), [[0, 0, 1], [1, 0, 0]])


def test_overlap_provenance_verifies_archived_source_poses_and_metric_points(tmp_path):
    store = FrameStore(tmp_path / "acquisition")
    store.directory.mkdir()
    markers = np.array([[0, 0, 400], [15, 3, 400], [25, 19, 400], [-4, 17, 400], [2, 9, 400]])
    x, y = np.meshgrid(np.arange(6) * 0.025, np.arange(6) * 0.025)
    points = np.column_stack((x.ravel(), y.ravel(), np.full(x.size, 400)))
    files = []
    for index, shift in enumerate((np.zeros(3), np.array([1.2, 2.4, 0.8])), start=1):
        path = store.directory / f"frame-{index:06d}-{index:08x}.npz"
        np.savez(path, markers=markers + shift, points=points + shift, point_count=len(points))
        files.append(path)
    stitch_records(store, files)
    cloud = load_metric_geometry(Asset("point_cloud", store.result_path, "拼接"))
    labels, frames, rms = load_registered_overlap(cloud, store.result_path, store, 0.04)
    np.testing.assert_array_equal(labels, np.repeat([0, 1], len(points)))
    assert [entry["path"] for entry in frames] == [path.name for path in files]
    assert np.isfinite(np.asarray(cloud.normals)).all()
    assert rms < 1e-6
    cropped_rows = np.array([0, 1, *range(len(points) + 8, len(points) + 16)])
    cropped = cloud.select_by_index(cropped_rows)
    cropped_labels, _, _ = load_registered_overlap(
        cropped, store.result_path, store, 0.04, source_rows=cropped_rows,
    )
    np.testing.assert_array_equal(cropped_labels, [0, 0, *([1] * 8)])
    np.asarray(cloud.points)[1, 0] += 1
    with pytest.raises(ValueError, match="拼接点与原帧"):
        load_registered_overlap(cloud, store.result_path, store, 0.04)


def test_workbench_candidate_cancel_publish_mesh_and_reopen(tmp_path):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "input.ply"
    source_cloud = plate()
    write_metric_geometry(source, source_cloud, "point_cloud")
    library = ProjectLibrary(tmp_path / "projects")
    project, display = library.import_asset(source, "point_cloud")
    window = MainWindow(project, geometry=display, render_settings=RenderSettings("cpu"))
    window.show()
    window.show_stage(2)
    window.tree.setCurrentItem(window.sample_item)
    editing = window.geometry_edit
    source_viewport = window.viewport
    source_item = window.sample_item

    def wait_for(predicate):
        deadline = monotonic() + 10
        while not predicate() and monotonic() < deadline:
            QTest.qWait(10)
        assert predicate(), window.message_output.toPlainText()

    def configure(unit="mm"):
        dialog = app.activeModalWidget()
        assert isinstance(dialog, GeometryParameters)
        dialog.units.setCurrentIndex(dialog.units.findData(unit))
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()

    def request(name, unit="mm"):
        button = window.deferred_stage_tools[name]
        assert button.isEnabled()
        QTimer.singleShot(0, lambda: configure(unit))
        button.click()
        wait_for(lambda: editing.state == "preview")

    try:
        entered, release = Event(), Event()
        compute = editing.compute

        def blocked(*args):
            entered.set()
            assert release.wait(5)
            return compute(*args)

        with patch.object(editing, "compute", blocked):
            editing.start_candidate(window.sample_item, project.asset, "mm", "精确去重", "deduplicate", {})
            try:
                wait_for(entered.is_set)
                editing.cancel()
            finally:
                release.set()
            wait_for(lambda: window.scan_task is None and editing.state is None)
            assert not editing.store.entries()

        # Chain two crops and an erase. Preview must retain the original metric rows.
        roi = source_viewport.roi
        original = roi.history.source
        first = cropped_cloud(original, np.arange(len(original)) % 2 == 0)
        second = cropped_cloud(first, np.arange(len(first)) % 3 == 0)
        visibility = PointVisibility.erase(np.arange(len(second)) == 0, 1, None)
        roi.show_cloud(second, visibility)
        request("cleanPointCloudOverlap", unit="m")
        candidate = editing.candidate[-1]
        expected = np.asarray(source_cloud.points)[::2][::3][1:]
        assert candidate.metrics["input_count"] == len(expected)
        assert editing.candidate[4]["min_spacing"] == pytest.approx(.0002)
        reference, _, _ = process_cloud(source_cloud.select_by_index(
            np.arange(len(original))[::2][::3][1:]), "spacing_cleanup", {"min_spacing": .0002})
        np.testing.assert_array_equal(candidate.geometry.points, reference.points)
        np.testing.assert_array_equal(candidate.geometry.colors, reference.colors)
        editing.cancel()
        assert roi.history.state == (second, visibility)
        roi.history.undo.append((original, None))
        roi.restore(undo=True)
        request("cleanPointCloudOverlap")
        assert editing.candidate[-1].metrics["removed_count"] == 1
        assert not editing.store.entries()
        assert window.tree.isEnabled()
        window.switch_view("2d")
        assert window.view_stack.currentWidget() is window.geometry_view
        window.tree.setCurrentItem(window.sample_item.parent())
        assert editing.state == "preview"
        assert window.tree.currentItem() is window.sample_item
        with patch.object(editing.store, "publish", side_effect=OSError("disk full")):
            editing.confirm()
            wait_for(lambda: window.scan_task is None)
        assert editing.state == "preview" and editing.preview.isVisible()
        assert not editing.store.entries()
        assert window.tree.currentItem() is window.sample_item
        editing.cancel()
        assert window.viewport is source_viewport and source_viewport.isVisible()
        assert not editing.store.entries()

        request("cleanPointCloudOverlap")
        editing.confirm()
        wait_for(lambda: window.scan_task is None and len(editing.entries) == 1)
        (processed,) = editing.store.entries()
        assert processed.metadata["source_id"] == "data/geometry.ply"
        points = np.asarray(load_metric_geometry(processed.asset).points)
        np.testing.assert_array_equal(points, np.asarray(source_cloud.points)[:-1])

        wait_for(lambda: window.scan_task is None and window.sample_item is window.tree.currentItem())
        from src.reconstruction.mesh_processing import ReconstructionCancelled

        release_mesh = Event()

        def paused_mesh(_asset, _parameters, _subset, *, report, cancel):
            report("统一法线方向 · 工作点 600")
            assert release_mesh.wait(5)
            assert cancel.is_set()
            raise ReconstructionCancelled()

        with patch("src.reconstruction.mesh_job.run_mesh_job", paused_mesh):
            editing.start_candidate(window.sample_item, processed.asset, "mm", "生成网格", "reconstruct", {})
            try:
                wait_for(lambda: "统一法线方向" in editing.control_label.text())
                editing.cancel()
                assert "正在停止网格任务" in editing.control_label.text()
            finally:
                release_mesh.set()
            wait_for(lambda: window.scan_task is None and editing.state is None)
        assert len(editing.entries) == 1

        with patch("src.reconstruction.mesh_job.run_mesh_job",
                   side_effect=ValueError("统一法线方向失败 · native test detail")):
            editing.start_candidate(window.sample_item, processed.asset, "mm", "生成网格", "reconstruct",
                                    {"method": "bpa", "voxel_size": 0.1})
            wait_for(lambda: window.scan_task is None and editing.retry_item is window.sample_item)
        assert "native test detail" in window.message_output.toPlainText()
        retry = next(button for button in editing.controls.findChildren(QPushButton)
                     if button.text() == "调整参数并重试")
        previous_values = []

        def inspect_retry():
            dialog = app.activeModalWidget()
            previous_values.append(dialog.values())
            dialog.reject()

        QTimer.singleShot(0, inspect_retry)
        retry.click()
        assert previous_values[0][1]["voxel_size"] == 0.1

        request("buildMesh")
        assert editing.candidate[-1].metrics["triangles"] > 0
        editing.confirm()
        wait_for(lambda: window.scan_task is None and len(editing.entries) == 2)
        result = next(entry for entry in editing.entries.values() if entry.asset.kind == "model")
        assert result.metadata["source_id"] == editing.store.source_id(processed.asset)
        destination = tmp_path / "export.stl"
        with patch.object(QFileDialog, "getSaveFileName", return_value=(str(destination), "STL (*.stl)")):
            window.deferred_stage_tools["exportGeometry"].click()
            wait_for(lambda: window.scan_task is None)
        assert len(load_metric_geometry(Asset("model", destination, "export")).triangles) == result.metadata["count"]
        assert json.loads(destination.with_suffix(".stl.json").read_text(encoding="utf-8"))["unit"] == "mm"

        target = editing.items[result.metadata["id"]]
        window.tree.setCurrentItem(source_item)
        wait_for(lambda: window.scan_task is None and window.sample_item is source_item)
        request("downsamplePointCloud")
        with patch.object(editing, "preview_navigation_choice", return_value=None):
            window.tree.setCurrentItem(target)
        assert window.tree.currentItem() is source_item and editing.state == "preview"
        with patch.object(editing, "preview_navigation_choice", return_value="discard"):
            window.tree.setCurrentItem(target)
        wait_for(lambda: window.scan_task is None and window.sample_item is target)
        assert len(editing.entries) == 2 and editing.state is None

        window.tree.setCurrentItem(source_item)
        wait_for(lambda: window.scan_task is None and window.sample_item is source_item)
        request("downsamplePointCloud")
        with patch.object(editing, "preview_navigation_choice", return_value="save"):
            window.tree.setCurrentItem(target)
        wait_for(lambda: window.scan_task is None and window.sample_item is target)
        assert len(editing.entries) == 3

        reopened = MainWindow(library.load(project.path), geometry=display, render_settings=RenderSettings("cpu"))
        try:
            assert set(reopened.geometry_edit.entries) == set(editing.entries)
        finally:
            reopened.close()

        window.tree.setCurrentItem(source_item)
        wait_for(lambda: window.scan_task is None and window.sample_item is source_item)
        request("downsamplePointCloud")
        assert window.close()
        assert editing.state is None and len(editing.store.entries()) == 3
    finally:
        window.close()
