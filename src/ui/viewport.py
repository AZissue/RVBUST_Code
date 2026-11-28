from functools import partial
from math import cos, hypot, pi, sin
from threading import Event

from PySide6.QtCore import QPointF, QThreadPool, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QLinearGradient, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QVBoxLayout, QWidget

from src.project.geometry import PointCloud

from .background_task import BackgroundTask
from .geometry_render import (
    DEFAULT_ROTATION, camera_projection, orbit_rotation, pick_mesh_depth, pick_point_cloud,
    project_vector, render_geometry,
)
from .point_cloud_roi import PointCloudRoi, RoiHistory
from .render_settings import RenderSettings


VIEW_CONTROLS = "左键拖动旋转 · 右键拖动平移 · 双击中键设置旋转中心 · 滚轮缩放"


def flange_faces():
    # An original demonstration part in millimetres with no external assets.
    profile = (
        (53, 0), (56, 3), (56, 12), (53, 15), (36, 15), (34, 18),
        (34, 43), (31, 47), (27, 47), (27, 60), (24, 63), (16, 63),
        (13, 60), (13, 13), (16, 9), (16, 0), (53, 0),
    )
    faces = []

    def add_profile(points, count, center=(0, 0), tone=1.0):
        cx, cy = center
        for (r0, z0), (r1, z1) in zip(points, points[1:]):
            if z0 == z1 == 15:
                continue
            for i in range(count):
                a, b = 2 * pi * i / count, 2 * pi * (i + 1) / count
                mid = (a + b) / 2
                vertices = (
                    (cx + r0 * cos(a), cy + r0 * sin(a), z0),
                    (cx + r0 * cos(b), cy + r0 * sin(b), z0),
                    (cx + r1 * cos(b), cy + r1 * sin(b), z1),
                    (cx + r1 * cos(a), cy + r1 * sin(a), z1),
                )
                normal = ((z1 - z0) * cos(mid), (z1 - z0) * sin(mid), r0 - r1)
                length = ((z1 - z0) ** 2 + (r1 - r0) ** 2) ** 0.5
                faces.append((vertices, tuple(value / length for value in normal), tone))

    add_profile(profile, 64)
    for index in range(8):
        angle = index * pi / 4
        center_x, center_y = 45 * cos(angle), 45 * sin(angle)
        start, end = angle - pi / 8, angle + pi / 8
        boundary = (
            [(36 + 17 * i / 8, start) for i in range(8)]
            + [(53, start + (end - start) * i / 8) for i in range(8)]
            + [(53 - 17 * i / 8, end) for i in range(8)]
            + [(36, end - (end - start) * i / 8) for i in range(8)]
        )
        outer, rim, floor = [], [], []
        for radius, theta in boundary:
            x, y = radius * cos(theta), radius * sin(theta)
            dx, dy = x - center_x, y - center_y
            distance = hypot(dx, dy)
            hole_x = center_x + 5.4 * dx / distance
            hole_y = center_y + 5.4 * dy / distance
            outer.append((x, y, 15))
            rim.append((hole_x, hole_y, 15))
            floor.append((hole_x, hole_y, 6))

        for i in range(len(boundary)):
            j = (i + 1) % len(boundary)
            faces.append(((outer[i], outer[j], rim[j], rim[i]), (0, 0, 1), 1.0))
            nx = center_x - (rim[i][0] + rim[j][0]) / 2
            ny = center_y - (rim[i][1] + rim[j][1]) / 2
            length = hypot(nx, ny)
            faces.append(((rim[i], rim[j], floor[j], floor[i]), (nx / length, ny / length, 0), 0.65))
        faces.append((tuple(floor), (0, 0, 1), 0.32))
    return faces


