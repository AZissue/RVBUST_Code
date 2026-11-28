from unittest.mock import Mock

import cv2
import numpy as np
import pytest

from src.core.rvc_camera import RvcCameraSession
from src.reconstruction.circle_detection import detect_circles
from src.reconstruction import circle_detection


@pytest.mark.parametrize("stereo", [False, True])
def test_capture_2d_copies_sdk_image_and_uses_selected_channel(stereo):
    class Buffer(np.ndarray):
        def IsValid(self):
            return True

        def GetType(self):
            return sdk.ImageTypeEnum.RGB8

    sdk, camera = Mock(), Mock()
    options = object()
    camera.LoadCaptureOptionParameters.return_value = True, options
    source = np.array([[[255, 0, 0]]], dtype=np.uint8).view(Buffer)
    camera.GetImage.return_value = source
    session = RvcCameraSession()
    session.sdk, session.camera = sdk, camera
    session.camera_id = sdk.CameraID_Extra if stereo else None
    args = (sdk.CameraID_Extra,) if stereo else ()
    frame = session.capture_2d()
    source[:] = 0
    camera.Capture2D.assert_called_once_with(*args, options)
    camera.GetImage.assert_called_once_with(*args)
    camera.Capture.assert_not_called()
    camera.GetPointMap.assert_not_called()
    assert frame.image.tolist() == [[[0, 0, 255]]]
    assert frame.captured_at > 0


def test_image_candidates_preserve_3d_order_and_reject_edges_and_overflow():
    gray = np.full((120, 100), 255, np.uint8)
    for centre, radius in [((25, 25), 9), ((60, 70), 14), ((1, 87), 9)]:
        cv2.circle(gray, centre, radius, 0, -1)
    points = np.ones((gray.size, 3))
    candidates = circle_detection.detect_circle_candidates(gray)
    assert [dot["pixel"] for dot in candidates] == [[25, 25], [60, 70]]
    assert candidates == [
        {key: dot[key] for key in candidates[0]} for dot in detect_circles(gray, points)
    ]
    with pytest.raises(ValueError, match="候选超过"):
        circle_detection.detect_circle_candidates(gray, candidate_limit=1)
    with pytest.raises(ValueError, match="空图像"):
        circle_detection.detect_circle_candidates(gray[:0])


def test_image_view_preserves_depth_palette_colors():
    from src.ui.frame_preview import depth_picture, image_picture

    depth = np.array([[1, 2]], dtype=np.float32)
    picture = image_picture(depth_picture(depth))
    expected_bgr = cv2.applyColorMap(np.array([[0, 255]], np.uint8), cv2.COLORMAP_TURBO)
    for x in range(2):
        assert picture.pixelColor(x, 0).getRgb()[:3] == tuple(expected_bgr[0, x, ::-1])
