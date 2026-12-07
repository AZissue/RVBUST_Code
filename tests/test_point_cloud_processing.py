import numpy as np
import open3d as o3d
import pytest

from src.pointcloud import processing
from src.pointcloud.processing import process_cloud


def make_cloud(points, colors=None, normals=None):
    cloud = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(points))
    if colors is not None:
        cloud.colors = o3d.utility.Vector3dVector(colors)
    if normals is not None:
        cloud.normals = o3d.utility.Vector3dVector(normals)
    return cloud


@pytest.mark.parametrize(
    "operation", ["deduplicate", "near_duplicates", "spacing_cleanup", "registered_density"]
)
def test_large_cleanup_input_reaches_coordinate_validation(operation):
    from types import SimpleNamespace

    # Broadcast a virtual cloud so the test crosses the old limits without allocating it.
    points = np.broadcast_to([np.nan, 0, 0], (35_000_001, 3))
    with pytest.raises(ValueError, match="非有限坐标"):
        process_cloud(SimpleNamespace(points=points), operation, {})


def test_exact_deduplication_keeps_first_attributes_in_input_order():
    points = [[3, 2, 1], [0, -0.0, 0], [3, 2, 1], [0, 0, 0], [0, 0, 1e-12]]
    colors = [[1, 0, 0], [0, 1, 0], [0, 0, 1], [0, 1, 0], [0, 0, 0]]
    normals = [[0, 0, 1], [0, 1, 0], [0, 0, -1], [0, 1, 0], [0, 0, 1]]
    cloud = make_cloud(points, colors, normals)
    cloud.covariances = o3d.utility.Matrix3dVector(np.array([np.eye(3)] * len(points)))

    result, metrics, removed = process_cloud(cloud, 'deduplicate', {})

    np.testing.assert_array_equal(result.points, np.asarray(points)[[0, 1, 4]])
    np.testing.assert_array_equal(result.colors, np.asarray(colors)[[0, 1, 4]])
    np.testing.assert_array_equal(result.normals, np.asarray(normals)[[0, 1, 4]])
    np.testing.assert_array_equal(result.covariances, [np.eye(3)] * 3)
    np.testing.assert_array_equal(cloud.points, points)
    np.testing.assert_array_equal(removed, [2, 3])
    assert (metrics['input_count'], metrics['output_count'], metrics['removed_count']) == (5, 3, 2)
    assert metrics['color_conflict_count'] == metrics['normal_conflict_count'] == 1


def test_exact_deduplication_compares_conflicts_with_the_first_point_across_blocks(monkeypatch):
    monkeypatch.setattr(processing, 'POINT_BLOCK_SIZE', 2)
    points = [[0, 0, 0]] * 6
    colors = [[1, 0, 0], [0, 0, 1], [0, 0, 1], [1, 0, 0], [1, 0, 0], [0, 0, 1]]

    result, metrics, removed = process_cloud(make_cloud(points, colors), 'deduplicate', {})

    np.testing.assert_array_equal(result.colors, [[1, 0, 0]])
    np.testing.assert_array_equal(removed, [1, 2, 3, 4, 5])
    assert metrics['color_conflict_count'] == 3


def test_voxel_downsampling_averages_metric_coordinates_and_colors():
    cloud = make_cloud([[10, 3, 5], [10.2, 3, 5], [12, 3, 5]], [[1, 0, 0], [0, 1, 0], [0, 0, 1]])

    result, metrics, removed = process_cloud(cloud, 'voxel', {'size': 1})

    order = np.argsort(np.asarray(result.points)[:, 0])
    np.testing.assert_allclose(np.asarray(result.points)[order], [[10.1, 3, 5], [12, 3, 5]])
    np.testing.assert_allclose(np.asarray(result.colors)[order], [[0.5, 0.5, 0], [0, 0, 1]])
    assert metrics['removed_count'] == 1
    assert removed is None


