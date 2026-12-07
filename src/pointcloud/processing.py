"""Post-process legacy Open3D point clouds in their original coordinate units."""

from math import cos, isfinite, prod, radians
from operator import index

import numpy as np
import open3d as o3d
from scipy.spatial import cKDTree


PROCESS_POINT_LIMITS = {
    "deduplicate": None,
    "near_duplicates": None,
    "spacing_cleanup": None,
    "voxel": 35_000_000,
    "outliers": 8_000_000,
    "overlap": 4_000_000,
    "registered_density": None,
    "ghost_cleanup": None,
}
NATIVE_VOXEL_POINT_LIMIT = 2_000_000
VOXEL_OUTPUT_LIMIT = 2_000_000
POINT_BLOCK_SIZE = 250_000
OVERLAP_NEIGHBORS = 32
OVERLAP_BLOCK_SIZE = 8192


def process_cloud(cloud, operation, parameters):
    """Return a new cloud, count metrics, and sorted original removal indices.

    Voxel means have no one-to-one correspondence and return None for indices.
    Overlap requires verified registration, aligned source IDs and oriented normals.
    """
    if operation not in PROCESS_POINT_LIMITS:
        raise ValueError(f"不支持的点云处理操作：{operation}")
    points = np.asarray(cloud.points)
    count = len(points)
    if not count:
        raise ValueError("点云没有可处理的点")
    limit = PROCESS_POINT_LIMITS[operation]
    if limit is not None and count > limit:
        raise ValueError(f"当前操作最多处理 {limit:,} 个点，输入有 {count:,} 个点")
    for start in range(0, count, POINT_BLOCK_SIZE):
        if not np.isfinite(points[start:start + POINT_BLOCK_SIZE]).all():
            raise ValueError("点云含有非有限坐标，请先清理原始数据")

    details = {}
    removed_indices = None
    if operation == "voxel":
        size = _positive(parameters.get("size"), "体素大小")
        if count <= NATIVE_VOXEL_POINT_LIMIT:
            result = cloud.voxel_down_sample(size)
        else:
            result = _bounded_voxel(cloud, points, size)
    elif operation == "outliers":
        try:
            neighbors = index(parameters.get("neighbors"))
        except TypeError:
            raise ValueError("统计去噪邻域点数必须是整数") from None
        if not 2 <= neighbors <= count:
            raise ValueError(f"统计去噪邻域点数须至少为 2，且不能超过输入的 {count:,} 个点")
        ratio = _positive(parameters.get("std_ratio"), "标准差倍数")
        result, inliers = cloud.remove_statistical_outlier(neighbors, ratio)
        removed = np.ones(count, dtype=bool)
        removed[np.asarray(inliers, dtype=np.int64)] = False
        removed_indices = np.flatnonzero(removed)
    else:
        if operation == "deduplicate":
            removed, details = _exact_duplicates(cloud, points)
        elif operation == "near_duplicates":
            removed, details = _near_duplicates(cloud, points, parameters)
        elif operation == "spacing_cleanup":
            distance = _positive(parameters.get("min_spacing"), "单帧最小点距")
            removed, details = _near_duplicates(cloud, points, parameters, distance=distance)
        elif operation == "registered_density":
            removed, details = _registered_density(cloud, points, parameters)
        elif operation == "ghost_cleanup":
            from .ghost_cleanup import ghost_mask

            verified = parameters.get("registration_verified") is True
            removed, details = ghost_mask(
                points, max_gap=_positive(parameters.get("max_gap"), "最大层间距"),
                roi=parameters.get("roi", False), keep_layer=parameters.get("keep_layer", "auto"),
                labels=np.asarray(parameters["source_ids"]) if verified else None,
                normals=np.asarray(parameters["source_normals"]) if verified else None,
                cancel=parameters.get("cancel"), report=parameters.get("report"),
            )
        else:
            removed, details = _cross_source_duplicates(cloud, points, parameters)
        removed_indices = np.flatnonzero(removed)
        result = _select(cloud, ~removed)

    output_count = len(result.points)
    if not output_count:
        raise ValueError("当前参数会删除全部点，请调整参数后重试")
    return result, {
        "input_count": count,
        "output_count": output_count,
        "removed_count": count - output_count,
        **details,
    }, removed_indices


