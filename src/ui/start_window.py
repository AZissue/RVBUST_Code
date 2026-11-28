from functools import partial
from pathlib import Path

from PySide6.QtCore import QSettings, QSize, QThreadPool, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QFrame,
    QHBoxLayout, QLineEdit, QListView, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMessageBox, QPushButton,
    QStyle, QVBoxLayout, QWidget,
)

from src.project.geometry import FORMATS, read_geometry
from src.project.library import Project, ProjectLibrary

from .background_task import BackgroundTask, busy_bar
from .file_picker import pick_file
from .geometry_render import render_geometry
from .icons import icon, set_button_icon
from .main_window import MainWindow, label
from .project_cards import DETAIL_ROLE, PREVIEW_ROLE, ProjectCardDelegate
from .render_settings import RenderSettings, SettingsDialog
from .scan_dialog import ScanDialog
from .viewport import PartViewport


class StartWindow(QMainWindow):
    def __init__(self, library: ProjectLibrary, settings_store=None):
        super().__init__()
        self.library = library
        self.settings_store = settings_store if settings_store is not None else QSettings("RVC", "RVC-3D-Metrix")
        self.workbench = None
        self.loading_task = None
        self.flange_preview = None
        self.setWindowTitle("RVC-3D-Metrix · 工程中心")
        self.setWindowIcon(icon("metrix", 24))
        self.setMinimumSize(860, 490)
        available = self.screen().availableGeometry()
        # Set the geometry used when the maximized window is restored.
        size = QSize(1440, 860).boundedTo(available.size() - QSize(32, 64))
        size = size.expandedTo(self.minimumSize())
        self.setGeometry(QStyle.alignedRect(
            Qt.LayoutDirection.LeftToRight, Qt.AlignmentFlag.AlignCenter, size, available
        ))
        self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)
        resources = Path(__file__).resolve().parents[2] / "resources"
        self.setStyleSheet((resources / "startup.qss").read_text(encoding="utf-8"))
        try:
            self.library.install_demo(resources / "flange-demo.rvcproj")
        except OSError as error:
            self.statusBar().showMessage(f"无法安装演示工程：{error}")

        root = QWidget()
        root.setObjectName("startup")
        self.setCentralWidget(root)
        layout = QHBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        layout.addWidget(self.build_sidebar())
        layout.addWidget(self.build_files_page(), 1)
        status = self.statusBar()
        status.setSizeGripEnabled(False)
        self.loading_caption = label("", "loadingCaption")
        self.loading_bar = busy_bar("工程加载进度")
        status.addPermanentWidget(self.loading_caption)
        status.addPermanentWidget(self.loading_bar)
        self.loading_caption.hide()
        self.loading_bar.hide()
        self.refresh_projects()

    def closeEvent(self, event):
        if self.loading_task is not None:
            event.ignore()
            return
        super().closeEvent(event)

    def load_in_background(self, caption, operation, on_success, error_title, *, report_progress=False):
        if self.loading_task is not None:
            return
        task = BackgroundTask(operation, report_progress=report_progress)
        task.signals.progress.connect(self.set_loading_progress, Qt.ConnectionType.QueuedConnection)
        task.signals.finished.connect(self.finish_loading, Qt.ConnectionType.QueuedConnection)
        self.loading_task = task
        self.loading_success = on_success
        self.loading_error_title = error_title
        self.set_loading_progress(caption, -1)
        self.loading_caption.show()
        self.loading_bar.show()
        self.centralWidget().setEnabled(False)
        QThreadPool.globalInstance().start(task)

    def set_loading_progress(self, caption, percent):
        self.loading_bar.setRange(0, 0 if percent < 0 else 100)
        if percent >= 0:
            self.loading_bar.setValue(percent)
            caption = f"{caption} {percent}%"
        self.loading_caption.setText(caption)
        self.loading_bar.update()

    def finish_loading(self, result, error):
        on_success, error_title = self.loading_success, self.loading_error_title
        self.loading_task = self.loading_success = self.loading_error_title = None
        self.loading_caption.hide()
        self.loading_bar.hide()
        self.centralWidget().setEnabled(True)
        if error is not None:
            QMessageBox.warning(self, error_title, error)
        else:
            on_success(result)

    def build_sidebar(self):
        sidebar = QFrame()
        sidebar.setObjectName("startupSidebar")
        sidebar.setFixedWidth(146)
        column = QVBoxLayout(sidebar)
        column.setContentsMargins(12, 28, 12, 14)
        column.setSpacing(12)

        files = QPushButton("会话文件")
        files.setObjectName("sessionFilesNav")
        set_button_icon(files, "files", 18)
        files.setCheckable(True)
        files.setAutoExclusive(True)
        files.setChecked(True)
        column.addWidget(files)
        for title, name, kind, glyph in (
            ("导入模型", "importModel", "model", "import-model"),
            ("导入点云", "importPointCloud", "point_cloud", "import-cloud"),
        ):
            button = QPushButton(title)
            button.setObjectName(name)
            set_button_icon(button, glyph, 18)
            button.clicked.connect(lambda checked=False, kind=kind: self.browse_geometry(kind))
            column.addWidget(button)
        column.addStretch()

        settings = QPushButton("设置")
        settings.setObjectName("settingsNav")
        set_button_icon(settings, "settings", 18)
        settings.clicked.connect(self.open_settings)
        column.addWidget(settings)
        return sidebar

    def build_files_page(self):
        widget = QWidget()
        page = QVBoxLayout(widget)
        page.setContentsMargins(36, 28, 36, 30)
        page.setSpacing(16)

        actions = QHBoxLayout()
        actions.setSpacing(12)
        for title, name, glyph, action in (
            ("新建扫描", "newProject", "new-file", self.create_project),
            ("导入工程", "openProject", "open-file", self.browse_project),
        ):
            button = QPushButton(title)
            button.setObjectName(name)
            button.setProperty("entry", True)
            set_button_icon(button, glyph, 24)
            button.clicked.connect(action)
            actions.addWidget(button, 1)
        page.addLayout(actions)

        library_panel = QFrame()
        library_panel.setObjectName("libraryPanel")
        content = QVBoxLayout(library_panel)
        content.setContentsMargins(18, 14, 18, 14)
        row = QHBoxLayout()
        self.library_title = label("本地工程", "libraryTitle")
        row.addWidget(self.library_title)
        row.addStretch()
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索工程名称")
        self.search.setAccessibleName("搜索工程名称")
        self.search.addAction(icon("search"), QLineEdit.ActionPosition.LeadingPosition)
        clear = self.search.addAction(icon("clear"), QLineEdit.ActionPosition.TrailingPosition)
        clear.setText("清除搜索")
        clear.setVisible(False)
        clear.triggered.connect(self.search.clear)
        self.search.textChanged.connect(lambda query: clear.setVisible(bool(query)))
        row.addWidget(self.search)
        content.addLayout(row)

        self.project_list = QListWidget()
        self.project_list.setAccessibleName("本地工程")
        self.project_list.setViewMode(QListView.ViewMode.IconMode)
        self.project_list.setMovement(QListView.Movement.Static)
        self.project_list.setResizeMode(QListView.ResizeMode.Adjust)
        self.project_list.setGridSize(QSize(218, 175))
        self.project_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.project_list.setMouseTracking(True)
        delegate = ProjectCardDelegate(self.project_list)
        delegate.menu_requested.connect(self.open_card_menu)
        self.project_list.setItemDelegate(delegate)
        self.project_list.itemActivated.connect(self.open_list_item)
        self.project_list.itemSelectionChanged.connect(self.update_open_selected)
        self.project_list.itemChanged.connect(self.update_open_selected)
        self.search.textChanged.connect(self.filter_projects)
        content.addWidget(self.project_list, 1)
        self.empty = label("", "emptyLibrary")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        content.addWidget(self.empty, 1)
        batch_actions = QHBoxLayout()
        batch_actions.addStretch()
        self.open_selected = QPushButton("批量载入")
        self.open_selected.setObjectName("openSelectedProject")
        set_button_icon(self.open_selected, "enter")
        self.open_selected.clicked.connect(self.open_selected_project)
        batch_actions.addWidget(self.open_selected)
        self.delete_selected = QPushButton("批量删除")
        self.delete_selected.setObjectName("deleteSelectedProjects")
        self.delete_selected.clicked.connect(self.delete_selected_projects)
        batch_actions.addWidget(self.delete_selected)
        content.addLayout(batch_actions)
        page.addWidget(library_panel, 1)
        return widget

    def open_settings(self):
        dialog = SettingsDialog(
            self, self.library.directory, RenderSettings.load(self.settings_store), self.open_project_directory
        )
        dialog.accepted.connect(lambda: self.save_settings(dialog.values()))
        dialog.finished.connect(dialog.deleteLater)
        dialog.open()

    def save_settings(self, settings):
        settings.save(self.settings_store)
        if self.settings_store.status() != QSettings.Status.NoError:
            QMessageBox.warning(self, "无法保存设置", "无法写入本机设置。")

    def open_project_directory(self):
        self.open_directory(self.library.directory)

    def open_directory(self, directory: Path):
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            QMessageBox.warning(self, "无法打开目录", str(error))
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory.resolve()))):
            QMessageBox.warning(self, "无法打开目录", str(directory))

    def refresh_projects(self):
        checked_paths = {item.data(Qt.ItemDataRole.UserRole) for item in self.checked_items()}
        self.project_list.clear()
        projects = self.library.list_projects()
        for project in projects:
            item = QListWidgetItem(project.name)
            item.setSizeHint(self.project_list.gridSize())
            if project.sample == "flange":
                if self.flange_preview is None:
                    viewport = PartViewport()
                    viewport.resize(540, 300)
                    self.flange_preview = viewport.grab()
                item.setIcon(icon("model", 40))
                item.setData(PREVIEW_ROLE, self.flange_preview)
                item.setData(DETAIL_ROLE, "演示工程 · 三维模型")
            elif project.asset is not None:
                is_model = project.asset.kind == "model"
                item.setIcon(icon("model" if is_model else "scan", 40))
                item.setData(DETAIL_ROLE, "导入模型" if is_model else "导入点云")
                preview_path = project.asset.path.with_suffix(".preview.png")
                if preview_path.is_file():
                    preview = QPixmap(str(preview_path))
                    if not preview.isNull():
                        item.setData(PREVIEW_ROLE, preview)
            elif project.scan is not None:
                item.setIcon(icon("scan", 40))
                item.setData(DETAIL_ROLE, project.scan.algorithm_label)
            else:
                item.setIcon(icon("files", 40))
                item.setData(DETAIL_ROLE, "测量工程")
            item.setData(Qt.ItemDataRole.UserRole, project.path)
            item.setCheckState(Qt.CheckState.Checked if project.path in checked_paths else Qt.CheckState.Unchecked)
            item.setToolTip(str(project.path))
            self.project_list.addItem(item)
        self.library_title.setText(f"本地工程（{len(projects)}）")
        self.filter_projects(self.search.text())

    def filter_projects(self, query):
        query = query.strip().casefold()
        matches = 0
        for index in range(self.project_list.count()):
            item = self.project_list.item(index)
            matched = query in item.text().casefold()
            item.setHidden(not matched)
            matches += matched
        self.project_list.setVisible(bool(matches))
        self.empty.setVisible(not matches)
        self.empty.setText(
            "没有匹配的工程" if self.project_list.count() else "新建测量工程后，它会显示在这里。"
        )
        self.update_open_selected()

    def update_open_selected(self):
        checked = self.visible_checked_items()
        self.open_selected.setText("批量载入" if len(checked) != 1 else "载入所选")
        self.open_selected.setEnabled(bool(checked) or self.selected_item() is not None)
        self.delete_selected.setEnabled(bool(checked))

    def checked_items(self):
        for index in range(self.project_list.count()):
            item = self.project_list.item(index)
            if item.checkState() == Qt.CheckState.Checked:
                yield item

    def visible_checked_items(self):
        return [item for item in self.checked_items() if not item.isHidden()]

    def selected_item(self):
        item = self.project_list.currentItem()
        if item is not None and item.isSelected() and not item.isHidden():
            return item
        return None

    def open_selected_project(self):
        if self.loading_task is not None or self.workbench is not None:
            return
        items = self.visible_checked_items()
        if len(items) > 1:
            paths = [item.data(Qt.ItemDataRole.UserRole) for item in items]
            self.load_in_background(
                f"正在载入 {len(paths)} 个工程", partial(load_project_batch, self.library, paths),
                self.show_batch_project, "无法批量载入",
            )
            return
        item = items[0] if items else self.selected_item()
        if item is not None:
            self.open_list_item(item)

    def delete_selected_projects(self):
        if self.loading_task is not None:
            return
        items = self.visible_checked_items()
        if not items:
            return
        self.confirm_project_deletion(
            [item.data(Qt.ItemDataRole.UserRole) for item in items],
            [item.text() for item in items],
        )

    def confirm_project_deletion(self, paths, names):
        if self.loading_task is not None:
            return
        listing = "\n".join(names)
        answer = QMessageBox.question(
            self, "删除工程",
            f"将这 {len(paths)} 个工程及其数据副本移到本地回收目录？\n\n{listing}",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.load_in_background(
                "正在删除所选工程", partial(self.library.trash_projects, paths),
                self.finish_delete, "删除工程失败",
            )

    def finish_delete(self, failures):
        self.refresh_projects()
        if failures:
            QMessageBox.warning(self, "部分工程删除失败", "\n".join(failures))

    def open_card_menu(self, index, position):
        if self.loading_task is not None:
            return
        path = index.data(Qt.ItemDataRole.UserRole)
        name = index.data(Qt.ItemDataRole.DisplayRole)
        if path is None:
            return
        menu = QMenu(self)
        menu.setObjectName("projectCardMenu")
        menu.addAction(icon("enter"), "打开工程", lambda: self.open_path(path))
        menu.addAction(icon("folder-location"), "打开所在文件夹", lambda: self.open_directory(path.parent))
        menu.addAction(icon("report"), "属性", lambda: self.show_project_properties(path))
        menu.addSeparator()
        menu.addAction("删除工程", lambda: self.confirm_project_deletion([path], [name]))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(position)

    def show_project_properties(self, path: Path):
        try:
            project = self.library.load(path)
            size = path.stat().st_size
            if project.asset is not None and project.asset.path.is_file():
                size += project.asset.path.stat().st_size
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "无法读取工程属性", str(error))
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("工程属性")
        dialog.setMinimumWidth(480)
        form = QFormLayout(dialog)
        fields = [
            ("工程名称", project.name),
            ("工程文件", str(project.path)),
            ("文件大小", f"{size:,} 字节"),
        ]
        if project.asset is not None:
            fields.append(("导入文件", project.asset.name))
            fields.append(("工程内数据", str(project.asset.path)))
        for caption, value in fields:
            field = QLineEdit(value)
            field.setReadOnly(True)
            form.addRow(caption, field)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        dialog.exec()
        dialog.deleteLater()

    def browse_geometry(self, kind: str):
        if self.loading_task is not None:
            return
        title = "导入模型" if kind == "model" else "导入点云"
        file_type = "三维模型" if kind == "model" else "点云文件"
        extensions = " ".join(f"*.{extension}" for extension in FORMATS[kind])
        path = pick_file(self, title, f"{file_type} ({extensions})")
        if path is not None:
            self.import_geometry(path, kind)

    def import_geometry(self, source: Path, kind: str):
        title = "导入模型" if kind == "model" else "导入点云"
        self.load_in_background(
            f"正在{title}", partial(import_with_preview, self.library, source, kind),
            self.finish_import, f"{title}失败", report_progress=True,
        )

    def finish_import(self, result):
        project, preview_saved = result
        if not preview_saved:
            self.statusBar().showMessage("已导入工程，无法生成缩略图。", 6000)
        self.search.clear()
        self.refresh_projects()
        for item in self.project_list.findItems(project.name, Qt.MatchFlag.MatchExactly):
            if item.data(Qt.ItemDataRole.UserRole) == project.path:
                self.project_list.setCurrentItem(item)
                self.project_list.scrollToItem(item)
                break

    def create_project(self):
        if self.loading_task is not None:
            return
        dialog = ScanDialog(self)
        try:
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            project = self.library.create(dialog.name.text(), scan=dialog.scan_settings())
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "无法新建扫描", str(error))
            return
        finally:
            dialog.deleteLater()
        self.search.clear()
        self.open_project(project)

    def browse_project(self):
        if self.loading_task is not None:
            return
        path = pick_file(
            self, "导入工程", "RVC 测量工程 (*.rvcproj)",
            directory=self.library.directory, accept_text="导入",
        )
        if path is not None:
            self.load_in_background(
                "正在导入工程", partial(self.library.import_project, path),
                self.finish_project_import, "无法导入工程",
            )

    def finish_project_import(self, result):
        self.search.clear()
        self.show_workbench(*result)

    def open_list_item(self, item):
        self.open_path(item.data(Qt.ItemDataRole.UserRole))

    def open_path(self, path: Path):
        if self.loading_task is not None:
            return
        try:
            project = self.library.load(path)
            self.open_project(project)
        except (OSError, ValueError, RuntimeError) as error:
            QMessageBox.warning(self, "无法打开工程", str(error))
            self.refresh_projects()
            return

    def open_project(self, project: Project | None):
        if self.loading_task is not None or self.workbench is not None:
            return
        if project is not None and project.asset is not None:
            self.load_in_background(
                "正在加载三维数据", partial(read_geometry, project.asset),
                partial(self.show_workbench, project), "无法打开工程",
            )
        else:
            self.show_workbench(project, None)

    def show_batch_project(self, batch, index=0):
        project, geometry = batch[index]
        self.show_workbench(
            project, geometry, batch=batch, index=index,
        )

    def show_workbench(self, project, geometry, *, batch=(), index=0):
        previous = self.workbench
        self.workbench = MainWindow(
            project, geometry=geometry, render_settings=RenderSettings.load(self.settings_store)
        )
        if batch:
            self.workbench.set_batch_projects(
                [entry.name for entry, _ in batch], index, partial(self.show_batch_project, batch),
            )
        self.workbench.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.workbench.closed.connect(self.return_to_projects)
        # Show the independent workbench before closing the last visible window.
        source_window = previous if previous is not None else self
        if source_window.isMaximized():
            self.workbench.showMaximized()
        else:
            self.workbench.show()
        if previous is not None:
            previous.closed.disconnect(self.return_to_projects)
            previous.close()
        else:
            self.close()

    def return_to_projects(self):
        self.workbench = None
        self.refresh_projects()
        self.show()


def load_project_batch(library, paths):
    batch = []
    for path in paths:
        try:
            project = library.load(path)
            geometry = read_geometry(project.asset) if project.asset is not None else None
        except (OSError, ValueError, RuntimeError) as error:
            raise ValueError(f"{path.name}：{error}") from error
        batch.append((project, geometry))
    return batch


def import_with_preview(library, source, kind, *, report):
    project, geometry = library.import_asset(source, kind, report=report)
    report("正在准备缩略图", -1)
    previous = -1

    def report_preview(processed, total):
        nonlocal previous
        percent = processed * 100 // total
        if percent != previous:
            report("正在生成缩略图", percent)
            previous = percent
    preview_path = project.asset.path.with_suffix(".preview.png")
    try:
        faces, points = geometry
        image = render_geometry(faces, points, 540, 300, progress=report_preview, point_limit=300000)
        report("正在保存缩略图", -1)
        preview_saved = image.save(str(preview_path))
    except (MemoryError, RuntimeError):
        preview_saved = False
    return project, preview_saved
