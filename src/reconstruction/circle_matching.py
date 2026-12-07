# Adapted from MCC circle_geometry_match/core/matching.py and manual_registration.py (f7d660f).
"""Shape-matcher registry: triangle seeds, one-to-one 3D consensus, no scale fitting."""

from dataclasses import dataclass
from itertools import combinations, permutations
import numpy as np
from scipy.spatial import cKDTree
from scipy.optimize import linear_sum_assignment


def landmark_transform(reference, moving):
    a, b = np.asarray(reference, float), np.asarray(moving, float)
    if a.shape != b.shape or a.ndim != 2 or a.shape[1] != 3 or len(a) < 3:
        raise ValueError("请按相同顺序选取至少3对共有点")
    if not np.isfinite(a).all() or not np.isfinite(b).all():
        raise ValueError("共有点包含无效坐标")
    ac, bc = a - a.mean(0), b - b.mean(0)
    for points in (ac, bc):
        singular = np.linalg.svd(points, compute_uv=False)
        if singular[0] < 1e-8 or singular[1] < singular[0] * 1e-4:
            raise ValueError("共有点重复或近似共线，请选取分散且不共线的点")
    u, _, vt = np.linalg.svd(bc.T @ ac)
    rotation = vt.T @ u.T
    if np.linalg.det(rotation) < 0:
        vt[-1] *= -1
        rotation = vt.T @ u.T
    transform = np.eye(4)
    transform[:3, :3] = rotation
    transform[:3, 3] = a.mean(0) - rotation @ b.mean(0)
    residual = b @ rotation.T + transform[:3, 3] - a
    return transform, float(np.sqrt(np.mean(np.sum(residual**2, axis=1))))


@dataclass(frozen=True)
class MatchParameters:
    edge_tolerance: float = 1.0
    relative_tolerance: float = 0.01
    point_tolerance: float = 2.0
    min_matches: int = 3
    min_edge: float = 5.0
    max_hypotheses: int = 5000
    same_camera_side: bool = False

    def validate(self):
        values = [
            self.edge_tolerance,
            self.relative_tolerance,
            self.point_tolerance,
            self.min_edge,
        ]
        if (
            not np.isfinite(values).all()
            or not 0.001 <= self.edge_tolerance <= 100
            or not 0 <= self.relative_tolerance <= 0.1
        ):
            raise ValueError("三角形边长容差无效")
        if (
            not 0.001 <= self.point_tolerance <= 100
            or not 0.001 <= self.min_edge <= 10000
        ):
            raise ValueError("匹配距离或最短边无效")
        if not 3 <= self.min_matches <= 24 or not 1 <= self.max_hypotheses <= 50000:
            raise ValueError("最少匹配数或候选上限无效")


def _triangles(points, params):
    rows = []
    descriptors = []
    for ids in combinations(range(len(points)), 3):
        tri = points[list(ids)]
        edges = np.linalg.norm(tri[[0, 0, 1]] - tri[[1, 2, 2]], axis=1)
        if edges.min() < params.min_edge:
            continue
        if (
            np.linalg.norm(np.cross(tri[1] - tri[0], tri[2] - tri[0]))
            / (edges.max() ** 2)
            < 0.03
        ):
            continue
        rows.append(ids)
        descriptors.append(np.sort(edges))
    return rows, np.asarray(descriptors)


def _pairs(reference, moving, transform, tolerance):
    transformed = moving @ transform[:3, :3].T + transform[:3, 3]
    # At most24 centres: enforce an optimal one-to-one assignment with dummy misses.
    distances = np.linalg.norm(transformed[:, None, :] - reference[None, :, :], axis=2)
    cost = np.where(distances <= tolerance, distances / (tolerance * 100), 1e6)
    cost = np.c_[cost, np.ones((len(moving), len(moving)))]
    mi, ri = linear_sum_assignment(cost)
    valid = ri < len(reference)
    mi, ri = mi[valid], ri[valid]
    return np.column_stack((ri, mi)).astype(int)


def has_marker_triangle(points, params):
    return (
        3 <= len(points) <= 24
        and not cKDTree(points).query_pairs(1e-6)
        and bool(_triangles(points, params)[0])
    )


