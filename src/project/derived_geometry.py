"""Metric geometry I/O and atomic publication of derived project assets."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

import numpy as np

from src.pointcloud.spatial_preview import SpatialPointIndex, sample_source_indices
from src.project.geometry import (
    Asset, INTERACTION_TRIANGLES, Mesh, PointCloud, SPATIAL_PREVIEW_MIN_POINTS, fit_vertices, mesh_for_interaction,
    prepare_point_cloud, read_geometry_file, read_model_mesh,
)
from src.project.library import PROJECT_MANIFEST
from src.reconstruction.marker_scan import (
    CAPTURE_NAME, FRAME_NAME, frame_markers, read_frame_points, register_frames, valid_points,
)


UNITS = {"mm": "毫米", "m": "米", "in": "英寸"}


@dataclass(frozen=True)
class DerivedAsset:
    id: str
    asset: Asset
    metadata: dict


class DerivedGeometryStore:
    _commit_lock = Lock()

    def __init__(self, project):
        self.package = project.path.parent
        self.directory = self.package / "data" / "derived"

    @classmethod
    def for_project(cls, project):
        if project is None or project.path.name != PROJECT_MANIFEST or project.acquisition_directory is None:
            return None
        store = cls(project)
        return store if store.directory.resolve() == store.directory else None

    def source_id(self, asset):
        source = asset.path.resolve()
        if not source.is_relative_to(self.package):
            raise ValueError("请选择项目内保存的几何资产。")
        return source.relative_to(self.package).as_posix()

    def _read_record(self, manifest):
        try:
            if manifest.resolve() != manifest:
                return None
            metadata = json.loads(manifest.read_text(encoding="utf-8"))
            if (metadata["version"] == 1 and metadata["id"] == manifest.parent.name
                    and metadata["unit"] in UNITS and metadata["kind"] in ("point_cloud", "model")
                    and isinstance(metadata["name"], str) and isinstance(metadata["count"], int)
                    and isinstance(metadata["quality"], dict) and isinstance(metadata["parameters"], dict)
                    and isinstance(metadata["operation"], str) and isinstance(metadata["source_id"], str)
                    and (self.package / metadata["source_id"]).resolve().is_relative_to(self.package)):
                return metadata
        except (KeyError, TypeError, ValueError, OSError, RuntimeError):
            pass
        return None

    def entries(self):
        entries = []
        for manifest in sorted(self.directory.glob("*/asset.json")):
            folder = manifest.parent
            if folder.name.startswith("."):
                continue
            metadata = self._read_record(manifest)
            if metadata is None:
                continue
            path = folder / "geometry.ply"
            try:
                if path.resolve() == path and path.is_file():
                    entries.append(DerivedAsset(folder.name, Asset(metadata["kind"], path, metadata["name"]), metadata))
            except (OSError, RuntimeError):
                continue
        return entries

    def source_path(self, entry):
        return (self.package / entry.metadata["source_id"]).resolve()

    def recovered_record(self, path):
        # Only a former active geometry path can identify a recovery record.
        if (path.name != "geometry.ply" or path.parent.parent != self.directory
                or path.parent.name.startswith(".")):
            return None
        return self._read_record(self.directory / ".trash" / path.parent.name / "asset.json")

    def voxel_parent_evidence(self, asset, unit):
        from src.reconstruction.mesh_support import file_identity

        entries = {entry.asset.path: entry for entry in self.entries()}
        child = entries.get(asset.path)
        if child is None or child.metadata["operation"] != "voxel":
            return None
        try:
            expected = self.source_path(child)
            parent = entries.get(expected)
            if parent is None or parent is child or parent.asset.kind != "point_cloud":
                raise ValueError("体素降采样的直接上游不可用")
            if (child.metadata.get("coordinate_system") != "source"
                    or parent.metadata.get("coordinate_system") != "source"
                    or child.metadata["unit"] != unit or parent.metadata["unit"] != unit
                    or child.metadata["quality"].get("input_count") != parent.metadata["count"]):
                raise ValueError("直接上游的单位、坐标系或点数与降采样记录不一致")
            return {"path": str(expected), "source_id": self.source_id(parent.asset),
                    "count": parent.metadata["count"], "identity": file_identity(expected.stat())}
        except (OSError, RuntimeError, ValueError) as error:
            return {"fallback": str(error) or "直接上游不可读取"}

    def trash(self, asset_id):
        """Move a single derived asset to the project's recovery directory."""
        with self._commit_lock:
            if self.directory.resolve() != self.directory:
                raise ValueError("派生资产目录指向其他位置。")
            entries = {entry.id: entry for entry in self.entries()}
            entry = entries.get(asset_id)
            if entry is None:
                raise ValueError("派生资产不存在或记录无效，请重新打开工程后重试。")
            source = entry.asset.path.parent
            recovery = self.directory / ".trash"
            if recovery.is_symlink() or recovery.resolve() != recovery:
                raise ValueError("项目回收目录指向其他位置。")
            destination = recovery / entry.id
            recovery.mkdir(exist_ok=True)
            if os.path.lexists(destination):
                raise ValueError("回收目录已存在同一资产记录，无法移动。")
            source.rename(destination)
            return destination

    def publish(self, source, geometry, kind, name, unit, operation, parameters, metrics, *, diagnostics=None):
        import open3d as o3d

        if unit not in UNITS:
            raise ValueError("请先确认实际坐标单位。")
        source_id = self.source_id(source)
        asset_id = uuid4().hex
        self.directory.mkdir(parents=True, exist_ok=True)
        destination = self.directory / asset_id
        count = len(geometry.points) if kind == "point_cloud" else len(geometry.triangles)
        if not count:
            raise ValueError("几何结果为空，无法保存。")
        metadata = {
            "version": 1, "id": asset_id, "source_id": source_id, "coordinate_system": "source",
            "kind": kind, "name": name, "unit": unit, "operation": operation, "parameters": parameters,
            "count": count, "quality": metrics, "open3d_version": o3d.__version__,
        }
        with TemporaryDirectory(prefix=".pending-", dir=self.directory) as directory:
            pending = Path(directory) / asset_id
            pending.mkdir()
            write_metric_geometry(pending / "geometry.ply", geometry, kind)
            if diagnostics is not None:
                np.save(pending / "vertex-density.npy", diagnostics, allow_pickle=False)
                metadata["density"] = "vertex-density.npy"
            (pending / "asset.json").write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8",
            )
            with self._commit_lock:
                source_path = self.package / source_id
                if source_path.is_relative_to(self.directory) and not any(
                    entry.asset.path == source_path for entry in self.entries()
                ):
                    raise ValueError("派生源资产已不在项目列表中，无法保存结果。")
                pending.rename(destination)
        return DerivedAsset(asset_id, Asset(kind, destination / "geometry.ply", name), metadata)


