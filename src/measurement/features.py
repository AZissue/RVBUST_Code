"""Feature measurements on double-precision coordinates expressed in millimetres."""

from itertools import combinations

import numpy as np


PLANE_TOLERANCE_MM = 0.15
MIN_INLIERS = 30
MIN_INLIER_FRACTION = 0.70
PARALLEL_LIMIT_DEG = 1.0
CIRCLE_MIN_COVERAGE_DEG = 180.0


def _points(values, minimum):
    points = np.asarray(values, dtype=np.float64)
    if points.ndim != 2 or points.shape[1] != 3 or len(points) < minimum:
        raise ValueError(f"选区至少需要 {minimum} 个三维点。")
    if not np.isfinite(points).all():
        raise ValueError("测量选区包含无效坐标。")
    return points


def measure_distance(values):
    points = _points(values, 2)
    if len(points) != 2:
        raise ValueError("请选择两个不同的点。")
    delta = points[1] - points[0]
    distance = np.linalg.norm(delta)
    if not distance:
        raise ValueError("请选择两个不同的点。")
    return {"distance_mm": float(distance), "delta_mm": delta.tolist(), "points_mm": points.tolist()}


def _ransac_plane(points, tolerance):
    rng = np.random.default_rng(42)
    sample = points if len(points) <= 8192 else points[rng.choice(len(points), 8192, replace=False)]
    triplets = (
        np.asarray(list(combinations(range(len(sample)), 3)))
        if len(sample) < 8 else rng.integers(len(sample), size=(128, 3))
    )
    candidates = sample[triplets]
    normals = np.cross(candidates[:, 1] - candidates[:, 0], candidates[:, 2] - candidates[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    valid = lengths > 1e-12
    if not valid.any():
        return np.zeros(len(points), dtype=bool)
    normals = normals[valid] / lengths[valid, None]
    centers = candidates[valid, 0]
    offsets = np.einsum("ij,ij->i", normals, centers)
    count = -1
    for normal, offset in zip(normals, offsets):
        distances = np.abs(np.einsum("ij,j->i", sample, normal) - offset)
        score = np.count_nonzero(distances <= tolerance)
        if score > count:
            count, best_normal, best_offset = score, normal, offset
    return np.abs(np.einsum("ij,j->i", points, best_normal) - best_offset) <= tolerance


def _plane_basis(points):
    center = points.mean(axis=0)
    centered = points - center
    eigenvalues, vectors = np.linalg.eigh(centered.T @ centered / len(points))
    normal = vectors[:, 0]
    if normal[np.argmax(np.abs(normal))] < 0:
        normal = -normal
    return center, normal, np.sqrt(np.maximum(eigenvalues, 0))


def _fit_plane(points, tolerance):
    origin = points.mean(axis=0)
    local = points - origin
    mask = _ransac_plane(local, tolerance)
    if mask.sum() < max(MIN_INLIERS, MIN_INLIER_FRACTION * len(points)):
        raise ValueError("选区无法拟合单一平面，请缩小选区或使用深度门控。")
    center, normal, _ = _plane_basis(local[mask])
    distance = np.einsum("ij,j->i", local - center, normal)
    mask = np.abs(distance) <= tolerance
    if mask.sum() < max(MIN_INLIERS, MIN_INLIER_FRACTION * len(points)):
        raise ValueError("平面内点不足，请重新选择单一表面。")
    other = local[~mask]
    minimum_other = max(MIN_INLIERS, int(np.ceil(0.20 * len(points))))
    if len(other) >= minimum_other:
        secondary = _ransac_plane(other, tolerance)
        if secondary.sum() >= minimum_other:
            other_center, other_normal, other_spread = _plane_basis(other[secondary])
            different = abs(np.dot(other_center - center, normal)) > 2 * tolerance
            different |= abs(np.dot(other_normal, normal)) < np.cos(np.deg2rad(PARALLEL_LIMIT_DEG))
            if different and other_spread[1] > tolerance:
                raise ValueError("选区包含多个可信平面，请缩小选区或使用深度门控。")

    inliers = local[mask]
    center, normal, spread = _plane_basis(inliers)
    if spread[1] < tolerance or spread[1] / spread[2] < 0.01:
        raise ValueError("平面选区跨度不足或近似共线。")
    residuals = np.einsum("ij,j->i", inliers - center, normal)
    rms = np.sqrt(np.mean(residuals ** 2))
    if rms > 0.8 * tolerance:
        raise ValueError("平面拟合残差过大，请重新选择干净表面。")
    return {
        "center_mm": (center + origin).tolist(), "normal": normal.tolist(),
        "rms_mm": float(rms), "inlier_count": len(inliers), "point_count": len(points),
        "inlier_fraction": len(inliers) / len(points),
        "bounds_mm": [(inliers.min(axis=0) + origin).tolist(), (inliers.max(axis=0) + origin).tolist()],
    }, mask


def fit_plane(values, *, tolerance=PLANE_TOLERANCE_MM):
    return _fit_plane(_points(values, MIN_INLIERS), tolerance)[0]


def measure_plane_pair(reference, target):
    a, b = (np.asarray(feature["center_mm"]) for feature in (reference, target))
    na, nb = (np.asarray(feature["normal"]) for feature in (reference, target))
    if np.dot(na, nb) < 0:
        nb = -nb
    cross = np.cross(na, nb)
    sine = np.linalg.norm(cross)
    angle = float(np.rad2deg(np.arctan2(sine, np.dot(na, nb))))
    result = {"angle_deg": angle, "planes": [reference, target], "step_mm": None, "line": None}
    if angle <= PARALLEL_LIMIT_DEG + 1e-10:
        common = na + nb
        result["step_mm"] = abs(float(np.dot(b - a, common / np.linalg.norm(common))))
        return result

    midpoint = a + (b - a) / 2
    directions = np.vstack((na, nb))
    offsets = [np.dot(na, a - midpoint), np.dot(nb, b - midpoint)]
    anchor = midpoint + np.linalg.lstsq(directions, offsets, rcond=None)[0]
    direction = cross / sine
    bounds = np.asarray([feature["bounds_mm"] for feature in (reference, target)])
    margin = 2 * PLANE_TOLERANCE_MM
    intervals = []
    for lower, upper in bounds:
        stationary = np.abs(direction) < 1e-10
        if np.any((anchor[stationary] < lower[stationary] - margin)
                  | (anchor[stationary] > upper[stationary] + margin)):
            break
        projected = (np.vstack((lower, upper))[:, ~stationary] - anchor[~stationary]) / direction[~stationary]
        intervals.append((projected.min(axis=0).max(), projected.max(axis=0).min()))
    start = max((interval[0] for interval in intervals), default=0)
    end = min((interval[1] for interval in intervals), default=0)
    extrapolated = len(intervals) != 2 or end <= start
    if extrapolated:
        extent = max(float(np.linalg.norm(bounds[:, 1] - bounds[:, 0], axis=1).min()) / 4, 0.1)
        start, end = -extent, extent
    result["line"] = {
        "origin_mm": anchor.tolist(), "direction": direction.tolist(),
        "segment_mm": [(anchor + direction * start).tolist(), (anchor + direction * end).tolist()],
        "extrapolated": extrapolated,
    }
    return result


def _circle_parameters(xy):
    from scipy.optimize import least_squares

    rng = np.random.default_rng(42)
    fit_xy = xy if len(xy) <= 8192 else xy[rng.choice(len(xy), 8192, replace=False)]
    circle_x, circle_y, constant = np.linalg.lstsq(
        np.column_stack((2 * fit_xy, np.ones(len(fit_xy)))), np.sum(fit_xy ** 2, axis=1), rcond=None,
    )[0]
    radius_squared = constant + circle_x ** 2 + circle_y ** 2
    if radius_squared <= 0:
        return None
    fit = least_squares(
        _radial_residuals, [circle_x, circle_y, np.sqrt(radius_squared)], args=(fit_xy,),
        bounds=([-np.inf, -np.inf, 1e-6], np.inf), loss="soft_l1", f_scale=PLANE_TOLERANCE_MM,
        max_nfev=100,
    )
    return fit.x if fit.success else None


def _radial_residuals(parameters, points):
    return np.linalg.norm(points - parameters[:2], axis=1) - parameters[2]


def _circle_coverage(points, center):
    x, y = (points - center).T
    angles = np.sort(np.arctan2(y, x))
    return 360 - np.rad2deg(np.diff(angles, append=angles[0] + 2 * np.pi).max())


def fit_rim_circle(values):
    points = _points(values, MIN_INLIERS)
    plane, mask = _fit_plane(points, PLANE_TOLERANCE_MM)
    origin = np.asarray(plane["center_mm"])
    normal = np.asarray(plane["normal"])
    u = np.cross(normal, np.eye(3)[np.argmin(np.abs(normal))])
    u /= np.linalg.norm(u)
    v = np.cross(normal, u)
    xy = (points[mask] - origin) @ np.column_stack((u, v))
    fit = _circle_parameters(xy)
    if fit is None:
        raise ValueError("选区无法拟合孔口圆。")
    residuals = _radial_residuals(fit, xy)
    clean = np.abs(residuals) <= PLANE_TOLERANCE_MM
    minimum = max(MIN_INLIERS, MIN_INLIER_FRACTION * len(points))
    if clean.sum() < minimum:
        raise ValueError("选区未形成单一孔口圆，请缩小到同一孔口边缘。")

    if not clean.all():
        refined = _circle_parameters(xy[clean])
        if refined is not None:
            refined_residuals = _radial_residuals(refined, xy)
            refined_mask = np.abs(refined_residuals) <= PLANE_TOLERANCE_MM
            if refined_mask.sum() >= minimum:
                fit, residuals, clean = refined, refined_residuals, refined_mask

    others = xy[~clean]
    minimum_other = max(MIN_INLIERS, int(np.ceil(0.20 * len(points))))
    if len(others) >= minimum_other:
        alternate = _circle_parameters(others)
        if alternate is not None:
            supported = np.abs(_radial_residuals(alternate, others)) <= PLANE_TOLERANCE_MM
            if supported.sum() >= minimum_other and _circle_coverage(others[supported], alternate[:2]) >= CIRCLE_MIN_COVERAGE_DEG:
                raise ValueError("选区包含多个可能的圆环，请重选孔口边缘。")
    coverage = _circle_coverage(xy[clean], fit[:2])
    if coverage < CIRCLE_MIN_COVERAGE_DEG:
        raise ValueError("孔口圆弧覆盖不足 180°。")
    center = origin + fit[0] * u + fit[1] * v
    return {
        "center_mm": center.tolist(), "normal": normal.tolist(), "basis": [u.tolist(), v.tolist()],
        "diameter_mm": float(2 * fit[2]), "coverage_deg": float(coverage),
        "rms_mm": float(np.sqrt(np.mean(residuals[clean] ** 2))),
        "inlier_count": int(clean.sum()), "point_count": len(points), "plane": plane,
    }
