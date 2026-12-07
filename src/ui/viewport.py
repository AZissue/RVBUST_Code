from functools import partial
from math import cos, hypot, isfinite, pi, sin
from threading import Event

from PySide6.QtCore import QEvent, QLineF, QPointF, QRectF, QThreadPool, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication, QLinearGradient, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QVBoxLayout, QWidget

from src.project.geometry import INTERACTION_TRIANGLES, Mesh, PointCloud

from .background_task import BackgroundTask
from .geometry_render import (
    DEFAULT_ROTATION, camera_projection, orbit_rotation, pick_mesh_depth, pick_point_cloud,
    project_vector, render_geometry,
)
from .geometry_overlay import fit_scene, layer_depth, render_layers
from .point_cloud_roi import PointCloudRoi, RoiHistory
from .mesh_boundary_view import BoundaryView
from .render_settings import RenderSettings


VIEW_CONTROLS = "左键拖动旋转 · 右键拖动平移 · 双击中键设置旋转中心 · 滚轮缩放"
POINT_CLOUD_MAX_ZOOM = 8.0
MESH_MAX_ZOOM = 64.0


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
    boundary_clicked = Signal(object)

    def __init__(self, faces=None, points=(), *, render_settings=None, roi_history=None, enable_roi=True,
                 patch_start=None, defer_gpu=False):
        super().__init__()
        self.setObjectName("partViewport")
        self.setMinimumSize(360, 300)
        self.setAccessibleName("工件三维演示视窗")
        self.setToolTip(VIEW_CONTROLS)
        self.faces = flange_faces() if faces is None else faces
        self.imported = faces is not None
        self.settings = render_settings if render_settings is not None else RenderSettings()
        self.interaction_faces = self.interaction_mesh(self.faces)
        self.patch_start = patch_start
        self.boundary_data = self.boundary_frame = self.selected_boundary = None
        self.measurement_overlay = self.measurement_box = None
        self.roi = None
        if enable_roi and isinstance(points, PointCloud):
            history = roi_history if roi_history is not None else RoiHistory(points)
            points = history.current
            self.roi = PointCloudRoi(self, history)
        self.configure_points(points, self.roi.history.visibility if self.roi is not None else None)
        self.gpu_surface = None
        self.use_gpu = self.settings.gpu_enabled and isinstance(points, PointCloud)
        self.sample_visible = self.roi is not None or bool(len(self.faces) or len(self.points))
        self.overlay_layers = ()
        self.overlay_scene = None
        self.overlay_points_on_top = False
        self.overlay_notice = ""
        self.overlay_revision = 0
        self.overlay_pending = None
        self.overlay_frame = None
        self.overlay_engine = None
        self.overlay_failed = None
        self.overlay_degraded = False
        self.frame = None
        self.frame_key = None
        self.interaction_frame = None
        self.interaction_key = None
        self.failed_key = None
        self.pending_key = None
        self.cancel_frame = None
        self.drag_origin = None
        self.drag_button = None
        self.drag_changed_view = False
        self.wheel_settle = QTimer(self)
        self.wheel_settle.setSingleShot(True)
        self.wheel_settle.setInterval(140)
        self.wheel_settle.timeout.connect(self.update_view)
        self.reset_view()
        if self.use_gpu and len(points) and not defer_gpu:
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
        self.cancel_navigation()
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
        self.cancel_overlay_render()
        if self.cancel_frame is not None:
            self.cancel_frame.set()
        self.close_gpu()
        super().closeEvent(event)

    def update_view(self):
        if self.gpu_surface is not None:
            self.gpu_surface.update()
        else:
            self.update()

    def reset_view(self):
        if self.overlay_layers:
            self.overlay_scene = fit_scene(self.overlay_layers)
            self.overlay_revision += 1
        if self.roi is not None:
            self.roi.cancel_path()
        self.cancel_navigation()
        self.rotation = DEFAULT_ROTATION
        self.zoom = 1.0
        self.pan = QPointF()
        self.pivot = (0.0, 0.0, 0.0)
        self.update_view()

    def set_sample_visible(self, visible):
        if not visible:
            self.cancel_navigation()
        self.sample_visible = visible
        if not visible and self.cancel_frame is not None:
            self.cancel_frame.set()
        if self.roi is not None:
            self.roi.cancel_path()
            self.roi.changed.emit()
        self.update_view()

    def hideEvent(self, event):
        self.cancel_navigation()
        self.cancel_overlay_render()
        if self.cancel_frame is not None:
            self.cancel_frame.set()
        super().hideEvent(event)

    def cancel_navigation(self):
        if self.drag_button is not None:
            selecting = self.roi is not None and self.roi.mode != "navigate"
            self.setCursor(Qt.CursorShape.CrossCursor if selecting else Qt.CursorShape.ArrowCursor)
        self.drag_button = self.drag_origin = None
        self.drag_changed_view = False
        self.wheel_settle.stop()

    def leaveEvent(self, event):
        if isinstance(self.points, PointCloud):
            self.cancel_navigation()
            self.update_view()
        super().leaveEvent(event)

    def event(self, event):
        if (event.type() in (QEvent.Type.UngrabMouse, QEvent.Type.WindowDeactivate)
                and isinstance(getattr(self, "points", None), PointCloud)):
            self.cancel_navigation()
            self.update_view()
        return super().event(event)

    def mousePressEvent(self, event):
        if self.sample_visible and event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.RightButton):
            if self.drag_button is not None:
                event.accept()
                return
            self.drag_button = event.button()
            self.drag_origin = event.position()
            self.drag_changed_view = False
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
        if not delta.isNull():
            if self.drag_button == Qt.MouseButton.LeftButton:
                rotation = orbit_rotation(self.rotation, delta.x() * 0.012, delta.y() * 0.009)
                if rotation != self.rotation:
                    self.rotation = rotation
                    self.drag_changed_view = True
            else:
                self.pan += delta
                self.drag_changed_view = True
            self.update_view()
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == self.drag_button:
            hit_test = (self.boundary_data is not None and event.button() == Qt.MouseButton.LeftButton
                        and not self.drag_changed_view and not self.wheel_settle.isActive())
            self.drag_button = None
            self.drag_origin = None
            self.drag_changed_view = False
            self.unsetCursor()
            self.update_view()
            if hit_test and self.sample_visible and self.frame_key == self.camera_key() and self.boundary_frame:
                position = event.position()
                self.boundary_clicked.emit(self.boundary_frame.pick((position.x(), position.y())))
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
        self.cancel_navigation()
        key = self.camera_key()
        rotation, scale, (cx, cy) = camera_projection(*key)
        x, y = (position.x() - cx) / scale, (position.y() - cy) / scale
        old_x, old_y, old_depth = project_vector(self.pivot, rotation)
        pivot = None
        depth = None
        if self.overlay_layers:
            pivot = layer_depth(self.overlay_layers, self.overlay_scene, rotation, scale, (cx, cy),
                                (position.x(), position.y()))
        elif len(self.settled_points):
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
            faces = self.faces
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
        limit = self.zoom_limit()
        steps = max(-100, min(100, event.angleDelta().y() / 120))
        zoom = max(0.55, min(limit, self.zoom * 1.15 ** steps))
        if zoom != self.zoom:
            self.zoom = zoom
            if self.cancel_frame is not None:
                self.cancel_frame.set()
            self.wheel_settle.start()
            self.update_view()
        event.accept()

    def zoom_limit(self):
        if self.overlay_layers:
            return (MESH_MAX_ZOOM if any(isinstance(layer.geometry, Mesh) for layer in self.overlay_layers)
                    else POINT_CLOUD_MAX_ZOOM)
        if isinstance(self.faces, Mesh):
            return MESH_MAX_ZOOM
        return POINT_CLOUD_MAX_ZOOM if isinstance(self.points, PointCloud) else 2.35

    def cancel_overlay_render(self):
        if self.overlay_engine is not None:
            self.overlay_engine.set()

    def set_overlay(self, layers, scene=None, *, points_on_top=False, notice=""):
        self.cancel_overlay_render()
        self.overlay_revision += 1
        self.overlay_layers = layers
        self.overlay_scene = scene
        self.overlay_points_on_top = points_on_top
        self.overlay_notice = notice
        self.overlay_failed = self.overlay_frame = None
        self.overlay_degraded = False
        if layers:
            self.close_gpu()
            if self.cancel_frame is not None:
                self.cancel_frame.set()
        elif self.use_gpu and self.gpu_surface is None and len(self.points):
            self.setup_gpu(self.points, automatic=self.settings.mode == "auto")
            if self.gpu_surface is not None:
                self.gpu_surface.show()
        self.update_view()

    def overlay_frame_for_camera(self, camera):
        interactive = self.drag_origin is not None or self.wheel_settle.isActive()
        key = (self.overlay_revision, camera, interactive)
        if self.overlay_pending is not None:
            revision, pending_camera, was_interactive = self.overlay_pending
            if revision != key[0] or (not was_interactive and pending_camera != camera):
                self.cancel_overlay_render()
        if self.overlay_frame is not None and self.overlay_frame[0] == key:
            return self.overlay_frame
        if self.overlay_pending is None and self.overlay_failed != key:
            self.overlay_engine = Event()
            self.overlay_pending = key
            budget = self.settings.drag_points if interactive else self.settings.settled_points
            task = BackgroundTask(partial(
                self.render_overlay_frame, self.overlay_layers, camera, budget,
                scene=self.overlay_scene, points_on_top=self.overlay_points_on_top,
                interaction=interactive, cancelled=self.overlay_engine,
            ))
            task.signals.finished.connect(self.finish_overlay, Qt.ConnectionType.QueuedConnection)
            QThreadPool.globalInstance().start(task)
        if self.overlay_frame is not None:
            revision, frame_camera, _ = self.overlay_frame[0]
            if revision == key[0] and (frame_camera == camera or interactive or self.overlay_failed == key):
                return self.overlay_frame
        return None

    @staticmethod
    def render_overlay_frame(layers, camera, budget, *, scene, points_on_top, interaction, cancelled):
        arguments = dict(scene=scene, points_on_top=points_on_top, cancelled=cancelled)
        try:
            return render_layers(layers, camera, budget, interaction=interaction, **arguments), False
        except MemoryError:
            if cancelled.is_set():
                return None
            return render_layers(layers, camera, min(budget, 32768), interaction=True, **arguments), True

    def finish_overlay(self, result, error):
        key = self.overlay_pending
        cancelled = self.overlay_engine.is_set()
        self.overlay_pending = self.overlay_engine = None
        if (not cancelled and key[0] == self.overlay_revision
                and (key[2] or key[1] == self.camera_key())):
            if result is not None and result[0] is not None:
                image, self.overlay_degraded = result
                self.overlay_frame = key, image
            elif error:
                self.overlay_failed = key
                self.frame_failed.emit(f"叠加预览失败，请减少显示对象 · {error}")
        self.update()

    def paintEvent(self, event):
        if self.gpu_surface is not None:
            return
        with QPainter(self) as painter:
            ready = self.paint_scene(painter)
        if ready and self.roi is not None:
            self.roi.frame_drawn("CPU")

    def paint_scene(self, painter, *, draw_geometry=True, draw_axes=True, camera=None):
        camera = self.camera_key() if camera is None else camera
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        background = QLinearGradient(0, 0, 0, self.height())
        background.setColorAt(0, QColor("#1b1b1b"))
        background.setColorAt(1, QColor("#272727"))
        painter.fillRect(self.rect(), background)
        if self.overlay_layers and draw_geometry:
            frame_camera = self.draw_overlay_scene(painter, camera)
            if draw_axes:
                self.paint_overlays(painter, camera, show_pivot=False)
                if frame_camera is not None:
                    self.paint_navigation_pivot(painter, frame_camera)
            return frame_camera is not None
        ready = self.draw_scene(painter, camera, draw_geometry=draw_geometry)
        if draw_axes:
            self.paint_overlays(painter, camera)
        return ready

    def draw_overlay_scene(self, painter, camera):
        frame = self.overlay_frame_for_camera(camera)
        if frame is not None:
            (_, frame_camera, _), image = frame
            painter.drawImage(0, 0, image)
            return frame_camera
        if self.overlay_failed is None:
            painter.setPen(QColor("#d0d0d0"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "正在渲染叠加视图")
        return None

    def paint_overlays(self, painter, camera, *, show_pivot=True):
        self.draw_axes(painter, camera)
        if self.overlay_layers or (self.sample_visible and isinstance(self.faces, Mesh)):
            count = len(self.overlay_layers) or 1
            label = f"{self.zoom:.2f}×  ·  {count} 个可见对象"
            if self.overlay_points_on_top:
                label += "  ·  点云置顶"
            if self.overlay_notice:
                label += f"  ·  {self.overlay_notice}"
            if self.overlay_degraded:
                label += "  ·  内存不足，已使用轻量预览"
            painter.setPen(QColor("#ebebeb"))
            painter.drawText(self.rect().adjusted(12, 10, -12, -10),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, label)
        if (self.sample_visible and self.boundary_frame is not None and self.frame_key == camera
                and not self.drag_changed_view and not self.wheel_settle.isActive()
                and self.selected_boundary is not None):
            segments, ids = self.boundary_frame.visible_segments, self.boundary_frame.visible_ids
            selected = segments[ids == self.selected_boundary]
            if len(selected):
                painter.setPen(QPen(QColor("#ffbd61"), 2.5))
                painter.drawLines([QLineF(*a, *b) for a, b in selected])
        if self.roi is not None:
            self.roi.paint(painter, camera)
        if self.sample_visible and self.measurement_overlay is not None:
            self.measurement_overlay.paint(painter, camera)
        if self.sample_visible and self.measurement_box is not None:
            painter.setPen(QPen(QColor("#85caff"), 1, Qt.PenStyle.DashLine))
            painter.drawRect(self.measurement_box)
        if show_pivot:
            self.paint_navigation_pivot(painter, camera)

    def navigation_pivot_position(self, camera):
        if not (
            (self.overlay_layers or isinstance(self.points, (PointCloud,)) or isinstance(self.faces, Mesh))
            and self.sample_visible
            and (self.drag_changed_view or self.wheel_settle.isActive())
            and (self.roi is None or not self.roi.vertices)
        ):
            return None
        rotation, scale, (cx, cy) = camera_projection(*camera)
        x, y, _ = project_vector(camera[-1], rotation)
        x, y = cx + x * scale, cy + y * scale
        width, height = camera[:2]
        if isfinite(x) and isfinite(y) and 0 <= x < width and 0 <= y < height:
            return QPointF(x, y)
        return None

    def paint_navigation_pivot(self, painter, camera):
        position = self.navigation_pivot_position(camera)
        if position is None:
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipRect(QRectF(self.rect()), Qt.ClipOperation.IntersectClip)
        painter.setPen(QPen(QColor("#171a20"), 1))
        painter.setBrush(QColor("#ffe45c"))
        painter.drawEllipse(position, 5, 5)
        painter.restore()

    def draw_scene(self, painter, key, *, draw_geometry):
        width, height = key[:2]
        rotation, scale, (cx, cy) = camera_projection(*key)

        def transform(x, y, z):
            return project_vector((x, y, z), rotation)

        def project(vertex):
            x, y, depth = transform(*vertex)
            return QPointF(cx + x * scale, cy + y * scale), depth

        if not self.overlay_layers and not isinstance(self.points, PointCloud):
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
                if isinstance(self.faces, Mesh) and len(self.faces) > INTERACTION_TRIANGLES and self.frame_key != key:
                    if self.failed_key == key:
                        caption = "完整网格渲染失败"
                    elif self.pending_key == key:
                        caption = "正在渲染完整网格"
                    else:
                        caption = "等待渲染完整网格"
                    if frame is not None:
                        caption = f"简化预览 · {caption}"
                    painter.setPen(QColor("#d0d0d0"))
                    painter.drawText(self.rect().adjusted(12, 10, -12, -10),
                                     Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop, caption)
                return frame is not None
            else:
                self.draw_part(painter, project, transform)
        elif not show_geometry:
            painter.setPen(QColor("#b6b6b6"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "当前视图为空")
        return True

    def draw_axes(self, painter, camera):
        rotation = camera[2]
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

    def set_mesh_boundaries(self, data):
        if self.cancel_frame is not None:
            self.cancel_frame.set()
        self.boundary_data = data
        self.boundary_frame = self.selected_boundary = self.failed_key = None
        if data is not None:
            self.frame_key = None
        self.update_view()

    def replace_fill_mesh(self, faces, boundaries):
        self.faces = faces
        self.interaction_faces = self.interaction_mesh(faces)
        self.interaction_key = self.interaction_frame = self.frame_key = self.frame = None
        self.set_mesh_boundaries(boundaries)

    @staticmethod
    def interaction_mesh(faces):
        if isinstance(faces, Mesh) and len(faces) > INTERACTION_TRIANGLES:
            return faces.preview
        return faces

    @staticmethod
    def render_settled(faces, points, camera, cancelled, budget, visibility, boundaries, patch_start):
        image = render_geometry(faces, points, *camera, cancelled=cancelled, point_limit=budget,
                                point_visibility=visibility, patch_start=patch_start)
        if image is None or cancelled.is_set():
            return None
        overlay = BoundaryView.project(faces, *boundaries, camera, cancelled=cancelled) if boundaries is not None else None
        if overlay is not None:
            segments = overlay.visible_segments
            with QPainter(image) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                painter.setPen(QPen(QColor("#62ec9c"), 1.5))
                for start in range(0, len(segments), 4096):
                    if cancelled.is_set():
                        return None
                    painter.drawLines([QLineF(*a, *b) for a, b in segments[start:start + 4096]])
        return image, overlay

    def geometry_frame(self, key):
        if self.pending_key is not None and self.pending_key != key:
            self.cancel_frame.set()
        if key == self.frame_key:
            return self.frame
        if self.interaction_key != key:
            self.interaction_key = key
            self.interaction_frame = None
            if self.interaction_faces is not None:
                try:
                    self.interaction_frame = render_geometry(
                        self.interaction_faces, self.interaction_points, *key,
                        point_limit=self.drag_budget, point_cache=self.drag_preview_cache,
                        point_visibility=self.point_visibility,
                        patch_start=self.patch_start if self.interaction_faces is self.faces else None,
                    )
                except (MemoryError, RuntimeError):
                    pass
        interacting = self.drag_origin is not None or self.wheel_settle.isActive()
        if not interacting and self.pending_key is None and key != self.failed_key:
            self.pending_key = key
            self.cancel_frame = Event()
            self.frame_busy.emit(True)
            task = BackgroundTask(
                partial(
                    self.render_settled, self.faces, self.settled_points, key,
                    self.cancel_frame, self.settled_budget, self.point_visibility,
                    self.boundary_data, self.patch_start,
                )
            )
            task.signals.finished.connect(self.finish_frame, Qt.ConnectionType.QueuedConnection)
            QThreadPool.globalInstance().start(task)
        return self.interaction_frame

    def finish_frame(self, result, error):
        key = self.pending_key
        cancelled = self.cancel_frame.is_set()
        self.pending_key = self.cancel_frame = None
        self.frame_busy.emit(False)
        if not cancelled and self.sample_visible and key == self.camera_key():
            if result is not None:
                image, self.boundary_frame = result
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

