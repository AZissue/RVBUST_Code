"""Compare the old and merged ROI batches with identical operation inputs."""

import argparse
import re
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

import numpy as np

from src.pointcloud.spatial_preview import SpatialPointIndex
from src.project.geometry import Asset, PointCloud, read_geometry
from src.ui import point_cloud_roi as roi


def original_batches(cloud, rotation, scale, center, low, high, *, metrics=None):
    index = cloud.spatial_index
    size = roi.ROI_BATCH_SIZE
    if index is not None:
        tiles, _ = index.visible_tiles(len(index.counts), rotation, scale, center, (*low, *high))
        if metrics is not None:
            metrics["tiles"] = len(tiles)
        if index.counts[tiles].sum() * 3 < len(cloud):
            for tile in tiles:
                start = index.starts[tile]
                stop = start + index.counts[tile]
                for offset in range(start, stop, size):
                    yield index.order[offset:min(offset + size, stop)]
            return
    for start in range(0, len(cloud), size):
        yield slice(start, start + size)


def benchmark(cloud, repeats):
    identity = ((1, 0, 0), (0, 1, 0), (0, 0, 1))
    camera = (1000, 720, identity, 1, (0, 0), (0, 0, 0))
    angle = np.linspace(0, 2 * np.pi, 240, endpoint=False)
    circle = np.stack((np.cos(angle), np.sin(angle)), axis=1)
    center = (500, 720 * 0.64)
    merged = roi.roi_batches
    print(f"points={len(cloud):,} repeats={repeats}", flush=True)
    for name, shape, rectangle in (
        ("small", circle * (45, 45) + center, False),
        ("wide", circle * (200, 200) + center, False),
        ("thin", circle * (220, 25) + center, False),
        ("rectangle", ((450, 410), (550, 410), (550, 510), (450, 510)), True),
        ("polygon", ((450, 400), (560, 420), (520, 455), (530, 505), (440, 490)), False),
    ):
        sizes, times = {}, {"old": [], "new": []}
        for trial in range(repeats + 1):
            masks = {}
            pair = [("old", original_batches), ("new", merged)]
            if trial % 2:
                pair.reverse()
            for label, batches in pair:
                metrics = {}
                with patch.object(roi, "roi_batches", batches):
                    started = perf_counter()
                    masks[label] = roi.projected_roi(cloud, camera, shape, rectangle=rectangle, metrics=metrics)
                    elapsed = (perf_counter() - started) * 1000
                if trial:
                    times[label].append(elapsed)
                sizes[label] = metrics
            np.testing.assert_array_equal(masks["old"], masks["new"])
        print(
            f"{name}: selected={int(masks['new'].sum()):,} tiles={sizes['new'].get('tiles')} "
            f"candidates={sizes['new']['candidates']:,} batches={sizes['old']['batches']}->{sizes['new']['batches']} "
            f"median_ms={median(times['old']):.1f}->{median(times['new']):.1f} "
            f"max_ms={max(times['old']):.1f}->{max(times['new']):.1f}",
            flush=True,
        )
        if name == "wide" and masks["new"].any():
            copies, indexes = [], []
            for trial in range(repeats + 1):
                metrics = {}
                roi.cropped_cloud(cloud, masks["new"], metrics=metrics)
                if trial:
                    copies.append(metrics["copy"] * 1000)
                    indexes.append(metrics["index"] * 1000)
            print(f"crop: copy_ms={median(copies):.1f} index_ms={median(indexes):.1f}", flush=True)


def benchmark_view(cloud, repeats, backend):
    from PySide6.QtCore import QEventLoop, QPointF, Qt, QThreadPool, QTimer
    from PySide6.QtWidgets import QApplication

    from src.ui.render_settings import RenderSettings
    from src.ui.viewport import PartViewport

    app = QApplication([])
    viewport = PartViewport((), cloud, render_settings=RenderSettings(backend))
    viewport.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    viewport.resize(1000, 720)
    viewport.rotation = ((1, 0, 0), (0, 1, 0), (0, 0, 1))
    viewport.pivot = (0, 0, 0)
    viewport.zoom = 1
    viewport.show()
    controller = viewport.roi
    controller.set_mode("lasso")
    logs, renderer = [], []
    controller.notification.connect(lambda text, _level: logs.append(text))
    viewport.backend_changed.connect(lambda name, detail: renderer.append((name, detail)))
    angle = np.linspace(0, 2 * np.pi, 240, endpoint=False)
    path = [QPointF(x, y) for x, y in zip(500 + 45 * np.cos(angle), 460.8 + 45 * np.sin(angle))]
    merged = roi.roi_batches
    times = {"old": [], "new": [], "crop": []}

    def first_frame():
        if controller.task is not None or controller.pending_frame is not None:
            loop = QEventLoop()
            timer = QTimer(interval=10)

            def check():
                if controller.task is None and controller.pending_frame is None:
                    loop.quit()

            timer.timeout.connect(check)
            timeout = QTimer(singleShot=True, interval=60_000)
            timeout.timeout.connect(loop.quit)
            timeout.start()
            timer.start()
            loop.exec()
        if controller.task is not None or controller.pending_frame is not None:
            raise RuntimeError(f"ROI frame was not measured: {logs[-3:]}")
        text = logs[-1]
        match = re.search(r"(CPU|GPU) 首帧 ([0-9.]+) ms", text)
        if match is None or match[1].lower() != backend:
            raise RuntimeError(f"Expected backend {backend}: {text}; {renderer}")
        return float(match[2])

    try:
        print(f"view={backend} points={len(cloud):,} repeats={repeats}", flush=True)
        for trial in range(repeats + 1):
            pair = [("old", original_batches), ("new", merged)]
            if trial % 2:
                pair.reverse()
            for label, batches in pair:
                with patch.object(roi, "roi_batches", batches):
                    controller.vertices = path[:]
                    controller.finish_path()
                    elapsed = first_frame()
                if trial:
                    times[label].append(elapsed)
            controller.apply(True)
            elapsed = first_frame()
            if trial:
                times["crop"].append(elapsed)
            controller.restore(undo=True)
            first_frame()
        for label, series in times.items():
            print(f"{label}: first_frame median_ms={median(series):.1f} max_ms={max(series):.1f}")
        print(f"renderer={renderer[-1:]}")
    finally:
        viewport.close()
        QThreadPool.globalInstance().waitForDone()
        app.processEvents()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ply", type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--view", choices=("cpu", "gpu"))
    args = parser.parse_args()
    if args.ply:
        _, cloud = read_geometry(Asset("point_cloud", args.ply, args.ply.stem))
    else:
        positions = np.random.default_rng(42).uniform(-48, 48, (3_000_000, 3)).astype(np.float32)
        cloud = PointCloud(positions, np.full(len(positions), 0xFF79C7E9, np.uint32), SpatialPointIndex.build(positions))
    if args.view:
        benchmark_view(cloud, args.repeats, args.view)
    else:
        benchmark(cloud, args.repeats)
