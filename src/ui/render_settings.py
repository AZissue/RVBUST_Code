from dataclasses import dataclass

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import (
    QAbstractSpinBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QSpinBox, QVBoxLayout,
)

from .icons import icon, set_button_icon


MAX_DRAG_POINTS = 2000000
MAX_SETTLED_POINTS = 20000000
RENDER_MODES = (
    ("自动（优先流畅）", "auto"),
    ("CPU 预览", "cpu"),
    ("GPU 全量（不采样）", "gpu"),
)


@dataclass(frozen=True)
class RenderSettings:
    mode: str = "auto"
    drag_points: int = 65536
    settled_points: int = 1000000

    @property
    def gpu_enabled(self):
        return self.mode in ("auto", "gpu")

    @classmethod
    def load(cls, store: QSettings):
        defaults = cls()
        drag = store.value("render/dragPoints", defaults.drag_points, type=int)
        settled = store.value("render/settledPoints", defaults.settled_points, type=int)
        drag = max(1, min(drag, MAX_DRAG_POINTS))
        settled = max(drag, min(settled, MAX_SETTLED_POINTS))
        mode = store.value("render/mode", "", type=str)
        if mode not in ("auto", "cpu", "gpu"):
            mode = "auto" if store.value("render/gpuEnabled", True, type=bool) else "cpu"
        return cls(mode, drag, settled)

    def save(self, store: QSettings):
        store.setValue("render/mode", self.mode)
        store.setValue("render/dragPoints", self.drag_points)
        store.setValue("render/settledPoints", self.settled_points)
        store.sync()


class SettingsDialog(QDialog):
    def __init__(self, parent, directory, settings, open_directory):
        super().__init__(parent)
        self.setObjectName("generalSettings")
        self.setWindowTitle("通用设置")
        self.setWindowIcon(icon("settings", 24))
        self.setMinimumWidth(560)
        self.resize(650, 355)
        page = QVBoxLayout(self)
        page.setContentsMargins(20, 20, 20, 16)
        page.setSpacing(14)

        project = QFrame()
        project.setObjectName("libraryPanel")
        project_layout = QVBoxLayout(project)
        project_layout.setContentsMargins(14, 12, 14, 12)
        heading = QLabel("本地工程保存位置")
        heading.setObjectName("libraryTitle")
        project_layout.addWidget(heading)
        row = QHBoxLayout()
        location = QLineEdit(str(directory))
        location.setObjectName("projectDirectory")
        location.setAccessibleName("本地工程保存位置")
        location.setReadOnly(True)
        row.addWidget(location, 1)
        browse = QPushButton("打开目录")
        set_button_icon(browse, "folder-location", 18)
        browse.clicked.connect(open_directory)
        row.addWidget(browse)
        project_layout.addLayout(row)
        page.addWidget(project)

        rendering = QFrame()
        rendering.setObjectName("libraryPanel")
        form = QFormLayout(rendering)
        form.setContentsMargins(14, 12, 14, 12)
        form.setVerticalSpacing(10)
        heading = QLabel("点云渲染")
        heading.setObjectName("libraryTitle")
        form.addRow(heading)
        self.mode = QComboBox()
        self.mode.setObjectName("renderMode")
        for title, mode in RENDER_MODES:
            self.mode.addItem(title, mode)
        self.mode.setCurrentIndex(self.mode.findData(settings.mode))
        form.addRow("渲染方式", self.mode)
        hint = QLabel("自动模式实测 GPU 全量绘制速度。GPU 过慢或不可用时，按以下点数进行 CPU 预览。")
        hint.setObjectName("settingsHint")
        hint.setWordWrap(True)
        form.addRow(hint)
        self.drag_points = self.point_count("dragPointCount", MAX_DRAG_POINTS, settings.drag_points)
        self.settled_points = self.point_count("settledPointCount", MAX_SETTLED_POINTS, settings.settled_points)
        self.settled_points.setMinimum(self.drag_points.value())
        self.drag_points.valueChanged.connect(self.settled_points.setMinimum)
        form.addRow("CPU 拖动保留点数", self.drag_points)
        form.addRow("CPU 静止保留点数", self.settled_points)
        page.addWidget(rendering)
        page.addStretch()

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        save = buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText("保存")
        save.setObjectName("saveSettings")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        page.addWidget(buttons)

    @staticmethod
    def point_count(name, maximum, value):
        field = QSpinBox()
        field.setObjectName(name)
        field.setRange(1, maximum)
        field.setSingleStep(10000)
        field.setGroupSeparatorShown(True)
        field.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        field.setAlignment(Qt.AlignmentFlag.AlignRight)
        field.setMinimumWidth(160)
        field.setMaximumWidth(220)
        field.setSuffix(" 点")
        field.setValue(value)
        return field

    def values(self):
        return RenderSettings(self.mode.currentData(), self.drag_points.value(), self.settled_points.value())
