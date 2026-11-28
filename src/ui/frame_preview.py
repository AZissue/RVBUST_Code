from zipfile import BadZipFile

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import QLabel

from src.project.geometry import Asset, prepare_point_cloud, read_geometry
from src.reconstruction.marker_scan import MESH_NAME, valid_points


FRAME_ASSETS = (
    ("points", "点云", "scan"),
    ("image", "2D 图像", "scan"),
    ("depth", "深度图", "scan"),
    ("mesh", "Mesh 面片", "model"),
)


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
        points = points[valid_points(points)]
        if not len(points):
            raise ValueError("本帧没有有效点云。")
        return (), prepare_point_cloud(points, None)
    if kind == "depth":
        data = depth_picture(data)
    elif data.ndim == 3:
        import cv2

        data = cv2.cvtColor(data, cv2.COLOR_BGR2RGB)
    data = np.ascontiguousarray(data)
    image_format = {
        (2, np.dtype("uint8")): QImage.Format.Format_Grayscale8,
        (2, np.dtype("uint16")): QImage.Format.Format_Grayscale16,
        (3, np.dtype("uint8")): QImage.Format.Format_RGB888,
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
    rgb = cv2.cvtColor(cv2.applyColorMap(grayscale, cv2.COLORMAP_TURBO), cv2.COLOR_BGR2RGB)
    rgb[~valid] = 0
    return rgb


class FrameImageView(QLabel):
    def __init__(self):
        super().__init__("所选帧没有 2D 图像或深度图")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAccessibleName("工程二维视图")
        self.picture = QImage()

    def set_picture(self, picture=None):
        self.picture = picture if picture is not None else QImage()
        self.update()

    def paintEvent(self, event):
        if self.picture.isNull():
            super().paintEvent(event)
            return
        area = self.contentsRect().adjusted(12, 12, -12, -12)
        size = self.picture.size().scaled(area.size(), Qt.AspectRatioMode.KeepAspectRatio)
        area.setSize(size)
        area.moveCenter(self.contentsRect().center())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(area, self.picture)
