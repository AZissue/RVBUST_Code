"""Surface reconstruction and explicit mesh edits in source coordinates."""

from contextlib import contextmanager
import os
from time import perf_counter

import numpy as np
import open3d as o3d
from scipy.spatial import cKDTree


_MAX_MESH_TRIANGLES = 500_000
_FULL_SPACING_POINT_LIMIT = 200_000
_SPACING_SAMPLES = 32_768
_SELF_INTERSECTION_LIMIT = 25_000
_DEVIATION_SAMPLES = 8192
_MAX_HOLE_EDGES = 128
_FACE_BATCH = 65_536


def _number(parameters, key, default, minimum, maximum, kind=float):
    raw = parameters.get(key, default)
    try:
        value = kind(raw)
        if not np.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError
        if kind is int and float(raw) != value:
            raise ValueError
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError(f"参数 {key} 的取值范围为 [{minimum}, {maximum}]。") from error
    return value


def _working_cloud(cloud, voxel_size):
    point_count = len(cloud.points)
    work = o3d.geometry.PointCloud(cloud)
    work.remove_non_finite_points()
    finite_points = len(work.points)
    work.remove_duplicated_points()
    distinct_points = len(work.points)
    if distinct_points < 10:
        raise ValueError("重建至少需要 10 个不同的有效点。")
    origin = work.get_center()
    work.translate(-origin)
    if voxel_size:
        work = work.voxel_down_sample(voxel_size)
    if len(work.points) < 10:
        raise ValueError("工作点云不足 10 点，请减小体素边长。")
    return work, origin, point_count - finite_points, finite_points - distinct_points


def _spacing_distances(work):
    points = np.asarray(work.points)
    if len(points) <= _FULL_SPACING_POINT_LIMIT:
        return np.asarray(work.compute_nearest_neighbor_distance())
    rows = np.random.default_rng(0).choice(len(points), _SPACING_SAMPLES, replace=False)
    # Sample only queries. Neighbors still come from the entire working cloud.
    return cKDTree(points).query(points[rows], k=[2], workers=4)[0][:, 0]


def _orient_normals(work, radius, stage):
    with stage("估计局部法线"):
        points = np.asarray(work.points)
        centered = points - points.mean(axis=0)
        eigenvalues, directions = np.linalg.eigh(centered.T @ centered)
        del centered
        if eigenvalues[-2] <= eigenvalues[-1] * 1e-12:
            raise ValueError("有效点近似共线，无法重建曲面。")
        work.normals = o3d.utility.Vector3dVector()
        work.estimate_normals(o3d.geometry.KDTreeSearchParamHybrid(radius=radius, max_nn=30))
    with stage("统一法线方向"):
        if eigenvalues[0] <= eigenvalues[-1] * 1e-12:
            work.orient_normals_to_align_with_direction(directions[:, 0])
        else:
            work.orient_normals_consistent_tangent_plane(min(20, len(points) - 1))


class ReconstructionCancelled(Exception):
    """The caller canceled reconstruction at a stage boundary."""


