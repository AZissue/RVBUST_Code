import os
from time import monotonic
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QPoint, QThreadPool, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFrame, QToolButton

from src.pointcloud.spatial_preview import SpatialPointIndex
from src.project.geometry import PointCloud
from src.ui.main_window import MainWindow
from src.ui.point_cloud_roi import projected_roi
from src.ui import point_cloud_roi
from src.ui.render_settings import RenderSettings


class PointCloudRoiTest(unittest.TestCase):
    def test_indexed_batches_preserve_every_index_and_respect_the_limit(self):
        from types import SimpleNamespace

        order = np.array([7, 2, 9, 4, 1, 3, 8, 0, 5, 6])
        index = SimpleNamespace(
            order=order, counts=np.array([2, 1, 7]), starts=np.array([0, 2, 3]),
            visible_tiles=lambda *_: (np.array([1, 0, 2]), None),
        )
        cloud = PointCloud(np.zeros((40, 3), dtype=np.float32), spatial_index=index)
        with patch.object(point_cloud_roi, "ROI_BATCH_SIZE", 4):
            batches = list(point_cloud_roi.roi_batches(cloud, None, 1, (0, 0), (0, 0), (1, 1)))
        self.assertEqual([len(batch) for batch in batches], [3, 4, 3])
        np.testing.assert_array_equal(np.concatenate(batches), order[[2, 0, 1, 3, 4, 5, 6, 7, 8, 9]])

    def test_long_self_intersecting_lasso_preserves_crossing_and_boundary_rules(self):
        corners = np.array([(87, 118), (107, 138), (87, 138), (107, 118)])
        vertices = np.vstack([
            start + (stop - start) * np.linspace(0, 1, 10, endpoint=False)[:, None]
            for start, stop in zip(corners, np.roll(corners, -1, axis=0))
        ])
        positions = np.array([
            [0, -5, 0], [0, 5, 0], [-8, 0, 0], [8, 0, 0],
            [0, 0, -25], [0, 0, 25], [0, -10, 0], [-10, -10, 0], [0, 11, 0],
        ], dtype=np.float32)
        camera = (194, 200, ((1, 0, 0), (0, 1, 0), (0, 0, 1)), 1, (0, 0), (0, 0, 0))
        for path in (vertices, vertices[::-1]):
            mask = projected_roi(PointCloud(positions), camera, path)
            self.assertEqual(np.flatnonzero(mask).tolist(), [0, 1, 4, 5, 6, 7])

    def test_indexed_selection_keeps_boundary_and_overlapping_depth_points(self):
        corners = np.array([
            [-5, -5, -20], [5, 5, 20], [0, 0, -10], [0, 0, 10], [5.1, 0, 0],
        ])
        outside = np.tile([60, 60, 0], (100, 1))
        positions = np.vstack((corners, outside)).astype(np.float32)
        cloud = PointCloud(positions, spatial_index=SpatialPointIndex.build(positions))
        camera = (194, 200, ((1, 0, 0), (0, 1, 0), (0, 0, 1)), 1, (0, 0), (0, 0, 0))
        rectangle = ((92, 123), (102, 123), (102, 133), (92, 133))
        triangle = ((92, 123), (102, 123), (92, 133))
        for shape, is_rectangle, expected in (
            (rectangle, True, [0, 1, 2, 3]),
            (triangle, False, [0, 2, 3]),
        ):
            with self.subTest(rectangle=is_rectangle):
                mask = projected_roi(cloud, camera, shape, rectangle=is_rectangle)
                self.assertEqual(np.flatnonzero(mask).tolist(), expected)

    def test_rectangle_edits_full_resolution_cloud_and_preserves_colors(self):
        app = QApplication.instance() or QApplication([])
        self.addCleanup(QThreadPool.globalInstance().waitForDone)
        cloud = PointCloud(
            np.array([[0, 0, 0], [0, 0, 5], [40, 40, 0]], dtype=np.float32),
            np.array([10, 20, 30], dtype=np.uint32),
        )
        window = MainWindow(geometry=((), cloud), render_settings=RenderSettings("cpu", 1, 1))
        self.addCleanup(window.close)
        window.show()
        app.processEvents()
        viewport = window.viewport
        toolbar = window.findChild(QFrame, "roiToolbar")
        self.assertLess(toolbar.width(), viewport.width())
        self.assertAlmostEqual(toolbar.geometry().center().x(), viewport.geometry().center().x(), delta=1)
        viewport.rotation = ((1, 0, 0), (0, 1, 0), (0, 0, 1))
        center = QPoint(viewport.width() // 2, round(viewport.height() * 0.64))

        def button(name):
            control = window.findChild(QToolButton, name)
            self.assertIsNotNone(control, name)
            return control

        def wait_enabled(control):
            deadline = monotonic() + 5
            while not control.isEnabled() and monotonic() < deadline:
                QTest.qWait(5)
            self.assertTrue(control.isEnabled())

        def select_rectangle():
            button("roiRectangle").click()
            QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=center - QPoint(10, 10))
            QTest.mouseMove(viewport, center + QPoint(10, 10))
            QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=center + QPoint(10, 10))

        select_rectangle()
        wait_enabled(button("roiCrop"))
        log = window.message_output.toPlainText()
        self.assertRegex(log, r"ROI 矩形选择.*3 点.*选中 2 点.*提交.*后台.*投影与粗筛")
        self.assertRegex(log, r"ROI 矩形选择.*CPU 首帧")
        button("roiCrop").click()
        wait_enabled(button("roiUndo"))
        self.assertEqual(viewport.points.argb.tolist(), [10, 20])
        self.assertRegex(window.message_output.toPlainText(), r"ROI 裁剪.*3 点.*剩余 2 点.*提交.*复制.*索引")
        button("roiUndo").click()
        self.assertIs(viewport.points, cloud)
        button("roiRedo").click()
        self.assertEqual(viewport.points.argb.tolist(), [10, 20])
        button("roiUndo").click()
        select_rectangle()
        wait_enabled(button("roiDelete"))
        button("roiDelete").click()
        wait_enabled(button("roiUndo"))
        self.assertIs(viewport.points, cloud)
        self.assertEqual(viewport.points.argb.tolist(), [10, 20, 30])
        self.assertEqual(viewport.roi.history.visible_count, 1)
        self.assertEqual(viewport.settled_points.argb.tolist(), [30])
        button("roiUndo").click()
        self.assertEqual(viewport.roi.history.visible_count, 3)
        button("roiRedo").click()
        self.assertEqual(viewport.roi.history.visible_count, 1)
        select_rectangle()
        wait_enabled(button("roiInvert"))
        self.assertEqual(viewport.roi.selection_count, 0)
        self.assertRegex(window.message_output.toPlainText(), r"ROI 显示擦除.*剩余 1 点")
        self.assertFalse(button("roiRedo").isEnabled())
        button("roiInvert").click()
        wait_enabled(button("roiDelete"))
        self.assertEqual(viewport.roi.selection_count, 1)
        button("roiDelete").click()
        wait_enabled(button("roiUndo"))
        self.assertEqual(viewport.roi.history.visible_count, 0)
        button("roiUndo").click()
        self.assertEqual(viewport.roi.history.visible_count, 1)

        button("roiUndo").click()
        corners = [
            center + QPoint(-10, -10), center + QPoint(10, -10),
            center + QPoint(10, 10), center + QPoint(-10, 10),
        ]
        for mode in ("roiPolygon", "roiLasso"):
            with self.subTest(mode=mode):
                button(mode).click()
                left = Qt.MouseButton.LeftButton
                if mode == "roiPolygon":
                    for corner in corners:
                        QTest.mouseClick(viewport, left, pos=corner)
                    QTest.keyClick(viewport, Qt.Key.Key_Return)
                else:
                    QTest.mousePress(viewport, left, pos=corners[0])
                    for corner in corners[1:]:
                        QTest.mouseMove(viewport, corner)
                    QTest.mouseRelease(viewport, left, pos=corners[0])
                wait_enabled(button("roiCrop"))
                if mode == "roiLasso":
                    self.assertRegex(window.message_output.toPlainText(), r"ROI 套索选择.*轨迹 [0-9]+ 顶点")
                button("roiCrop").click()
                wait_enabled(button("roiUndo"))
                self.assertEqual(viewport.points.argb.tolist(), [10, 20])
                button("roiUndo").click()

        QTest.keyClick(viewport, Qt.Key.Key_Escape)
        button("roiInvert").click()
        wait_enabled(button("roiDelete"))
        button("roiDelete").click()
        wait_enabled(button("roiUndo"))
        self.assertIs(viewport.points, cloud)
        self.assertEqual(viewport.roi.history.visible_count, 0)
        button("roiUndo").click()
        self.assertIs(viewport.points, cloud)