def point_cloud_header_count(path):
    """Return the declared PLY vertex count without loading point records."""
    return ply_element_counts(path, ("vertex",)).get("vertex")


def ply_element_counts(path, elements):
    """Read selected element counts from a bounded PLY header."""
    if path.suffix.lower() != ".ply":
        return {}
    try:
        with path.open("rb") as stream:
            if stream.readline(64).strip() != b"ply":
                return {}
            counts = {}
            for _ in range(128):
                line = stream.readline(1024)
                if not line.endswith(b"\n"):
                    return {}
                fields = line.split()
                if fields == [b"end_header"]:
                    return counts
                if len(fields) == 3 and fields[0] == b"element" and fields[1].decode("ascii") in elements:
                    element = fields[1].decode("ascii")
                    count = int(fields[2])
                    if count < 0 or element in counts:
                        return {}
                    counts[element] = count
    except (OSError, ValueError):
        pass
    return {}


def binary_point_ply_dtype(stream, source_count):
    """Read the bounded Open3D XYZ or XYZ/RGB binary point layout."""
    if stream.readline(128).strip() != b"ply" or stream.readline(128).strip() != b"format binary_little_endian 1.0":
        return None
    fields = []
    vertex_count = None
    for _ in range(128):
        tokens = stream.readline(1024).split()
        if tokens == [b"end_header"]:
            break
        if tokens[:1] == [b"comment"]:
            continue
        if len(tokens) == 3 and tokens[:2] == [b"element", b"vertex"] and vertex_count is None:
            vertex_count = int(tokens[2])
        elif len(tokens) == 3 and tokens[0] == b"property" and vertex_count is not None:
            dtype = {b"float": "<f4", b"double": "<f8", b"uchar": "u1"}.get(tokens[1])
            if dtype is None:
                return None
            fields.append((tokens[2].decode("ascii"), dtype))
        else:
            return None
    else:
        return None
    names = [name for name, _ in fields]
    if vertex_count != source_count or names not in (["x", "y", "z"], ["x", "y", "z", "red", "green", "blue"]):
        return None
    if any(dtype not in ("<f4", "<f8") for _, dtype in fields[:3]) or any(dtype != "u1" for _, dtype in fields[3:]):
        return None
    return np.dtype(fields)


