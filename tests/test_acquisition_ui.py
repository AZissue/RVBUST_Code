import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import cv2
import numpy as np
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QAbstractButton, QDialog, QDialogButtonBox, QMessageBox, QTableWidget,
)

from src.acquisition.quality import evaluate_session
from src.core.rvc_camera import CameraFrame, CameraPreviewFrame
from src.project.library import ProjectLibrary
from src.project.scan import ScanSettings
from src.ui.acquisition_dialogs import AcquisitionSetupDialog, QualityDialog
from src.ui.main_window import MainWindow


def sample_frame(shift=0, translation=(0, 0, 0)):
    image = np.full((110, 175), 220, np.uint8)
    for x, y in ((25, 24), (72, 31), (129, 18), (44, 76), (116, 80)):
        cv2.circle(image, (x + shift, y), 7, 30, -1)
    y, x = np.indices(image.shape)
    points = np.stack((x - shift, y, np.full_like(x, 450)), axis=-1).astype(np.float32)
    points -= np.array(translation, dtype=np.float32)
    return image, points


class AcquisitionUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_for(self, predicate, timeout=8):
        deadline = monotonic() + timeout
        while not predicate() and monotonic() < deadline:
            QTest.qWait(10)
        self.assertTrue(predicate())

    def make_window(self, root):
        library = ProjectLibrary(root / "projects")
        project = library.create("自动采集", scan=ScanSettings("markers"))
        window = MainWindow(project)
        self.addCleanup(window.close)
        window.show()
        window.camera_connection.connected = SimpleNamespace(model="测试相机"), "X2"
        window.camera_connection.changed.emit()
        return window

    def start_plan(self, window, count=3, mode="timed"):
        def configure():
            dialog = self.app.activeModalWidget()
            self.assertIsNotNone(dialog)
            dialog.mode.setCurrentIndex(dialog.mode.findData(mode))
            dialog.frame_count.setValue(count)
            dialog.interval_seconds.setValue(0)
            dialog.settle_seconds.setValue(0)
            dialog.button_box.button(QDialogButtonBox.StandardButton.Ok).click()

        QTimer.singleShot(0, configure)
        window.findChild(QAbstractButton, "startAutoCapture").click()
        self.app.processEvents()

    def test_setup_dialog_defaults_and_validation(self):
        dialog = AcquisitionSetupDialog()
        self.addCleanup(dialog.close)
        dialog.show()
        self.assertEqual(dialog.plan().frame_count, 12)
        self.assertEqual(dialog.plan().interval_s, 1.0)
        self.assertEqual(dialog.plan().thresholds.min_valid_points, 1000)
        dialog.mode.setCurrentIndex(dialog.mode.findData("turntable"))
        dialog.frame_count.setValue(2)
        dialog.angle_step.setValue(360)
        dialog.button_box.button(QDialogButtonBox.StandardButton.Ok).click()
        self.assertIn("重复", dialog.error.text())
        self.assertTrue(dialog.isVisible())
        dialog.angle_step.setValue(30)
        dialog.button_box.button(QDialogButtonBox.StandardButton.Ok).click()
        self.assertFalse(dialog.isVisible())
        self.assertEqual(dialog.plan().angles(), (0.0, 30.0))

    def test_three_frame_task_quality_and_reopen(self):
        with TemporaryDirectory() as directory:
            window = self.make_window(Path(directory))
            with patch.object(
                window.camera_connection._session, "capture_assets",
                side_effect=lambda: CameraFrame(*sample_frame()),
            ) as capture:
                self.start_plan(window, 3)
                self.wait_for(lambda: window.acquisition_controller.state == "completed")
                self.assertEqual(capture.call_count, 3)
            self.assertEqual(window.live_scene.frame_count, 3)
            session = window.acquisition_controller.session
            self.assertTrue(session.path.is_file())
            self.assertTrue(evaluate_session(session).passed)
            self.assertIn("3/3", window.loading_caption.text())

            window.findChild(QAbstractButton, "checkScanQuality").click()
            self.app.processEvents()
            quality = window.findChild(QDialog, "acquisitionQualityDialog")
            self.assertIsNotNone(quality)
            self.assertIn("通过", quality.summary.text())
            self.assertEqual(quality.details.rowCount(), 3)
            quality.close()
            project = window.project
            window.close()
            reopened = MainWindow(ProjectLibrary(project.path.parent.parent).load(project.path))
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.acquisition_controller.state, "idle")
            self.assertFalse(reopened.simulated_turntable.is_connected)
            self.assertEqual(reopened.session_store.latest().session_id, session.session_id)

    def test_preview_drains_before_single_capture_and_resumes_with_live_markers(self):
        with TemporaryDirectory() as directory:
            window = self.make_window(Path(directory))
            session = window.camera_connection._session
            image, points = sample_frame()
            entered, release = Event(), Event()
            order = []

            def capture_preview():
                order.append("2d")
                if not entered.is_set():
                    entered.set()
                    assert release.wait(5)
                return CameraPreviewFrame(image, monotonic())

            def capture_3d():
                order.append("3d")
                if order.count("3d") == 2:
                    raise RuntimeError("模拟 3D 取图失败")
                return CameraFrame(image, points)

            preview = window.findChild(QAbstractButton, "previewCapture")
            single = window.findChild(QAbstractButton, "previewCapture3d")
            recognition = window.findChild(QAbstractButton, "previewRecognition")
            with patch.object(session, "capture_2d", capture_preview), patch.object(session, "capture_assets", capture_3d):
                try:
                    self.assertTrue(recognition.isChecked())
                    preview.click()
                    self.wait_for(entered.is_set)
                    single.click()
                    single.click()
                    self.assertEqual(order, ["2d"])
                    self.assertIn("等待", window.live_preview_status.text())
                finally:
                    release.set()
                self.wait_for(lambda: len(window.image_view.markers) == 5)
                self.assertEqual(order[:3], ["2d", "3d", "2d"])
                self.assertEqual(order.count("3d"), 1)
                self.assertEqual(len(window.frame_store.all_frames()), 1)
                self.assertIs(window.view_stack.currentWidget(), window.image_view)
                recognition.click()
                self.assertFalse(window.image_view.markers)
                recognition.click()
                self.wait_for(lambda: len(window.image_view.markers) == 5)
                single.click()
                self.wait_for(lambda: "模拟 3D 取图失败" in window.message_output.toPlainText())
                dialog = window.findChild(QMessageBox, "singleCaptureFailure")
                self.assertIsNotNone(dialog)
                dialog.close()
                self.wait_for(lambda: len(window.image_view.markers) == 5)
                self.assertEqual(len(window.frame_store.all_frames()), 1)
                preview.click()
                self.assertTrue(window.image_view.picture.isNull())
                self.wait_for(lambda: window.camera_connection.operation is None)

    def test_manual_shot_displays_rejected_frame_and_allows_retake(self):
        with TemporaryDirectory() as directory:
            window = self.make_window(Path(directory))
            image, points = sample_frame()
            blank = np.full_like(image, 220)
            depth = np.full(image.shape, 450, dtype=np.float32)
            single = window.findChild(QAbstractButton, "previewCapture3d")
            with patch.object(window.camera_connection._session, "capture_assets", side_effect=[
                CameraFrame(points=np.zeros_like(points), depth=depth),
                CameraFrame(image, points), CameraFrame(blank, points),
            ]), patch.object(QMessageBox, "warning") as asset_warning:
                single.click()
                self.wait_for(lambda: window.findChild(QMessageBox, "singleCaptureFailure") is not None)
                dialog = window.findChild(QMessageBox, "singleCaptureFailure")
                frame = window.scan_frame_group.child(0)
                self.assertIn("配准失败", frame.text(0))
                self.assertIn("无法建立参考帧", dialog.text())
                next(button for button in dialog.buttons() if button.text() == "查看本帧").click()
                self.wait_for(lambda: window.scan_task is None)
                asset_warning.assert_not_called()
                self.assertFalse(window.image_view.picture.isNull())
                self.wait_for(single.isEnabled)
                single.click()
                self.wait_for(lambda: window.live_scene is not None)
                self.assertIn("参考帧", window.scan_frame_group.child(1).text(0))
                scene = window.live_scene
                single.click()
                self.wait_for(lambda: window.findChild(QMessageBox, "singleCaptureFailure") is not None)
                dialog = window.findChild(QMessageBox, "singleCaptureFailure")
                self.assertIs(window.live_scene, scene)
                self.assertIs(window.sample_item, window.live_stitch_item)
                next(button for button in dialog.buttons() if button.text() == "继续／补拍").click()
                self.wait_for(single.isEnabled)

    def test_close_waits_for_2d_and_releases_only_once(self):
        with TemporaryDirectory() as directory:
            window = self.make_window(Path(directory))
            session = window.camera_connection._session
            entered, release = Event(), Event()

            def capture():
                entered.set()
                assert release.wait(5)
                return CameraPreviewFrame(sample_frame()[0], monotonic())

            with patch.object(session, "capture_2d", capture), patch.object(session, "shutdown") as shutdown:
                try:
                    window.findChild(QAbstractButton, "previewCapture").click()
                    self.wait_for(entered.is_set)
                    self.assertFalse(window.close())
                    self.assertFalse(window.close())
                    self.assertTrue(window.isVisible())
                    shutdown.assert_not_called()
                finally:
                    release.set()
                self.wait_for(lambda: not window.isVisible())
                shutdown.assert_called_once_with()
                self.assertTrue(window.image_view.picture.isNull())

    def test_close_during_preview_single_shot_preserves_archive_and_exits(self):
        with TemporaryDirectory() as directory:
            window = self.make_window(Path(directory))
            session = window.camera_connection._session
            entered, release = Event(), Event()
            image, points = sample_frame()

            def capture_3d():
                entered.set()
                assert release.wait(5)
                return CameraFrame(image, points)

            with patch.object(session, "capture_2d", side_effect=lambda: CameraPreviewFrame(image, monotonic())), patch.object(
                session, "capture_assets", capture_3d,
            ), patch.object(session, "shutdown") as shutdown, patch.object(window, "show_live_scene") as show_scene:
                try:
                    window.findChild(QAbstractButton, "previewCapture").click()
                    window.findChild(QAbstractButton, "previewCapture3d").click()
                    self.wait_for(entered.is_set)
                    self.assertFalse(window.close())
                    shutdown.assert_not_called()
                finally:
                    release.set()
                self.wait_for(lambda: not window.isVisible())
                self.assertEqual(len(window.frame_store.all_frames()), 1)
                show_scene.assert_not_called()
                shutdown.assert_called_once_with()

    def test_preview_discards_late_detection_and_reports_capture_fault(self):
        with TemporaryDirectory() as directory:
            window = self.make_window(Path(directory))
            session = window.camera_connection._session
            detecting, release = Event(), Event()
            image, _ = sample_frame()

            def detect(_image):
                detecting.set()
                assert release.wait(5)
                return [{"pixel": [10, 10], "ellipse_2d": [8, 8, 0]}]

            with patch("src.ui.camera_preview.detect_circle_candidates", detect), patch.object(
                session, "capture_2d", side_effect=[
                    CameraPreviewFrame(image, monotonic()),
                    CameraPreviewFrame(None, monotonic()),
                    RuntimeError("设备不可用"),
                ],
            ), patch.object(session, "disconnect") as disconnect:
                try:
                    window.findChild(QAbstractButton, "previewCapture").click()
                    self.wait_for(detecting.is_set)
                    window.findChild(QAbstractButton, "previewRecognition").click()
                finally:
                    release.set()
                self.wait_for(lambda: window.camera_preview._detection is None)
                self.assertFalse(window.image_view.markers)
                self.wait_for(lambda: "空图像" in window.live_preview_status.text())
                self.assertTrue(window.image_view.picture.isNull())
                self.wait_for(lambda: window.camera_connection.connected is None)
                self.assertIn("重新连接", window.live_preview_status.text())
                self.assertIn("设备不可用", window.message_output.toPlainText())
                disconnect.assert_called_once_with()

    def test_batch_switch_waits_for_preview_and_sdk_shutdown(self):
        with TemporaryDirectory() as directory:
            window = self.make_window(Path(directory))
            session = window.camera_connection._session
            entered, release = Event(), Event()
            order = []

            def capture():
                entered.set()
                assert release.wait(5)
                order.append("2d")
                return CameraPreviewFrame(sample_frame()[0], monotonic())

            with patch.object(session, "capture_2d", capture), patch.object(
                session, "shutdown", side_effect=lambda: order.append("shutdown"),
            ):
                try:
                    window.findChild(QAbstractButton, "previewCapture").click()
                    self.wait_for(entered.is_set)
                    window.set_batch_projects(["当前工程", "下一个工程"], 0, lambda index: order.append(index))
                    window.batch_projects.menu().actions()[1].trigger()
                    self.assertEqual(order, [])
                finally:
                    release.set()
                self.wait_for(lambda: len(order) == 3)
                self.assertEqual(order, ["2d", "shutdown", 1])
                self.assertTrue(window.image_view.picture.isNull())

    def test_pause_resume_and_stop_use_real_tool_buttons(self):
        with TemporaryDirectory() as directory:
            window = self.make_window(Path(directory))
            started = Event()
            release = Event()

            def blocked_capture():
                started.set()
                self.assertTrue(release.wait(5))
                return CameraFrame(*sample_frame())

            with patch.object(window.camera_connection._session, "capture_assets", side_effect=blocked_capture):
                self.start_plan(window, 1)
                self.wait_for(started.is_set)
                window.findChild(QAbstractButton, "pauseCapture").click()
                release.set()
                self.wait_for(lambda: window.acquisition_controller.state == "paused")
                window.findChild(QAbstractButton, "pauseCapture").click()
                self.wait_for(lambda: window.acquisition_controller.state == "completed")

            started.clear()
            release.clear()
            with patch.object(window.camera_connection._session, "capture_assets", side_effect=blocked_capture):
                self.start_plan(window, 2)
                self.wait_for(started.is_set)
                window.findChild(QAbstractButton, "stopCapture").click()
                self.assertEqual(window.acquisition_controller.state, "stopping")
                release.set()
                self.wait_for(lambda: window.acquisition_controller.state == "stopped")
                self.assertEqual(len(window.acquisition_controller.session.frames), 1)

    def test_open_camera_dialog_blocks_automatic_capture(self):
        with TemporaryDirectory() as directory:
            window = self.make_window(Path(directory))
            window.camera_dialog = QDialog(window)
            window.camera_dialog.open()
            window.update_scan_tools()
            self.assertFalse(window.findChild(QAbstractButton, "startAutoCapture").isEnabled())
            window.show_acquisition_setup(True)
            self.assertIsNone(window.findChild(QDialog, "acquisitionSetupDialog"))
            window.camera_dialog.close()
            window.camera_dialog_closed()
            window.update_scan_tools()
            self.assertTrue(window.findChild(QAbstractButton, "startAutoCapture").isEnabled())

    def test_simulated_turntable_and_empty_quality_state(self):
        with TemporaryDirectory() as directory:
            window = self.make_window(Path(directory))
            connect = window.findChild(QAbstractButton, "connectTurntable")
            connect.click()
            self.assertTrue(window.simulated_turntable.is_connected)
            self.assertIn("模拟", connect.toolTip())
            self.assertIn("未连接真实硬件", connect.toolTip())
            with patch.object(
                window.camera_connection._session, "capture_assets",
                side_effect=lambda: CameraFrame(*sample_frame()),
            ):
                self.start_plan(window, 2, mode="turntable")
                self.wait_for(lambda: window.acquisition_controller.state == "completed")
            self.assertEqual(
                [frame.angle_deg for frame in window.acquisition_controller.session.frames],
                [0.0, 30.0],
            )
            empty = QualityDialog()
            self.addCleanup(empty.close)
            empty.set_summary(None, ())
            self.assertIn("暂无", empty.summary.text())
            self.assertEqual(empty.details.rowCount(), 0)


if __name__ == "__main__":
    unittest.main()
