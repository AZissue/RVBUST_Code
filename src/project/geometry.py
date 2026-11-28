from dataclasses import dataclass
import os
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from src.pointcloud.spatial_preview import SpatialPointIndex

if TYPE_CHECKING:
    from numpy import ndarray


FORMATS = {
    "model": ("obj", "stl", "ply", "off"),
    "point_cloud": ("pcd", "ply", "xyz", "xyzn", "xyzrgb", "pts"),
}
INTERACTION_TRIANGLES = 1600
SPATIAL_PREVIEW_MIN_POINTS = 65536


@dataclass(frozen=True)
class Asset:
    kind: str
    path: Path
    name: str


@dataclass(frozen=True)
class Mesh:
    vertices: "ndarray"
    triangles: "ndarray"
    normals: "ndarray"
    preview: "Mesh | None" = None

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

    def __len__(self):
        return len(self.positions)

    def sampled(self, limit, *, visibility=None):
        if visibility is None and len(self) <= limit:
            return self
        import numpy as np

        if visibility is None:
            indices = np.linspace(0, len(self) - 1, limit, dtype=np.intp)
            return self.subset(indices)
        indices = visibility.sparse_indices
        if indices is None:
            indices = np.flatnonzero(visibility.mask)
        if len(indices) > limit:
            indices = indices[np.linspace(0, len(indices) - 1, limit, dtype=np.intp)]
        return self.subset(indices)

    def subset(self, indices):
        return PointCloud(self.positions[indices], self.argb[indices] if self.argb is not None else None)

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


def read_geometry(asset: Asset):
    if not asset.path.is_file():
        raise FileNotFoundError(asset.path)
    try:
        import numpy as np
        import open3d as o3d
    except ImportError as error:
        raise ValueError("读取模型或点云需要安装 Open3D。") from error

    if asset.kind == "model":
        mesh = read_geometry_file(asset.path, o3d.io.read_triangle_mesh)
        vertices = np.asarray(mesh.vertices)
        triangles = np.asarray(mesh.triangles)
        if not len(triangles) or not len(vertices) or not np.isfinite(vertices).all():
            raise ValueError("模型文件没有可用的三角网格。")
        mesh.compute_triangle_normals()
        normals = np.asarray(mesh.triangle_normals)
        full_vertices = fit_vertices(vertices)
        full_triangles, full_normals = triangles.copy(), normals.copy()
        preview = None
        if len(triangles) > INTERACTION_TRIANGLES:
            preview = mesh_for_interaction(mesh, full_vertices, full_triangles, full_normals)
        return Mesh(full_vertices, full_triangles, full_normals, preview), ()

    cloud = read_geometry_file(
        asset.path, o3d.io.read_point_cloud, remove_nan_points=True, remove_infinite_points=True,
    )
    points = np.asarray(cloud.points)
    if not len(points):
        raise ValueError("点云文件没有可用的三维点。")
    rgb = np.asarray(cloud.colors) if cloud.has_colors() else None
    prepared = prepare_point_cloud(points, rgb)
    del rgb, points, cloud
    if len(prepared) > SPATIAL_PREVIEW_MIN_POINTS:
        try:
            index = SpatialPointIndex.build(prepared.positions)
        except MemoryError:
            # The original cloud is usable even if a preview index cannot fit.
            return (), prepared
        prepared = PointCloud(prepared.positions, prepared.argb, index)
    return (), prepared


def prepare_point_cloud(points, rgb):
    import numpy as np

    bounds = points.min(axis=0), points.max(axis=0)
    positions = np.empty(points.shape, dtype=np.float32)
    argb = np.empty(len(points), dtype=np.uint32) if rgb is not None else None
    for start in range(0, len(points), 262144):
        batch = slice(start, start + 262144)
        positions[batch] = fit_vertices(points[batch], bounds)
        if rgb is not None:
            red, green, blue = np.rint(np.clip(rgb[batch], 0, 1) * 255).astype(np.uint32).T
            argb[batch] = 0xFF000000 | (red << 16) | (green << 8) | blue
    return PointCloud(positions, argb)


def mesh_for_interaction(mesh, vertices, triangles, normals):
    import numpy as np

    bounds = mesh.get_min_bound(), mesh.get_max_bound()
    try:
        mesh.remove_duplicated_vertices()
        reduced = mesh.simplify_quadric_decimation(INTERACTION_TRIANGLES)
        if 0 < len(reduced.triangles) <= INTERACTION_TRIANGLES:
            reduced.compute_triangle_normals()
            return Mesh(
                fit_vertices(np.asarray(reduced.vertices), bounds),
                np.asarray(reduced.triangles).copy(),
                np.asarray(reduced.triangle_normals).copy(),
            )
    except RuntimeError:
        # A valid full mesh can still be unsuitable for decimation.
        pass
    indices = np.linspace(0, len(triangles) - 1, INTERACTION_TRIANGLES, dtype=int)
    selected = triangles[indices]
    used, indexed = np.unique(selected, return_inverse=True)
    return Mesh(vertices[used], indexed.reshape(selected.shape), normals[indices])


def fit_vertices(vertices, bounds=None):
    lower, upper = bounds if bounds is not None else (vertices.min(axis=0), vertices.max(axis=0))
    span = upper - lower
    scale = 110.0 / (float(max(span)) or 1.0)
    origin = lower + span / 2
    origin[2] = lower[2]
    return (vertices - origin) * scale
