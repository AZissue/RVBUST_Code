from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np

from src.acquisition.plans import AcquisitionPlan
from src.acquisition.quality import (
    evaluate_session, failed_frame_result, frame_result_from_update,
)
from src.acquisition.sessions import FrameResult, SessionStore
from src.reconstruction.live_stitch import LiveUpdate
from src.reconstruction.marker_scan import FrameRecord


class AcquisitionQualityTest(unittest.TestCase):
    def test_metrics_are_extracted_from_real_raw_and_marker_frames(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "frame-000001-abcdef12" / "capture.npz"
            raw.parent.mkdir()
            points = np.array([[0, 0, 0], [1, 2, 3], [np.nan, 2, 3], [0, 0, 0]], dtype=np.float32)
            np.savez(raw, points=points)
            raw_result = frame_result_from_update(raw, 0)
            self.assertEqual(raw_result.path, "frame-000001-abcdef12/capture.npz")
            self.assertEqual(raw_result.valid_points, 1)

            marker_path = root / "frame-000002-abcdef12" / "frame-000002-abcdef12.npz"
            marker_path.parent.mkdir()
            np.savez(marker_path, point_count=2000)
            record = FrameRecord(marker_path, 4, 5, "局部警告")
            update = LiveUpdate(
                record, SimpleNamespace(rms_mm=0.5, provisional=False), "未叠加警告",
            )
            marker_result = frame_result_from_update(update, 1, 90)
            self.assertEqual(marker_result.valid_points, 2000)
            self.assertEqual(marker_result.valid_markers, 4)
            self.assertEqual(marker_result.total_markers, 5)
            self.assertEqual(marker_result.rms_mm, 0.5)
            self.assertIn("局部警告", marker_result.warning)
            self.assertIn("未叠加警告", marker_result.warning)

    def test_provisional_first_frame_cannot_pass_quality(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "frame-000001-abcdef12" / "frame-000001-abcdef12.npz"
            path.parent.mkdir()
            np.savez(path, point_count=2000)
            update = LiveUpdate(
                FrameRecord(path, 5, 5, ""),
                SimpleNamespace(rms_mm=None, provisional=True),
            )
            frame = frame_result_from_update(update, 0)
            self.assertIn("参考坐标系", frame.warning)
            session = SessionStore(root).create(AcquisitionPlan.timed(frame_count=1), marker_mode=True)
            session.frames.append(frame)
            session.status = "completed"
            self.assertFalse(evaluate_session(session).passed)

    def test_complete_session_passes_and_reports_max_rms(self):
        with TemporaryDirectory() as directory:
            session = SessionStore(Path(directory)).create(AcquisitionPlan.timed(frame_count=2), marker_mode=True)
            session.frames.extend([
                FrameResult(0, path="frame0.npz", valid_points=2000, valid_markers=5, total_markers=5, rms_mm=0.5),
                FrameResult(1, path="frame1.npz", valid_points=1800, valid_markers=4, total_markers=5, rms_mm=0.7),
            ])
            session.status = "completed"
            summary = evaluate_session(session)
            self.assertTrue(summary.passed)
            self.assertEqual(summary.status, "passed")
            self.assertEqual(summary.succeeded, 2)
            self.assertEqual(summary.completion_percent, 100)
            self.assertEqual(summary.max_rms_mm, 0.7)
            self.assertEqual(summary.max_rms_frame, 2)
            self.assertIsNone(summary.angle_coverage_percent)

    def test_thresholds_warnings_and_incomplete_sessions_do_not_pass(self):
        with TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            cases = (
                (FrameResult(0, path="frame.npz", valid_points=999, valid_markers=5), "completed", "insufficient_points"),
                (FrameResult(0, path="frame.npz", valid_points=2000, valid_markers=2), "completed", "insufficient_markers"),
                (FrameResult(0, path="frame.npz", valid_points=2000, valid_markers=5, rms_mm=2.1), "completed", "max_rms_mm"),
                (FrameResult(0, path="frame.npz", valid_points=2000, valid_markers=5, warning="未对齐"), "completed", "status"),
                (FrameResult(0, path="frame.npz", valid_points=2000, valid_markers=5), "stopped", "status"),
                (failed_frame_result(0, None, "采集失败"), "completed", "failed"),
            )
            for frame, status, field in cases:
                with self.subTest(field=field, status=status):
                    session = store.create(AcquisitionPlan.timed(frame_count=1), marker_mode=True)
                    session.frames.append(frame)
                    session.status = status
                    summary = evaluate_session(session)
                    self.assertFalse(summary.passed)
                    self.assertEqual(summary.status, "warning")
                    if field in ("insufficient_points", "insufficient_markers", "failed"):
                        self.assertEqual(getattr(summary, field), 1)
                    if field == "max_rms_mm":
                        self.assertEqual(summary.max_rms_mm, 2.1)

    def test_angle_coverage_counts_only_successful_planned_angles(self):
        with TemporaryDirectory() as directory:
            plan = AcquisitionPlan.turntable(frame_count=3, angle_step_deg=90)
            session = SessionStore(Path(directory)).create(plan, turntable_kind="simulated")
            session.frames.extend([
                FrameResult(0, 0, "frame0.npz", valid_points=2000),
                FrameResult(1, 90, "frame1.npz", valid_points=2000),
                failed_frame_result(2, 180, "移动失败"),
            ])
            session.status = "failed"
            summary = evaluate_session(session)
            self.assertEqual(summary.covered_angles, 2)
            self.assertAlmostEqual(summary.angle_coverage_percent, 2 / 3 * 100)
            self.assertFalse(summary.passed)

    def test_non_marker_session_ignores_marker_metrics(self):
        with TemporaryDirectory() as directory:
            session = SessionStore(Path(directory)).create(AcquisitionPlan.timed(frame_count=1), marker_mode=False)
            session.frames.append(FrameResult(
                0, path="frame.npz", valid_points=2000, valid_markers=0, rms_mm=99,
            ))
            session.status = "completed"
            summary = evaluate_session(session)
            self.assertTrue(summary.passed)
            self.assertEqual(summary.insufficient_markers, 0)
            self.assertIsNone(summary.max_rms_mm)
            self.assertIsNone(summary.max_rms_frame)


if __name__ == "__main__":
    unittest.main()
