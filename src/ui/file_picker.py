from pathlib import Path

from PySide6.QtCore import QFileInfo, QStandardPaths, QUrl, Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFileIconProvider, QHeaderView, QListView,
    QSplitter, QToolButton, QTreeView,
)

from .icons import icon, set_button_icon


class FilePickerIcons(QFileIconProvider):
    def icon(self, entry):
        if isinstance(entry, QFileInfo):
            return icon("folder" if entry.isDir() else "file")
        if entry == QFileIconProvider.IconType.Folder:
            return icon("folder")
        if entry == QFileIconProvider.IconType.File:
            return icon("file")
        return super().icon(entry)

    def type(self, entry):
        if entry.isDir():
            return "文件夹"
        extension = entry.suffix().upper()
        return f"{extension} 文件" if extension else "文件"


class FilePicker(QFileDialog):
    def __init__(self, parent, title, filters, *, directory=None, accept_text="导入"):
        super().__init__(parent)
        self.setOption(QFileDialog.Option.DontUseNativeDialog)
        self.setObjectName("filePicker")
        self.setWindowTitle(title)
        self.setWindowIcon(icon("metrix", 24))
        self.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
        self.setFileMode(QFileDialog.FileMode.ExistingFile)
        self.setNameFilter(filters)
        self.setViewMode(QFileDialog.ViewMode.Detail)
        if directory is not None:
            self.setDirectory(str(directory))

        self.setMinimumSize(660, 420)
        available = self.screen().availableGeometry()
        self.resize(min(880, available.width() - 40), min(580, available.height() - 70))
        self.layout().setContentsMargins(16, 16, 16, 16)
        self.layout().setHorizontalSpacing(10)
        self.layout().setVerticalSpacing(12)
        toolbar = self.layout().itemAtPosition(0, 1)
        if toolbar is not None and toolbar.layout() is not None:
            toolbar.layout().setSpacing(5)

        labels = QFileDialog.DialogLabel
        self.setLabelText(labels.LookIn, "当前位置")
        self.setLabelText(labels.FileName, "文件名")
        self.setLabelText(labels.FileType, "文件格式")
        self.setLabelText(labels.Accept, accept_text)
        self.setLabelText(labels.Reject, "取消")

        button_box = self.findChild(QDialogButtonBox)
        if button_box is not None:
            primary = button_box.button(QDialogButtonBox.StandardButton.Open)
            if primary is not None:
                primary.setObjectName("filePickerAccept")

        self.file_icons = FilePickerIcons()
        self.setIconProvider(self.file_icons)
        self.set_quick_locations(directory)
        self.style_navigation()
        sidebar = self.findChild(QListView, "sidebar")
        if sidebar is not None:
            sidebar.setMinimumWidth(132)
            sidebar.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            sidebar.setTextElideMode(Qt.TextElideMode.ElideRight)
        splitter = self.findChild(QSplitter, "splitter")
        if splitter is not None:
            splitter.setSizes([150, self.width() - 150])
        tree = self.findChild(QTreeView, "treeView")
        if tree is not None:
            header = tree.header()
            header.setStretchLastSection(False)
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            for section, width in ((1, 85), (2, 110), (3, 138)):
                header.resizeSection(section, width)

        resources = Path(__file__).resolve().parents[2] / "resources"
        theme = (resources / "file_picker.qss").read_text(encoding="utf-8")
        self.setStyleSheet(theme.replace("FILE_PICKER_ARROW", (resources / "file_picker_arrow.svg").as_posix()))

    def set_quick_locations(self, directory):
        locations = QStandardPaths.StandardLocation
        paths = [
            QStandardPaths.writableLocation(location)
            for location in (locations.HomeLocation, locations.DesktopLocation, locations.DocumentsLocation)
        ]
        if directory is not None:
            paths.append(str(Path(directory).resolve()))
        urls = [QUrl.fromLocalFile(path) for path in dict.fromkeys(paths) if path and Path(path).is_dir()]
        self.setSidebarUrls(urls)

    def style_navigation(self):
        for name, glyph, caption in (
            ("backButton", "back", "返回上一个位置"),
            ("forwardButton", "next", "前往下一个位置"),
            ("toParentButton", "up", "返回上一级"),
            ("newFolderButton", "new-folder", "新建文件夹"),
            ("listModeButton", "list", "列表视图"),
            ("detailModeButton", "details", "详细视图"),
        ):
            button = self.findChild(QToolButton, name)
            if button is not None:
                set_button_icon(button, glyph, 18)
                button.setToolTip(caption)
                button.setAccessibleName(caption)
                button.setCursor(Qt.CursorShape.PointingHandCursor)


def pick_file(parent, title, filters, *, directory=None, accept_text="导入") -> Path | None:
    picker = FilePicker(parent, title, filters, directory=directory, accept_text=accept_text)
    try:
        if picker.exec() == QDialog.DialogCode.Accepted:
            return Path(picker.selectedFiles()[0])
        return None
    finally:
        picker.deleteLater()
