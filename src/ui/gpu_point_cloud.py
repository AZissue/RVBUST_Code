from time import perf_counter

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtGui import QMatrix4x4, QPainter, QSurfaceFormat
from PySide6.QtOpenGL import (
    QOpenGLBuffer, QOpenGLShader, QOpenGLShaderProgram, QOpenGLVertexArrayObject,
)
from PySide6.QtOpenGLWidgets import QOpenGLWidget

from .geometry_render import camera_projection


GL_POINTS = 0
GL_DEPTH_BUFFER_BIT = 0x0100
GL_RENDERER = 0x1F01
GL_DEPTH_TEST = 0x0B71
GL_LEQUAL = 0x0203
GL_FLOAT = 0x1406
GL_UNSIGNED_BYTE = 0x1401
GL_PROGRAM_POINT_SIZE = 0x8642
POINTS_PER_BUFFER = 1000000
AUTO_FRAME_BUDGET_MS = 40

VERTEX_SHADER = """
#version 330 core
in vec3 position;
in vec4 bgra;
in float pointVisible;
uniform mat4 camera;
uniform float pointSize;
uniform bool useVisibility;
out vec3 rgb;
void main() {
    gl_Position = useVisibility && pointVisible == 0.0
        ? vec4(2.0, 2.0, 2.0, 1.0)
        : camera * vec4(position, 1.0);
    gl_PointSize = pointSize;
    rgb = bgra.bgr;
}
"""

FRAGMENT_SHADER = """
#version 330 core
in vec3 rgb;
out vec4 color;
void main() {
    color = vec4(rgb, 1.0);
}
"""


