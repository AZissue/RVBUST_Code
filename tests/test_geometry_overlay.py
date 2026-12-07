import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from src.project.geometry import Mesh, prepare_point_cloud
from src.ui.geometry_overlay import Layer, render_layers
from src.ui.geometry_render import orbit_rotation
from src.ui.render_settings import RenderSettings
from src.ui.viewport import PartViewport
from test_point_cloud_navigation import wheel


def test_overlay_pivot_uses_the_displayed_frame_camera():
    from threading import Event

    app = QApplication.instance() or QApplication([])
    view = PartViewport(render_settings=RenderSettings("cpu"))
    view.resize(500, 400)
    cloud = prepare_point_cloud(np.array([[0., 0., 0.], [7., 0., 2.]]), None)
    layers = (Layer(cloud), Layer(cloud))
    view.set_overlay(layers)
    view.pivot = (8., -4., 2.)
    view.drag_origin = QPointF(200, 200)
    view.drag_button = Qt.MouseButton.LeftButton
    view.drag_changed_view = True
    initial_camera = view.camera_key()
    initial_pivot = QPoint(250, 256)
    next_pivot = initial_pivot + QPoint(18, -9)
    marker = QColor("#ffe45c")
    old_color, new_color = QColor("#5b2737"), QColor("#315a6f")

    def image(color):
        result = QImage(view.size(), QImage.Format.Format_ARGB32)
        result.fill(color)
        return result

    def hold_frame(camera):
        view.overlay_pending = (view.overlay_revision, camera, True)
        view.overlay_engine = Event()

    def paint():
        result = image(Qt.GlobalColor.transparent)
        with QPainter(result) as painter:
            view.paint_scene(painter)
        return result

    try:
        hold_frame(initial_camera)
        view.finish_overlay((image(old_color), False), None)
        hold_frame(initial_camera)
        view.rotation = orbit_rotation(view.rotation, 0.15, -0.1)
        assert paint().pixelColor(initial_pivot) == marker

        view.drag_button = Qt.MouseButton.RightButton
        view.pan += QPointF(18, -9)
        waiting = paint()
        assert waiting.pixelColor(initial_pivot) == marker
        assert waiting.pixelColor(next_pivot) == old_color

        hold_frame(view.camera_key())
        view.finish_overlay((image(new_color), False), None)
        updated = paint()
        assert updated.pixelColor(initial_pivot) == new_color
        assert updated.pixelColor(next_pivot) == marker

        view.cancel_navigation()
        hold_frame(view.camera_key())
        assert paint().pixelColor(next_pivot) == new_color

        view.set_overlay(layers)
        view.drag_origin = QPointF(220, 192)
        view.drag_changed_view = True
        hold_frame(view.camera_key())
        assert paint().pixelColor(next_pivot) != marker
    finally:
        view.close()


def test_mesh_zoom_limit():
    app = QApplication.instance() or QApplication([])
    mesh = Mesh(np.zeros((3, 3)), np.array([[0, 1, 2]]), np.zeros((1, 3)))
    view = PartViewport(mesh, render_settings=RenderSettings("cpu"))
    try:
        wheel(view, 20000)
        assert view.zoom == 64
        view.reset_view()
        assert view.zoom == 1
    finally:
        view.close()


def test_overlay_uses_shared_coordinates_and_depth():
    mesh = Mesh(np.array([[-200, -200, 3], [200, -200, 3], [0, 200, 3]]),
                np.array([[0, 1, 2]]), np.array([[0, 0, 1]]))
    points = prepare_point_cloud(np.array([[0., 0., 1.], [7., 0., 1.]]), None)
    camera = (80, 80, tuple(map(tuple, np.eye(3))), 10, (0, -11.2), (0, 0, 0))
    layers = (Layer(mesh), Layer(points))
    depth = render_layers(layers, camera, 100)
    top = render_layers(layers, camera, 100, points_on_top=True)
    assert depth.pixelColor(40, 40).alpha() == 255
    assert depth.pixelColor(40, 40) != top.pixelColor(40, 40)
    assert top.pixelColor(40, 40).name() == "#ffe3a2"


