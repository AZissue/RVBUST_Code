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
    QApplication, QAbstractButton, QDialog, QDialogButtonBox, QTableWidget,
)

from src.acquisition.quality import evaluate_session
from src.core.rvc_camera import CameraFrame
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