def reconstruct_mesh(cloud, parameters, *, report=None, cancelled=None, upstream=None):
    """Return a legacy Open3D mesh and diagnostics in input coordinate units."""
    method = parameters.get("method", "bpa")
    if method not in ("bpa", "poisson", "planar"):
        raise ValueError("未知的网格重建方法。")
    voxel_size = _number(parameters, "voxel_size", 0, 0, np.inf)
    depth = density_quantile = None
    if method == "poisson":
        depth = _number(parameters, "depth", 8, 4, 9, int)
        density_quantile = _number(parameters, "density_quantile", 0, 0, 0.5)
    stage_seconds = {}
    working_count = None

    @contextmanager
    def stage(name):
        def point_summary():
            return (f"工作点 {working_count:,}" if working_count is not None
                    else f"输入点 {len(cloud.points):,}")

        if cancelled is not None and cancelled():
            raise ReconstructionCancelled()
        if report is not None:
            report(f"{name} · {point_summary()}")
        started = perf_counter()
        try:
            if cancelled is not None and cancelled():
                raise ReconstructionCancelled()
            yield
        except (RuntimeError, ValueError, MemoryError) as error:
            options = f"{method.upper()} · 体素 {voxel_size:g}"
            if method == "poisson":
                options += f" · 深度 {depth} · 密度裁减 {density_quantile:g}"
            detail = f"{name}失败 · {point_summary()} · {options} · {str(error) or type(error).__name__}"
            if isinstance(error, MemoryError):
                raise MemoryError(detail) from error
            raise ValueError(detail) from error
        if cancelled is not None and cancelled():
            raise ReconstructionCancelled()
        stage_seconds[name] = round(perf_counter() - started, 3)
        if report is not None:
            report(f"{name}完成 · {point_summary()} · {stage_seconds[name]:.3f} 秒")

    with stage("准备工作点"):
        work, origin, invalid, duplicates = _working_cloud(cloud, voxel_size)
        working_count = len(work.points)
    with stage("估计点距"):
        distances = _spacing_distances(work)
        positive = distances[np.isfinite(distances) & (distances > 0)]
        if not len(positive):
            raise ValueError("无法计算有效的点间距。")
        spacing = float(np.median(positive))
    normal_radius = spacing * 3
    _orient_normals(work, normal_radius, stage)
    metrics = {
        "method": method, "input_points": len(cloud.points), "working_points": len(work.points),
        "invalid_points": invalid, "duplicate_points": duplicates, "voxel_size": voxel_size,
        "point_spacing": spacing, "normal_radius": normal_radius, "spacing_samples": len(distances),
        "stage_seconds": stage_seconds,
    }
    with stage("生成网格"):
        mesh = _build_reconstruction(work, origin, spacing, metrics, depth, density_quantile)
    if method == "planar" or (method == "bpa" and parameters.get("auto_fill_small_holes") is True):
        from .mesh_small_holes import fill_supported_small_holes

        with stage("自动补小孔"):
            scale = _number(parameters, "millimeters_per_unit", None, np.finfo(float).tiny, np.inf)
            base_mesh = mesh
            mesh, repair = fill_supported_small_holes(
                mesh, np.asarray(cloud.points), millimeters_per_unit=scale, cancelled=cancelled,
                upstream=upstream, progress=report,
            )
        if method == "planar":
            from .mesh_planar_regions import remesh_planar_regions

            with stage("重建平面保边面域"):
                mesh, planar = remesh_planar_regions(mesh, spacing=spacing, millimeters_per_unit=scale,
                                                     cancelled=cancelled)
                before, _ = _edge_counts(np.asarray(base_mesh.triangles))
                after, _ = _edge_counts(np.asarray(mesh.triangles))
                vertices = np.asarray(base_mesh.vertices)
                removed = set(map(tuple, before.tolist())) - set(map(tuple, after.tolist()))
                edge_pairs = np.asarray(sorted(removed), dtype=np.intp).reshape(-1, 2)
                closed_length = np.linalg.norm(vertices[edge_pairs[:, 0]] - vertices[edge_pairs[:, 1]], axis=1)
                planar.update(baseline_faces=len(base_mesh.triangles), baseline_open_edges=len(before),
                              open_edges=len(after), supported_loops=repair["filled"],
                              closed_edge_length=float(closed_length.sum()), support_evidence=repair["evidence"],
                              support_rejections=repair["skipped"])
                if len(mesh.triangles) <= _MAX_MESH_TRIANGLES and len(base_mesh.triangles) <= _MAX_MESH_TRIANGLES:
                    for name, original, target in (("baseline_to_result", base_mesh, mesh),
                                                   ("result_to_baseline", mesh, base_mesh)):
                        faces = np.asarray(original.triangles)
                        rows = np.linspace(0, len(faces) - 1, min(len(faces), _DEVIATION_SAMPLES), dtype=np.intp)
                        centroids = np.asarray(original.vertices)[faces[rows]].mean(axis=1)
                        planar[name] = _deviation(target, centroids)
                metrics["planar_regions"] = planar
        else:
            metrics["auto_small_holes"] = repair
    with stage("诊断网格"):
        metrics.update(_finish_mesh(mesh, np.asarray(cloud.points)))
    return mesh, metrics


