import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PySide6.QtCore import QObject, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from src.acquisition.controller import AcquisitionController
from src.acquisition.plans import AcquisitionPlan
from src.acquisition.sessions import SessionStore
from src.acquisition.turntable import SimulatedTurntable


class FakeCameraConnection(QObject):
    capture_finished = Signal(object, object)

    def __init__(self):
        super().__init__()
        self.connected = ("相机", "X2")
        self.operation = None
        self.calls = []
        self.refuse_next = False

    def capture(self, process_frame):
        if self.refuse_next:
            self.refuse_next = False
            return False
        if self.operation is not None:
            return False
        self.calls.append(process_frame)
        self.operation = "capture"
        return True

    def complete(self, update=None, error=None):
        self.operation = None
        self.capture_finished.emit(update, error)


class AcquisitionControllerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = SessionStore(self.root)
        self.camera = FakeCameraConnection()
        self.turntable = SimulatedTurntable()
        self.controller = AcquisitionController(
            self.camera, object(), True, self.store, turntable=self.turntable,
        )
        self.frames = []
        self.controller.frame_finished.connect(
            lambda update, error: self.frames.append((update, error))
        )

    def wait_for(self, predicate, timeout=1):
        deadline = monotonic() + timeout
        while not predicate() and monotonic() < deadline:
            QTest.qWait(5)
        self.assertTrue(predicate())

    def frame_path(self, index):
        path = self.root / f"frame-{index:06d}-abcdef12" / "capture.npz"
        path.parent.mkdir(exist_ok=True)
        np.savez(path, point_count=2000)
        return path

    def test_single_capture_completes_and_preserves_existing_signal_shape(self):
        progress = []
        self.controller.progress_changed.connect(lambda *args: progress.append(args))
        self.assertTrue(self.controller.capture_single())
        self.assertEqual(self.controller.state, "running")
        self.assertTrue(self.controller.session.marker_mode)
        self.assertEqual(len(self.camera.calls), 1)
        path = self.frame_path(0)
        self.camera.complete(path)
        self.assertEqual(self.controller.state, "completed")
        self.assertEqual(self.controller.session.status, "completed")
        self.assertEqual(len(self.controller.session.frames), 1)
        self.assertEqual(self.frames, [(path, None)])
        self.assertEqual(progress[-1], (1, 1, None))

    def test_timed_frames_never_overlap(self):
        self.controller.start(AcquisitionPlan.timed(frame_count=3, interval_s=0))
        self.assertEqual(len(self.camera.calls), 1)
        self.assertFalse(self.controller.start(AcquisitionPlan.timed()))
        self.assertEqual(len(self.camera.calls), 1)
        for index in range(3):
            self.camera.complete(self.frame_path(index))
            if index < 2:
                self.wait_for(lambda: len(self.camera.calls) == index + 2)
        self.wait_for(lambda: self.controller.state == "completed")
        self.assertEqual(len(self.camera.calls), 3)
        self.assertEqual([frame.index for frame in self.controller.session.frames], [0, 1, 2])

    def test_pause_during_capture_finishes_frame_and_resume_uses_next_index(self):
        self.controller.start(AcquisitionPlan.timed(frame_count=2, interval_s=0))
        self.controller.pause()
        self.assertEqual(self.controller.state, "running")
        self.camera.complete(self.frame_path(0))
        self.assertEqual(self.controller.state, "paused")
        QTest.qWait(20)
        self.assertEqual(len(self.camera.calls), 1)
        self.controller.resume()
        self.wait_for(lambda: len(self.camera.calls) == 2)
        self.camera.complete(self.frame_path(1))
        self.wait_for(lambda: self.controller.state == "completed")
        self.assertEqual([frame.index for frame in self.controller.session.frames], [0, 1])

    def test_pause_and_stop_during_wait_prevent_another_capture(self):
        self.controller.start(AcquisitionPlan.timed(frame_count=3, interval_s=0.05))
        self.camera.complete(self.frame_path(0))
        self.controller.pause()
        self.assertEqual(self.controller.state, "paused")
        QTest.qWait(70)
        self.assertEqual(len(self.camera.calls), 1)
        self.controller.resume()
        self.wait_for(lambda: len(self.camera.calls) == 2)
        self.camera.complete(self.frame_path(1))
        self.controller.stop()
        self.assertEqual(self.controller.state, "stopped")
        QTest.qWait(70)
        self.assertEqual(len(self.camera.calls), 2)

    def test_stop_during_capture_preserves_current_frame_and_stops(self):
        self.controller.start(AcquisitionPlan.timed(frame_count=2, interval_s=0))
        self.controller.stop()
        self.assertEqual(self.controller.state, "stopping")
        path = self.frame_path(0)
        self.camera.complete(path)
        self.assertEqual(self.controller.state, "stopped")
        self.assertEqual(self.controller.session.frames[0].path, path.relative_to(self.root).as_posix())
        QTest.qWait(20)
        self.assertEqual(len(self.camera.calls), 1)

    def test_success_resets_consecutive_failure_count(self):
        self.controller.start(AcquisitionPlan.timed(frame_count=5, interval_s=0))
        self.camera.complete(error="失败 1")
        self.wait_for(lambda: len(self.camera.calls) == 2)
        self.camera.complete(self.frame_path(1))
        self.wait_for(lambda: len(self.camera.calls) == 3)
        self.camera.complete(error="失败 2")
        self.wait_for(lambda: len(self.camera.calls) == 4)
        self.camera.complete(error="失败 3")
        self.wait_for(lambda: len(self.camera.calls) == 5)
        self.assertEqual(self.controller.state, "running")
        self.camera.complete(error="失败 4")
        self.wait_for(lambda: self.controller.state == "failed")
        self.assertEqual(len(self.camera.calls), 5)

    def test_three_consecutive_failures_stop_the_plan(self):
        self.controller.start(AcquisitionPlan.timed(frame_count=5, interval_s=0))
        for index in range(3):
            self.camera.complete(error=f"失败 {index}")
            if index < 2:
                self.wait_for(lambda: len(self.camera.calls) == index + 2)
        self.wait_for(lambda: self.controller.state == "failed")
        self.assertEqual(len(self.camera.calls), 3)
        self.assertEqual(len(self.frames), 3)

    def test_session_save_failure_stops_without_starting_another_frame(self):
        self.controller.start(AcquisitionPlan.timed(frame_count=2, interval_s=0))
        path = self.frame_path(0)
        with patch.object(self.store, "save", side_effect=OSError("disk full")):
            self.camera.complete(path)
        self.assertTrue(path.is_file())
        self.assertEqual(self.controller.state, "failed")
        self.assertIn("disk full", self.controller.error)
        QTest.qWait(20)
        self.assertEqual(len(self.camera.calls), 1)

    def test_turntable_angles_move_and_settle_before_capture(self):
        moves = []
        self.turntable.move_finished.connect(lambda angle, error: moves.append((angle, error)))
        self.turntable.open()
        self.controller.start(AcquisitionPlan.turntable(
            frame_count=3, start_angle_deg=350, angle_step_deg=20, settle_s=0.03,
        ))
        expected = (350.0, 10.0, 30.0)
        for index, angle in enumerate(expected):
            self.wait_for(lambda: len(moves) == index + 1)
            self.assertEqual(moves[index], (angle, ""))
            self.assertEqual(len(self.camera.calls), index)
            self.wait_for(lambda: len(self.camera.calls) == index + 1)
            self.camera.complete(self.frame_path(index))
        self.wait_for(lambda: self.controller.state == "completed")
        self.assertEqual([frame.angle_deg for frame in self.controller.session.frames], list(expected))

    def test_turntable_pause_after_move_captures_without_moving_again(self):
        self.turntable.delay_s = 0.03
        moves = []
        self.turntable.move_finished.connect(lambda angle, error: moves.append((angle, error)))
        self.turntable.open()
        self.controller.start(AcquisitionPlan.turntable(frame_count=1, settle_s=0.05))
        self.controller.pause()
        self.wait_for(lambda: bool(moves))
        self.assertEqual(self.controller.state, "paused")
        self.assertEqual(len(self.camera.calls), 0)
        self.controller.resume()
        QTest.qWait(10)
        self.assertEqual(len(self.camera.calls), 0)
        self.wait_for(lambda: len(self.camera.calls) == 1)
        self.assertEqual(len(moves), 1)
        self.camera.complete(self.frame_path(0))
        self.wait_for(lambda: self.controller.state == "completed")

    def test_turntable_stop_during_move_prevents_capture(self):
        self.turntable.delay_s = 0.03
        self.turntable.open()
        self.controller.start(AcquisitionPlan.turntable(frame_count=1))
        self.controller.stop()
        self.assertEqual(self.controller.state, "stopped")
        QTest.qWait(50)
        self.assertEqual(len(self.camera.calls), 0)

    def test_turntable_move_failure_records_angle_without_capture(self):
        self.turntable.fail_angles = {0.0}
        self.turntable.open()
        self.controller.start(AcquisitionPlan.turntable(frame_count=1))
        self.wait_for(lambda: bool(self.controller.session.frames))
        frame = self.controller.session.frames[0]
        self.assertEqual(frame.angle_deg, 0)
        self.assertIn("失败", frame.error)
        self.assertEqual(len(self.camera.calls), 0)

    def test_turntable_must_be_connected_and_stale_move_is_ignored(self):
        self.assertFalse(self.controller.start(AcquisitionPlan.turntable(frame_count=1)))
        self.assertIn("转台", self.controller.error)
        self.assertEqual(len(self.camera.calls), 0)
        self.turntable.open()
        self.controller.start(AcquisitionPlan.turntable(frame_count=1, settle_s=0))
        self.wait_for(lambda: len(self.camera.calls) == 1)
        self.turntable.move_finished.emit(0.0, "")
        QTest.qWait(20)
        self.assertEqual(len(self.camera.calls), 1)
        self.camera.complete(self.frame_path(0))

    def test_turntable_restart_after_stop_cancels_old_move(self):
        self.turntable.delay_s = 0.05
        self.turntable.open()
        self.controller.start(AcquisitionPlan.turntable(frame_count=1, settle_s=0))
        self.controller.stop()
        self.controller.start(AcquisitionPlan.turntable(
            frame_count=1, start_angle_deg=30, settle_s=0,
        ))
        self.wait_for(lambda: len(self.camera.calls) == 1)
        self.assertEqual(self.turntable.angle_deg, 30)
        self.camera.complete(self.frame_path(0))
        self.wait_for(lambda: self.controller.state == "completed")

    def test_turntable_pause_during_settle_resumes_full_wait(self):
        moves = []
        self.turntable.move_finished.connect(lambda angle, error: moves.append((angle, error)))
        self.turntable.open()
        self.controller.start(AcquisitionPlan.turntable(frame_count=1, settle_s=0.05))
        self.wait_for(lambda: bool(moves))
        self.controller.pause()
        self.assertEqual(self.controller.state, "paused")
        self.controller.resume()
        QTest.qWait(10)
        self.assertEqual(len(self.camera.calls), 0)
        self.wait_for(lambda: len(self.camera.calls) == 1)
        self.camera.complete(self.frame_path(0))

    def test_refused_camera_capture_finishes_with_an_error(self):
        self.camera.refuse_next = True
        self.controller.start(AcquisitionPlan.timed(frame_count=1))
        self.wait_for(lambda: self.controller.state == "completed")
        self.assertIn("忙", self.controller.session.frames[0].error)
        self.assertEqual(len(self.camera.calls), 0)

    def test_stopping_save_failure_still_records_inflight_frame(self):
        self.controller.start(AcquisitionPlan.timed(frame_count=2))
        with patch.object(self.store, "save", side_effect=OSError("disk full")):
            self.controller.stop()
        path = self.frame_path(0)
        self.camera.complete(path)
        self.assertEqual(self.controller.state, "failed")
        self.assertEqual(self.frames, [(path, None)])
        self.assertEqual(len(self.controller.session.frames), 1)
        self.assertEqual(self.controller.session.frames[0].path, path.relative_to(self.root).as_posix())
        self.assertEqual(len(self.camera.calls), 1)

    def test_unavailable_camera_or_active_task_rejects_start(self):
        self.camera.connected = None
        self.assertFalse(self.controller.start(AcquisitionPlan.timed()))
        self.assertEqual(self.controller.state, "failed")
        self.assertIn("相机", self.controller.error)
        self.assertEqual(len(self.camera.calls), 0)

        self.camera.connected = ("相机", "X2")
        self.controller.start(AcquisitionPlan.timed(frame_count=2))
        self.assertFalse(self.controller.start(AcquisitionPlan.timed()))
        self.assertEqual(len(self.camera.calls), 1)
        self.camera.operation = None
        self.controller.stop()


if __name__ == "__main__":
    unittest.main()
