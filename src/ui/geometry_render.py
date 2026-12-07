from functools import lru_cache
from math import cos, sin

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPolygonF

from src.project.geometry import PointCloud


def camera_rotation(yaw, elevation):
    ca, sa = cos(yaw), sin(yaw)
    ce, se = cos(elevation), sin(elevation)
    return (ca, -sa * se, -sa * ce), (-sa, -ca * se, -ca * ce), (0.0, -ce, se)


DEFAULT_ROTATION = camera_rotation(-0.31, 0.59)


def orbit_rotation(rotation, horizontal, vertical):
    ch, sh = cos(horizontal), sin(horizontal)
    cv, sv = cos(vertical), sin(vertical)
    rows = []
    # Rotate in screen coordinates so the mouse direction holds on either side of a pole.
    for x, y, depth in rotation:
        new_x = x * ch + depth * sh
        depth = depth * ch - x * sh
        rows.append((new_x, y * cv + depth * sv, depth * cv - y * sv))
    return tuple(rows)


def camera_projection(width, height, rotation, zoom, pan=(0, 0), pivot=(0, 0, 0)):
    scale = min(width / 194, height / 145) * zoom
    px, py, _ = project_vector(pivot, rotation)
    return rotation, scale, (width / 2 + pan[0] - px * scale, height * 0.64 + pan[1] - py * scale)


def project_vector(vector, rotation):
    x, y, z = vector
    return tuple(x * rx + y * ry + z * rz for rx, ry, rz in zip(*rotation))


def pick_point_cloud(points, rotation, scale, center, position):
    import numpy as np

    positions = points.positions if isinstance(points, PointCloud) else points
    projected = np.einsum("ij,jk->ik", positions, rotation)
    offsets = projected[:, :2] * scale + center - position
    distance_squared = np.einsum("ij,ij->i", offsets, offsets)
    nearby = np.flatnonzero(distance_squared <= 25)
    if not len(nearby):
        return None
    nearest = nearby[np.lexsort((-projected[nearby, 2], distance_squared[nearby]))[0]]
    return tuple(float(value) for value in positions[nearest])


def pick_mesh_depth(triangles, rotation, x, y):
    import numpy as np

    # A click on a shared edge can round just outside both projected triangles.
    tolerance = 1e-9
    projected = np.einsum("...j,jk->...k", triangles, rotation)
    a, b, c = projected.transpose(1, 0, 2)
    screen_x, screen_y = projected[:, :, 0], projected[:, :, 1]
    candidates = (
        (screen_x.min(axis=1) <= x + tolerance) & (screen_x.max(axis=1) >= x - tolerance)
        & (screen_y.min(axis=1) <= y + tolerance) & (screen_y.max(axis=1) >= y - tolerance)
    )
    a, b, c = a[candidates], b[candidates], c[candidates]
    u, v = (b - a).T, (c - a).T
    determinant = u[0] * v[1] - u[1] * v[0]
    valid = determinant != 0
    a, u, v, determinant = a[valid], u[:, valid], v[:, valid], determinant[valid]
    dx, dy = x - a[:, 0], y - a[:, 1]
    s = (dx * v[1] - dy * v[0]) / determinant
    t = (u[0] * dy - u[1] * dx) / determinant
    inside = (s >= -tolerance) & (t >= -tolerance) & (s + t <= 1 + tolerance)
    depths = a[:, 2] + s * u[2] + t * v[2]
    return float(depths[inside].max()) if inside.any() else None


@lru_cache(maxsize=1)
def mesh_palette():
    return tuple(QColor(*(round(channel * shade / 255) for channel in (205, 76, 83)))
                 for shade in range(266))


