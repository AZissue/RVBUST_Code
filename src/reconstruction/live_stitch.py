from dataclasses import dataclass

import numpy as np

from src.project.geometry import PointCloud, fit_vertices

from .circle_matching import MatchParameters, match_triangles
from .marker_scan import (
    FRAME_NAME,
    FrameRecord,
    capture_record,
    frame_markers,
    read_frame_points,
    register_frames,
    valid_points,
)
from .registered_cloud import publish_cloud, read_cloud_header


LIVE_PREVIEW_LIMIT = 180_000
LIVE_MATCH = MatchParameters(same_camera_side=True)


@dataclass(frozen=True)
class LiveScene:
    preview: PointCloud
    frame_count: int
    point_count: int
    matches: int
    rms_mm: float | None
    provisional: bool
    reference_replaced: bool


@dataclass(frozen=True)
class LiveUpdate:
    record: FrameRecord
    scene: LiveScene | None
    alignment_error: str = ""


def capture_and_append(store, image, points, *, depth=None, save_mesh=None):
    record = capture_record(store, image, points, depth=depth, save_mesh=save_mesh)
    try:
        return LiveUpdate(record, append_frame(store, record.path, points))
    except (ValueError, OSError) as error:
        return LiveUpdate(record, None, str(error))


def archive_camera_frame(store, frame, *, align_markers):
    image, points = frame.image, frame.points
    if (align_markers and frame.pixel_aligned and image is not None and points is not None
            and image.ndim in (2, 3) and points.shape == (*image.shape[:2], 3)
            and valid_points(points).any()):
        return capture_and_append(store, image, points, depth=frame.depth, save_mesh=frame.save_mesh)
    return store.save_capture(image=image, points=points, depth=frame.depth, save_mesh=frame.save_mesh)


def append_frame(store, path, points):
    destination = store.result_path
    previous = read_cloud_header(destination) if destination.is_file() else None
    markers = frame_markers(path)
    usable = can_anchor(markers)
    paths = []
    transforms = []
    bounds = None
    match = None
    replaced = False
    if previous is not None:
        paths = source_paths(store, previous.sources)
        if path in paths:
            raise ValueError("该帧已经加入拼接。")
        last_markers = frame_markers(paths[-1])
        if len(paths) == 1 and not can_anchor(last_markers):
            if not usable:
                raise ValueError("有效三维圆点不足或近似共线，暂时保留第一帧预览。")
            replaced = True
            previous = None
            paths = []
        else:
            if not usable:
                raise ValueError("本帧的有效三维圆点不足或近似共线。")
            transforms = list(previous.transforms)
            if not transforms:
                transforms, _, _ = register_frames(
                    [frame_markers(source) for source in paths], paths
                )
            bounds = previous.bounds
            if bounds is None:
                bounds = point_bounds(read_frame_points(paths[0]))
            transform, match = locate_new_frame(
                paths, transforms, markers, last_markers
            )

    points = np.asarray(points, dtype=np.float32)
    points = points[valid_points(points)]
    if not paths:
        transform = np.eye(4)
        bounds = point_bounds(points)
    else:
        points = points @ transform[:3, :3].T + transform[:3, 3]
    count = (previous.count if previous is not None else 0) + len(points)
    publish_cloud(
        destination,
        [*paths, path],
        [*transforms, transform],
        bounds,
        count,
        (points,),
        previous=previous,
    )
    preview = read_live_preview(destination, read_cloud_header(destination))
    return LiveScene(
        preview,
        len(paths) + 1,
        count,
        len(match["pairs"]) if match else 0,
        match["rms"] if match else None,
        not usable,
        replaced,
    )


def can_anchor(markers):
    return (
        len(markers) >= 3
        and np.linalg.matrix_rank(markers - markers.mean(axis=0), tol=0.05) >= 2
    )


def source_paths(store, names):
    if not names or any(not FRAME_NAME.fullmatch(name) for name in names):
        raise ValueError("现有拼接结果缺少可识别的原始帧记录。")
    records = {path.name: path for path in store.records()}
    try:
        return [records[name] for name in names]
    except KeyError as error:
        raise ValueError("找不到已拼接的原始帧。") from error


def locate_new_frame(paths, transforms, markers, last_markers):
    first_error = None
    for index in reversed(range(len(paths))):
        reference = (
            last_markers if index == len(paths) - 1 else frame_markers(paths[index])
        )
        try:
            match = match_triangles(reference, markers, LIVE_MATCH)
        except ValueError as error:
            first_error = first_error or str(error)
            continue
        return transforms[index] @ match["transform"], match
    raise ValueError(f"无法与已叠加的帧配准。{first_error}")


def point_bounds(points):
    return np.array([points.min(axis=0), points.max(axis=0)])


def read_live_preview(path, header):
    points = np.memmap(
        path, dtype="<f4", mode="r", offset=header.offset, shape=(header.count, 3)
    )
    try:
        if header.count > LIVE_PREVIEW_LIMIT:
            rows = np.linspace(0, header.count - 1, LIVE_PREVIEW_LIMIT, dtype=np.intp)
            preview = points[rows]
        else:
            preview = np.array(points)
    finally:
        del points
    return PointCloud(
        fit_vertices(preview, header.bounds).astype(np.float32, copy=False)
    )
