"""Measurement selection, preview and project results for the detection workspace."""

from base64 import b64encode
from dataclasses import dataclass
from functools import partial
from zlib import compress

import numpy as np
from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QColor, QPen, QPolygonF
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDoubleSpinBox, QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QTreeWidgetItem, QTreeWidgetItemIterator, QVBoxLayout, QWidget,
)

from src.measurement import features
from src.project.derived_geometry import load_metric_geometry
from src.project.geometry import PointCloud, point_source_revision
from src.project.measurements import MeasurementStore, UNIT_TO_MM

from .geometry_render import camera_projection
from .point_cloud_roi import projected_roi


TITLES = {
    "distance": "两点距离", "plane": "平面拟合", "plane_pair": "两平面关系", "circle": "孔口圆拟合",
}
RESULT_ROLE = Qt.ItemDataRole.UserRole + 30
COLORS = ("#85caff", "#ffc17d")


@dataclass(frozen=True)
class MeasurementSource:
    asset: object
    revision: tuple[int, int]
    geometry: object
    origin: np.ndarray
    view_scale: float
    unit: str

    @property
    def factor(self):
        return UNIT_TO_MM[self.unit]

    def display(self, metric):
        return (np.asarray(metric) / self.factor - self.origin) * self.view_scale


def load_source(asset, cloud, expected_count, unit):
    revision = point_source_revision(asset.path)
    if revision != cloud.source_revision:
        raise ValueError("源点云已变化，请重新打开后测量。")
    geometry = load_metric_geometry(asset)
    points = np.asarray(geometry.points)
    if len(points) != expected_count or revision != point_source_revision(asset.path):
        raise ValueError("源点索引或版本已变化，请重新打开点云。")
    lower, upper = points.min(axis=0), points.max(axis=0)
    span = upper - lower
    origin = lower + span / 2
    origin[2] = lower[2]
    return MeasurementSource(asset, revision, geometry, origin, 110 / (float(max(span)) or 1), unit)


def select_feature(source, cloud, visibility, camera, start, end, kind, depth):
    if point_source_revision(source.asset.path) != source.revision or cloud.source_revision != source.revision:
        raise ValueError("源点云已变化，请重新打开后测量。")
    point = kind == "distance"
    cursor = np.array(end)
    bounds = (cursor - 5, cursor + 5) if point else (start, end)
    mask = projected_roi(cloud, camera, bounds, rectangle=True)
    if visibility is not None:
        mask &= visibility.mask
    selected = np.flatnonzero(mask)
    if not len(selected):
        raise ValueError("未选中可见点，请调整视角或重新选择。")
    rotation, scale, center = camera_projection(*camera)
    gate_seed = None
    if point or depth is not None:
        camera_points = cloud.positions[selected] @ np.asarray(rotation)
        cursor = cursor if point else (np.asarray(start) + end) / 2
        offsets = camera_points[:, :2] * scale + center - cursor
        distances = np.einsum("ij,ij->i", offsets, offsets)
        if point:
            candidates = np.flatnonzero(distances <= 25)
            if not len(candidates):
                raise ValueError("未拾中点云，请把鼠标移到可见点上。")
            closest = distances[candidates].min()
            candidates = candidates[distances[candidates] <= closest + 1]
            selected = selected[candidates[np.argmax(camera_points[candidates, 2])]][None]
        else:
            best = np.lexsort((-camera_points[:, 2], distances))[0]
            gate_seed = selected[best]
            half_depth = depth * source.view_scale / source.factor / 2
            selected = selected[np.abs(camera_points[:, 2] - camera_points[best, 2]) <= half_depth]

    mapping = cloud.source_rows
    rows = selected if mapping is None else mapping[selected]
    if rows.min() < 0 or rows.max() >= len(source.geometry.points):
        raise ValueError("无法将显示点定位到原始点云。")
    metric = np.asarray(source.geometry.points)[rows] * source.factor
    if point:
        return metric[0].tolist(), {"source_row": int(rows[0])}, []

    fit = features.fit_rim_circle(metric) if kind == "circle" else features.fit_plane(metric)
    definition = {
        "bounds": [start, end], "camera": camera, "depth_mm": depth, "count": len(rows),
        "rows_encoding": "base64-zlib-delta-int64-le",
        "rows": b64encode(compress(np.diff(rows, prepend=0).astype("<i8").tobytes())).decode("ascii"),
    }
    if gate_seed is not None:
        definition["depth_seed_row"] = int(gate_seed if mapping is None else mapping[gate_seed])
    normal = np.asarray(fit["normal"])
    centered = metric - fit["center_mm"]
    height = np.einsum("ij,j->i", centered, normal)
    inliers = np.abs(height) <= features.PLANE_TOLERANCE_MM
    if kind == "circle":
        radial = np.linalg.norm(centered - height[:, None] * normal, axis=1)
        inliers &= np.abs(radial - fit["diameter_mm"] / 2) <= features.PLANE_TOLERANCE_MM
    coordinates = metric[inliers]
    representatives = coordinates[np.linspace(0, len(coordinates) - 1, min(256, len(coordinates)), dtype=int)]
    return fit, definition, representatives.tolist()


