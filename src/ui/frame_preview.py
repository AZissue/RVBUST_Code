from dataclasses import dataclass
import json
from zipfile import BadZipFile

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen, QTransform
from PySide6.QtWidgets import QLabel

from src.project.geometry import Asset, indexed_preview, prepare_point_cloud, read_geometry
from src.reconstruction.marker_scan import CAPTURE_NAME, FRAME_NAME, MESH_NAME, valid_ellipse, valid_points


FRAME_ASSETS = (
    ("points", "点云", "scan"),
    ("image", "2D 图像", "scan"),
    ("depth", "深度图", "scan"),
    ("mesh", "Mesh 面片", "model"),
)


@dataclass(frozen=True)
class ArchivedPicture:
    picture: QImage
    markers: tuple = ()
    summary: str = ""


def frame_assets(path):
    try:
        with np.load(path, allow_pickle=False) as data:
            available = set(data.files)
    except BadZipFile as error:
        raise ValueError("帧数据文件损坏。") from error
    mesh = path.with_name(MESH_NAME)
    if path.parent.name.startswith("frame-") and mesh.is_file() and mesh.resolve() == mesh:
        available.add("mesh")
    return [(kind, title, glyph) for kind, title, glyph in FRAME_ASSETS if kind in available]


def read_frame_asset(path, kind):
    if kind == "mesh":
        return read_geometry(Asset("model", path.with_name(MESH_NAME), "Mesh 面片"))
    with np.load(path, allow_pickle=False) as frame:
        data = frame[kind]
        if kind == "points":
            points = data.reshape(-1, 3)
            valid = valid_points(points)
            if not valid.any():
                raise ValueError("本帧没有有效点云。")
            rgb = frame_colors(frame, path.name, data, valid)
            return (), indexed_preview(prepare_point_cloud(points[valid], rgb))
        if kind == "image":
            markers, summary = archived_markers(frame, path)
            return ArchivedPicture(image_picture(data), markers, summary)
    return ArchivedPicture(image_picture(depth_picture(data)))


def frame_colors(frame, filename, points, valid):
    if "point_rgb" in frame:
        rgb = frame["point_rgb"]
        if rgb.dtype == np.uint8 and rgb.shape in (points.shape, (len(valid), 3)):
            return rgb.reshape(-1, 3)[valid]
    if "pixel_aligned" in frame:
        alignment = frame["pixel_aligned"]
        aligned = alignment.shape == () and alignment.dtype.kind == "b" and alignment.item()
    else:
        aligned = filename != CAPTURE_NAME and {"pixels", "markers"}.issubset(frame.files)
    if not aligned or "image" not in frame or points.ndim != 3:
        return None
    image = frame["image"]
    if image.ndim not in (2, 3) or image.shape[:2] != points.shape[:2]:
        return None
    if image.ndim == 3 and image.shape[-1] in (3, 4) and image.dtype == np.uint8:
        return image[..., 2::-1].reshape(-1, 3)[valid]
    if image.ndim == 3 and image.shape[-1] == 1:
        image = image[..., 0]
    if image.ndim == 2 and image.dtype in (np.uint8, np.uint16):
        gray = image.reshape(-1)[valid]
        if gray.dtype == np.uint16:
            gray = (gray >> 8).astype(np.uint8)
        return np.repeat(gray[:, None], 3, axis=1)
    return None


def archived_markers(frame, path):
    try:
        warning = str(frame["warning"].item()) if "warning" in frame else ""
        if not {"pixels", "markers"}.issubset(frame.files):
            return (), warning
        pixels = np.asarray(frame["pixels"], dtype=float)
        xyz = np.asarray(frame["markers"], dtype=float)
        if pixels.ndim != 2 or pixels.shape[1] != 2 or xyz.shape != (len(pixels), 3):
            raise ValueError("无效圆点数据")
    except (ValueError, TypeError, KeyError, BadZipFile):
        return (), "已归档圆点信息无法读取"
    ellipses = archived_ellipses(frame, path, pixels)
    valid = np.isfinite(xyz).all(axis=1)
    markers = tuple(
        {"pixel": pixel, "valid_3d": bool(usable), "number": index, "ellipse_2d": ellipse}
        for index, (pixel, usable, ellipse) in enumerate(zip(pixels, valid, ellipses), 1)
        if np.isfinite(pixel).all()
    )
    summary = f"有效三维圆点 {valid.sum()} / {len(pixels)}　·　绿色 有深度　红色 无有效深度"
    return markers, f"{summary}\n{warning}" if warning else summary


def archived_ellipses(frame, path, pixels):
    missing = (None,) * len(pixels)
    try:
        if "ellipse_2d" in frame:
            rows = np.asarray(frame["ellipse_2d"])
            if rows.shape != (len(pixels), 3):
                return missing
            return tuple(map(valid_ellipse, rows))

        match = FRAME_NAME.fullmatch(path.name)
        if match is None:
            return missing
        acquisition = path.parent.parent if path.parent.name == path.stem else path.parent
        if acquisition.name != "acquisition" or acquisition.parent.name != "data":
            return missing
        report = acquisition.parent / "mcc-source" / "report.json"
        frame_number = str(int(match[1]))
        with report.open(encoding="utf-8-sig") as source:
            dots = json.load(source)["markers"][frame_number]
        report_pixels = [[dot["x_2d"], dot["y_2d"]] for dot in dots]
        if not np.array_equal(pixels, report_pixels):
            return missing
        return tuple(valid_ellipse(dot.get("ellipse_2d")) for dot in dots)
    except (OSError, ValueError, TypeError, KeyError, BadZipFile):
        return missing


