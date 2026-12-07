"""Stream bounded BPA support samples from a verified upstream point asset."""

import os
from pathlib import Path
from time import perf_counter

import numpy as np

from src.project.derived_geometry import binary_point_ply_dtype
from .mesh_processing import ReconstructionCancelled


def file_identity(stat):
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def read_local_support(reference, regions, *, cap, cancelled, budget_points):
    path = Path(reference["path"])
    count = reference["count"]
    started = perf_counter()
    lows, highs, spacings = map(np.asarray, zip(*regions))
    origin = lows.min(axis=0)
    span = highs.max(axis=0) - origin
    cell = max(cap, float(spacings.max()), float(span.max()) / 300)
    voxel = min(float(spacings.min()) * .15, cap * .045)
    shape = np.floor(span / cell).astype(np.intp) + 1
    if np.prod(shape) > 4_000_000 or voxel <= 0:
        raise ValueError("上游证据候选空间超限")
    active = np.zeros(tuple(shape), dtype=bool)
    first = np.floor((lows - origin) / cell).astype(np.intp)
    last = np.floor((highs - origin) / cell).astype(np.intp)
    for low, high in zip(first, last):
        active[tuple(slice(a, b + 1) for a, b in zip(low, high))] = True
    retained = []
    retained_count = 0
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if file_identity(info) != reference["identity"] or path.resolve() != path:
            raise ValueError("上游证据文件身份已变化")
        if info.st_size > 2 * 1024**3:
            raise ValueError("上游证据超过 2 GiB 扫描预算")
        dtype = binary_point_ply_dtype(stream, count)
        if dtype is None or stream.tell() + count * dtype.itemsize != info.st_size:
            raise ValueError("上游证据 PLY 格式或点数不一致")
        for offset in range(0, count, 262_144):
            if cancelled is not None and cancelled():
                raise ReconstructionCancelled()
            size = min(262_144, count - offset)
            records = np.fromfile(stream, dtype=dtype, count=size)
            if len(records) != size:
                raise ValueError("上游证据数据不完整")
            points = np.column_stack([records[name] for name in ("x", "y", "z")])
            offsets = points - origin
            inside = ((offsets >= 0) & (offsets <= span)).all(axis=1)
            keys = np.floor(offsets[inside] / cell).astype(np.intp)
            local = points[inside][active[tuple(keys.T)]]
            if not len(local):
                continue
            coordinates = np.floor((local - origin) / voxel)
            _, indices = np.unique(coordinates, axis=0, return_index=True)
            retained.append(local[np.sort(indices)])
            retained_count += len(indices)
            if retained_count > budget_points:
                raise ValueError("上游证据局部测点超过预算")
        if (file_identity(os.fstat(stream.fileno())) != reference["identity"]
                or file_identity(path.stat()) != reference["identity"] or path.resolve() != path):
            raise ValueError("上游证据文件在读取期间变化")
    sampled = np.concatenate(retained) if retained else np.empty((0, 3))
    if len(sampled):
        _, indices = np.unique(np.floor((sampled - origin) / voxel), axis=0, return_index=True)
        sampled = sampled[np.sort(indices)]
    return sampled, {"scanned_points": count, "bytes": info.st_size, "used_points": len(sampled),
                     "voxel_size": voxel, "seconds": round(perf_counter() - started, 3)}
