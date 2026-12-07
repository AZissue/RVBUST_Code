from dataclasses import dataclass
from functools import partial
from pathlib import Path

from PySide6.QtCore import QObject, QSignalBlocker, QThreadPool, Qt
from PySide6.QtWidgets import QMessageBox

import numpy as np

from src.project.geometry import Asset, Mesh, PointCloud, PreviewTransform, read_geometry
from src.reconstruction.registered_cloud import read_cloud_header
from .background_task import BackgroundTask
from .frame_preview import read_frame_asset
from .geometry_overlay import IDENTITY, Layer, camera_coordinates, convert_camera


UNIT_SCALES = {"mm": 1., "m": 1000., "in": 25.4}


@dataclass(frozen=True)
class SceneSource:
    key: tuple
    root: object
    unit: str | None
    coordinate: str | None
    load: object
    lineage_verified: bool = True


class ProjectScene(QObject):
    def __init__(self, window, frame_role, path_role, derived_role, stitched_kind):
        super().__init__(window)
        self.window = window
        self.frame_role = frame_role
        self.path_role = path_role
        self.derived_role = derived_role
        self.stitched_kind = stitched_kind
        self.visible = {}
        self.pending = {}
        self.load_task = None
        self.confirmed = set()
        self.raw_camera_overlay = False
        self.suspended = False
        self.closing = False
        self.selected = window.sample_item
        self.stitch_revision = None
        self.stitch_poses = {}
        self.saved_camera = None
        self.refreshing = False
        self.confirming = False
        self.held_result = None
        if window.sample_item is not None:
            source = self.source(window.sample_item)
            if source is not None:
                geometry = self.geometry(window.sample_item)
                self.visible[source.key] = window.sample_item, source, geometry
        self.native_context = self.context_for(window.sample_item, self.geometry(window.sample_item))
        self.update_controls()

    def geometry(self, item):
        if item is None:
            return None
        kind = item.data(0, Qt.ItemDataRole.UserRole)
        return self.window.preview_geometries.get(kind)

    def source(self, item):
        if item is None:
            return None
        window = self.window
        asset, unit = window.geometry_edit.selected(item)
        kind = item.data(0, Qt.ItemDataRole.UserRole)
        frame = item.data(0, self.frame_role)
        path = item.data(0, self.path_role)
        entry_id = item.data(0, self.derived_role)
        if frame in ("mesh", "points"):
            path = Path(path).resolve()
            return SceneSource(("frame", path, frame), path, "mm", None,
                               partial(read_frame_asset, path, frame))
        if entry_id in window.geometry_edit.entries:
            entry = window.geometry_edit.entries[entry_id]
            store = window.geometry_edit.store
            records = {value.asset.path: value.metadata for value in window.geometry_edit.entries.values()}
            root = entry.asset.path
            seen = set()
            coordinate = None
            verified = False
            while root not in seen:
                seen.add(root)
                record = records.get(root)
                if record is None:
                    record = store.recovered_record(root)
                if record is None:
                    verified = not root.is_relative_to(store.directory) and root.is_file()
                    break
                name = record.get("coordinate_system", "source")
                if isinstance(name, str) and name and name != "source":
                    coordinate = name
                    verified = True
                    break
                try:
                    source_path = (store.package / record["source_id"]).resolve()
                    if not source_path.is_relative_to(store.package):
                        break
                except (OSError, RuntimeError):
                    break
                root = source_path
            # An archived Mesh and its NPZ use the coordinates of the same frame.
            if root.name == "mesh.stl":
                root = next((record for record in window.frame_items if record.parent == root.parent), root)
            return SceneSource(("derived", entry_id), root, unit, coordinate, partial(read_geometry, asset),
                               lineage_verified=verified)
        if kind in ("model", "point_cloud", self.stitched_kind):
            if asset is None:
                if kind == self.stitched_kind or (window.is_demo and item is window.sample_item):
                    return None
                path = Path(item.toolTip(0)).resolve()
                asset = Asset(kind, path, item.text(0))
            path = asset.path.resolve()
            return SceneSource((kind, path), path, unit, None, partial(read_geometry, asset))
        return None

    @staticmethod
    def pick_geometry(geometry):
        return next((part for part in geometry or () if isinstance(part, (Mesh, PointCloud))), None)

    def pose(self, source):
        if source is None or not source.lineage_verified or source.coordinate is not None:
            return None
        if self.raw_camera_overlay and self.is_raw_points(source):
            return None
        return self.stitch_poses.get(source.root)

    @staticmethod
    def is_raw_points(source):
        return source.key[0] == "frame" and source.key[2] == "points"

    def set_raw_camera_overlay(self, enabled):
        if enabled == self.raw_camera_overlay:
            return True
        if self.suspended or self.confirming or self.window.geometry_edit.state is not None:
            self.window.log_message("请退出当前编辑或测量后再切换叠加坐标。", "warning")
            return False
        if enabled and any(not self.is_raw_points(source)
                           for _, source, _ in self.visible.values()):
            self.window.log_message("请先取消勾选非原始帧点云，再切换到相机坐标叠加。", "warning")
            return False
        if enabled and any(not self.is_raw_points(source)
                           for _, _, source, _ in self.pending.values()):
            self.window.log_message("请先取消正在加载的非原始帧对象，再切换到相机坐标叠加。", "warning")
            return False
        self.save_camera()
        self.raw_camera_overlay = enabled
        if not enabled:
            previous = tuple(self.visible.values())
            self.visible.clear()
            for item, source, geometry in previous:
                if self.allow(item, source) and self.checked(item):
                    self.visible[source.key] = item, source, geometry
                else:
                    self.set_checked(item, False)
        self.refresh()
        self.resume_load()
        return True

    def read_stitch_poses(self):
        if self.window.frame_store is None:
            return
        path = self.window.frame_store.result_path
        try:
            stat = path.stat()
            revision = stat.st_mtime_ns, stat.st_size
        except OSError:
            self.stitch_revision = None
            self.stitch_poses.clear()
            return
        if revision == self.stitch_revision:
            return
        self.stitch_revision = revision
        self.stitch_poses = {}
        try:
            header = read_cloud_header(path)
        except (OSError, ValueError):
            return
        by_name = {}
        duplicate = set()
        for frame in self.window.frame_items:
            if frame.name in by_name:
                duplicate.add(frame.name)
            by_name[frame.name] = frame.resolve()
        for name, pose in zip(header.sources, header.transforms):
            if name in by_name and name not in duplicate:
                rotation = pose[:3, :3]
                if (np.allclose(rotation @ rotation.T, np.eye(3), atol=1e-6)
                        and np.allclose(pose[3], (0, 0, 0, 1))):
                    self.stitch_poses[by_name[name]] = tuple(map(tuple, pose))

    def related(self, first, second):
        if not first.lineage_verified or not second.lineage_verified:
            return first.key == second.key
        if self.raw_camera_overlay and self.is_raw_points(first) and self.is_raw_points(second):
            return True
        if first.root == second.root:
            return first.coordinate == second.coordinate
        if first.coordinate is not None and first.coordinate == second.coordinate:
            return True
        if not self.stitch_poses or first.coordinate or second.coordinate:
            return False
        stitched = self.window.frame_store.result_path.resolve()
        return all(source.root == stitched or self.pose(source) is not None for source in (first, second))

    def unit_scale(self, source):
        if source.unit is not None:
            return UNIT_SCALES[source.unit]
        units = {other.unit for _, other, _ in self.visible.values()
                 if source.root == other.root and self.related(source, other) and other.unit is not None}
        return UNIT_SCALES[next(iter(units))] if len(units) == 1 else 1.

    def context_for(self, item, geometry):
        source = self.source(item)
        data = self.pick_geometry(geometry)
        transform = data.transform if data is not None else None
        return transform or IDENTITY, self.unit_scale(source) if source is not None else 1., self.pose(source)

    def checked(self, item):
        return item.checkState(0) == Qt.CheckState.Checked

    def set_checked(self, item, visible):
        with QSignalBlocker(self.window.tree):
            item.setCheckState(0, Qt.CheckState.Checked if visible else Qt.CheckState.Unchecked)

    def select(self, item, *, force=False):
        source = self.source(item)
        if source is None:
            return False
        self.selected = item
        self.window.set_view_mode("3d")
        if force:
            self.request(item, True, select=True, remember_frame=False)
        elif source.key in self.visible:
            if not self.suspended and self.window.sample_item is not item:
                self.refresh(preferred=source.key)
        elif self.window.sample_item is self.window.live_stitch_item and self.window.sample_item is not None:
            self.refresh()
        self.update_controls()
        return True

    @staticmethod
    def asset_label(item, source):
        name = item.text(0)
        return f"{name}（{source.key[1][:8]}）" if source.key[0] == "derived" else name

    def log_load_error(self, item, source, reason):
        label = self.asset_label(item, source)
        if source.key[0] == "derived":
            edit = self.window.geometry_edit
            asset = edit.entries[source.key[1]].asset
            relative = asset.path.relative_to(edit.store.package)
            reason = reason.replace(str(asset.path), str(relative))
            if reason == str(relative) and not asset.path.is_file():
                reason = "几何文件不存在"
            label = f"{label} · {relative}"
        self.window.log_message(f"读取失败 · {label} · {reason}。可重新勾选重试。", "error")

    def request(self, item, enabled, *, select=False, remember_frame=True):
        source = self.source(item)
        if source is None or self.closing:
            return
        key = source.key
        if self.suspended:
            active = key in self.visible or key in self.pending
            self.set_checked(item, active)
            if enabled != active:
                self.window.log_message(f"编辑或测量期间未切换显示 · {self.asset_label(item, source)}", "debug")
            return
        if enabled and self.raw_camera_overlay and not self.is_raw_points(source):
            self.set_checked(item, False)
            self.allow(item, source)
            self.update_controls()
            return
        self.set_checked(item, enabled)
        if not enabled:
            if self.pending.pop(key, None) is not None:
                self.window.log_message(f"已取消读取 · {self.asset_label(item, source)}", "debug")
            if self.visible.pop(key, None) is not None:
                self.refresh()
                self.window.log_message(f"已隐藏 · {self.asset_label(item, source)}")
            self.update_controls()
            return
        if key in self.pending:
            return
        if key in self.visible:
            if select:
                self.refresh(preferred=key)
            return
        geometry = self.geometry(item)
        if geometry is not None:
            self.add(item, source, geometry, remember_frame=remember_frame)
            return
        token = object()
        self.pending[key] = token, item, source, remember_frame
        self.start_load()
        self.update_controls()

    def start_load(self):
        if self.closing or self.confirming or self.load_task is not None or not self.pending:
            return
        token, item, source, _ = next(iter(self.pending.values()))
        self.window.log_message(f"正在读取 {self.asset_label(item, source)}，可取消勾选。")
        self.load_task = BackgroundTask(source.load)
        self.load_task.signals.finished.connect(partial(self.loaded, item, source, token),
                                                 Qt.ConnectionType.QueuedConnection)
        QThreadPool.globalInstance().start(self.load_task)

    def loaded(self, item, source, token, geometry, error):
        if self.confirming:
            self.held_result = item, source, token, geometry, error
            return
        self.load_task = None
        request = self.pending.get(source.key)
        try:
            if self.closing or request is None or request[0] is not token:
                return
            self.pending.pop(source.key)
            if not self.window.geometry_edit.is_tree_item(item) or not self.checked(item):
                return
            if error:
                self.set_checked(item, False)
                self.log_load_error(item, source, error)
                self.update_controls()
                return
            self.add(item, source, geometry, remember_frame=request[3])
        finally:
            self.start_load()

    def allow(self, item, source):
        if self.raw_camera_overlay and not self.is_raw_points(source):
            self.window.log_message(f"无法显示 {self.asset_label(item, source)} · 请切回默认坐标校验。", "warning")
            return False
        self.read_stitch_poses()
        unknown = []
        for other_item, other, _ in self.visible.values():
            if other.key == source.key or self.related(source, other):
                continue
            if source.coordinate and other.coordinate:
                self.window.log_message(
                    f"{self.asset_label(item, source)} 与 {self.asset_label(other_item, other)} 的已知坐标系不兼容。",
                    "warning",
                )
                return False
            pair = frozenset((source.key, other.key))
            if pair not in self.confirmed:
                unknown.append((pair, other_item.text(0)))
        if not unknown:
            return True
        dialog = QMessageBox(QMessageBox.Icon.Warning, "确认叠加坐标",
                             f"无法验证 {item.text(0)} 与 {'、'.join(name for _, name in unknown)} 的坐标关系。",
                             parent=self.window)
        use_raw = dialog.addButton("按文件坐标显示", QMessageBox.ButtonRole.AcceptRole)
        cancel = dialog.addButton("取消显示", QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        self.confirming = True
        try:
            dialog.exec()
        finally:
            self.confirming = False
        if dialog.clickedButton() is not use_raw:
            self.window.log_message(f"已取消显示 · {self.asset_label(item, source)} · 叠加坐标未确认", "debug")
            return False
        self.confirmed.update(pair for pair, _ in unknown)
        return True

    def add(self, item, source, geometry, *, remember_frame=False):
        picked = self.pick_geometry(geometry)
        if picked is not None and len(picked) and self.allow(item, source):
            if not self.closing and self.window.geometry_edit.is_tree_item(item) and self.checked(item):
                self.visible[source.key] = item, source, geometry
                self.refresh(preferred=source.key if self.selected is item else None,
                             replace=self.window.sample_item is item)
                unit = "点" if isinstance(picked, PointCloud) else "面"
                self.window.log_message(f"已加入视图 · {self.asset_label(item, source)} · {len(picked):,} {unit}")
                if remember_frame and self.is_raw_points(source):
                    self.window.select_checked_frame(source.root)
        elif not self.closing and self.window.geometry_edit.is_tree_item(item):
            self.set_checked(item, False)
            if picked is None or not len(picked):
                self.log_load_error(item, source, "没有可用于预览的几何")
            self.update_controls()
        self.resume_load()

    def resume_load(self):
        if self.held_result is not None:
            result, self.held_result = self.held_result, None
            self.loaded(*result)
        self.start_load()

    def remove(self, item):
        if item is None:
            return
        keys = [key for key, (node, _, _) in self.visible.items() if node is item]
        source = self.source(item)
        if source is not None:
            self.pending.pop(source.key, None)
        for key in keys:
            del self.visible[key]
            self.window.roi_histories.pop(key, None)
        if keys:
            self.refresh()

    def refresh(self, *, preferred=None, replace=False):
        if self.refreshing:
            return
        self.refreshing = True
        try:
            self.apply_view(preferred=preferred, replace=replace)
        finally:
            self.refreshing = False

    def save_camera(self):
        view = self.window.viewport
        if view.sample_visible:
            context = (view.overlay_scene, 1., None) if view.overlay_layers else self.native_context
            self.saved_camera = context, (view.rotation, view.zoom, view.pan, view.pivot)

    def apply_view(self, *, preferred, replace):
        window = self.window
        if self.closing or window.geometry_edit.preview is not None:
            return
        previous = window.viewport
        current = self.source(window.sample_item)
        current_key = current.key if current is not None else None
        current_data = self.visible.get(current_key)
        context = ((previous.overlay_scene, 1., None) if previous.overlay_layers else
                   self.context_for(window.sample_item, current_data[2]) if current_data is not None else self.native_context)
        had_geometry = previous.sample_visible
        stored_camera = self.saved_camera
        if stored_camera is not None:
            context, camera = stored_camera
            had_geometry = True
            self.saved_camera = None
        else:
            camera = previous.rotation, previous.zoom, previous.pan, previous.pivot
        key = preferred if preferred in self.visible else current_key
        if key not in self.visible:
            key = next(iter(self.visible), None)
        if key is None:
            previous.set_overlay(())
            previous.set_sample_visible(False)
            self.update_controls()
            return

        item, source, geometry = self.visible[key]
        multiple = len(self.visible) > 1 and not self.suspended
        if self.suspended and current_key != key:
            return
        if replace or current_key != key or stored_camera is not None:
            window.present_geometry(item, "point_cloud" if isinstance(self.pick_geometry(geometry), PointCloud) else "model",
                                    geometry, defer_gpu=multiple)
            viewport = window.viewport
            if had_geometry:
                viewport.rotation, viewport.zoom, viewport.pan, viewport.pivot = camera
        else:
            viewport = previous
            viewport.sample_visible = True

        target_context = self.context_for(item, geometry)
        self.native_context = target_context
        if multiple:
            if previous.overlay_layers:
                scene = context[0]
            else:
                transform, unit, basis, shift = camera_coordinates(context if had_geometry else target_context)
                origin = np.asarray(transform.origin) * unit @ basis + shift
                scene = PreviewTransform(tuple(origin), transform.scale / unit)
            sources = [value[1] for _, value in sorted(self.visible.items(), key=lambda entry: repr(entry[0]))]
            layers = []
            for layer_source in sources:
                _, _, layer_data = self.visible[layer_source.key]
                geometry_data = self.pick_geometry(layer_data)
                history = window.roi_histories.get(layer_source.key)
                visibility = None
                if history is not None and history.source is geometry_data:
                    geometry_data, visibility = history.current, history.visibility
                layers.append(Layer(geometry_data, self.unit_scale(layer_source), self.pose(layer_source), visibility))
            tentative = any(not self.related(first, second) for i, first in enumerate(sources)
                            for second in sources[i + 1:])
            notice = "按文件坐标显示" if tentative else ""
            if self.raw_camera_overlay:
                notice = "相机坐标叠加"
            viewport.set_overlay(tuple(layers), scene, points_on_top=window.points_on_top.isChecked(),
                                 notice=notice)
            target_context = scene, 1., None
        else:
            viewport.set_overlay(())
        if had_geometry and context != target_context:
            viewport.pivot, viewport.zoom, viewport.rotation = convert_camera(
                viewport.pivot, viewport.zoom, viewport.rotation, context, target_context)
        elif not had_geometry:
            viewport.reset_view()
        self.update_controls()
        viewport.update_view()

    def set_suspended(self, suspended):
        if self.suspended != suspended:
            self.suspended = suspended
            if self.visible:
                self.refresh()

    def update_controls(self):
        window = self.window
        item = self.selected
        source = self.source(item) if window.geometry_edit.is_tree_item(item) else None
        if source is not None:
            with QSignalBlocker(window.toggle):
                window.toggle.setChecked(self.checked(item))
                window.toggle.setEnabled(True)
                window.toggle.setText("显示当前对象")
                window.toggle.setToolTip(item.text(0))
        elif (window.sample_item is None or self.source(window.sample_item) is not None
              or window.sample_item is not window.live_stitch_item and not window.is_demo):
            with QSignalBlocker(window.toggle):
                window.toggle.setChecked(False)
                window.toggle.setEnabled(False)
        window.points_on_top.setVisible(bool(window.viewport.overlay_layers)
                                       and any(isinstance(layer.geometry, Mesh) for layer in window.viewport.overlay_layers)
                                       and any(isinstance(layer.geometry, PointCloud) for layer in window.viewport.overlay_layers))
        if window.viewport.overlay_layers:
            window.render_backend.setText("CPU 叠加预览")
            window.render_backend.setToolTip("多对象共享深度")
            window.render_backend.show()
        elif window.sample_item is not window.live_stitch_item:
            cloud = isinstance(window.viewport.points, PointCloud) and window.viewport.sample_visible
            if window.render_backend.text() == "CPU 叠加预览":
                window.set_render_backend(window.initial_render_backend() if window.viewport.use_gpu else "CPU 预览", "")
            window.render_backend.setVisible(cloud)

