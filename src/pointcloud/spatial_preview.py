from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from numpy import ndarray


GRID_SIZE = 16


@dataclass(frozen=True)
class SpatialPointIndex:
    order: "ndarray"
    starts: "ndarray"
    counts: "ndarray"
    centers: "ndarray"
    half_tile: float

    @classmethod
    def build(cls, points):
        import numpy as np

        lower = points.min(axis=0)
        longest = float((points.max(axis=0) - lower).max())
        tile = (longest or 1.0) / GRID_SIZE
        keys = np.empty(len(points), dtype=np.uint16)
        for start in range(0, len(points), 262144):
            batch = slice(start, start + 262144)
            cells = ((points[batch] - lower) / tile).astype(np.int32)
            np.clip(cells, 0, GRID_SIZE - 1, out=cells)
            x, y, z = cells.T
            keys[batch] = (x * GRID_SIZE + y) * GRID_SIZE + z

        counts = np.bincount(keys, minlength=GRID_SIZE ** 3)
        occupied = np.flatnonzero(counts)
        starts = np.cumsum(counts, dtype=np.int64) - counts
        coordinates = np.stack(np.unravel_index(occupied, (GRID_SIZE,) * 3), axis=1)
        centers = lower + (coordinates + 0.5) * tile
        order = np.argsort(keys, kind="stable")
        if len(points) <= np.iinfo(np.int32).max:
            order = order.astype(np.int32)
        return cls(order, starts[occupied], counts[occupied], centers, tile / 2)

    def visible_tiles(self, limit, rotation, scale, center, rectangle):
        import numpy as np

        projection = np.asarray(rotation)[:, :2]
        projected = np.einsum("ij,jk->ik", self.centers, projection) * scale + center
        radius = self.half_tile * np.abs(projection).sum(axis=0) * scale
        left, top, right, bottom = rectangle
        visible = (
            ((projected + radius) >= (left - 2, top - 2))
            & ((projected - radius) <= (right + 2, bottom + 2))
        ).all(axis=1)
        tiles = np.flatnonzero(visible)
        priorities = None
        if limit < len(tiles):
            middle = ((left + right) / 2, (top + bottom) / 2)
            offsets = projected[tiles] - middle
            priorities = np.argsort(np.einsum("ij,ij->i", offsets, offsets), kind="stable")
        return tiles, priorities

    def sample_tiles(self, limit, tiles, priorities):
        import numpy as np

        starts, available = self.starts[tiles], self.counts[tiles]
        if not len(available):
            return self.order[:0]

        used = available
        if available.sum() > limit:
            used = allocate_budget(available, limit, priorities)

        ends = np.cumsum(used, dtype=np.int64)
        total = int(ends[-1])
        if total == len(self.order):
            return self.order
        result = np.empty(total, dtype=self.order.dtype)
        for start in range(0, total, 262144):
            stop = min(start + 262144, total)
            rank = np.arange(start, stop)
            block = np.searchsorted(ends, rank, side="right")
            offsets = rank - (ends[block] - used[block])
            # Sample original indices within each visible tile, keeping RGB aligned.
            in_tile = (2 * offsets + 1) * available[block] // (2 * used[block])
            result[start:stop] = self.order[starts[block] + in_tile]
        return result


def allocate_budget(available, limit, priorities):
    import numpy as np

    low, high = 0, min(int(available.max()), limit)
    while low < high:
        share = (low + high + 1) // 2
        if np.minimum(available, share).sum() <= limit:
            low = share
        else:
            high = share - 1
    used = np.minimum(available, low)
    remaining = limit - used.sum()
    if remaining:
        eligible = np.flatnonzero(available > low) if priorities is None else priorities[available[priorities] > low]
        used[eligible[:remaining]] += 1
    return used