def _positive(value, label):
    try:
        positive = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label}须为有限正数") from None
    if not isfinite(positive) or positive <= 0:
        raise ValueError(f"{label}须为有限正数")
    return positive


def _near_duplicates(cloud, points, parameters, *, distance=None):
    ratio = _positive(parameters.get("spacing_ratio", .30), "局部间距比例")
    if ratio > .45:
        raise ValueError("局部间距比例不能超过 0.45")
    removed, details = _exact_duplicates(cloud, points)
    details["exact_removed"] = int(removed.sum())
    details["near_removed"] = 0
    rows = np.flatnonzero(~removed)
    if len(rows) < 9:
        return removed, details
    xyz = points[rows] if details["exact_removed"] else points
    tree = cKDTree(xyz)
    sample = np.linspace(0, len(xyz) - 1, min(len(xyz), 32768), dtype=np.intp)
    if distance is None:
        reference = float(np.median(tree.query(xyz[sample], k=[9], workers=4)[0]))
        details["reference_radius"] = reference
    else:
        nearest = tree.query(xyz[sample], k=[2], workers=4)[0]
        details["nearest_spacing_quantiles"] = np.quantile(nearest, [.05, .5, .95]).tolist()
        details["distance_candidates"] = 0

    def close_neighbor(distances):
        if distance is not None:
            # Leave the specified lower boundary intact despite floating-point rounding.
            return distances[:, 1] < distance * (1 - 1e-10)
        radius = distances[:, -1]
        bound = np.where(radius < reference * .85, ratio * reference, ratio * radius)
        return (distances[:, 1] < bound) & (distances[:, 1] < .8 * distances[:, 2])

    normals = np.asarray(cloud.normals) if cloud.has_normals() else None
    for start in range(0, len(xyz), 32_768):
        stop = min(start + 32_768, len(xyz))
        dist, neighbors = tree.query(xyz[start:stop], k=9, workers=4)
        a = np.arange(start, stop)
        b = neighbors[:, 1]
        candidates = (a < b) & close_neighbor(dist)
        if not candidates.any():
            continue
        a, b = a[candidates], b[candidates]
        other_dist, other = tree.query(xyz[b], k=9, workers=4)
        mutual = (other[:, 1] == a) & close_neighbor(other_dist)
        a, b = a[mutual], b[mutual]
        if distance is not None:
            details["distance_candidates"] += len(a)
        if not len(a):
            continue
        # Check both local tangent planes. Reject creases, narrow lines and offsets across sheets.
        delta = xyz[b] - xyz[a]
        length = np.linalg.norm(delta, axis=1)
        valid = np.ones(len(a), dtype=bool)
        if normals is not None:
            valid &= np.einsum("ij,ij->i", normals[rows[a]], normals[rows[b]]) > 0
        for local in (neighbors[candidates][mutual], other[mutual]):
            patch = xyz[local]
            patch -= patch.mean(axis=1, keepdims=True)
            values, axes = np.linalg.eigh(patch.transpose(0, 2, 1) @ patch)
            valid &= (values[:, 1] > .08 * values[:, 2]) & (values[:, 0] <= .06 * values[:, 1])
            valid &= abs(np.einsum("ij,ij->i", delta, axes[:, :, 0])) <= .35 * length
        removed[rows[b[valid]]] = True
        details["near_removed"] += int(valid.sum())
    return removed, details


def _attributes(cloud):
    return {
        name: np.asarray(getattr(cloud, name))
        for name in ("colors", "normals", "covariances")
        if getattr(cloud, f"has_{name}")()
    }


def _set_attribute(cloud, name, values):
    vector = o3d.utility.Matrix3dVector if name == "covariances" else o3d.utility.Vector3dVector
    setattr(cloud, name, vector(values))


def _select(cloud, keep):
    result = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(np.asarray(cloud.points)[keep]))
    for name, values in _attributes(cloud).items():
        _set_attribute(result, name, values[keep])
    return result


