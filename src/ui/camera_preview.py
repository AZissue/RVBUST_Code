from collections import deque
from math import ceil
from time import monotonic

from PySide6.QtCore import QObject, Qt, QThreadPool, QTimer, Signal, Slot

from src.reconstruction.circle_detection import detect_circle_candidates

from .background_task import BackgroundTask


class CameraPreview(QObject):
    changed = Signal()
    frame_changed = Signal(object, object)
    notification = Signal(str, str)

    def __init__(self, camera, acquisition, parent=None):
        super().__init__(parent)
        self.camera = camera
        self.acquisition = acquisition
        self.requested = False
        self.recognition = True
        self.status = ""
        self._session_id = 0
        self._frame_id = 0
        self._last_capture = 0.0
        self._generation = 0
        self._latest = None
        self._pending = None
        self._transition = None
        self._detection = None
        self._displayed = None
        self._started_at = 0.0
        self._captured_count = self._detected_count = self._dropped_count = 0
        self._display_ages = deque(maxlen=4096)
        self._displayed_count = 0
        # Detection can outlive a closed workbench. Only the queued receiver
        # touches the controller, and Qt disconnects it when destroyed.
        self._pool = QThreadPool.globalInstance()
        self._timer = QTimer(self, singleShot=True)
        self._timer.timeout.connect(self._capture)
        self._watchdog = QTimer(self, singleShot=True, interval=1500)
        self._watchdog.timeout.connect(self._waiting)
        camera.preview_finished.connect(self._captured)
        camera.release_requested.connect(self.stop)
        camera.changed.connect(self._schedule)
        acquisition.state_changed.connect(self._schedule)

    @property
    def acquisition_idle(self):
        return self.acquisition.state not in ("running", "paused", "stopping")

    @property
    def transitioning(self):
        return self._transition is not None

    def start(self):
        if (
            self.requested or self.camera.connected is None or self.camera.operation is not None
            or not self.acquisition_idle
        ):
            return
        self._session_id += 1
        self._started_at = monotonic()
        self._captured_count = self._detected_count = self._dropped_count = self._displayed_count = 0
        self._display_ages.clear()
        self.requested = True
        self._set_status("正在启动 2D 预览…")
        self._schedule()

    def stop(self):
        active = self.requested or self.transitioning
        if self.requested and self._captured_count:
            elapsed = max(monotonic() - self._started_at, 0.001)
            ages = sorted(self._display_ages)
            p95 = f"{ages[ceil(len(ages) * 0.95) - 1]:.0f} ms" if ages else "—"
            self.notification.emit(
                f"2D 预览统计 · {elapsed:.1f} s · 取图 {self._captured_count / elapsed:.1f} fps · "
                f"送显 {self._displayed_count / elapsed:.1f} fps · 识别 {self._detected_count / elapsed:.1f} fps · "
                f"送显帧龄 P95 {p95} · 待识别帧被替换 {self._dropped_count} 次",
                "info",
            )
        self.requested = False
        self._transition = None
        self._timer.stop()
        if active:
            self._clear()
            self._set_status("正在等待 2D 取图结束…" if self.camera.operation == "preview" else "")

    def set_recognition(self, enabled):
        self.recognition = enabled
        self._generation += 1
        self._pending = None
        if self.requested and self._latest is not None and not enabled:
            _, frame = self._latest
            self.frame_changed.emit(frame.image, ())
            self._set_status("2D 预览 · 自动识别已关闭")

    def run_acquisition(self, start):
        if self.transitioning or not self.acquisition_idle or self.camera.releasing:
            return
        if self.camera.operation not in (None, "preview"):
            return
        if self.requested:
            self._clear()
        if self.camera.operation == "preview":
            self._transition = start
            self._set_status("等待 2D 取图结束后采集…")
        else:
            self._start_acquisition(start)

    def _start_acquisition(self, start):
        if self.requested:
            self._set_status("2D 预览已暂停 · 正在采集 3D")
        if not start():
            self.notification.emit(self.acquisition.error or "无法开始 3D 采集", "error")
        self.changed.emit()
        self._schedule()

    def _clear(self):
        self._session_id += 1
        self._generation += 1
        self._latest = self._pending = self._displayed = None
        self.frame_changed.emit(None, ())

    def _set_status(self, status):
        if self.status != status:
            self.status = status
            self.changed.emit()

    def _schedule(self, *_):
        if not self.requested:
            if self.status.startswith("正在等待") and self.camera.operation != "preview":
                self._set_status("")
            elif self.status.startswith("2D 预览故障") and self.camera.connected and not self.camera.releasing:
                self._set_status("")
            return
        if (
            not self.transitioning and self.acquisition_idle and self.camera.operation is None
            and self.camera.connected is not None and not self._timer.isActive()
        ):
            delay = max(0, round(1000 * (self._last_capture + 0.2 - monotonic())))
            self._timer.start(delay)

    def _capture(self):
        if not self.requested or self.transitioning or not self.acquisition_idle:
            return
        self._frame_id += 1
        if self.camera.capture_preview((self._session_id, self._frame_id)):
            self._last_capture = monotonic()
            self._watchdog.start()

    def _waiting(self):
        if self.camera.operation == "preview":
            self._set_status("正在等待 SDK 返回 2D 图像…")

    @Slot(object, object, object)
    def _captured(self, key, frame, error):
        self._watchdog.stop()
        current = self.requested and key[0] == self._session_id
        if error is not None and (current or self.transitioning):
            self.camera.disconnect_camera()
            self._set_status("2D 预览故障 · 请重新连接相机")
            self.notification.emit(error, "error")
            return
        if self.transitioning:
            start, self._transition = self._transition, None
            self._start_acquisition(start)
            return
        if not current:
            return
        if frame.image is None:
            self._generation += 1
            self._latest = self._pending = self._displayed = None
            self.frame_changed.emit(None, ())
            self._set_status("2D 预览 · 相机返回空图像")
            return
        self._latest = key, frame
        self._captured_count += 1
        if not self.recognition or self._displayed is None:
            self._publish(key, frame, ())
            if not self.requested:
                return
            self._set_status("2D 预览 · 正在识别…" if self.recognition else "2D 预览 · 自动识别已关闭")
        if self.recognition:
            if self._pending is not None:
                self._dropped_count += 1
            self._pending = key, frame, self._generation
            self._detect()

    def _publish(self, key, frame, dots):
        if key != self._displayed:
            self._displayed_count += 1
        self._displayed = key
        self.frame_changed.emit(frame.image, dots)
        self._display_ages.append((monotonic() - frame.captured_at) * 1000)

    def _detect(self):
        if self._detection is None and self._pending is not None:
            self._detection, self._pending = self._pending, None
            _, frame, _ = self._detection
            task = BackgroundTask(lambda: detect_circle_candidates(frame.image))
            task.signals.finished.connect(self._detected, Qt.ConnectionType.QueuedConnection)
            self._pool.start(task)

    @Slot(object, object)
    def _detected(self, dots, error):
        (session_id, frame_id), frame, generation = self._detection
        self._detection = None
        if self.recognition and session_id == self._session_id and generation == self._generation:
            self._detected_count += 1
            self._publish((session_id, frame_id), frame, dots or ())
            if not self.requested:
                return
            if error:
                status = error
                if self.status != f"2D 预览 · {status}":
                    self.notification.emit(error, "warning")
            else:
                status = f"标记 {len(dots)} 个" if dots else "未检测到标记"
            self._set_status(f"2D 预览 · {status}")
        self._detect()
