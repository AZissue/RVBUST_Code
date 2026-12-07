from dataclasses import dataclass
from functools import partial
from pathlib import Path
from threading import Event
from time import monotonic

import numpy as np
from PySide6.QtCore import QPointF, QSignalBlocker, QTimer, Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QMenu, QMessageBox, QPushButton, QSpinBox, QTreeWidgetItemIterator, QVBoxLayout, QWidget,
)

from src.project.derived_geometry import (
    DerivedGeometryStore, UNITS, display_geometry, export_derived_asset, load_metric_geometry,
    load_registered_overlap, load_metric_subset,
)
from src.project.geometry import INTERACTION_TRIANGLES, Asset, Mesh, fit_vertices, is_step_model, read_geometry
from src.reconstruction.marker_scan import MESH_NAME
from .frame_preview import read_frame_asset
from .render_settings import RenderSettings
from .viewport import PartViewport, VIEW_CONTROLS


DERIVED_ROLE = Qt.ItemDataRole.UserRole + 12
REFERENCE_COUNT_ROLE = Qt.ItemDataRole.UserRole + 13
LOCATED_ROLE = Qt.ItemDataRole.UserRole + 14
_FILL_WORKER_TRIANGLES = 500_000
MILLIMETERS_PER_UNIT = {"mm": 1.0, "m": 1000.0, "in": 25.4}
CLOUD_TOOLS = {
    "cleanPointCloudOverlap": ("重叠清理", "deduplicate"),
    "filterPointCloud": ("统计去噪", "outliers"),
    "downsamplePointCloud": ("体素降采样", "voxel"),
    "buildMesh": ("生成网格", "reconstruct"),
}
MESH_TOOLS = {
    "inspectMesh": ("网格医生", "doctor"),
    "removeMeshFragments": ("删除浮片", "fragments"),
    "fillMeshHoles": ("局部补洞", "fill"),
    "smoothMesh": ("平滑", "smooth"),
    "simplifyMesh": ("减面", "simplify"),
}
TOOLS = CLOUD_TOOLS | MESH_TOOLS
METRIC_NAMES = {
    "ghost_regions": "拟清理双层区域", "ghost_protected": "保留区域",
    "ghost_gap_mm": "层间距（mm）", "ghost_retained_side": "拟保留层", "ghost_source": "帧来源",
    "exact_removed": "完全重复点", "near_removed": "局部近重复点", "input_scope": "输入范围",
    "reference_radius": "第八邻点距离中位数",
    "registration_rms_mm": "标记配准 RMS（mm）",
    "supported_overlap": "可削减的跨帧覆盖点比例",
    "distance_candidates": "近邻候选点对", "nearest_spacing_mm": "最近邻 P05 / P50 / P95（mm）",
    "input_count": "输入点", "output_count": "输出点", "removed_count": "移除点",
    "input_points": "输入点", "output_points": "输出点", "removed_points": "移除点",
    "triangles": "三角面", "input_triangles": "原网格面数", "vertices": "顶点",
    "components": "连通片", "boundary_edges": "开边",
    "non_manifold_edges": "非流形边", "self_intersecting": "自交", "watertight": "水密",
    "working_points": "工作点", "color_conflicts": "颜色冲突", "normal_conflicts": "法线冲突",
    "color_conflict_count": "颜色冲突", "normal_conflict_count": "法线冲突",
    "invalid_points": "无效点", "duplicate_points": "重复点", "voxel_size": "工作体素",
    "method": "算法", "point_spacing": "点距中位数", "normal_radius": "法线邻域",
    "vertex_manifold": "顶点流形", "deviation_samples": "偏差采样点",
    "deviation_p95": "距离 P95", "deviation_rmse": "距离 RMS", "density_cutoff": "密度裁减阈值",
    "density_removed_vertices": "低密度移除顶点", "density_median": "顶点密度中位数", "depth": "深度",
    "protected_opposite_normal_count": "相反法线保护",
    "protected_normal_offset_count": "沿法线偏移保护",
    "protected_invalid_normal_count": "弱法线保护", "protected_ambiguous_count": "歧义保护",
}
PARAMETERS = {
    "voxel": (("size", "体素边长", 0.5, 0.000001, 100000.0),),
    "outliers": (("neighbors", "邻点数", 24, 2, 256), ("std_ratio", "标准差倍数", 2.0, 0.01, 20.0)),
    "deduplicate": (("distance", "跨帧覆盖搜索半径", 0.08, 0.000001, 100.0),
                    ("max_normal_offset", "沿法线最大偏移", 0.02, 0.000001, 100.0),
                    ("normal_angle_degrees", "最大法线夹角（度）", 20.0, 1.0, 45.0),
                    ("max_registration_rms_mm", "标记配准 RMS 上限（mm，0 为关闭）", 0.0, 0.0, 100.0)),
    "reconstruct": (("voxel_size", "工作点云体素边长（0 使用原点）", 0.0, 0.0, 100000.0),
                    ("depth", "Poisson 八叉树深度", 8, 4, 9),
                    ("density_quantile", "Poisson 低密度裁减分位（0 保留）", 0.0, 0.0, 0.2)),
    "fragments": (("min_triangles", "保留片最少面数", 24, 1, 1_000_000),),
    "smooth": (("iterations", "Taubin 迭代次数", 5, 1, 30),),
    "simplify": (("target_triangles", "目标三角面数", 10000, 4, 2_147_483_647),),
}


@dataclass(frozen=True)
class Candidate:
    geometry: object
    preview: tuple
    kind: str
    metrics: dict
    diagnostics: object = None


@dataclass
class FillSession:
    asset: Asset
    unit: str | None
    mesh: object
    bounds: tuple
    original_faces: int
    reduced: Mesh | None
    history: list
    revision: int = 0
    cancelled: bool = False