def _exact_duplicates(cloud, points):
    # Stable sorting keeps the first original row as representative, including signed zero.
    order = np.lexsort((points[:, 2], points[:, 1], points[:, 0]))
    removed = np.zeros(len(points), dtype=bool)
    attributes = _attributes(cloud)
    conflicts = {"colors": 0, "normals": 0, "covariances": 0}
    representative = 0
    for start in range(1, len(points), POINT_BLOCK_SIZE):
        stop = min(start + POINT_BLOCK_SIZE, len(points))
        sorted_points = points[order[start - 1:stop]]
        repeats = (sorted_points[1:] == sorted_points[:-1]).all(axis=1)
        removed[order[start:stop]] = repeats
        positions = np.arange(start, stop, dtype=np.intp)
        representatives = np.maximum.accumulate(np.where(repeats, representative, positions))
        representative = representatives[-1]
        if repeats.any():
            duplicates = order[start:stop][repeats]
            kept = order[representatives[repeats]]
            for name, values in attributes.items():
                source, retained = values[duplicates], values[kept]
                identical = (source == retained) | (np.isnan(source) & np.isnan(retained))
                conflicts[name] += int(np.count_nonzero(~identical.reshape(len(duplicates), -1).all(axis=1)))
    return removed, {
        "color_conflict_count": conflicts["colors"],
        "normal_conflict_count": conflicts["normals"],
        "covariance_conflict_count": conflicts["covariances"],
    }


def _bounded_voxel(cloud, points, size):
    # Share Open3D's minimum-minus-half-size anchor across every point block.
    origin = points.min(axis=0) - size * .5
    with np.errstate(over="ignore", invalid="ignore"):
        last = np.floor((points.max(axis=0) - origin) / size)
    if not np.isfinite(last).all() or prod(int(value) + 1 for value in last) > np.iinfo(np.int64).max:
        raise ValueError("体素大小过小，请增大体素大小后重试")
    dimensions = tuple(int(value) + 1 for value in last)
    attributes = {"points": points, **_attributes(cloud)}
    keys = np.empty(0, dtype=np.int64)
    weights = np.empty(0, dtype=np.float64)
    sums = {name: np.empty((0, prod(values.shape[1:]))) for name, values in attributes.items()}

    for start in range(0, len(points), POINT_BLOCK_SIZE):
        rows = slice(start, start + POINT_BLOCK_SIZE)
        cells = np.floor((points[rows] - origin) / size).astype(np.int64)
        block_keys = np.ravel_multi_index(cells.T, dimensions)
        keys, groups = np.unique(np.concatenate((keys, block_keys)), return_inverse=True)
        if len(keys) > VOXEL_OUTPUT_LIMIT:
            raise ValueError(f"体素结果超过 {VOXEL_OUTPUT_LIMIT:,} 个体素，请增大体素大小后重试")
        old_groups, block_groups = groups[:len(weights)], groups[len(weights):]
        weights = np.bincount(old_groups, weights, minlength=len(keys)) + np.bincount(
            block_groups, minlength=len(keys),
        )
        for name, values in attributes.items():
            block_values = values[rows].reshape(len(block_groups), -1)
            if name == "normals":
                block_values = np.where(np.isnan(block_values).any(axis=1)[:, None], 0, block_values)
            previous = sums[name]
            merged = np.empty((len(keys), block_values.shape[1]))
            for column in range(block_values.shape[1]):
                merged[:, column] = np.bincount(old_groups, previous[:, column], minlength=len(keys))
                merged[:, column] += np.bincount(block_groups, block_values[:, column], minlength=len(keys))
            sums[name] = merged

    result = o3d.geometry.PointCloud()
    for name, values in attributes.items():
        means = sums.pop(name)
        means /= weights[:, None]
        _set_attribute(result, name, means.reshape(len(keys), *values.shape[1:]))
    return result


