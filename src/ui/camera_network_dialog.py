from PySide6.QtCore import Qt
from PySide6.QtNetwork import QAbstractSocket, QNetworkInterface
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QMessageBox, QVBoxLayout,
)

from src.core.gige_network import validate_static_network


def active_ipv4_interfaces():
    required = QNetworkInterface.InterfaceFlag.IsUp | QNetworkInterface.InterfaceFlag.IsRunning
    for interface in QNetworkInterface.allInterfaces():
        if interface.flags() & required != required:
            continue
        for entry in interface.addressEntries():
            if entry.ip().protocol() == QAbstractSocket.NetworkLayerProtocol.IPv4Protocol:
                yield interface, entry


def local_addresses():
    return {entry.ip().toString() for _, entry in active_ipv4_interfaces()}


class CameraNetworkDialog(QDialog):
    def __init__(self, camera, connection, parent):
        super().__init__(parent)
        self.camera = camera
        self.connection = connection
        self.setObjectName("cameraNetworkDialog")
        self.setWindowTitle("修改相机 IP")
        self.setMinimumWidth(520)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)

        self.identity = QLabel(f"{camera.model} · {camera.serial}")
        self.current = QLabel(f"当前配置　{self.camera.describe_network()}")
        wired = [
            f"{interface.humanReadableName()}  {entry.ip().toString()}/{entry.prefixLength()}"
            for interface, entry in active_ipv4_interfaces()
            if interface.type() == QNetworkInterface.InterfaceType.Ethernet
        ]
        hint = QLabel(
            "活动以太网接口（含虚拟网卡）\n" + ("\n".join(wired) if wired else "未发现活动以太网 IPv4 地址")
            + "\n请使用现场确认可用的地址。网关可留空。"
        )
        for text in (self.identity, self.current, hint):
            text.setTextFormat(Qt.TextFormat.PlainText)
            text.setWordWrap(True)
            layout.addWidget(text)

        form = QFormLayout()
        self.address = QLineEdit(camera.ip_address)
        self.mask = QLineEdit(camera.subnet_mask)
        self.gateway = QLineEdit("" if camera.gateway == "0.0.0.0" else camera.gateway)
        for title, field in (("新 IP", self.address), ("子网掩码", self.mask), ("网关", self.gateway)):
            form.addRow(title, field)
        layout.addLayout(form)

        self.status = QLabel()
        self.status.setObjectName("cameraDialogStatus")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Apply | QDialogButtonBox.StandardButton.Cancel)
        self.apply = self.buttons.button(QDialogButtonBox.StandardButton.Apply)
        self.apply.setText("应用")
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        self.apply.clicked.connect(self.confirm)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        connection.network_finished.connect(self.finished_update)
        connection.changed.connect(self.update_operation)

    def update_operation(self):
        busy = self.connection.operation is not None
        for widget in (self.address, self.mask, self.gateway, self.buttons):
            widget.setEnabled(not busy)
        if busy:
            self.status.setText(self.connection.network_progress or "正在复核设备并写入配置…")

    def reject(self):
        if self.connection.operation is None:
            super().reject()

    def confirm(self):
        try:
            target = validate_static_network(self.address.text(), self.mask.text(), self.gateway.text(), local_addresses())
        except ValueError as error:
            self.status.setText(str(error))
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle("确认修改相机 IP")
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(
            f"将对 {self.camera.model} · {self.camera.serial} 写入静态地址。\n"
            f"原配置　{self.camera.describe_network()}\n目标　{target.describe()}"
        )
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        dialog.button(QMessageBox.StandardButton.Yes).setText("写入")
        dialog.button(QMessageBox.StandardButton.Cancel).setText("取消")
        if dialog.exec() == QMessageBox.StandardButton.Yes:
            self.connection.configure_network(self.camera, target)

    def finished_update(self, result, error):
        if error is None:
            self.accept()
            return
        current = result.current if result is not None else None
        if current is not None and (current.model, current.serial, current.transport) == (
            self.camera.model, self.camera.serial, self.camera.transport,
        ):
            self.camera = current
            self.current.setText(f"当前配置　{current.describe_network()}")
        self.status.setText(error)