def result_label(kind, result):
    if kind == "distance":
        return f"两点距离  {result['distance_mm']:.3f} mm"
    if kind == "circle":
        return f"孔口圆直径  {result['diameter_mm']:.3f} mm"
    if kind == "plane_pair":
        step = result["step_mm"]
        return f"两平面段差  {step:.3f} mm" if step is not None else f"两平面夹角  {result['angle_deg']:.2f}°"
    return f"平面拟合  RMS {result['rms_mm']:.3f} mm"


def result_details(kind, result):
    title = result_label(kind, result)
    if kind == "distance":
        x, y, z = result["delta_mm"]
        return f"{title}   ΔX {x:.3f} / ΔY {y:.3f} / ΔZ {z:.3f} mm"
    if kind == "plane_pair":
        qualities = " / ".join(f"{plane['rms_mm']:.3f}" for plane in result["planes"])
        counts = " / ".join(f"{plane['inlier_count']}/{plane['point_count']}" for plane in result["planes"])
        quality_note = f"A/B RMS {qualities} mm   内点 {counts}"
        if result["step_mm"] is not None:
            return f"{title}   夹角 {result['angle_deg']:.2f}°   近平行，交线不可计算   {quality_note}"
        line = "交线（外推）" if result["line"]["extrapolated"] else "交线"
        origin = ", ".join(f"{value:.3f}" for value in result["line"]["origin_mm"])
        direction = ", ".join(f"{value:.4f}" for value in result["line"]["direction"])
        return f"{title}   {line}   线上点 ({origin}) mm   方向 ({direction})   {quality_note}"
    center = ", ".join(f"{value:.3f}" for value in result["center_mm"])
    normal = ", ".join(f"{value:.4f}" for value in result["normal"])
    coverage = f"   覆盖 {result['coverage_deg']:.1f}°" if kind == "circle" else ""
    return (f"{title}   中心 ({center}) mm   法线 ({normal})\n"
            f"内点 {result['inlier_count']}/{result['point_count']}   RMS {result['rms_mm']:.3f} mm{coverage}")


