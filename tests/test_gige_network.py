from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch
import os

import pytest

from src.core.gige_network import StaticNetwork, validate_static_network
from src.core.rvc_camera import RvcCameraSession


MASK = "255.255.255.0"
OLD = (0, b"192.168.0.205", MASK.encode(), b"192.168.0.1", 1)
NEW = (1, b"10.10.10.205", MASK.encode(), b"", 0)
TARGET = StaticNetwork("10.10.10.205", MASK, "0.0.0.0")


def mock_device(serial, network=OLD):
    device = Mock()
    device.GetDeviceInfo.return_value = True, SimpleNamespace(
        name="M2600", sn=serial, type="PortType_GIGE", support_x1=True,
    )
    device.GetNetworkConfig.return_value = network
    return device


def make_session():
    session = RvcCameraSession()
    sdk = session.sdk = Mock()
    sdk.NetworkType.NetworkType_STATIC = 1
    sdk.GetLastErrorMessage.return_value = b"SDK diagnostic"
    return session, sdk


@pytest.mark.parametrize("address,mask,gateway", [
    ("10.10.10.020", MASK, ""), ("10.10.10.205", "0.0.0.255", ""),
    ("10.10.10.205", "255.0.255.0", ""), ("10.10.10.0", MASK, ""),
    ("10.10.10.255", MASK, ""), ("127.10.10.205", MASK, ""),
    ("224.10.10.205", MASK, ""), ("10.10.10.201", MASK, ""),
    ("10.10.10.205", MASK, "10.10.11.1"), ("10.10.10.205", MASK, "10.10.10.205"),
    ("10.10.10.205", MASK, "10.10.10.255"),
])
def test_rejects_invalid_static_addresses(address, mask, gateway):
    with pytest.raises(ValueError):
        validate_static_network(address, mask, gateway, {"10.10.10.201"})


def test_write_unreachable_camera_once_and_verify_after_it_reappears():
    session, sdk = make_session()
    selected, other, updated = mock_device("A"), mock_device("B"), mock_device("A", NEW)
    sdk.SystemListDevices.side_effect = [(0, [selected, other]), (0, [other, selected]), (0, [other]), (0, [updated, other])]
    _, (confirmed, _) = session.discover()
    report = Mock()
    with patch("src.core.rvc_camera.sleep"):
        result = session.configure_static_network(confirmed, TARGET, set, report=report)
    assert result.error is None
    assert result.current.serial == "A"
    assert result.current.ip_address == TARGET.address
    assert "配置已核实" in result.audit
    selected.SetNetworkConfig.assert_called_once_with(
        sdk.NetworkDevice.NetworkDevice_LightMachine, 1, TARGET.address, MASK, "0.0.0.0",
    )
    other.SetNetworkConfig.assert_not_called()
    report.assert_called_once_with("等待设备重新出现…", 0)
    sdk.X1.Create.assert_not_called()


@pytest.mark.parametrize("scenario", ["changed", "occupied", "missing", "multiple", "identity", "host"])
def test_preflight_blocks_unconfirmed_writes(scenario):
    session, sdk = make_session()
    selected = mock_device("A")
    sdk.SystemListDevices.return_value = 0, [selected]
    _, (confirmed,) = session.discover()
    local = set
    if scenario == "changed":
        confirmed = replace(confirmed, gateway="192.168.0.2")
    elif scenario == "occupied":
        selected.GetNetworkConfig.return_value = (*OLD[:-1], 2)
    elif scenario == "missing":
        sdk.SystemListDevices.return_value = 0, []
    elif scenario == "multiple":
        sdk.SystemListDevices.return_value = 0, [selected, selected]
    elif scenario == "identity":
        confirmed = replace(confirmed, model="Another model")
    else:
        local = lambda: {TARGET.address}
    result = session.configure_static_network(confirmed, TARGET, local, report=Mock())
    assert result.error
    selected.SetNetworkConfig.assert_not_called()