def _registered_density(cloud, points, parameters):
    if parameters.get("registration_verified") is not True or not cloud.has_normals():
        raise ValueError("拼接共有区域减点需要已核验的帧位姿和逐点法线")
    labels = np.asarray(parameters.get("source_ids"))
    if labels.shape != (len(points),) or labels.dtype.kind not in "iu":
        raise ValueError("来源编号须与输入点一一对应")
    distance = _positive(parameters.get("distance"), "对应距离")
    offset = _positive(parameters.get("max_normal_offset"), "沿法线偏移")
    angle = _positive(parameters.get("normal_angle_degrees", 20), "法线夹角")
    if angle >= 90 or offset > distance:
        raise ValueError("法线夹角须小于 90°，沿法线偏移须小于或等于对应距离")
    minimum_alignment = cos(radians(angle))
    normals = np.asarray(cloud.normals)
    valid = np.isfinite(normals).all(axis=1)
    removed = np.zeros(len(points), dtype=bool)
    retained_frames = []
    per_frame = []
    for frame in np.unique(labels):
        rows = np.flatnonzero((labels == frame) & valid)
        for tree, support_normals, low, high in retained_frames:
            available = rows[~removed[rows]]
            xyz = points[available]
            available = available[((xyz >= low) & (xyz <= high)).all(axis=1)]
            for start in range(0, len(available), OVERLAP_BLOCK_SIZE):
                batch = available[start:start + OVERLAP_BLOCK_SIZE]
                covered = _covered_surface(points[batch], normals[batch], tree, support_normals,
                                           distance, offset, minimum_alignment)
                removed[batch[covered]] = True
        kept = rows[~removed[rows]]
        if len(kept) >= 3:
            xyz = points[kept]
            retained_frames.append((cKDTree(xyz), normals[kept],
                                    xyz.min(axis=0) - distance, xyz.max(axis=0) + distance))
        total = int(np.count_nonzero(labels == frame))
        reduced = int(np.count_nonzero(removed[rows]))
        per_frame.append({"frame_index": int(frame), "input_count": total, "removed_count": reduced,
                          "supported_ratio": reduced / total})
    return removed, {"supported_overlap_ratio": float(removed.mean()), "frame_overlap": per_frame}


def _covered_surface(points, normals, tree, support_normals, distance, offset, minimum_alignment):
    distances, indices = tree.query(points, k=min(16, tree.n), distance_upper_bound=distance, workers=4)
    present = indices < tree.n
    indices = np.minimum(indices, tree.n - 1)
    neighbors = support_normals[indices]
    deltas = tree.data[indices] - points[:, None, :]
    local_offset = np.einsum("ij,ikj->ik", normals, deltas)
    support_offset = np.einsum("ikj,ikj->ik", neighbors, deltas)
    alignment = np.einsum("ij,ikj->ik", normals, neighbors)
    usable = (present & (alignment >= minimum_alignment) & (abs(local_offset) <= offset)
              & (abs(support_offset) <= offset) & (distances > 1e-10))
    # Support must surround the candidate in its tangent plane, including near coverage boundaries.
    axis = np.eye(3)[np.argmin(abs(normals), axis=1)]
    tangent = np.cross(normals, axis)
    bitangent = np.cross(normals, tangent)
    x = np.einsum("ij,ikj->ik", tangent, deltas)
    y = np.einsum("ij,ikj->ik", bitangent, deltas)
    usable &= np.hypot(x, y) > 1e-10
    angles = np.sort(np.where(usable, np.arctan2(y, x), np.inf), axis=1)
    counts = usable.sum(axis=1)
    # Replace the tail with the wraparound angle before comparing angular gaps.
    first = np.where(counts > 0, angles[:, 0], 0.0)
    wrapped = np.where(np.isfinite(angles), angles, first[:, None] + 2 * np.pi)
    wrapped = np.column_stack((wrapped, first + 2 * np.pi))
    return (counts >= 3) & (np.diff(wrapped, axis=1).max(axis=1) < np.pi - .03)