def draw_point_cloud(image, points, matrix, scale, center, cancelled, progress):
    import numpy as np

    positions = points.positions if isinstance(points, PointCloud) else points
    argb = points.argb if isinstance(points, PointCloud) else None
    width, height = image.width(), image.height()
    pixels = np.frombuffer(image.bits(), dtype=np.uint32)
    row_stride = image.bytesPerLine() // 4
    depth_buffer = np.full(pixels.shape, -np.inf, dtype=np.float32) if argb is not None else None
    rotation = np.asarray(matrix, dtype=np.float32)
    projection = rotation if argb is not None else rotation[:, :2]
    center = np.asarray(center, dtype=np.float32)
    if progress is not None:
        progress(0, len(points))
    for start in range(0, len(points), 262144):
        if cancelled is not None and cancelled.is_set():
            return False
        batch = slice(start, start + 262144)
        projected = np.einsum("ij,jk->ik", positions[batch], projection)
        xy = np.floor(projected[:, :2] * scale + center)
        visible = ((xy >= -1) & (xy < (width, height))).all(axis=1)
        x, y = xy[visible].astype(np.intp).T
        if argb is not None:
            visible_colors = argb[batch][visible]
            visible_depths = projected[visible, 2].astype(np.float32, copy=False)
        for dx, dy in ((0, 0), (1, 0), (0, 1), (1, 1)):
            inside = (x + dx >= 0) & (x + dx < width) & (y + dy >= 0) & (y + dy < height)
            indices = (y[inside] + dy) * row_stride + x[inside] + dx
            if argb is None:
                pixels[indices] = 0xFF79C7E9
            else:
                depths = visible_depths[inside]
                np.maximum.at(depth_buffer, indices, depths)
                front = depths == depth_buffer[indices]
                pixels[indices[front]] = visible_colors[inside][front]
        if progress is not None:
            progress(min(batch.stop, len(points)), len(points))
    return True


def render_geometry(
    faces, points, width, height, rotation=DEFAULT_ROTATION, zoom=1.0,
    pan=(0, 0), pivot=(0, 0, 0), *, cancelled=None, progress=None, point_limit=None, point_cache=None,
    point_visibility=None,
    patch_start=None,
):
    import numpy as np

    if cancelled is not None and cancelled.is_set():
        return None
    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    if image.isNull():
        raise MemoryError("无法分配三维预览图像。")
    image.fill(Qt.GlobalColor.transparent)
    matrix, scale, center = camera_projection(width, height, rotation, zoom, pan, pivot)
    if isinstance(points, PointCloud) and point_limit is not None:
        points = points.preview_for_view(
            point_limit, matrix, scale, center, (0, 0, width, height),
            cache=point_cache, visibility=point_visibility,
        )
    if isinstance(points, PointCloud) or len(points):
        if not len(points):
            return image
        return image if draw_point_cloud(image, points, matrix, scale, center, cancelled, progress) else None

    rotation = np.asarray(matrix)
    projected = np.einsum("ij,jk->ik", faces.vertices, rotation)
    screen = projected[:, :2] * scale + center
    depth = projected[:, 2]
    a, b, c = faces.triangles.T
    order = np.argsort(depth[a] + depth[b] + depth[c], kind="stable")
    normals = np.einsum("ij,jk->ik", faces.normals, rotation)
    normals[normals[:, 2] < 0] *= -1
    light = np.maximum(np.einsum("ij,j->i", normals, (-0.42, -0.64, 0.64)), 0)
    shades = np.rint(255 * np.clip(0.52 + 0.52 * light, 0, 1.04)).astype(np.intp)
    colors = mesh_palette()

    if progress is not None:
        progress(0, len(order))
    with QPainter(image) as painter:
        painter.setPen(Qt.PenStyle.NoPen)
        last_shade = None
        for start in range(0, len(order), 256):
            if cancelled is not None and cancelled.is_set():
                return None
            indices = order[start:start + 256]
            polygons = screen[faces.triangles[indices]].tolist()
            face_shades = shades[indices]
            if patch_start is not None:
                face_shades[indices >= patch_start] = -1
            for (a, b, c), shade in zip(polygons, face_shades.tolist()):
                if shade != last_shade:
                    painter.setBrush(QColor("#74d2f5") if shade < 0 else colors[shade])
                    last_shade = shade
                painter.drawPolygon(QPolygonF([QPointF(*a), QPointF(*b), QPointF(*c)]))
            if progress is not None:
                progress(start + len(indices), len(order))
    return image
