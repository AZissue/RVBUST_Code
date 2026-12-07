from dataclasses import dataclass, replace
import os
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from src.pointcloud.spatial_preview import SpatialPointIndex, sample_source_indices

if TYPE_CHECKING:
    from numpy import ndarray


STEP_MODEL_EXTENSIONS = ("stp", "step")
FORMATS = {
    "model": ("obj", "stl", "ply", "off", *STEP_MODEL_EXTENSIONS),
    "point_cloud": ("pcd", "ply", "xyz", "xyzn", "xyzrgb", "pts"),
}
INTERACTION_TRIANGLES = 1600
INTERACTION_DECIMATION_LIMIT = 500_000
LARGE_MESH_PREVIEW_TRIANGLES = 28_000
SPATIAL_PREVIEW_MIN_POINTS = 65536


@dataclass(frozen=True)
class Asset:
    kind: str
    path: Path
    name: str


@dataclass(frozen=True)
class PreviewTransform:
    origin: tuple
    scale: float
    bounds: tuple | None = None

    @classmethod
    def from_bounds(cls, lower, upper):
        span = upper - lower
        origin = lower + span / 2
        origin[2] = lower[2]
        return cls(tuple(origin), 110.0 / (float(max(span)) or 1.0),
                   (tuple(lower), tuple(upper)))

    def apply(self, vertices):
        return (vertices - self.origin) * self.scale


@dataclass(frozen=True)
class Mesh:
    vertices: "ndarray"
    triangles: "ndarray"
    normals: "ndarray"
    preview: "Mesh | None" = None
    transform: PreviewTransform | None = None

    def __len__(self):
        return len(self.triangles)


@dataclass(frozen=True)
class PointVisibility:
    mask: "ndarray"
    count: int
    sparse_indices: "ndarray | None" = None

    @classmethod
    def erase(cls, selection, selection_count, previous):
        import numpy as np

        mask = np.logical_not(selection)
        before = len(mask) if previous is None else previous.count
        if previous is not None:
            np.logical_and(previous.mask, mask, out=mask)
        count = before - selection_count
        indices = np.flatnonzero(mask) if count * 4 < len(mask) else None
        mask.flags.writeable = False
        return cls(mask, count, indices)


@dataclass(frozen=True)
class PointCloud:
    positions: "ndarray"
    argb: "ndarray | None" = None
    spatial_index: SpatialPointIndex | None = None
    source_rows: "ndarray | None" = None
    source_revision: "tuple[int, int] | None" = None
    transform: PreviewTransform | None = None

    def __len__(self):
        return len(self.positions)

    def sampled(self, limit, *, visibility=None):
        if visibility is None and len(self) <= limit:
            return self
        import numpy as np

        if visibility is None:
            indices = sample_source_indices(len(self), limit, len(self))
            return self.subset(indices)
        indices = visibility.sparse_indices
        if indices is None:
            indices = np.flatnonzero(visibility.mask)
        if len(indices) > limit:
            ranks = sample_source_indices(len(indices), limit, len(self))
            indices = indices[ranks]
        return self.subset(indices)

    def subset(self, indices):
        return PointCloud(self.positions[indices], self.argb[indices] if self.argb is not None else None,
                          transform=self.transform)

    def preview_for_view(self, limit, rotation, scale, center, rectangle, *, cache=None, visibility=None):
        if self.spatial_index is None or (visibility is not None and visibility.sparse_indices is not None):
            return self.sampled(limit, visibility=visibility)
        tiles, priorities = self.spatial_index.visible_tiles(limit, rotation, scale, center, rectangle)
        key = (limit, tiles.tobytes(), priorities.tobytes() if priorities is not None else None)
        if cache is not None and cache.get("key") == key and cache.get("visibility") is visibility:
            return cache["points"]
        indices = self.spatial_index.sample_tiles(limit, tiles, priorities)
        if visibility is not None:
            indices = indices[visibility.mask[indices]]
        preview = self if len(indices) == len(self) else self.subset(indices)
        if cache is not None:
            cache.update(key=key, points=preview, visibility=visibility)
        return preview


def read_geometry_file(path: Path, reader, **options):
    if os.name != "nt" or str(path.absolute()).isascii():
        return reader(str(path), **options)

    # Some Open3D readers on Windows cannot open paths with non-ASCII characters.
    with TemporaryDirectory(prefix="metrix-geometry-") as directory:
        staged = Path(directory) / f"geometry{path.suffix.lower()}"
        if not str(staged).isascii():
            raise ValueError("当前临时目录的路径含非 ASCII 字符。请将文件移到纯英文路径后再导入。")
        try:
            staged.hardlink_to(path)
        except OSError:
            copyfile(path, staged)
        return reader(str(staged), **options)


def is_step_model(path: Path):
    return path.suffix.lower().removeprefix(".") in STEP_MODEL_EXTENSIONS


def read_model_mesh(path: Path):
    if is_step_model(path):
        from src.cad.step_mesh import read_step_mesh

        return read_step_mesh(path)

    import open3d as o3d

    return read_geometry_file(path, o3d.io.read_triangle_mesh)


def point_source_revision(path: Path):
    state = path.stat()
    return state.st_size, state.st_mtime_ns