class PartViewport(QWidget):
    frame_busy = Signal(bool)
    frame_failed = Signal(str)
    backend_changed = Signal(str, str)

    def __init__(self, faces=None, points=(), *, render_settings=None, roi_history=None, enable_roi=True):
        super().__init__()
        self.setObjectName("partViewport")
        self.setMinimumSize(360, 300)
        self.setAccessibleName("工件三维演示视窗")
        self.setToolTip(VIEW_CONTROLS)
        self.faces = flange_faces() if faces is None else faces
        self.imported = faces is not None
        self.settings = render_settings if render_settings is not None else RenderSettings()
        self.interaction_faces = getattr(self.faces, "preview", None) or self.faces
        self.roi = None
        if enable_roi and isinstance(points, PointCloud):
            history = roi_history if roi_history is not None else RoiHistory(points)
            points = history.current
            self.roi = PointCloudRoi(self, history)
        self.configure_points(points, self.roi.history.visibility if self.roi is not None else None)
        self.gpu_surface = None
        self.use_gpu = self.settings.gpu_enabled and isinstance(points, PointCloud)
        self.sample_visible = self.roi is not None or bool(len(self.faces) or len(self.points))
        self.frame = None
        self.frame_key = None
        self.interaction_frame = None
        self.interaction_key = None
        self.failed_key = None
        self.pending_key = None
        self.cancel_frame = None
        self.drag_origin = None
        self.drag_button = None
        self.wheel_settle = QTimer(self)
        self.wheel_settle.setSingleShot(True)
        self.wheel_settle.setInterval(140)
        self.wheel_settle.timeout.connect(self.update_view)
        self.reset_view()
        if self.use_gpu and len(points):
            self.setup_gpu(points, automatic=self.settings.mode == "auto")

    def configure_points(self, points, visibility):
        self.points = points
        self.point_visibility = visibility
        self.spatial_preview = isinstance(points, PointCloud) and points.spatial_index is not None
        self.drag_budget = self.settings.drag_points if self.spatial_preview else None
        self.settled_budget = self.settings.settled_points if self.spatial_preview else None
        self.drag_preview_cache = {} if self.spatial_preview else None
        if isinstance(points, PointCloud) and not self.spatial_preview:
            self.settled_points = points.sampled(self.settings.settled_points, visibility=visibility)
            self.interaction_points = points.sampled(self.settings.drag_points, visibility=visibility)
        else:
            self.settled_points = self.interaction_points = points

    def replace_points(self, points, visibility=None):
        cloud_changed = points is not self.points
        if cloud_changed:
            self.close_gpu()
        if self.cancel_frame is not None:
            self.cancel_frame.set()
        self.frame = self.frame_key = self.failed_key = None
        self.interaction_frame = self.interaction_key = None
        self.configure_points(points, visibility)
        if cloud_changed and self.use_gpu and len(points):
            self.setup_gpu(points, automatic=self.settings.mode == "auto")
            self.gpu_surface.show()
        self.update_view()

    def setup_gpu(self, points, *, automatic):
        if QGuiApplication.platformName() in ("offscreen", "minimal"):
            self.use_gpu = False
            QTimer.singleShot(0, lambda: self.gpu_failed("当前窗口平台不支持 OpenGL。"))
            return
        from .gpu_point_cloud import GpuPointCloud

        self.gpu_surface = GpuPointCloud(self, points, automatic=automatic)
        self.gpu_surface.ready.connect(self.gpu_ready, Qt.ConnectionType.QueuedConnection)
        self.gpu_surface.failed.connect(self.gpu_failed, Qt.ConnectionType.QueuedConnection)
        self.gpu_surface.slow.connect(self.gpu_slow, Qt.ConnectionType.QueuedConnection)
        layout = self.layout()
        if layout is None:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.gpu_surface)

    def gpu_ready(self, renderer):
        if self.sender() is self.gpu_surface and self.gpu_surface is not None:
            name = "GPU 全量 · 自动" if self.gpu_surface.automatic else "GPU 全量"
            self.backend_changed.emit(name, renderer)

    def gpu_failed(self, reason):
        if self.sender() is not None and self.sender() is not self.gpu_surface:
            return
        self.use_gpu = False
        self.close_gpu()
        self.backend_changed.emit("CPU 预览 · GPU 不可用", reason)
        self.update_view()

    def gpu_slow(self, reason):
        if self.sender() is not self.gpu_surface:
            return
        self.use_gpu = False
        self.close_gpu()
        self.backend_changed.emit("CPU 预览 · 自动", reason)
        self.update_view()

    def close_gpu(self):
        surface, self.gpu_surface = self.gpu_surface, None
        if surface is not None:
            self.layout().removeWidget(surface)
            surface.shutdown()
            surface.hide()
            surface.deleteLater()

    def closeEvent(self, event):
        self.close_gpu()
        super().closeEvent(event)

    def update_view(self):
        if self.gpu_surface is not None:
            self.gpu_surface.update()
        else:
            self.update()

    def reset_view(self):
        if self.roi is not None:
            self.roi.cancel_path()
        self.wheel_settle.stop()
        self.rotation = DEFAULT_ROTATION
        self.zoom = 1.0
        self.pan = QPointF()
        self.pivot = (0.0, 0.0, 0.0)
        self.update_view()

    def set_sample_visible(self, visible):
        self.sample_visible = visible
        if not visible and self.cancel_frame is not None:
            self.cancel_frame.set()
        if self.roi is not None:
            self.roi.cancel_path()
            self.roi.changed.emit()
        self.update_view()

    def hideEvent(self, event):
        if self.cancel_frame is not None:
            self.cancel_frame.set()
        super().hideEvent(event)

    def mousePressEvent(self, event):
        if self.sample_visible and event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton):
            if self.drag_button is not None:
                event.accept()
                return
            self.drag_button = event.button()
            self.drag_origin = event.position()
            if self.cancel_frame is not None:
                self.cancel_frame.set()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.drag_origin is None:
            super().mouseMoveEvent(event)
            return
        delta = event.position() - self.drag_origin
        self.drag_origin = event.position()
        if self.drag_button == Qt.MouseButton.LeftButton:
            self.rotation = orbit_rotation(self.rotation, delta.x() * 0.012, delta.y() * 0.009)
        else:
            self.pan += delta
        self.update_view()
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == self.drag_button:
            self.drag_button = None
            self.drag_origin = None
            self.unsetCursor()
            self.update_view()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.sample_visible and event.button() == Qt.MouseButton.MiddleButton:
            self.set_rotation_center(event.position())
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def set_rotation_center(self, position):
        key = self.camera_key()
        rotation, scale, (cx, cy) = camera_projection(*key)
        x, y = (position.x() - cx) / scale, (position.y() - cy) / scale
        old_x, old_y, old_depth = project_vector(self.pivot, rotation)
        pivot = None
        depth = None
        if len(self.settled_points):
            points = self.settled_points if self.gpu_surface is not None or self.frame_key == key else self.interaction_points
            if self.spatial_preview:
                px, py = position.x(), position.y()
                points = points.preview_for_view(
                    min(self.settled_budget, 65536), rotation, scale, (cx, cy),
                    (px - 5, py - 5, px + 5, py + 5),
                    visibility=self.point_visibility,
                )
            pivot = pick_point_cloud(points, rotation, scale, (cx, cy), (position.x(), position.y()))
        elif self.imported:
            faces = self.faces if self.frame_key == key else self.interaction_faces
            for start in range(0, len(faces), 65536):
                triangles = faces.vertices[faces.triangles[start:start + 65536]]
                hit = pick_mesh_depth(triangles, rotation, x, y)
                if hit is not None and (depth is None or hit > depth):
                    depth = hit
        else:
            import numpy as np

            triangles = [
                (vertices[0], vertices[index], vertices[index + 1])
                for vertices, normal, _ in self.faces
                if project_vector(normal, rotation)[2] > 0
                for index in range(1, len(vertices) - 1)
            ]
            if triangles:
                depth = pick_mesh_depth(np.asarray(triangles), rotation, x, y)

        if pivot is None:
            # An empty-space click uses the plane through the previous center.
            pivot = project_vector((x, y, old_depth if depth is None else depth), tuple(zip(*rotation)))

        pivot_x, pivot_y, _ = project_vector(pivot, rotation)
        # Keep the image stationary as the camera starts orbiting the new center.
        self.pan += QPointF((pivot_x - old_x) * scale, (pivot_y - old_y) * scale)
        self.pivot = pivot
        self.update_view()

    def wheelEvent(self, event):
        if not self.sample_visible:
            super().wheelEvent(event)
            return
        zoom = max(0.55, min(2.35, self.zoom * (1.15 ** (event.angleDelta().y() / 120))))
        if zoom != self.zoom:
            self.zoom = zoom
            if self.cancel_frame is not None:
                self.cancel_frame.set()
            self.wheel_settle.start()
            self.update_view()
        event.accept()

    def paintEvent(self, event):
        if self.gpu_surface is not None:
            return
        with QPainter(self) as painter:
            self.paint_scene(painter)

    def paint_scene(self, painter, *, draw_geometry=True, draw_axes=True):
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        background = QLinearGradient(0, 0, 0, self.height())
        background.setColorAt(0, QColor("#1b1b1b"))
        background.setColorAt(1, QColor("#272727"))
        painter.fillRect(self.rect(), background)
        self.draw_scene(painter, draw_geometry=draw_geometry)
        if draw_axes:
            self.draw_axes(painter)
            self.paint_roi(painter)

    def paint_roi(self, painter):
        if self.roi is not None:
            self.roi.paint(painter)

    def draw_scene(self, painter, *, draw_geometry):
        key = self.camera_key()
        width, height = key[:2]
        rotation, scale, (cx, cy) = camera_projection(*key)

        def transform(x, y, z):
            return project_vector((x, y, z), rotation)

        def project(vertex):
            x, y, depth = transform(*vertex)
            return QPointF(cx + x * scale, cy + y * scale), depth

        painter.setPen(QPen(QColor("#383838"), 1))
        for tick in range(-140, 141, 14):
            painter.drawLine(project((tick, -140, -1))[0], project((tick, 140, -1))[0])
            painter.drawLine(project((-140, tick, -1))[0], project((140, tick, -1))[0])

        grid_fade = QLinearGradient(0, 0, 0, height * 0.65)
        grid_fade.setColorAt(0, QColor(27, 27, 27, 220))
        grid_fade.setColorAt(1, QColor(27, 27, 27, 0))
        painter.fillRect(self.rect(), grid_fade)

        show_geometry = self.sample_visible and (self.roi is None or self.roi.history.visible_count > 0)
        if show_geometry and draw_geometry:
            if self.imported:
                frame = self.geometry_frame(key)
                if frame is not None:
                    painter.drawImage(0, 0, frame)
            else:
                self.draw_part(painter, project, transform)
        elif not show_geometry:
            painter.setPen(QColor("#b6b6b6"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "当前视图为空")

    def draw_axes(self, painter):
        rotation, _, _ = camera_projection(*self.camera_key())
        origin = QPointF(39, self.height() - 35)
        for direction, color, label in (
            ((1, 0, 0), "#ef777e", "X"),
            ((0, 1, 0), "#c6c6c6", "Y"),
            ((0, 0, 1), "#8d8d8d", "Z"),
        ):
            x, y, _ = project_vector(direction, rotation)
            tip = origin + QPointF(x * 22, y * 22)
            painter.setPen(QPen(QColor(color), 1.6))
            painter.drawLine(origin, tip)
            painter.drawText(tip + QPointF(4, -2), label)

    def camera_key(self):
        return (
            self.width(), self.height(), self.rotation, self.zoom,
            (self.pan.x(), self.pan.y()), self.pivot,
        )

    def geometry_frame(self, key):
        if self.pending_key is not None and self.pending_key != key:
            self.cancel_frame.set()
        if key == self.frame_key:
            return self.frame
        if self.interaction_key != key:
            self.interaction_key = key
            try:
                self.interaction_frame = render_geometry(
                    self.interaction_faces, self.interaction_points, *key,
                    point_limit=self.drag_budget, point_cache=self.drag_preview_cache,
                    point_visibility=self.point_visibility,
                )
            except (MemoryError, RuntimeError):
                self.interaction_frame = None
        interacting = self.drag_origin is not None or self.wheel_settle.isActive()
        if not interacting and self.pending_key is None and key != self.failed_key:
            self.pending_key = key
            self.cancel_frame = Event()
            self.frame_busy.emit(True)
            task = BackgroundTask(
                partial(
                    render_geometry, self.faces, self.settled_points, *key,
                    cancelled=self.cancel_frame, point_limit=self.settled_budget,
                    point_visibility=self.point_visibility,
                )
            )
            task.signals.finished.connect(self.finish_frame, Qt.ConnectionType.QueuedConnection)
            QThreadPool.globalInstance().start(task)
        return self.interaction_frame

    def finish_frame(self, image, error):
        key = self.pending_key
        cancelled = self.cancel_frame.is_set()
        self.pending_key = self.cancel_frame = None
        self.frame_busy.emit(False)
        if not cancelled and self.sample_visible and key == self.camera_key():
            if image is not None:
                self.frame, self.frame_key = image, key
                self.failed_key = None
            elif error is not None:
                self.failed_key = key
                self.frame_failed.emit(error)
        self.update()

    def draw_part(self, painter, project, transform):
        visible_faces = []
        for vertices, normal, tone in self.faces:
            nx, ny, nz = transform(*normal)
            if nz <= 0:
                continue
            light = max(0, -0.42 * nx - 0.64 * ny + 0.64 * nz)
            brightness = (0.52 + 0.52 * light) * tone
            color = QColor(*(min(255, round(channel * brightness)) for channel in (205, 76, 83)))
            projected = [project(vertex) for vertex in vertices]
            depth = sum(vertex[1] for vertex in projected) / len(projected)
            visible_faces.append((depth, QPolygonF([point for point, _ in projected]), color))

        # Opaque faces are drawn back to front so the bore and flange read in depth.
        for _, polygon, color in sorted(visible_faces, key=lambda face: face[0]):
            painter.setPen(QPen(color, 0.75))
            painter.setBrush(color)
            painter.drawPolygon(polygon)

