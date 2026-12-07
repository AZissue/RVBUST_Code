from functools import lru_cache, partial

from PySide6.QtCore import QObject, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)

from src.core.rvc_camera import RvcCameraSession

from .background_task import BackgroundTask
from .camera_network_dialog import CameraNetworkDialog, local_addresses


@lru_cache(maxsize=1)
def camera_worker_pool():
    # RVCSDK has process-wide state. Keep its calls on one persistent worker.
    pool = QThreadPool()
    pool.setMaxThreadCount(1)
    pool.setExpiryTimeout(-1)
    return pool


class CameraConnection(QObject):
    changed = Signal()
    notification = Signal(str, str)
    shutdown_finished = Signal()
    capture_finished = Signal(object, object)
    preview_finished = Signal(object, object, object)
    release_requested = Signal()
    network_finished = Signal(object, object)

    def __init__(self, parent):
        super().__init__(parent)
        self._session = RvcCameraSession()
        self._task = None
        self.operation = None
        self.devices = []
        self.version = ""
        self.connected = None
        self.error = None
        self.has_session = False
        self._preview_key = None
        self._pending_release = None
        self.network_progress = ""
        self.network_verified_serial = None

    def discover(self):
        self._start("discover", self._session.discover)

    def connect_camera(self, serial):
        self._start("connect", partial(self._session.connect, serial))

    def disconnect_camera(self):
        self._release("disconnect", self._session.disconnect)

    def configure_network(self, camera, target):
        if self.can_configure_network(camera):
            work = partial(self._session.configure_static_network, camera, target, local_addresses)
            self._start("configure_network", work, report_progress=True)

    def can_configure_network(self, camera):
        return (
            self.operation is None and self.connected is None
            and getattr(camera, "transport", None) == "GigE"
            and getattr(camera, "network_code", None) != 2
        )

    @Slot(str, int)
    def _network_progress(self, message, _value):
        self.network_progress = message
        self.changed.emit()

    def capture_preview(self, key):
        if self.operation is not None or self.connected is None:
            return False
        self._preview_key = key
        self._start("preview", self._session.capture_2d)
        return True

    def capture(self, process_frame):
        if self.operation is not None:
            return False
        self._start("capture", lambda: process_frame(self._session.capture_assets()))
        return True

    def shutdown(self):
        self._release("shutdown", self._session.shutdown)

    @property
    def releasing(self):
        return self._pending_release is not None or self.operation in ("disconnect", "shutdown")

    def _release(self, operation, work):
        if self.operation == "preview":
            if self._pending_release is None or operation == "shutdown":
                self._pending_release = (operation, work)
            self.release_requested.emit()
            self.changed.emit()
        elif self.operation is None:
            self._start(operation, work)
            self.release_requested.emit()

    def _start(self, operation, work, *, report_progress=False):
        if self.operation is not None:
            return
        self.has_session = True
        self.error = None
        self.network_progress = ""
        self.network_verified_serial = None
        self.operation = operation
        self._task = BackgroundTask(work, report_progress=report_progress)
        self._task.signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        if report_progress:
            self._task.signals.progress.connect(self._network_progress, Qt.ConnectionType.QueuedConnection)
        self.changed.emit()
        camera_worker_pool().start(self._task)

    @Slot(object, object)
    def _finished(self, result, error):
        operation = self.operation
        self.operation = self._task = None
        self.error = error
        if operation == "preview":
            key, self._preview_key = self._preview_key, None
            if self._pending_release is not None:
                release, self._pending_release = self._pending_release, None
                self._start(*release)
                return
            self.preview_finished.emit(key, result, error)
            self.changed.emit()
            return
        if operation == "configure_network" and result is not None:
            if result.devices is not None:
                self.devices = result.devices
            self.error = result.error
            if result.error is None and result.current is not None:
                self.network_verified_serial = result.current.serial
            self.notification.emit(result.audit, "warning" if result.error else "info")
        elif operation == "discover":
            if error is None:
                self.version, self.devices = result
            else:
                self.devices = []
        elif operation == "connect" and error is None:
            self.connected = result
            camera, mode = result
            self.notification.emit(f"相机已连接 · {camera.model} · {camera.serial} · {mode}", "info")
        elif operation in ("disconnect", "shutdown"):
            if self.connected is not None and error is None:
                self.notification.emit("相机已断开", "info")
            self.connected = None
        if error is not None:
            self.notification.emit(error.replace("\n", " "), "error")
        self.changed.emit()
        if operation == "shutdown":
            self.has_session = False
            self.shutdown_finished.emit()
        elif operation == "capture":
            self.capture_finished.emit(result, error)
        elif operation == "configure_network":
            self.network_finished.emit(result, self.error)