class MeasurementOverlay:
    def __init__(self, source, kind, features_used, result, highlights=()):
        self.lines = []
        self.markers = []
        self.highlights = [source.display(points) for points in highlights if points]
        self.caption = None if result is None else result_label(kind, result)
        if kind == "distance":
            for value, name, color in zip(features_used, ("A", "B"), COLORS):
                self.markers.append((source.display(value), name, color))
            if result is not None:
                self.lines.append((source.display(result["points_mm"]), "#eeeeee", False))
        elif kind == "circle" and result is not None:
            center = np.asarray(result["center_mm"])
            u, v = np.asarray(result["basis"])
            angles = np.linspace(0, 2 * np.pi, 73)
            circle = center + (np.cos(angles[:, None]) * u + np.sin(angles[:, None]) * v) * result["diameter_mm"] / 2
            self.lines.append((source.display(circle), COLORS[0], False))
            self.markers.append((source.display(center), "圆心", COLORS[0]))
        else:
            for value, name, color in zip(features_used, ("A", "B"), COLORS):
                center = np.asarray(value["center_mm"])
                normal = np.asarray(value["normal"])
                extent = max(0.1, np.linalg.norm(np.ptp(value["bounds_mm"], axis=0)) / 6)
                self.markers.append((source.display(center), name, color))
                self.lines.append((source.display([center, center + normal * extent]), color, False))
                u = np.cross(normal, np.eye(3)[np.argmin(np.abs(normal))])
                u *= extent / np.linalg.norm(u)
                v = np.cross(normal, u)
                corners = center + np.array([-u - v, u - v, u + v, -u + v, -u - v])
                self.lines.append((source.display(corners), color, True))
            if result is not None and result.get("line") is not None:
                self.lines.append((source.display(result["line"]["segment_mm"]), "#df95ff", True))
            if result is not None and result.get("step_mm") is not None:
                if kind == "plane_pair":
                    a, b = (np.asarray(plane["center_mm"]) for plane in features_used)
                    na, nb = (np.asarray(plane["normal"]) for plane in features_used)
                    normal = na + (nb if np.dot(na, nb) >= 0 else -nb)
                    normal /= np.linalg.norm(normal)
                    self.lines.append((source.display([a, a + normal * np.dot(b - a, normal)]), "#eeeeee", False))

    def paint(self, painter, camera):
        rotation, scale, center = camera_projection(*camera)
        projection = np.asarray(rotation)[:, :2] * scale

        def pixels(points):
            return [QPointF(x, y) for x, y in np.atleast_2d(points) @ projection + center]

        for points, color in zip(self.highlights, COLORS):
            painter.setPen(QPen(QColor(color), 3))
            painter.drawPoints(QPolygonF(pixels(points)))
        for points, color, dashed in self.lines:
            pen = QPen(QColor(color), 2)
            if dashed:
                pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawPolyline(QPolygonF(pixels(points)))
        for point, text, color in self.markers:
            marker, = pixels(point)
            painter.setPen(QPen(QColor(color), 2))
            painter.drawEllipse(marker, 5, 5)
            painter.drawText(marker + QPointF(8, -7), text)
        if self.caption and self.markers:
            label_at, = pixels(self.markers[0][0])
            painter.setPen(QPen(QColor("#ffffff"), 2))
            painter.drawText(label_at + QPointF(8, 18), self.caption)


