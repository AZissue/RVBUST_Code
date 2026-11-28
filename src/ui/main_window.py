from functools import partial
from pathlib import Path

from PySide6.QtCore import (
    QPointF, QRect, QSignalBlocker, QSize, Qt, QThreadPool, QTime, QTimer, Signal,
)
from PySide6.QtGui import QColor, QFont, QPainter, QPalette, QPen, QPolygonF
from PySide6.QtWidgets import (
    QAbstractButton, QButtonGroup, QDialog, QFrame, QHBoxLayout, QLabel, QMainWindow,
    QMenu, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSplitter, QStackedWidget, QToolButton,
    QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)

from src.acquisition.controller import AcquisitionController
from src.acquisition.plans import AcquisitionPlan
from src.acquisition.quality import evaluate_session
from src.acquisition.sessions import SessionStore
from src.acquisition.turntable import SimulatedTurntable
from src.core.system_resources import SystemResourceSampler
from src.project.geometry import Asset, FORMATS, PointCloud, read_geometry
from src.project.library import Project
from src.reconstruction.live_stitch import capture_and_append
from src.reconstruction.marker_scan import (
    CAPTURE_NAME, FrameStore, load_frame_preview, load_offline_frame, stitch_records,
)

from .acquisition_dialogs import AcquisitionSetupDialog, QualityDialog
from .background_task import BackgroundTask, busy_bar
from .camera_connection import CameraConnection, CameraDialog
from .camera_preview import CameraPreview
from .file_picker import pick_file
from .frame_preview import FrameImageView, frame_assets, image_picture, read_frame_asset
from .icons import icon, set_button_icon
from .marker_dialogs import choose_stitch_frames, marker_picture, show_marker_picture
from .point_cloud_roi import RoiHistory, RoiToolbar
from .render_settings import RenderSettings
from .viewport import PartViewport, VIEW_CONTROLS


STAGES = (
    ("Preparation", "准备"),
    ("Acquisition", "采集"),
    ("Editing", "编辑"),
    ("Inspection", "检测"),
    ("Report", "报告"),
)
FRAME_PATH_ROLE = Qt.ItemDataRole.UserRole + 1
FRAME_ASSET_ROLE = Qt.ItemDataRole.UserRole + 2
STITCHED_CLOUD = "stitched_cloud"
LIVE_STITCH_CLOUD = "live_stitch_cloud"
CLOUD_PREVIEWS = ("point_cloud", STITCHED_CLOUD, LIVE_STITCH_CLOUD)


def label(text, name):
    widget = QLabel(text)
    widget.setObjectName(name)
    return widget


def panel(name, margins=(16, 16, 16, 16)):
    widget = QFrame()
    widget.setObjectName(name)
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(*margins)
    layout.setSpacing(10)
    return widget, layout


class ObjectTree(QTreeWidget):
    def drawBranches(self, painter, rect, index):
        # Qt may paint the row selection into the indentation before drawing the arrow.
        painter.fillRect(rect, self.viewport().palette().brush(QPalette.ColorRole.Base))
        item = self.itemFromIndex(index)
        if item is None or not item.childCount():
            return
        width = min(rect.width(), self.indentation())
        x = rect.left() if self.isRightToLeft() else rect.right() - width + 1
        indicator = QRect(x, rect.top(), width, rect.height())
        center = QPointF(indicator.center())
        if item.isExpanded():
            offsets = ((-3, -1.5), (0, 1.5), (3, -1.5))
        else:
            direction = -1 if self.isRightToLeft() else 1
            offsets = ((-1.5 * direction, -3), (1.5 * direction, 0), (-1.5 * direction, 3))
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor("#e4eaf3"), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPolyline(QPolygonF([center + QPointF(dx, dy) for dx, dy in offsets]))
        painter.restore()


