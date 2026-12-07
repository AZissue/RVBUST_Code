from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from src.core.rvc_camera import CameraFrame
from src.project.library import ProjectLibrary
from src.reconstruction.marker_scan import FrameStore


class FrameArchiveTest(unittest.TestCase):
    def test_independent_frames_and_external_project_import(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            project = ProjectLibrary(root / "source").create("采集测试")
            self.assertIsNotNone(project.acquisition_directory)
            store = FrameStore(project.acquisition_directory)
            image = np.full((2, 3), 42, dtype=np.uint8)
            depth = np.full((2, 3), 400, dtype=np.float32)
            first = store.save_capture(image=image, depth=depth)
            second = store.save_capture(points=np.ones((5, 3), dtype=np.float32))
            self.assertNotEqual(first.parent, second.parent)
            self.assertEqual(store.all_frames(), [first, second])
            self.assertEqual(store.records(), [])
            with np.load(first, allow_pickle=False) as data:
                np.testing.assert_array_equal(data["image"], image)
                np.testing.assert_array_equal(data["depth"], depth)
            imported, _ = ProjectLibrary(root / "target").import_project(project.path)
            imported_frames = FrameStore(imported.acquisition_directory).all_frames()
            self.assertEqual([path.read_bytes() for path in imported_frames],
                             [first.read_bytes(), second.read_bytes()])

    def test_legacy_frame_and_failed_mesh_write(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            store = FrameStore(root)
            legacy = root / "frame-000001-12345678.npz"
            np.savez(legacy, image=np.ones((2, 3)), points=np.ones((2, 3, 3)))
            new = store.save_capture(image=np.ones((2, 3)))
            with self.assertRaises(OSError):
                store.save_capture(image=np.ones((2, 3)), save_mesh=lambda path: False)
            self.assertEqual(store.records(), [legacy])
            self.assertEqual(store.all_frames(), [legacy, new])
            self.assertEqual(len(list(root.iterdir())), 2)

    def test_workbench_archives_camera_frames_and_previews_all_asset_types(self):
        import open3d as o3d
        from PySide6.QtCore import QThreadPool, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QAbstractButton
        from src.ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        self.addCleanup(QThreadPool.globalInstance().waitForDone)

        def wait_for(condition):
            deadline = monotonic() + 10
            while not condition() and monotonic() < deadline:
                QTest.qWait(10)
            self.assertTrue(condition())

        def write_mesh(path):
            mesh = o3d.geometry.TriangleMesh(
                o3d.utility.Vector3dVector([[0, 0, 0], [1, 0, 0], [0, 1, 0]]),
                o3d.utility.Vector3iVector([[0, 1, 2]]),
            )
            mesh.compute_vertex_normals()
            return o3d.io.write_triangle_mesh(str(path), mesh)

        with TemporaryDirectory() as directory:
            library = ProjectLibrary(Path(directory))
            project = library.create("相机帧")
            window = MainWindow(project)
            self.addCleanup(window.close)
            window.show()
            window.camera_connection.connected = SimpleNamespace(model="测试相机"), "X2"
            window.camera_connection.changed.emit()
            window.findChild(QAbstractButton, "stageAcquisition").click()
            capture = window.findChild(QAbstractButton, "captureFrame")
            image = np.full((2, 3), 42, dtype=np.uint8)
            points = np.array([[0, 0, 3], [0, 2, 3], [1, 0, 3]], dtype=np.float32)
            depth = np.array([[0, 300, 500], [350, 400, 450]], dtype=np.float32)
            full = CameraFrame(image, points, depth, write_mesh)
            with patch.object(window.camera_connection._session, "capture_assets",
                              side_effect=[full, CameraFrame(image=image)]):
                self.assertTrue(capture.isEnabled())
                capture.click()
                wait_for(lambda: window.scan_task is None and len(window.frame_items) == 1)
                capture.click()
                wait_for(lambda: window.scan_task is None and len(window.frame_items) == 2)
            first = window.scan_frame_group.child(0)
            second = window.scan_frame_group.child(1)
            self.assertEqual([first.child(i).text(0) for i in range(first.childCount())],
                             ["点云", "2D 图像", "深度图", "Mesh 面片"])
            self.assertEqual(second.childCount(), 1)
            self.assertEqual(window.image_view.picture.pixelColor(0, 0).red(), 42)
            window.tree.setCurrentItem(first.child(0))
            first.child(0).setCheckState(0, Qt.CheckState.Checked)
            wait_for(lambda: not window.project_scene.pending)
            self.assertEqual(len(window.viewport.points), 3)
            viewport = window.viewport
            window.view_buttons["2d"].click()
            wait_for(lambda: window.scan_task is None)
            self.assertIs(window.view_stack.currentWidget(), window.image_view)
            window.view_buttons["3d"].click()
            self.assertIs(window.view_stack.currentWidget(), window.geometry_view)
            self.assertIs(window.viewport, viewport)
            window.tree.setCurrentItem(first.child(2))
            wait_for(lambda: window.scan_task is None)
            self.assertEqual(window.image_view.picture.pixelColor(0, 0).red(), 0)
            self.assertNotEqual(window.image_view.picture.pixelColor(1, 0).rgb(), 0xff000000)
            window.tree.setCurrentItem(first.child(3))
            first.child(3).setCheckState(0, Qt.CheckState.Checked)
            wait_for(lambda: not window.project_scene.pending)
            self.assertEqual(len(window.viewport.faces), 1)
            self.assertEqual(len(window.viewport.overlay_layers), 2)
            reopened = MainWindow(library.load(project.path))
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.scan_frame_group.child(0).childCount(), 4)
            self.assertEqual(reopened.scan_frame_group.child(1).childCount(), 1)
            app.processEvents()