def _build_reconstruction(work, origin, spacing, metrics, depth, density_quantile):
    method = metrics["method"]
    if method in ("bpa", "planar"):
        radii = [spacing * factor for factor in (1.0, 1.5, 2.0)]
        mesh = o3d.geometry.TriangleMesh.create_from_point_cloud_ball_pivoting(
            work, o3d.utility.DoubleVector(radii),
        )
        mesh.remove_unreferenced_vertices()
        metrics["bpa_radii"] = radii
    else:
        mesh, raw_density = o3d.geometry.TriangleMesh.create_from_point_cloud_poisson(
            work, depth=depth, n_threads=min(4, os.cpu_count() or 1),
        )
        density = np.asarray(raw_density).copy()
        cutoff = float(np.quantile(density, density_quantile)) if density.size else None
        remove = density < cutoff if cutoff is not None else np.zeros(0, dtype=bool)
        if remove.any():
            mesh.remove_vertices_by_mask(remove)
        # Reindex the diagnostic alongside Open3D's unreferenced-vertex removal.
        density = density[~remove][np.unique(np.asarray(mesh.triangles))]
        mesh.remove_unreferenced_vertices()
        metrics.update(
            depth=depth, density_quantile=density_quantile, density_cutoff=cutoff,
            density_removed_vertices=int(remove.sum()), vertex_density=density,
            density_percentiles=(np.percentile(raw_density, [0, 5, 25, 50, 75, 95, 100]).tolist()
                                 if len(raw_density) else []),
        )
    mesh.translate(origin)
    return mesh


def _edge_counts(triangles):
    # The sign bit of each Open3D index is free. Keep the direction in the
    # low bit, and sort a single array of keys without permutation buffers.
    keys = np.empty((len(triangles), 3), dtype=np.uint64)
    for start in range(0, len(triangles), _FACE_BATCH):
        stop = start + _FACE_BATCH
        a = triangles[start:stop]
        b = a[:, (1, 2, 0)]
        keys[start:stop] = ((np.minimum(a, b).astype(np.uint64) << 32)
                            | (np.maximum(a, b).astype(np.uint64) << 1) | (a > b))
    keys = keys.ravel()
    keys.sort()
    groups = np.empty(len(keys) + 1, dtype=bool)
    groups[[0, -1]] = True
    groups[1:-1] = (keys[:-1] ^ keys[1:]) > 1
    one = keys[groups[:-1] & groups[1:]]
    multiple = np.count_nonzero(groups[:-3] & ~groups[1:-2] & ~groups[2:-1])
    lower, upper = (one >> 32).astype(np.int32), ((one >> 1) & 0x7fffffff).astype(np.int32)
    reversed_edge = (one & 1) != 0
    return np.column_stack((np.where(reversed_edge, upper, lower),
                            np.where(reversed_edge, lower, upper))), int(multiple)


def _deviation(mesh, source_points):
    sample = source_points[np.linspace(0, len(source_points) - 1, min(len(source_points), _DEVIATION_SAMPLES),
                                       dtype=np.intp)]
    sample = sample[np.isfinite(sample).all(axis=1)]
    if not len(sample):
        return {"deviation_samples": 0, "deviation_p95": None, "deviation_rmse": None}
    origin = mesh.get_center()
    scene = o3d.t.geometry.RaycastingScene(nthreads=4)
    scene.add_triangles(
        o3d.core.Tensor(np.asarray(mesh.vertices) - origin, dtype=o3d.core.Dtype.Float32),
        o3d.core.Tensor(np.asarray(mesh.triangles), dtype=o3d.core.Dtype.UInt32),
    )
    errors = scene.compute_distance(o3d.core.Tensor(sample - origin, dtype=o3d.core.Dtype.Float32),
                                    nthreads=4).numpy().astype(np.float64)
    return {"deviation_samples": len(errors), "deviation_p95": float(np.percentile(errors, 95)),
            "deviation_rmse": float(np.sqrt(np.mean(np.square(errors))))}


