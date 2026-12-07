"""Local sampling and height-field fitting for adaptive hole patches."""

import numpy as np
from scipy.spatial import ConvexHull, QhullError


def _edges(face):
    a, b, c = map(int, face)
    return ((min(a, b), max(a, b)), (min(b, c), max(b, c)), (min(c, a), max(c, a)))


def patch_neighborhood(vertices, triangles, loop):
    boundary = vertices[loop]
    segments = np.linalg.norm(np.roll(boundary, -1, axis=0) - boundary, axis=1)
    if np.any(segments <= 0):
        raise ValueError("孔边包含重合顶点。")
    margin = np.median(segments) * 6
    nearby = ((vertices >= boundary.min(axis=0) - margin)
              & (vertices <= boundary.max(axis=0) + margin)).all(axis=1)
    candidates = np.flatnonzero(nearby[triangles].any(axis=1))
    incident = {}
    for index in candidates:
        for edge in _edges(triangles[index]):
            incident.setdefault(edge, []).append(index)
    edges = {(min(a, b), max(a, b)) for a, b in zip(loop, np.roll(loop, -1))}
    first_ring = {index for edge in edges for index in incident.get(edge, ())}
    if not first_ring:
        raise ValueError("孔边缺少可用的原始邻面。")
    points = vertices[triangles[sorted(first_ring)]]
    lengths = np.linalg.norm(points - np.roll(points, -1, axis=1), axis=2)
    spacing = float(np.median(lengths[lengths > 0]))
    rings = [first_ring]
    visited = first_ring.copy()
    for _ in range(2):
        following = {neighbor for index in rings[-1] for edge in _edges(triangles[index])
                     for neighbor in incident[edge]} - visited
        rings.append(following)
        visited.update(following)
    return spacing, rings


def _design(xy):
    x, y = xy.T
    return np.column_stack((np.ones(len(x)), x, y, x*x, x*y, y*y))


def _fit_height(points, boundary):
    xy, z = points[:, :2], points[:, 2]
    if len(xy) < 12:
        raise ValueError("曲面补全缺少足够的邻域样本。")
    try:
        hull = ConvexHull(xy)
    except QhullError as error:
        raise ValueError("曲面邻域的样本覆盖退化。") from error
    if (boundary[:, :2] @ hull.equations[:, :2].T + hull.equations[:, 2]).max() > 1e-6:
        raise ValueError("曲面邻域没有覆盖所选孔边。")
    design = _design(xy)
    weights = np.ones(len(xy))
    for _ in range(4):
        model, _, rank, singular = np.linalg.lstsq(design * weights[:, None], z * weights, rcond=None)
        if rank < 6 or singular[0] > singular[-1] * 1e4:
            raise ValueError("曲面拟合条件不足。")
        residual = abs(design @ model - z)
        robust_scale = max(float(np.median(residual)) * 2.5, 1e-8)
        weights = 1 / np.sqrt(np.maximum(1, residual / robust_scale))
    error = float(np.quantile(residual, 0.9))
    if error > 0.25 or np.max(abs(_design(boundary[:, :2]) @ model - boundary[:, 2])) > 0.4:
        raise ValueError("孔周表面与曲面拟合不一致。")
    return model, error


def _inside_polygon(points, polygon):
    x, y = points.T
    inside = np.zeros(len(points), dtype=bool)
    for (ax, ay), (bx, by) in zip(polygon, np.roll(polygon, -1, axis=0)):
        if ay != by:
            inside ^= ((ay > y) != (by > y)) & (x < ax + (y - ay) * (bx - ax) / (by - ay))
    return inside


def _refine(boundary, faces):
    """Refine shared diagonals together and leave every original seam edge intact."""
    xy = list(boundary.copy())
    seam = {(min(a, b), max(a, b)) for a, b in zip(range(len(xy)), np.roll(np.arange(len(xy)), -1))}
    for iteration in range(4):
        midpoints = {}
        for face in faces:
            for a, b in _edges(face):
                edge = a, b
                if edge not in seam and edge not in midpoints and np.linalg.norm(xy[a] - xy[b]) > 1.4:
                    midpoints[edge] = len(xy)
                    xy.append((xy[a] + xy[b]) / 2)
        if not midpoints and iteration:
            break
        refined = []
        for face in faces:
            edges = _edges(face)
            if iteration and not any(edge in midpoints for edge in edges):
                refined.append(face)
                continue
            rim = []
            for index, edge in zip(face, edges):
                rim.append(index)
                if edge in midpoints:
                    rim.append(midpoints[edge])
            center = len(xy)
            xy.append(np.mean([xy[index] for index in face], axis=0))
            refined.extend((a, b, center) for a, b in zip(rim, rim[1:] + rim[:1]))
        faces = refined
        if len(faces) > 4096:
            raise ValueError("曲面补片细化超过单孔资源上限。")
    return np.asarray(xy[len(boundary):]), np.asarray(faces, dtype=np.intp)


def curved_patch(vertices, triangles, loop, rings, spacing, triangulate):
    rim = vertices[loop]
    origin = rim.mean(axis=0)
    _, _, frame = np.linalg.svd(rim - origin, full_matrices=False)
    boundary = (rim - origin) @ frame.T / spacing
    faces = triangulate(boundary[:, :2])
    projected = (vertices - origin) @ frame.T / spacing
    needed_rings = min(len(rings), max(1, int(np.ceil(np.linalg.norm(np.ptp(boundary[:, :2], axis=0)) / 5))))
    for ring_count in range(needed_rings, len(rings) + 1):
        indices = sorted(set.union(*rings[:ring_count]))
        nearby = projected[triangles[indices]]
        normals = np.cross(nearby[:, 1] - nearby[:, 0], nearby[:, 2] - nearby[:, 0])
        lengths = np.linalg.norm(normals, axis=1)
        sign = np.sign(normals[:, 2].sum())
        if np.any(lengths == 0) or np.any(sign * normals[:, 2] < lengths * 0.55):
            raise ValueError("孔周存在锐边、相反法向或无法单值投影的表面。")
        sample_ids = np.unique(triangles[indices])
        try:
            model, error = _fit_height(projected[sample_ids], boundary)
        except ValueError:
            if ring_count == len(rings):
                raise
        else:
            break

    # A nearby disconnected layer can project into the apparent hole.
    centers = projected[triangles].mean(axis=1)
    lower, upper = boundary[:, :2].min(axis=0), boundary[:, :2].max(axis=0)
    possible = ((centers[:, :2] > lower) & (centers[:, :2] < upper)).all(axis=1)
    possible[indices] = False
    candidates = centers[possible]
    if len(candidates):
        near = abs(_design(candidates[:, :2]) @ model - candidates[:, 2]) < 0.6
        if _inside_polygon(candidates[near, :2], boundary[:, :2]).any():
            raise ValueError("孔内投影附近存在另一层表面，无法可靠拟合。")
    xy, faces = _refine(boundary[:, :2], faces)
    xyz = np.column_stack((xy, _design(xy) @ model)) * spacing @ frame + origin
    remap = np.concatenate((loop, np.arange(len(vertices), len(vertices) + len(xyz))))
    return xyz, remap[faces], error * spacing, ring_count