def image_picture(data):
    if data.ndim == 3 and data.shape[2] == 1:
        data = data[..., 0]
    if data.ndim == 3 and data.shape[2] == 4 and data.dtype == np.uint8:
        import cv2

        data = cv2.cvtColor(data, cv2.COLOR_BGRA2BGR)
    if data.ndim == 3 and data.shape[2] != 3:
        raise ValueError("本帧的图像格式无法预览。")
    data = np.ascontiguousarray(data)
    image_format = {
        (2, np.dtype("uint8")): QImage.Format.Format_Grayscale8,
        (2, np.dtype("uint16")): QImage.Format.Format_Grayscale16,
        (3, np.dtype("uint8")): QImage.Format.Format_BGR888,
    }.get((data.ndim, data.dtype))
    if image_format is None:
        raise ValueError("本帧的图像格式无法预览。")
    height, width = data.shape[:2]
    return QImage(data.data, width, height, data.strides[0], image_format).copy()


def depth_picture(depth):
    import cv2

    if depth.ndim == 3 and depth.shape[-1] == 1:
        depth = depth[..., 0]
    if depth.ndim != 2:
        raise ValueError("本帧的深度图尺寸无效。")
    valid = np.isfinite(depth) & (depth > 0)
    grayscale = np.zeros(depth.shape, np.uint8)
    if valid.any():
        values = depth[valid]
        low, high = values.min(), values.max()
        grayscale[valid] = 128 if high == low else (255 * ((values - low) / (high - low))).astype(np.uint8)
    colors = cv2.applyColorMap(grayscale, cv2.COLORMAP_TURBO)
    colors[~valid] = 0
    return colors


class FrameImageView(QLabel):
    EMPTY_TEXT = "所选帧没有 2D 图像或深度图"

    def __init__(self):
        super().__init__(self.EMPTY_TEXT)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAccessibleName("工程二维视图")
        self.picture = QImage()
        self.markers = ()
        self.summary = ""

    def set_picture(self, picture=None, markers=(), summary="", *, empty_text=None):
        self.picture = picture if picture is not None else QImage()
        self.markers = markers
        self.summary = summary
        self.setText(empty_text or self.EMPTY_TEXT)
        self.setAccessibleDescription(summary or empty_text or "")
        self.update()

    def paintEvent(self, event):
        if self.picture.isNull():
            super().paintEvent(event)
            return
        area = self.contentsRect().adjusted(12, 12, -12, -12)
        footer = QRectF()
        if self.summary:
            height = self.fontMetrics().boundingRect(
                area, Qt.TextFlag.TextWordWrap.value, self.summary,
            ).height()
            footer = QRectF(area.x(), area.bottom() - height + 1, area.width(), height)
            area.adjust(0, 0, 0, -height - 6)
        if area.isEmpty():
            return
        size = self.picture.size().scaled(area.size(), Qt.AspectRatioMode.KeepAspectRatio)
        center = area.center()
        area.setSize(size)
        area.moveCenter(center)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(area, self.picture)
        if self.summary:
            painter.setPen(QColor("#e2e2e2"))
            painter.drawText(footer, Qt.TextFlag.TextWordWrap.value | Qt.AlignmentFlag.AlignHCenter.value, self.summary)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipRect(area)
        sx, sy = area.width() / self.picture.width(), area.height() / self.picture.height()
        for index, marker in enumerate(self.markers, 1):
            x, y = marker["pixel"]
            color = QColor("#7bffb0" if marker.get("valid_3d", True) else "#ff7369")
            pen = QPen(color, 2)
            centre = QPointF(area.x() + (x + 0.5) * sx, area.y() + (y + 0.5) * sy)
            ellipse = valid_ellipse(marker.get("ellipse_2d"))
            bounds = QRectF(centre - QPointF(4, 4), centre + QPointF(4, 4))
            if ellipse is not None:
                width, height, angle = ellipse
                shape = QPainterPath()
                shape.addEllipse(QRectF(-width / 2, -height / 2, width, height))
                transform = QTransform().translate(centre.x(), centre.y()).scale(sx, sy).rotate(angle)
                outline = transform.map(shape)
                painter.setPen(pen)
                painter.drawPath(outline)
                bounds = bounds.united(outline.boundingRect())

            cross = QPainterPath(centre - QPointF(4, 0))
            cross.lineTo(centre + QPointF(4, 0))
            cross.moveTo(centre - QPointF(0, 4))
            cross.lineTo(centre + QPointF(0, 4))
            painter.setPen(QPen(QColor("#202020"), 3))
            painter.drawPath(cross)
            painter.setPen(QPen(color, 1))
            painter.drawPath(cross)
            painter.setPen(pen)
            label = str(marker.get("number", index))
            metrics = painter.fontMetrics()
            label_x = bounds.right() + 4
            if label_x + metrics.horizontalAdvance(label) > area.right():
                label_x = bounds.left() - 4 - metrics.horizontalAdvance(label)
            label_y = max(bounds.top(), area.top() + metrics.ascent())
            painter.drawText(QPointF(max(area.left(), label_x), label_y), label)
