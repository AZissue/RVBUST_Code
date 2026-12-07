"""Compare CPU display sampling on a fixed binary XYZ/RGB PLY.

Run from the repository root via python -m scripts.benchmark_point_cloud_preview.
"""

import argparse
from pathlib import Path
from statistics import median
from time import perf_counter

import numpy as np

from src.pointcloud.spatial_preview import SpatialPointIndex, allocate_budget
from src.project.geometry import PointCloud, fit_vertices
from src.ui.geometry_render import camera_projection, camera_rotation, render_geometry
from src.ui.render_settings import RenderSettings


VIEWPORT = (924, 679)
VIEWS = ((-0.31, 0.59, 1.0, (382, 250, 160, 160)), (-0.23, 0.62, 1.5, (382, 215, 160, 160)))
BATCH_SIZE = 262144


def read_binary_cloud(path):
    with path.open("rb") as stream:
        header = []
        for line in stream:
            header.append(line.strip())
            if header[-1] == b"end_header":
                break
            if len(header) >= 100:
                raise ValueError("Expected a binary PLY header")
        if (b"format binary_little_endian 1.0" not in header
                or [line for line in header if line.startswith(b"property ")] != [
                    b"property double x", b"property double y", b"property double z",
                    b"property uchar red", b"property uchar green", b"property uchar blue",
                ]):
            raise ValueError("Expected little-endian double XYZ and uchar RGB")
        count, = [int(line.split()[2]) for line in header if line.startswith(b"element vertex ")]
        offset = stream.tell()
    vertices = np.memmap(path, mode="r", offset=offset, shape=(count,),
                         dtype=[("xyz", "<f8", 3), ("rgb", "u1", 3)])
    positions = np.empty((count, 3), dtype=np.float32)
    bounds = vertices["xyz"].min(axis=0), vertices["xyz"].max(axis=0)
    for start in range(0, count, BATCH_SIZE):
        batch = slice(start, start + BATCH_SIZE)
        positions[batch] = fit_vertices(vertices["xyz"][batch], bounds)
    return positions


def old_tile_sample(index, limit, tiles, priorities):
    starts, available = index.starts[tiles], index.counts[tiles]
    if not len(available):
        return index.order[:0]
    used = allocate_budget(available, limit, priorities) if available.sum() > limit else available
    ends = np.cumsum(used, dtype=np.int64)
    total = int(ends[-1])
    if total == len(index.order):
        return index.order
    output = np.empty(total, dtype=index.order.dtype)
    for start in range(0, total, BATCH_SIZE):
        stop = min(start + BATCH_SIZE, total)
        rank = np.arange(start, stop)
        block = np.searchsorted(ends, rank, side="right")
        offsets = rank - (ends[block] - used[block])
        in_tile = (2 * offsets + 1) * available[block] // (2 * used[block])
        output[start:stop] = index.order[starts[block] + in_tile]
    return output


def full_crop(cloud, matrix, scale, center, crop):
    x, y, width, height = crop
    index = cloud.spatial_index
    tiles, _ = index.visible_tiles(len(index.counts), matrix, scale, center, (x, y, x + width, y + height))
    matrix, center = np.asarray(matrix, dtype=np.float32), np.asarray(center, dtype=np.float32)
    selected = []
    for tile in tiles:
        start = index.starts[tile]
        stop = start + index.counts[tile]
        for offset in range(start, stop, BATCH_SIZE):
            batch = cloud.positions[index.order[offset:min(offset + BATCH_SIZE, stop)]]
            xy = np.floor(np.einsum("ij,jk->ik", batch, matrix[:, :2]) * scale + center)
            inside = ((xy >= (x - 1, y - 1)) & (xy < (x + width, y + height))).all(axis=1)
            selected.append(batch[inside])
    return np.concatenate(selected, axis=0) if selected else cloud.positions[:0]


def coverage(image):
    return np.frombuffer(image.constBits(), dtype=np.uint32).reshape(image.height(), image.width()) != 0


def periodicity(sample, reference):
    # Remove outline and mean density before measuring the strongest repeating pixel component.
    residual = sample.astype(float) - reference * (sample.sum() / max(1, reference.sum()))
    window = np.outer(np.hanning(sample.shape[0]), np.hanning(sample.shape[1]))
    power = np.abs(np.fft.rfft2(residual * window)) ** 2
    y = np.fft.fftfreq(residual.shape[0])[:, None]
    x = np.fft.rfftfreq(residual.shape[1])
    power[np.hypot(x, y) < 0.05] = 0
    return 100 * power.max() / power.sum() if power.any() else 0.0


def compare(cloud, output, repeats):
    settings = RenderSettings()
    fallback = PointCloud(cloud.positions)
    for number, (yaw, elevation, zoom, crop) in enumerate(VIEWS, 1):
        x, y, width, height = crop
        rotation = camera_rotation(yaw, elevation)
        matrix, scale, center = camera_projection(*VIEWPORT, rotation, zoom)
        start = perf_counter()
        points = full_crop(cloud, matrix, scale, center, crop)
        full_image = render_geometry((), points, *VIEWPORT, rotation, zoom).copy(x, y, width, height)
        elapsed = 1000 * (perf_counter() - start)
        reference = coverage(full_image)
        full_image.save(str(output / f"view{number}-full.png"))
        print(f"view={number} yaw={yaw} elevation={elevation} zoom={zoom} crop={crop} "
              f"full_points={len(points)} full_pixels={reference.sum()} full_ms={elapsed:.1f}", flush=True)
        del points
        for limit in (settings.drag_points, settings.settled_points):
            index = cloud.spatial_index
            samplers = (
                ("tile-old", lambda: cloud.subset(old_tile_sample(
                    index, limit, *index.visible_tiles(limit, matrix, scale, center, (0, 0, *VIEWPORT)),
                ))),
                ("tile-new", lambda: cloud.preview_for_view(limit, matrix, scale, center, (0, 0, *VIEWPORT))),
                ("fallback-old", lambda: cloud.subset(np.linspace(0, len(cloud) - 1, limit, dtype=np.intp))),
                ("fallback-new", lambda: fallback.sampled(limit)),
            )
            timings = {name: [] for name, _ in samplers}
            rendered = {}
            for trial in range(repeats + 1):
                for name, sample in (samplers[::-1] if trial % 2 else samplers):
                    start = perf_counter()
                    preview = sample()
                    image = render_geometry((), preview, *VIEWPORT, rotation, zoom)
                    if trial:
                        timings[name].append(1000 * (perf_counter() - start))
                    rendered[name] = len(preview), image
            for name, _ in samplers:
                count, image = rendered[name]
                local_image = image.copy(x, y, width, height)
                mask = coverage(local_image)
                local_image.save(str(output / f"view{number}-{limit}-{name}.png"))
                print(f"  {name} budget={limit} points={count} pixels={mask.sum()} "
                      f"periodic_peak_pct={periodicity(mask, reference):.3f} "
                      f"median_ms={median(timings[name]):.1f}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    args.output.mkdir(parents=True, exist_ok=True)
    positions = read_binary_cloud(args.file)
    start = perf_counter()
    index = SpatialPointIndex.build(positions)
    print(f"points={len(positions)} tiles={len(index.counts)} index_seconds={perf_counter() - start:.2f}", flush=True)
    compare(PointCloud(positions, spatial_index=index), args.output, args.repeats)


if __name__ == "__main__":
    main()
