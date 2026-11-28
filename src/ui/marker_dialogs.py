from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
)


def marker_picture(image, pixels, valid):
    import cv2
    import numpy as np

    if image.dtype == np.uint16:
        image = (image >> 8).astype(np.uint8)
    if image.ndim == 2:
        picture = cv2.cvtColor(image, cv2.COLOR_GRAY2RGB)
    else:
        picture = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
    height, width = picture.shape[:2]
    scale = min(1, 820 / width, 500 / height)
    if scale < 1:
        picture = cv2.resize(
            picture,
            (round(width * scale), round(height * scale)),
            interpolation=cv2.INTER_AREA,
        )
    for index, ((x, y), usable) in enumerate(zip(pixels, valid), 1):
        center = round(x * scale), round(y * scale)
        color = (96, 241, 160) if usable else (255, 115, 105)
        cv2.circle(picture, center, 7, color, 2, cv2.LINE_AA)
        cv2.putText(
            picture,
            str(index),
            (center[0] + 9, center[1] - 3),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.45,
            color,
            1,
            cv2.LINE_AA,
        )
    return picture


def show_marker_picture(parent, title, picture, valid_count, total, warning):
    dialog = QDialog(parent)
    dialog.setWindowTitle(f"{title} · 圆点识别")
    dialog.setObjectName("markerDialog")
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    layout = QVBoxLayout(dialog)
    description = QLabel(
        warning
        or f"有效三维圆点 {valid_count} / {total}　·　绿色：有深度　红色：无有效深度"
    )
    description.setWordWrap(True)
    description.setTextFormat(Qt.TextFormat.PlainText)
    layout.addWidget(description)
    height, width, _ = picture.shape
    image = QImage(
        picture.data, width, height, picture.strides[0], QImage.Format.Format_RGB888
    )
    preview = QLabel()
    preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
    preview.setPixmap(QPixmap.fromImage(image))
    layout.addWidget(preview)
    actions = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    actions.rejected.connect(dialog.reject)
    layout.addWidget(actions)
    dialog.open()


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
