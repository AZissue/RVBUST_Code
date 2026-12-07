"""Retriangulate verified planar regions with their original boundary segments."""

from collections import Counter

import numpy as np
import open3d as o3d
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from scipy.spatial import Delaunay, QhullError

from .mesh_processing import ReconstructionCancelled, _check_cap_intersections, _edge_counts, _mesh_arrays
from .mesh_small_holes import _FaceIndex


_MAX_FACES = 250_000
_MAX_BOUNDARY = 2_000
_NORMAL_COSINE = float(np.cos(np.deg2rad(10)))


def _signed_area(points):
    a = points[:, 1] - points[:, 0]
    b = points[:, 2] - points[:, 0]
    return a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]


def _plane_groups(vertices, faces, residual):
    points = vertices[faces]
    normals = np.cross(points[:, 1] - points[:, 0], points[:, 2] - points[:, 0])
    lengths = np.linalg.norm(normals, axis=1, keepdims=True)
    np.divide(normals, lengths, out=normals, where=lengths > 0)
    edges = np.stack((faces, faces[:, (1, 2, 0)]), axis=2).reshape(-1, 2)
    unsigned = np.sort(edges, axis=1)
    order = np.lexsort((unsigned[:, 1], unsigned[:, 0]))
    ordered = unsigned[order]
    equal = np.all(ordered[1:] == ordered[:-1], axis=1)
    pairs = np.flatnonzero(equal & ~np.r_[False, equal[:-1]] & ~np.r_[equal[1:], False])
    first, second = order[pairs], order[pairs + 1]
    a, b = first // 3, second // 3
    valid = ((edges[first, 0] == edges[second, 1])
             & (np.einsum("ij,ij->i", normals[a], normals[b]) >= _NORMAL_COSINE))
    a, b = a[valid], b[valid]
    offsets = points[b] - points[a, :1]
    valid = np.abs(np.einsum("ijk,ik->ij", offsets, normals[a])).max(axis=1) <= residual
    graph = coo_matrix((np.ones(np.count_nonzero(valid), bool), (a[valid], b[valid])),
                       shape=(len(faces), len(faces))).tocsr()
    _, labels = connected_components(graph, directed=False)
    return labels, normals


def _inside(queries, segments):
    lower, upper = segments[:, 0], segments[:, 1]
    keep = np.empty(len(queries), dtype=bool)
    for start in range(0, len(queries), 128):
        x, y = queries[start:start + 128].T[:, :, None]
        crosses = (lower[:, 1] > y) != (upper[:, 1] > y)
        offset = np.zeros(crosses.shape, dtype=float)
        np.divide((y - lower[:, 1]) * (upper[:, 0] - lower[:, 0]), upper[:, 1] - lower[:, 1],
                  out=offset, where=crosses)
        keep[start:start + len(x)] = np.count_nonzero(crosses & (x < lower[:, 0] + offset), axis=1) % 2 == 1
    return keep