def _cross_source_duplicates(cloud, points, parameters):
    if parameters.get("registration_verified") is not True:
        raise ValueError("同面重叠清理需要已验证的帧位姿")
    labels = np.asarray(parameters.get("source_ids"))
    if labels.shape != (len(points),) or labels.dtype.kind not in "iu" or (labels == labels[0]).all():
        raise ValueError("同面重叠清理需要至少两帧且与点一一对应的来源编号")
    if not cloud.has_normals():
        raise ValueError("同面重叠清理需要方向可信的逐点法线")
    distance = _positive(parameters.get("distance"), "对应距离")
    angle = _positive(parameters.get("normal_angle_degrees", 20), "法线夹角")
    offset = _positive(parameters.get("max_normal_offset", distance / 4), "沿法线偏移")
    if angle >= 90 or offset > distance:
        raise ValueError("法线夹角须小于 90°，沿法线偏移须小于或等于对应距离")
    minimum_alignment = cos(radians(angle))
    search_radius = np.nextafter(distance, np.inf)
    quality = parameters.get("quality")
    if quality is not None:
        quality = np.asarray(quality, dtype=np.float64)
        if quality.shape != (len(points),) or not np.isfinite(quality).all():
            raise ValueError("点质量须为与点一一对应的有限数值")

    raw_normals = np.asarray(cloud.normals)
    lengths = np.linalg.norm(raw_normals, axis=1)
    valid_normals = np.isfinite(lengths) & (lengths > 0)
    normals = np.zeros_like(raw_normals)
    np.divide(raw_normals, lengths[:, None], out=normals, where=valid_normals[:, None])
    tree = cKDTree(points)
    count = len(points)
    nearest = np.full(count, count, dtype=np.intp)
    metrics = dict.fromkeys(("protected_opposite_normal_count", "protected_normal_offset_count",
                             "protected_invalid_normal_count", "protected_ambiguous_count"), 0)

    for start in range(0, count, OVERLAP_BLOCK_SIZE):
        rows = slice(start, min(start + OVERLAP_BLOCK_SIZE, count))
        distances, indices = tree.query(points[rows], k=OVERLAP_NEIGHBORS + 1,
                                        distance_upper_bound=search_radius)
        dense = indices[:, -1] < count
        present = indices < count
        safe_indices = np.minimum(indices, count - 1)
        cross_source = present & (labels[rows, None] != labels[safe_indices])
        valid = valid_normals[rows, None] & valid_normals[safe_indices]
        other_normals = normals[safe_indices]
        alignment = np.einsum("ij,ikj->ik", normals[rows], other_normals)
        differences = points[safe_indices] - points[rows, None, :]
        local_offset = np.abs(np.einsum("ij,ikj->ik", normals[rows], differences))
        other_offset = np.abs(np.einsum("ikj,ikj->ik", other_normals, differences))
        invalid = (cross_source & ~valid).any(axis=1)
        opposed = (cross_source & valid & (alignment <= 0)).any(axis=1)
        divergent = (cross_source & valid & (alignment > 0) & (alignment < minimum_alignment)).any(axis=1)
        displaced = (cross_source & valid & (alignment >= minimum_alignment) &
                     (np.maximum(local_offset, other_offset) > offset)).any(axis=1)
        metrics["protected_invalid_normal_count"] += int(invalid.sum())
        metrics["protected_opposite_normal_count"] += int(opposed.sum())
        metrics["protected_normal_offset_count"] += int(displaced.sum())
        metrics["protected_ambiguous_count"] += int((dense | divergent).sum())
        eligible = ~(dense | invalid | opposed | divergent | displaced)
        closest = np.min(np.where(cross_source, distances, np.inf), axis=1)
        # Resolve equal-distance ties using the original input order.
        nearest[rows] = np.min(np.where(cross_source & eligible[:, None] &
                                      (distances == closest[:, None]), indices, count), axis=1)

    # Require a reciprocal pair to prevent chain removals or several samples collapsing to one.
    left = np.flatnonzero(nearest < count)
    right = nearest[left]
    pairs = (nearest[right] == left) & (left < right)
    left, right = left[pairs], right[pairs]
    removed = np.zeros(count, dtype=bool)
    if quality is not None:
        right = np.where(quality[right] > quality[left], left, right)
    removed[right] = True
    return removed, metrics
