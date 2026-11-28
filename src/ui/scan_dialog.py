from PySide6.QtCore import QDateTime, Qt
from PySide6.QtWidgets import (
    QButtonGroup, QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QSizePolicy, QToolButton,
    QVBoxLayout,
)

from src.project.scan import SCAN_ALGORITHMS, ScanSettings

from .scan_illustrations import ILLUSTRATION_SIZE, scan_illustration


class ScanDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("新建扫描")
        self.setObjectName("newScanDialog")
        self.setMinimumWidth(570)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 20)
        layout.setSpacing(12)

        layout.addWidget(QLabel("拼接算法"))
        self.algorithms = QButtonGroup(self)
        choices = QHBoxLayout()
        for key, title in SCAN_ALGORITHMS.items():
            button = QToolButton()
            button.setText(title)
            button.setObjectName(f"scanAlgorithm{key.title()}")
            button.setProperty("scanOption", key)
            button.setCheckable(True)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setIcon(scan_illustration(key))
            button.setIconSize(ILLUSTRATION_SIZE)
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self.algorithms.addButton(button)
            choices.addWidget(button, 1)
        layout.addLayout(choices)
        self.algorithm_hint = QLabel()
        self.algorithm_hint.setObjectName("scanAlgorithmHint")
        layout.addWidget(self.algorithm_hint)

        self.name = QLineEdit(QDateTime.currentDateTime().toString("yyyyMMddHHmmss"))
        self.name.setObjectName("scanName")
        name_label = QLabel("扫描名称")
        name_label.setBuddy(self.name)
        self.name.setAccessibleName(name_label.text())
        layout.addWidget(name_label)
        layout.addWidget(self.name)

        actions = QHBoxLayout()
        actions.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        self.submit = QPushButton("创建扫描")
        self.submit.setObjectName("createScan")
        self.submit.setDefault(True)
        self.submit.clicked.connect(self.accept)
        actions.addWidget(cancel)
        actions.addWidget(self.submit)
        layout.addLayout(actions)

        self.algorithms.buttonToggled.connect(self.update_selection)
        self.name.textChanged.connect(self.update_selection)
        self.name.setFocus()
        self.name.selectAll()
        self.update_selection()

    def selected_algorithm(self):
        button = self.algorithms.checkedButton()
        return button.property("scanOption") if button is not None else None

    def update_selection(self, *_):
        algorithm = self.selected_algorithm()
        self.algorithm_hint.setText({
            None: "请选择一种拼接算法。",
            "features": "使用工件表面的几何特征对齐各帧。",
            "markers": "使用随工件转动的标记点对齐各帧。",
            "turntable": "需要已标定的转轴和每帧对应的转台角度。",
        }[algorithm])
        self.submit.setEnabled(bool(self.name.text().strip()) and algorithm is not None)

    def accept(self):
        if self.submit.isEnabled():
            super().accept()

    def scan_settings(self):
        return ScanSettings(self.selected_algorithm())