def test_bounded_voxel_uses_one_grid_and_weighted_means_across_blocks(monkeypatch):
    monkeypatch.setattr(processing, 'NATIVE_VOXEL_POINT_LIMIT', 1)
    monkeypatch.setattr(processing, 'POINT_BLOCK_SIZE', 2)
    cloud = make_cloud([[10, 3, 5], [10.2, 3, 5], [12, 3, 5], [10.4, 3, 5]],
                       [[1, 0, 0], [0, 1, 0], [0, 0, 1], [1, 0, 0]])

    result, metrics, removed = process_cloud(cloud, 'voxel', {'size': 1})

    np.testing.assert_allclose(result.points, [[10.2, 3, 5], [12, 3, 5]])
    np.testing.assert_allclose(result.colors, [[2 / 3, 1 / 3, 0], [0, 0, 1]])
    assert metrics['removed_count'] == 2
    assert removed is None


def test_bounded_voxel_rejects_an_overly_fine_grid(monkeypatch):
    monkeypatch.setattr(processing, 'NATIVE_VOXEL_POINT_LIMIT', 1)
    monkeypatch.setattr(processing, 'VOXEL_OUTPUT_LIMIT', 1)
    with pytest.raises(ValueError):
        process_cloud(make_cloud([[0, 0, 0], [2, 0, 0]]), 'voxel', {'size': 1})


def test_statistical_filter_returns_original_outlier_indices():
    points = [[i, j, 10] for i in range(4) for j in range(4)]
    points.insert(6, [100, 100, 100])

    result, metrics, removed = process_cloud(
        make_cloud(points), 'outliers', {'neighbors': 5, 'std_ratio': 1.5},
    )

    np.testing.assert_array_equal(removed, [6])
    np.testing.assert_array_equal(result.points, points[:6] + points[7:])
    assert metrics['output_count'] == 16


def test_overlap_retains_better_original_samples_and_protects_thin_surfaces():
    points = [[0, 0, 0], [.02, 0, .01], [2, 0, 0], [2, 0, .02], [4, 0, 0], [4, 0, .08],
              [6, 0, 0], [6, 0, 0], [8, 0, 0], [8, 0, 0]]
    normals = [[0, 0, 1]] * 10
    normals[3] = [0, 0, -1]
    normals[9] = [0, 0, 0]
    cloud = make_cloud(points, normals=normals)
    parameters = {
        'distance': .1, 'normal_angle_degrees': 15, 'max_normal_offset': .025,
        'source_ids': [0, 1, 0, 1, 0, 1, 0, 0, 0, 1], 'registration_verified': True,
        'quality': [1, 2, 1, 2, 1, 2, 1, 2, 1, 2],
    }

    result, metrics, removed = process_cloud(cloud, 'overlap', parameters)

    np.testing.assert_array_equal(removed, [0])
    np.testing.assert_array_equal(result.points, points[1:])
    assert metrics['protected_opposite_normal_count'] == 2
    assert metrics['protected_normal_offset_count'] == 2
    assert metrics['protected_invalid_normal_count'] == 2


def test_overlap_keeps_competing_samples_when_a_thin_surface_is_also_nearby():
    points = [[0, 0, 0], [.01, 0, 0], [.01, 0, .04]]
    normals = [[0, 0, 1], [0, 0, 1], [0, 0, -1]]
    result, _, removed = process_cloud(make_cloud(points, normals=normals), 'overlap', {
        'distance': .1, 'source_ids': [0, 1, 2], 'registration_verified': True,
    })

    assert not len(removed)
    np.testing.assert_array_equal(result.points, points)


