from dataclasses import dataclass, replace
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import RLock
from uuid import uuid4

import cv2
import numpy as np

from src.project.geometry import read_geometry_file

from .circle_detection import CircleParameters, detect_circles
from .circle_matching import MatchParameters, match_triangles
from .registered_cloud import publish_cloud


FRAME_NAME = re.compile(r"frame-([0-9]{6,})-[0-9a-f]{8}\.npz")
CAPTURE_NAME = "capture.npz"
MESH_NAME = "mesh.stl"


def registration_path(path):
    return path.with_suffix(".registration.json")


@dataclass(frozen=True)
class FrameRecord:
    path: Path
    valid_markers: int
    total_markers: int
    warning: str


@dataclass(frozen=True)
class StitchResult:
    path: Path
    pair_counts: tuple[int, ...]
    rms_mm: float
    transforms: tuple[np.ndarray, ...]


class FrameStore:
    def __init__(self, directory: Path):
        self.directory = directory
        self.result_path = directory / "stitched.ply"
        self.registration_lock = RLock()
        self.preview_samples = {}

    def records(self):
        return [path for path in self.all_frames() if path.name != CAPTURE_NAME]

    @staticmethod
    def frame_name(path):
        return f"{path.parent.name}.npz" if path.name == CAPTURE_NAME else path.name

    def all_frames(self):
        paths = []
        for entry in self.directory.glob("frame-*"):
            if entry.resolve() != entry:
                continue
            if entry.is_dir() and FRAME_NAME.fullmatch(f"{entry.name}.npz"):
                for name in (f"{entry.name}.npz", CAPTURE_NAME):
                    path = entry / name
                    if path.is_file() and path.resolve() == path:
                        paths.append(path)
                        break
            elif entry.is_file() and FRAME_NAME.fullmatch(entry.name):
                paths.append(entry)
        return sorted(paths, key=lambda path: (
            int(FRAME_NAME.fullmatch(self.frame_name(path))[1]), self.frame_name(path)
        ))

    def save(self, image, points, pixels, markers, point_count, warning, *, depth=None,
             save_mesh=None, registration_expected=None, pixel_aligned=True, point_rgb=None,
             ellipse_2d=None):
        destination = self._write_frame(
            dict(image=image, points=points, pixels=pixels, markers=markers,
                 point_count=point_count, warning=warning, depth=depth,
                 registration_expected=registration_expected, pixel_aligned=pixel_aligned,
                 point_rgb=point_rgb, ellipse_2d=ellipse_2d),
            marker_frame=True, save_mesh=save_mesh,
        )
        return FrameRecord(
            destination,
            int(np.isfinite(markers).all(axis=1).sum()),
            len(markers),
            warning,
        )

    def save_capture(self, *, image=None, points=None, depth=None, save_mesh=None,
                     registration_expected=None, pixel_aligned=None):
        return self._write_frame(
            dict(image=image, points=points, depth=depth,
                 registration_expected=registration_expected, pixel_aligned=pixel_aligned),
            marker_frame=False, save_mesh=save_mesh,
        )

    def _write_frame(self, arrays, *, marker_frame, save_mesh):
        arrays = {name: value for name, value in arrays.items() if value is not None}
        if not (arrays.keys() - {"registration_expected", "pixel_aligned", "point_rgb"}) and save_mesh is None:
            raise ValueError("相机未返回有效的帧数据。")
        index = max((int(FRAME_NAME.fullmatch(self.frame_name(path))[1])
                     for path in self.all_frames()), default=0) + 1
        folder = self.directory / f"frame-{index:06}-{uuid4().hex[:8]}"
        filename = f"{folder.name}.npz" if marker_frame else CAPTURE_NAME
        self.directory.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.directory, prefix=".capturing-") as pending:
            temporary = Path(pending) / folder.name
            temporary.mkdir()
            if save_mesh is not None:
                mesh_path = temporary / MESH_NAME
                if not save_mesh(mesh_path) or not mesh_path.is_file():
                    raise OSError("无法保存本帧的 Mesh 面片。")
            np.savez(temporary / filename, **arrays)
            temporary.rename(folder)
        return folder / filename


def valid_points(points):
    return np.isfinite(points).all(axis=-1) & np.any(points != 0, axis=-1)


def valid_ellipse(values):
    """Return fitted image-space axes and angle, if available."""
    try:
        width, height, angle = map(float, values)
    except (TypeError, ValueError, OverflowError):
        return None
    if width > 0 and height > 0 and np.isfinite((width, height, angle)).all():
        return width, height, angle
    return None