@pytest.mark.parametrize("scenario", ["rejected", "wrong_ip", "wrong_mode", "wrong_gateway", "missing"])
def test_reports_unverified_or_failed_write_without_retrying(scenario):
    session, sdk = make_session()
    selected = mock_device("A")
    changed = {
        "wrong_ip": (1, OLD[1], *NEW[2:]), "wrong_mode": (0, *NEW[1:]),
        "wrong_gateway": (*NEW[:3], b"10.10.10.1", NEW[4]),
    }.get(scenario, NEW)
    sdk.SystemListDevices.side_effect = [
        (0, [selected]), (0, [selected]), (0, [] if scenario == "missing" else [mock_device("A", changed)]),
    ]
    selected.SetNetworkConfig.return_value = scenario != "rejected"
    _, (confirmed,) = session.discover()
    with patch("src.core.rvc_camera.monotonic", side_effect=[0, 5]):
        result = session.configure_static_network(confirmed, TARGET, set, report=Mock())
    assert ("SDK diagnostic" if scenario == "rejected" else "配置未核实") in result.error
    assert TARGET.address in result.audit
    selected.SetNetworkConfig.assert_called_once()


@pytest.mark.parametrize("status,text", [
    (0, "网络正常"), (1, "设备不可达"), (2, "设备被占用"), (3, "IP 地址冲突"), (99, "未知状态（99）"),
    (None, "未能读取网络状态"),
])
def test_discovery_reports_sdk_status_and_preserves_devices(status, text):
    session, sdk = make_session()
    selected = mock_device("A", (*OLD[:-1], status))
    if status is None:
        selected.GetNetworkConfig.side_effect = RuntimeError("read failed")
    sdk.SystemListDevices.return_value = 0, [selected]
    _, (camera,) = session.discover()
    assert camera.network_status == text
    selected.SetNetworkConfig.assert_not_called()


def test_dialog_validates_confirms_and_stays_busy_until_sdk_finishes():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QMessageBox
    from src.ui.camera_connection import CameraConnection, CameraDialog
    from src.ui.camera_network_dialog import CameraNetworkDialog

    app = QApplication.instance() or QApplication([])
    connection = CameraConnection(None)
    connection._session, sdk = make_session()
    selected, other, updated, usb = (
        mock_device("A"), mock_device("B", (*OLD[:-1], 2)), mock_device("A", NEW), mock_device("USB"),
    )
    usb.GetDeviceInfo.return_value[1].type = "PortType_USB"
    sdk.SystemListDevices.side_effect = [(0, [selected, other, usb]), (0, [other, selected]), (0, [other, updated])]
    entered, release = Event(), Event()

    def write(*_):
        entered.set()
        return release.wait(5)

    def wait_for(predicate):
        for _ in range(150):
            if predicate():
                return
            QTest.qWait(20)
        assert predicate()

    selected.SetNetworkConfig.side_effect = write

    def choose_confirmation(button):
        QTimer.singleShot(0, lambda: app.activeModalWidget().button(button).click())

    dialog = CameraDialog(connection, None)
    dialog.show()
    try:
        wait_for(lambda: connection.operation is None)
        for index in (1, 2):
            dialog.device_list.setCurrentIndex(index)
            assert not dialog.change_ip.isEnabled()
        dialog.device_list.setCurrentIndex(0)
        assert dialog.change_ip.isEnabled()
        dialog.change_ip.click()
        form = dialog.findChild(CameraNetworkDialog)
        form.address.setText("10.10.10.2051")
        form.apply.click()
        assert "IPv4" in form.status.text()
        form.address.setText(TARGET.address)
        form.gateway.clear()
        choose_confirmation(QMessageBox.StandardButton.Cancel)
        form.apply.click()
        selected.SetNetworkConfig.assert_not_called()
        choose_confirmation(QMessageBox.StandardButton.Yes)
        form.apply.click()
        wait_for(entered.is_set)
        assert not form.apply.isEnabled()
        assert not dialog.refresh.isEnabled()
        assert not dialog.connect.isEnabled()
    finally:
        release.set()
    wait_for(lambda: connection.operation is None)
    assert dialog.device_list.currentData().serial == "A"
    assert "配置已核实" in dialog.status.text()
    dialog.device_list.setCurrentIndex(0)
    assert "配置已核实" not in dialog.status.text()
    selected.SetNetworkConfig.assert_called_once()
    dialog.close()
