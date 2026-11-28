from pathlib import Path
import os
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from src.reconstruction.marker_scan import FrameStore, capture_record, stitch_records
from src.reconstruction.live_stitch import capture_and_append


def sample_frame(shift=0, translation=(0, 0, 0)):
    image = np.full((110, 175), 220, np.uint8)
    for x, y in ((25, 24), (72, 31), (129, 18), (44, 76), (116, 80)):
        cv2.circle(image, (x + shift, y), 7, 30, -1)
    y, x = np.indices(image.shape)
    points = np.stack((x - shift, y, np.full_like(x, 450)), axis=-1).astype(np.float32)
    points -= np.array(translation, dtype=np.float32)
    return image, points


class MarkerStitchTest(unittest.TestCase):
    def test_live_stitch_keeps_published_cloud_when_a_frame_cannot_align(self):
        with TemporaryDirectory() as directory:
            store = FrameStore(Path(directory))
            first = capture_and_append(store, *sample_frame())
            self.assertEqual(first.scene.frame_count, 1)
            initial_preview = first.scene.preview.positions.copy()
            second = capture_and_append(store, *sample_frame(3, (11, -4, 8)))
            self.assertEqual(second.scene.frame_count, 2)
            self.assertEqual(second.scene.point_count, 2 * first.scene.point_count)
            np.testing.assert_allclose(
                second.scene.preview.positions[: len(initial_preview)], initial_preview
            )
            published = store.result_path.read_bytes()
            image, points = sample_frame()
            image[:] = 220
            rejected = capture_and_append(store, image, points)
            self.assertIsNone(rejected.scene)
            self.assertTrue(rejected.record.path.is_file())
            self.assertEqual(store.result_path.read_bytes(), published)
            resumed = capture_and_append(
                FrameStore(Path(directory)), *sample_frame(1, (5, -2, 0))
            )
            self.assertEqual(resumed.scene.frame_count, 3)

    def test_recognizes_persisted_frames_and_stitches_in_reference_millimetres(self):
        with TemporaryDirectory() as directory:
            store = FrameStore(Path(directory))
            first = capture_record(store, *sample_frame())
            second = capture_record(store, *sample_frame(3, (11, -4, 8)))
            self.assertEqual(first.valid_markers, 5)
            self.assertEqual(store.records(), [first.path, second.path])
            result = stitch_records(store, store.records())
            self.assertEqual(result.pair_counts, (5,))
            self.assertLess(result.rms_mm, 0.01)
            np.testing.assert_allclose(
                result.transforms[1][:3, 3], (11, -4, 8), atol=0.01
            )
            self.assertTrue(result.path.is_file())

    def test_live_stitch_recovers_from_a_first_frame_without_markers(self):
        with TemporaryDirectory() as directory:
            store = FrameStore(Path(directory))
            image, points = sample_frame()
            image[:] = 220
            first = capture_and_append(store, image, points)
            self.assertTrue(first.scene.provisional)
            second = capture_and_append(store, *sample_frame())
            self.assertTrue(second.scene.reference_replaced)
            self.assertEqual(second.scene.frame_count, 1)
            self.assertFalse(second.scene.provisional)
            self.assertEqual(len(store.records()), 2)
            self.assertEqual(
                capture_and_append(store, *sample_frame()).scene.frame_count, 2
            )

    def test_invalid_depth_and_ambiguous_markers_never_publish_a_result(self):
        with TemporaryDirectory() as directory:
            store = FrameStore(Path(directory))
            image, points = sample_frame()
            points[:] = np.nan
            with self.assertRaisesRegex(ValueError, "有效点云"):
                capture_record(store, image, points)
            image, points = sample_frame()
            image[:] = 220
            for x, y in ((25, 25), (75, 25), (25, 75), (75, 75)):
                cv2.circle(image, (x, y), 7, 30, -1)
            capture_record(store, image, points)
            capture_record(store, image, points)
            with self.assertRaisesRegex(ValueError, "同等可信"):
                stitch_records(store, store.records())
            self.assertFalse(store.result_path.exists())

    def test_workbench_imports_recognizes_and_restores_a_stitched_result(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        import open3d as o3d
        from PySide6.QtCore import QThreadPool
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QAbstractButton, QDialog
        from src.project.library import ProjectLibrary
        from src.project.scan import ScanSettings
        from src.ui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        self.addCleanup(QThreadPool.globalInstance().waitForDone)

        def wait_for(condition):
            deadline = monotonic() + 8
            while not condition() and monotonic() < deadline:
                QTest.qWait(10)
            self.assertTrue(condition())

        with TemporaryDirectory() as directory:
            root = Path(directory)
            library = ProjectLibrary(root / "projects")
            project = library.create("标记点验证", scan=ScanSettings("markers"))
            window = MainWindow(project)
            self.addCleanup(window.close)
            window.show()
            offline = window.findChild(QAbstractButton, "importMarkerFrame")
            self.assertTrue(offline.isEnabled())
            with patch("src.ui.main_window.QMessageBox.warning") as warning:
                preview = None
                for index in range(2):
                    image, points = sample_frame(index * 3, (index * 11, 0, 0))
                    image_path, cloud_path = (
                        root / f"{index}.png",
                        root / f"{index}.ply",
                    )
                    cv2.imencode(".png", image)[1].tofile(image_path)
                    cloud = o3d.geometry.PointCloud(
                        o3d.utility.Vector3dVector(points.reshape(-1, 3))
                    )
                    self.assertTrue(o3d.io.write_point_cloud(str(cloud_path), cloud))
                    with patch(
                        "src.ui.main_window.pick_file",
                        side_effect=[image_path, cloud_path],
                    ):
                        offline.click()
                    wait_for(lambda: window.scan_task is None)
                    self.assertEqual(window.live_scene.frame_count, index + 1)
                    self.assertIs(window.sample_item, window.live_stitch_item)
                    if preview is None:
                        preview = window.viewport
                        preview.zoom = 1.6
                    else:
                        self.assertIs(window.viewport, preview)
                        self.assertEqual(preview.zoom, 1.6)
                window.findChild(QAbstractButton, "stageAcquisition").click()
                camera = SimpleNamespace(model="测试相机")
                window.camera_connection.connected = camera, "X2"
                window.camera_connection.changed.emit()
                from src.core.rvc_camera import CameraFrame

                with patch.object(
                    window.camera_connection._session,
                    "capture_assets",
                    return_value=CameraFrame(*sample_frame(1)),
                ):
                    window.findChild(QAbstractButton, "captureFrame").click()
                    wait_for(lambda: window.live_scene.frame_count == 3)
                self.assertIs(window.viewport, preview)
                self.assertEqual(preview.zoom, 1.6)
                window.findChild(QAbstractButton, "inspectMarkers").click()
                wait_for(lambda: window.findChild(QDialog, "markerDialog") is not None)
                window.findChild(QDialog, "markerDialog").close()
                paths = window.frame_store.records()
                with patch(
                    "src.ui.main_window.choose_stitch_frames", return_value=paths
                ):
                    window.findChild(QAbstractButton, "runAlignment").click()
                wait_for(lambda: window.scan_task is None)
                warning.assert_not_called()
            self.assertTrue(window.frame_store.result_path.is_file())
            self.assertIs(window.stitched_item, window.sample_item)
            reopened = MainWindow(library.load(project.path))
            self.addCleanup(reopened.close)
            reopened.show()
            self.assertEqual(reopened.scan_frame_group.childCount(), 3)
            reopened.tree.setCurrentItem(reopened.stitched_item)
            wait_for(lambda: reopened.sample_item is reopened.stitched_item)
            self.assertEqual(
                len(reopened.viewport.points), 3 * len(points.reshape(-1, 3))
            )
            app.processEvents()
