import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from src.project.geometry import PointCloud
from src.ui.geometry_render import camera_projection, project_vector
from src.ui.render_settings import RenderSettings
from src.ui.viewport import PartViewport


@pytest.fixture
def view():
    app = QApplication.instance() or QApplication([])
    cloud = PointCloud(np.array([[0, 0, 0], [17, -8, 2], [-9, 12, -4]], np.float32))
    widget = PartViewport((), cloud, render_settings=RenderSettings("cpu"))
    widget.resize(500, 360)
    widget.show()
    app.processEvents()
    yield widget
    widget.close()


def pivot(view):
    return view.navigation_pivot_position(view.camera_key())


def wheel(view, ticks):
    event = QWheelEvent(
        QPointF(view.rect().center()), QPointF(), QPoint(), QPoint(0, 120 * ticks),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False,
    )
    QApplication.sendEvent(view, event)


@pytest.mark.parametrize("button", [Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton])
def test_pivot_appears_after_drag_motion_and_hides_on_release(view, button):
    start = QPoint(240, 190)
    QTest.mousePress(view, button, pos=start)
    assert pivot(view) is None
    QTest.mouseMove(view, start + QPoint(21, 10))
    marker = pivot(view)
    assert marker is not None
    picture = view.grab().toImage()
    assert picture.pixelColor((marker * view.devicePixelRatioF()).toPoint()).name() == "#ffe45c"
    QTest.mouseRelease(view, button, pos=start + QPoint(21, 10))
    assert pivot(view) is None


def test_zoom_range_overlap_and_static_cleanup(view):
    wheel(view, 40)
    assert view.zoom == 8 and pivot(view) is not None
    QTest.mousePress(view, Qt.MouseButton.RightButton, pos=QPoint(240, 190))
    QTest.mouseMove(view, QPoint(257, 198))
    QTest.qWait(190)
    assert pivot(view) is not None
    QTest.mouseRelease(view, Qt.MouseButton.RightButton, pos=QPoint(257, 198))
    assert pivot(view) is None
    wheel(view, 1)
    assert pivot(view) is None
    wheel(view, -40)
    assert view.zoom == 0.55 and pivot(view) is not None
    QApplication.sendEvent(view, QEvent(QEvent.Type.UngrabMouse))
    assert pivot(view) is None
    view.reset_view()
    assert view.zoom == 1
    QTest.mousePress(view, Qt.MouseButton.RightButton, pos=QPoint(240, 190))
    QTest.mouseMove(view, QPoint(257, 198))
    wheel(view, 1)
    QTest.mouseRelease(view, Qt.MouseButton.RightButton, pos=QPoint(257, 198))
    assert pivot(view) is not None
    QTest.qWait(190)
    assert pivot(view) is None

    view.roi.set_mode("lasso")
    wheel(view, 1)
    QTest.mousePress(view, Qt.MouseButton.LeftButton, pos=QPoint(210, 190))
    QTest.mouseMove(view, QPoint(257, 198))
    assert pivot(view) is None
    QTest.mouseRelease(view, Qt.MouseButton.LeftButton, pos=QPoint(257, 198))


def test_middle_double_click_keeps_projected_points_at_the_same_pixels(view):
    def position(point):
        rotation, scale, (cx, cy) = camera_projection(*view.camera_key())
        x, y, _ = project_vector(point, rotation)
        return cx + x * scale, cy + y * scale

    before = [position(point) for point in view.points.positions]
    QTest.mouseDClick(view, Qt.MouseButton.MiddleButton, pos=QPoint(310, 200))
    assert view.pivot != (0.0, 0.0, 0.0)
    np.testing.assert_allclose([position(point) for point in view.points.positions], before, atol=1e-9)
    assert pivot(view) is None
    wheel(view, 1)
    assert pivot(view) is not None
    view.hide()
    assert pivot(view) is None


def test_grid_and_old_zoom_limit_are_still_used_for_demo_mesh(view):
    mesh = PartViewport(render_settings=RenderSettings("cpu"))
    mesh.resize(view.size())
    mesh.show()
    try:
        wheel(mesh, 40)
        assert mesh.zoom == 2.35 and pivot(mesh) is None
        view.set_sample_visible(False)
        # Without the grid or its fade, each background scanline has a single color.
        image = view.grab().toImage()
        for y in (20, 75, 125):
            assert len({image.pixel(x, y) for x in range(25, 450)}) == 1
    finally:
        mesh.close()