def _remesh_region(vertices, faces, normals, residual):
    boundary, non_manifold = _edge_counts(faces)
    if non_manifold or not 3 <= len(boundary) <= _MAX_BOUNDARY:
        raise ValueError("保护轮廓或拓扑超出范围")
    rims = np.unique(boundary)
    if len(rims) != len(boundary) or len(np.unique(boundary[:, 0])) != len(rims) or len(np.unique(boundary[:, 1])) != len(rims):
        raise ValueError("保护轮廓有分叉")
    indices, inverse = np.unique(faces, return_inverse=True)
    points = vertices[indices]
    centered = points - points.mean(axis=0)
    eigenvalues, axes = np.linalg.eigh(centered.T @ centered)
    axis = axes[:, 0]
    if eigenvalues[1] <= 0 or np.max(np.abs(centered @ axis)) > residual:
        raise ValueError("面域离面残差过大")
    if axis @ normals[0] < 0:
        axis = -axis
    if np.min(normals @ axis) < _NORMAL_COSINE:
        raise ValueError("面域法向变化过大")
    u = axes[:, 2]
    projected = centered @ np.column_stack((u, np.cross(axis, u)))
    local_faces = inverse.reshape(faces.shape)
    areas = _signed_area(projected[local_faces])
    if np.any(areas <= 0):
        raise ValueError("原面域投影存在翻转")
    rim_xy = projected[np.searchsorted(indices, rims)]
    if len(np.unique(rim_xy, axis=0)) != len(rims):
        raise ValueError("保护轮廓投影重合")
    simplices = Delaunay(rim_xy).simplices
    edge_xy = projected[np.searchsorted(indices, boundary)]
    # Centroid filtering is only valid once every constrained segment survives.
    # The directed-edge and area checks below reject any unconstrained result.
    candidate = simplices[_inside(rim_xy[simplices].mean(axis=1), edge_xy)]
    if not len(candidate) or len(candidate) >= len(faces):
        raise ValueError("区域无可用减面结果")
    new_areas = _signed_area(rim_xy[candidate])
    if np.any(new_areas <= 0) or not np.isclose(new_areas.sum(), areas.sum(), rtol=1e-8, atol=0):
        raise ValueError("重建面域投影面积不一致")
    faces = rims[candidate]
    new_boundary, non_manifold = _edge_counts(faces)
    if non_manifold or not np.array_equal(new_boundary, boundary):
        raise ValueError("重建未保留全部保护边段")
    return faces, len(boundary)


def remesh_planar_regions(mesh, *, spacing, millimeters_per_unit, cancelled=None):
    vertices, faces = _mesh_arrays(mesh)
    residual = min(.08 / millimeters_per_unit, .15 * spacing)
    stats = {"regions": 0, "protected_edges": 0, "input_faces": len(faces), "removed_faces": 0,
             "normal_degrees": 10, "residual_mm": residual * millimeters_per_unit, "skipped": {}}
    if len(faces) > _MAX_FACES:
        stats["fallback"] = "网格超出平面保边面数预算"
        return mesh, stats
    if cancelled is not None and cancelled():
        raise ReconstructionCancelled()
    labels, normals = _plane_groups(vertices, faces, residual)
    order = np.argsort(labels, kind="stable")
    regions = np.split(order, np.flatnonzero(np.diff(labels[order])) + 1)
    original = _FaceIndex(vertices, faces)
    kept = np.ones(len(faces), dtype=bool)
    patches = []
    skipped = Counter()
    for region in regions:
        if cancelled is not None and cancelled():
            raise ReconstructionCancelled()
        if len(region) < 8:
            skipped["区域过小"] += 1
            continue
        try:
            patch, protected = _remesh_region(vertices, faces[region], normals[region], residual)
            positions = vertices[patch]
            low, high = positions.min(axis=(0, 1)), positions.max(axis=(0, 1))
            nearby = original.nearby(low, high)
            neighbors = faces[nearby[(labels[nearby] != labels[region[0]]) & kept[nearby]]]
            previous = [piece for a, b, piece in patches if (a <= high).all() and (b >= low).all()]
            if previous or len(neighbors):
                _check_cap_intersections(vertices, np.concatenate([neighbors, *previous]), patch, bounded=True)
        except (ValueError, QhullError) as error:
            skipped[str(error) if isinstance(error, ValueError) else "轮廓无法三角化"] += 1
            continue
        patches.append((low, high, patch))
        kept[region] = False
        stats["regions"] += 1
        stats["protected_edges"] += protected
    stats["skipped"] = dict(skipped)
    if not patches:
        return mesh, stats
    combined = np.concatenate([faces[kept], *(patch for _, _, patch in patches)])
    opened, non_manifold = _edge_counts(faces)
    after, after_non_manifold = _edge_counts(combined)
    if non_manifold != after_non_manifold or not np.array_equal(opened, after):
        stats.update(regions=0, protected_edges=0, fallback="全局拓扑复核失败")
        return mesh, stats
    stats["removed_faces"] = len(faces) - len(combined)
    result = o3d.geometry.TriangleMesh(mesh)
    result.triangles = o3d.utility.Vector3iVector(combined)
    return result, stats
