from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile

import numpy as np

from src.project.geometry import PointCloud, fit_vertices

from .circle_matching import MatchParameters, has_marker_triangle, match_triangles
from .marker_scan import (
    MESH_NAME, FrameRecord, capture_record, frame_markers, read_frame_points,
    registration_path, valid_points,
)


LIVE_PREVIEW_LIMIT = 180_000
LIVE_MATCH = MatchParameters(same_camera_side=True)
ACCEPTED = ("anchor", "registered")


@dataclass(frozen=True)
class Registration:
    status: str
    valid_markers: int
    max_rms_mm: float
    reference: str | None = None
    camera_to_reference: np.ndarray | None = None
    camera_to_project: np.ndarray | None = None
    matches: int = 0
    rms_mm: float | None = None
    reason: str = ""


@dataclass(frozen=True)
class LiveScene:
    preview: PointCloud
    frame_count: int
    point_count: int
    matches: int
    rms_mm: float | None


@dataclass(frozen=True)
class LiveUpdate:
    record: FrameRecord
    scene: LiveScene | None
    alignment_error: str = ""
    registration: Registration | None = None


def save_registration(store, path, registration):
    data = asdict(registration)
    for key in ("camera_to_project", "camera_to_reference"):
        if data[key] is not None:
            data[key] = data[key].tolist()
    data.update(
        version=1, frame_id=store.frame_name(path), units="mm",
        asset=path.relative_to(store.directory).as_posix(),
        match_parameters=asdict(LIVE_MATCH),
    )
    mesh = path.with_name(MESH_NAME)
    if path.parent != store.directory and mesh.is_file():
        data["mesh"] = mesh.relative_to(store.directory).as_posix()
    destination = registration_path(path)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent,
            prefix=".registering-", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(data, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except (OSError, ValueError):
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def read_registration(store, path):
    sidecar = registration_path(path)
    if not sidecar.is_file():
        return None
    data = json.loads(sidecar.read_text(encoding="utf-8"))
    if (
        not isinstance(data, dict) or data.get("version") != 1
        or data.get("frame_id") != store.frame_name(path)
        or data.get("asset") != path.relative_to(store.directory).as_posix()
        or data.get("units") != "mm"
        or data.get("status") not in (*ACCEPTED, "rejected")
    ):
        raise ValueError("帧配准记录无效。")
    for key in ("camera_to_project", "camera_to_reference"):
        matrix = data.get(key)
        if matrix is not None:
            matrix = np.asarray(matrix, dtype=float)
            if matrix.shape != (4, 4) or not np.isfinite(matrix).all():
                raise ValueError("帧配准变换无效。")
            data[key] = matrix
    registration = Registration(**{key: data[key] for key in Registration.__dataclass_fields__})
    if registration.status in ACCEPTED and registration.camera_to_project is None:
        raise ValueError("帧配准记录缺少工程位姿。")
    return registration


def registration_expected(path):
    with np.load(path, allow_pickle=False) as frame:
        return "registration_expected" in frame.files


def committed_frames(store):
    accepted = {}
    for path in store.records():
        try:
            registration = read_registration(store, path)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if registration is None:
            continue
        if (registration.status == "anchor" and not accepted
                or registration.status == "registered" and registration.reference in accepted):
            accepted[store.frame_name(path)] = path, registration
    return list(accepted.values())


def capture_and_append(store, image, points, *, depth=None, save_mesh=None, max_rms_mm=2.0,
                       pixel_aligned=True, point_rgb=None):
    with store.registration_lock:
        reason = ""
        if not pixel_aligned or image is None or points is None:
            reason = "本帧缺少同次采集且逐像素对齐的图像和点云。"
        elif image.ndim not in (2, 3) or points.shape != (*image.shape[:2], 3):
            reason = "本帧图像和有序点云的栅格尺寸不一致。"
        elif not valid_points(points).any():
            reason = "本帧没有有效点云。"
        if reason:
            path = store.save_capture(
                image=image, points=points, depth=depth, save_mesh=save_mesh,
                registration_expected=True, pixel_aligned=False,
            )
            record = FrameRecord(path, 0, 0, "")
        else:
            record = capture_record(
                store, image, points, depth=depth, save_mesh=save_mesh,
                registration_expected=True, point_rgb=point_rgb,
            )
        return append_frame(store, record, points, reason=reason, max_rms_mm=max_rms_mm)


def archive_camera_frame(store, frame, *, align_markers, max_rms_mm=2.0):
    assets = dict(depth=frame.depth, save_mesh=frame.save_mesh)
    if align_markers:
        return capture_and_append(
            store, frame.image, frame.points, **assets,
            max_rms_mm=max_rms_mm, pixel_aligned=frame.pixel_aligned,
        )
    return store.save_capture(image=frame.image, points=frame.points, pixel_aligned=frame.pixel_aligned, **assets)


def append_frame(store, record, points, *, reason="", max_rms_mm=2.0):
    path = record.path
    previous = committed_frames(store)
    registration = Registration("rejected", record.valid_markers, max_rms_mm)
    scene = None
    try:
        if reason:
            raise ValueError(reason)
        markers = frame_markers(path)
        if not has_marker_triangle(markers, LIVE_MATCH):
            raise ValueError(record.warning or "有效三维圆点不足或分布近共线。")
        if previous:
            reference_path, reference, match = locate_new_frame(previous, markers, max_rms_mm)
            transform = match["transform"]
            registration = replace(
                registration, status="registered", reference=store.frame_name(reference_path),
                camera_to_reference=transform, camera_to_project=reference.camera_to_project @ transform,
                matches=len(match["pairs"]), rms_mm=match["rms"],
            )
        else:
            registration = replace(registration, status="anchor", camera_to_project=np.eye(4))
        scene = build_live_scene(store, [*previous, (path, registration)], current_points=points)
    except (OSError, ValueError, KeyError, BadZipFile, np.linalg.LinAlgError) as error:
        reason = str(error)
        if not previous:
            reason = f"无法建立参考帧。{reason}"
        registration = Registration(
            "rejected", record.valid_markers, max_rms_mm,
            matches=getattr(error, "matches", 0), rms_mm=getattr(error, "rms_mm", None),
            reason=reason,
        )
    try:
        save_registration(store, path, registration)
    except (OSError, ValueError) as error:
        reason = f"原始帧已保存，配准状态未提交：{error}"
        if registration.reason:
            reason = f"{registration.reason} {reason}"
        pending = replace(registration, status="pending", reason=reason)
        return LiveUpdate(record, None, reason, pending)
    return LiveUpdate(record, scene, registration.reason, registration)


class RmsExceeded(ValueError):
    def __init__(self, match, limit):
        self.matches = len(match["pairs"])
        self.rms_mm = match["rms"]
        super().__init__(f"配准 RMS {self.rms_mm:.3f} mm 超过 {limit:g} mm。")


def locate_new_frame(previous, markers, max_rms_mm):
    first_error = None
    rms_error = None
    for path, reference in reversed(previous):
        try:
            reference_markers = frame_markers(path)
            match = match_triangles(reference_markers, markers, LIVE_MATCH)
            ref_ids, moving_ids = match["pairs"].T
            if not (
                has_marker_triangle(reference_markers[ref_ids], LIVE_MATCH)
                and has_marker_triangle(markers[moving_ids], LIVE_MATCH)
            ):
                raise ValueError("共有圆点的分布近共线。")
            if match["rms"] > max_rms_mm:
                raise RmsExceeded(match, max_rms_mm)
        except RmsExceeded as error:
            rms_error = rms_error or error
        except (OSError, ValueError, KeyError, BadZipFile, np.linalg.LinAlgError) as error:
            first_error = first_error or str(error)
        else:
            return path, reference, match
    if rms_error is not None:
        raise rms_error
    raise ValueError(f"无法与已叠加的帧配准。{first_error}")


def build_live_scene(store, frames, *, current_points=None):
    # Change the quota only when the frame count crosses a power of two.
    quota = max(1, LIVE_PREVIEW_LIMIT // (1 << (len(frames) - 1).bit_length()))
    samples = {}
    for index, (path, registration) in enumerate(frames):
        cached = store.preview_samples.get(path)
        if cached is not None and cached[0] == quota:
            samples[path] = cached
            continue
        if current_points is not None and index == len(frames) - 1:
            points = np.asarray(current_points, dtype=np.float32)
            points = points[valid_points(points)]
        else:
            points = read_frame_points(path)
        count = len(points)
        bounds = (points.min(axis=0), points.max(axis=0)) if index == 0 else None
        if count > quota:
            points = points[np.linspace(0, count - 1, quota, dtype=np.intp)]
        transform = registration.camera_to_project
        aligned = (points @ transform[:3, :3].T + transform[:3, 3]).astype(np.float32)
        samples[path] = quota, aligned, count, bounds
    _, _, _, anchor_bounds = samples[frames[0][0]]
    positions = np.concatenate([sample[1] for sample in samples.values()])
    if len(positions) > LIVE_PREVIEW_LIMIT:
        positions = positions[np.linspace(0, len(positions) - 1, LIVE_PREVIEW_LIMIT, dtype=np.intp)]
    scene = LiveScene(
        PointCloud(fit_vertices(positions, anchor_bounds)),
        len(frames), sum(sample[2] for sample in samples.values()),
        frames[-1][1].matches, frames[-1][1].rms_mm,
    )
    store.preview_samples = samples
    return scene


def restore_live_scene(store):
    with store.registration_lock:
        frames = committed_frames(store)
        return build_live_scene(store, frames) if frames else None