def test_project_tree_checks_are_independent(tmp_path):
    from time import monotonic

    import open3d as o3d
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtTest import QTest

    from src.project.derived_geometry import DerivedGeometryStore
    from src.project.library import ProjectLibrary
    from src.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    path = tmp_path / "cloud.xyz"
    path.write_text("0 0 0\n2 0 0\n0 2 0\n", encoding="ascii")
    project, geometry = ProjectLibrary(tmp_path / "library").import_asset(path, "point_cloud")
    store = DerivedGeometryStore.for_project(project)
    mesh = o3d.geometry.TriangleMesh.create_box()
    first = store.publish(project.asset, mesh, "model", "Mesh A", "mm", "reconstruct", {}, {})
    second = store.publish(project.asset, mesh, "model", "Mesh B", "mm", "reconstruct", {}, {})
    window = MainWindow(project, geometry=geometry, render_settings=RenderSettings("cpu"))
    scene = window.project_scene
    root = window.sample_item
    a, b = window.geometry_edit.items[first.id], window.geometry_edit.items[second.id]
    checked, unchecked = Qt.CheckState.Checked, Qt.CheckState.Unchecked

    def wait(predicate):
        limit = monotonic() + 5
        while not predicate() and monotonic() < limit:
            QTest.qWait(10)
        assert predicate(), (scene.visible.keys(), scene.pending.keys(), window.message_output.toPlainText())

    try:
        window.show()
        window.viewport.pan = QPointF(17, 20)
        window.tree.setCurrentItem(a)
        assert a.checkState(0) == unchecked
        a.setCheckState(0, checked)
        wait(lambda: len(scene.visible) == 2)
        wait(lambda: window.viewport.overlay_frame is not None)
        assert window.viewport.pan == QPointF(17, 20)
        assert root.checkState(0) == a.checkState(0) == checked
        assert window.tree.currentItem() is a
        row = window.tree.visualItemRect(b)
        indicator = next(QPoint(x, row.center().y()) for x in range(row.left(), row.right())
                         if window.tree.checkbox_at(QPoint(x, row.center().y())) is b)
        QTest.mouseClick(window.tree.viewport(), Qt.MouseButton.LeftButton, pos=indicator)
        assert b.checkState(0) == checked and window.tree.currentItem() is a
        b.setCheckState(0, unchecked)
        wait(lambda: scene.load_task is None)
        assert len(scene.visible) == 2
        b.setCheckState(0, checked)
        wait(lambda: len(scene.visible) == 3)
        window.tree.setCurrentItem(root)
        window.viewport.roi.set_mode("lasso")
        assert not window.viewport.overlay_layers and len(scene.visible) == 3
        window.viewport.roi.set_mode("navigate")
        assert len(window.viewport.overlay_layers) == 3
        window.switch_view("2d")
        window.switch_view("3d")
        assert len(window.viewport.overlay_layers) == 3
        root.setCheckState(0, unchecked)
        assert len(window.viewport.overlay_layers) == 2
        a.setCheckState(0, unchecked)
        assert not window.viewport.overlay_layers and window.viewport.sample_visible
        b.setCheckState(0, unchecked)
        assert not window.viewport.sample_visible
        assert not scene.visible
    finally:
        window.close()


