from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Callable

import numpy as np


@dataclass(frozen=True)
class CameraInfo:
    model: str
    serial: str
    transport: str
    modes: tuple[str, ...]
    extra_color: bool = False


@dataclass(frozen=True)
class CameraFrame:
    image: np.ndarray | None = None
    points: np.ndarray | None = None
    depth: np.ndarray | None = None
    save_mesh: Callable[[Path], bool] | None = None
    pixel_aligned: bool = True


@dataclass(frozen=True)
class CameraPreviewFrame:
    image: np.ndarray | None
    captured_at: float


def device_text(value):
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    return str(value or "").split("\0", 1)[0].strip()


class RvcCameraSession:
    """Own the SDK lifecycle and one camera. Call from a single worker thread."""

    def __init__(self):
        self.sdk = None
        self.camera = None
        self.camera_class = None
        self.device = None
        self.camera_id = None

    def initialize(self):
        if self.sdk is not None:
            return self.sdk
        try:
            import PyRVC
        except (ImportError, OSError) as error:
            raise RuntimeError(f"无法加载 PyRVC。请检查 RVCSDK 和当前 Python 环境。\n{error}") from error
        if not PyRVC.SystemInit():
            raise RuntimeError(f"RVCSDK 初始化失败。{device_text(PyRVC.GetLastErrorMessage())}")
        self.sdk = PyRVC
        return self.sdk

    def devices(self, sdk):
        status, devices = sdk.SystemListDevices(sdk.SystemListDeviceTypeEnum.All)
        if status != 0:
            raise RuntimeError(f"RVCSDK 枚举设备失败（{status}）。{device_text(sdk.GetLastErrorMessage())}")
        for device in devices:
            ok, info = device.GetDeviceInfo()
            if not ok:
                continue
            serial = device_text(info.sn)
            if not serial:
                continue
            transport = str(info.type).rsplit("_", 1)[-1]
            transport = {"GIGE": "GigE", "USB": "USB"}.get(transport.upper(), "未知")
            modes = tuple(mode for mode in ("X2", "X1") if getattr(info, f"support_{mode.lower()}", False))
            yield device, CameraInfo(
                device_text(info.name) or "RVC 相机", serial, transport, modes,
                bool(getattr(info, "support_extra", False)),
            )

    def discover(self):
        sdk = self.initialize()
        return device_text(sdk.GetVersion()), [info for _, info in self.devices(sdk)]

    def connect(self, serial):
        sdk = self.initialize()
        if self.camera is not None:
            raise RuntimeError("请先断开已连接的相机。")
        matches = [(device, info) for device, info in self.devices(sdk) if info.serial == serial]
        if len(matches) != 1:
            raise RuntimeError("无法唯一识别所选相机，请刷新设备列表后重试。")
        device, info = matches[0]
        if not device.IsFirmwareMatch():
            raise RuntimeError("相机固件与当前 RVCSDK 不匹配，请在 RVCManager 中检查版本。")
        errors = []
        for mode in info.modes:
            factory = getattr(sdk, mode)
            camera = None
            opened = False
            try:
                camera = factory.Create(device) if mode == "X2" else factory.Create(device, sdk.CameraID_Left)
                if camera is not None and camera.IsValid() and camera.Open() and camera.IsOpen():
                    self.camera_id = (
                        sdk.CameraID_Extra if mode == "X2" and info.extra_color
                        else sdk.CameraID_Left if mode == "X2" else None
                    )
                    opened = True
                    self.device, self.camera, self.camera_class = device, camera, factory
                    return info, mode
                errors.append(f"{mode}：{device_text(sdk.GetLastErrorMessage()) or '打开失败'}")
            except Exception as error:
                errors.append(f"{mode}：{error}")
            finally:
                if camera is not None and not opened:
                    factory.Destroy(camera)
        details = "；".join(errors) or "设备未报告可用的 X1 或 X2 接口"
        raise RuntimeError(f"无法打开相机。请检查设备连接，以及是否被 RVCManager 等程序占用。\n{details}")

    def _open_camera(self):
        camera = self.camera
        if camera is None or not camera.IsOpen():
            raise RuntimeError("相机未连接，请在「准备」中连接 RVC 相机。")
        return camera

    def _capture(self, camera):
        if not camera.Capture():
            raise RuntimeError(f"采集失败。{device_text(self.sdk.GetLastErrorMessage())}")

    def _pixel_aligned(self, camera):
        ok, options = camera.LoadCaptureOptionParameters()
        if ok and getattr(options, "capture_mode", None) == getattr(self.sdk, "CaptureMode_SwingLineScan", object()):
            return bool(getattr(options, "correspond2d", True))
        return True

    def capture_frame(self):
        camera = self._open_camera()
        if not self._pixel_aligned(camera):
            raise RuntimeError("当前摆动线扫配置未启用 2D 对应，请在 RVCManager 中启用后重试。")
        self._capture(camera)
        image = camera.GetImage(self.camera_id) if self.camera_id is not None else camera.GetImage()
        pointmap = camera.GetPointMap()
        if image is None or pointmap is None or not image.IsValid() or not pointmap.IsValid():
            raise RuntimeError("相机未返回有效图像或点云。")
        pixels = np.array(image, copy=True)
        points = np.array(pointmap, dtype=np.float32, copy=True)
        if pixels.ndim not in (2, 3) or points.shape != (*pixels.shape[:2], 3):
            raise RuntimeError("相机图像与点云尺寸不一致，无法按像素提取三维圆心。")
        points *= 1000.0
        return pixels, points

    def capture_assets(self):
        """Read the available outputs from one exposure on the SDK worker."""
        camera = self._open_camera()
        self._capture(camera)
        image_buffer = camera.GetImage(self.camera_id) if self.camera_id is not None else camera.GetImage()
        image = None
        if image_buffer is not None and image_buffer.IsValid():
            image = np.array(image_buffer, copy=True)
            if image_buffer.GetType() == self.sdk.ImageTypeEnum.RGB8:
                image = np.ascontiguousarray(image[..., ::-1])
        points = self._millimetres(camera.GetPointMap())
        get_depth = getattr(camera, "GetDepthMap", None)
        depth = self._millimetres(get_depth()) if get_depth is not None else None
        get_mesh = getattr(camera, "GetMesh", None)
        mesh = get_mesh() if get_mesh is not None else None
        save_mesh = None
        if mesh is not None and mesh.IsValid():
            unit = self.sdk.PointMapUnitEnum.Millimeter

            def save_mesh(path):
                return mesh.Save(str(path), unit)

        pixel_aligned = image is None or points is None or self._pixel_aligned(camera)
        return CameraFrame(image, points, depth, save_mesh, pixel_aligned)

    def capture_2d(self):
        """Take one 2D exposure and copy the SDK image before returning."""
        camera = self._open_camera()
        stereo = self.camera_id is not None
        channel = (self.camera_id,) if stereo else ()
        loaded, options = camera.LoadCaptureOptionParameters()
        if not loaded:
            options = self.sdk.X2_CaptureOptions() if stereo else self.sdk.X1_CaptureOptions()
        if not camera.Capture2D(*channel, options):
            raise RuntimeError(f"2D 取图失败。{device_text(self.sdk.GetLastErrorMessage())}")
        captured_at = monotonic()
        buffer = camera.GetImage(*channel)
        image = None
        if buffer is not None and buffer.IsValid():
            pixels = np.array(buffer, copy=True)
            if pixels.size:
                if buffer.GetType() == self.sdk.ImageTypeEnum.RGB8:
                    pixels = np.ascontiguousarray(pixels[..., ::-1])
                image = pixels
        return CameraPreviewFrame(image, captured_at)

    @staticmethod
    def _millimetres(buffer):
        if buffer is None or not buffer.IsValid():
            return None
        data = np.array(buffer, dtype=np.float32, copy=True)
        data *= 1000.0
        return data

    def disconnect(self):
        camera, factory = self.camera, self.camera_class
        if camera is None:
            return
        try:
            camera.Close()
        finally:
            try:
                factory.Destroy(camera)
            finally:
                self.camera = self.camera_class = self.device = self.camera_id = None

    def shutdown(self):
        if self.sdk is None:
            return
        try:
            self.disconnect()
        finally:
            sdk, self.sdk = self.sdk, None
            sdk.SystemShutdown()
