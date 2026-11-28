from dataclasses import dataclass
from pathlib import Path

import numpy as np

from src.reconstruction.live_stitch import LiveUpdate
from src.reconstruction.marker_scan import valid_points

from .sessions import FrameResult


@dataclass(frozen=True)
class QualitySummary:
    status: str
    planned: int
    succeeded: int
    failed: int
    completion_percent: float
    insufficient_points: int
    insufficient_markers: int
    max_rms_mm: float | None
    max_rms_frame: int | None
    covered_angles: int | None
    angle_coverage_percent: float | None
    passed: bool


def relative_frame_path(path):
    path = Path(path)
    if path.parent.name.startswith("frame-"):
        return f"{path.parent.name}/{path.name}"
    return path.name


def frame_result_from_update(update, index, angle_deg=None):
    path = update if isinstance(update, Path) else update.record.path
    valid_count = None
    with np.load(path, allow_pickle=False) as frame:
        if "point_count" in frame:
            valid_count = int(frame["point_count"])
        elif "points" in frame:
            valid_count = int(valid_points(frame["points"]).sum())
    result = FrameResult(
        index=index,
        angle_deg=angle_deg,
        path=relative_frame_path(path),
        valid_points=valid_count,
    )
    if not isinstance(update, LiveUpdate):
        return result
    record = update.record
    provisional = update.scene is not None and update.scene.provisional
    warning = "；".join(value for value in (
        record.warning, update.alignment_error,
        "首帧尚未建立有效参考坐标系。" if provisional else "",
    ) if value)
    return FrameResult(
        index=index,
        angle_deg=angle_deg,
        path=result.path,
        valid_points=valid_count,
        valid_markers=record.valid_markers,
        total_markers=record.total_markers,
        rms_mm=update.scene.rms_mm if update.scene is not None else None,
        warning=warning,
    )


def failed_frame_result(index, angle_deg, error):
    return FrameResult(index=index, angle_deg=angle_deg, error=str(error))


def evaluate_session(session):
    plan = session.plan
    thresholds = plan.thresholds
    successful = [frame for frame in session.frames if frame.path is not None and not frame.error]
    failed = sum(bool(frame.error) for frame in session.frames)
    insufficient_points = sum(
        frame.valid_points is None or frame.valid_points < thresholds.min_valid_points
        for frame in successful
    )
    insufficient_markers = 0
    max_rms_mm = max_rms_frame = None
    if session.marker_mode:
        insufficient_markers = sum(
            frame.valid_markers is None or frame.valid_markers < thresholds.min_markers
            for frame in successful
        )
        rms_frames = [frame for frame in successful if frame.rms_mm is not None]
        if rms_frames:
            worst = max(rms_frames, key=lambda frame: frame.rms_mm)
            max_rms_mm, max_rms_frame = worst.rms_mm, worst.index + 1
    if plan.mode == "turntable":
        planned_angles = set(plan.angles())
        covered = {
            frame.angle_deg for frame in successful
            if frame.angle_deg in planned_angles
        }
        covered_angles = len(covered)
        angle_coverage = covered_angles / plan.frame_count * 100
    else:
        covered_angles = angle_coverage = None
    rms_exceeded = session.marker_mode and any(
        frame.rms_mm is not None and frame.rms_mm > thresholds.max_rms_mm
        for frame in successful
    )
    has_warnings = any(frame.warning or frame.error for frame in session.frames)
    passed = (
        session.status == "completed"
        and len(successful) == plan.frame_count
        and failed == 0
        and insufficient_points == 0
        and insufficient_markers == 0
        and not rms_exceeded
        and not has_warnings
        and (angle_coverage is None or angle_coverage == 100)
    )
    return QualitySummary(
        "passed" if passed else "warning",
        plan.frame_count,
        len(successful),
        failed,
        len(successful) / plan.frame_count * 100,
        insufficient_points,
        insufficient_markers,
        max_rms_mm,
        max_rms_frame,
        covered_angles,
        angle_coverage,
        passed,
    )