def test_raw_camera_overlay_uses_last_successfully_checked_frame(tmp_path, monkeypatch):
    from time import monotonic

    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from src.project.library import ProjectLibrary
    from src.reconstruction.marker_scan import FrameStore
    from src.ui.main_window import MainWindow

    _app = QApplication.instance() or QApplication([])
    project = ProjectLibrary(tmp_path).create("转台")
    store = FrameStore(project.acquisition_directory)
    points = np.array([[1., 1., 2.], [2., 1., 2.], [1., 2., 2.]])
    first = store.save_capture(points=points, image=np.full((3, 3), 30, np.uint8))
    second = store.save_capture(points=points + 2, image=np.full((3, 3), 80, np.uint8))
    third = store.save_capture(points=points + 4, depth=np.ones((3, 3)))
    invalid = store.save_capture(points=np.zeros((3, 3)))
    broken_image = store.save_capture(points=points + 6, image=np.zeros((3, 3, 5)))
    window = MainWindow(project, render_settings=RenderSettings("cpu"))
    scene = window.project_scene
    a, b, c, bad, broken = (window.frame_items[path].child(0)
                            for path in (first, second, third, invalid, broken_image))

    def wait(predicate):
        limit = monotonic() + 5
        while not predicate() and monotonic() < limit:
            QTest.qWait(10)
        assert predicate()

    try:
        assert scene.set_raw_camera_overlay(True)
        pose = np.eye(4)
        pose[0, 3] = 20.
        registered_pose = tuple(map(tuple, pose))
        scene.stitch_poses.update(dict.fromkeys((first, second, third), registered_pose))
        monkeypatch.setattr(scene, "read_stitch_poses", lambda: None)
        a.setCheckState(0, Qt.CheckState.Checked)
        b.setCheckState(0, Qt.CheckState.Checked)
        wait(lambda: len(scene.visible) == 2)
        assert window.viewport.overlay_notice == "相机坐标叠加"
        assert scene.pose(scene.source(a)) is None
        bad.setCheckState(0, Qt.CheckState.Checked)
        wait(lambda: bad.checkState(0) == Qt.CheckState.Unchecked)
        window.tree.setCurrentItem(c)
        assert c.checkState(0) == Qt.CheckState.Unchecked
        assert len(scene.visible) == 2
        window.activate_preview(c, force=True)
        wait(lambda: len(scene.visible) == 3)
        c.setCheckState(0, Qt.CheckState.Unchecked)
        b.setCheckState(0, Qt.CheckState.Unchecked)
        window.switch_view("2d")
        wait(lambda: window.image_asset == (second, "image"))
        assert window.image_view.picture.pixelColor(0, 0).red() == 80
        window.switch_view("3d")
        assert len(scene.visible) == 1
        c.setCheckState(0, Qt.CheckState.Checked)
        wait(lambda: len(scene.visible) == 2)
        window.switch_view("2d")
        assert window.image_view.picture.isNull()
        assert window.image_view.text() == "帧 03 无 2D 图像"
        broken.setCheckState(0, Qt.CheckState.Checked)
        wait(lambda: window.image_view.text() == "帧 05 的 2D 图像读取失败")
        assert window.image_view.picture.isNull()
        broken.setCheckState(0, Qt.CheckState.Unchecked)
        assert scene.set_raw_camera_overlay(False)
        assert scene.pose(scene.source(a)) == registered_pose
        assert len(scene.visible) == 2
    finally:
        window.close()


def test_mesh_depth_is_independent_of_layer_order():
    near = Mesh(np.array([[-100, -100, 2], [100, -100, 2], [0, 100, 2]]),
                np.array([[0, 1, 2]]), np.array([[0, 0, 1]]))
    far = Mesh(near.vertices - (0, 0, 1), near.triangles, np.array([[1, 0, 0]]))
    camera = (80, 80, tuple(map(tuple, np.eye(3))), 10, (0, -11.2), (0, 0, 0))
    front = render_layers((Layer(near),), camera, 100)
    behind = render_layers((Layer(far),), camera, 100)
    assert front.pixel(40, 40) != behind.pixel(40, 40)
    for layers in ((Layer(near), Layer(far)), (Layer(far), Layer(near))):
        assert render_layers(layers, camera, 100).pixel(40, 40) == front.pixel(40, 40)


def test_layer_uses_the_recorded_pose_and_unit_scale():
    from src.ui.geometry_overlay import IDENTITY

    cloud = prepare_point_cloud(np.array([[1., 2., 0.], [0., 0., 0.]]), None)
    pose = ((0, -1, 0, 8), (1, 0, 0, 5), (0, 0, 1, 0), (0, 0, 0, 1))
    layer = Layer(cloud, 1000., pose)
    scale, offset = layer.mapping(IDENTITY)
    basis, _ = layer.placement()
    np.testing.assert_allclose(cloud.positions[0] @ basis * scale + offset, (-1992, 1005, 0))


def test_overlay_falls_back_to_light_frame_after_memory_error(monkeypatch):
    from threading import Event

    from src.ui import viewport
    from src.ui.geometry_overlay import IDENTITY

    attempts = []
    image = object()

    def draw(_layers, _camera, budget, *, interaction, **_kwargs):
        attempts.append((budget, interaction))
        if not interaction:
            raise MemoryError
        return image

    monkeypatch.setattr(viewport, "render_layers", draw)
    result = PartViewport.render_overlay_frame(
        (), (), 1000000, scene=IDENTITY, points_on_top=False, interaction=False, cancelled=Event())
    assert result == (image, True)
    assert attempts == [(1000000, False), (32768, True)]