class GpuPointCloud(QOpenGLWidget):
    ready = Signal(str)
    failed = Signal(str)
    slow = Signal(str)

    def __init__(self, viewport, points, *, automatic=False):
        super().__init__(viewport)
        self.viewport = viewport
        self.points = points
        self.automatic = automatic
        self.point_size = 2.0
        self.benchmark_pending = automatic
        self.buffers = []
        self.visibility_buffers = {}
        self.visibility = None
        self.uploaded = 0
        self.upload_time = 0.0
        self.roi_frame = None
        self.frameSwapped.connect(self.report_roi_frame)
        self.program = None
        self.array = None
        self.renderer = ""
        self.failure = False
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        surface = QSurfaceFormat()
        surface.setRenderableType(QSurfaceFormat.RenderableType.OpenGL)
        surface.setVersion(3, 3)
        surface.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
        surface.setDepthBufferSize(24)
        self.setFormat(surface)

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(150, self.verify_context)

    def verify_context(self):
        if self.isVisible() and not self.isValid():
            self.fail("无法创建 OpenGL 上下文。")

    def initializeGL(self):
        try:
            context = self.context()
            context.aboutToBeDestroyed.connect(self.release_resources)
            self.functions = context.functions()
            self.renderer = self.functions.glGetString(GL_RENDERER) or ""
            if not self.renderer or any(
                name in self.renderer.lower()
                for name in ("llvmpipe", "softpipe", "gdi generic", "swiftshader", "software rasterizer")
            ):
                self.fail(f"当前 OpenGL 渲染器不支持硬件加速：{self.renderer}")
                return
            self.program = QOpenGLShaderProgram()
            shader = QOpenGLShader.ShaderTypeBit
            if not (
                self.program.addShaderFromSourceCode(shader.Vertex, VERTEX_SHADER)
                and self.program.addShaderFromSourceCode(shader.Fragment, FRAGMENT_SHADER)
                and self.program.link()
            ):
                self.fail(self.program.log())
                return
            self.array = QOpenGLVertexArrayObject()
            if not self.array.create():
                self.fail("无法创建 OpenGL 顶点数组。")
                return
        except RuntimeError as error:
            self.fail(str(error))

    def upload_chunk(self):
        import numpy as np

        stop = min(self.uploaded + POINTS_PER_BUFFER, len(self.points))
        count = stop - self.uploaded
        batch = slice(self.uploaded, stop)
        vertices = np.empty(count, dtype=[("position", "<f4", 3), ("color", "<u4")])
        vertices["position"] = self.points.positions[batch]
        vertices["color"] = self.points.argb[batch] if self.points.argb is not None else 0xFF79C7E9
        buffer = QOpenGLBuffer()
        if not buffer.create() or not buffer.bind():
            buffer.destroy()
            raise RuntimeError("无法创建 GPU 点云缓冲。")
        buffer.allocate(vertices.tobytes(), vertices.nbytes)
        if self.functions.glGetError():
            buffer.destroy()
            raise RuntimeError("无法将点云上传到 GPU。")
        buffer.release()
        self.buffers.append((buffer, count))
        self.uploaded = stop
        if stop == len(self.points) and not self.automatic:
            self.ready.emit(self.renderer)
        elif stop < len(self.points):
            self.update()

    def paintGL(self):
        self.roi_frame = None
        if self.failure or self.array is None:
            return
        try:
            if self.uploaded < len(self.points):
                started = perf_counter()
                self.upload_chunk()
                self.upload_time += perf_counter() - started
            camera = self.viewport.camera_key()
            with QPainter(self) as painter:
                self.viewport.paint_scene(painter, draw_geometry=False, draw_axes=False, camera=camera)
                visibility = self.viewport.point_visibility
                if (self.uploaded == len(self.points) and self.viewport.sample_visible
                        and (visibility is None or visibility.count > 0)):
                    painter.beginNativePainting()
                    try:
                        if self.benchmark_pending:
                            self.benchmark_frame(camera)
                        else:
                            self.draw_cloud(camera)
                    finally:
                        painter.endNativePainting()
                self.viewport.paint_overlays(painter, camera, show_pivot=self.uploaded == len(self.points))
            if not self.failure and self.uploaded == len(self.points) and self.viewport.roi is not None:
                self.roi_frame = self.viewport.roi.pending_frame
        except (MemoryError, RuntimeError) as error:
            self.fail(str(error) or "GPU 点云绘制失败。")

    def report_roi_frame(self):
        roi = self.viewport.roi
        if (self.roi_frame is not None and self.viewport.gpu_surface is self
                and roi is not None and roi.pending_frame is self.roi_frame):
            roi.frame_drawn("GPU")

    def benchmark_frame(self, camera):
        # Measure completed drawing once per candidate without framebuffer readback.
        self.functions.glFinish()
        start = perf_counter()
        self.draw_cloud(camera)
        self.functions.glFinish()
        elapsed_ms = (perf_counter() - start) * 1000
        if self.failure:
            return
        if elapsed_ms <= AUTO_FRAME_BUDGET_MS:
            self.benchmark_pending = False
            self.ready.emit(f"{self.renderer} · {elapsed_ms:.1f} ms · 点大小 {self.point_size:g} px")
        elif self.point_size > 1.0:
            self.point_size = 1.0
            self.update()
        else:
            self.failure = True
            self.slow.emit(
                f"{self.renderer} 全量绘制耗时 {elapsed_ms:.1f} ms，超过 {AUTO_FRAME_BUDGET_MS} ms。"
            )

    def draw_cloud(self, camera):
        self.sync_visibility(self.viewport.point_visibility)
        width, height = self.width(), self.height()
        (x, y, depth), (cx, cy) = self.projection_rows(camera)
        matrix = QMatrix4x4(
            *x, 2 * cx / width - 1,
            *y, 1 - 2 * cy / height,
            *depth, 0,
            0, 0, 0, 1,
        )
        functions = self.functions
        ratio = self.devicePixelRatioF()
        functions.glViewport(0, 0, round(width * ratio), round(height * ratio))
        functions.glDepthMask(True)
        functions.glEnable(GL_DEPTH_TEST)
        functions.glDepthFunc(GL_LEQUAL)
        functions.glClear(GL_DEPTH_BUFFER_BIT)
        functions.glEnable(GL_PROGRAM_POINT_SIZE)
        self.program.bind()
        self.program.setUniformValue(self.program.uniformLocation(b"camera"), matrix)
        functions.glUniform1f(self.program.uniformLocation(b"pointSize"), self.point_size * ratio)
        position = self.program.attributeLocation(b"position")
        color = self.program.attributeLocation(b"bgra")
        visible = self.program.attributeLocation(b"pointVisible")
        use_visibility = self.program.uniformLocation(b"useVisibility")
        self.array.bind()
        self.program.enableAttributeArray(position)
        self.program.enableAttributeArray(color)
        for chunk, (buffer, count) in enumerate(self.buffers):
            mask_buffer = self.visibility_buffers.get(chunk)
            if chunk in self.visibility_buffers and mask_buffer is None:
                continue
            buffer.bind()
            self.program.setAttributeBuffer(position, GL_FLOAT, 0, 3, 16)
            self.program.setAttributeBuffer(color, GL_UNSIGNED_BYTE, 12, 4, 16)
            functions.glUniform1i(use_visibility, int(mask_buffer is not None))
            if mask_buffer is None:
                self.program.disableAttributeArray(visible)
            else:
                if not mask_buffer.bind():
                    raise RuntimeError("无法绑定 GPU 点云可见性缓冲。")
                self.program.enableAttributeArray(visible)
                self.program.setAttributeBuffer(visible, GL_UNSIGNED_BYTE, 0, 1, 1)
            functions.glDrawArrays(GL_POINTS, 0, count)
        self.array.release()
        self.program.release()
        if functions.glGetError():
            self.fail("GPU 绘制点云失败。")

    def sync_visibility(self, visibility):
        if visibility is self.visibility:
            return
        for buffer in self.visibility_buffers.values():
            if buffer is not None:
                buffer.destroy()
        self.visibility_buffers.clear()
        if visibility is not None:
            for chunk, (_, count) in enumerate(self.buffers):
                start = chunk * POINTS_PER_BUFFER
                mask = visibility.mask[start:start + count]
                if mask.all():
                    continue
                if not mask.any():
                    self.visibility_buffers[chunk] = None
                    continue
                buffer = QOpenGLBuffer()
                if not buffer.create() or not buffer.bind():
                    buffer.destroy()
                    raise RuntimeError("无法创建 GPU 点云可见性缓冲。")
                self.visibility_buffers[chunk] = buffer
                buffer.allocate(mask.tobytes(), mask.nbytes)
                buffer.release()
                if self.functions.glGetError():
                    raise RuntimeError("无法上传 GPU 点云可见性。")
        self.visibility = visibility

    def projection_rows(self, key):
        width, height = key[:2]
        rotation, scale, center = camera_projection(*key)
        x, y, depth = zip(*rotation)
        # The normalized cloud fits this depth interval from any camera angle.
        rows = (
            tuple(2 * scale * value / width for value in x),
            tuple(-2 * scale * value / height for value in y),
            tuple(-value / 256 for value in depth),
        )
        return rows, center

    def fail(self, error):
        if not self.failure:
            self.failure = True
            self.failed.emit(error)

    def shutdown(self):
        if self.isValid():
            self.context().aboutToBeDestroyed.disconnect(self.release_resources)
            self.release_resources()

    def release_resources(self):
        self.makeCurrent()
        self.benchmark_pending = self.automatic
        self.point_size = 2.0
        self.sync_visibility(None)
        for buffer, _ in self.buffers:
            buffer.destroy()
        self.buffers.clear()
        self.uploaded = 0
        if self.array is not None:
            self.array.destroy()
            self.array = None
        self.program = None
        self.doneCurrent()