class MainWindow(QMainWindow):
    closed = Signal()
    stage_tool_requested = Signal(str)

    def __init__(self, project: Project | None = None, parent=None, *, geometry=None, render_settings=None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.project = project
        self.camera_connection = CameraConnection(self)
        self.camera_dialog = None
        acquisition = project.acquisition_directory if project is not None else None
        self.frame_store = FrameStore(acquisition) if acquisition is not None else None
        self.align_markers = project is not None and project.scan is not None and project.scan.algorithm == "markers"
        self.session_store = SessionStore(acquisition) if acquisition is not None else None
        self.simulated_turntable = SimulatedTurntable(parent=self)
        self.acquisition_controller = AcquisitionController(
            self.camera_connection, self.frame_store, self.align_markers,
            self.session_store, turntable=self.simulated_turntable, parent=self,
        )
        self._acquisition_plan = AcquisitionPlan.timed()
        self.camera_preview = CameraPreview(self.camera_connection, self.acquisition_controller, self)
        self._resume_preview_view = False
        self._project_switch = None
        self._closing_preview = False
        self._quality_dialog = None
        self.frame_items = {}
        self.marker_record_count = 0
        self.active_frame = None
        self.image_asset = None
        self.live_scene = None
        self.scan_task = None
        self.scan_caption = ""
        self.is_demo = project is None or project.sample == "flange"
        self.asset = project.asset if project is not None else None
        self.has_geometry = self.is_demo or self.asset is not None
        self.preview_geometries = {}
        self.roi_histories = {}
        self.roi_toolbar = None
        self.import_task = None
        self.preview_busy = False
        self.render_settings = render_settings if render_settings is not None else RenderSettings()
        self.project_name = project.name if project is not None else "法兰座检测"
        self.setWindowTitle(f"RVC-3D-Metrix · {self.project_name}")
        self.setWindowIcon(icon("metrix", 24))
        self.resize(1440, 860)
        self.setMinimumSize(980, 630)
        theme = Path(__file__).resolve().parents[2] / "resources" / "workbench.qss"
        self.setStyleSheet(theme.read_text(encoding="utf-8-sig"))

        root = QWidget()
        root.setObjectName("workbench")
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.build_header())

        body = QSplitter(Qt.Orientation.Horizontal)
        body.setObjectName("workspaceSplitter")
        body.setChildrenCollapsible(False)
        body.addWidget(self.build_object_panel(geometry))
        body.addWidget(self.build_viewport(geometry))
        body.setSizes([224, 1213])
        body.setStretchFactor(0, 0)
        body.setStretchFactor(1, 1)
        layout.addWidget(self.build_stage_tools())
        layout.addWidget(body, 1)
        self.message_panel = self.build_message_panel()
        self.message_panel.hide()
        layout.addWidget(self.message_panel)
        layout.addWidget(self.build_footer())
        self.camera_connection.changed.connect(self.update_camera_status)
        self.camera_connection.notification.connect(self.log_message)
        self.camera_connection.shutdown_finished.connect(self.camera_shutdown_finished)
        self.camera_preview.changed.connect(self.update_live_preview_status)
        self.camera_preview.frame_changed.connect(self.show_camera_preview)
        self.camera_preview.notification.connect(self.log_message)
        self.acquisition_controller.frame_finished.connect(self.finish_capture)
        self.acquisition_controller.state_changed.connect(self.acquisition_state_changed)
        self.acquisition_controller.progress_changed.connect(self.acquisition_progress_changed)
        self.stage_tool_requested.connect(self.run_marker_tool)
        self.resource_sampler = SystemResourceSampler()
        self.resource_timer = QTimer(self)
        self.resource_timer.setInterval(2000)
        self.resource_timer.timeout.connect(self.refresh_system_resources)
        self.show_stage(0)
        self.refresh_scan_objects()
        self.update_scan_tools()
        if self.sample_item is not None:
            self.sample_item.setSelected(True)

    def closeEvent(self, event):
        self._closing_preview |= self.camera_preview.requested or self.camera_connection.operation == "preview"
        self.camera_preview.stop()
        if self.acquisition_controller.state in ("running", "paused", "stopping"):
            event.ignore()
            if self._closing_preview:
                self.acquisition_controller.stop()
            else:
                self.log_message("请先停止自动采集，并等待当前帧保存完成。", "warning")
            return
        if self.camera_connection.operation == "preview":
            event.ignore()
            if self.camera_dialog is not None:
                self.camera_dialog.reject()
            self.camera_connection.shutdown()
            return
        if (
            self.import_task is not None
            or self.scan_task is not None
            or self.camera_dialog is not None
            or self.camera_connection.operation is not None
        ):
            event.ignore()
            return
        if self.camera_connection.has_session:
            event.ignore()
            self.camera_connection.shutdown()
            return
        super().closeEvent(event)
        if event.isAccepted():
            self._closing_preview = False
            self.viewport.close_gpu()
            self.closed.emit()

    def camera_shutdown_finished(self):
        if self._project_switch is None:
            self.close()
        else:
            select, self._project_switch = self._project_switch, None
            select()

    def show_camera_dialog(self):
        if self.camera_connection.operation not in (None, "preview") or self.scan_task is not None:
            return
        self.camera_preview.stop()
        if self.camera_dialog is None:
            self.camera_dialog = CameraDialog(self.camera_connection, self)
            self.camera_dialog.finished.connect(self.camera_dialog_closed)
            self.camera_dialog.open()
            self.update_scan_tools()
        else:
            self.camera_dialog.raise_()
            self.camera_dialog.activateWindow()

    def camera_dialog_closed(self):
        self.camera_dialog = None
        self.update_scan_tools()

    def toggle_camera_preview(self):
        if self.camera_preview.requested:
            self.camera_preview.stop()
        else:
            self.set_view_mode("2d")
            self.camera_preview.start()

    def show_camera_preview(self, image, markers):
        if self._resume_preview_view and image is not None:
            self._resume_preview_view = False
            self.set_view_mode("2d")
        self.image_asset = None
        try:
            picture = image_picture(image) if image is not None else None
        except (ValueError, TypeError) as error:
            self.camera_preview.stop()
            self.log_message(str(error), "error")
            return
        self.image_view.set_picture(picture, markers)

    def update_live_preview_status(self):
        status = self.camera_preview.status
        self.live_preview_status.setText(status.split("，", 1)[0])
        self.live_preview_status.setToolTip(status)
        self.update_scan_tools()

    def update_camera_status(self):
        connection = self.camera_connection
        if connection.operation == "connect":
            status = "相机连接中…"
        elif connection.operation in ("disconnect", "shutdown") and connection.connected:
            status = "正在断开相机…"
        elif connection.connected:
            camera, _ = connection.connected
            status = f"相机已连接 · {camera.model}"
        else:
            status = "相机未连接"
        self.camera_status.setText(status)
        self.update_scan_tools()
        self.set_preview_busy(self.preview_busy)

    def showEvent(self, event):
        super().showEvent(event)
        self.resource_sampler.reset()
        self.refresh_system_resources()
        self.resource_timer.start()

    def hideEvent(self, event):
        self.resource_timer.stop()
        super().hideEvent(event)

    def build_header(self):
        header = QFrame()
        header.setObjectName("header")
        header.setFixedHeight(52)
        row = QHBoxLayout(header)
        row.setContentsMargins(14, 0, 16, 0)
        row.setSpacing(8)
        mark = label("", "brandMark")
        mark.setPixmap(icon("metrix", 22).pixmap(QSize(22, 22), self.devicePixelRatioF()))
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark.setFixedSize(30, 30)
        row.addWidget(mark)
        row.addWidget(label("RVC  /  METRIX", "brand"))
        back = QPushButton("工程中心")
        back.setObjectName("backToProjects")
        back.setProperty("headerAction", True)
        set_button_icon(back, "back")
        back.clicked.connect(self.close)
        row.addWidget(back)
        row.addSpacing(12)

        self.stage_group = QButtonGroup(self)
        for index, (key, title) in enumerate(STAGES):
            button = QPushButton(title)
            button.setObjectName(f"stage{key}")
            button.setProperty("stage", True)
            button.setCheckable(True)
            self.stage_group.addButton(button, index)
            row.addWidget(button)
        self.stage_group.idClicked.connect(self.show_stage)
        row.addStretch()
        self.batch_projects = QPushButton()
        self.batch_projects.setObjectName("batchProjects")
        self.batch_projects.hide()
        row.addWidget(self.batch_projects)
        status = "●  离线演示" if self.is_demo else "本地工程"
        row.addWidget(label(status, "demoStatus"))
        return header

    def set_batch_projects(self, names, current, select):
        menu = QMenu(self.batch_projects)
        for index, name in enumerate(names):
            action = menu.addAction(name)
            action.setCheckable(True)
            action.setChecked(index == current)
            action.setEnabled(index != current)
            action.triggered.connect(
                lambda checked=False, index=index: self.switch_batch_project(partial(select, index))
            )
        self.batch_projects.setText(f"切换工程（{current + 1}/{len(names)}）")
        self.batch_projects.setMenu(menu)
        self.batch_projects.show()

    def switch_batch_project(self, select):
        if self.camera_connection.has_session:
            self._project_switch = select
            self.camera_preview.stop()
            self.camera_connection.shutdown()
        else:
            select()

    def run_marker_tool(self, name):
        if name in ("captureFrame", "previewCapture3d"):
            self.camera_preview.run_acquisition(self.acquisition_controller.capture_single)
        elif name == "inspectMarkers":
            records = self.frame_store.records()
            current = self.tree.currentItem()
            selected = current.data(0, FRAME_PATH_ROLE) if current is not None else None
            self.inspect_frame(selected if selected in records else records[-1])
        elif name == "runAlignment":
            paths = choose_stitch_frames(self, self.frame_store.records())
            if paths:
                self.start_scan_task("正在拼接扫描帧", partial(self.stitch_frames, paths), self.show_stitch_result)
        elif name == "importMarkerFrame":
            self.browse_marker_frame()

    def browse_marker_frame(self):
        image = pick_file(self, "导入识别帧 · 原始图像", "图像 (*.png *.bmp *.jpg *.tif *.tiff)")
        if image is None:
            return
        cloud = pick_file(self, "选择逐像素对齐的有序点云（毫米）", "有序点云 (*.ply)", directory=image.parent)
        if cloud is None:
            return
        self.start_scan_task(
            "正在导入识别帧",
            lambda: capture_and_append(self.frame_store, *load_offline_frame(image, cloud)),
            self.finish_capture,
        )

    def start_scan_task(self, caption, operation, on_success):
        if self.scan_task is not None or self._closing_preview:
            return
        self.scan_caption = caption
        self.scan_task = BackgroundTask(operation)
        self.scan_task.signals.finished.connect(
            partial(self.finish_scan_task, on_success), Qt.ConnectionType.QueuedConnection,
        )
        self.update_scan_tools()
        self.set_preview_busy(self.preview_busy)
        QThreadPool.globalInstance().start(self.scan_task)

    def finish_scan_task(self, on_success, result, error):
        caption = self.scan_caption
        self.scan_task = None
        self.scan_caption = ""
        if self._closing_preview:
            self.close()
            return
        self.update_scan_tools()
        self.set_preview_busy(self.preview_busy)
        if error is None:
            on_success(result)
        else:
            self.log_message(f"{caption}失败：{error}", level="error")
            QMessageBox.warning(self, "扫描处理失败", error)

    def finish_capture(self, update, error=None):
        if error is not None:
            if self.camera_preview.requested or self._closing_preview:
                self.log_message(f"3D 采集失败：{error}", "error")
                if not self._closing_preview:
                    self.toggle_messages.setChecked(True)
            else:
                QMessageBox.warning(self, "采集失败", error)
            return
        if self._closing_preview:
            return
        path = update if isinstance(update, Path) else update.record.path
        self.refresh_scan_objects()
        self.update_scan_tools()
        self.active_frame = path
        group = self.frame_items[path]
        group.setExpanded(True)
        if isinstance(update, Path):
            self.log_message(f"已保存{group.text(0)}")
            if self.align_markers:
                self.log_message("本帧缺少可用于标记点拼接的对齐图像或有效点云。", "warning")
            self.tree.setCurrentItem(group.child(0) or group)
            self.tree.scrollToItem(group)
            return
        record = update.record
        message = f"已保存扫描帧 · 有效三维圆点 {record.valid_markers}/{record.total_markers}"
        if record.warning or record.valid_markers < 3:
            self.log_message(f"{message}。{record.warning or '拼接至少需要 3 个有效共有圆点。'}", "warning")
        else:
            self.log_message(message)
        if update.scene is None:
            self.log_message(f"本帧未叠加，已保留原始帧：{update.alignment_error}", "warning")
            if self.live_scene is not None and self.sample_item is self.live_stitch_item:
                self.view_hint.setText(f"{self.live_summary()}　·　本帧未对齐")
            else:
                self.tree.setCurrentItem(group.child(0) or group)
            return
        self.show_live_scene(update.scene)

    def live_summary(self):
        scene = self.live_scene
        if scene.provisional:
            return "首帧预览 · 圆点不足，等待可用于配准的参考帧"
        return f"已叠加 {scene.frame_count} 帧 · {scene.point_count:,} 个点"

    def show_live_scene(self, scene):
        self.set_view_mode("3d")
        self.live_scene = scene
        self.preview_geometries[LIVE_STITCH_CLOUD] = (), scene.preview
        self.preview_geometries.pop(STITCHED_CLOUD, None)
        if self.live_stitch_item is None:
            group = self.tree.topLevelItem(1)
            self.live_stitch_item = self.add_geometry_item(
                group, LIVE_STITCH_CLOUD, "实时拼接预览", "实时预览。完整点云可从拼接结果打开。",
            )
        self.live_stitch_item.setText(0, f"实时预览 · {scene.frame_count} 帧")
        if self.stitched_item is not None:
            self.stitched_item.setText(0, "标记点拼接结果" if scene.frame_count > 1 else "单帧点云")
        if self.sample_item is self.live_stitch_item:
            if scene.reference_replaced:
                self.viewport.reset_view()
            self.viewport.replace_points(scene.preview)
            self.toggle.setChecked(True)
            with QSignalBlocker(self.tree):
                self.tree.setCurrentItem(self.live_stitch_item)
        else:
            self.tree.setCurrentItem(self.live_stitch_item)
        self.view_hint.setText(self.live_summary())
        self.tree.scrollToItem(self.live_stitch_item)
        if scene.rms_mm is not None:
            self.log_message(
                f"本帧已叠加 · {scene.matches} 对共有圆点 · 配准 RMS {scene.rms_mm:.3f} mm · "
                f"累计 {scene.frame_count} 帧"
            )
        elif scene.reference_replaced:
            self.log_message("已使用合格帧建立参考坐标系，之前的未配准帧仍保留。")

    def inspect_frame(self, path):
        paths = self.frame_store.records()
        if path not in paths:
            self.log_message("找不到所选扫描帧。", "warning")
            return

        def prepare():
            image, pixels, valid, warning = load_frame_preview(path)
            return marker_picture(image, pixels, valid), int(valid.sum()), len(valid), warning

        index = paths.index(path) + 1
        self.start_scan_task(
            "正在读取圆点结果", prepare, lambda result: show_marker_picture(self, f"扫描帧 {index:02d}", *result),
        )

    def inspect_tree_frame(self, item, column):
        path = item.data(0, FRAME_PATH_ROLE)
        if (path is not None and item.data(0, FRAME_ASSET_ROLE) is None
                and self.camera_connection.operation is None and path in self.frame_store.records()):
            self.inspect_frame(path)

    def stitch_frames(self, paths):
        result = stitch_records(self.frame_store, paths)
        geometry = read_geometry(Asset("point_cloud", result.path, "标记点拼接结果"))
        return result, geometry

    def show_stitch_result(self, data):
        result, geometry = data
        self.preview_geometries[STITCHED_CLOUD] = geometry
        if self.live_stitch_item is not None:
            live_item = self.live_stitch_item
            if self.sample_item is live_item:
                self.sample_item = None
            self.live_stitch_item = self.live_scene = None
            self.preview_geometries.pop(LIVE_STITCH_CLOUD, None)
            with QSignalBlocker(self.tree):
                live_item.parent().removeChild(live_item)
        self.refresh_scan_objects()
        self.stitched_item.setText(0, "标记点拼接结果")
        if self.tree.currentItem() is self.stitched_item:
            self.activate_preview(self.stitched_item, force=True)
        else:
            self.tree.setCurrentItem(self.stitched_item)
        self.tree.scrollToItem(self.stitched_item)
        self.log_message(
            f"标记点拼接完成 · {len(result.transforms)} 帧 · "
            f"{len(geometry[1]):,} 点 · 局部圆点配准 RMS {result.rms_mm:.3f} mm"
        )

    def refresh_scan_objects(self):
        if self.frame_store is None:
            return
        paths = self.frame_store.all_frames()
        self.marker_record_count = sum(path.name != CAPTURE_NAME for path in paths)
        group = self.tree.topLevelItem(1)
        if paths:
            if self.scan_frame_group is None:
                self.scan_frame_group = QTreeWidgetItem(group)
                self.scan_frame_group.setIcon(0, icon("scan"))
            self.scan_frame_group.setText(0, f"帧数据（{len(paths)}）")
            for index, path in enumerate(paths, 1):
                if path in self.frame_items:
                    continue
                frame_item = QTreeWidgetItem(self.scan_frame_group, [f"帧 {index:02d}"])
                self.frame_items[path] = frame_item
                frame_item.setData(0, FRAME_PATH_ROLE, path)
                frame_item.setToolTip(0, str(path))
                try:
                    assets = frame_assets(path)
                except (OSError, ValueError, EOFError) as error:
                    self.log_message(f"无法读取{frame_item.text(0)}：{error}", "warning")
                    continue
                for kind, title, glyph in assets:
                    leaf = QTreeWidgetItem(frame_item, [title])
                    leaf.setIcon(0, icon(glyph))
                    leaf.setData(0, FRAME_PATH_ROLE, path)
                    leaf.setData(0, FRAME_ASSET_ROLE, kind)
            self.scan_frame_group.setExpanded(True)
            if self.active_frame is None:
                self.active_frame = paths[-1]
        if self.stitched_item is None and self.frame_store.result_path.is_file():
            self.stitched_item = self.add_geometry_item(
                group, STITCHED_CLOUD, "标记点拼接结果", str(self.frame_store.result_path),
            )
        if paths or self.stitched_item is not None:
            group.setExpanded(True)
            if self.empty_scan_item is not None:
                self.empty_scan_item.setHidden(True)

    def update_scan_tools(self):
        has_store = self.frame_store is not None
        acquisition_state = self.acquisition_controller.state
        acquisition_idle = acquisition_state not in ("running", "paused", "stopping")
        idle = (
            self.import_task is None and self.scan_task is None
            and self.camera_connection.operation is None and acquisition_idle and not self._closing_preview
        )
        preview = self.camera_preview
        device_ready = (
            self.import_task is None and self.scan_task is None and acquisition_idle
            and self.camera_connection.operation in (None, "preview")
            and not self.camera_connection.releasing and not preview.transitioning and not self._closing_preview
        )
        preview_ready = device_ready and self.camera_dialog is None and self.camera_connection.connected is not None
        for name in ("backToProjects", "connectCamera"):
            self.findChild(QAbstractButton, name).setEnabled(device_ready and self.camera_dialog is None)
        for name in ("testImportPointCloud", "testImportModel"):
            self.findChild(QAbstractButton, name).setEnabled(idle)
        self.batch_projects.setEnabled(device_ready and self.camera_dialog is None)
        toggle = self.findChild(QToolButton, "previewCapture")
        toggle.setText("停止预览" if preview.requested else "开始预览")
        set_button_icon(toggle, "capture-stop" if preview.requested else "capture-play", 24)
        toggle.setToolTip(toggle.text())
        toggle.setEnabled(
            (preview.requested and not preview.transitioning and not self.camera_connection.releasing)
            or (preview_ready and self.camera_connection.operation is None)
        )
        self.findChild(QToolButton, "previewRecognition").setEnabled(device_ready)
        self.deferred_stage_tools["previewCapture3d"].setEnabled(preview_ready and has_store)
        self.view_tabs.setEnabled(self.scan_task is None)
        self.update_tree_enabled()
        commands = {
            "captureFrame": (self.camera_connection.connected is not None, "请先在「准备」中连接相机"),
            "importMarkerFrame": (self.align_markers, "请从工程中心新建「标记点拼接」扫描"),
            "inspectMarkers": (self.marker_record_count > 0, "请先采集或导入识别帧"),
            "runAlignment": (self.marker_record_count >= 2, "请先采集或导入至少两帧"),
        }
        for name, (ready, hint) in commands.items():
            button = self.deferred_stage_tools[name]
            button.setEnabled(has_store and ready and (preview_ready if name == "captureFrame" else idle))
            if not has_store:
                hint = "请先从工程中心创建工程"
            elif not idle:
                hint = "请等待当前操作完成"
            elif ready:
                hint = ""
            button.setToolTip(hint or button.text())
        self.findChild(QAbstractButton, "connectTurntable").setEnabled(idle)
        self.findChild(QAbstractButton, "scanSetup").setEnabled(idle)
        self.findChild(QAbstractButton, "startAutoCapture").setEnabled(
            has_store and preview_ready
        )
        self.findChild(QAbstractButton, "pauseCapture").setEnabled(
            acquisition_state in ("running", "paused")
        )
        self.findChild(QAbstractButton, "stopCapture").setEnabled(
            acquisition_state in ("running", "paused")
        )
        self.findChild(QAbstractButton, "checkScanQuality").setEnabled(has_store)

    def toggle_turntable(self, checked=False):
        button = self.findChild(QAbstractButton, "connectTurntable")
        if self.simulated_turntable.is_connected:
            self.simulated_turntable.close()
            button.setText("连接转台")
            button.setToolTip("模拟转台未连接 · 未连接真实硬件")
            self.log_message("模拟转台已断开 · 未连接真实硬件")
        else:
            self.simulated_turntable.open()
            button.setText("模拟转台")
            button.setToolTip("模拟转台已连接 · 未连接真实硬件")
            self.log_message("模拟转台已连接 · 未连接真实硬件")

    def show_acquisition_setup(self, start=False):
        if self.acquisition_controller.state in ("running", "paused", "stopping"):
            return
        if start and self.camera_dialog is not None:
            self.log_message("请先关闭相机连接窗口，再开始自动采集。", "warning")
            return
        dialog = AcquisitionSetupDialog(self._acquisition_plan, self, start=start)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._acquisition_plan = dialog.plan()
        if start:
            self.camera_preview.run_acquisition(self.start_auto_capture)

    def start_auto_capture(self):
        plan = self._acquisition_plan
        if not self.acquisition_controller.start(plan):
            return False
        mode = "模拟转台角度" if plan.mode == "turntable" else "定时"
        self.log_message(f"已开始{mode}自动采集 · {plan.frame_count} 帧")
        return True

    def toggle_capture_pause(self, checked=False):
        if self.acquisition_controller.state == "paused":
            self.acquisition_controller.resume()
        else:
            self.acquisition_controller.pause()

    def acquisition_state_changed(self, state):
        pause = self.findChild(QAbstractButton, "pauseCapture")
        pause.setText("继续" if state == "paused" else "暂停" if state == "running" else "暂停／继续")
        if state in ("completed", "stopped", "failed"):
            self.scan_caption = ""
            self._resume_preview_view = self.camera_preview.requested
            if self._closing_preview:
                QTimer.singleShot(0, self.close)
        if state == "paused":
            self.log_message("自动采集已暂停")
        elif state == "stopped":
            self.log_message("自动采集已停止，已保存当前帧")
        elif state == "completed":
            self.log_message("自动采集任务已完成")
        elif state == "failed":
            self.log_message(f"自动采集失败：{self.acquisition_controller.error}", "error")
        self.update_scan_tools()
        self.set_preview_busy(self.preview_busy)

    def acquisition_progress_changed(self, current, total, angle):
        angle_text = "" if angle is None else f" · {angle:g}°"
        state = self.acquisition_controller.state
        captions = {
            "running": "正在自动采集", "stopping": "正在停止自动采集",
            "paused": "自动采集已暂停", "completed": "自动采集完成",
            "stopped": "自动采集已停止", "failed": "自动采集失败",
        }
        self.scan_caption = f"{captions.get(state, '自动采集')} · {current}/{total}{angle_text}"
        self.set_preview_busy(self.preview_busy)

    def show_acquisition_quality(self, checked=False):
        if self._quality_dialog is not None:
            self._quality_dialog.raise_()
            self._quality_dialog.activateWindow()
            return
        session = self.acquisition_controller.session
        if session is None and self.session_store is not None:
            session = self.session_store.latest()
        summary = evaluate_session(session) if session is not None else None
        dialog = QualityDialog(self)
        dialog.set_summary(summary, session.frames if session is not None else ())
        dialog.finished.connect(self.quality_dialog_closed)
        self._quality_dialog = dialog
        dialog.open()

    def quality_dialog_closed(self):
        self._quality_dialog = None

    def build_stage_tools(self):
        ribbon = QFrame()
        ribbon.setObjectName("stageTools")
        ribbon.setFixedHeight(100)
        row = QHBoxLayout(ribbon)
        row.setContentsMargins(8, 4, 8, 4)
        row.setSpacing(0)
        self.stage_tools = QStackedWidget()
        self.deferred_stage_tools: dict[str, QToolButton] = {}
        self.stage_scroll = QScrollArea()
        self.stage_scroll.setObjectName("stageToolScroll")
        self.stage_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.stage_scroll.setWidgetResizable(True)
        self.stage_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.stage_scroll.setWidget(self.stage_tools)
        row.addWidget(self.stage_scroll, 1)

        locate_reference = partial(self.locate_group, 0)
        locate_scans = partial(self.locate_group, 1)
        pages = {
            "Preparation": (
                ("设备连接", (
                    ("连接相机", "connectCamera", "camera", self.show_camera_dialog),
                    ("连接转台", "connectTurntable", "reset", self.toggle_turntable),
                )),
                ("工位标定", (
                    ("转台标定", "calibrateTurntable", "inspect", None),
                    ("验证标定", "verifyCalibration", "check", None),
                )),
                ("预览试拍", (
                    ("开始预览", "previewCapture", "capture-play", self.toggle_camera_preview),
                    ("自动识别", "previewRecognition", "inspect", self.camera_preview.set_recognition),
                    ("3D 单拍", "previewCapture3d", "scan", None),
                )),
                ("扫描方案", (
                    ("方案设置", "scanSetup", "settings", lambda checked=False: self.show_acquisition_setup(False)),
                    ("定位参考模型", "locateReference", "model", locate_reference),
                )),
                ("测试", (
                    ("导入点云", "testImportPointCloud", "import-cloud", partial(self.browse_test_geometry, "point_cloud")),
                    ("导入模型", "testImportModel", "import-model", partial(self.browse_test_geometry, "model")),
                    ("导入识别帧", "importMarkerFrame", "import-cloud", None),
                )),
            ),
            "Acquisition": (
                ("扫描控制", (
                    ("采集一帧", "captureFrame", "scan", None),
                    ("自动采集", "startAutoCapture", "capture-play", lambda checked=False: self.show_acquisition_setup(True)),
                    ("暂停／继续", "pauseCapture", "capture-pause", self.toggle_capture_pause),
                    ("停止", "stopCapture", "capture-stop", lambda checked=False: self.acquisition_controller.stop()),
                )),
                ("帧管理", (
                    ("定位扫描数据", "locateScanData", "scan", locate_scans),
                    ("按角度补采", "recaptureFrame", "reset", None),
                    ("查看圆点", "inspectMarkers", "inspect", None),
                )),
                ("拼接与质量", (
                    ("重新拼接", "runAlignment", "inspect", None),
                    ("质量检查", "checkScanQuality", "check", self.show_acquisition_quality),
                )),
            ),
            "Editing": (
                ("点云处理", (
                    ("裁剪", "cropPointCloud", "scan", None),
                    ("去噪", "filterPointCloud", "filter", None),
                    ("降采样", "downsamplePointCloud", "downsample", None),
                )),
                ("网格封装", (("生成网格", "buildMesh", "mesh", None),)),
                ("网格编辑", (
                    ("删除浮片", "removeMeshFragments", "clear", None),
                    ("局部补洞", "fillMeshHoles", "patch", None),
                    ("平滑", "smoothMesh", "smooth", None),
                    ("减面", "simplifyMesh", "downsample", None),
                )),
                ("编辑结果", (
                    ("撤销", "undoGeometryEdit", "back", None),
                    ("导出", "exportGeometry", "export", None),
                )),
            ),
            "Inspection": (
                ("检测输入", (
                    ("参考模型", "locateInspectionReference", "model", locate_reference),
                    ("扫描数据", "locateInspectionScans", "scan", locate_scans),
                    ("选用数据", "selectInspectionInput", "list", None),
                )),
                ("对齐", (
                    ("CAD 对齐", "alignCad", "model", None),
                    ("基准对齐", "alignDatums", "inspect", None),
                )),
                ("测量与判定", (
                    ("尺寸测量", "measureDimensions", "measure", None),
                    ("偏差分析", "analyzeDeviation", "inspect", None),
                    ("公差判定", "evaluateTolerance", "check", None),
                )),
            ),
            "Report": (
                ("测量结果", (("定位测量结果", "locateResults", "report", partial(self.locate_group, 2)),)),
                ("报告输出", (
                    ("报告预览", "previewReport", "report", None),
                    ("导出报告", "generateReport", "export", None),
                )),
            ),
        }
        for stage_key, _ in STAGES:
            page = QWidget()
            tools = QHBoxLayout(page)
            tools.setContentsMargins(0, 0, 0, 0)
            tools.setSpacing(0)
            for title, actions in pages[stage_key]:
                group, buttons = self.tool_group(title)
                for text, name, glyph, action in actions:
                    button = self.tool_button(text, name, glyph)
                    if name == "previewRecognition":
                        button.setCheckable(True)
                        button.setChecked(self.camera_preview.recognition)
                    if action is None:
                        self.deferred_stage_tools[name] = button
                        button.clicked.connect(lambda checked=False, name=name: self.stage_tool_requested.emit(name))
                        self.set_stage_tool_available(name, False)
                    else:
                        button.clicked.connect(action)
                    buttons.addWidget(button)
                if title == "拼接与质量" and self.project is not None and self.project.scan is not None:
                    buttons.addWidget(label(self.project.scan.algorithm_label, "toolAlgorithm"))
                tools.addWidget(group)
            tools.addStretch()
            self.stage_tools.addWidget(page)

        view, buttons = self.tool_group("视图")
        is_cloud = self.asset is not None and self.asset.kind == "point_cloud"
        self.toggle = self.tool_button("显示点云" if is_cloud else "显示模型", "toggleSample", "model")
        self.toggle.setCheckable(True)
        self.toggle.setChecked(self.has_geometry)
        self.toggle.setEnabled(self.has_geometry)
        self.toggle.toggled.connect(self.set_sample_visible)
        buttons.addWidget(self.toggle)
        reset = self.tool_button("复位视图", "resetView", "reset")
        reset.clicked.connect(lambda: self.viewport.reset_view())
        buttons.addWidget(reset)
        row.addWidget(view)
        return ribbon

    def browse_test_geometry(self, kind):
        if self.import_task is not None:
            return
        title, file_type = ("导入模型", "三维模型") if kind == "model" else ("导入点云", "点云文件")
        extensions = " ".join(f"*.{extension}" for extension in FORMATS[kind])
        source = pick_file(self, f"离线测试 · {title}", f"{file_type} ({extensions})")
        if source is None:
            return
        if source.suffix.lower().removeprefix(".") not in FORMATS[kind]:
            QMessageBox.warning(self, f"{title}失败", "不支持此文件格式。")
            return

        asset = Asset(kind, source, source.name)
        self.import_task = BackgroundTask(lambda: (asset, read_geometry(asset)))
        self.import_task.signals.finished.connect(self.finish_test_import, Qt.ConnectionType.QueuedConnection)
        self.update_scan_tools()
        self.set_preview_busy(self.preview_busy)
        QThreadPool.globalInstance().start(self.import_task)

    def finish_test_import(self, result, error):
        self.import_task = None
        if self._closing_preview:
            self.close()
            return
        self.update_scan_tools()
        self.set_preview_busy(self.preview_busy)
        if error is not None:
            self.log_message(f"离线导入失败：{error}", level="error")
            QMessageBox.warning(self, "离线导入失败", error)
            return

        asset, geometry = result
        group = self.tree.topLevelItem(1 if asset.kind == "point_cloud" else 0)
        with QSignalBlocker(self.tree):
            for index in range(group.childCount()):
                child = group.child(index)
                if (not child.flags() & Qt.ItemFlag.ItemIsSelectable
                        or child.data(0, Qt.ItemDataRole.UserRole) == asset.kind):
                    previous = group.takeChild(index)
                    if self.empty_scan_item is previous:
                        self.empty_scan_item = None
                    if self.sample_item is previous:
                        self.sample_item = None
                    break
            self.preview_geometries[asset.kind] = geometry
            item = self.add_geometry_item(group, asset.kind, asset.name, str(asset.path))
        group.setExpanded(True)
        self.tree.setCurrentItem(item)
        self.tree.scrollToItem(item)
        self.log_message(f"已离线导入：{asset.name}")

    def set_stage_tool_available(self, name: str, available: bool) -> None:
        button = self.deferred_stage_tools[name]
        button.setEnabled(available)
        button.setToolTip(button.text() if available else f"{button.text()}（尚未接入）")

    @staticmethod
    def tool_group(title):
        group, layout = panel("stageToolGroup", (6, 0, 6, 0))
        layout.setSpacing(2)
        buttons = QHBoxLayout()
        buttons.setSpacing(2)
        layout.addLayout(buttons)
        caption = label(title, "toolGroupTitle")
        caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(caption)
        return group, buttons

    @staticmethod
    def tool_button(text, name, glyph):
        button = QToolButton()
        button.setText(text)
        button.setObjectName(name)
        button.setProperty("stageTool", True)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        button.setMinimumSize(72, 62)
        button.setToolTip(text)
        set_button_icon(button, glyph, 24)
        return button

    def locate_group(self, index):
        item = self.tree.topLevelItem(index)
        item.setExpanded(True)
        self.tree.setCurrentItem(item)
        self.tree.scrollToItem(item)

    def build_object_panel(self, geometry):
        widget, layout = panel("objects")
        widget.setMinimumWidth(190)
        widget.setMaximumWidth(340)
        layout.addWidget(label("项目对象", "sectionTitle"))
        title = label(self.project_name, "projectTitle")
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setWordWrap(True)
        if self.project is not None:
            title.setToolTip(str(self.project.path))
        layout.addWidget(title)

        self.tree = ObjectTree()
        self.tree.setObjectName("objectTree")
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(21)
        self.tree.setIconSize(QSize(16, 16))
        self.tree.setUniformRowHeights(True)
        self.tree.setAccessibleName("项目对象")
        reference = self.add_object_group("参考模型", "model")
        self.sample_item = None
        if self.asset is not None and self.asset.kind == "model":
            self.preview_geometries["model"] = geometry
            self.sample_item = self.add_geometry_item(reference, "model", self.asset.name, str(self.asset.path))
        elif self.is_demo:
            self.preview_geometries["model"] = None
            self.sample_item = self.add_geometry_item(reference, "model", "法兰座", "程序生成的演示工件")
        else:
            self.add_empty_object(reference, "尚未添加")
        scans = self.add_object_group("扫描数据", "scan")
        self.scan_frame_group = self.stitched_item = self.live_stitch_item = self.empty_scan_item = None
        if self.asset is not None and self.asset.kind == "point_cloud":
            self.preview_geometries["point_cloud"] = geometry
            self.sample_item = self.add_geometry_item(scans, "point_cloud", self.asset.name, str(self.asset.path))
        else:
            self.empty_scan_item = self.add_empty_object(scans, "尚未采集")
        if self.sample_item is not None:
            self.sample_item.setCheckState(0, Qt.CheckState.Checked)
        self.add_empty_object(self.add_object_group("测量结果", "report"), "暂无结果")
        self.tree.expandAll()
        layout.addWidget(self.tree, 1)
        self.tree.itemChanged.connect(self.on_item_changed)
        self.tree.currentItemChanged.connect(self.activate_preview)
        self.tree.itemDoubleClicked.connect(self.inspect_tree_frame)
        return widget

    @staticmethod
    def add_geometry_item(parent, kind, name, tooltip):
        item = QTreeWidgetItem(parent, [name])
        item.setData(0, Qt.ItemDataRole.UserRole, kind)
        item.setToolTip(0, tooltip)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(0, Qt.CheckState.Unchecked)
        return item

    def add_object_group(self, name, glyph):
        group = QTreeWidgetItem(self.tree, [name])
        group.setIcon(0, icon(glyph))
        font = self.tree.font()
        font.setWeight(QFont.Weight.DemiBold)
        group.setFont(0, font)
        return group

    @staticmethod
    def add_empty_object(parent, text):
        item = QTreeWidgetItem(parent, [text])
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        item.setForeground(0, QColor("#a5a5ac"))
        item.setIcon(0, icon("empty"))
        return item

    def create_viewport(self, geometry, kind=None):
        faces, points = geometry or (None, ())
        history = None
        enable_roi = kind != LIVE_STITCH_CLOUD
        if enable_roi and kind is not None and isinstance(points, PointCloud):
            history = self.roi_histories.get(kind)
            if history is None or history.source is not points:
                history = self.roi_histories[kind] = RoiHistory(points)
        viewport = PartViewport(
            faces, points, render_settings=self.render_settings, roi_history=history, enable_roi=enable_roi,
        )
        if not self.is_demo:
            viewport.setAccessibleName("工程三维视图")
        viewport.frame_busy.connect(self.set_preview_busy)
        viewport.frame_failed.connect(self.show_preview_error)
        viewport.backend_changed.connect(self.set_render_backend)
        return viewport

    def build_viewport(self, geometry):
        widget, layout = panel("view", (0, 0, 0, 0))
        layout.setSpacing(0)
        self.view_tabs = QWidget()
        self.view_tabs.setObjectName("viewportTabs")
        tabs = QHBoxLayout(self.view_tabs)
        tabs.setContentsMargins(10, 5, 10, 5)
        tabs.setSpacing(4)
        group = QButtonGroup(self.view_tabs)
        self.view_buttons = {}
        for mode, title in (("3d", "3D 模型"), ("2d", "2D 图像")):
            button = QPushButton(title)
            button.setCheckable(True)
            button.setProperty("viewTab", True)
            button.clicked.connect(partial(self.switch_view, mode))
            group.addButton(button)
            tabs.addWidget(button)
            self.view_buttons[mode] = button
        tabs.addStretch(1)
        layout.addWidget(self.view_tabs)

        self.view_stack = QStackedWidget()
        self.geometry_view, self.view_layout = panel("geometryView", (0, 0, 0, 0))
        self.view_layout.setSpacing(0)
        self.image_view = FrameImageView()
        self.view_stack.addWidget(self.geometry_view)
        self.view_stack.addWidget(self.image_view)
        layout.addWidget(self.view_stack, 1)
        self.set_view_mode("3d")

        kind = self.asset.kind if self.asset is not None else None
        self.viewport = self.create_viewport(geometry, kind)
        if not self.has_geometry:
            self.viewport.setToolTip("")
            self.viewport.set_sample_visible(False)
        self.view_layout.addWidget(self.viewport, 1)

        hint_text = VIEW_CONTROLS if self.has_geometry else "尚无模型或扫描数据"
        self.view_hint = label(hint_text, "viewHint")
        self.view_hint.setContentsMargins(16, 0, 16, 0)
        self.view_hint.setFixedHeight(34)
        self.view_layout.addWidget(self.view_hint)
        self.update_roi_toolbar()
        return widget

    def set_view_mode(self, mode):
        self.view_buttons[mode].setChecked(True)
        self.view_stack.setCurrentWidget(self.geometry_view if mode == "3d" else self.image_view)

    def switch_view(self, mode, checked=True):
        self.set_view_mode(mode)
        if mode == "2d" and self.camera_preview.requested:
            return
        if mode == "3d" and self.sample_item is not None:
            with QSignalBlocker(self.tree):
                self.tree.setCurrentItem(self.sample_item)
            return
        frame = self.frame_items.get(self.active_frame)
        if frame is None:
            return
        choices = ("image", "depth") if mode == "2d" else ("points", "mesh")
        current = self.tree.currentItem()
        if (current is not None and current.parent() is frame
                and current.data(0, FRAME_ASSET_ROLE) in choices):
            return
        leaves = {frame.child(i).data(0, FRAME_ASSET_ROLE): frame.child(i)
                  for i in range(frame.childCount())}
        if mode == "2d" and self.image_asset is not None and self.image_asset[0] == self.active_frame:
            choices = (self.image_asset[1],)
        for kind in choices:
            if kind in leaves:
                self.tree.setCurrentItem(leaves[kind])
                return
        if mode == "2d":
            self.image_view.set_picture()

    def update_roi_toolbar(self):
        if self.roi_toolbar is not None:
            self.view_layout.removeWidget(self.roi_toolbar)
            self.roi_toolbar.hide()
            self.roi_toolbar.deleteLater()
            self.roi_toolbar = None
        if self.viewport.roi is not None:
            self.roi_toolbar = RoiToolbar(self.viewport.roi)
            self.view_layout.insertWidget(1, self.roi_toolbar, alignment=Qt.AlignmentFlag.AlignHCenter)
            self.viewport.roi.changed.connect(self.update_roi_hint)
            self.viewport.roi.notification.connect(self.log_message)
        self.update_roi_hint()

    def update_roi_hint(self):
        roi = self.viewport.roi
        self.update_tree_enabled()
        if roi is None:
            return
        hints = {
            "navigate": VIEW_CONTROLS,
            "rectangle": "按住左键拖出矩形 · 松开完成",
            "polygon": "点击添加多边形顶点 · 双击或按回车完成",
            "lasso": "按住左键绘制套索 · 松开完成",
        }
        self.view_hint.setText(f"{hints[roi.mode]} · 穿透选点 · Esc 清除选区")

    def update_tree_enabled(self):
        roi = self.viewport.roi
        self.tree.setEnabled(self.scan_task is None and (roi is None or roi.task is None))

    def build_message_panel(self):
        widget, layout = panel("messagePanel", (0, 0, 0, 0))
        layout.setSpacing(0)
        header = QFrame()
        header.setObjectName("messageHeader")
        header.setFixedHeight(34)
        row = QHBoxLayout(header)
        row.setContentsMargins(16, 0, 12, 0)
        row.setSpacing(8)
        row.addWidget(label("信息输出", "messageTitle"))
        row.addStretch()
        clear = QPushButton("清空")
        clear.setObjectName("clearMessages")
        clear.setProperty("messageTool", True)
        clear.setToolTip("清空信息输出")
        set_button_icon(clear, "clear", 14)
        clear.clicked.connect(self.clear_messages)
        row.addWidget(clear)
        layout.addWidget(header)

        self.message_output = QPlainTextEdit()
        self.message_output.setObjectName("messageOutput")
        self.message_output.setAccessibleName("信息输出日志")
        self.message_output.setReadOnly(True)
        self.message_output.setPlaceholderText("暂无信息")
        self.message_output.setFixedHeight(104)
        layout.addWidget(self.message_output)
        return widget

    def log_message(self, message, level="info"):
        level_label = {"info": "信息", "warning": "警告", "error": "错误"}.get(level, "信息")
        timestamp = QTime.currentTime().toString("HH:mm:ss")
        self.message_output.appendPlainText(f"{timestamp} [{level_label}] {message}")
        self.message_output.ensureCursorVisible()
        scroll_bar = self.message_output.verticalScrollBar()
        scroll_bar.setValue(scroll_bar.maximum())

    def clear_messages(self):
        self.message_output.clear()

    def set_message_output_visible(self, visible):
        self.message_panel.setVisible(visible)
        self.toggle_messages.setToolTip("收起信息输出" if visible else "显示信息输出")

    def build_footer(self):
        footer = QFrame()
        footer.setObjectName("footer")
        footer.setFixedHeight(31)
        row = QHBoxLayout(footer)
        row.setContentsMargins(16, 0, 16, 0)
        row.setSpacing(12)
        self.toggle_messages = QPushButton("信息输出")
        self.toggle_messages.setObjectName("toggleMessages")
        self.toggle_messages.setProperty("messageTool", True)
        self.toggle_messages.setCheckable(True)
        self.toggle_messages.setToolTip("显示信息输出")
        set_button_icon(self.toggle_messages, "list", 14)
        self.toggle_messages.toggled.connect(self.set_message_output_visible)
        row.addWidget(self.toggle_messages)
        self.camera_status = label("相机未连接", "footerText")
        self.camera_status.setTextFormat(Qt.TextFormat.PlainText)
        row.addWidget(self.camera_status)
        self.live_preview_status = label("", "footerText")
        self.live_preview_status.setTextFormat(Qt.TextFormat.PlainText)
        row.addWidget(self.live_preview_status)
        row.addStretch()
        self.loading_caption = label("正在生成三维预览", "footerText")
        self.loading_bar = busy_bar("三维预览加载进度")
        row.addWidget(self.loading_caption)
        row.addWidget(self.loading_bar)
        self.render_backend = label(self.initial_render_backend(), "footerText")
        self.render_backend.setVisible(self.asset is not None and self.asset.kind == "point_cloud")
        row.addWidget(self.render_backend)
        self.cpu_usage = label("CPU —", "systemCpuUsage")
        self.cpu_usage.setToolTip("系统 CPU 使用率")
        self.memory_usage = label("内存 —", "systemMemoryUsage")
        self.memory_usage.setToolTip("系统物理内存使用率")
        for reading in (self.cpu_usage, self.memory_usage):
            reading.setProperty("systemReading", True)
            row.addWidget(reading)
        row.addWidget(label("长度单位   mm", "footerText"))
        self.set_preview_busy(False)
        return footer

    def refresh_system_resources(self):
        cpu, memory = self.resource_sampler.sample()
        self.cpu_usage.setText(f"CPU {cpu}%" if cpu is not None else "CPU —")
        self.memory_usage.setText(f"内存 {memory}%" if memory is not None else "内存 —")

    def set_render_backend(self, name, details):
        self.render_backend.setText(name)
        self.render_backend.setToolTip(details)

    def initial_render_backend(self):
        return {"auto": "正在评估 GPU", "gpu": "GPU 载入中", "cpu": "CPU 预览"}[self.render_settings.mode]

    def set_preview_busy(self, busy):
        self.preview_busy = busy
        caption = self.scan_caption
        if self.camera_connection.operation == "capture":
            caption = "正在采集并保存帧数据"
        if self.import_task is not None:
            caption = "正在读取离线测试数据"
        self.loading_caption.setText(caption or "正在生成三维预览")
        self.loading_caption.setToolTip("")
        self.loading_caption.setVisible(busy or bool(caption))
        self.loading_bar.setVisible(busy or bool(caption))

    def show_preview_error(self, error):
        if self.import_task is None:
            self.loading_caption.setText("三维预览生成失败")
            self.loading_caption.setToolTip(error)
            self.loading_caption.show()
        self.log_message(f"三维预览生成失败：{error}", level="error")

    def show_stage(self, index):
        self.stage_index = index
        self.stage_group.button(index).setChecked(True)
        self.stage_tools.setCurrentIndex(index)
        self.stage_tools.setMinimumWidth(self.stage_tools.currentWidget().minimumSizeHint().width())
        self.stage_scroll.horizontalScrollBar().setValue(0)
        self.log_message(f"当前阶段：{STAGES[index][1]}")

    def on_item_changed(self, item, column):
        if column != 0:
            return
        checked = item.checkState(0) == Qt.CheckState.Checked
        if item is self.sample_item:
            self.toggle.setChecked(checked)
        elif checked:
            self.tree.setCurrentItem(item)

    def activate_preview(self, item, *, force=False):
        if item is None:
            return
        path = item.data(0, FRAME_PATH_ROLE)
        if path is not None:
            self.active_frame = path
            frame_kind = item.data(0, FRAME_ASSET_ROLE)
            if frame_kind is None:
                return
            self.preview_frame_asset(item, path, frame_kind)
            return
        kind = item.data(0, Qt.ItemDataRole.UserRole)
        if kind is None:
            return
        self.set_view_mode("3d")
        if item is self.sample_item and not force:
            return
        if kind == STITCHED_CLOUD and kind not in self.preview_geometries:
            if self.camera_connection.operation is not None:
                return
            asset = Asset("point_cloud", self.frame_store.result_path, item.text(0))
            self.start_scan_task(
                "正在读取拼接结果", partial(read_geometry, asset), self.finish_stitched_preview,
            )
            return
        self.show_geometry_preview(item, kind, self.preview_geometries[kind])

    def preview_frame_asset(self, item, path, kind):
        if kind in ("image", "depth"):
            self.set_view_mode("2d")
            if self.camera_preview.requested:
                return
            if self.image_asset == (path, kind) and not self.image_view.picture.isNull():
                return
            self.image_view.set_picture()
        else:
            self.set_view_mode("3d")
            if item is self.sample_item:
                return
        self.start_scan_task(
            f"正在读取{item.text(0)}",
            partial(read_frame_asset, path, kind),
            partial(self.show_frame_asset, item, path, kind),
        )

    def show_frame_asset(self, item, path, kind, data):
        if self.tree.currentItem() is not item:
            return
        if kind in ("image", "depth"):
            if self.camera_preview.requested:
                return
            self.image_asset = path, kind
            self.image_view.set_picture(data)
        else:
            self.show_geometry_preview(item, "point_cloud" if kind == "points" else "model", data, frame=True)

    def show_geometry_preview(self, item, kind, geometry, *, frame=False):
        with QSignalBlocker(self.tree):
            if self.sample_item is not None and self.sample_item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                self.sample_item.setCheckState(0, Qt.CheckState.Unchecked)
            self.sample_item = item
            if item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                item.setCheckState(0, Qt.CheckState.Checked)

        previous_viewport = self.viewport
        previous_viewport.frame_busy.disconnect(self.set_preview_busy)
        previous_viewport.frame_failed.disconnect(self.show_preview_error)
        previous_viewport.backend_changed.disconnect(self.set_render_backend)
        if previous_viewport.roi is not None:
            previous_viewport.roi.changed.disconnect(self.update_roi_hint)
            previous_viewport.roi.notification.disconnect(self.log_message)
        previous_viewport.close()
        self.viewport = self.create_viewport(geometry, None if frame else kind)
        self.view_layout.replaceWidget(previous_viewport, self.viewport)
        self.view_hint.setText(self.live_summary() if kind == LIVE_STITCH_CLOUD else VIEW_CONTROLS)
        self.update_roi_toolbar()
        previous_viewport.deleteLater()
        self.set_preview_busy(False)
        is_cloud = kind in CLOUD_PREVIEWS
        caption = "显示点云" if is_cloud else "显示模型"
        self.toggle.setText(caption)
        self.toggle.setToolTip(caption)
        self.toggle.setEnabled(True)
        self.toggle.setChecked(True)
        self.set_render_backend(self.initial_render_backend(), "")
        self.render_backend.setVisible(is_cloud)
        self.viewport.show()

    def finish_stitched_preview(self, geometry):
        self.preview_geometries[STITCHED_CLOUD] = geometry
        if self.tree.currentItem() is self.stitched_item:
            self.activate_preview(self.stitched_item)

    def set_sample_visible(self, visible):
        changed = self.viewport.sample_visible != visible
        self.viewport.set_sample_visible(visible)
        if self.sample_item is not None and self.sample_item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            self.sample_item.setCheckState(
                0, Qt.CheckState.Checked if visible else Qt.CheckState.Unchecked
            )
        if changed:
            kind = self.sample_item.data(0, Qt.ItemDataRole.UserRole) if self.sample_item is not None else None
            frame_kind = self.sample_item.data(0, FRAME_ASSET_ROLE) if self.sample_item is not None else None
            name = "点云" if kind in CLOUD_PREVIEWS or frame_kind == "points" else "模型"
            self.log_message(f"{name}已{'显示' if visible else '隐藏'}")

