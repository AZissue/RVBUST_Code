import math

from PySide6.QtCore import QObject, QTimer, Signal


class Turntable(QObject):
    connection_changed = Signal(bool)
    move_finished = Signal(float, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.is_connected = False
        self.angle_deg = 0.0
        self.kind = "unknown"

    def open(self):
        raise NotImplementedError

    def close(self):
        raise NotImplementedError

    def move_to(self, angle_deg):
        raise NotImplementedError

    def cancel_move(self):
        raise NotImplementedError


class SimulatedTurntable(Turntable):
    def __init__(self, delay_s=0.0, fail_angles=(), parent=None):
        super().__init__(parent)
        if not math.isfinite(delay_s) or delay_s < 0:
            raise ValueError("模拟转台延迟无效。")
        self.delay_s = delay_s
        self.fail_angles = {float(angle) % 360.0 for angle in fail_angles}
        self.kind = "simulated"
        self._moving = False
        self._pending_angle = 0.0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._finish_move)

    def open(self):
        if self.is_connected:
            return
        self.is_connected = True
        self.connection_changed.emit(True)

    def close(self):
        self.cancel_move()
        if self.is_connected:
            self.is_connected = False
            self.connection_changed.emit(False)

    def cancel_move(self):
        self._timer.stop()
        self._moving = False

    def move_to(self, angle_deg):
        if not self.is_connected:
            self.move_finished.emit(float(angle_deg), "模拟转台未连接。")
            return
        if self._moving:
            return
        angle = float(angle_deg)
        if not math.isfinite(angle):
            self.move_finished.emit(0.0, "转台角度无效。")
            return
        angle = round(angle % 360.0, 9)
        self._pending_angle = angle
        self._moving = True
        self._timer.start(round(self.delay_s * 1000))

    def _finish_move(self):
        self._moving = False
        angle = self._pending_angle
        if angle in self.fail_angles:
            self.move_finished.emit(angle, f"模拟转台移动到 {angle:g}° 失败。")
            return
        self.angle_deg = angle
        self.move_finished.emit(angle, "")
