from dataclasses import dataclass

import numpy as np
from PySide6.QtGui import QImage

from src.project.geometry import LARGE_MESH_PREVIEW_TRIANGLES, Mesh, PreviewTransform
from .geometry_render import camera_projection, mesh_palette, project_vector


@dataclass(frozen=True)
class Layer:
    geometry: object
    unit_scale: float = 1.0
    pose: tuple | None = None
    visibility: object = None

    def placement(self):
        if self.pose is None:
            return np.eye(3), np.zeros(3)
        pose = np.asarray(self.pose)
        return pose[:3, :3].T, pose[:3, 3]

    def mapping(self, scene):
        transform = self.geometry.transform or PreviewTransform((0., 0., 0.), 1.)
        basis, translation = self.placement()
        offset = np.asarray(transform.origin) * self.unit_scale @ basis + translation - scene.origin
        return scene.scale * self.unit_scale / transform.scale, offset * scene.scale


IDENTITY = PreviewTransform((0., 0., 0.), 1.)


def fit_scene(layers):
    bounds = []
    for layer in layers:
        geometry = layer.geometry
        transform = geometry.transform
        if transform is not None and transform.bounds is not None:
            box = np.asarray(transform.bounds)
        else:
            rows = geometry.vertices if isinstance(geometry, Mesh) else geometry.positions
            box = np.asarray((rows.min(axis=0), rows.max(axis=0)))
            if transform is not None:
                box = box / transform.scale + transform.origin
        basis, translation = layer.placement()
        corners = np.array([[box[x, 0], box[y, 1], box[z, 2]]
                            for x in (0, 1) for y in (0, 1) for z in (0, 1)])
        corners = corners * layer.unit_scale @ basis + translation
        bounds.append((corners.min(axis=0), corners.max(axis=0)))
    lower = np.min([box[0] for box in bounds], axis=0)
    upper = np.max([box[1] for box in bounds], axis=0)
    span = upper - lower
    return PreviewTransform(tuple(lower + span / 2), 100. / (float(np.linalg.norm(span)) or 1.),
                            (tuple(lower), tuple(upper)))


def write_front(pixels, depth, indices, values, colors):
    values = values.astype(np.float32, copy=False)
    ahead = values >= depth[indices]
    indices, values, colors = indices[ahead], values[ahead], colors[ahead]
    np.maximum.at(depth, indices, values)
    front = values == depth[indices]
    pixels[indices[front]] = colors[front]