def _mapped_ply_subset(path, rows, source_count):
    """Gather original rows directly for the binary XYZ/RGB layout written by Open3D."""
    import open3d as o3d

    with path.open("rb") as stream:
        fields = binary_point_ply_dtype(stream, source_count)
        if fields is None:
            return None
        records = np.memmap(stream, dtype=fields, mode="r", offset=stream.tell(), shape=(source_count,))[rows]
    cloud = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(np.column_stack([records[k] for k in fields.names[:3]])))
    if "red" in fields.names:
        cloud.colors = o3d.utility.Vector3dVector(np.column_stack([records[k] for k in fields.names[3:]]) / 255.)
    return cloud


def load_metric_subset(asset, rows, source_count):
    if not len(rows):
        raise ValueError("当前裁剪结果为空。")
    if asset.path.suffix.lower() == ".ply":
        cloud = _mapped_ply_subset(asset.path, rows, source_count)
        if cloud is not None:
            return cloud
    cloud = load_metric_geometry(asset)
    if len(cloud.points) != source_count:
        raise ValueError("源点数已变化，请重新打开点云并裁剪。")
    return cloud.select_by_index(rows)


def load_metric_geometry(asset):
    import open3d as o3d

    if asset.kind == "point_cloud":
        if asset.path.suffix.lower() == ".npz":
            with np.load(asset.path, allow_pickle=False) as frame:
                points = frame["points"]
                valid = valid_points(points)
                cloud = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(points[valid]))
                # A marker archive guarantees pixel alignment. Generic captures may not.
                if asset.path.name != CAPTURE_NAME and "image" in frame:
                    image = frame["image"]
                    if image.dtype == np.uint8 and image.shape == (*points.shape[:-1], 3):
                        cloud.colors = o3d.utility.Vector3dVector(image[valid, ::-1] / 255.0)
        else:
            cloud = read_geometry_file(
                asset.path, o3d.io.read_point_cloud, remove_nan_points=True, remove_infinite_points=True,
            )
        if not len(cloud.points):
            raise ValueError("源资产没有有效的三维点。")
        return cloud
    mesh = read_model_mesh(asset.path)
    if not len(mesh.triangles) or not np.isfinite(np.asarray(mesh.vertices)).all():
        raise ValueError("源资产没有有效的三角网格。")
    return mesh


