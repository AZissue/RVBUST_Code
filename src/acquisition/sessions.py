from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .plans import AcquisitionPlan, QualityThresholds


SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
STATES = {"idle", "running", "paused", "stopping", "completed", "stopped", "failed"}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class FrameResult:
    index: int
    angle_deg: float | None = None
    path: str | None = None
    valid_points: int | None = None
    valid_markers: int | None = None
    total_markers: int | None = None
    rms_mm: float | None = None
    warning: str = ""
    error: str = ""


@dataclass
class AcquisitionSession:
    session_id: str
    plan: AcquisitionPlan
    turntable_kind: str
    marker_mode: bool
    status: str
    frames: list[FrameResult]
    created_at: str
    updated_at: str
    path: Path = field(compare=False)


class SessionStore:
    def __init__(self, acquisition_directory):
        self.directory = Path(acquisition_directory).resolve()
        self.session_directory = self.directory / "sessions"

    def create(self, plan, turntable_kind="none", marker_mode=False):
        plan.validate()
        self.session_directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        session_id = f"{stamp}-{uuid4().hex[:8]}-{plan.mode}"
        now = utc_now()
        session = AcquisitionSession(
            session_id, plan, turntable_kind, marker_mode, "idle", [], now, now,
            self.session_directory / f"{session_id}.json",
        )
        self.save(session)
        return session

    def save(self, session):
        self._validate(session)
        session.updated_at = utc_now()
        data = {
            "version": 1,
            "session_id": session.session_id,
            "plan": asdict(session.plan),
            "turntable_kind": session.turntable_kind,
            "marker_mode": session.marker_mode,
            "status": session.status,
            "frames": [asdict(frame) for frame in session.frames],
            "created_at": session.created_at,
            "updated_at": session.updated_at,
        }
        pending = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.session_directory,
                prefix=".session-", suffix=".tmp", delete=False,
            ) as file:
                pending = Path(file.name)
                json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
                file.write("\n")
            pending.replace(session.path)
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    def latest(self):
        sessions = []
        if not self.session_directory.is_dir():
            return None
        for path in self.session_directory.glob("*.json"):
            try:
                sessions.append(self._load(path))
            except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                continue
        if not sessions:
            return None
        return max(sessions, key=lambda session: (session.created_at, session.session_id))

    def _load(self, path):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError("采集会话版本无效。")
        plan_data = data["plan"]
        thresholds = QualityThresholds(**plan_data["thresholds"])
        plan_data = {**plan_data, "thresholds": thresholds}
        session = AcquisitionSession(
            data["session_id"], AcquisitionPlan(**plan_data), data["turntable_kind"],
            data["marker_mode"], data["status"],
            [FrameResult(**frame) for frame in data["frames"]],
            data["created_at"], data["updated_at"], path,
        )
        self._validate(session)
        return session

    def _validate(self, session):
        if not isinstance(session.session_id, str) or not SESSION_ID.fullmatch(session.session_id):
            raise ValueError("采集会话标识无效。")
        if session.path != self.session_directory / f"{session.session_id}.json":
            raise ValueError("采集会话路径无效。")
        if not isinstance(session.plan, AcquisitionPlan):
            raise ValueError("采集会话计划无效。")
        session.plan.validate()
        if not isinstance(session.turntable_kind, str) or not session.turntable_kind:
            raise ValueError("转台设备标识无效。")
        if type(session.marker_mode) is not bool or session.status not in STATES:
            raise ValueError("采集会话状态无效。")
        for timestamp in (session.created_at, session.updated_at):
            datetime.fromisoformat(timestamp)
        for frame in session.frames:
            self._validate_frame(frame)

    def _validate_frame(self, frame):
        if type(frame.index) is not int or frame.index < 0:
            raise ValueError("帧序号无效。")
        if frame.angle_deg is not None and (
            not isinstance(frame.angle_deg, (int, float))
            or not math.isfinite(frame.angle_deg)
            or not 0 <= frame.angle_deg < 360
        ):
            raise ValueError("帧角度无效。")
        if frame.path is not None:
            if not isinstance(frame.path, str) or not frame.path:
                raise ValueError("帧路径无效。")
            relative = Path(frame.path)
            candidate = (self.directory / relative).resolve()
            if relative.is_absolute() or not candidate.is_relative_to(self.directory):
                raise ValueError("帧路径必须位于工程采集目录内。")
        for value in (frame.valid_points, frame.valid_markers, frame.total_markers):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("帧点计数无效。")
        if frame.rms_mm is not None and (
            not isinstance(frame.rms_mm, (int, float))
            or not math.isfinite(frame.rms_mm)
            or frame.rms_mm < 0
        ):
            raise ValueError("帧配准 RMS 无效。")
        if not isinstance(frame.warning, str) or not isinstance(frame.error, str):
            raise ValueError("帧警告或错误无效。")
