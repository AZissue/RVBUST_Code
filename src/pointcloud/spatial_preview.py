from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from numpy import ndarray


GRID_SIZE = 16
SAMPLE_BATCH_SIZE = 262144


def _jittered_indices(lower, upper, offsets, seed):
    import numpy as np

    # Mix strata and their source ranges with SplitMix64 using unsigned wraparound.
    value = offsets.astype(np.uint64)
    value += np.asarray(seed, dtype=np.uint64) * np.uint64(0x9E3779B97F4A7C15)
    value ^= value >> 30
    value *= np.uint64(0xBF58476D1CE4E5B9)
    value ^= value >> 27
    value *= np.uint64(0x94D049BB133111EB)
    value ^= value >> 31
    value %= (upper - lower).astype(np.uint64)
    return lower + value.astype(np.intp)


def _sample_strata(start, stop, available, used, seed):
    import numpy as np

    strata = np.arange(start, stop + 1)
    bounds = strata * available // used
    return _jittered_indices(bounds[:-1], bounds[1:], strata[:-1], seed)


def sample_source_indices(available, limit, seed):
    """Pick one stable source index from each disjoint interval."""
    import numpy as np

    result = np.empty(limit, dtype=np.intp)
    for start in range(0, limit, SAMPLE_BATCH_SIZE):
        stop = min(start + SAMPLE_BATCH_SIZE, limit)
        result[start:stop] = _sample_strata(start, stop, available, limit, seed)
    return result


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
        if total <= SAMPLE_BATCH_SIZE:
            blocks = np.repeat(np.arange(len(used)), used)
            offsets = np.arange(total) - (ends - used)[blocks]
            tile_starts = starts[blocks]
            counts, budgets = available[blocks], used[blocks]
            lower, upper = offsets * counts // budgets, (offsets + 1) * counts // budgets
            in_tile = _jittered_indices(lower, upper, offsets, tile_starts + len(self.order))
            return self.order[tile_starts + in_tile]

        # For larger budgets, process one contiguous tile at a time to avoid
        # expanding per-tile counts and starts into several per-point arrays.
        result = np.empty(total, dtype=self.order.dtype)
        for first, count, budget, end in zip(starts, available, used, ends):
            begin = end - budget
            if count == budget:
                result[begin:end] = self.order[first:first + count]
                continue
            for start in range(0, budget, SAMPLE_BATCH_SIZE):
                stop = min(start + SAMPLE_BATCH_SIZE, budget)
                in_tile = _sample_strata(start, stop, count, budget, first + len(self.order))
                result[begin + start:begin + stop] = self.order[first + in_tile]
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