def load_registered_overlap(cloud, path, frame_store, distance, *, source_rows=None, rms_limit=0,
                            for_ghost=False, cancel=None):
    """Verify that archived poses reproduce the selected merged cloud, then attach oriented normals."""
    import open3d as o3d
    from scipy.spatial import cKDTree

    from src.reconstruction.registered_cloud import read_cloud_header

    if for_ghost and path == frame_store.directory.parent / "geometry.ply":
        frames, verified = _mcc_ghost_poses(frame_store)
        source_count = point_cloud_header_count(path)
        if source_count is None:
            raise ValueError("无法核对 MCC 合并点云的行数。")
        rms = None
    else:
        header = read_cloud_header(path)
        source_count = header.count
        if len(header.sources) < 2 or len(header.sources) != len(header.transforms):
            raise ValueError("拼接结果缺少至少两帧可核验的位姿。可使用精确去重。")
        candidates = frame_store.records()
        frames = []
        for name in header.sources:
            matches = [entry for entry in candidates if entry.name == name]
            if len(matches) != 1:
                raise ValueError("无法唯一匹配拼接结果的源帧。")
            frames.append(matches[0])
        if len(set(frames)) != len(frames):
            raise ValueError("拼接结果包含重复的源帧记录。")
        verified, counts, squared_error = register_frames([frame_markers(frame) for frame in frames], frames)
        if not all(np.allclose(saved, pose, atol=1e-4, rtol=0) for saved, pose in zip(header.transforms, verified)):
            raise ValueError("重算标记配准与保存的位姿不一致，请重新检查帧配准。")
        rms = float(np.sqrt(squared_error / sum(counts)))
        if rms_limit and rms > rms_limit:
            raise ValueError(f"标记配准 RMS {rms:.4g} mm 超过所设上限 {rms_limit:g} mm。")
    points = np.asarray(cloud.points)
    if source_rows is None and len(points) != source_count:
        raise ValueError("拼接点数与已保存的来源记录不一致。")
    if source_rows is not None and (
        len(source_rows) != len(points) or not len(source_rows)
        or source_rows[0] < 0 or source_rows[-1] >= source_count
        or np.any(source_rows[1:] <= source_rows[:-1])
    ):
        raise ValueError("裁剪行号与拼接点数不一致，请重新打开点云。")
    labels = np.empty(len(points), dtype=np.int32)
    normals = np.empty_like(points)
    offset = 0
    for index, (frame, pose) in enumerate(zip(frames, verified)):
        if cancel is not None and cancel():
            raise ValueError("已取消点云去重影。")
        local = read_frame_points(frame)
        stop = offset + len(local)
        if source_rows is None:
            begin, end = offset, stop
        else:
            begin, end = np.searchsorted(source_rows, [offset, stop])
            local = local[source_rows[begin:end] - offset]
        offset = stop
        if not len(local):
            continue
        aligned = local @ pose[:3, :3].T + pose[:3, 3]
        if end > len(points) or not np.allclose(points[begin:end], aligned, atol=1e-4, rtol=1e-6):
            raise ValueError("拼接点与原帧、位姿不一致，已停止重叠清理。")
        part = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(local))
        radius = distance * 4
        part.estimate_normals(o3d.geometry.KDTreeSearchParamHybrid(radius=radius, max_nn=32))
        part.orient_normals_towards_camera_location(np.zeros(3))
        local_normals = np.asarray(part.normals) @ pose[:3, :3].T
        counts = cKDTree(local).query_ball_point(local, radius, return_length=True, workers=4)
        local_normals[counts < 6] = np.nan
        normals[begin:end] = local_normals
        labels[begin:end] = index
    if offset != source_count:
        raise ValueError("已核验的源帧未覆盖整个拼接点云。")
    sources = [
        {"path": frame_store.frame_name(frame), "pose": pose.tolist()} for frame, pose in zip(frames, verified)
    ]
    if for_ghost:
        return labels, sources, rms, normals
    cloud.normals = o3d.utility.Vector3dVector(normals)
    return labels, sources, rms