def _finish_mesh(mesh, source_points):
    vertices, triangles = _mesh_arrays(mesh)
    mesh.compute_vertex_normals()
    if _exceeds_diagnostic_budget(vertices, triangles):
        return {
            "vertices": len(vertices), "triangles": len(triangles),
            "diagnostics_skipped": "超出完整诊断预算 · 拓扑、偏差和自交未检查",
        }
    edges, non_manifold = _edge_counts(triangles)
    _, component_counts, _ = mesh.cluster_connected_triangles()
    component_triangles = sorted((int(count) for count in component_counts), reverse=True)
    vertex_manifold = mesh.is_vertex_manifold()
    intersects = mesh.is_self_intersecting() if len(triangles) <= _SELF_INTERSECTION_LIMIT else None
    closed_manifold = not len(edges) and non_manifold == 0 and vertex_manifold
    return {
        "vertices": len(mesh.vertices), "triangles": len(triangles), "boundary_edges": len(edges),
        "non_manifold_edges": non_manifold, "vertex_manifold": vertex_manifold,
        "components": len(component_triangles), "component_triangles": component_triangles,
        "self_intersecting": intersects,
        "watertight": (None if intersects is None else not intersects) if closed_manifold else False,
        **_deviation(mesh, source_points),
    }


def _exceeds_diagnostic_budget(vertices, triangles):
    return len(triangles) > _MAX_MESH_TRIANGLES or len(vertices) > 3 * _MAX_MESH_TRIANGLES


def _mesh_arrays(mesh):
    vertices, triangles = np.asarray(mesh.vertices), np.asarray(mesh.triangles)
    if not len(triangles) or not len(vertices):
        raise ValueError("网格没有可用的三角面。")
    if triangles.min() < 0 or triangles.max() >= len(vertices) or not np.isfinite(vertices).all():
        raise ValueError("网格包含无效的顶点或面索引。")
    return vertices, triangles


def _boundaries(mesh, *, edge_labels=None):
    vertices, triangles = _mesh_arrays(mesh)
    edges, _ = _edge_counts(triangles)
    return _boundary_components(vertices, edges, edge_labels=edge_labels), edges


def _boundary_components(vertices, edges, *, edge_labels=None):
    adjacent = {}
    for src, dst in edges.tolist():
        adjacent.setdefault(src, []).append(dst)
        adjacent.setdefault(dst, []).append(src)
    unvisited = set(adjacent)
    boundaries = []
    for start in sorted(adjacent):
        if start not in unvisited:
            continue
        pending = [start]
        component = []
        unvisited.remove(start)
        while pending:
            current = pending.pop()
            component.append(current)
            for neighbor in adjacent[current]:
                if neighbor in unvisited:
                    unvisited.remove(neighbor)
                    pending.append(neighbor)
        edge_count = sum(len(adjacent[point]) for point in component) // 2
        if edge_labels is not None:
            edge_labels.update((point, len(boundaries) + 1) for point in component)
        closed = len(component) >= 3 and all(len(adjacent[point]) == 2 for point in component)
        positions = vertices[component]
        loop = []
        if closed and edge_count <= _MAX_HOLE_EDGES:
            previous, current = start, min(adjacent[start])
            loop.append(start)
            while current != start:
                loop.append(current)
                following = next(neighbor for neighbor in adjacent[current] if neighbor != previous)
                previous, current = current, following
            diameter = float(np.linalg.norm(positions[:, None] - positions[None, :], axis=2).max())
        else:
            diameter = float(np.linalg.norm(np.ptp(positions, axis=0)))
        boundaries.append(({
            "id": len(boundaries) + 1, "edge_count": edge_count, "diameter": diameter, "closed": closed,
            "fillable": bool(loop), "diameter_is_upper_bound": not bool(loop),
            "center": positions.mean(axis=0).tolist(),
        }, loop))
    return boundaries


