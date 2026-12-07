from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
)


def choose_stitch_frames(parent, paths):
    dialog = QDialog(parent)
    dialog.setObjectName("markerDialog")
    dialog.setWindowTitle("选择拼接帧")
    dialog.resize(380, 310)
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel("选择至少两帧。列表中最靠前的所选帧作为参考。"))
    items = QListWidget()
    items.setAccessibleName("待拼接帧")
    for index, path in enumerate(paths, 1):
        item = QListWidgetItem(f"扫描帧 {index:02d}", items)
        item.setData(Qt.ItemDataRole.UserRole, path)
        item.setCheckState(Qt.CheckState.Checked)
    layout.addWidget(items)
    buttons = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
    )
    start = buttons.button(QDialogButtonBox.StandardButton.Ok)
    start.setText("执行拼接")
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)

    def selected():
        return [
            items.item(index).data(Qt.ItemDataRole.UserRole)
            for index in range(items.count())
            if items.item(index).checkState() == Qt.CheckState.Checked
        ]

    items.itemChanged.connect(lambda: start.setEnabled(len(selected()) >= 2))
    result = selected() if dialog.exec() == QDialog.DialogCode.Accepted else []
    dialog.deleteLater()
    return result
