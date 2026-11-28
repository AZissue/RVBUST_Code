import os
from time import monotonic
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from src.acquisition.turntable import SimulatedTurntable


class SimulatedTurntableTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_for(self, predicate, timeout=1):
        deadline = monotonic() + timeout
        while not predicate() and monotonic() < deadline:
            QTest.qWait(5)
        self.assertTrue(predicate())

    def test_connection_and_asynchronous_normalized_move(self):
        turntable = SimulatedTurntable()
        connections = []
        moves = []
        turntable.connection_changed.connect(connections.append)
        turntable.move_finished.connect(lambda angle, error: moves.append((angle, error)))
        self.assertEqual(turntable.kind, "simulated")
        turntable.open()
        turntable.open()
        self.assertEqual(connections, [True])
        turntable.move_to(370)
        self.assertEqual(moves, [])
        self.wait_for(lambda: bool(moves))
        self.assertEqual(moves, [(10.0, "")])
        self.assertEqual(turntable.angle_deg, 10.0)
        turntable.close()
        self.assertEqual(connections, [True, False])

    def test_failure_keeps_the_last_angle_and_disconnected_move_reports_error(self):
        turntable = SimulatedTurntable(fail_angles=(90,))
        moves = []
        turntable.move_finished.connect(lambda angle, error: moves.append((angle, error)))
        turntable.move_to(30)
        self.assertTrue(moves[-1][1])
        turntable.open()
        turntable.move_to(45)
        self.wait_for(lambda: len(moves) == 2)
        turntable.move_to(90)
        self.wait_for(lambda: len(moves) == 3)
        self.assertIn("失败", moves[-1][1])
        self.assertEqual(turntable.angle_deg, 45)
        turntable.close()
        turntable.move_to(120)
        self.assertIn("未连接", moves[-1][1])
        self.assertEqual(turntable.angle_deg, 45)

    def test_duplicate_move_during_delay_is_not_queued(self):
        turntable = SimulatedTurntable(delay_s=0.03)
        moves = []
        turntable.move_finished.connect(lambda angle, error: moves.append((angle, error)))
        turntable.open()
        turntable.move_to(45)
        turntable.move_to(90)
        QTest.qWait(10)
        self.assertEqual(moves, [])
        self.wait_for(lambda: bool(moves))
        QTest.qWait(40)
        self.assertEqual(moves, [(45.0, "")])
        self.assertEqual(turntable.angle_deg, 45)


if __name__ == "__main__":
    unittest.main()