def list_mesh_boundaries(mesh):
    """Describe connected boundary edges, with IDs local to this mesh revision."""
    return [info for info, _ in _boundaries(mesh)[0]]


def mesh_boundary_view(mesh, *, session=False):
    """Return revision-local descriptors and indexed edges for the full mesh."""
    labels = {}
    boundaries, edges = _boundaries(mesh, edge_labels=labels)
    ids = np.asarray([labels[src] for src in edges[:, 0]], dtype=np.intp)
    return boundaries, edges, ids


def _cross_2d(first, second):
    return first[..., 0] * second[..., 1] - first[..., 1] * second[..., 0]


def _triangulate_loop(points, diagnostics=None):
    centered = points - points.mean(axis=0)
    _, _, axes = np.linalg.svd(centered, full_matrices=False)
    residual = float(np.abs(centered @ axes[2]).max())
    if diagnostics is not None:
        diagnostics["plane_residual"] = residual
    if residual > np.linalg.norm(np.ptp(points, axis=0)) * 0.05:
        raise ValueError("选定边界明显偏离平面，无法可靠补洞。")
    return _triangulate_projected(centered @ axes[:2].T)


def _triangulate_projected(projected):
    projected = projected.copy()
    area = _cross_2d(projected, np.roll(projected, -1, axis=0)).sum()
    tolerance = np.finfo(float).eps * 128 * np.square(projected).sum()
    for i, a in enumerate(projected):
        b = projected[(i + 1) % len(projected)]
        for j in range(i + 2, len(projected) - (i == 0)):
            c, d = projected[j], projected[(j + 1) % len(projected)]
            if (np.maximum(np.minimum(a, b), np.minimum(c, d))
                    > np.minimum(np.maximum(a, b), np.maximum(c, d))).any():
                continue
            sides = _cross_2d(b - a, np.array([c, d]) - a)
            reverse = _cross_2d(d - c, np.array([a, b]) - c)
            if sides.min() <= tolerance and sides.max() >= -tolerance and (
                    reverse.min() <= tolerance and reverse.max() >= -tolerance):
                raise ValueError("选定边界的平面投影存在自交，无法可靠补洞。")
    if abs(area) <= tolerance:
        raise ValueError("选定边界无法形成有面积的补面。")
    projected[:, 1] *= np.sign(area)
    remaining = list(range(len(projected)))
    faces = []
    while len(remaining) > 3:
        for index, current in enumerate(remaining):
            previous, following = remaining[index - 1], remaining[(index + 1) % len(remaining)]
            first, middle, last = projected[[previous, current, following]]
            if _cross_2d(middle - first, last - first) <= tolerance:
                continue
            others = projected[[point for point in remaining if point not in (previous, current, following)]]
            inside = ((_cross_2d(middle - first, others - first) >= -tolerance)
                      & (_cross_2d(last - middle, others - middle) >= -tolerance)
                      & (_cross_2d(first - last, others - last) >= -tolerance))
            if inside.any():
                continue
            faces.append([previous, current, following])
            remaining.pop(index)
            break
        else:
            raise ValueError("选定边界重叠或退化，无法可靠补洞。")
    first, middle, last = projected[remaining]
    if _cross_2d(middle - first, last - first) <= tolerance:
        raise ValueError("选定边界包含退化三角面，无法可靠补洞。")
    return np.array([*faces, remaining], dtype=np.intp)