class MeasurementWorkbench(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.store = (
            MeasurementStore(window.project.path.parent)
            if window.project is not None and window.project.acquisition_directory is not None else None
        )
        self.group = window.tree.topLevelItem(2)
        self.records = {}
        self.pending = None
        self.operation = 0
        self.context = None
        self.target = None
        self.source_item = None
        self.viewport = None
        self.source_cloud = None
        self.drag = None
        self.selections = []
        self.result = None
        self.active = False
        self._build_panel()
        if self.store is not None:
            for record in self.store.entries():
                self.add_record(record)

    def _build_panel(self):
        self.panel = QFrame()
        self.panel.setObjectName("geometryEditControls")
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(10, 4, 10, 3)
        self.controls = QWidget()
        row = QHBoxLayout(self.controls)
        row.setContentsMargins(0, 0, 0, 0)
        self.kind = QComboBox()
        for key, title in TITLES.items():
            self.kind.addItem(title, key)
        self.unit = QComboBox()
        self.unit.addItem("请选择源单位", None)
        for key, title in (("mm", "毫米 (mm)"), ("m", "米 (m)"), ("in", "英寸 (in)")):
            self.unit.addItem(title, key)
        self.gate = QCheckBox("深度门控")
        self.depth = QDoubleSpinBox()
        self.depth.setRange(0.01, 10000)
        self.depth.setValue(1.0)
        self.depth.setSingleStep(0.1)
        self.depth.setSuffix(" mm")
        self.depth.setToolTip("以选区中心附近的可见点为种子，沿视线保留此厚度。")
        self.begin_button = QPushButton("开始选点")
        self.undo_button = QPushButton("撤销选点")
        self.save_button = QPushButton("保存结果")
        close = QPushButton("关闭")
        for widget in (QLabel("尺寸测量"), self.kind, self.unit, self.gate, self.depth,
                       self.begin_button, self.undo_button, self.save_button, close):
            row.addWidget(widget)
        row.addStretch(1)
        layout.addWidget(self.controls)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.window.view_layout.insertWidget(0, self.panel)
        self.panel.hide()
        self.kind.currentIndexChanged.connect(self.reset_selection)
        self.unit.currentIndexChanged.connect(self.reset_selection)
        self.gate.toggled.connect(self._update_buttons)
        self.begin_button.clicked.connect(self.begin)
        self.undo_button.clicked.connect(self.undo)
        self.save_button.clicked.connect(self.save)
        close.clicked.connect(self.close)

    def _note(self, text):
        self.status.setText(text)

    def _clear(self):
        self.operation += 1
        self.context = None
        self.selections.clear()
        self.result = None
        self.drag = None
        if self.viewport is not None:
            self.viewport.measurement_overlay = None
            self.viewport.measurement_box = None
            self.viewport.update_view()

    def close(self):
        was_active = self.active
        self._clear()
        self.active = False
        self.pending = None
        if self.viewport is not None:
            self.viewport.removeEventFilter(self)
            self.viewport = None
        if self.window.roi_toolbar is not None:
            self.window.roi_toolbar.show()
        self.source_item = self.source_cloud = self.target = None
        self.controls.hide()
        self.panel.hide()
        if hasattr(self.window, "project_scene") and self.window.project_scene.suspended:
            scene = self.window.project_scene
            roi = self.window.viewport.roi
            if was_active or roi is None or roi.mode == "navigate":
                scene.set_suspended(False)
        if was_active:
            self.window.update_roi_hint()

    def open(self):
        if self.active:
            return
        item = self.window.sample_item
        viewport = self.window.viewport
        asset, unit = self.window.geometry_edit.selected(item) if item is not None else (None, None)
        if (self.store is None or asset is None or asset.kind != "point_cloud"
                or not isinstance(viewport.points, PointCloud) or viewport.points.source_revision is None
                or not viewport.sample_visible or self.window.scan_task is not None
                or self.window.geometry_edit.state is not None
                or (viewport.roi is not None and viewport.roi.task is not None)):
            QMessageBox.information(self.window, "尺寸测量", "请选择并显示工程内已保存的点云，再开始测量。")
            return
        try:
            self.store.source_id(asset.path)
        except ValueError as error:
            QMessageBox.information(self.window, "尺寸测量", str(error))
            return
        self.close()
        self.target, self.viewport, self.source_item = asset, viewport, item
        self.source_cloud = viewport.roi.history.source if viewport.roi is not None else viewport.points
        if viewport.roi is not None:
            viewport.roi.set_mode("navigate")
        if self.window.roi_toolbar is not None:
            self.window.roi_toolbar.hide()
        self.window.set_view_mode("3d")
        self.active = True
        if hasattr(self.window, "project_scene"):
            self.window.project_scene.set_suspended(True)
        self.unit.setCurrentIndex(self.unit.findData(unit))
        self.unit.setEnabled(unit is None)
        self.viewport.installEventFilter(self)
        self.controls.show()
        self.panel.show()
        self.window.view_hint.setText("Shift+左键旋转 · 右键平移 · 滚轮缩放 · Esc 退出测量")
        self.reset_selection()

    def _update_buttons(self):
        busy = self.window.scan_task is not None
        area = self.kind.currentData() != "distance"
        self.gate.setEnabled(self.active and area and not busy)
        self.depth.setEnabled(self.active and area and self.gate.isChecked() and not busy)
        self.begin_button.setEnabled(self.active and self.unit.currentData() is not None and not busy)
        self.undo_button.setEnabled(self.active and bool(self.selections) and not busy)
        self.save_button.setEnabled(self.active and self.result is not None and not busy)

    def reset_selection(self):
        self._clear()
        if self.active:
            note = "请确认源点云单位。" if self.unit.currentData() is None else "确认测量类型后，点击「开始选点」。"
            self._note(note)
        self._update_buttons()

    def _run(self, caption, task, on_success, *, on_commit=None):
        self.operation += 1
        generation = self.operation

        def complete(result):
            if on_commit is not None:
                on_commit(result)
            if generation == self.operation:
                on_success(result)
            self._update_buttons()

        def fail(message):
            if generation == self.operation:
                self._note(message)
            self._update_buttons()

        self.window.start_scan_task(caption, task, complete, on_error=fail)
        self._update_buttons()

    def begin(self):
        if not self.active or self.unit.currentData() is None or self.window.scan_task is not None:
            return
        self._clear()
        task = partial(load_source, self.target, self.source_cloud, len(self.source_cloud), self.unit.currentData())
        self._note("正在读取原始点云…")
        self._run("正在读取测量源", task, self._prepared)

    def _prepared(self, context):
        self.context = context
        self._instructions()

    def _instructions(self):
        kind = self.kind.currentData()
        letter = "A" if not self.selections else "B"
        navigate = "Shift+左键旋转 · 右键平移"
        if kind == "distance":
            self._note(f"左键单击选择点 {letter}。   {navigate}")
        else:
            target = f"平面 {letter}" if kind == "plane_pair" else ("孔口边缘" if kind == "circle" else "平面")
            depth = "按深度门控选点" if self.gate.isChecked() else "穿透选点，请避开重叠表面"
            self._note(f"左键拖出矩形选取{target}。   {depth} · {navigate}")

    def eventFilter(self, watched, event):
        if watched is not self.viewport or not self.active:
            return False
        if event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape:
            self.close()
            return True
        if self.context is None or self.result is not None or self.window.scan_task is not None:
            return False
        if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                return False
            self.drag = event.position()
            return True
        if self.drag is None:
            return False
        if event.type() == QEvent.Type.MouseMove:
            if self.kind.currentData() != "distance":
                watched.measurement_box = QRectF(self.drag, event.position()).normalized()
                watched.update_view()
            return True
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            start = (self.drag.x(), self.drag.y())
            end = (event.position().x(), event.position().y())
            self.drag = watched.measurement_box = None
            watched.update_view()
            self.select(start, end)
            return True
        return False

    def select(self, start, end):
        kind = self.kind.currentData()
        if kind != "distance" and any(abs(a - b) < 3 for a, b in zip(start, end)):
            self._note("请拖出覆盖目标表面的矩形选区。")
            return
        if not self.viewport.sample_visible:
            self._note("点云已隐藏，请先恢复显示。")
            return
        depth = self.depth.value() if kind != "distance" and self.gate.isChecked() else None
        task = partial(
            select_feature, self.context, self.viewport.points, self.viewport.point_visibility,
            self.viewport.camera_key(), start, end, kind, depth,
        )
        self._run("正在计算测量选区", task, self._selected)
        self._note("正在读取选区及计算…")

    def _selected(self, selection):
        kind = self.kind.currentData()
        self.selections.append(selection)
        values = [part[0] for part in self.selections]
        try:
            if kind == "distance" and len(values) == 2:
                self.result = features.measure_distance(values)
            elif kind == "plane_pair" and len(values) == 2:
                self.result = features.measure_plane_pair(*values)
            elif kind not in ("distance", "plane_pair"):
                self.result = values[0]
        except (ValueError, np.linalg.LinAlgError) as error:
            self.selections.pop()
            self._note(str(error))
            return
        self._preview()
        if self.result is None:
            self._instructions()
        else:
            self._note(result_details(kind, self.result))

    def undo(self):
        if self.selections:
            self.selections.pop()
            self.result = None
            self._preview()
            self._instructions()
            self._update_buttons()

    def _preview(self):
        self.viewport.measurement_overlay = MeasurementOverlay(
            self.context, self.kind.currentData(), [part[0] for part in self.selections], self.result,
            [part[2] for part in self.selections],
        )
        self.viewport.update_view()

    def save(self):
        if not self.active or self.result is None or self.window.scan_task is not None:
            return
        kind = self.kind.currentData()
        record = {
            "kind": kind, "source": self.store.source_id(self.context.asset.path),
            "source_name": self.context.asset.name, "revision": self.context.revision,
            "unit": self.context.unit, "coordinate_system": "source_asset", "length_unit": "mm", "angle_unit": "deg",
            "selections": [part[1] for part in self.selections], "result": self.result,
            "parameters": {"plane_tolerance_mm": features.PLANE_TOLERANCE_MM,
                           "parallel_limit_deg": features.PARALLEL_LIMIT_DEG,
                           "circle_min_coverage_deg": features.CIRCLE_MIN_COVERAGE_DEG},
        }
        self._run("正在保存测量结果", partial(self.store.save, record), self._saved, on_commit=self.add_record)

    def _saved(self, record):
        self.result = None
        self.selections.clear()
        self.context = None
        self._note(f"已保存 · {result_details(record['kind'], record['result'])}")

    def add_record(self, record):
        try:
            text = result_label(record["kind"], record["result"])
        except (TypeError, KeyError, ValueError):
            return
        if self.group.childCount() == 1 and not self.group.child(0).data(0, RESULT_ROLE):
            self.group.takeChild(0)
        if not self.store.current(record):
            text += " · 待重算"
        item = QTreeWidgetItem(self.group, [text])
        item.setData(0, RESULT_ROLE, record["id"])
        self.group.setExpanded(True)
        self.records[record["id"]] = record

    def select_tree_item(self, item):
        record = self.records.get(item.data(0, RESULT_ROLE))
        if record is not None and self.window.scan_task is not None:
            with QSignalBlocker(self.window.tree):
                self.window.tree.setCurrentItem(self.window.sample_item)
            return True
        if self.pending is None or item is not self.pending[1]:
            self.close()
        if record is None:
            return False
        self.panel.show()
        if not self.store.current(record):
            self._note("源点云缺失或已变化，此测量结果待重算。")
            return True
        source = self.store.source_path(record["source"])
        matches = QTreeWidgetItemIterator(self.window.tree)
        while matches.value() is not None:
            candidate = matches.value()
            asset, _ = self.window.geometry_edit.selected(candidate)
            if asset is not None and asset.path == source:
                self.pending = (record, candidate, item, asset)
                if candidate is self.window.sample_item and self.window.viewport.sample_visible:
                    self.viewport_changed()
                else:
                    with QSignalBlocker(self.window.tree):
                        self.window.tree.setCurrentItem(candidate)
                    self.window.activate_preview(candidate, force=True)
                return True
            matches += 1
        self._note("找不到对应的点云节点，此测量结果待重算。")
        return True

    def viewport_changed(self):
        if self.pending is None:
            if self.viewport is not self.window.viewport:
                self.close()
            return
        record, source_item, result_item, asset = self.pending
        if source_item is not self.window.sample_item:
            return
        self.pending = None
        viewport = self.window.viewport
        cloud = viewport.roi.history.source if viewport.roi is not None else viewport.points
        if not isinstance(cloud, PointCloud):
            return
        self.viewport = viewport
        if hasattr(self.window, "project_scene"):
            self.window.project_scene.set_suspended(True)
        self.panel.show()
        with QSignalBlocker(self.window.tree):
            self.window.tree.setCurrentItem(result_item)
        self.window.set_view_mode("3d")
        if not viewport.sample_visible:
            self.window.set_sample_visible(True)
        self._note("正在恢复测量标注…")
        task = partial(load_source, asset, cloud, len(cloud), record["unit"])
        self._run("正在恢复测量标注", task, partial(self._restored, record))

    def _restored(self, record, context):
        kind, result = record["kind"], record["result"]
        if kind == "distance":
            values = result["points_mm"]
        elif kind == "plane_pair":
            values = result["planes"]
        else:
            values = [result]
        try:
            self.viewport.measurement_overlay = MeasurementOverlay(context, kind, values, result)
            self._note(result_details(kind, result))
            self.viewport.update_view()
        except (TypeError, ValueError, KeyError):
            self._note("测量记录无法恢复，请重新测量。")
