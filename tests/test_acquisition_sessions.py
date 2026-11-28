import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.acquisition.plans import AcquisitionPlan
from src.acquisition.sessions import FrameResult, SessionStore


class AcquisitionSessionTest(unittest.TestCase):
    def test_create_and_reload_preserve_plan_frames_and_device_kind(self):
        with TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            session = store.create(
                AcquisitionPlan.turntable(frame_count=2, angle_step_deg=90),
                turntable_kind="simulated", marker_mode=True,
            )
            self.assertTrue(session.path.is_file())
            self.assertEqual(session.path.parent, Path(directory) / "sessions")
            session.frames.append(FrameResult(
                0, 0.0, "frame-000001/capture.npz", 2000, 5, 6, 0.25,
            ))
            session.status = "running"
            store.save(session)
            session.frames.append(FrameResult(
                1, 90.0, "frame-000002/capture.npz", 1800, 4, 5, 0.35,
            ))
            session.status = "completed"
            store.save(session)

            loaded = store.latest()
            self.assertEqual(loaded.session_id, session.session_id)
            self.assertEqual(loaded.plan, session.plan)
            self.assertEqual(loaded.turntable_kind, "simulated")
            self.assertTrue(loaded.marker_mode)
            self.assertEqual(loaded.status, "completed")
            self.assertEqual(loaded.frames, session.frames)
            data = json.loads(session.path.read_text(encoding="utf-8"))
            self.assertEqual(data["plan"]["thresholds"]["min_valid_points"], 1000)
            self.assertNotIn(str(Path(directory)), session.path.read_text(encoding="utf-8"))

    def test_latest_uses_creation_time_and_ignores_damaged_files(self):
        with TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            self.assertIsNone(store.latest())
            first = store.create(AcquisitionPlan.timed())
            second = store.create(AcquisitionPlan.timed())
            first.created_at = "2000-01-01T00:00:00+00:00"
            second.created_at = "2001-01-01T00:00:00+00:00"
            store.save(first)
            store.save(second)
            (Path(directory) / "sessions" / "damaged.json").write_text("not json", encoding="utf-8")
            self.assertEqual(store.latest().session_id, second.session_id)
            for path in (Path(directory) / "sessions").glob("*.json"):
                path.unlink()
            (Path(directory) / "sessions" / "damaged.json").write_text("not json", encoding="utf-8")
            self.assertIsNone(store.latest())

    def test_invalid_paths_and_session_ids_never_replace_the_manifest(self):
        with TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            session = store.create(AcquisitionPlan.timed())
            original = session.path.read_bytes()
            session.frames.append(FrameResult(0, path="../outside.npz"))
            with self.assertRaisesRegex(ValueError, "路径"):
                store.save(session)
            self.assertEqual(session.path.read_bytes(), original)
            session.frames.clear()
            session.session_id = "../invalid"
            with self.assertRaisesRegex(ValueError, "标识"):
                store.save(session)
            self.assertEqual(session.path.read_bytes(), original)

    def test_atomic_replace_failure_preserves_the_previous_manifest(self):
        with TemporaryDirectory() as directory:
            store = SessionStore(Path(directory))
            session = store.create(AcquisitionPlan.timed())
            original = session.path.read_bytes()
            session.status = "running"
            with patch("pathlib.Path.replace", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    store.save(session)
            self.assertEqual(session.path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
