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
from src.reconstruction import live_stitch
from src.reconstruction.live_stitch import archive_camera_frame, capture_and_append


def sample_frame(shift=0, translation=(0, 0, 0), *,
                 centers=((25, 24), (72, 31), (129, 18), (44, 76), (116, 80))):
    image = np.full((110, 175), 220, np.uint8)
    for x, y in centers:
        cv2.circle(image, (x + shift, y), 7, 30, -1)
    y, x = np.indices(image.shape)
    points = np.stack((x - shift, y, np.full_like(x, 450)), axis=-1).astype(np.float32)
    points -= np.array(translation, dtype=np.float32)
    return image, points


class MarkerStitchTest(unittest.TestCase):
    def test_live_stitch_preserves_historical_cloud_and_restores_committed_poses(self):
        with TemporaryDirectory() as directory:
            store = FrameStore(Path(directory))
            first = capture_and_append(store, *sample_frame())
            self.assertFalse(store.result_path.exists())
            self.assertEqual(first.scene.frame_count, 1)
            initial_preview = first.scene.preview.positions.copy()
            second = capture_and_append(store, *sample_frame(3, (11, -4, 8)))
            self.assertEqual(second.scene.frame_count, 2)
            self.assertEqual(second.scene.point_count, 2 * first.scene.point_count)
            np.testing.assert_allclose(
                second.scene.preview.positions[: len(initial_preview)], initial_preview
            )
            published = stitch_records(store, store.records()).path.read_bytes()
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
            registration = resumed.registration
            self.assertEqual(registration.reference, store.frame_name(second.record.path))
            np.testing.assert_allclose(registration.camera_to_project[:3, 3], (5, -2, 0), atol=0.01)
            reopened = live_stitch.restore_live_scene(FrameStore(store.directory))
            np.testing.assert_allclose(reopened.preview.positions, resumed.scene.preview.positions)
            self.assertEqual(store.result_path.read_bytes(), published)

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
            self.assertIsNone(first.scene)
            self.assertEqual(first.registration.status, "rejected")
            self.assertIn("无法建立参考帧", first.alignment_error)
            second = capture_and_append(store, *sample_frame())
            self.assertEqual(second.scene.frame_count, 1)
            self.assertEqual(second.registration.status, "anchor")
            self.assertEqual(len(store.records()), 2)
            self.assertEqual(
                capture_and_append(store, *sample_frame()).scene.frame_count, 2
            )

    def test_unaligned_camera_assets_are_saved_with_a_rejection(self):
        from src.core.rvc_camera import CameraFrame

        with TemporaryDirectory() as directory:
            store = FrameStore(Path(directory))
            image, points = sample_frame()
            for camera_frame, reason in (
                (CameraFrame(image, points, pixel_aligned=False), "对齐"),
                (CameraFrame(image[:, :-1], points), "尺寸"),
                (CameraFrame(image, np.zeros_like(points)), "没有有效点云"),
            ):
                with self.subTest(reason=reason):
                    update = archive_camera_frame(store, camera_frame, align_markers=True)
                    self.assertEqual(update.registration.status, "rejected")
                    self.assertIn(reason, update.alignment_error)
                    with np.load(update.record.path) as frame:
                        np.testing.assert_array_equal(frame["points"], camera_frame.points)
            self.assertIsNone(live_stitch.restore_live_scene(store))
            with self.assertRaisesRegex(ValueError, "未返回有效"):
                archive_camera_frame(store, CameraFrame(), align_markers=True)

    def test_registration_falls_back_to_older_reference_and_preserves_rotation(self):
        near = ((20, 20), (47, 38), (23, 68))
        far = ((78, 22), (145, 33), (110, 93))
        with TemporaryDirectory() as directory:
            store = FrameStore(Path(directory))
            anchor = capture_and_append(store, *sample_frame(centers=near + far))
            second = capture_and_append(store, *sample_frame(centers=near))
            self.assertEqual(second.scene.frame_count, 2)
            image, points = sample_frame(centers=far)
            rotation = np.array([[0, -1, 0], [1, 0, 0], [0, 0, 1]])
            translation = np.array([15, -6, 11])
            third = capture_and_append(store, image, (points - translation) @ rotation)
            self.assertEqual(third.registration.reference, store.frame_name(anchor.record.path))
            np.testing.assert_allclose(third.registration.camera_to_project[:3, :3], rotation, atol=0.01)
            np.testing.assert_allclose(third.registration.camera_to_project[:3, 3], translation, atol=0.01)
            self.assertEqual(third.scene.frame_count, 3)

    def test_rms_limit_rejects_a_match_and_records_its_metrics(self):
        with TemporaryDirectory() as directory:
            store = FrameStore(Path(directory))
            capture_and_append(store, *sample_frame())
            image, points = sample_frame()
            points[20:29, 21:30, 0] += 0.8
            update = capture_and_append(store, image, points, max_rms_mm=0.05)
            self.assertIsNone(update.scene)
            self.assertEqual(update.registration.status, "rejected")
            self.assertEqual(update.registration.matches, 5)
            self.assertGreater(update.registration.rms_mm, 0.05)
            self.assertEqual(live_stitch.restore_live_scene(store).frame_count, 1)

    def test_failed_pose_commit_leaves_a_viewable_frame_outside_the_reference_chain(self):
        with TemporaryDirectory() as directory:
            store = FrameStore(Path(directory))
            first = capture_and_append(store, *sample_frame())
            with patch("src.reconstruction.live_stitch.os.replace", side_effect=OSError("写入失败")):
                pending = capture_and_append(store, *sample_frame(2, (7, 0, 0)))
            self.assertEqual(pending.registration.status, "pending")
            self.assertTrue(pending.record.path.is_file())
            reopened = FrameStore(store.directory)
            self.assertEqual(live_stitch.restore_live_scene(reopened).frame_count, 1)
            resumed = capture_and_append(reopened, *sample_frame())
            self.assertEqual(resumed.registration.reference, store.frame_name(first.record.path))

    def test_imported_scan_retains_its_committed_pose_chain(self):
        from src.project.library import ProjectLibrary
        from src.project.scan import ScanSettings

        with TemporaryDirectory() as directory:
            root = Path(directory)
            project = ProjectLibrary(root / "source").create("配准工程", scan=ScanSettings("markers"))
            store = FrameStore(project.acquisition_directory)
            capture_and_append(store, *sample_frame())
            latest = capture_and_append(store, *sample_frame(2, (8, 0, 0)))
            imported, _ = ProjectLibrary(root / "target").import_project(project.path)
            scene = live_stitch.restore_live_scene(FrameStore(imported.acquisition_directory))
            self.assertIsNotNone(scene)
            self.assertEqual(scene.frame_count, 2)
            np.testing.assert_allclose(scene.preview.positions, latest.scene.preview.positions)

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
            first = capture_and_append(store, image, points)
            second = capture_and_append(store, image, points)
            self.assertEqual(first.registration.status, "anchor")
            self.assertEqual(second.registration.status, "rejected")
            self.assertIn("同等可信", second.alignment_error)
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
                wait_for(lambda: window.image_asset == (window.frame_store.records()[-1], "image"))
                self.assertTrue(window.image_view.markers)
                self.assertIn("有效三维圆点", window.image_view.summary)
                self.assertIsNone(window.findChild(QDialog, "markerDialog"))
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
            reopened.activate_preview(reopened.stitched_item, force=True)
            wait_for(lambda: reopened.sample_item is reopened.stitched_item)
            self.assertEqual(
                len(reopened.viewport.points), 3 * len(points.reshape(-1, 3))
            )
            self.assertIn("参考帧", reopened.scan_frame_group.child(0).text(0))
            self.assertIn("已配准", reopened.scan_frame_group.child(2).text(0))
            reopened.tree.setCurrentItem(reopened.live_stitch_item)
            wait_for(lambda: reopened.sample_item is reopened.live_stitch_item)
            self.assertEqual(reopened.live_scene.frame_count, 3)
            app.processEvents()
