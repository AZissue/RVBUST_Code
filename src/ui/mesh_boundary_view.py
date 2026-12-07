import numpy as np

from .geometry_render import camera_projection


class BoundaryView:
    """Screen-space picking and visibility for a settled full-mesh frame."""

    TILE = 48
    PICK_RADIUS = 7
    RAYCAST_THRESHOLD = 500_000

    @classmethod
    def project(cls, mesh, edges, ids, loops, camera, *, cancelled=None):
        rotation, scale, center = camera_projection(*camera)
        projected = np.einsum("ij,jk->ik", mesh.vertices, rotation)
        projected[:, :2] = projected[:, :2] * scale + center
        return cls(projected, mesh.triangles, edges, ids, loops, *camera[:2], cancelled=cancelled)

    def __init__(self, projected, triangles, edges, ids, loops, width, height, *, cancelled=None):
        projected = np.asarray(projected, dtype=float)
        self.scene = None
        if len(triangles) > self.RAYCAST_THRESHOLD:
            import open3d as o3d

            self.scene = o3d.t.geometry.RaycastingScene(nthreads=4)
            self.scene.add_triangles(o3d.core.Tensor(projected, dtype=o3d.core.Dtype.Float32),
                                     o3d.core.Tensor(triangles, dtype=o3d.core.Dtype.UInt32))
            self.ray_origin = float(projected[:, 2].max()) + 1.0
        else:
            self.faces = projected[np.asarray(triangles, dtype=np.intp).reshape(-1, 3)]
            self.lower = self.faces[:, :, :2].min(axis=1)
            self.upper = self.faces[:, :, :2].max(axis=1)
        self.tiles = {}
        self.edges = projected[edges]
        self.ids = np.asarray(ids)
        self.loops = {key: projected[loop] for key, loop in loops.items()}
        self.visible_segments, self.visible_ids = self._visible_edges(width, height, cancelled=cancelled)

    def _visible(self, points, *, cancelled=None):
        visible = np.ones(len(points), dtype=bool)
        if not len(points):
            return visible
        if self.scene is not None:
            import open3d as o3d

            for start in range(0, len(points), 65_536):
                if cancelled is not None and cancelled.is_set():
                    return np.zeros(len(points), dtype=bool)
                batch = points[start:start + 65_536]
                rays = np.zeros((len(batch), 6), dtype=np.float32)
                rays[:, :2] = batch[:, :2]
                rays[:, 2] = self.ray_origin
                rays[:, 5] = -1
                depths = self.scene.cast_rays(o3d.core.Tensor(rays), nthreads=4)["t_hit"].numpy()
                # The tested segment may lie on a visible triangle itself.
                visible[start:start + len(batch)] = depths >= self.ray_origin - batch[:, 2] - 1e-4
            return visible
        if not len(self.faces):
            return visible
        tile_xy = np.floor(points[:, :2] / self.TILE).astype(int)
        tiles, index = np.unique(tile_xy, axis=0, return_inverse=True)
        order = np.argsort(index, kind="stable")
        groups = np.split(order, np.searchsorted(index[order], np.arange(1, len(tiles))))
        for tile, rows in zip(tiles, groups):
            if cancelled is not None and cancelled.is_set():
                return np.zeros(len(points), dtype=bool)
            key = tuple(tile)
            if key not in self.tiles:
                origin = tile * self.TILE
                mask = ((self.upper >= origin) & (self.lower <= origin + self.TILE)).all(axis=1)
                faces = self.faces[mask]
                a, b, c = faces.transpose(1, 0, 2)
                u, v = b - a, c - a
                determinant = u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0]
                valid = np.abs(determinant) > 1e-12
                self.tiles[key] = (
                    a[valid], u[valid], v[valid], determinant[valid],
                    self.lower[mask][valid] - 1e-7, self.upper[mask][valid] + 1e-7,
                )
            a, u, v, determinant, lower, upper = self.tiles[key]
            for batch in np.array_split(rows, (len(rows) + 127) // 128):
                x, y = points[batch, :2].T
                hit, face = np.nonzero(
                    (x[:, None] >= lower[:, 0]) & (x[:, None] <= upper[:, 0])
                    & (y[:, None] >= lower[:, 1]) & (y[:, None] <= upper[:, 1])
                )
                dx, dy, dz = (points[batch[hit]] - a[face]).T
                ux, uy, uz = u[face].T
                vx, vy, vz = v[face].T
                s = (dx * vy - dy * vx) / determinant[face]
                t = (ux * dy - uy * dx) / determinant[face]
                inside = (s >= -1e-9) & (t >= -1e-9) & (s + t <= 1 + 1e-9)
                front = s * uz + t * vz > dz + 1e-6
                visible[batch[hit[inside & front]]] = False
        return visible

    def _visible_edges(self, width, height, *, cancelled):
        segments, ids = [], []
        for start in range(0, len(self.edges), 65_536):
            if cancelled is not None and cancelled.is_set():
                break
            stop = start + 65_536
            visible, visible_ids = self._visible_batch(self.edges[start:stop], self.ids[start:stop],
                                                       width, height, cancelled)
            segments.append(visible)
            ids.append(visible_ids)
        if not segments:
            return np.empty((0, 2, 2)), self.ids[:0]
        return np.concatenate(segments), np.concatenate(ids)

    def _visible_batch(self, edges, ids, width, height, cancelled):
        a, b = edges.transpose(1, 0, 2)
        delta = b - a
        # Clip before sampling so zoomed-in edges have a viewport-sized budget.
        lo, hi = np.zeros(len(a)), np.ones(len(a))
        for axis, limit in enumerate((width, height)):
            moving = delta[:, axis] != 0
            index = np.flatnonzero(moving)
            first = -a[index, axis] / delta[index, axis]
            last = (limit - a[index, axis]) / delta[index, axis]
            lo[index] = np.maximum(lo[index], np.minimum(first, last))
            hi[index] = np.minimum(hi[index], np.maximum(first, last))
            hi[~moving & ((a[:, axis] < 0) | (a[:, axis] > limit))] = -1
        clipped = np.flatnonzero(hi > lo)
        if not len(clipped):
            return np.empty((0, 2, 2)), ids[:0]
        counts = np.maximum(1, np.ceil(
            np.linalg.norm(delta[clipped, :2], axis=1) * (hi - lo)[clipped] / 2
        ).astype(int))
        # A single zoomed-in edge can span hundreds of pixels. Bound the
        # temporary allocations by sample count as well as edge count.
        end_samples = counts.cumsum()
        segments, visible_ids = [], []
        start = 0
        while start < len(clipped) and (cancelled is None or not cancelled.is_set()):
            base = end_samples[start] - counts[start]
            stop = max(start + 1, np.searchsorted(end_samples, base + 131_072, side="right"))
            selection = clipped[start:stop]
            repeats = counts[start:stop]
            rows = np.repeat(selection, repeats)
            steps = np.repeat((hi[selection] - lo[selection]) / repeats, repeats)
            offset = np.arange(len(rows)) - np.repeat(end_samples[start:stop] - repeats - base, repeats)
            starts = lo[rows] + steps * offset
            first = a[rows] + starts[:, None] * delta[rows]
            last = first + steps[:, None] * delta[rows]
            visible = self._visible((first + last) / 2, cancelled=cancelled)
            segments.append(np.stack((first[visible, :2], last[visible, :2]), axis=1))
            visible_ids.append(ids[rows[visible]])
            start = stop
        if not segments:
            return np.empty((0, 2, 2)), ids[:0]
        return np.concatenate(segments), np.concatenate(visible_ids)

    def pick(self, position):
        x, y = position
        a, b = self.edges.transpose(1, 0, 2)
        close = ((np.minimum(a[:, :2], b[:, :2]) <= np.array(position) + self.PICK_RADIUS)
                 & (np.maximum(a[:, :2], b[:, :2]) >= np.array(position) - self.PICK_RADIUS)).all(axis=1)
        a, b = a[close], b[close]
        v = b - a
        length = np.square(v[:, :2]).sum(axis=1)
        dot = ((np.array(position) - a[:, :2]) * v[:, :2]).sum(axis=1)
        fraction = np.clip(np.divide(dot, length, out=np.zeros_like(dot), where=length > 0), 0, 1)
        nearest = a + fraction[:, None] * v
        distance = np.square(nearest[:, :2] - position).sum(axis=1)
        nearby = np.flatnonzero(distance <= self.PICK_RADIUS**2)
        visible = nearby[self._visible(nearest[nearby])]
        if len(visible):
            order = visible[np.lexsort((-nearest[visible, 2], distance[visible]))]
            return int(self.ids[close][order[0]])
        interiors = []
        for key, points in self.loops.items():
            if ((position < points[:, :2].min(axis=0)) | (position > points[:, :2].max(axis=0))).any():
                continue
            px, py = points[:, :2].T
            nx, ny = np.roll(px, -1), np.roll(py, -1)
            crossing = (py > y) != (ny > y)
            if np.count_nonzero(x < px[crossing] + (y - py[crossing]) *
                                (nx - px)[crossing] / (ny - py)[crossing]) % 2:
                coefficients, _, rank, _ = np.linalg.lstsq(
                    np.column_stack((px - x, py - y, np.ones(len(px)))), points[:, 2], rcond=None
                )
                if rank == 3 and self._visible(np.array([[x, y, coefficients[2]]]))[0]:
                    interiors.append(key)
        return interiors[0] if len(interiors) == 1 else None