@pytest.mark.parametrize(('operation', 'parameters'), [
    ('voxel', {'size': float('nan')}),
    ('outliers', {'neighbors': 3, 'std_ratio': 1}),
    ('outliers', {'neighbors': 2.7, 'std_ratio': 1}),
    ('overlap', {'distance': .1, 'source_ids': [0, 1], 'registration_verified': False}),
    ('overlap', {'distance': .1, 'source_ids': [0], 'registration_verified': True}),
    ('overlap', {'distance': .1, 'source_ids': [0, 1], 'registration_verified': True}),
])
def test_invalid_parameters_or_missing_required_provenance_raise(operation, parameters):
    with pytest.raises(ValueError):
        process_cloud(make_cloud([[0, 0, 0], [0, 0, 1]]), operation, parameters)


def test_nonfinite_coordinates_are_rejected_to_preserve_index_mapping():
    with pytest.raises(ValueError):
        process_cloud(make_cloud([[0, 0, 0], [0, 0, float('nan')]]), 'deduplicate', {})


def test_near_duplicate_preserves_perforated_plate_and_thin_wall():
    x, y = np.meshgrid(np.arange(15.), np.arange(15.))
    outside_hole = (x - 7)**2 + (y - 7)**2 > 9
    plate = np.column_stack([x[outside_hole], y[outside_hole], np.zeros(outside_hole.sum())])
    interior = (plate[:, 0] == 3) & (plate[:, 1] == 3)
    near = plate[interior] + [.018, .012, 0]
    source = np.vstack((plate, near, plate[0]))
    cloud, metrics, _ = process_cloud(make_cloud(source), "near_duplicates", {})
    np.testing.assert_array_equal(cloud.points, plate)
    assert (metrics["exact_removed"], metrics["near_removed"]) == (1, 1)
    wall = np.vstack((plate, plate + [0, 0, .02]))
    cloud, metrics, _ = process_cloud(make_cloud(wall), "near_duplicates", {})
    np.testing.assert_array_equal(cloud.points, wall)


def test_registered_density_reduces_shared_surface_but_preserves_unique_coverage():
    x, y = np.meshgrid(np.arange(11.) * .1, np.arange(11.) * .1)
    anchor = np.column_stack((x.ravel(), y.ravel(), np.zeros(x.size)))
    moving = np.column_stack((x.ravel() + .505, y.ravel() + .005, np.full(x.size, .009)))
    opposite = moving + [0, 0, .004]
    offset = moving + [0, 0, .04]
    points = np.vstack((anchor, moving, opposite, offset))
    normals = np.repeat([[0., 0., 1.], [0., 0., 1.], [0., 0., -1.], [0., 0., 1.]], len(anchor), axis=0)
    cloud = make_cloud(points, normals=normals)
    _, metrics, removed = process_cloud(cloud, "registered_density", {
        "source_ids": np.repeat([0, 1, 2, 3], len(anchor)),
        "registration_verified": True, "distance": .16, "max_normal_offset": .02,
    })
    supported = (moving[:, 0] < 1) & (moving[:, 1] < 1)
    np.testing.assert_array_equal(removed, len(anchor) + np.flatnonzero(supported))
    assert metrics["frame_overlap"][1]["removed_count"] == 50


def test_spacing_cleanup_respects_nominal_spacing_and_surface_direction():
    x, y = np.meshgrid(np.arange(15.) * .2, np.arange(15.) * .2)
    plane = np.column_stack((x.ravel(), y.ravel(), np.zeros(x.size)))
    added = plane[[35, 80, 120]] + [.035, .012, 0]
    points = np.vstack((plane, added))
    params = {"min_spacing": .2}
    result, metrics, removed = process_cloud(make_cloud(points), "spacing_cleanup", params)
    np.testing.assert_array_equal(removed, np.arange(len(plane), len(points)))
    np.testing.assert_array_equal(result.points, plane)
    assert metrics["nearest_spacing_quantiles"][1] == pytest.approx(.2)

    wall = np.vstack((plane, plane + [0, 0, .025]))
    result, metrics, _ = process_cloud(make_cloud(wall), "spacing_cleanup", params)
    np.testing.assert_array_equal(result.points, wall)
    assert metrics["distance_candidates"] == len(plane)