def _check_cap_overlap(vertices, triangles, faces, loop):
    # Intersection checks ignore faces sharing vertices. Check the coplanar case
    # on the selected boundary separately, including caps across a flat sheet.
    cap_edges = {}
    loop_edges = set(zip(loop, loop[1:] + loop[:1]))
    for a, b, c in faces.tolist():
        for src, dst, third in ((a, b, c), (b, c, a), (c, a, b)):
            if (src, dst) in loop_edges:
                cap_edges[dst, src] = third
    adjacent_faces = np.concatenate([
        batch[np.count_nonzero(np.isin(batch, loop), axis=1) >= 2]
        for batch in (triangles[start:start + _FACE_BATCH] for start in range(0, len(triangles), _FACE_BATCH))
    ])
    for a, b, c in adjacent_faces.tolist():
        for src, dst, third in ((a, b, c), (b, c, a), (c, a, b)):
            cap_third = cap_edges.get((src, dst))
            if cap_third is None:
                continue
            edge = vertices[dst] - vertices[src]
            existing_side = np.cross(edge, vertices[third] - vertices[src])
            cap_side = np.cross(edge, vertices[cap_third] - vertices[src])
            lengths = np.linalg.norm(existing_side) * np.linalg.norm(cap_side)
            if third == cap_third or (lengths and np.dot(existing_side, cap_side) >= lengths * (1 - 1e-9)):
                raise ValueError("补面会与边界附近的现有三角面重叠。")


