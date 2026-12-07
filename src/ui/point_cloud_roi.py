from collections import deque
from functools import partial
from time import perf_counter

import numpy as np
from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QThreadPool, Qt, Signal
from PySide6.QtGui import QColor, QPen, QPolygonF
from PySide6.QtWidgets import QButtonGroup, QFrame, QHBoxLayout, QLabel, QToolButton

from src.pointcloud.spatial_preview import SpatialPointIndex
from src.project.geometry import PointCloud, PointVisibility, SPATIAL_PREVIEW_MIN_POINTS

from .background_task import BackgroundTask
from .geometry_render import camera_projection
from .icons import set_button_icon


ROI_BATCH_SIZE = 262144
ROI_MODE_NAMES = {"rectangle": "矩形选择", "polygon": "多边形选择", "lasso": "套索选择"}


def roi_batches(cloud, rotation, scale, center, low, high, *, metrics=None):
    index = cloud.spatial_index
    if index is not None:
        tiles, _ = index.visible_tiles(len(index.counts), rotation, scale, center, (*low, *high))
        if metrics is not None:
            metrics["tiles"] = len(tiles)
        # Broad selections are faster with a sequential pass over the original point array.
        if index.counts[tiles].sum() * 3 < len(cloud):
            pending = []
            count = 0
            for tile in tiles:
                start = index.starts[tile]
                stop = start + index.counts[tile]
                for offset in range(start, stop, ROI_BATCH_SIZE):
                    part = index.order[offset:min(offset + ROI_BATCH_SIZE, stop)]
                    if count + len(part) > ROI_BATCH_SIZE:
                        yield pending[0] if len(pending) == 1 else np.concatenate(pending)
                        pending, count = [], 0
                    pending.append(part)
                    count += len(part)
            if pending:
                yield pending[0] if len(pending) == 1 else np.concatenate(pending)
            return
    for start in range(0, len(cloud), ROI_BATCH_SIZE):
        yield slice(start, start + ROI_BATCH_SIZE)


def polygon_membership(x, y, edges, edge_y_min, edge_y_max):
    order = None
    if len(edges) > 8:
        # Each edge can change parity or mark a boundary only within its y range.
        order = np.argsort(y)
        x, y = x[order], y[order]
        starts = np.searchsorted(y, edge_y_min, side="left")
        stops = np.searchsorted(y, edge_y_max, side="right")
        spans = zip(starts, stops)
    else:
        spans = ((0, len(y)) for _ in edges)

    inside = np.zeros(len(x), dtype=bool)
    boundary = np.zeros(len(x), dtype=bool)
    for ((ax, ay), (bx, by)), (start, stop) in zip(edges, spans):
        if start == stop:
            continue
        batch = slice(start, stop)
        px, py = x[batch], y[batch]
        dx, dy = bx - ax, by - ay
        on_line = np.abs((px - ax) * dy - (py - ay) * dx) <= 1e-6
        boundary[batch] |= (
            on_line & (px >= min(ax, bx)) & (px <= max(ax, bx))
            & (py >= min(ay, by)) & (py <= max(ay, by))
        )
        if dy != 0:
            inside[batch] ^= ((ay > py) != (by > py)) & (px < ax + (py - ay) * dx / dy)
    inside |= boundary
    if order is None:
        return inside
    result = np.empty_like(inside)
    result[order] = inside
    return result


def projected_roi(cloud, camera, vertices, *, rectangle=False, metrics=None):
    rotation, scale, center = camera_projection(*camera)
    matrix = np.asarray(rotation)[:, :2] * scale
    vertices = np.asarray(vertices)
    low = vertices.min(axis=0)
    high = vertices.max(axis=0)
    mask = np.zeros(len(cloud), dtype=bool)
    if not rectangle:
        ends = np.roll(vertices, -1, axis=0)
        nonzero = (vertices != ends).any(axis=1)
        edge_starts, edge_ends = vertices[nonzero], ends[nonzero]
        edges = list(zip(edge_starts, edge_ends))
        edge_y_min = np.minimum(edge_starts[:, 1], edge_ends[:, 1])
        edge_y_max = np.maximum(edge_starts[:, 1], edge_ends[:, 1])
    candidate_time = projection_time = polygon_time = 0.0
    candidates_count = batches = 0
    previous = perf_counter()
    for batch in roi_batches(cloud, rotation, scale, center, low, high, metrics=metrics):
        started = perf_counter()
        candidate_time += started - previous
        points = cloud.positions[batch]
        candidates_count += len(points)
        batches += 1
        x = np.einsum("ij,j->i", points, matrix[:, 0]) + center[0]
        y = np.einsum("ij,j->i", points, matrix[:, 1]) + center[1]
        bounds = (x >= low[0]) & (x <= high[0]) & (y >= low[1]) & (y <= high[1])
        if rectangle:
            mask[batch] = bounds
            previous = perf_counter()
            projection_time += previous - started
        else:
            candidates = np.flatnonzero(bounds)
            projected = perf_counter()
            projection_time += projected - started
            if len(candidates):
                indices = batch.start + candidates if isinstance(batch, slice) else batch[candidates]
                mask[indices] = polygon_membership(x[candidates], y[candidates], edges, edge_y_min, edge_y_max)
            previous = perf_counter()
            polygon_time += previous - projected
    if metrics is not None:
        metrics.update(batches=batches, candidates=candidates_count, collect=candidate_time + perf_counter() - previous,
                       projection=projection_time, polygon=polygon_time)
    return mask