def draw_triangles(pixels, depth, projected, triangles, colors, width, height, cancelled):
    for start in range(0, len(triangles), 32768):
        if cancelled is not None and cancelled.is_set():
            return False
        batch = slice(start, start + 32768)
        corners = projected[triangles[batch]]
        xy = corners[..., :2]
        low = np.ceil(xy.min(axis=1) - .5).clip((0, 0), (width, height)).astype(np.intp)
        high = np.floor(xy.max(axis=1) - .5).clip((-1, -1), (width - 1, height - 1)).astype(np.intp)
        edge1, edge2 = (corners[:, 1] - corners[:, 0]), (corners[:, 2] - corners[:, 0])
        determinant = edge1[:, 0] * edge2[:, 1] - edge1[:, 1] * edge2[:, 0]
        span = high - low + 1
        valid = np.flatnonzero((span > 0).all(axis=1) & (determinant != 0))
        if not len(valid):
            continue
        # Bucket similar bounding boxes and cap the number of tested pixels per batch.
        buckets = np.ceil(np.log2(span[valid])).astype(np.intp)
        codes = buckets[:, 0] + 32 * buckets[:, 1]
        for code in np.unique(codes):
            group = valid[codes == code]
            columns, rows = span[group].max(axis=0)
            capacity = max(1, 65536 // (columns * rows))
            offsets = np.arange(columns)
            for first in range(0, len(group), capacity):
                ids = group[first:first + capacity]
                for top in range(0, rows, max(1, 65536 // columns)):
                    if cancelled is not None and cancelled.is_set():
                        return False
                    y_offsets = np.arange(top, min(rows, top + max(1, 65536 // columns)))
                    x = low[ids, 0, None, None] + offsets[None, None, :]
                    y = low[ids, 1, None, None] + y_offsets[None, :, None]
                    a = corners[ids, 0, :, None, None]
                    u = edge1[ids, :, None, None]
                    v = edge2[ids, :, None, None]
                    dx, dy = x + .5 - a[:, 0], y + .5 - a[:, 1]
                    denominator = determinant[ids, None, None]
                    s = (dx * v[:, 1] - dy * v[:, 0]) / denominator
                    t = (u[:, 0] * dy - u[:, 1] * dx) / denominator
                    inside = ((s >= -1e-9) & (t >= -1e-9) & (s + t <= 1 + 1e-9)
                              & (x <= high[ids, 0, None, None]) & (y <= high[ids, 1, None, None]))
                    values = a[:, 2] + s * u[:, 2] + t * v[:, 2]
                    write_front(pixels, depth, (y * width + x)[inside], values[inside],
                                colors[start + ids[np.nonzero(inside)[0]]])
    return True


def render_layers(layers, camera, point_budget, *, scene=IDENTITY, points_on_top=False,
                  interaction=False, cancelled=None):
    width, height = camera[:2]
    rotation, scale, center = camera_projection(*camera)
    matrix = np.asarray(rotation)
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    if image.isNull():
        raise MemoryError("无法分配叠加画面，请减少可见对象。")
    image.fill(0)
    pixels = np.frombuffer(image.bits(), dtype=np.uint32)
    depth = np.full(len(pixels), -np.inf, dtype=np.float32)
    meshes = [layer for layer in layers if isinstance(layer.geometry, Mesh)]
    clouds = [layer for layer in layers if not isinstance(layer.geometry, Mesh)]
    palette = np.array([color.rgba() for color in mesh_palette()], dtype=np.uint32)
    mesh_budget = max(1, LARGE_MESH_PREVIEW_TRIANGLES // max(1, len(meshes)))
    for layer in meshes:
        if cancelled is not None and cancelled.is_set():
            return None
        mesh = layer.geometry
        factor, offset = layer.mapping(scene)
        if interaction and mesh.preview is not None:
            mesh = mesh.preview
        stride = max(1, (len(mesh) + mesh_budget - 1) // mesh_budget) if interaction else 1
        local_rotation = layer.placement()[0] @ matrix
        vertices = mesh.vertices @ local_rotation
        vertices *= factor
        vertices += offset @ matrix
        vertices[:, :2] = vertices[:, :2] * scale + center
        normals = mesh.normals[::stride] @ local_rotation
        normals[normals[:, 2] < 0] *= -1
        light = np.maximum(normals @ (-.42, -.64, .64), 0)
        colors = palette[np.rint(255 * np.clip(.52 + .52 * light, 0, 1.04)).astype(np.intp)]
        if not draw_triangles(pixels, depth, vertices, mesh.triangles[::stride], colors,
                              width, height, cancelled):
            return None
    if points_on_top:
        depth.fill(-np.inf)
    for layer in clouds:
        if cancelled is not None and cancelled.is_set():
            return None
        factor, offset = layer.mapping(scene)
        px, py, pz = offset @ matrix
        cloud = layer.geometry
        native_center = (center[0] + px * scale, center[1] + py * scale)
        budget = max(1, point_budget // len(clouds))
        local_rotation = layer.placement()[0] @ matrix
        cloud = cloud.preview_for_view(budget, local_rotation, scale * factor, native_center, (0, 0, width, height),
                                       visibility=layer.visibility)
        for start in range(0, len(cloud), 131072):
            if cancelled is not None and cancelled.is_set():
                return None
            batch = slice(start, start + 131072)
            points = cloud.positions[batch] @ local_rotation * factor
            xy = np.floor(points[:, :2] * scale + native_center)
            inside = ((xy >= 0) & (xy < (width, height))).all(axis=1)
            x, y = xy[inside].astype(np.intp).T
            z = points[inside, 2] + pz
            colors = (cloud.argb[batch][inside] if cloud.argb is not None and not points_on_top
                      else np.full(len(x), 0xFFFFE3A2 if points_on_top else 0xFF79C7E9, np.uint32))
            write_front(pixels, depth, y * width + x, z, colors)
    return image


def camera_coordinates(context):
    geometry, unit, pose = context
    if pose is None:
        return geometry, unit, np.eye(3), np.zeros(3)
    matrix = np.asarray(pose)
    return geometry, unit, matrix[:3, :3].T, matrix[:3, 3]


def convert_camera(pivot, zoom, rotation, old, new):
    old_geometry, old_unit, old_basis, old_shift = camera_coordinates(old)
    new_geometry, new_unit, new_basis, new_shift = camera_coordinates(new)
    raw = ((np.asarray(pivot) / old_geometry.scale + old_geometry.origin) * old_unit) @ old_basis + old_shift
    new_pivot = ((raw - new_shift) @ new_basis.T / new_unit - new_geometry.origin) * new_geometry.scale
    new_rotation = new_basis @ old_basis.T @ rotation
    new_zoom = zoom * old_geometry.scale * new_unit / (new_geometry.scale * old_unit)
    return tuple(new_pivot), new_zoom, tuple(map(tuple, new_rotation))


def layer_depth(layers, scene, rotation, scale, center, position):
    from .geometry_render import pick_mesh_depth, pick_point_cloud

    x, y = (position[0] - center[0]) / scale, (position[1] - center[1]) / scale
    inverse = tuple(zip(*rotation))
    hits = []
    for layer in layers:
        factor, offset = layer.mapping(scene)
        ox, oy, oz = project_vector(offset, rotation)
        nx, ny = (x - ox) / factor, (y - oy) / factor
        geometry = layer.geometry
        local_rotation = layer.placement()[0] @ rotation
        if isinstance(geometry, Mesh):
            for start in range(0, len(geometry), 65536):
                triangles = geometry.vertices[geometry.triangles[start:start + 65536]]
                hit = pick_mesh_depth(triangles, local_rotation, nx, ny)
                if hit is not None:
                    hits.append(hit * factor + oz)
        else:
            px, py = position
            native_center = (center[0] + ox * scale, center[1] + oy * scale)
            preview = geometry.preview_for_view(65536, local_rotation, scale * factor, native_center,
                                                (px - 5, py - 5, px + 5, py + 5), visibility=layer.visibility)
            point = pick_point_cloud(preview, local_rotation, scale * factor, native_center, position)
            if point is not None:
                hits.append(project_vector(point, local_rotation)[2] * factor + oz)
    return project_vector((x, y, max(hits)), inverse) if hits else None