def _check_cap_intersections(vertices, triangles, faces, *, bounded=False):
    """Test only triangles whose bounding boxes can overlap the new patch."""
    patch = vertices[faces]
    patch_lower, patch_upper = patch.min(axis=(0, 1)), patch.max(axis=(0, 1))
    neighbors = []
    count = 0
    for start in range(0, len(triangles), _FACE_BATCH):
        batch = triangles[start:start + _FACE_BATCH]
        source = vertices[batch]
        mask = ((source.max(axis=1) >= patch_lower) & (source.min(axis=1) <= patch_upper)).all(axis=1)
        count += np.count_nonzero(mask)
        if bounded and count > 12_000:
            raise ValueError("孔周相交检测区域过密，超过单孔资源上限。")
        neighbors.append(batch[mask])
    nearby = np.concatenate(neighbors)
    local = np.concatenate((faces, nearby))
    indices, inverse = np.unique(local, return_inverse=True)
    region = o3d.geometry.TriangleMesh(
        o3d.utility.Vector3dVector(vertices[indices]),
        o3d.utility.Vector3iVector(inverse.reshape(-1, 3)),
    )
    pairs = np.asarray(region.get_self_intersecting_triangles())
    if np.any(pairs < len(faces)):
        raise ValueError("补面会与现有表面相交，或补片自身相交。")
    # Open3D skips pairs sharing an index. Test disconnected interiors after
    # trimming 0.01% toward each face centroid to clear contact at the seam.
    shared = np.isin(nearby, faces).any(axis=1)
    positions = np.concatenate((patch, vertices[nearby[shared]]))
    positions = positions - patch[0, 0]
    positions = positions + (positions.mean(axis=1, keepdims=True) - positions) * 1e-4
    region.vertices = o3d.utility.Vector3dVector(positions.reshape(-1, 3))
    region.triangles = o3d.utility.Vector3iVector(np.arange(positions.size // 3).reshape(-1, 3))
    pairs = np.asarray(region.get_self_intersecting_triangles()).reshape(-1, 2)
    # Patch triangles share a non-overlapping planar parameterization.
    if np.any((pairs < len(faces)).any(axis=1) & (pairs >= len(faces)).any(axis=1)):
        raise ValueError("补面会与接缝附近的表面相交。")


def _fill_boundary(mesh, parameters, *, mode=None, original_faces=None):
    boundary_id = _number(parameters, "boundary_id", None, 1, 3 * len(mesh.triangles), int)
    max_edges = (_MAX_HOLE_EDGES if mode else _number(parameters, "max_edges", 64, 3, _MAX_HOLE_EDGES, int))
    max_diameter = (np.inf if mode else _number(parameters, "max_diameter", None, np.finfo(float).tiny, np.inf))
    boundaries, edges = _boundaries(mesh)
    if boundary_id > len(boundaries):
        raise ValueError("选定的边界不存在，请重新选择。")
    info, loop = boundaries[boundary_id - 1]
    if not loop or info["edge_count"] > max_edges or info["diameter"] > max_diameter:
        raise ValueError("选定边界没有形成简单闭环，或超过补洞尺寸限制。")
    directed = set(map(tuple, edges[np.isin(edges, loop).all(axis=1)].tolist()))
    forward = [(src, dst) in directed for src, dst in zip(loop, loop[1:] + loop[:1])]
    if all(forward):
        loop.reverse()
    elif any(forward):
        raise ValueError("选定边界相邻面的绕序不一致，请先统一面方向。")
    ids = np.asarray(loop)
    vertices = np.asarray(mesh.vertices)
    triangles = np.asarray(mesh.triangles)
    added = None
    if mode:
        from .mesh_surface_patch import patch_neighborhood, curved_patch

        spacing, neighbors = patch_neighborhood(vertices, triangles[:original_faces], ids)
        info["local_spacing"] = spacing
        if info["diameter"] > spacing * 20:
            raise ValueError("选定孔的跨度相对周围网格过大，无法可靠补洞。")
    if mode == "curved":
        added, faces, fit_residual, rings = curved_patch(vertices, triangles[:original_faces], ids, neighbors,
                                                         spacing, _triangulate_projected)
        info.update(fit_residual=fit_residual, sample_rings=rings)
        vertices = np.concatenate((vertices, added))
    else:
        faces = ids[_triangulate_loop(vertices[ids], info)]
        if mode and info["plane_residual"] > spacing * 0.35:
            raise ValueError("孔边起伏相对局部点距过大，请尝试曲面补全。")
    _check_cap_overlap(vertices, triangles, faces, loop)
    _check_cap_intersections(vertices, triangles, faces, bounded=mode is not None)
    new_triangles = np.concatenate((triangles, faces), axis=0)
    _, before_non_manifold = _edge_counts(triangles)
    remaining_edges, after_non_manifold = _edge_counts(new_triangles)
    rim = np.asarray(loop, dtype=np.uint64)
    following = np.roll(rim, -1)
    seam = (np.minimum(rim, following) << 32) | np.maximum(rim, following)
    old_keys = (edges.min(axis=1).astype(np.uint64) << 32) | edges.max(axis=1).astype(np.uint64)
    expected = edges[~np.isin(old_keys, seam)]
    if after_non_manifold > before_non_manifold or not np.array_equal(expected, remaining_edges):
        raise ValueError("补面会破坏现有边界或产生非流形边。")
    if added is not None:
        colors = np.asarray(mesh.vertex_colors)
        mesh.vertices = o3d.utility.Vector3dVector(vertices)
        if len(colors) == len(vertices) - len(added):
            mesh.vertex_colors = o3d.utility.Vector3dVector(
                np.vstack((colors, np.broadcast_to(colors[ids].mean(axis=0), added.shape)))
            )
    mesh.triangles = o3d.utility.Vector3iVector(new_triangles)
    info.update(mode=mode or "planar", patch_triangles=len(faces), patch_intersections_checked=True)
    if mode:
        info["boundary_vertices"] = loop
    return info


def fill_mesh_patch(mesh, boundary_id, mode, *, original_faces=None):
    """Append one adaptive patch without modifying the supplied working mesh."""
    if mode not in ("planar", "curved"):
        raise ValueError("请选择平面或曲面补全。")
    result = o3d.geometry.TriangleMesh(mesh)
    info = _fill_boundary(result, {"boundary_id": boundary_id}, mode=mode, original_faces=original_faces)
    result.compute_vertex_normals()
    return result, info


def undo_mesh_patch(mesh, vertex_count, face_count):
    result = o3d.geometry.TriangleMesh(mesh)
    result.vertices = o3d.utility.Vector3dVector(np.asarray(mesh.vertices)[:vertex_count])
    result.triangles = o3d.utility.Vector3iVector(np.asarray(mesh.triangles)[:face_count])
    if mesh.has_vertex_colors():
        result.vertex_colors = o3d.utility.Vector3dVector(np.asarray(mesh.vertex_colors)[:vertex_count])
    result.compute_vertex_normals()
    return result


def edit_mesh(mesh, operation, parameters):
    """Apply one repair operation to a copy and report its quality."""
    source_vertices, source_triangles = _mesh_arrays(mesh)
    result = mesh if operation in ("smooth", "simplify") else o3d.geometry.TriangleMesh(mesh)
    details = {"operation": operation, "input_triangles": len(source_triangles)}
    if operation == "doctor":
        result.remove_duplicated_vertices()
        triangles = np.asarray(result.triangles)
        _, first = np.unique(np.sort(triangles, axis=1), axis=0, return_index=True)
        first.sort()
        faces = np.asarray(result.vertices)[triangles[first]]
        area_vectors = np.cross(faces[:, 1] - faces[:, 0], faces[:, 2] - faces[:, 0])
        keep = np.zeros(len(triangles), dtype=bool)
        keep[first[np.any(area_vectors != 0, axis=1)]] = True
        result.remove_triangles_by_mask(~keep)
        result.remove_unreferenced_vertices()
    elif operation == "fragments":
        minimum = _number(parameters, "min_triangles", 50, 1, np.iinfo(np.int32).max, int)
        labels, counts, _ = result.cluster_connected_triangles()
        remove = np.asarray(counts)[np.asarray(labels)] < minimum
        result.remove_triangles_by_mask(remove)
        result.remove_unreferenced_vertices()
        details["removed_components"] = int(np.count_nonzero(np.asarray(counts) < minimum))
    elif operation == "smooth":
        iterations = _number(parameters, "iterations", 5, 1, 30, int)
        result = result.filter_smooth_taubin(iterations, filter_scope=o3d.geometry.FilterScope.Vertex)
        # The native filter gives isolated vertices no averaging weight.
        referenced = np.zeros(len(source_vertices), dtype=bool)
        referenced[source_triangles] = True
        np.asarray(result.vertices)[~referenced] = source_vertices[~referenced]
    elif operation == "simplify":
        use_preset = parameters.get("interaction_preset") is True
        limit = np.iinfo(np.int32).max if use_preset else len(source_triangles)
        target = _number(parameters, "target_triangles", None, 1, limit, int)
        if target >= len(source_triangles):
            result = o3d.geometry.TriangleMesh(mesh)
            if use_preset:
                details["target_already_met"] = True
        elif use_preset:
            from src.project.geometry import decimate_interaction_mesh

            result = decimate_interaction_mesh(mesh, target)
            if not 0 < len(result.triangles) <= target:
                raise ValueError("减面未生成符合目标面数的网格，请调整目标后重试。")
            vertices, faces = _mesh_arrays(result)
            corners = vertices[faces]
            normal = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
            if not np.all(np.any(normal != 0, axis=1)) or len(np.unique(np.sort(faces, axis=1), axis=0)) != len(faces):
                raise ValueError("减面生成退化或重复三角面，请调整目标后重试。")
        else:
            result = mesh.simplify_quadric_decimation(target)
    elif operation == "fill":
        details["filled_boundary"] = _fill_boundary(result, parameters)
    else:
        raise ValueError(f"未知的网格编辑操作 {operation}。")
    details.update(_finish_mesh(result, source_vertices))
    details["removed_triangles"] = max(0, len(source_triangles) - details["triangles"])
    return result, details
