from functools import partial

from PySide6.QtCore import QObject, QTimer, Signal

from src.reconstruction.live_stitch import archive_camera_frame

from .plans import AcquisitionPlan, QualityThresholds
from .quality import failed_frame_result, frame_result_from_update


class AcquisitionController(QObject):
    state_changed = Signal(str)
    progress_changed = Signal(int, int, object)
    frame_finished = Signal(object, object)
    session_changed = Signal(object)

    def __init__(
        self, camera_connection, frame_store, align_markers, session_store,
        turntable=None, parent=None,
    ):
        super().__init__(parent)
        self.camera_connection = camera_connection
        self.frame_store = frame_store
        self.align_markers = align_markers
        self.session_store = session_store
        self.turntable = turntable
        self.state = "idle"
        self.session = None
        self.error = ""
        self.manual_single = False
        self._plan = None
        self._next_index = 0
        self._phase = "idle"
        self._generation = 0
        self._pause_requested = False
        self._stop_requested = False
        self._resume_wait = False
        self._resume_settle = False
        self._expected_angle = None
        self._drain_error = ""
        self._consecutive_failures = 0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._timer_fired)
        self.camera_connection.capture_finished.connect(self._capture_finished)
        if self.turntable is not None:
            self.turntable.move_finished.connect(self._move_finished)

    def capture_single(self, thresholds=QualityThresholds()):
        plan = AcquisitionPlan.timed(frame_count=1, interval_s=0, thresholds=thresholds)
        return self.start(plan, manual_single=True)

    def start(self, plan, *, manual_single=False):
        if self.state in ("running", "paused", "stopping") or self.camera_connection.operation is not None:
            self.error = "已有采集或相机操作正在进行。"
            return False
        if self.camera_connection.connected is None:
            return self._reject("相机未连接，请先连接相机。")
        if self.frame_store is None or self.session_store is None:
            return self._reject("请先创建工程，再开始采集。")
        if plan.mode == "turntable" and (
            self.turntable is None or not self.turntable.is_connected
        ):
            return self._reject("模拟转台未连接，请先连接转台。")
        try:
            plan.validate()
            kind = self.turntable.kind if plan.mode == "turntable" and self.turntable is not None else "none"
            session = self.session_store.create(
                plan, turntable_kind=kind, marker_mode=self.align_markers,
            )
        except (OSError, ValueError) as error:
            return self._reject(str(error))
        self._generation += 1
        self._timer.stop()
        self._plan = plan
        self.manual_single = manual_single
        self.session = session
        self._next_index = 0
        self._pause_requested = self._stop_requested = self._resume_wait = False
        self._resume_settle = False
        self._expected_angle = None
        self._drain_error = ""
        self._consecutive_failures = 0
        self.error = ""
        self._phase = "starting"
        if not self._change_state("running"):
            return False
        self._advance(self._generation)
        return True

    def pause(self):
        if self.state != "running":
            return
        self._pause_requested = True
        self._resume_wait = self._phase == "waiting" or (
            self._phase == "capturing" and self._plan.mode == "timed"
        )
        if self._phase == "waiting":
            self._timer.stop()
            self._pause_requested = False
            self._enter_paused(resume_wait=True)
        elif self._phase == "settling":
            self._timer.stop()
            self._pause_requested = False
            self._resume_settle = True
            self._enter_paused(resume_wait=False)

    def resume(self):
        if self.state != "paused":
            return
        self._pause_requested = self._stop_requested = False
        if not self._change_state("running"):
            return
        if self._resume_settle:
            self._resume_settle = False
            self._schedule_settle()
        elif self._resume_wait:
            self._schedule_wait()
        else:
            self._advance(self._generation)

    def stop(self):
        if self.state not in ("running", "paused"):
            return
        self._stop_requested = True
        self._pause_requested = False
        if self._phase == "capturing":
            self._change_state("stopping")
        else:
            if self._phase == "moving" and self.turntable is not None:
                self.turntable.cancel_move()
            self._finish("stopped")

    def _reject(self, message):
        self.error = message
        self._phase = "failed"
        self.state = "failed"
        self.state_changed.emit(self.state)
        return False

    def _change_state(self, state, *, persist=True):
        self.state = state
        if self.session is not None:
            self.session.status = state
        self.state_changed.emit(state)
        if persist:
            return self._persist()
        return True

    def _persist(self):
        if self.session is None:
            return True
        try:
            self.session_store.save(self.session)
        except (OSError, ValueError) as error:
            self._fail(str(error), persist=False)
            return False
        self.session_changed.emit(self.session)
        return True

    def _fail(self, message, *, persist=True):
        self.error = str(message)
        if self._phase == "capturing":
            self._drain_error = self.error
            self._stop_requested = True
            self.state = "stopping"
            if self.session is not None:
                self.session.status = "stopping"
                self.session_changed.emit(self.session)
            self.state_changed.emit(self.state)
            return
        self._timer.stop()
        self._phase = "failed"
        self.state = "failed"
        if self.session is not None:
            self.session.status = "failed"
            if persist:
                try:
                    self.session_store.save(self.session)
                except (OSError, ValueError) as error:
                    self.error = f"{self.error}；{error}"
            self.session_changed.emit(self.session)
        self.state_changed.emit(self.state)

    def _timer_fired(self):
        if self._phase == "settling":
            self._capture_current()
        else:
            self._advance(self._generation)

    def _schedule_wait(self):
        self._phase = "waiting"
        self._timer.start(round(self._plan.interval_s * 1000))

    def _schedule_settle(self):
        self._phase = "settling"
        self._timer.start(round(self._plan.settle_s * 1000))

    def _advance(self, generation):
        if generation != self._generation or self.state != "running":
            return
        if self._stop_requested:
            self._finish("stopped")
            return
        if self._pause_requested:
            self._pause_requested = False
            self._enter_paused(resume_wait=self._plan.mode == "timed")
            return
        if self._next_index >= self._plan.frame_count:
            self._finish("completed")
            return
        angle = self._current_angle()
        self.progress_changed.emit(self._next_index, self._plan.frame_count, angle)
        if self._plan.mode == "turntable":
            self._move_current(angle)
        else:
            self._capture_current()

    def _move_current(self, angle):
        self._phase = "moving"
        self._expected_angle = angle
        self.turntable.move_to(angle)

    def _move_finished(self, angle, error):
        if self._phase != "moving" or angle != self._expected_angle:
            return
        self._expected_angle = None
        if error:
            self._record_move_failure(error)
        elif self._stop_requested:
            self._finish("stopped")
        elif self._pause_requested:
            self._pause_requested = False
            self._resume_settle = True
            self._enter_paused(resume_wait=False)
        else:
            self._schedule_settle()

    def _current_angle(self):
        if self._plan.mode != "turntable":
            return None
        return self._plan.angles()[self._next_index]

    def _capture_current(self):
        self._phase = "capturing"
        accepted = self.camera_connection.capture(partial(
            archive_camera_frame, self.frame_store, align_markers=self.align_markers,
            max_rms_mm=self._plan.thresholds.max_rms_mm,
        ))
        if accepted is False:
            self._capture_finished(None, "相机正忙，当前采集请求未被接受。")

    def _record_move_failure(self, error):
        self._phase = "processing"
        index = self._next_index
        angle = self._current_angle()
        self.frame_finished.emit(None, error)
        self.session.frames.append(failed_frame_result(index, angle, error))
        self._next_index += 1
        self._consecutive_failures += 1
        if self._persist():
            self._continue_after_frame(angle)

    def _capture_finished(self, result, error):
        if self._phase != "capturing" or self.session is None:
            return
        self._phase = "processing"
        index = self._next_index
        angle = self._current_angle()
        self.frame_finished.emit(result, error)
        if error is None:
            try:
                frame = frame_result_from_update(result, index, angle)
            except (OSError, ValueError, KeyError) as metric_error:
                error = str(metric_error)
                frame = failed_frame_result(index, angle, error)
        else:
            frame = failed_frame_result(index, angle, error)
        self.session.frames.append(frame)
        self._next_index += 1
        self._consecutive_failures = 0 if error is None else self._consecutive_failures + 1
        if self._persist():
            self._continue_after_frame(angle)

    def _continue_after_frame(self, angle):
        self.progress_changed.emit(self._next_index, self._plan.frame_count, angle)
        if self._drain_error:
            self._fail(self._drain_error)
        elif self._stop_requested:
            self._finish("stopped")
        elif self._pause_requested:
            self._pause_requested = False
            self._enter_paused(resume_wait=self._plan.mode == "timed")
        elif self._consecutive_failures >= 3:
            self._fail("连续三帧采集失败，任务已停止。")
        elif self._next_index >= self._plan.frame_count:
            self._finish("completed")
        elif self._plan.mode == "timed":
            self._schedule_wait()
        else:
            self._advance(self._generation)

    def _enter_paused(self, *, resume_wait):
        self._phase = "paused"
        self._resume_wait = resume_wait
        self._change_state("paused")

    def _finish(self, status):
        self._timer.stop()
        self._phase = status
        self._stop_requested = self._pause_requested = False
        self._change_state(status)
        if self._plan is not None:
            self.progress_changed.emit(self._next_index, self._plan.frame_count, None)