def capture_record(store, image, points, *, depth=None, save_mesh=None,
                   registration_expected=None, point_rgb=None):
    image = np.asarray(image)
    points = np.asarray(points, dtype=np.float32)
    if image.ndim not in (2, 3) or points.shape != (*image.shape[:2], 3):
        raise ValueError("圆点识别需要尺寸一致的图像和有序点云。")
    count = int(valid_points(points).sum())
    if not count:
        raise ValueError("本帧没有有效点云。")
    detections, warning = find_frame_circles(image, points.reshape(-1, 3))
    pixels = np.asarray([dot["pixel"] for dot in detections], dtype=float).reshape(
        -1, 2
    )
    markers = np.asarray(
        [dot["xyz"] if dot["valid_3d"] else [np.nan] * 3 for dot in detections],
        dtype=float,
    ).reshape(-1, 3)
    ellipses = [valid_ellipse(dot.get("ellipse_2d")) for dot in detections]
    if any(ellipses):
        ellipses = np.asarray([ellipse or (np.nan, np.nan, np.nan) for ellipse in ellipses])
    else:
        ellipses = None
    return store.save(
        image, points, pixels, markers, count, warning, depth=depth, save_mesh=save_mesh,
        registration_expected=registration_expected, point_rgb=point_rgb, ellipse_2d=ellipses,
    )


def find_frame_circles(image, points):
    best = []
    best_count = 0
    warning = ""
    params = CircleParameters()
    for polarity in ("dark", "light"):
        try:
            dots = detect_circles(image, points, replace(params, polarity=polarity))
        except (ValueError, cv2.error) as error:
            warning = warning or str(error)
            continue
        count = sum(dot["valid_3d"] for dot in dots)
        if len(dots) and (not best or count > best_count):
            best, best_count = dots, count
        if count >= 3:
            break
    return best, warning if not best else ""


def load_offline_frame(image_path, cloud_path):
    import cv2
    import open3d as o3d

    image = cv2.imdecode(np.fromfile(image_path, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    if image is None:
        raise ValueError("无法读取原始图像。")
    if image.ndim == 3 and image.dtype == np.uint16:
        image = (image >> 8).astype(np.uint8)
    cloud = read_geometry_file(
        cloud_path,
        o3d.io.read_point_cloud,
        remove_nan_points=False,
        remove_infinite_points=False,
    )
    points = np.asarray(cloud.points)
    if len(points) != image.shape[0] * image.shape[1]:
        raise ValueError(
            "PLY 必须以毫米为单位，且按行保留与图像逐像素对应的点（含无效点）。"
        )
    rgb = np.rint(np.asarray(cloud.colors) * 255).astype(np.uint8) if cloud.has_colors() else None
    return image, points.reshape(*image.shape[:2], 3), rgb


def stitch_records(store, paths):
    if len(paths) < 2 or len(set(paths)) != len(paths):
        raise ValueError("请选择至少两帧不同的点云。")
    frames = []
    point_count = 0
    for path in paths:
        with np.load(path, allow_pickle=False) as frame:
            markers = frame["markers"]
            markers = markers[np.isfinite(markers).all(axis=1)]
            if len(markers) < 3:
                raise ValueError(f"{path.stem} 的有效三维圆点不足 3 个。")
            frames.append(markers)
            point_count += int(frame["point_count"])
    transforms, counts, squared_error = register_frames(frames, paths)
    write_cloud(store.result_path, paths, transforms, point_count)
    rms = float(np.sqrt(squared_error / sum(counts)))
    return StitchResult(store.result_path, tuple(counts), rms, tuple(transforms))


def register_frames(frames, paths):
    # Start with the first frame, then attach any frame with a reliable shared marker subset.
    transforms = {0: np.eye(4)}
    remaining = set(range(1, len(frames)))
    counts = []
    squared_error = 0.0
    cache = {}
    params = MatchParameters(same_camera_side=True)
    while remaining:
        candidates = []
        errors = []
        for moving in sorted(remaining):
            for reference in transforms:
                key = reference, moving
                if key not in cache:
                    try:
                        cache[key] = match_triangles(
                            frames[reference], frames[moving], params
                        )
                    except ValueError as error:
                        cache[key] = str(error)
                match = cache[key]
                if isinstance(match, str):
                    errors.append(
                        f"{paths[moving].stem} → {paths[reference].stem}：{match}"
                    )
                else:
                    candidates.append(
                        (
                            len(match["pairs"]),
                            -match["rms"],
                            reference,
                            moving,
                            match["transform"],
                        )
                    )
        if not candidates:
            raise ValueError(f"无法将剩余帧拼入参考坐标系。{errors[0]}")
        count, negative_rms, reference, moving, transform = max(
            candidates, key=lambda item: item[:2]
        )
        transforms[moving] = transforms[reference] @ transform
        remaining.remove(moving)
        counts.append(count)
        squared_error += count * negative_rms**2
    return [transforms[index] for index in range(len(frames))], counts, squared_error


def read_frame_points(path):
    with np.load(path, allow_pickle=False) as frame:
        points = frame["points"]
    points = points[valid_points(points)]
    if not len(points):
        raise ValueError(f"{path.stem} 没有可用点云。")
    return points


def frame_markers(path):
    with np.load(path, allow_pickle=False) as frame:
        markers = frame["markers"]
    return markers[np.isfinite(markers).all(axis=1)]


def write_cloud(destination, paths, transforms, count):
    reference = read_frame_points(paths[0])
    bounds = reference.min(axis=0), reference.max(axis=0)

    def aligned_blocks():
        yield reference
        for path, transform in zip(paths[1:], transforms[1:]):
            points = read_frame_points(path)
            yield points @ transform[:3, :3].T + transform[:3, 3]

    publish_cloud(destination, paths, transforms, bounds, count, aligned_blocks())
