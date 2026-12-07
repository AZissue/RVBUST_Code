import json
import os
from time import monotonic, sleep

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from src.project.geometry import PointVisibility, read_geometry
from src.project.library import ProjectLibrary
from src.ui.geometry_render import camera_projection, project_vector
from src.ui.main_window import MainWindow
from src.ui.measurement_workbench import load_source, select_feature
from src.ui.point_cloud_roi import cropped_cloud


def wait_for(app, predicate):
    deadline = monotonic() + 12
    while not predicate() and monotonic() < deadline:
        app.processEvents()
        sleep(0.01)
    assert predicate()


def pixel(viewport, index):
    rotation, scale, center = camera_projection(*viewport.camera_key())
    x, y, _ = project_vector(viewport.points.positions[index], rotation)
    return QPointF(x * scale + center[0], y * scale + center[1]).toPoint()


@pytest.mark.parametrize("custom_path", [False, True])
def test_measurement_toolbar_clicks_actual_points_and_restores_saved_annotation(tmp_path, custom_path):
    pytest.importorskip("open3d")
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "distance.xyz"
    source.write_text("10000 20000 30000\n10003 20004 30012\n", encoding="ascii")
    projects = ProjectLibrary(tmp_path / "projects")
    project, geometry = projects.import_asset(source, "point_cloud")
    if custom_path:
        relative = "data/imports/measure.xyz"
        target = project.path.parent / relative
        target.parent.mkdir()
        project.asset.path.rename(target)
        manifest = json.loads(project.path.read_text(encoding="utf-8"))
        manifest["asset"]["path"] = relative
        project.path.write_text(json.dumps(manifest), encoding="utf-8")
        project = projects.load(project.path)
        geometry = read_geometry(project.asset)
    window = MainWindow(project, geometry=geometry)
    try:
        window.show()
        window.stage_group.button(3).click()
        window.deferred_stage_tools["measureDimensions"].click()
        session = window.measurement
        assert "Esc 退出测量" in window.view_hint.text()
        session.unit.setCurrentIndex(session.unit.findData("mm"))
        session.begin_button.click()
        wait_for(app, lambda: session.context is not None)
        for index in range(2):
            QTest.mouseClick(window.viewport, Qt.MouseButton.LeftButton, pos=pixel(window.viewport, index))
            wait_for(app, lambda: window.scan_task is None)
        assert session.result["distance_mm"] == pytest.approx(13)
        session.save_button.click()
        wait_for(app, lambda: window.scan_task is None)
        assert session.group.childCount() == 1
        assert "13.000" in session.group.child(0).text(0)
        saved_overlay = window.viewport.measurement_overlay
        window.scan_task = object()
        try:
            assert session.select_tree_item(session.group.child(0))
            assert window.viewport.measurement_overlay is saved_overlay
            assert "已保存" in session.status.text()
        finally:
            window.scan_task = None
    finally:
        window.close()

    source.unlink()
    moved = tmp_path / "moved"
    project.path.parent.rename(moved)
    restored, geometry = projects.import_project(moved / project.path.name)
    reopened = MainWindow(restored, geometry=geometry)
    try:
        reopened.show()
        session = reopened.measurement
        assert session.group.childCount() == 1
        reopened.tree.setCurrentItem(session.group.child(0))
        wait_for(app, lambda: reopened.viewport.measurement_overlay is not None)
        assert "13.000" in session.status.text()
    finally:
        reopened.close()


def test_cropped_metre_cloud_pick_maps_back_to_raw_rows_and_obeys_visibility(tmp_path):
    pytest.importorskip("open3d")
    source = tmp_path / "cropped.xyz"
    source.write_text("0 0 0\n0.1 0.01 0.03\n0.003 0.004 0.012\n", encoding="ascii")
    project, (_, full) = ProjectLibrary(tmp_path / "projects").import_asset(source, "point_cloud")
    context = load_source(project.asset, full, len(full), "m")
    cloud = cropped_cloud(full, np.array([True, False, True]))
    camera = (960, 720, ((1, 0, 0), (0, -1, 0), (0, 0, 1)), 1, (0, 0), (0, 0, 0))
    rotation, scale, center = camera_projection(*camera)
    positions = cloud.positions @ np.asarray(rotation)[:, :2] * scale + center
    point, selection, _ = select_feature(context, cloud, None, camera, positions[1], positions[1], "distance", None)
    assert selection["source_row"] == 2
    np.testing.assert_allclose(point, [3, 4, 12], atol=1e-12)
    hidden = PointVisibility.erase(np.array([False, True]), 1, None)
    with pytest.raises(ValueError, match="可见|拾中"):
        select_feature(context, cloud, hidden, camera, positions[1], positions[1], "distance", None)
    project.asset.path.write_text("0 0 0\n1 1 1\n", encoding="ascii")
    with pytest.raises(ValueError, match="源点云已变化"):
        select_feature(context, cloud, None, camera, positions[0], positions[0], "distance", None)


def test_workbench_box_selection_fits_two_planes_and_saves_step(tmp_path):
    pytest.importorskip("open3d")
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "steps.xyz"
    a = np.array([(x, y, 0) for x in range(-20, -9) for y in range(-5, 6)])
    b = np.array([(x, y, 5) for x in range(10, 21) for y in range(-5, 6)])
    np.savetxt(source, np.vstack((a, b)), fmt="%d")
    project, geometry = ProjectLibrary(tmp_path / "projects").import_asset(source, "point_cloud")
    window = MainWindow(project, geometry=geometry)
    try:
        window.show()
        window.stage_group.button(3).click()
        window.deferred_stage_tools["measureDimensions"].click()
        session = window.measurement
        session.kind.setCurrentIndex(session.kind.findData("plane_pair"))
        session.unit.setCurrentIndex(session.unit.findData("mm"))
        session.begin_button.click()
        wait_for(app, lambda: session.context is not None)
        viewport = window.viewport
        viewport.rotation = ((1, 0, 0), (0, -1, 0), (0, 0, 1))
        for first, last in ((0, len(a) - 1), (len(a), len(a) + len(b) - 1)):
            bounds = (pixel(viewport, first), pixel(viewport, last))
            low = QPoint(min(p.x() for p in bounds) - 4, min(p.y() for p in bounds) - 4)
            high = QPoint(max(p.x() for p in bounds) + 4, max(p.y() for p in bounds) + 4)
            QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=low)
            QTest.mouseMove(viewport, high)
            assert viewport.measurement_box is not None
            QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=high)
            wait_for(app, lambda: window.scan_task is None)
        assert session.result["step_mm"] == pytest.approx(5)
        assert session.result["planes"][0]["inlier_count"] == len(a)
        assert viewport.measurement_overlay is not None
        assert "5.000" in session.status.text()
        session.save_button.click()
        wait_for(app, lambda: window.scan_task is None)
        saved, = session.store.entries()
        assert len(saved["selections"]) == 2
        assert saved["selections"][0]["count"] == len(a)
        assert saved["angle_unit"] == "deg"
    finally:
        window.close()