def selection_details(cloud, visibility, operation, *, metrics=None):
    selection = operation()
    started = perf_counter()
    if visibility is not None:
        np.logical_and(selection, visibility.mask, out=selection)
    count = int(np.count_nonzero(selection))
    highlight = None
    if count:
        stride = max(1, (count + 9999) // 10000)
        highlights = []
        offset = 0
        for start in range(0, len(selection), 65536):
            indices = np.flatnonzero(selection[start:start + 65536])
            highlights.append(start + indices[(-offset) % stride::stride])
            offset += len(indices)
        highlight = cloud.positions[np.concatenate(highlights)]
    if metrics is not None:
        metrics["highlight"] = perf_counter() - started
    return selection, count, highlight


def timed_operation(operation):
    started = perf_counter()
    return operation(), started, perf_counter() - started


def cropped_cloud(cloud, selection, *, metrics=None):
    started = perf_counter()
    result = cloud.subset(selection)
    rows = np.flatnonzero(selection) if cloud.source_rows is None else cloud.source_rows[selection]
    copied = perf_counter()
    if len(result) >= SPATIAL_PREVIEW_MIN_POINTS:
        index = SpatialPointIndex.build(result.positions)
    else:
        index = None
    result = PointCloud(result.positions, result.argb, index, rows, cloud.source_revision, cloud.transform)
    if metrics is not None:
        metrics.update(copy=copied - started, index=perf_counter() - copied)
    return result


class RoiHistory:
    def __init__(self, source):
        self.source = self.current = source
        self.visibility = None
        self.undo = deque(maxlen=5)
        self.redo = deque(maxlen=5)

    @property
    def visible_count(self):
        return len(self.current) if self.visibility is None else self.visibility.count

    @property
    def state(self):
        return self.current, self.visibility

    def processing_rows(self):
        rows = self.current.source_rows
        if self.visibility is None:
            return rows
        return np.flatnonzero(self.visibility.mask) if rows is None else rows[self.visibility.mask]


class PointCloudRoi(QObject):
    changed = Signal()
    notification = Signal(str, str)

    def __init__(self, viewport, history):
        super().__init__(viewport)
        self.viewport = viewport
        self.history = history
        self.mode = "navigate"
        self.vertices = []
        self.hover = None
        self.selection = None
        self.selection_count = 0
        self.highlight = None
        self.highlight_camera = None
        self.highlight_polygon = None
        self.task = None
        self.status = ""
        self.pending_frame = None
        viewport.installEventFilter(self)
        viewport.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

    def set_mode(self, mode):
        self.viewport.cancel_navigation()
        self.mode = mode
        self.cancel_path()
        self.viewport.setMouseTracking(mode == "polygon")
        self.viewport.setCursor(Qt.CursorShape.ArrowCursor if mode == "navigate" else Qt.CursorShape.CrossCursor)
        self.changed.emit()

    def cancel_path(self):
        self.vertices.clear()
        self.hover = None
        self.viewport.update_view()

    def set_selection(self, selection):
        self.pending_frame = None
        self.selection, self.selection_count, self.highlight = (None, 0, None) if selection is None else selection
        self.highlight_camera = self.highlight_polygon = None
        self.viewport.update_view()
        self.changed.emit()

    def invert(self):
        cloud = self.history.current
        self.cancel_path()
        operation = partial(np.ones, len(cloud), dtype=bool) if self.selection is None else partial(np.logical_not, self.selection)
        self.start_selection("反选", operation)

    def start_selection(self, name, operation, *, vertex_count=None, metrics=None, started=None):
        cloud, visibility = self.history.state
        self.start(
            name, partial(selection_details, cloud, visibility, operation, metrics=metrics),
            self.finish_selection, vertex_count=vertex_count, metrics=metrics, started=started,
        )

    def start(self, name, operation, finished, *, vertex_count=None, metrics=None, started=None):
        if self.task is not None:
            return
        self.pending_frame = None
        self.operation_state = self.history.state
        self.operation_metrics = {} if metrics is None else metrics
        self.status = f"正在{name}…"
        self.operation_name = name
        self.operation_started = perf_counter() if started is None else started
        self.operation_points = self.history.visible_count
        self.operation_vertices = vertex_count
        self.task = BackgroundTask(partial(timed_operation, operation))
        self.task.signals.finished.connect(finished, Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(self.task)
        self.changed.emit()

    def log_timing(self, name, started, points, result, *, worker=None, error=None, vertex_count=None, details=""):
        total_ms = (perf_counter() - started) * 1000
        background = ""
        if worker is not None:
            worker_started, worker_time = worker
            background = f" · 排队 {(worker_started - started) * 1000:.1f} ms · 后台 {worker_time * 1000:.1f} ms"
        vertices = f" · 轨迹 {vertex_count:,} 顶点" if vertex_count is not None else ""
        self.notification.emit(
            f"ROI {name} · 输入 {points:,} 点{vertices} · {result} · 提交 {total_ms:.1f} ms{background}{details}",
            "error" if error else "info",
        )

    def log_operation(self, result, *, worker=None, error=None):
        stats = self.operation_metrics
        details = ""
        if "batches" in stats:
            tiles = f"{stats['tiles']:,}" if "tiles" in stats else "无索引"
            details = f" · 候选块 {tiles} · 候选点 {stats['candidates']:,} · {stats['batches']:,} 批"
        for key, label in (("collect", "收集"), ("projection", "投影与粗筛"), ("polygon", "精确判定"),
                           ("highlight", "掩码与高亮"), ("copy", "复制"), ("index", "索引"), ("view", "视口接管")):
            if key in stats:
                details += f" · {label} {stats[key] * 1000:.1f} ms"
        self.log_timing(
            self.operation_name, self.operation_started, self.operation_points, result,
            worker=worker, error=error, vertex_count=self.operation_vertices, details=details,
        )

    def track_frame(self, name, started):
        surface = self.viewport.gpu_surface
        self.pending_frame = name, started, perf_counter(), surface, getattr(surface, "upload_time", 0.0)

    def frame_drawn(self, backend):
        if self.pending_frame is None:
            return
        name, started, submitted, surface, previous_upload = self.pending_frame
        self.pending_frame = None
        painted = perf_counter()
        upload = ""
        if backend == "GPU" and surface is self.viewport.gpu_surface and surface is not None:
            upload = f" · 点缓冲上传 {(surface.upload_time - previous_upload) * 1000:.1f} ms"
        self.notification.emit(
            f"ROI {name} · {backend} 首帧 {(painted - started) * 1000:.1f} ms"
            f" · 提交到首帧 {(painted - submitted) * 1000:.1f} ms{upload}", "info",
        )

    def operation_is_current(self):
        cloud, visibility = self.operation_state
        return (
            self.viewport.roi is self and self.history.current is cloud
            and self.history.visibility is visibility and self.viewport.points is cloud
        )

    def finish_selection(self, result, error):
        self.task = None
        if not self.operation_is_current():
            self.status = ""
            self.changed.emit()
            return
        self.status = f"选区计算失败：{error}" if error else ""
        if error is None:
            selection, *worker = result
            self.set_selection(selection)
            self.track_frame(self.operation_name, self.operation_started)
            self.log_operation(f"选中 {self.selection_count:,} 点", worker=worker)
        else:
            self.changed.emit()
            self.log_operation(f"失败（{error}）", error=error)

    def apply(self, keep):
        started = perf_counter()
        if not self.selection_count or (keep and self.selection_count == self.history.visible_count):
            return
        self.cancel_path()
        if keep:
            metrics = {}
            operation = partial(cropped_cloud, self.history.current, self.selection, metrics=metrics)
            self.start("裁剪", operation, self.finish_crop, metrics=metrics, started=started)
        else:
            operation = partial(PointVisibility.erase, self.selection, self.selection_count, self.history.visibility)
            self.start("显示擦除", operation, self.finish_erase, started=started)

    def finish_crop(self, result, error):
        self.finish_edit(result, error, crop=True)

    def finish_erase(self, result, error):
        self.finish_edit(result, error, crop=False)

    def finish_edit(self, result, error, *, crop):
        self.task = None
        if not self.operation_is_current():
            self.status = ""
            self.changed.emit()
            return
        self.status = f"点云编辑失败：{error}" if error else ""
        if error is not None:
            self.changed.emit()
            self.log_operation(f"失败（{error}）", error=error)
            return
        edited, *worker = result
        state = (edited, None) if crop else (self.history.current, edited)
        self.history.undo.append(self.history.state)
        self.history.redo.clear()
        started = perf_counter()
        self.show_cloud(*state)
        self.operation_metrics["view"] = perf_counter() - started
        self.track_frame(self.operation_name, self.operation_started)
        self.log_operation(f"剩余 {self.history.visible_count:,} 点", worker=worker)

    def restore(self, *, undo):
        source, destination = (self.history.undo, self.history.redo) if undo else (self.history.redo, self.history.undo)
        if source:
            started = perf_counter()
            points = self.history.visible_count
            destination.append(self.history.state)
            self.status = ""
            self.show_cloud(*source.pop())
            name = "撤销" if undo else "重做"
            self.track_frame(name, started)
            self.log_timing(name, started, points, f"剩余 {self.history.visible_count:,} 点")

    def show_cloud(self, cloud, visibility):
        self.history.current, self.history.visibility = cloud, visibility
        self.cancel_path()
        self.viewport.replace_points(cloud, visibility)
        self.set_selection(None)

    def finish_path(self):
        started = perf_counter()
        vertices = self.vertices[:]
        if self.mode == "rectangle" and len(vertices) == 2:
            a, b = vertices
            vertices = [a, QPointF(b.x(), a.y()), b, QPointF(a.x(), b.y())]
        self.cancel_path()
        if len({(point.x(), point.y()) for point in vertices}) < 3:
            return
        shape = tuple((point.x(), point.y()) for point in vertices)
        if max(x for x, _ in shape) - min(x for x, _ in shape) < 2:
            return
        if max(y for _, y in shape) - min(y for _, y in shape) < 2:
            return
        metrics = {}
        self.start_selection(
            ROI_MODE_NAMES[self.mode],
            partial(projected_roi, self.history.current, self.viewport.camera_key(), shape,
                    rectangle=self.mode == "rectangle", metrics=metrics),
            vertex_count=len(shape) if self.mode != "rectangle" else None, metrics=metrics, started=started,
        )

    def eventFilter(self, widget, event):
        # During Qt teardown the C++ widget can outlive its Python viewport wrapper.
        if getattr(widget, "roi", None) is not self:
            return False
        kind = event.type()
        if kind == QEvent.Type.Resize:
            self.cancel_path()
        if kind == QEvent.Type.KeyPress and not self.task:
            if event.key() == Qt.Key.Key_Escape:
                if self.vertices:
                    self.cancel_path()
                else:
                    self.status = ""
                    self.set_selection(None)
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.vertices and self.mode == "polygon":
                self.finish_path()
                return True
        if not widget.sample_visible or self.mode == "navigate":
            return False
        if kind == QEvent.Type.MouseMove and self.vertices:
            position = event.position()
            if self.mode == "lasso" and (position - self.vertices[-1]).manhattanLength() >= 4:
                self.vertices.append(position)
            self.hover = position
            widget.update_view()
            return True
        if kind not in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick):
            return bool(self.vertices) and kind == QEvent.Type.Wheel
        if event.button() != Qt.MouseButton.LeftButton:
            return bool(self.vertices)
        if self.task or not self.history.visible_count:
            return True
        position = event.position()
        if kind == QEvent.Type.MouseButtonPress:
            if widget.drag_button is not None:
                return True
            widget.cancel_navigation()
            widget.setFocus(Qt.FocusReason.MouseFocusReason)
            if self.mode == "polygon":
                self.vertices.append(position)
            else:
                self.vertices = [position]
            self.hover = position
            widget.update_view()
        elif kind == QEvent.Type.MouseButtonDblClick and self.mode == "polygon":
            if self.vertices and position != self.vertices[-1]:
                self.vertices.append(position)
            self.finish_path()
        elif kind == QEvent.Type.MouseButtonRelease and self.mode != "polygon" and self.vertices:
            self.vertices.append(position)
            self.finish_path()
        return True

    def paint(self, painter, camera):
        if not self.viewport.sample_visible:
            return
        if self.highlight is not None:
            if camera != self.highlight_camera:
                rotation, scale, center = camera_projection(*camera)
                xy = self.highlight @ (np.asarray(rotation)[:, :2] * scale) + center
                visible = xy[((xy >= 0) & (xy < camera[:2])).all(axis=1)]
                self.highlight_polygon = QPolygonF([QPointF(x, y) for x, y in visible])
                self.highlight_camera = camera
            painter.setPen(QPen(QColor("#ffad52"), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawPoints(self.highlight_polygon)
        if not self.vertices:
            return
        painter.setPen(QPen(QColor("#ffb66e"), 1.5, Qt.PenStyle.DashLine))
        painter.setBrush(QColor(255, 170, 78, 35))
        end = self.hover if self.hover is not None else self.vertices[-1]
        if self.mode == "rectangle":
            painter.drawRect(QRectF(self.vertices[0], end).normalized())
        else:
            path = QPolygonF([*self.vertices, end])
            if len(path) > 2:
                painter.drawPolygon(path)
            else:
                painter.drawPolyline(path)


class RoiToolbar(QFrame):
    def __init__(self, roi):
        super().__init__()
        self.roi = roi
        self.setObjectName("roiToolbar")
        row = QHBoxLayout(self)
        row.setContentsMargins(6, 3, 6, 3)
        row.setSpacing(2)
        group = QButtonGroup(self)
        for key, mode, title, glyph, tip in (
            ("Navigate", "navigate", "移动", "roi-move", "左键旋转，右键平移，滚轮缩放"),
            ("Rectangle", "rectangle", "矩形", "roi-rectangle", "左键拖动绘制矩形选区"),
            ("Polygon", "polygon", "多边形", "roi-polygon", "左键点击添加顶点，双击或按回车完成"),
            ("Lasso", "lasso", "套索", "roi-lasso", "按住左键绘制自由选区，松开完成"),
        ):
            control = self.button(row, key, title, glyph, tip, partial(roi.set_mode, mode))
            control.setCheckable(True)
            control.setChecked(mode == roi.mode)
            group.addButton(control)
        self.modes = group
        row.addSpacing(6)
        self.crop = self.button(row, "Crop", "裁剪", "roi-crop", "仅保留选中的点", partial(roi.apply, True))
        self.delete = self.button(row, "Delete", "擦除", "roi-delete", "在当前会话中隐藏选中的点，可撤销", partial(roi.apply, False))
        self.inverse = self.button(row, "Invert", "反选", "roi-invert", "反选当前点云中的所有点", roi.invert)
        row.addSpacing(6)
        self.undo = self.button(row, "Undo", "撤销", "roi-undo", "撤销最近一次编辑", partial(roi.restore, undo=True))
        self.redo = self.button(row, "Redo", "重做", "roi-redo", "重做最近一次撤销的编辑", partial(roi.restore, undo=False))
        self.caption = QLabel()
        self.caption.setObjectName("roiStatus")
        row.addSpacing(6)
        row.addWidget(self.caption)
        roi.changed.connect(self.refresh)
        self.refresh()

    @staticmethod
    def button(row, key, title, glyph, tip, callback):
        widget = QToolButton()
        widget.setObjectName(f"roi{key}")
        widget.setText(title)
        widget.setToolTip(tip)
        widget.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        set_button_icon(widget, glyph, 17)
        widget.clicked.connect(lambda: callback())
        row.addWidget(widget)
        return widget

    def refresh(self):
        roi = self.roi
        count = roi.history.visible_count
        ready = roi.task is None
        can_select = ready and roi.viewport.sample_visible and count > 0
        for button in self.modes.buttons():
            button.setEnabled(can_select)
        self.inverse.setEnabled(can_select)
        self.crop.setEnabled(can_select and 0 < roi.selection_count < count)
        self.delete.setEnabled(can_select and roi.selection_count > 0)
        self.undo.setEnabled(ready and bool(roi.history.undo))
        self.redo.setEnabled(ready and bool(roi.history.redo))
        caption = roi.status or f"已选 {roi.selection_count:,} / {count:,} 点"
        self.caption.setText(caption)
        self.caption.setToolTip(f"{caption}。按 Esc 清除选区。选区沿视线穿透点云，编辑仅在当前会话中生效。")
