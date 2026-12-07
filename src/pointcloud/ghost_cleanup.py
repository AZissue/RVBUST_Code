"""Conservative selection of original measurements from overlapping point bands."""

import numpy as np
from scipy.spatial import cKDTree


def ghost_mask(points, *, max_gap, roi, keep_layer, labels=None, normals=None, cancel=None, report=None):
    if keep_layer not in ("auto", "positive", "negative"):
        raise ValueError("请选择保留层。")
    if labels is None and (not roi or keep_layer == "auto"):
        raise ValueError("来源无法核验。请裁剪单个局部区域，并明确选择保留层。")
    if labels is not None and (labels.shape != (len(points),) or normals.shape != points.shape):
        raise ValueError("来源编号或原始帧法线与点云不一致。")
    if roi and len(points) > 150_000:
        raise ValueError("当前裁剪区域超过 150,000 点，请缩小至一处双层点带。")
    removed = np.zeros(len(points), dtype=bool)
    anchors = [] if not roi else None
    protected = regions = 0
    gaps = []
    section = {}
    if roi:
        windows = ((np.arange(len(points)), None),)
    else:
        # Offset windows give adjacent blocks overlapping evidence. Only the
        # core of the unshifted window owns a point.
        windows = _windows(points, max_gap * 14)
    for visited, (rows, owned) in enumerate(windows, 1):
        if cancel is not None and cancel():
            raise ValueError("已取消点云去重影。")
        if report is not None and visited % 32 == 0:
            report(f"正在核对双层和测点覆盖 · 已检查 {visited:,} 个窗口")
        if not 24 <= len(rows) <= 150_000:
            protected += 1
            continue
        fit = _bands(points[rows], max_gap)
        if fit is None:
            protected += 1
            continue
        lateral, bands, direction, gap = fit
        keep = None
        if labels is not None:
            keep = _source_layer(labels[rows], normals[rows], bands, direction)
            if keep is not None and owned is not None:
                half = lateral[:, 1] < np.median(lateral[:, 1])
                for region in (half, ~half):
                    local = tuple(band & region for band in bands)
                    if min(band.sum() for band in local) < 8 or (
                        _source_layer(labels[rows], normals[rows], local, direction) != keep
                    ):
                        keep = None
                        break
        elif keep_layer in ("negative", "positive"):
            keep = int(keep_layer == "positive")
        if keep is None:
            protected += 1
            continue
        lower, upper = bands
        matches = [cKDTree(lateral[band]).query(lateral[other], k=1)
                   for band, other in ((lower, upper), (upper, lower))]
        reference = lateral[bands[keep]]
        spacing = np.median(cKDTree(reference).query(reference, k=2)[0][:, 1])
        if spacing <= 0 or max(np.median(distances) for distances, _ in matches) > .48 * spacing:
            protected += 1
            continue
        take = np.flatnonzero(bands[1 - keep])
        distances, neighbors = matches[keep]
        eligible = distances <= .65 * spacing
        if owned is not None:
            eligible &= owned[take]
        chosen = rows[take[eligible]]
        removed[chosen] = True
        if len(chosen):
            if anchors is not None:
                anchors.append((chosen, rows[np.flatnonzero(bands[keep])[neighbors[eligible]]]))
            regions += 1
            gaps.append(gap)
            section = {"ghost_center": points[rows].mean(axis=0).tolist(),
                       "ghost_axis": direction.tolist(),
                       "ghost_layer_counts": [int(band.sum()) for band in bands],
                       "ghost_retained_side": "正侧" if keep else "负侧"}
    # Support must survive every overlapping window's decision.
    if anchors:
        proposed = removed.copy()
        for rows, support in anchors:
            if cancel is not None and cancel():
                raise ValueError("已取消点云去重影。")
            removed[rows[proposed[support]]] = False
    if report is not None:
        report(f"双层区域 {regions:,} 处 · 拟删 {np.count_nonzero(removed):,} 点")
    metrics = {"ghost_regions": regions, "ghost_protected": protected,
               "ghost_gap": float(np.median(gaps)) if gaps else None}
    if roi and gaps:
        metrics.update(section)
    if labels is not None:
        metrics["ghost_removed_by_frame"] = {str(int(key)): int(value) for key, value in zip(
            *np.unique(labels[removed], return_counts=True))}
    return removed, metrics


def _windows(points, width):
    tree = cKDTree(points)
    origin = points.min(axis=0)
    # Keep only occupied tiles, indexing without a dense volume.
    cells = np.floor((points - origin) / width).astype(np.int32)
    for cell in np.unique(cells, axis=0):
        center = origin + (cell + .5) * width
        rows = np.asarray(tree.query_ball_point(center, width * .8, p=np.inf), dtype=np.intp)
        owned = (cells[rows] == cell).all(axis=1)
        yield rows, owned


def _bands(points, max_gap):
    centered = points - points.mean(axis=0)
    variances, axes = np.linalg.eigh(centered.T @ centered / len(points))
    if variances[1] <= max_gap ** 2 or variances[0] > .12 * variances[1]:
        return None
    normal = axes[:, 0]
    if normal[np.argmax(abs(normal))] < 0:
        normal = -normal
    xy, heights = centered @ axes[:, 1:], centered @ normal
    # Separate compact bands by their inter-cluster gap, then remove a shared
    # small tilt using both bands' plane fits.
    low, high = np.quantile(heights, [.25, .75])
    for _ in range(5):
        first = heights < (low + high) / 2
        if min(first.sum(), (~first).sum()) < max(12, .18 * len(points)):
            return None
        low, high = np.median(heights[first]), np.median(heights[~first])
    design = np.column_stack((xy, np.ones(len(points))))
    models = [np.linalg.lstsq(design[band], heights[band], rcond=None)[0] for band in (first, ~first)]
    if np.linalg.norm(models[1][:2] - models[0][:2]) > .045:
        return None
    gap = models[1][2] - models[0][2]
    noise = max(np.quantile(abs(heights[band] - design[band] @ model), .9)
                for band, model in zip((first, ~first), models))
    if not max(max_gap * .18, 3 * noise) <= gap <= max_gap:
        return None
    return xy, (first, ~first), normal, gap


def _source_layer(labels, normals, bands, direction):
    signed = normals @ direction
    # Preserving even a small coherent opposing face is safer than merging it.
    majority = [np.median(signed[band]) for band in bands]
    if not all(abs(v) >= .9 for v in majority) or majority[0] * majority[1] <= 0:
        return None
    if any(np.mean(signed[band] * np.sign(side) >= .9) < .9 for band, side in zip(bands, majority)):
        return None
    frames = []
    for band in bands:
        ids, counts = np.unique(labels[band], return_counts=True)
        frames.append(set(ids[counts >= max(4, int(.12 * band.sum()))]))
    if frames[0] & frames[1]:
        return None
    if len(frames[0]) >= 2 and len(frames[1]) == 1:
        return 0
    if len(frames[1]) >= 2 and len(frames[0]) == 1:
        return 1
    return None
