"""Conservative batch repair of small BPA boundary loops."""

from collections import Counter
from itertools import product

import numpy as np
import open3d as o3d
from scipy.spatial import cKDTree

from .mesh_processing import (
    ReconstructionCancelled, _boundary_components, _check_cap_intersections, _check_cap_overlap,
    _cross_2d, _edge_counts, _triangulate_loop,
)


MAX_EDGES = 8
MAX_DIAMETER_MM = 1.0
MAX_SPACING_MULTIPLE = 5.0
MAX_BATCH_FACES = 600_000
MAX_SUPPORT_POINTS = 1_000_000


def _undirected_edges(triangles):
    pairs = triangles[:, (0, 1, 1, 2, 2, 0)].reshape(-1, 2)
    return set(map(tuple, np.sort(pairs, axis=1).tolist()))


class _FaceIndex:
    def __init__(self, vertices, faces):
        points = vertices[faces]
        self.low = points.min(axis=1)
        self.high = points.max(axis=1)
        self.centers = cKDTree((self.low + self.high) / 2)
        self.radius = np.linalg.norm((self.high - self.low) / 2, axis=1).max()

    def nearby(self, low, high):
        indices = self.centers.query_ball_point((low + high) / 2, np.linalg.norm((high - low) / 2) + self.radius)
        overlap = ((self.low[indices] <= high) & (self.high[indices] >= low)).all(axis=1)
        return np.asarray(indices, dtype=np.intp)[overlap]


def _cells(low, high, size):
    first, last = np.floor(np.asarray((low, high)) / size).astype(np.int64)
    return product(*(range(a, b + 1) for a, b in zip(first, last)))


def _inside_patch(points, triangles):
    edges = np.roll(triangles, -1, axis=1) - triangles
    sides = _cross_2d(edges, points[:, None, None, :] - triangles)
    tolerance = 1e-10 * np.square(edges).max()
    return ((sides >= -tolerance).all(axis=2) | (sides <= tolerance).all(axis=2)).any(axis=1)


def _support_problem(tree, rim, patch, spacing):
    center = rim.mean(axis=0)
    _, _, axes = np.linalg.svd(rim - center, full_matrices=False)
    extent = np.linalg.norm(rim - center, axis=1).max()
    indices = tree.query_ball_point(center, extent + spacing)
    if not indices or len(indices) > 10_000:
        return "测点支撑不足" if not indices else "邻域过密"
    measured = (tree.data[indices] - center) @ axes.T
    triangles = (patch - center) @ axes[:2].T
    measured = measured[_inside_patch(measured[:, :2], triangles)]
    if not len(measured):
        return "测点支撑不足"
    polygon = (rim - center) @ axes[:2].T
    edges = np.roll(polygon, -1, axis=0) - polygon
    offsets = measured[:, None, :2] - polygon
    projection = np.clip(np.einsum("ijk,jk->ij", offsets, edges) / np.square(edges).sum(axis=1), 0, 1)
    edge_distance = np.linalg.norm(offsets - projection[..., None] * edges, axis=2).min(axis=1)
    measured = measured[edge_distance > spacing * 0.05]
    heights = abs(measured[:, 2])
    if np.count_nonzero((heights > spacing * .3) & (heights < spacing)) >= 2:
        return "疑似薄层或多层表面"
    supported = measured[heights <= spacing * .25, :2]
    if not len(supported):
        return "测点支撑不足"
    # Require a nearby interior observation for each part of the candidate face.
    weights = np.asarray(((1/3, 1/3, 1/3), (.6, .2, .2), (.2, .6, .2), (.2, .2, .6)))
    queries = np.einsum("ij,fjk->fik", weights, triangles).reshape(-1, 2)
    distances = cKDTree(supported).query(queries)[0]
    return "测点支撑不足" if np.any(distances > spacing * .8) else None


