# Adapted from MCC circle_geometry_match/core/circles.py (f7d660f).
"""Ordinary unencoded circle centres from image + organized point map, millimetres."""

from dataclasses import dataclass
from math import hypot
import cv2
import numpy as np


@dataclass(frozen=True)
class CircleParameters:
    polarity: str = "dark"
    threshold: int = -1
    min_radius: float = 3.0
    max_radius: float = 60.0
    circularity: float = 0.65
    depth_radius: int = 3
    depth_spread: float = 5.0

    def validate(self):
        if self.polarity not in ("dark", "light") or not -1 <= self.threshold <= 255:
            raise ValueError("圆点极性或灰度阈值无效")
        if not np.isfinite(
            [self.min_radius, self.max_radius, self.circularity, self.depth_spread]
        ).all():
            raise ValueError("检测参数必须为有限值")
        if (
            not 1 <= self.min_radius < self.max_radius <= 1000
            or not 0.1 <= self.circularity <= 1
        ):
            raise ValueError("圆半径或圆度参数无效")
        if not 1 <= self.depth_radius <= 20 or not 0.01 <= self.depth_spread <= 100:
            raise ValueError("深度邻域或深度离散阈值无效")


def _is_concentric_ring(
    contours, hierarchy, hole, outer_area, centre, axes, min_circularity
):
    if hole == -1 or hierarchy[hole, 0] != -1:
        return False
    inner = contours[hole]
    area = cv2.contourArea(inner)
    perimeter = cv2.arcLength(inner, True)
    if len(inner) < 5 or perimeter <= 0 or not 0.16 <= area / outer_area < 1:
        return False
    if 4 * np.pi * area / perimeter**2 < min_circularity:
        return False
    inner_centre, inner_axes, _ = cv2.fitEllipse(inner)
    outer_aspect = min(axes) / max(axes)
    inner_aspect = min(inner_axes) / max(inner_axes)
    return abs(inner_aspect - outer_aspect) <= 0.25 and np.linalg.norm(
        np.subtract(inner_centre, centre)
    ) <= max(1.0, 0.15 * min(axes))


def _grayscale(image):
    image = np.asarray(image)
    if image.ndim == 3 and image.shape[2] == 1:
        image = image[..., 0]
    if image.dtype == np.uint16:
        image = (image / 256).astype(np.uint8)
    if image.dtype != np.uint8:
        raise ValueError("输入图像必须是8位或16位灰度/BGR图")
    gray = (
        cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        if image.ndim == 3 and image.shape[2] in (3, 4)
        else image
    )
    if gray.ndim != 2:
        raise ValueError("仅支持灰度或三通道BGR图像")
    return gray


class _TooManyCircles(ValueError):
    pass


def detect_circle_candidates(image, params=CircleParameters(), *, candidate_limit=24):
    """Return ordinary circle candidates in source-image pixel coordinates."""
    params.validate()
    gray = _grayscale(image)
    if not gray.size:
        raise ValueError("相机返回空图像")
    return _detect_candidates(gray, params, candidate_limit)


def detect_circles(image, pointmap, params=CircleParameters(), *, candidate_limit=24):
    params.validate()
    gray = _grayscale(image)
    h, w = gray.shape
    points = np.asarray(pointmap)
    if points.shape != (h * w, 3):
        raise ValueError(
            "原始有序点云必须逐像素对应图像，点数=宽×高；不能用裁剪或无序PLY"
        )
    points = points.reshape(h, w, 3)
    dots = _detect_candidates(gray, params, candidate_limit)
    for dot in dots:
        x, y = dot["pixel"]
        cx, cy = int(round(x)), int(round(y))
        minor_axis = min(dot["ellipse_2d"][:2])
        r = max(1, min(params.depth_radius, int(max(1, minor_axis * 0.25))))
        x0, x1 = max(0, cx - r), min(w, cx + r + 1)
        y0, y1 = max(0, cy - r), min(h, cy + r + 1)
        patch = points[y0:y1, x0:x1]
        yy, xx = np.mgrid[y0:y1, x0:x1]
        valid = (
            np.isfinite(patch).all(axis=2)
            & np.any(patch != 0, axis=2)
            & ((xx - x) ** 2 + (yy - y) ** 2 <= r * r)
        )
        samples = patch[valid]
        xyz = None
        if len(samples) >= 3:
            median = np.median(samples, axis=0)
            stable = np.abs(samples[:, 2] - median[2]) <= params.depth_spread
            if stable.sum() >= 3 and stable.mean() >= 0.7:
                xyz = np.median(samples[stable], axis=0)
        dot.update(xyz=xyz, valid_3d=xyz is not None)
    return dots


def _detect_candidates(gray, params, candidate_limit):
    h, w = gray.shape
    flag = cv2.THRESH_BINARY_INV if params.polarity == "dark" else cv2.THRESH_BINARY
    _, binary = cv2.threshold(
        gray,
        max(0, params.threshold),
        255,
        flag | (cv2.THRESH_OTSU if params.threshold < 0 else 0),
    )
    contours, hierarchy = cv2.findContours(
        binary, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE
    )
    if hierarchy is None:
        return []
    hierarchy = hierarchy[0]
    candidates = []
    for index, contour in enumerate(contours):
        _, _, hole, parent = hierarchy[index]
        if parent != -1:
            continue
        area = cv2.contourArea(contour)
        perimeter = cv2.arcLength(contour, True)
        radius = np.sqrt(area / np.pi)
        if not params.min_radius <= radius <= params.max_radius or perimeter <= 0:
            continue
        circularity = 4 * np.pi * area / perimeter**2
        if circularity < params.circularity or len(contour) < 5:
            continue
        (x, y), (a, b), angle = cv2.fitEllipse(contour)
        left, top, ww, hh = cv2.boundingRect(contour)
        if (
            left <= 0
            or top <= 0
            or left + ww >= w
            or top + hh >= h
            or min(a, b) < 0.45 * max(a, b)
        ):
            continue
        cx, cy = int(round(x)), int(round(y))
        if not 0 <= cx < w or not 0 <= cy < h:
            continue
        if binary[cy, cx] == 0 and not _is_concentric_ring(
            contours, hierarchy, hole, area, (x, y), (a, b), params.circularity
        ):
            continue
        candidates.append(
            (float(radius), float(x), float(y), (a, b, angle), circularity)
        )

    # A rim and a separated inner disk can both be foreground components.
    # Prefer the outer ellipse when the centres are close and one encloses the other.
    unique = []
    for radius, x, y, ellipse, circularity in sorted(
        candidates, key=lambda item: item[0], reverse=True
    ):
        if any(
            hypot(x - ox, y - oy) <= min(0.25 * outer, outer - radius + 1.0)
            for outer, ox, oy, _, _ in unique
        ):
            continue
        unique.append((radius, x, y, ellipse, circularity))
        if len(unique) > candidate_limit:
            raise _TooManyCircles(
                f"圆点候选超过{candidate_limit}个，请缩小半径范围或调整灰度阈值；本版不截断候选后猜测匹配"
            )

    dots = [
        dict(pixel=[x, y], radius=radius, ellipse_2d=list(ellipse), circularity=circularity)
        for radius, x, y, ellipse, circularity in unique
    ]
    dots.sort(key=lambda dot: (round(dot["pixel"][1], 1), dot["pixel"][0]))
    return dots