def _opposite_camera_side(reference, transform, tolerance):
    """Detect a planar match that places the two camera origins on opposite sides."""
    center = reference.mean(axis=0)
    centered = reference - center
    _, _, axes = np.linalg.svd(centered, full_matrices=False)
    normal = axes[-1]
    if np.max(np.abs(centered @ normal)) > tolerance:
        return False
    reference_distance = -center @ normal
    moving_distance = (transform[:3, 3] - center) @ normal
    return (
        min(abs(reference_distance), abs(moving_distance)) > tolerance
        and reference_distance * moving_distance < 0
    )


def match_triangles(reference, moving, params=MatchParameters()):
    params.validate()
    reference = np.asarray(reference, float)
    moving = np.asarray(moving, float)
    for points in (reference, moving):
        if (
            points.ndim != 2
            or points.shape[1] != 3
            or not 3 <= len(points) <= 24
            or not np.isfinite(points).all()
        ):
            raise ValueError("每帧需要3–24个具有有效3D的圆心")
        distances = (
            np.linalg.norm(points[:, None, :] - points[None, :, :], axis=2)
            + np.eye(len(points)) * 1e20
        )
        if distances.min() < 1e-6:
            raise ValueError("圆心重复，不能匹配")
    rt, rd = _triangles(reference, params)
    mt, md = _triangles(moving, params)
    if not rt or not mt:
        raise ValueError("没有有效三角形：圆心过近、近共线或分布退化")
    tree = cKDTree(rd)
    candidates = {}
    hypotheses = 0
    rejected_view_count = 0
    for moving_ids, descriptor in zip(mt, md):
        tolerance = params.edge_tolerance + params.relative_tolerance * descriptor.max()
        for index in tree.query_ball_point(descriptor, np.sqrt(3) * tolerance):
            if np.any(np.abs(rd[index] - descriptor) > tolerance):
                continue
            a = reference[list(rt[index])]
            a_edges = np.linalg.norm(a[:, None, :] - a[None, :, :], axis=2)
            for ordered in permutations(moving_ids):
                b = moving[list(ordered)]
                if (
                    np.max(
                        np.abs(
                            a_edges
                            - np.linalg.norm(b[:, None, :] - b[None, :, :], axis=2)
                        )
                    )
                    > tolerance
                ):
                    continue
                hypotheses += 1
                if hypotheses > params.max_hypotheses:
                    raise ValueError(
                        "三角形候选过多，无法完成歧义检查；请减少圆点或收紧边长容差"
                    )
                transform, _ = landmark_transform(a, b)
                pairs = _pairs(reference, moving, transform, params.point_tolerance)
                if len(pairs) < params.min_matches:
                    continue
                try:
                    transform, rms = landmark_transform(
                        reference[pairs[:, 0]], moving[pairs[:, 1]]
                    )
                    pairs = _pairs(reference, moving, transform, params.point_tolerance)
                    if len(pairs) < params.min_matches:
                        continue
                    transform, rms = landmark_transform(
                        reference[pairs[:, 0]], moving[pairs[:, 1]]
                    )
                except ValueError:
                    continue
                errors = np.linalg.norm(
                    moving[pairs[:, 1]] @ transform[:3, :3].T
                    + transform[:3, 3]
                    - reference[pairs[:, 0]],
                    axis=1,
                )
                if errors.max() > params.point_tolerance:
                    continue
                if params.same_camera_side and _opposite_camera_side(
                    reference[pairs[:, 0]], transform, params.point_tolerance
                ):
                    rejected_view_count = max(rejected_view_count, len(pairs))
                    continue
                key = tuple(map(tuple, pairs.tolist()))
                old = candidates.get(key)
                if old is None or rms < old["rms"]:
                    candidates[key] = dict(
                        transform=transform, pairs=pairs, rms=rms, errors=errors
                    )
    ranked = sorted(
        candidates.values(), key=lambda result: (-len(result["pairs"]), result["rms"])
    )
    if rejected_view_count and (
        not ranked or rejected_view_count > len(ranked[0]["pairs"])
    ):
        raise ValueError("圆点配准会将相机翻到靶板背面，无法确认正确朝向")
    if not ranked:
        raise ValueError("没有足够一致的圆心匹配，请检查共同圆点、单位和容差")
    best = ranked[0]
    if any(
        len(other["pairs"]) == len(best["pairs"])
        and other["rms"] <= max(best["rms"] + 0.1, best["rms"] * 1.2)
        for other in ranked[1:]
    ):
        raise ValueError(
            "存在多个同等可信匹配（等边/等腰三角形或重复图案）；请增加不对称圆点，不能唯一确定拼接"
        )
    return best
