import math
import unittest

from src.acquisition.plans import AcquisitionPlan, QualityThresholds


class AcquisitionPlanTest(unittest.TestCase):
    def test_defaults_match_the_accepted_workflow(self):
        timed = AcquisitionPlan.timed()
        self.assertEqual(timed.mode, "timed")
        self.assertEqual(timed.frame_count, 12)
        self.assertEqual(timed.interval_s, 1.0)
        self.assertEqual(timed.angles(), ())
        self.assertEqual(timed.thresholds, QualityThresholds(1000, 3, 2.0))

        turntable = AcquisitionPlan.turntable()
        self.assertEqual(turntable.mode, "turntable")
        self.assertEqual(turntable.settle_s, 0.3)
        self.assertEqual(turntable.angles(), tuple(float(angle) for angle in range(0, 360, 30)))

    def test_angles_are_normalized_and_checked_for_duplicates(self):
        plan = AcquisitionPlan.turntable(
            frame_count=3, start_angle_deg=350, angle_step_deg=20,
        )
        self.assertEqual(plan.angles(), (350.0, 10.0, 30.0))
        self.assertEqual(AcquisitionPlan.turntable(frame_count=1, start_angle_deg=360).angles(), (0.0,))
        with self.assertRaisesRegex(ValueError, "重复"):
            AcquisitionPlan.turntable(frame_count=2, angle_step_deg=360)

    def test_frame_count_and_timed_interval_boundaries(self):
        self.assertEqual(AcquisitionPlan.timed(frame_count=1, interval_s=0).frame_count, 1)
        self.assertEqual(AcquisitionPlan.timed(frame_count=200, interval_s=3600).frame_count, 200)
        for count in (0, -1, 201, True, 1.5):
            with self.subTest(count=count), self.assertRaises(ValueError):
                AcquisitionPlan.timed(frame_count=count)
        for interval in (-0.01, 3600.01, math.nan, math.inf):
            with self.subTest(interval=interval), self.assertRaises(ValueError):
                AcquisitionPlan.timed(interval_s=interval)

    def test_turntable_step_and_settle_boundaries(self):
        AcquisitionPlan.turntable(angle_step_deg=0.001, settle_s=0)
        AcquisitionPlan.turntable(frame_count=1, angle_step_deg=360, settle_s=60)
        for step in (0, -1, 360.001, math.nan, math.inf):
            with self.subTest(step=step), self.assertRaises(ValueError):
                AcquisitionPlan.turntable(angle_step_deg=step)
        for settle in (-0.01, 60.01, math.nan, math.inf):
            with self.subTest(settle=settle), self.assertRaises(ValueError):
                AcquisitionPlan.turntable(settle_s=settle)

    def test_threshold_ranges_are_validated(self):
        QualityThresholds(1, 0, 0.001).validate()
        QualityThresholds(1000, 24, 100).validate()
        invalid = (
            QualityThresholds(min_valid_points=0),
            QualityThresholds(min_valid_points=1.5),
            QualityThresholds(min_markers=-1),
            QualityThresholds(min_markers=25),
            QualityThresholds(max_rms_mm=0),
            QualityThresholds(max_rms_mm=101),
            QualityThresholds(max_rms_mm=math.nan),
        )
        for thresholds in invalid:
            with self.subTest(thresholds=thresholds), self.assertRaises(ValueError):
                thresholds.validate()


if __name__ == "__main__":
    unittest.main()