def read_geometry(asset: Asset):
    if not asset.path.is_file():
        raise FileNotFoundError(asset.path)
    try:
        import numpy as np
        import open3d as o3d
    except ImportError as error:
        raise ValueError("读取模型或点云需要安装 Open3D。") from error

    if asset.kind == "model":
        mesh = read_model_mesh(asset.path)
        vertices = np.asarray(mesh.vertices)
        triangles = np.asarray(mesh.triangles)
        if not len(triangles) or not len(vertices) or not np.isfinite(vertices).all():
            raise ValueError("模型文件没有可用的三角网格。")
        mesh.compute_triangle_normals()
        normals = np.asarray(mesh.triangle_normals)
        bounds = vertices.min(axis=0), vertices.max(axis=0)
        transform = PreviewTransform.from_bounds(*bounds)
        full_vertices = transform.apply(vertices)
        full_triangles, full_normals = triangles.copy(), normals.copy()
        preview = None
        if len(triangles) > INTERACTION_TRIANGLES:
            preview = mesh_for_interaction(mesh)
        return Mesh(full_vertices, full_triangles, full_normals, preview, transform), ()

    revision = point_source_revision(asset.path)
    cloud = read_geometry_file(
        asset.path, o3d.io.read_point_cloud, remove_nan_points=True, remove_infinite_points=True,
    )
    points = np.asarray(cloud.points)
    if not len(points):
        raise ValueError("点云文件没有可用的三维点。")
    rgb = np.asarray(cloud.colors) if cloud.has_colors() else None
    prepared = prepare_point_cloud(points, rgb)
    if point_source_revision(asset.path) == revision:
        prepared = replace(prepared, source_revision=revision)
    del rgb, points, cloud
    return (), indexed_preview(prepared)


def indexed_preview(prepared):
    if len(prepared) > SPATIAL_PREVIEW_MIN_POINTS:
        try:
            index = SpatialPointIndex.build(prepared.positions)
        except MemoryError:
            # The original cloud is usable even if a preview index cannot fit.
            return prepared
        prepared = replace(prepared, spatial_index=index)
    return prepared


def prepare_point_cloud(points, rgb):
    import numpy as np

    transform = PreviewTransform.from_bounds(points.min(axis=0), points.max(axis=0))
    positions = np.empty(points.shape, dtype=np.float32)
    argb = np.empty(len(points), dtype=np.uint32) if rgb is not None else None
    for start in range(0, len(points), 262144):
        batch = slice(start, start + 262144)
        positions[batch] = transform.apply(points[batch])
        if rgb is not None:
            colors = rgb[batch]
            if colors.dtype != np.uint8:
                colors = np.rint(np.clip(colors, 0, 1) * 255)
            red, green, blue = colors.astype(np.uint32).T
            argb[batch] = 0xFF000000 | (red << 16) | (green << 8) | blue
    return PointCloud(positions, argb, transform=transform)


def decimate_interaction_mesh(mesh, target):
    import open3d as o3d

    cleaned = o3d.geometry.TriangleMesh(mesh)
    cleaned.remove_duplicated_vertices()
    return cleaned.simplify_quadric_decimation(target)


def mesh_for_interaction(mesh, *, display_bounds=None):
    import numpy as np
    import open3d as o3d

    bounds = mesh.get_min_bound(), mesh.get_max_bound()
    try:
        reduced = None
        if len(mesh.triangles) <= INTERACTION_DECIMATION_LIMIT:
            reduced = decimate_interaction_mesh(mesh, INTERACTION_TRIANGLES)
        if reduced is None or not 0 < len(reduced.triangles) <= INTERACTION_TRIANGLES:
            extent = bounds[1] - bounds[0]
            span = float(np.max(extent))
            if span <= 0:
                return None
            for cells in (108, 80, 48):
                step = span / cells
                # Give a thin whole part at least three cells along a nonzero
                # short axis so opposite surfaces do not collapse together.
                stretch = np.ones(3)
                thin = (extent > 0) & (extent < 3 * step)
                np.divide(3 * step, extent, out=stretch, where=thin)
                if thin.any():
                    scaled = o3d.geometry.TriangleMesh(
                        o3d.utility.Vector3dVector((np.asarray(mesh.vertices) - bounds[0]) * stretch),
                        mesh.triangles,
                    )
                    reduced = scaled.simplify_vertex_clustering(step)
                    points = np.asarray(reduced.vertices)
                    points /= stretch
                    points += bounds[0]
                    del scaled
                else:
                    reduced = mesh.simplify_vertex_clustering(step)
                if 0 < len(reduced.triangles) <= LARGE_MESH_PREVIEW_TRIANGLES:
                    break
            else:
                return None
        reduced.compute_triangle_normals()
        return Mesh(
            fit_vertices(np.asarray(reduced.vertices), display_bounds if display_bounds is not None else bounds),
            np.asarray(reduced.triangles).copy(),
            np.asarray(reduced.triangle_normals).copy(),
        )
    except (MemoryError, RuntimeError):
        # The viewport can still schedule the original mesh in its background renderer.
        return None


def fit_vertices(vertices, bounds=None):
    lower, upper = bounds if bounds is not None else (vertices.min(axis=0), vertices.max(axis=0))
    return PreviewTransform.from_bounds(lower, upper).apply(vertices)