class CameraDialog(QDialog):
    def __init__(self, connection, parent):
        super().__init__(parent)
        self.connection = connection
        self.setWindowTitle("连接 RVC 相机")
        self.setObjectName("cameraDialog")
        self.setMinimumWidth(480)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)

        devices = QHBoxLayout()
        self.device_list = QComboBox()
        self.device_list.setAccessibleName("RVC 相机列表")
        self.device_list.setPlaceholderText("无可选设备")
        self.device_list.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.refresh = QPushButton("刷新设备")
        self.refresh.clicked.connect(connection.discover)
        devices.addWidget(self.device_list, 1)
        devices.addWidget(self.refresh)
        layout.addLayout(devices)

        details = QFormLayout()
        self.fields = {}
        for key, title in (
            ("model", "型号"), ("serial", "序列号"), ("transport", "连接方式"),
            ("ip_address", "相机 IP"), ("subnet_mask", "子网掩码"), ("gateway", "网关"),
            ("network_status", "网络状态"),
            ("mode", "相机接口"), ("version", "SDK 版本"),
        ):
            value = QLabel("—")
            value.setTextFormat(Qt.TextFormat.PlainText)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            details.addRow(title, value)
            self.fields[key] = value
        layout.addLayout(details)
        self.status = QLabel()
        self.status.setObjectName("cameraDialogStatus")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setMinimumHeight(42)
        layout.addWidget(self.status)
        self.change_ip = QPushButton("修改相机 IP")
        self.change_ip.setObjectName("changeCameraIp")
        self.change_ip.clicked.connect(self.configure_selected)
        layout.addWidget(self.change_ip, alignment=Qt.AlignmentFlag.AlignLeft)

        actions = QHBoxLayout()
        actions.addStretch()
        self.disconnect = QPushButton("断开")
        self.disconnect.setObjectName("closeRvcCamera")
        self.disconnect.clicked.connect(connection.disconnect_camera)
        self.connect = QPushButton("连接")
        self.connect.setObjectName("openRvcCamera")
        self.connect.clicked.connect(self.connect_selected)
        self.close_button = QPushButton("关闭")
        self.close_button.clicked.connect(self.reject)
        for button in (self.disconnect, self.connect, self.close_button):
            button.setAutoDefault(False)
            actions.addWidget(button)
        layout.addLayout(actions)

        self.device_list.currentIndexChanged.connect(self.update_details)
        connection.changed.connect(self.update_connection)
        self.update_connection()
        if connection.connected is None:
            connection.discover()

    def reject(self):
        if self.connection.operation in (None, "preview"):
            super().reject()

    def connect_selected(self):
        camera = self.device_list.currentData()
        if camera is not None:
            self.connection.connect_camera(camera.serial)

    def configure_selected(self):
        if self.change_ip.isEnabled():
            CameraNetworkDialog(self.device_list.currentData(), self.connection, self).open()

    def update_connection(self):
        selected = self.device_list.currentData()
        serial = selected.serial if selected is not None else None
        if [self.device_list.itemData(i) for i in range(self.device_list.count())] == self.connection.devices:
            self.update_details()
            return
        self.device_list.blockSignals(True)
        self.device_list.clear()
        selected_index = 0
        for camera in self.connection.devices:
            self.device_list.addItem(f"{camera.model} · {camera.serial}", camera)
            if camera.serial == serial:
                selected_index = self.device_list.count() - 1
        if self.device_list.count():
            self.device_list.setCurrentIndex(selected_index)
        self.device_list.blockSignals(False)
        self.update_details()

    def update_details(self):
        connection = self.connection
        operation = connection.operation
        connected = connection.connected
        camera = connected[0] if connected is not None else self.device_list.currentData()
        idle = operation is None
        verified = (
            connection.network_verified_serial is not None
            and getattr(camera, "serial", None) == connection.network_verified_serial
        )
        self.device_list.setEnabled(idle and connected is None and bool(connection.devices))
        self.refresh.setEnabled(idle and connected is None)
        self.connect.setEnabled(idle and connected is None and camera is not None)
        self.change_ip.setEnabled(connection.can_configure_network(camera))
        self.disconnect.setEnabled((idle or operation == "preview") and not connection.releasing and connected is not None)
        self.close_button.setEnabled(idle or operation == "preview")
        mode = connected[1] if connected else (" / ".join(camera.modes) if camera else "")
        self.fields["mode"].setText(mode or "—")
        self.fields["version"].setText(connection.version or "—")
        for key in ("model", "serial", "transport", "ip_address", "subnet_mask", "gateway", "network_status"):
            self.fields[key].setText(getattr(camera, key, None) or "—")
        messages = {
            "discover": "正在查找 RVC 相机…",
            "connect": "正在连接…",
            "disconnect": "正在断开…",
            "shutdown": "正在释放相机资源…",
            "preview": "正在等待 2D 取图…" if connection.releasing else "正在进行 2D 取图…",
            "configure_network": connection.network_progress or "正在配置相机 IP…",
        }
        if operation is not None:
            status = messages.get(operation, "正在采集…")
        elif connection.error is not None:
            status = connection.error
        elif verified:
            status = "配置已核实。可点击「连接」打开相机。"
        elif connected:
            status = "相机已连接。关闭此窗口后可继续使用相机。"
        elif camera is None:
            status = "未发现 RVC 相机。请检查供电和 USB 或网线连接，然后刷新设备。"
        else:
            status = "已发现设备。选择相机后点击「连接」。"
        if idle and not connected and getattr(camera, "network_status", None) == "设备不可达":
            hint = "SDK 报告设备不可达，请检查相机 IP 和本机有线网口是否在同一网段。"
            status = f"{status}\n{hint}" if connection.error or verified else hint
        self.status.setText(status)
