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


@pytest.mark.parametrize(("source", "expected"), [
    ("original", [0xFFFF0000, 0xFF0000FF]),
    ("aligned", [0xFFFF0000, 0xFF0000FF]),
    ("legacy_marker", [0xFFFF0000, 0xFF0000FF]),
    ("gray", [0xFF282828, 0xFFC8C8C8]),
    ("unknown", None),
    ("unaligned", None),
    ("mismatch", None),
    ("no_image", None),
])
def test_archived_point_colors_use_original_point_rows(tmp_path, source, expected):
    from src.ui.frame_preview import read_frame_asset

    name = "frame-000001-11111111.npz" if source == "legacy_marker" else "capture.npz"
    path = tmp_path / name
    image = np.array([[[0, 0, 255, 255], [0, 255, 0, 255], [255, 0, 0, 255]]], np.uint8)
    fields = {"points": [[[1, 2, 3], [0, 0, 0], [4, 5, 6]]]}
    if source != "no_image":
        fields["image"] = image
    if source == "original":
        fields.update(point_rgb=image[0, :, 2::-1], image=np.zeros_like(image), pixel_aligned=False)
    if source in ("aligned", "gray", "mismatch"):
        fields["pixel_aligned"] = True
    if source == "unaligned":
        fields["pixel_aligned"] = False
    if source == "gray":
        fields["image"] = np.array([[40, 100, 200]], np.uint8)
    if source == "mismatch":
        fields["image"] = image[:, :2]
    if source == "legacy_marker":
        fields.update(pixels=[[0, 0]], markers=[[1, 2, 3]])
    np.savez(path, **fields)
    _, points = read_frame_asset(path, "points")
    assert len(points) == 2
    assert (None if points.argb is None else points.argb.tolist()) == expected


def test_archived_picture_keeps_image_when_marker_data_is_missing_or_invalid(tmp_path):
    from src.ui.frame_preview import read_frame_asset

    path = tmp_path / "capture.npz"
    image = np.zeros((15, 20), np.uint8)
    np.savez(path, image=image, depth=np.ones_like(image),
             pixels=[[1, 4], [10, 6]], markers=[[1, 2, 3], [np.nan]*3], warning="识别警告")
    picture = read_frame_asset(path, "image")
    assert not picture.picture.isNull()
    assert [marker["valid_3d"] for marker in picture.markers] == [True, False]
    assert "1 / 2" in picture.summary and "识别警告" in picture.summary
    depth = read_frame_asset(path, "depth")
    assert not depth.markers and not depth.summary
    for markers, summary in (({}, ""), ({"pixels": [[1, 2, 3]], "markers": [[1, 2, 3]]}, "无法读取")):
        np.savez(path, image=image, **markers)
        result = read_frame_asset(path, "image")
        assert not result.picture.isNull() and not result.markers
        assert summary in result.summary if summary else not result.summary


def test_capture_archive_keeps_contours_aligned_with_markers(tmp_path, monkeypatch):
    from src.reconstruction import marker_scan
    from src.ui.frame_preview import read_frame_asset

    dots = [
        dict(pixel=[4.25, 7], valid_3d=True, xyz=[1, 2, 3], ellipse_2d=[6, 9, 25]),
        dict(pixel=[9, 6], valid_3d=False, ellipse_2d=[4, 5, 10]),
        dict(pixel=[11, 8], valid_3d=False),
    ]
    monkeypatch.setattr(marker_scan, 'find_frame_circles', lambda *_: (dots, ''))
    record = marker_scan.capture_record(marker_scan.FrameStore(tmp_path),
                                        np.zeros((15, 20), np.uint8), np.ones((15, 20, 3)))
    markers = read_frame_asset(record.path, 'image').markers
    assert [m.get('ellipse_2d') for m in markers] == [(6, 9, 25), (4, 5, 10), None]
    assert [m['valid_3d'] for m in markers] == [True, False, False]


def test_mcc_contour_requires_matching_frame_centers(tmp_path):
    import json

    from src.ui.frame_preview import read_frame_asset

    data = tmp_path / 'data'
    frame = data / 'acquisition/frame-000001-12345678/frame-000001-12345678.npz'
    frame.parent.mkdir(parents=True)
    report = data / 'mcc-source/report.json'
    report.parent.mkdir()
    dots = [dict(x_2d=4.25, y_2d=7, ellipse_2d=[6, 9, 25]),
            dict(x_2d=9, y_2d=6, ellipse_2d=[-1, 5, 10])]
    payload = dict(image=np.zeros((15, 20), np.uint8), pixels=[[4.25, 7], [9, 6]],
                   markers=[[1, 2, 3], [np.nan]*3])
    np.savez(frame, **payload)
    report.write_text(json.dumps({'markers': {'1': dots}}), encoding='utf-8')
    assert [m.get('ellipse_2d') for m in read_frame_asset(frame, 'image').markers] == [(6, 9, 25), None]
    np.savez(frame, **payload, ellipse_2d=np.zeros((2, 2)))
    assert all(m.get('ellipse_2d') is None for m in read_frame_asset(frame, 'image').markers)
    np.savez(frame, **payload)
    dots[1]['x_2d'] += 1
    report.write_text(json.dumps({'markers': {'1': dots}}), encoding='utf-8')
    assert all(m.get('ellipse_2d') is None for m in read_frame_asset(frame, 'image').markers)
    report.write_text('{', encoding='utf-8')
    assert all(m.get('ellipse_2d') is None for m in read_frame_asset(frame, 'image').markers)


def test_marker_overlay_draws_fixed_cross_and_scaled_outline():
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication

    from src.ui.frame_preview import FrameImageView, image_picture

    app = QApplication.instance() or QApplication([])
    view = FrameImageView()
    view.set_picture(image_picture(np.zeros((101, 101), np.uint8)), (
        dict(pixel=(35, 50), valid_3d=True, ellipse_2d=(36, 28, 0), number=5),
        dict(pixel=(71, 50), valid_3d=False),
    ))
    for side in (125, 226):
        view.resize(side, side)
        rendered = QImage(side, side, QImage.Format.Format_RGB32)
        view.render(rendered)
        scale = (side - 24) / 101
        y = int(12 + 50.5 * scale)
        for x, valid in ((35, True), (71, False)):
            center = int(12 + (x + 0.5) * scale)

            def channel(dx, dy):
                color = rendered.pixelColor(center + dx, y + dy)
                return color.green() if valid else color.red()

            # Sum across each arm to account for antialiasing at fractional centers.
            for distance in (-3, 3):
                assert 210 <= sum(channel(distance, dy) for dy in (-1, 0, 1)) <= 370
                assert 210 <= sum(channel(dx, distance) for dx in (-1, 0, 1)) <= 370
            assert channel(0, 0) >= 155
            assert max(channel(3, 3), channel(-3, -3), channel(6, 0)) < 40
            assert (channel(0, round(14 * scale)) > 140) == valid
