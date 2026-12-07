import numpy as np
import pytest

from src.measurement import features


def plane(height=0, coordinate=2):
    values = np.linspace(-10, 10, 21)
    a, b = np.meshgrid(values, values)
    points = np.column_stack((a.ravel(), b.ravel(), np.full(a.size, height)))
    points[:, [2, coordinate]] = points[:, [coordinate, 2]]
    return points


def test_two_points_use_euclidean_distance_and_signed_components():
    result = features.measure_distance([[0, 0, 0], [3, 4, 12]])
    assert result["distance_mm"] == 13
    assert result["delta_mm"] == [3, 4, 12]
    with pytest.raises(ValueError, match="不同"):
        features.measure_distance([[1, 2, 3], [1, 2, 3]])


def test_parallel_step_and_perpendicular_plane_intersection():
    reference = features.fit_plane(plane())
    parallel = features.measure_plane_pair(reference, features.fit_plane(plane(5)))
    assert parallel["step_mm"] == pytest.approx(5)
    assert parallel["angle_deg"] == pytest.approx(0)
    assert parallel["line"] is None

    corner = features.measure_plane_pair(reference, features.fit_plane(plane(2, coordinate=0)))
    assert corner["angle_deg"] == pytest.approx(90)
    assert corner["step_mm"] is None
    np.testing.assert_allclose(corner["line"]["origin_mm"], [2, 0, 0], atol=1e-9)
    np.testing.assert_allclose(np.abs(corner["line"]["direction"]), [0, 1, 0], atol=1e-9)


def test_plane_rejects_multiple_surfaces_and_collinear_samples():
    with pytest.raises(ValueError, match="多个|单一"):
        features.fit_plane(np.vstack((plane(), plane(5))))
    with pytest.raises(ValueError, match="跨度|平面"):
        features.fit_plane(np.column_stack((np.arange(50), np.zeros((50, 2)))))


def test_circle_returns_diameter_and_rejects_short_arc():
    rng = np.random.default_rng(9)
    theta = np.linspace(0, 2 * np.pi, 180, endpoint=False)
    points = np.column_stack((10 * np.cos(theta), 10 * np.sin(theta), np.zeros(len(theta))))
    points += rng.normal(0, 0.01, points.shape)
    fitted = features.fit_rim_circle(points)
    assert fitted["diameter_mm"] == pytest.approx(20, abs=0.05)
    assert fitted["coverage_deg"] > 350
    with pytest.raises(ValueError, match="覆盖"):
        features.fit_rim_circle(points[:46])


def test_circle_rejects_two_complete_offset_rims():
    def circle(radius, count, center):
        theta = np.linspace(0, 2 * np.pi, count, endpoint=False)
        return np.column_stack((radius * np.cos(theta) + center, radius * np.sin(theta), np.zeros(count)))

    with pytest.raises(ValueError, match="多个|单一"):
        features.fit_rim_circle(np.vstack((circle(10, 240, 0), circle(4, 60, 20))))