class GeometryParameters(QDialog):
    def __init__(self, parent, title, source, unit, fields, *, selector=None, scope=None, previous=None, mesh_subset_count=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(400)
        layout = QVBoxLayout(self)
        label = QLabel(source.name)
        label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(label)
        form = QFormLayout()
        self.units = QComboBox()
        self.units.addItem("请选择源文件实际单位", None)
        for key, name in UNITS.items():
            self.units.addItem(name, key)
        if unit is not None:
            self.units.setCurrentIndex(self.units.findData(unit))
            self.units.setEnabled(False)
        form.addRow("源坐标单位", self.units)
        self.fields = {}
        self._add_fields(form, fields)
        self.interaction_preset = (previous or {}).get("interaction_preset") is True
        if "target_triangles" in self.fields:
            preset = QPushButton("使用移动视角面数")
            preset.setObjectName("interactionMeshPreset")
            preset.setToolTip("按移动视角的面数预算生成可另存的简化网格。")
            form.addRow(preset)

            def apply_preset():
                self.interaction_preset = True
                self.fields["target_triangles"].setValue(INTERACTION_TRIANGLES)

            preset.clicked.connect(apply_preset)
        if selector is not None:
            key, caption, choices = selector
            box = self._choice(choices)
            self.fields[key] = box
            form.addRow(caption, box)
            if key == "method":
                self.setObjectName("meshParameters")
                auto_fill = QCheckBox("自动补小孔")
                auto_fill.setObjectName("autoFillSmallHoles")
                auto_fill.setChecked(True)
                auto_fill.setToolTip("核对孔内实测点。对有可信直接上游的体素资产，按孔读取上游测点。")
                form.addRow(auto_fill)
                self.fields["auto_fill_small_holes"] = auto_fill

                def update_auto_fill():
                    form.setRowVisible(auto_fill, box.currentData() == "bpa")

                box.currentIndexChanged.connect(update_auto_fill)
                update_auto_fill()
            if key == "operation":
                if any(value == "ghost_cleanup" for _, value in choices):
                    layer_mode = self._choice([
                        ("可核验来源时自动选择", "auto"), ("局部截面法向正侧", "positive"),
                        ("局部截面法向负侧", "negative"),
                    ])
                    self.fields["keep_layer"] = layer_mode
                    form.addRow("拟保留层", layer_mode)

                def update_fields():
                    shared_fields = {
                        "spacing_ratio": "near_duplicates",
                        "min_spacing_mm": "spacing_cleanup",
                        "max_gap_mm": "ghost_cleanup",
                        "keep_layer": "ghost_cleanup",
                    }
                    for name, widget in self.fields.items():
                        if name != key:
                            form.setRowVisible(widget, shared_fields.get(name, "registered_density") == box.currentData())
                box.currentIndexChanged.connect(update_fields)
                update_fields()
        layout.addLayout(form)
        hint = QLabel((scope or "处理已保存的源几何。") + " 标注 mm 的参数使用毫米，其余长度使用源坐标单位。确认后保存为独立资产。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        go = buttons.button(QDialogButtonBox.StandardButton.Ok)
        go.setText("计算预览")
        if selector is not None and selector[0] == "method":
            from src.project.derived_geometry import point_cloud_header_count
            from src.reconstruction.mesh_job import mesh_input_status

            count = mesh_subset_count if mesh_subset_count is not None else point_cloud_header_count(source.path)
            resource_hint = QLabel()
            resource_hint.setWordWrap(True)
            layout.addWidget(resource_hint)

            def update_resource_choice(*_):
                unit, values = self.values()
                budget, issue = mesh_input_status(count, values)
                description = f"输入 {count:,} 点" if count is not None else "输入点数未知，将在受保护进程内读取"
                status = f"{description} · 任务提交预算 {budget / 1024**3:.2f} GiB"
                resource_hint.setText(f"{status}\n{issue}" if issue else status)
                go.setEnabled(unit is not None and issue is None)

            for name in ("voxel_size", "depth"):
                self.fields[name].valueChanged.connect(update_resource_choice)
            self.fields["method"].currentIndexChanged.connect(update_resource_choice)
            self.units.currentIndexChanged.connect(update_resource_choice)
            refresh = QTimer(self)
            refresh.setInterval(1000)
            refresh.timeout.connect(update_resource_choice)
            self.finished.connect(refresh.stop)
            refresh.start()
        else:
            def update_resource_choice(*_):
                go.setEnabled(self.units.currentData() is not None)

            self.units.currentIndexChanged.connect(update_resource_choice)
        for key, value in (previous or {}).items():
            field = self.fields.get(key)
            if isinstance(field, QComboBox):
                field.setCurrentIndex(field.findData(value))
            elif isinstance(field, QCheckBox):
                field.setChecked(value)
            elif field is not None:
                field.setValue(value)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        update_resource_choice()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _add_fields(self, form, fields):
        for key, caption, initial, low, high in fields:
            field = QSpinBox() if isinstance(initial, int) else QDoubleSpinBox()
            if isinstance(field, QDoubleSpinBox):
                field.setDecimals(6)
            field.setRange(low, high)
            field.setValue(initial)
            self.fields[key] = field
            form.addRow(caption, field)

    @staticmethod
    def _choice(choices):
        box = QComboBox()
        for name, value in choices:
            box.addItem(name, value)
        return box

    def values(self):
        values = {}
        for key, field in self.fields.items():
            if isinstance(field, QComboBox):
                values[key] = field.currentData()
            elif isinstance(field, QCheckBox):
                if self.fields["method"].currentData() == "bpa":
                    values[key] = field.isChecked()
            else:
                values[key] = field.value()
        if self.interaction_preset:
            values["interaction_preset"] = True
        return self.units.currentData(), values


class DerivedGeometryWorkbench:
    def __init__(self, window, role, frame_kind_role, frame_path_role, stitched_kinds):
        self.window = window
        self.kind_role, self.frame_kind_role, self.frame_path_role = role, frame_kind_role, frame_path_role
        self.stitched_kinds = stitched_kinds
        self.store = DerivedGeometryStore.for_project(window.project)
        self.entries = {}
        self.items = {}
        self.references = {}
        self.invalid_sources = set()
        self.located_item = None
        self.group = None
        self.state = None
        self.preview = None
        self.controls = None
        self.candidate = None
        self.candidate_item = None
        self.cancelled = False
        self.stop_mesh = Event()
        self.mesh_pending = False
        self.retry_item = None
        self.control_label = None
        self.mesh_stage = None
        self.mesh_clock = QTimer(window)
        self.mesh_clock.setInterval(1000)
        self.mesh_clock.timeout.connect(self.update_mesh_elapsed)
        self.source_controls = None
        self.fill_session = None
        if self.store is not None:
            self.group = window.add_object_group("派生资产", "model")
            self.group.setHidden(True)
            for entry in self.store.entries():
                self.add_entry(entry)
            self.refresh_relationships()
            window.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            window.tree.customContextMenuRequested.connect(self.open_asset_menu)

    def add_entry(self, entry):
        item = self.window.add_geometry_item(self.group, None, entry.asset.name, "")
        item.setData(0, DERIVED_ROLE, entry.id)
        self.entries[entry.id], self.items[entry.id] = entry, item
        self.group.setHidden(False)
        self.group.setExpanded(True)
        return item

    @staticmethod
    def relationship_label(entry):
        unit = "点" if entry.asset.kind == "point_cloud" else "面"
        return f"{entry.asset.name} · {entry.id[:8]} · {entry.metadata['count']:,} {unit}"

    def sync_tree_parents(self):
        by_path = {entry.asset.path: entry.id for entry in self.entries.values()}
        parents = {}
        self.invalid_sources = set()
        for entry in self.entries.values():
            try:
                parents[entry.id] = by_path.get(self.store.source_path(entry))
            except (OSError, RuntimeError):
                parents[entry.id] = None
                self.invalid_sources.add(entry.id)

        visited = set()
        for asset_id in parents:
            chain = {}
            node = asset_id
            while node is not None and node not in visited and node not in chain:
                chain[node] = len(chain)
                node = parents[node]
            if node in chain:
                for member in list(chain)[chain[node]:]:
                    parents[member] = None
                    self.invalid_sources.add(member)
            visited.update(chain)

        references = {asset_id: [] for asset_id in parents}
        tree = self.window.tree
        selected = tree.currentItem()
        moves = []
        for asset_id, parent_id in parents.items():
            item = self.items[asset_id]
            parent = self.items[parent_id] if parent_id is not None else self.group
            if parent_id is not None:
                references[parent_id].append(self.entries[asset_id])
            if item.parent() is not parent:
                moves.append((item, parent, item.isExpanded()))

        if moves:
            with QSignalBlocker(tree):
                for item, _, _ in moves:
                    item.parent().removeChild(item)
                for item, parent, _ in moves:
                    parent.addChild(item)
                for item, _, expanded in moves:
                    item.setExpanded(expanded)
                if tree.currentItem() is not selected:
                    tree.setCurrentItem(selected)
        self.references = references

    def refresh_relationships(self):
        self.sync_tree_parents()
        tree_items = {}
        nodes = QTreeWidgetItemIterator(self.window.tree)
        while node := nodes.value():
            asset, _ = self.selected(node)
            if asset is not None:
                tree_items.setdefault(asset.path, node)
            nodes += 1
        with QSignalBlocker(self.window.tree):
            for asset_id, entry in self.entries.items():
                item = self.items[asset_id]
                references = self.references[asset_id]
                label = self.relationship_label(entry)
                source_item, status = self.relationship_source(entry, tree_items)
                source_entry = self.entries.get(source_item.data(0, DERIVED_ROLE)) if source_item else None
                source_name = (self.relationship_label(source_entry) if source_entry is not None
                               else source_item.text(0) if source_item else status)
                count = f"下游 {len(references)}"
                names = "\n".join(map(self.relationship_label, references))
                record = entry.metadata
                summary = self.summary(record["quality"])
                item.setData(0, REFERENCE_COUNT_ROLE, len(references))
                item.setData(0, Qt.ItemDataRole.AccessibleTextRole, f"{label} · {count}")
                item.setToolTip(0, f"{label}\n来源 · {source_name}\n{record['source_id']}\n{count}\n{names}"
                                   f"\n单位 {UNITS[record['unit']]} · {record['operation']} · {record['parameters']}"
                                   f"\n{summary}")

    def relationship_source(self, entry, tree_items=None):
        if entry.id in self.invalid_sources:
            return None, "来源记录异常"
        try:
            path = self.store.source_path(entry)
            if path.is_file():
                item = tree_items.get(path) if tree_items is not None else self.find_source(entry)[0]
                return item, "源资产未在树中"
            if self.store.recovered_record(path) is not None:
                return None, "来源已回收"
        except (OSError, RuntimeError):
            pass
        return None, "源文件缺失"

    def locate_item(self, item):
        if not self.is_tree_item(item):
            return
        if self.is_tree_item(self.located_item):
            self.located_item.setData(0, LOCATED_ROLE, None)
        asset_id = item.data(0, DERIVED_ROLE)
        item.setData(0, LOCATED_ROLE, asset_id[:8] if asset_id else "")
        self.located_item = item
        self.reveal_item(item)
        entry = self.entries.get(asset_id)
        label = self.relationship_label(entry) if entry else item.text(0)
        self.window.log_message(f"已定位 · {label}")

    def reveal_item(self, item):
        parent = item.parent()
        while parent is not None:
            parent.setExpanded(True)
            parent = parent.parent()
        self.window.tree.scrollToItem(item)

    def selected(self, item=None):
        window = self.window
        item = window.tree.currentItem() if item is None else item
        if item is None or self.store is None:
            return None, None
        identifier = item.data(0, DERIVED_ROLE)
        if identifier in self.entries:
            entry = self.entries[identifier]
            return entry.asset, entry.metadata["unit"]
        kind = item.data(0, self.kind_role)
        if window.asset is not None and kind == window.asset.kind and item.toolTip(0) == str(window.asset.path):
            unit = "mm" if window.asset.kind == "model" and is_step_model(window.asset.path) else None
            return window.asset, unit
        if kind in self.stitched_kinds and window.frame_store is not None and window.frame_store.result_path.is_file():
            return Asset("point_cloud", window.frame_store.result_path, item.text(0)), "mm"
        path = item.data(0, self.frame_path_role)
        frame_kind = item.data(0, self.frame_kind_role)
        if path is not None and frame_kind == "points":
            return Asset("point_cloud", Path(path), item.text(0)), "mm"
        if path is not None and frame_kind == "mesh":
            return Asset("model", Path(path).with_name(MESH_NAME), item.text(0)), "mm"
        return None, None

    def is_idle(self):
        window = self.window
        roi = window.viewport.roi
        return (
            self.state is None and window.scan_task is None and window.import_task is None
            and not window._closing_preview
            and window.camera_connection.operation is None
            and window.acquisition_controller.state not in ("running", "paused", "stopping")
            and (roi is None or roi.task is None)
        )

    def update_tools(self, *_):
        window = self.window
        asset, _ = self.selected()
        idle = self.is_idle()
        for name, (title, _) in TOOLS.items():
            available = asset is not None and asset.kind == ("point_cloud" if name in CLOUD_TOOLS else "model")
            button = window.deferred_stage_tools[name]
            button.setEnabled(idle and available)
            button.setToolTip(title if available else "请选中项目内对应的点云或网格")
        expanded = self.state == "loading_fill" or self.fill_session is not None
        window.fill_mode.setVisible(expanded)
        window.fill_mode.setEnabled(self.fill_session is not None and window.scan_task is None)
        window.deferred_stage_tools["fillMeshHoles"].setFixedHeight(42 if expanded else 62)
        item = window.tree.currentItem()
        entry = item is not None and item.data(0, DERIVED_ROLE) in self.entries
        window.deferred_stage_tools["exportGeometry"].setEnabled(idle and entry)
        window.deferred_stage_tools["undoGeometryEdit"].setEnabled(idle and entry)

    def open_entry(self, item):
        entry_id = item.data(0, DERIVED_ROLE)
        if entry_id not in self.entries:
            return False
        if item is not self.window.sample_item:
            asset = self.entries[entry_id].asset
            self.window.start_scan_task(
                "正在读取派生资产", partial(read_geometry, asset),
                partial(self.show_entry, item, asset.kind),
            )
        return True

    def intercept_preview_navigation(self, item):
        if self.state == "selecting_boundary":
            if item is self.candidate_item:
                return True
            tree = self.window.tree
            with QSignalBlocker(tree):
                tree.setCurrentItem(self.candidate_item)
            if any(item.data(0, role) is not None for role in (self.kind_role, self.frame_kind_role, DERIVED_ROLE)):
                if self.finish_fill(target=item) and self.is_tree_item(item):
                    tree.setCurrentItem(item)
            return True
        if self.state in ("calculating", "loading_fill") and self.candidate_item is not None and item is not self.candidate_item:
            self.cancel()
        if self.retry_item is not None and item is not self.retry_item:
            self.clear_preview()
        if self.state != "preview":
            return False
        source = self.candidate_item
        if item is source:
            return True
        tree = self.window.tree
        with QSignalBlocker(tree):
            tree.setCurrentItem(source)
        if not any(item.data(0, role) is not None for role in
                   (self.kind_role, self.frame_kind_role, DERIVED_ROLE)):
            return True
        action = self.preview_navigation_choice(item)
        if action == "save":
            self.confirm(target=item)
        elif action == "discard" and self.is_tree_item(item):
            self.clear_preview()
            tree.setCurrentItem(item)
        return True

    def preview_navigation_choice(self, item):
        dialog = QMessageBox(QMessageBox.Icon.Question, "候选结果待处理",
                             "切换到所选资产前，请处理当前候选结果。", parent=self.window)
        dialog.setInformativeText(item.text(0))
        save = dialog.addButton("保存并切换", QMessageBox.ButtonRole.AcceptRole)
        discard = dialog.addButton("舍弃并切换", QMessageBox.ButtonRole.DestructiveRole)
        keep = dialog.addButton("继续预览", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(keep)
        dialog.setEscapeButton(keep)
        dialog.exec()
        return {save: "save", discard: "discard"}.get(dialog.clickedButton())

    def show_entry(self, item, kind, geometry):
        if item is self.window.tree.currentItem():
            self.window.set_view_mode("3d")
            self.window.show_geometry_preview(item, kind, geometry, frame=True)
            self.update_tools()

    def configure(self, tool):
        window = self.window
        item = window.tree.currentItem()
        asset, unit = self.selected(item)
        if asset is None or not window.deferred_stage_tools[tool].isEnabled():
            return
        window.camera_preview.stop()
        title, operation = TOOLS[tool]
        if operation == "fill":
            displayed = window.viewport.faces if item is window.sample_item else None
            self.state = "loading_fill"
            self.candidate_item = item
            self.cancelled = False
            self.stop_mesh.clear()
            self.mesh_pending = True
            self.show_controls("正在读取原网格边界", pending=True)
            window.fill_mode.setCurrentIndex(0)
            window.start_scan_task(
                "正在提取开放边界", partial(self.load_fill_source, asset, displayed, self.stop_mesh),
                partial(self.select_fill_boundary, item, asset, unit),
                on_error=self.failure,
                on_progress=self.mesh_progress,
            )
        else:
            self.parameters(item, asset, unit, title, operation)

    @staticmethod
    def fill_payload(mesh, bounds, *, displayed=None, reduced=None, boundary_data=None):
        from src.reconstruction.mesh_job import check_mesh_preview_budget

        check_mesh_preview_budget(mesh, None)
        if boundary_data is None:
            from src.reconstruction.mesh_processing import mesh_boundary_view

            boundaries, edges, ids = mesh_boundary_view(mesh, session=True)
            boundary_data = edges, ids, {info["id"]: loop for info, loop in boundaries if loop}
        if (isinstance(displayed, Mesh) and np.array_equal(displayed.triangles, np.asarray(mesh.triangles))
                and np.array_equal(displayed.vertices, fit_vertices(np.asarray(mesh.vertices), bounds))):
            faces = displayed
        else:
            faces, _ = display_geometry(mesh, "model", mesh_preview=reduced, mesh_bounds=bounds)
        return faces, boundary_data

    @classmethod
    def load_fill_source(cls, asset, displayed, cancel, *, report=None):
        from src.reconstruction.mesh_job import run_mesh_edit_job

        progress = (lambda message: report(message, -1)) if report is not None else None
        mesh, metrics = run_mesh_edit_job(asset, "boundaries", {}, report=progress, cancel=cancel)
        bounds = mesh.get_min_bound(), mesh.get_max_bound()
        return mesh, bounds, cls.fill_payload(mesh, bounds, displayed=displayed, boundary_data=metrics["boundary_data"])

    def select_fill_boundary(self, item, asset, unit, payload):
        window = self.window
        cancelled = self.cancelled
        self.clear_preview(refresh=False)
        if cancelled or item is not window.tree.currentItem():
            window.update_scan_tools()
            return
        mesh, bounds, (faces, boundaries) = payload
        if not len(boundaries[0]):
            self.clear_preview()
            window.log_message("此网格没有开放边界。", "warning")
            return
        self.state = "selecting_boundary"
        self.candidate_item = item
        self.fill_session = FillSession(asset, unit, mesh, bounds, len(mesh.triangles), faces.preview, [])
        window.set_view_mode("3d")
        self.preview = PartViewport(faces, (), render_settings=RenderSettings("cpu"), enable_roi=False,
                                    patch_start=self.fill_session.original_faces)
        if item is window.sample_item and not window.viewport.overlay_layers:
            self.preview.rotation = window.viewport.rotation
            self.preview.zoom = window.viewport.zoom
            self.preview.pan = QPointF(window.viewport.pan)
            self.preview.pivot = window.viewport.pivot
        self.source_controls = (window.toggle.isEnabled(), window.render_backend.text(),
                                window.render_backend.toolTip(), window.render_backend.isVisible())
        window.toggle.setEnabled(False)
        window.render_backend.setText("CPU 补洞工作网格")
        window.render_backend.show()
        index = window.view_layout.indexOf(window.viewport)
        window.viewport.hide()
        if window.roi_toolbar is not None:
            window.roi_toolbar.hide()
        window.view_layout.insertWidget(index, self.preview, 1)
        self.preview.set_mesh_boundaries(boundaries)
        self.preview.boundary_clicked.connect(self.apply_fill)
        self.preview.show()

        self.controls = QWidget()
        self.controls.setObjectName("geometryEditControls")
        layout = QHBoxLayout(self.controls)
        layout.setContentsMargins(10, 2, 10, 2)
        self.control_label = QLabel("点击要补全的绿色开边或孔内空白处。")
        self.control_label.setTextFormat(Qt.TextFormat.PlainText)
        self.control_label.setWordWrap(True)
        layout.addWidget(self.control_label, 1)
        self.fill_cancel_button = QPushButton("取消本次计算")
        self.fill_cancel_button.clicked.connect(self.cancel_fill_task)
        layout.addWidget(self.fill_cancel_button)
        self.fill_undo_button = QPushButton("撤销上一次")
        self.fill_undo_button.clicked.connect(self.undo_fill)
        layout.addWidget(self.fill_undo_button)
        self.fill_finish_button = QPushButton("完成")
        self.fill_finish_button.clicked.connect(self.finish_fill)
        layout.addWidget(self.fill_finish_button)
        window.view_layout.insertWidget(window.view_layout.count() - 1, self.controls)
        self.update_fill_controls()
        window.update_scan_tools()

    @classmethod
    def compute_fill(cls, mesh, bounds, reduced, original_faces, *, boundary=None, mode=None, undo=None,
                     asset=None, cancel=None):
        from src.reconstruction.mesh_processing import fill_mesh_patch, undo_mesh_patch

        boundary_data = None
        if asset is not None and (len(mesh.triangles) > _FILL_WORKER_TRIANGLES
                                  or len(mesh.vertices) > 3 * _FILL_WORKER_TRIANGLES):
            from src.reconstruction.mesh_job import run_mesh_edit_job

            operation = "patch" if undo is None else "undo"
            parameters = dict(boundary=boundary, mode=mode, original_faces=original_faces) if undo is None else undo
            updated, metrics = run_mesh_edit_job(asset, operation, parameters, report=None, cancel=cancel,
                                                 working_mesh=mesh)
            boundary_data, info = metrics["boundary_data"], metrics.get("patch_info")
        elif undo is None:
            updated, info = fill_mesh_patch(mesh, boundary, mode, original_faces=original_faces)
            info.update(previous_vertices=len(mesh.vertices), previous_faces=len(mesh.triangles))
        else:
            updated = undo_mesh_patch(mesh, undo["previous_vertices"], undo["previous_faces"])
            info = None
        return updated, cls.fill_payload(updated, bounds, reduced=reduced, boundary_data=boundary_data), info

    def apply_fill(self, boundary):
        if boundary is None:
            return
        self.start_fill_task(boundary=boundary, mode=self.window.fill_mode.currentData())

    def undo_fill(self):
        session = self.fill_session
        if session is not None and session.history:
            self.start_fill_task(undo=session.history[-1])

    def start_fill_task(self, *, boundary=None, mode=None, undo=None):
        window = self.window
        session = self.fill_session
        if session is None or window.scan_task is not None:
            return
        session.revision += 1
        session.cancelled = False
        self.stop_mesh.clear()
        revision = session.revision
        self.preview.selected_boundary = boundary
        self.preview.update_view()
        title = "正在撤销补洞" if undo is not None else f"正在补全边界 {boundary}"
        self.control_label.setText(title)
        window.start_scan_task(
            title, partial(self.compute_fill, session.mesh, session.bounds, session.reduced, session.original_faces,
                           boundary=boundary, mode=mode, undo=undo, asset=session.asset, cancel=self.stop_mesh),
            partial(self.fill_completed, session, revision), on_error=partial(self.fill_failed, session, revision),
        )
        self.update_fill_controls()

    def cancel_fill_task(self):
        if self.fill_session is not None and self.window.scan_task is not None:
            self.fill_session.cancelled = True
            self.stop_mesh.set()
            self.fill_cancel_button.setEnabled(False)
            self.control_label.setText("已请求取消，正在等待当前计算结束。")

    def fill_completed(self, session, revision, result):
        if self.fill_session is not session or revision != session.revision:
            return
        if session.cancelled:
            self.fill_failed(session, revision, "")
            return
        session.mesh, (faces, boundaries), info = result
        if info is None:
            session.history.pop()
            message = "已撤销上一次补洞"
        else:
            session.history.append(info)
            name = "曲面" if info["mode"] == "curved" else "平面"
            message = f"已补全边界 {info['id']} · {name}补片 {info['patch_triangles']} 面"
        self.preview.replace_fill_mesh(faces, boundaries)
        self.control_label.setText(f"{message} · 本次已补 {len(session.history)} 处")
        self.update_fill_controls()

    def fill_failed(self, session, revision, error):
        if self.fill_session is not session or revision != session.revision:
            return
        message = "已取消本次补洞计算" if session.cancelled else f"未补全 · {error}"
        self.preview.selected_boundary = None
        self.preview.update_view()
        self.control_label.setText(f"{message} · 本次已补 {len(session.history)} 处")
        self.update_fill_controls()

    def update_fill_controls(self):
        ready = self.window.scan_task is None
        self.window.fill_mode.setEnabled(ready)
        self.fill_undo_button.setEnabled(ready and bool(self.fill_session.history))
        self.fill_finish_button.setEnabled(ready)
        self.fill_cancel_button.setVisible(not ready and self.state != "saving")
        self.fill_cancel_button.setEnabled(not self.fill_session.cancelled)

    def fill_exit_choice(self):
        count = len(self.fill_session.history)
        dialog = QMessageBox(QMessageBox.Icon.Question, "完成局部补洞",
                             f"已补 {count} 处。将本次补全保存为一个派生资产？", parent=self.window)
        save = dialog.addButton("保存本次结果", QMessageBox.ButtonRole.AcceptRole)
        discard = dialog.addButton("舍弃修改", QMessageBox.ButtonRole.DestructiveRole)
        keep = dialog.addButton("继续补洞", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(keep)
        dialog.setEscapeButton(keep)
        dialog.exec()
        choice = {save: "save", discard: "discard"}.get(dialog.clickedButton())
        dialog.deleteLater()
        return choice

    def fill_save_unit(self):
        session = self.fill_session
        if session.unit is not None:
            return session.unit
        dialog = GeometryParameters(self.window, "保存补洞结果", session.asset, None, ())
        box = dialog.findChild(QDialogButtonBox)
        box.button(QDialogButtonBox.StandardButton.Ok).setText("保存本次结果")
        unit = dialog.values()[0] if dialog.exec() == QDialog.DialogCode.Accepted else None
        dialog.deleteLater()
        return unit

    def finish_fill(self, *, target=None, after_save=None):
        session = self.fill_session
        if session is None:
            return True
        if self.window.scan_task is not None:
            return False
        action = self.fill_exit_choice() if session.history else "discard"
        if action == "discard":
            self.clear_preview()
            return True
        if action != "save":
            return False
        unit = self.fill_save_unit()
        if unit is None:
            return False
        session.unit = unit
        self.state = "saving"
        self.control_label.setText("正在保存本次补洞结果…")
        metrics = {"triangles": len(session.mesh.triangles), "vertices": len(session.mesh.vertices),
                   "filled_holes": len(session.history), "patches": session.history}
        parameters = {"mode": "adaptive", "patch_modes": [info["mode"] for info in session.history]}
        self.window.start_scan_task(
            "正在发布补洞结果",
            partial(self.store.publish, session.asset, session.mesh, "model", "局部补洞", unit,
                    "fill", parameters, metrics),
            partial(self.fill_published, target, after_save), on_error=self.fill_save_failed,
        )
        self.update_fill_controls()
        return False

    def fill_published(self, target, after_save, entry):
        if after_save is None:
            self.published(target, entry)
            return
        self.clear_preview(refresh=False)
        self.add_entry(entry)
        self.refresh_relationships()
        self.window.log_message(f"已保存派生资产 · {entry.asset.name}")
        self.window.update_scan_tools()
        after_save()

    def fill_save_failed(self, error):
        self.state = "selecting_boundary"
        self.control_label.setText(f"保存失败，可重试 · {error}")
        self.update_fill_controls()
        self.window.update_scan_tools()

    def parameters(self, item, asset, unit, title, operation, *, previous=None):
        if item is not self.window.tree.currentItem():
            return
        selector = None
        fields = PARAMETERS.get(operation, ())
        roi = self.window.viewport.roi if item is self.window.sample_item else None
        history = roi.history if roi and asset.kind == "point_cloud" else None
        cropped = history and (history.current is not history.source or history.visibility is not None)
        scope = f"输入：{'裁剪后的可见点' if cropped else '当前点云'} {history.visible_count:,} 点。" if history else None
        supports_overlap = (
            operation == "deduplicate" and self.window.frame_store is not None
            and asset.path == self.window.frame_store.result_path
        )
        if operation == "deduplicate":
            choices = [
                ("按单帧最小点距清理", "spacing_cleanup"),
                ("局部近重复点（自适应）", "near_duplicates"),
                ("仅完全重复坐标", "deduplicate"),
                ("点云去重影", "ghost_cleanup"),
            ]
            if supports_overlap:
                choices.insert(0, ("拼接共有区域减点", "registered_density"))
            selector = ("operation", "清理方式", choices)
            fields = (
                ("max_gap_mm", "最大层间距（mm）", .12, .001, 1.0),
                ("min_spacing_mm", "单帧最小点距（mm）", .2, .000001, 100.0),
                ("spacing_ratio", "近重复距离系数（越大削减越多）", .30, .01, .45),
            ) + (fields if supports_overlap else ())
        elif operation == "reconstruct":
            scope = "处理裁剪后的可见点。" if cropped else "处理已保存的源点云。"
            selector = ("method", "封装算法", [("BPA 滚球", "bpa"), ("Poisson", "poisson"), ("平面保边", "planar")])
        dialog = GeometryParameters(self.window, title, asset, unit, fields, selector=selector,
                                    scope=scope, previous=previous,
                                    mesh_subset_count=history.visible_count if cropped else None)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        unit, parameters = dialog.values()
        if operation == "deduplicate":
            operation = parameters.pop("operation")
            if operation == "deduplicate":
                parameters.clear()
                title = "精确去重"
            elif operation == "near_duplicates":
                parameters = {"spacing_ratio": parameters["spacing_ratio"]}
                title = "局部近重复点清理"
            elif operation == "spacing_cleanup":
                spacing_mm = parameters["min_spacing_mm"]
                scale = MILLIMETERS_PER_UNIT[unit]
                parameters = {"min_spacing_mm": spacing_mm, "min_spacing": spacing_mm / scale}
                title = "按单帧最小点距清理"
            elif operation == "ghost_cleanup":
                parameters = {"max_gap_mm": parameters["max_gap_mm"], "keep_layer": parameters["keep_layer"]}
                title = "点云去重影"
            else:
                parameters.pop("max_gap_mm")
                parameters.pop("keep_layer")
                parameters.pop("spacing_ratio")
                parameters.pop("min_spacing_mm")
                title = "拼接共有区域减点"
        self.start_candidate(item, asset, unit, title, operation, parameters)

    def start_candidate(self, item, asset, unit, title, operation, parameters):
        if self.state is not None or self.window.scan_task is not None or self.window._closing_preview:
            return
        self.window.set_view_mode("3d")
        roi = self.window.viewport.roi if item is self.window.sample_item else None
        history = roi.history if roi and asset.kind == "point_cloud" else None
        subset = None
        if history is not None:
            rows = history.processing_rows()
            if rows is not None:
                subset = (rows, len(history.source))
        self.window.viewport.setEnabled(False)
        self.state = "calculating"
        self.candidate_item = item
        self.cancelled = False
        self.retry_item = None
        self.stop_mesh.clear()
        self.mesh_pending = operation == "reconstruct" or asset.kind == "model"
        if operation == "reconstruct" and (parameters.get("auto_fill_small_holes") or parameters.get("method") == "planar"):
            parameters = {**parameters, "millimeters_per_unit": MILLIMETERS_PER_UNIT[unit]}
        if operation == "ghost_cleanup":
            parameters = {**parameters, "millimeters_per_unit": MILLIMETERS_PER_UNIT[unit]}
        self.show_controls(f"正在计算{title}", pending=True)
        compute = partial(self.compute, asset, operation, parameters, subset)
        retry_operation = "deduplicate" if operation == "ghost_cleanup" else operation
        previous = {**parameters, "operation": operation} if operation == "ghost_cleanup" else parameters
        retry = partial(self.parameters, item, asset, unit, title, retry_operation, previous=previous)
        mesh = self.mesh_pending or operation == "ghost_cleanup"
        self.window.start_scan_task(
            f"正在计算{title}", compute,
            partial(self.show_candidate, item, asset, unit, title, operation, parameters),
            on_error=partial(self.failure, retry=retry if mesh else None, item=item, title=title),
            on_progress=self.mesh_progress if mesh else None,
        )

    def compute(self, asset, operation, parameters, subset=None, *, report=None):
        if operation == "ghost_cleanup":
            from src.core.system_resources import SystemResourceSampler
            from src.project.derived_geometry import point_cloud_header_count

            count = len(subset[0]) if subset is not None else point_cloud_header_count(asset.path)
            available = SystemResourceSampler().available_memory_bytes()
            if available is not None and count is not None and count * 200 + 512 * 1024**2 > available * .6:
                raise ValueError("去重影可用内存不足，请裁剪后再试。")
            if parameters["keep_layer"] != "auto" and subset is None:
                raise ValueError("手动选层需要先裁剪一处局部双层点带。")
            if report is not None:
                report("正在读取点云", -1)
        if operation != "reconstruct" and asset.kind != "model":
            source = load_metric_geometry(asset) if subset is None else load_metric_subset(asset, *subset)
        removed = diagnostics = None
        if operation == "reconstruct":
            from src.reconstruction.mesh_job import run_mesh_job

            progress = (lambda message: report(message, -1)) if report is not None else None
            upstream = None
            method = parameters.get("method", "bpa")
            needs_support = method == "planar" or (method == "bpa" and parameters.get("auto_fill_small_holes") is True)
            if self.store is not None and subset is None and needs_support:
                unit = next((unit for unit, factor in MILLIMETERS_PER_UNIT.items()
                             if factor == parameters.get("millimeters_per_unit")), None)
                upstream = self.store.voxel_parent_evidence(asset, unit)
            job_options = {"upstream": upstream} if upstream is not None else {}
            geometry, metrics = run_mesh_job(asset, parameters, subset, report=progress, cancel=self.stop_mesh,
                                             **job_options)
            diagnostics = metrics.pop("vertex_density", None)
            if diagnostics is not None and len(diagnostics):
                metrics["density_median"] = float(np.median(diagnostics))
            kind = "model"
        elif asset.kind == "model":
            from src.reconstruction.mesh_job import run_mesh_edit_job

            progress = (lambda message: report(message, -1)) if report is not None else None
            geometry, metrics = run_mesh_edit_job(asset, operation, parameters, report=progress, cancel=self.stop_mesh)
            kind = "model"
        else:
            from src.pointcloud.processing import process_cloud

            inputs = parameters.copy()
            if operation == "ghost_cleanup":
                scale = parameters["millimeters_per_unit"]
                inputs.update(roi=subset is not None, max_gap=parameters["max_gap_mm"] / scale,
                              cancel=self.stop_mesh.is_set,
                              report=(lambda message: report(message, -1)) if report is not None else None)
                provenance = None
                if parameters["keep_layer"] == "auto" and self.window.frame_store is not None:
                    if report is not None:
                        report("正在核验来源帧与位姿", -1)
                    try:
                        provenance = load_registered_overlap(
                            source, asset.path, self.window.frame_store, inputs["max_gap"] * 2,
                            source_rows=subset[0] if subset is not None else None,
                            for_ghost=True, cancel=self.stop_mesh.is_set,
                        )
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        raise ValueError(f"{error} · 可裁剪单个区域后手动选层。") from error
                if provenance is not None:
                    labels, frames, rms, normals = provenance
                    inputs.update(source_ids=labels, source_normals=normals, registration_verified=True)
            if operation == "registered_density":
                labels, frames, rms = load_registered_overlap(
                    source, asset.path, self.window.frame_store, parameters["distance"],
                    source_rows=subset[0] if subset is not None else None,
                    rms_limit=parameters.get("max_registration_rms_mm", 0),
                )
                inputs.update(source_ids=labels, registration_verified=True)
            geometry, metrics, indices = process_cloud(source, operation, inputs)
            if operation == "spacing_cleanup" and "nearest_spacing_quantiles" in metrics:
                scale = parameters["min_spacing_mm"] / parameters["min_spacing"]
                metrics["nearest_spacing_mm"] = " / ".join(
                    f"{value * scale:.4g}" for value in metrics["nearest_spacing_quantiles"]
                )
            if operation == "registered_density":
                # The registered file has no normals. The temporary neighbor normals
                # determine support but are not an attribute of the published source.
                import open3d as o3d

                geometry.normals = o3d.utility.Vector3dVector()
                metrics["source_frames"] = frames
                metrics["registration_rms_mm"] = rms
                metrics["supported_overlap"] = f"{metrics['supported_overlap_ratio']:.2%}"
            if operation == "ghost_cleanup":
                metrics["ghost_source"] = "已核验" if provenance is not None else "局部手动选层"
                if provenance is not None:
                    metrics["source_frames"] = frames
                    metrics["registration_rms_mm"] = rms
                if metrics["ghost_gap"] is not None:
                    metrics["ghost_gap_mm"] = metrics.pop("ghost_gap") * scale
                if not len(indices):
                    raise ValueError(f"未找到满足保护条件的双层区域 · 保留区域 {metrics['ghost_protected']} 处。")
            if operation in ("outliers", "ghost_cleanup") and indices is not None and len(indices):
                stride = max(1, (len(indices) + 49_999) // 50_000)
                removed = np.asarray(source.points)[indices[::stride]]
            kind = "point_cloud"
        if subset is not None:
            metrics["input_scope"] = "裁剪后的可见点"
        if kind == "model":
            from src.reconstruction.mesh_job import check_mesh_preview_budget
            from src.reconstruction.mesh_processing import ReconstructionCancelled

            if self.stop_mesh.is_set():
                raise ReconstructionCancelled()
            check_mesh_preview_budget(geometry, diagnostics)
            if report is not None:
                report("准备候选预览", -1)
        preview = display_geometry(geometry, kind, removed=removed)
        return Candidate(geometry, preview, kind, metrics, diagnostics)

    def mesh_progress(self, text, _value):
        if self.state not in ("calculating", "loading_fill") or self.cancelled:
            return
        if text.partition(" · ")[0].endswith("完成"):
            self.window.log_message(text)
            return
        self.mesh_stage = (text, monotonic())
        self.update_mesh_elapsed()
        self.mesh_clock.start()

    def update_mesh_elapsed(self):
        if self.mesh_stage is not None and self.control_label is not None:
            text, started = self.mesh_stage
            self.control_label.setText(f"{text} · 已耗时 {monotonic() - started:.0f} 秒")

    def stop_mesh_clock(self):
        self.mesh_clock.stop()
        self.mesh_stage = None

    def show_controls(self, text, *, pending=False, retry=None):
        window = self.window
        if self.controls is not None:
            self.controls.hide()
            self.controls.deleteLater()
        self.controls = QWidget()
        self.controls.setObjectName("geometryEditControls")
        layout = QHBoxLayout(self.controls)
        layout.setContentsMargins(10, 2, 10, 2)
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        layout.addWidget(label, 1)
        self.control_label = label
        discard = QPushButton("关闭" if retry else "取消计算" if pending else "舍弃预览")
        discard.clicked.connect(self.clear_preview if retry else self.cancel)
        layout.addWidget(discard)
        if retry is not None:
            button = QPushButton("调整参数并重试")
            button.clicked.connect(retry)
            layout.addWidget(button)
        elif not pending:
            save = QPushButton("保存为新资产")
            save.clicked.connect(self.confirm)
            layout.addWidget(save)
        window.view_layout.insertWidget(window.view_layout.count() - 1, self.controls)

    def show_candidate(self, item, asset, unit, title, operation, parameters, candidate):
        self.stop_mesh_clock()
        if self.cancelled or item is not self.window.tree.currentItem():
            if self.cancelled and self.mesh_pending:
                self.window.log_message("已取消网格任务。")
            self.clear_preview()
            return
        self.state = "preview"
        self.candidate = (asset, unit, title, operation, parameters, candidate)
        self.candidate_item = item
        window = self.window
        self.source_controls = (window.toggle.isEnabled(), window.render_backend.text(),
                                window.render_backend.toolTip(), window.render_backend.isVisible())
        window.toggle.setEnabled(False)
        window.render_backend.setText("CPU 候选预览")
        window.render_backend.setToolTip("")
        window.render_backend.show()
        window.view_hint.setText(VIEW_CONTROLS)
        # Preview in the existing viewport slot and retain the source widget and its ROI history.
        repair = candidate.metrics.get("auto_small_holes")
        self.preview = PartViewport(
            *candidate.preview, render_settings=RenderSettings("cpu"), enable_roi=False,
            patch_start=repair["patch_start"] if repair and repair["filled"] else None,
        )
        self.preview.rotation = window.viewport.rotation
        index = window.view_layout.indexOf(window.viewport)
        window.viewport.hide()
        if window.roi_toolbar is not None:
            window.roi_toolbar.hide()
        window.view_layout.insertWidget(index, self.preview, 1)
        self.preview.show()
        compact = {"input_scope", "input_count", "output_count", "removed_count", "registration_rms_mm", "input_triangles",
                   "supported_overlap", "nearest_spacing_mm", "triangles", "components", "boundary_edges",
                   "non_manifold_edges", "self_intersecting", "watertight", "deviation_p95",
                   "density_median", "diagnostics_skipped", "ghost_regions", "ghost_protected",
                   "ghost_gap_mm", "ghost_retained_side", "ghost_source"}
        summary = self.summary({key: value for key, value in candidate.metrics.items() if key in compact})
        if operation == "outliers":
            summary += " · 橙红色表示待删点（最多预览 50,000 点）"
        if candidate.metrics.get("target_already_met"):
            summary += " · 输入面数已满足目标，保留源几何"
        if planar := candidate.metrics.get("planar_regions"):
            summary += (f" · 平面面域 {planar['regions']} · 保护边段 {planar['protected_edges']}"
                        f" · 面内闭环 {planar['supported_loops']} · 开边 {planar['baseline_open_edges']} → {planar['open_edges']}")
            if planar.get("fallback"):
                summary += f" · {planar['fallback']}"
            reasons = " · ".join(f"{name} {count} 区" for name, count in planar["skipped"].items())
            if reasons:
                window.log_message(f"保留原区域 · {reasons}")
        if operation == "ghost_cleanup":
            summary += " · 橙红色表示拟删点（最多预览 50,000 点）"
        if operation == "deduplicate":
            summary += " · 仅处理完全重复的 XYZ，疑似双层需核对来源与截面"
        if repair:
            skipped = sum(repair["skipped"].values())
            summary += f" · 自动补小孔 {repair['filled']} 处 · 跳过 {skipped} 处"
            evidence = repair.get("evidence", {})
            if evidence.get("kind") == "upstream":
                summary += " · 证据：直接上游实测点"
                window.log_message(f"补孔证据 · {evidence['source_id']} · 采用 {evidence['used_points']:,} 点")
            elif evidence.get("fallback"):
                summary += " · 证据：选中点云"
                window.log_message(f"补孔证据改用选中点云 · {evidence['fallback']}", "warning")
            else:
                summary += " · 证据：选中点云"
            if repair["filled"]:
                summary += f" · 浅蓝色补片 {repair['patch_triangles']} 面"
            if repair.get("fallback"):
                summary += f" · {repair['fallback']}，已保留 BPA 基准"
            if repair["skipped"]:
                reasons = " · ".join(f"{reason} {count} 处" for reason, count in repair["skipped"].items())
                window.log_message(f"自动补小孔跳过 · {reasons}")
        self.show_controls(f"{title}计算完成，候选结果待保存或舍弃 · {summary}")
        if operation == "ghost_cleanup" and parameters["keep_layer"] in ("positive", "negative"):
            axis = "XYZ"[int(np.argmax(np.abs(candidate.metrics["ghost_axis"])))]
            self.control_label.setText(self.control_label.text() + f" · 正侧朝 +{axis}")
            button = QPushButton("预览另一层")
            button.clicked.connect(self.preview_other_ghost_layer)
            self.controls.layout().insertWidget(1, button)
        window.log_message(f"{title}预览 · {self.summary(candidate.metrics)}")
        window.update_scan_tools()

    def preview_other_ghost_layer(self):
        asset, unit, title, operation, parameters, _ = self.candidate
        item = self.candidate_item
        opposite = "negative" if parameters["keep_layer"] == "positive" else "positive"
        self.clear_preview()
        self.start_candidate(item, asset, unit, title, operation, {**parameters, "keep_layer": opposite})

    def confirm(self, *, target=None):
        if self.state != "preview":
            return
        source, unit, title, operation, parameters, candidate = self.candidate
        self.state = "saving"
        self.controls.setEnabled(False)
        self.window.log_message("正在保存候选结果。")
        self.window.start_scan_task(
            "正在发布派生资产",
            partial(self.store.publish, source, candidate.geometry, candidate.kind, title, unit, operation,
                    parameters, candidate.metrics, diagnostics=candidate.diagnostics),
            partial(self.published, target), on_error=self.publish_failed,
        )

    def published(self, target, entry):
        self.clear_preview(refresh=False)
        item = self.add_entry(entry)
        self.refresh_relationships()
        self.window.log_message(f"已保存派生资产 · {entry.asset.name} · {entry.metadata['count']:,}")
        self.window.update_scan_tools()
        tree = self.window.tree
        if target is not None and not self.is_tree_item(target):
            self.window.log_message("切换目标已不存在，已选中刚保存的资产。", "warning")
            target = None
        chosen = target if target is not None else item
        self.reveal_item(chosen)
        tree.setCurrentItem(chosen)
        self.window.activate_preview(chosen, force=True)

    def is_tree_item(self, item):
        try:
            return item is not None and item.treeWidget() is self.window.tree
        except RuntimeError:
            return False

    def publish_failed(self, error):
        self.state = "preview"
        self.controls.setEnabled(True)
        self.window.update_scan_tools()
        self.window.log_message(f"保存候选失败，可重试或舍弃：{error}", "error")
        self.window.toggle_messages.setChecked(True)

    def cancel(self):
        if self.state in ("calculating", "loading_fill"):
            self.cancelled = True
            self.stop_mesh.set()
            self.stop_mesh_clock()
            message = "正在停止网格任务…" if self.mesh_pending else "已请求取消，正在等待当前步骤结束。"
            if self.controls is not None:
                self.controls.setEnabled(False)
                self.control_label.setText(message)
            self.window.log_message(message)
        elif self.state == "preview":
            self.clear_preview()

    def clear_preview(self, *, refresh=True):
        window = self.window
        self.stop_mesh_clock()
        if self.fill_session is not None:
            self.preview.boundary_clicked.disconnect(self.apply_fill)
            if self.candidate_item is window.sample_item and not window.viewport.overlay_layers:
                window.viewport.rotation = self.preview.rotation
                window.viewport.zoom = self.preview.zoom
                window.viewport.pan = QPointF(self.preview.pan)
                window.viewport.pivot = self.preview.pivot
                window.viewport.update_view()
            self.fill_session = None
            self.fill_cancel_button = self.fill_undo_button = self.fill_finish_button = None
        if self.controls is not None:
            self.controls.hide()
            self.controls.deleteLater()
            self.controls = None
            self.control_label = None
        if self.preview is not None:
            self.preview.close()
            self.preview.deleteLater()
            self.preview = None
            window.viewport.show()
            if window.roi_toolbar is not None:
                window.roi_toolbar.show()
        if self.source_controls is not None:
            enabled, text, tooltip, visible = self.source_controls
            self.source_controls = None
            window.toggle.setEnabled(enabled)
            window.render_backend.setText(text)
            window.render_backend.setToolTip(tooltip)
            window.render_backend.setVisible(visible)
            window.update_roi_hint()
        window.viewport.setEnabled(True)
        self.state = self.candidate = None
        self.mesh_pending = False
        self.candidate_item = self.retry_item = None
        if hasattr(window, "project_scene"):
            window.project_scene.update_controls()
        if refresh:
            window.update_scan_tools()

    def failure(self, error, *, retry=None, item=None, title="网格任务"):
        cancelled = self.cancelled and self.state in ("calculating", "loading_fill")
        was_mesh = self.mesh_pending
        self.clear_preview()
        if cancelled and was_mesh:
            self.window.log_message("已取消网格任务。")
        if not cancelled:
            self.window.log_message(error, "error")
            self.window.toggle_messages.setChecked(True)
            if retry is not None and item is self.window.tree.currentItem():
                self.retry_item = item
                stage = error.split(" · ", 1)[0].splitlines()[0]
                caption = error if stage.startswith("内存保护") else f"{title}失败 · {stage}"
                self.show_controls(f"{caption}。详细信息见信息输出。", retry=retry)

    def open_asset_menu(self, position):
        tree = self.window.tree
        item = tree.itemAt(position)
        if item is None or not self.is_idle():
            return
        asset_id = item.data(0, DERIVED_ROLE)
        if asset_id not in self.entries or self.items.get(asset_id) is not item:
            return
        menu = QMenu(tree)
        menu.setObjectName("derivedAssetMenu")
        source, status = self.relationship_source(self.entries[asset_id])
        source_action = menu.addAction("定位源资产" if source is not None else status)
        source_action.setEnabled(source is not None)
        references = self.references[asset_id]
        related = menu.addMenu(f"定位下游资产（{len(references)}）")
        related.setEnabled(bool(references))
        targets = {related.addAction(self.relationship_label(entry)): self.items[entry.id] for entry in references}
        delete = menu.addAction("删除派生资产…")
        selected = menu.exec(tree.viewport().mapToGlobal(position))
        menu.deleteLater()
        if selected is delete:
            self.confirm_trash(asset_id)
        elif selected is source_action and source is not None:
            self.locate_item(source)
        elif selected in targets:
            self.locate_item(targets[selected])

    def confirm_trash(self, asset_id):
        entry = self.entries.get(asset_id)
        if entry is None or not self.is_idle():
            return
        window = self.window
        dialog = QMessageBox(QMessageBox.Icon.Warning, "删除派生资产",
                             f"将「{entry.asset.name}」移到本工程的回收目录？", parent=window)
        dialog.setObjectName("derivedAssetTrashDialog")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        kind, unit = ("网格", "面") if entry.asset.kind == "model" else ("点云", "点")
        details = f"{kind} · {entry.metadata['count']:,} {unit}\n资产 ID {entry.id}"
        if self.references[asset_id]:
            details += "\n下游资产将保留，并可继续使用。"
        dialog.setInformativeText(details)
        cancel = dialog.addButton(QMessageBox.StandardButton.Cancel)
        cancel.setText("取消")
        move = dialog.addButton("移到回收目录", QMessageBox.ButtonRole.DestructiveRole)
        move.setObjectName("moveDerivedAssetToTrash")
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        confirmed = dialog.clickedButton() is move
        dialog.deleteLater()
        if confirmed and asset_id in self.entries and self.is_idle():
            window.start_scan_task(
                "正在删除派生资产", partial(self.store.trash, asset_id),
                partial(self.finish_trash, asset_id), on_error=self.trash_failed,
            )

    def finish_trash(self, asset_id, destination):
        window = self.window
        tree = window.tree
        item = self.items[asset_id]
        was_sample = item is window.sample_item
        was_displayed = was_sample and window.view_stack.currentWidget() is window.geometry_view
        if self.retry_item is item:
            self.clear_preview(refresh=False)
        window.project_scene.remove(item)
        self.items.pop(asset_id)
        entry = self.entries.pop(asset_id)
        if self.located_item is item:
            self.located_item = None
        empty = not window.project_scene.visible
        if was_sample and empty:
            window.present_geometry(None, None, None)
        source, asset = self.find_source(entry) if was_displayed and empty else (None, None)
        with QSignalBlocker(tree):
            if was_displayed and empty:
                tree.setCurrentItem(source)
            elif tree.currentItem() is item:
                tree.setCurrentItem(window.sample_item)
            self.refresh_relationships()
            item.parent().removeChild(item)
            self.group.setHidden(not self.entries)
        if window.project_scene.selected is item:
            window.project_scene.selected = tree.currentItem()
        window.project_scene.update_controls()
        window.log_message(f"已移到回收目录 · {entry.asset.name}（{asset_id[:8]}） · {destination}")
        window.update_scan_tools()
        if was_displayed and empty:
            self.restore_source(source, asset)

    def trash_failed(self, error):
        self.window.log_message(f"删除派生资产失败 · {error}", "error")
        dialog = QMessageBox(QMessageBox.Icon.Warning, "删除派生资产失败", error, parent=self.window)
        dialog.setObjectName("derivedAssetTrashDialog")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.exec()
        dialog.deleteLater()

    def restore_source(self, item, asset):
        window = self.window
        if item is None:
            window.log_message("源资产不可用，已清空三维视口。", "warning")
            return
        frame_kind = item.data(0, self.frame_kind_role)
        if frame_kind in ("mesh", "points"):
            read = partial(read_frame_asset, item.data(0, self.frame_path_role), frame_kind)
        else:
            read = partial(read_geometry, asset)

        def show(geometry):
            if window.tree.currentItem() is item:
                is_project_asset = window.asset is not None and window.asset.path == asset.path
                window.show_geometry_preview(item, asset.kind, geometry, frame=not is_project_asset)

        window.start_scan_task(
            "正在显示源资产", read, show,
            on_error=lambda error: window.log_message(f"无法显示源资产 · {error}", "warning"),
        )

    def find_source(self, entry):
        try:
            path = self.store.source_path(entry)
        except (OSError, RuntimeError):
            return None, None
        node = QTreeWidgetItemIterator(self.window.tree)
        while item := node.value():
            asset, _ = self.selected(item)
            if asset is not None and asset.path == path:
                return item, asset
            node += 1
        return None, None

    def use_source(self):
        target = self.window.tree.currentItem()
        entry = self.entries.get(target.data(0, DERIVED_ROLE)) if target is not None else None
        if entry is not None:
            item, _ = self.find_source(entry)
            if item is not None:
                self.window.tree.setCurrentItem(item)

    def export(self):
        item = self.window.tree.currentItem()
        entry = self.entries.get(item.data(0, DERIVED_ROLE)) if item is not None else None
        if entry is None or self.window.scan_task is not None:
            return
        asset = entry.asset
        unit = entry.metadata["unit"]
        filters = "PLY (*.ply)" if asset.kind == "point_cloud" else "PLY (*.ply);;STL (*.stl)"
        path, selected = QFileDialog.getSaveFileName(
            self.window, f"导出几何 · 坐标单位 {UNITS[unit]}", str(Path.home() / asset.name), filters,
        )
        if not path:
            return
        destination = Path(path)
        if selected.startswith("STL"):
            destination = destination.with_suffix(".stl")
        elif destination.suffix.lower() != ".ply":
            destination = destination.with_suffix(".ply")
        resolved = destination.resolve()
        original = self.window.project.asset
        if (resolved.is_relative_to(self.store.directory)
                or resolved.is_relative_to(self.window.project.acquisition_directory)
                or (original is not None and resolved == original.path)):
            self.window.log_message("导出位置不能覆盖项目中已保存的资产。", "warning")
            return
        self.window.start_scan_task(
            "正在导出几何", partial(export_derived_asset, entry, destination),
            lambda _: self.window.log_message(f"已导出 {destination} · 坐标单位 {UNITS[unit]}"),
        )

    @staticmethod
    def summary(metrics):
        def display(value):
            if value is None:
                return "未检查"
            if isinstance(value, bool):
                return "是" if value else "否"
            if isinstance(value, (int, float)):
                return f"{value:,.6g}" if isinstance(value, float) else f"{value:,}"
            return str(value)

        return " · ".join(
            str(value) if key == "diagnostics_skipped" else f"{METRIC_NAMES.get(key, key)} {display(value)}"
            for key, value in metrics.items()
            if value is None or isinstance(value, (str, int, float, bool))
        )