def fill_supported_small_holes(mesh, points, *, millimeters_per_unit, cancelled=None, upstream=None, progress=None):
    """Append only supported planar caps; preserve the input mesh on every exit."""
    vertices, triangles = np.asarray(mesh.vertices), np.asarray(mesh.triangles)
    report = {
        "patch_start": len(triangles), "filled": 0, "patch_triangles": 0, "considered": 0, "skipped": {},
        "max_edges": MAX_EDGES, "max_diameter_mm": MAX_DIAMETER_MM, "max_spacing_multiple": MAX_SPACING_MULTIPLE,
    }
    report["evidence"] = {"kind": "selected"}
    if upstream and upstream.get("fallback"):
        report["evidence"]["fallback"] = upstream["fallback"]
    if len(triangles) > MAX_BATCH_FACES or len(points) > MAX_SUPPORT_POINTS:
        report["fallback"] = "网格或支撑点数超过自动补孔资源上限"
        return mesh, report
    if not len(triangles):
        return mesh, report
    edges, before_non_manifold = _edge_counts(triangles)
    labels = {}
    boundaries = _boundary_components(vertices, edges, edge_labels=labels)
    cap = MAX_DIAMETER_MM / millimeters_per_unit
    protected = set()
    candidates = []
    for info, loop in boundaries:
        if 3 <= info["edge_count"] <= MAX_EDGES and loop and info["diameter"] <= cap:
            candidates.append((info, loop))
        else:
            protected.add(info["id"])
    skipped = Counter({"保护边界、分叉或尺寸超限": len(protected)}) if protected else Counter()
    report["considered"] = len(boundaries)
    if not candidates:
        report["skipped"] = dict(skipped)
        return mesh, report
    guard_edges = [edge for edge in edges.tolist() if labels[edge[0]] in protected]
    if guard_edges:
        guard = vertices[np.asarray(guard_edges)]
        guard_tree = cKDTree(np.concatenate((guard.reshape(-1, 3), guard.mean(axis=1))))
    else:
        guard_tree = None
    measured = cKDTree(points[np.isfinite(points).all(axis=1)])
    originals = _FaceIndex(vertices, triangles)
    directed = set(map(tuple, edges.tolist()))
    accepted = []
    accepted_grid = {}
    removed = set()
    eligible = []

    for info, loop in candidates:
        if cancelled is not None and cancelled():
            raise ReconstructionCancelled()
        rim = vertices[loop]
        low, high = rim.min(axis=0), rim.max(axis=0)
        local = triangles[originals.nearby(low - cap, high + cap)]
        attached = local[(np.isin(local, loop).sum(axis=1) >= 2)]
        if not len(attached):
            skipped["缺少邻面"] += 1
            continue
        adjacent = vertices[attached]
        lengths = np.linalg.norm(np.roll(adjacent, -1, axis=1) - adjacent, axis=2)
        spacing = float(np.median(lengths))
        if spacing <= 0 or info["diameter"] > spacing * MAX_SPACING_MULTIPLE:
            skipped["局部尺度不匹配"] += 1
            continue
        if guard_tree is not None and guard_tree.query(np.vstack((rim, rim.mean(axis=0))))[0].min() < spacing:
            skipped["靠近受保护边界"] += 1
            continue
        loop_edges = list(zip(loop, loop[1:] + loop[:1]))
        forwards = [(a, b) in directed for a, b in loop_edges]
        if all(forwards):
            loop = loop[::-1]
        elif any(forwards):
            skipped["绕序不一致"] += 1
            continue
        normals = np.cross(adjacent[:, 1] - adjacent[:, 0], adjacent[:, 2] - adjacent[:, 0])
        mag = np.linalg.norm(normals, axis=1)
        if np.any(mag == 0):
            skipped["邻面退化"] += 1
            continue
        normals /= mag[:, None]
        if (normals @ normals.T).min() < .85:
            skipped["靠近锐边"] += 1
            continue
        try:
            loop_indices = np.asarray(loop)
            info = {}
            patch = loop_indices[_triangulate_loop(vertices[loop_indices], info)]
        except ValueError:
            skipped["平面或三角化检查失败"] += 1
            continue
        if info["plane_residual"] > spacing * .25:
            skipped["平面残差过大"] += 1
            continue
        seam = {(min(a, b), max(a, b)) for a, b in loop_edges}
        patch_edges, non_manifold = _edge_counts(patch)
        expected = {(b, a) if forward else (a, b) for (a, b), forward in zip(loop_edges, forwards)}
        if (non_manifold or set(map(tuple, patch_edges.tolist())) != expected
                or (_undirected_edges(patch) - seam) & _undirected_edges(local)):
            skipped["补片拓扑冲突"] += 1
            continue
        eligible.append((rim, low, high, spacing, loop, seam, attached, patch))

    if eligible and upstream and "path" in upstream:
        from .mesh_support import read_local_support

        regions = []
        for rim, _, _, spacing, *_ in eligible:
            center = rim.mean(axis=0)
            radius = np.linalg.norm(rim - center, axis=1).max() + spacing
            regions.append((center - radius, center + radius, spacing))
        if progress is not None:
            progress("分块读取上游孔内测点")
        try:
            samples, stats = read_local_support(upstream, regions, cap=cap, cancelled=cancelled,
                                                budget_points=MAX_SUPPORT_POINTS - len(points))
            if not len(samples):
                raise ValueError("候选邻域没有上游测点")
            measured = cKDTree(np.unique(np.vstack((measured.data, samples)), axis=0))
        except (OSError, ValueError, MemoryError) as error:
            report["evidence"]["fallback"] = str(error) or "上游测点超过资源预算"
        else:
            report["evidence"] = {"kind": "upstream", "source_id": upstream["source_id"], **stats}
        if progress is not None:
            progress("验证自动补小孔")

    for rim, low, high, spacing, loop, seam, attached, patch in eligible:
        if cancelled is not None and cancelled():
            raise ReconstructionCancelled()
        problem = _support_problem(measured, rim, vertices[patch], spacing)
        if problem is not None:
            skipped[problem] += 1
            continue
        cells = list(_cells(low, high, cap))
        preceding = sorted({index for cell in cells for index in accepted_grid.get(cell, ())})
        collision_faces = triangles[originals.nearby(low, high)]
        if preceding:
            collision_faces = np.concatenate([collision_faces, *(accepted[index] for index in preceding)])
        try:
            _check_cap_overlap(vertices, attached, patch, loop)
            _check_cap_intersections(vertices, collision_faces, patch, bounded=True)
        except ValueError:
            skipped["相交或重叠"] += 1
            continue
        for cell in cells:
            accepted_grid.setdefault(cell, []).append(len(accepted))
        accepted.append(patch)
        removed.update(seam)

    report["skipped"] = dict(skipped)
    if not accepted:
        return mesh, report
    combined = np.concatenate([triangles, *accepted])
    if len(combined) > MAX_BATCH_FACES:
        report["fallback"] = "补片超过自动补孔面数上限"
        return mesh, report
    remaining, after_non_manifold = _edge_counts(combined)
    expected = set(map(tuple, np.sort(edges, axis=1).tolist())) - removed
    if after_non_manifold != before_non_manifold or set(map(tuple, np.sort(remaining, axis=1).tolist())) != expected:
        report["fallback"] = "批补结果未通过全网格拓扑复查"
        return mesh, report
    result = o3d.geometry.TriangleMesh(mesh)
    result.triangles = o3d.utility.Vector3iVector(combined)
    report.update(filled=len(accepted), patch_triangles=len(combined) - len(triangles))
    return result, report
