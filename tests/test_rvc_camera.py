from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

import numpy as np

from src.core.rvc_camera import RvcCameraSession


class RvcCameraSessionTest(unittest.TestCase):
    def test_capture_assets_keeps_optional_outputs_from_one_capture(self):
        class ValidBuffer(np.ndarray):
            def IsValid(self):
                return True

            def GetType(self):
                return sdk.ImageTypeEnum.RGB8

        sdk, _ = self.make_sdk()
        camera = Mock()
        camera.GetImage.return_value = np.array([[[255, 0, 0]]], dtype=np.uint8).view(ValidBuffer)
        camera.GetPointMap.return_value = None
        camera.GetDepthMap.return_value = np.full((1, 1), 0.4).view(ValidBuffer)
        mesh = camera.GetMesh.return_value
        mesh.Save.return_value = True
        session = RvcCameraSession()
        session.sdk, session.camera = sdk, camera
        frame = session.capture_assets()
        camera.Capture.assert_called_once_with()
        self.assertIsNone(frame.points)
        np.testing.assert_array_equal(frame.image, [[[0, 0, 255]]])
        np.testing.assert_allclose(frame.depth, [[400]])
        self.assertTrue(frame.save_mesh(Path("mesh.stl")))
        mesh.Save.assert_called_once_with("mesh.stl", sdk.PointMapUnitEnum.Millimeter)

    def test_capture_returns_private_pixel_aligned_buffers_in_millimetres(self):
        class ValidBuffer(np.ndarray):
            def IsValid(self):
                return True

        sdk, _ = self.make_sdk()
        camera = Mock()
        camera.LoadCaptureOptionParameters.return_value = False, None
        device_image = np.full((4, 5), 180, dtype=np.uint8).view(ValidBuffer)
        device_cloud = np.full((4, 5, 3), 0.4).view(ValidBuffer)
        camera.GetImage.return_value = device_image
        camera.GetPointMap.return_value = device_cloud
        session = RvcCameraSession()
        session.sdk, session.camera, session.camera_id = sdk, camera, sdk.CameraID_Extra
        image, points = session.capture_frame()
        camera.GetImage.assert_called_once_with(sdk.CameraID_Extra)
        np.testing.assert_allclose(points, 400)
        device_cloud[:] = 0
        device_image[:] = 0
        np.testing.assert_allclose(points, 400)
        np.testing.assert_equal(image, 180)

    def make_sdk(self):
        info = SimpleNamespace(
            name="RVC Test", sn=b"ABC123\0padding", type="PortType_GIGE",
            support_x1=True, support_x2=True,
        )
        device = Mock()
        device.GetDeviceInfo.return_value = True, info
        device.IsFirmwareMatch.return_value = True
        sdk = Mock()
        sdk.SystemInit.return_value = True
        sdk.SystemListDevices.return_value = 0, [device]
        sdk.GetVersion.return_value = "v1.15"
        sdk.GetLastErrorMessage.return_value = "Open failed"
        return sdk, device

    def test_x2_failure_releases_handle_and_falls_back_to_x1(self):
        sdk, device = self.make_sdk()
        x2 = sdk.X2.Create.return_value
        x2.Open.return_value = False
        x1 = sdk.X1.Create.return_value
        with patch.dict("sys.modules", {"PyRVC": sdk}):
            session = RvcCameraSession()
            version, devices = session.discover()
            self.assertEqual(version, "v1.15")
            self.assertEqual(devices[0].serial, "ABC123")
            self.assertEqual(session.connect(devices[0].serial), (devices[0], "X1"))
            sdk.X2.Destroy.assert_called_once_with(x2)
            sdk.X1.Create.assert_called_once_with(device, sdk.CameraID_Left)
            session.shutdown()
            x1.Close.assert_called_once()
            sdk.X1.Destroy.assert_called_once_with(x1)
            sdk.SystemShutdown.assert_called_once()

    def test_gige_discovery_preserves_unreachable_status_without_opening(self):
        sdk, device = self.make_sdk()
        device.GetNetworkConfig.return_value = (0, b"192.168.0.205", b"255.255.255.0", b"", 1)
        with patch.dict("sys.modules", {"PyRVC": sdk}):
            session = RvcCameraSession()
            try:
                _, (camera,) = session.discover()
                self.assertEqual(camera.ip_address, "192.168.0.205")
                self.assertEqual(camera.subnet_mask, "255.255.255.0")
                self.assertEqual(camera.network_status, "设备不可达")
                sdk.X2.Create.assert_not_called()
                sdk.X1.Create.assert_not_called()
            finally:
                session.shutdown()

    def test_firmware_mismatch_preserves_retry_and_does_not_open_camera(self):
        sdk, device = self.make_sdk()
        device.IsFirmwareMatch.return_value = False
        with patch.dict("sys.modules", {"PyRVC": sdk}):
            session = RvcCameraSession()
            try:
                with self.assertRaisesRegex(RuntimeError, "固件"):
                    session.connect("ABC123")
                sdk.X2.Create.assert_not_called()
                sdk.X1.Create.assert_not_called()
                device.IsFirmwareMatch.return_value = True
                self.assertEqual(session.connect("ABC123")[1], "X2")
            finally:
                session.shutdown()

    def test_missing_sdk_keeps_the_session_uninitialized(self):
        with patch.dict("sys.modules", {"PyRVC": None}):
            session = RvcCameraSession()
            with self.assertRaisesRegex(RuntimeError, "无法加载 PyRVC"):
                session.discover()
            self.assertIsNone(session.sdk)
            session.shutdown()