def _mcc_ghost_poses(frame_store):
    report = frame_store.directory.parent / "mcc-source" / "report.json"
    transforms = json.loads(report.read_text(encoding="utf-8-sig"))["transforms_to_reference"]
    frames, poses, ids = [], [], set()
    for frame in frame_store.records():
        frame_id = str(int(FRAME_NAME.fullmatch(frame_store.frame_name(frame))[1]))
        pose = np.asarray(transforms[frame_id], dtype=float)
        if (frame_id in ids or pose.shape != (4, 4) or not np.isfinite(pose).all()
                or not np.allclose(pose[3], [0, 0, 0, 1])
                or not np.allclose(pose[:3, :3] @ pose[:3, :3].T, np.eye(3), atol=1e-5)
                or not np.isclose(np.linalg.det(pose[:3, :3]), 1, atol=1e-5)):
            raise ValueError("MCC 来源帧或位姿无效。")
        frames.append(frame)
        poses.append(pose)
        ids.add(frame_id)
    if len(frames) < 2 or ids != set(transforms):
        raise ValueError("MCC 来源帧与位姿记录不完整。")
    return frames, poses


def write_metric_geometry(destination, geometry, kind):
    import open3d as o3d

    writer = o3d.io.write_point_cloud if kind == "point_cloud" else o3d.io.write_triangle_mesh
    if destination.suffix.lower() == ".stl":
        geometry.compute_vertex_normals()
    with TemporaryDirectory(prefix="metrix-output-") as directory:
        staged = Path(directory) / f"geometry{destination.suffix.lower()}"
        if not writer(str(staged), geometry) or not staged.is_file():
            raise OSError("Open3D 未能保存几何文件。")
        with TemporaryDirectory(prefix=".writing-", dir=destination.parent) as pending:
            output = Path(pending) / destination.name
            copyfile(staged, output)
            os.replace(output, destination)


def export_derived_asset(entry, destination):
    geometry = load_metric_geometry(entry.asset)
    write_metric_geometry(destination, geometry, entry.asset.kind)
    if destination.suffix.lower() == ".stl":
        metadata = {key: entry.metadata[key] for key in ("id", "source_id", "unit", "coordinate_system", "count")}
        with TemporaryDirectory(prefix=".metadata-", dir=destination.parent) as directory:
            staged = Path(directory) / "units.json"
            staged.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(staged, destination.with_suffix(".stl.json"))


def display_geometry(geometry, kind, *, removed=None, mesh_preview=None, mesh_bounds=None):
    if kind == "point_cloud":
        points = np.asarray(geometry.points)
        colors = np.asarray(geometry.colors) if geometry.has_colors() else None
        if len(points) > 2_000_000:
            indices = sample_source_indices(len(points), 2_000_000, 0)
            points = points[indices]
            colors = colors[indices] if colors is not None else None
        if removed is not None and len(removed):
            kept = len(points)
            points = np.concatenate((points, removed))
            base = colors if colors is not None else np.broadcast_to((0.47, 0.78, 0.91), (kept, 3))
            colors = np.concatenate((base, np.broadcast_to((1, 0.32, 0.03), removed.shape)))
        cloud = prepare_point_cloud(points, colors)
        if len(cloud) > SPATIAL_PREVIEW_MIN_POINTS:
            return (), PointCloud(cloud.positions, cloud.argb, SpatialPointIndex.build(cloud.positions))
        return (), cloud
    geometry.compute_triangle_normals()
    vertices = fit_vertices(np.asarray(geometry.vertices), mesh_bounds)
    triangles = np.asarray(geometry.triangles).copy()
    normals = np.asarray(geometry.triangle_normals).copy()
    if mesh_preview is None and len(triangles) > INTERACTION_TRIANGLES:
        mesh_preview = mesh_for_interaction(geometry, display_bounds=mesh_bounds)
    return Mesh(vertices, triangles, normals, mesh_preview), ()
