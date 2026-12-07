import numpy as np
import open3d as o3d
import pytest

from src.pointcloud.processing import process_cloud


def cloud_with_layers():
    xy = np.stack(np.meshgrid(np.arange(15) * .18, np.arange(15) * .18), axis=-1).reshape(-1, 2)
    xyz = np.vstack((np.column_stack((xy, np.zeros(len(xy)))), np.column_stack((xy, np.full(len(xy), .083)))))
    cloud = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(xyz))
    cloud.colors = o3d.utility.Vector3dVector(np.column_stack((xyz[:, 2] > 0, xyz[:, 2] == 0, np.zeros(len(xyz)))))
    return cloud, xyz


def test_local_selection_keeps_original_coordinates_and_colors():
    cloud, xyz = cloud_with_layers()
    result, quality, removed = process_cloud(cloud, "ghost_cleanup", {"max_gap": .12, "keep_layer": "positive", "roi": True})
    assert quality["ghost_regions"] == 1
    assert quality["ghost_gap"] == pytest.approx(.083)
    assert (xyz[removed, 2] == 0).all()
    np.testing.assert_array_equal(np.asarray(result.points), np.delete(xyz, removed, axis=0))
    np.testing.assert_array_equal(np.asarray(result.colors), np.delete(np.asarray(cloud.colors), removed, axis=0))


def test_unverified_cloud_requires_local_selection():
    cloud, _ = cloud_with_layers()
    with pytest.raises(ValueError, match="裁剪"):
        process_cloud(cloud, "ghost_cleanup", {"max_gap": .12, "keep_layer": "positive"})


def test_adjacent_step_has_no_overlapping_support():
    cloud, xyz = cloud_with_layers()
    selected = (xyz[:, 0] < 1.35) == (xyz[:, 2] == 0)
    source = cloud.select_by_index(np.flatnonzero(selected))
    _, _, removed = process_cloud(source, "ghost_cleanup", {"max_gap": .12, "keep_layer": "positive", "roi": True})
    assert not len(removed)


def test_cancel_prevents_a_candidate():
    cloud, _ = cloud_with_layers()
    with pytest.raises(ValueError, match="已取消"):
        process_cloud(cloud, "ghost_cleanup",
                      {"max_gap": .12, "keep_layer": "positive", "roi": True, "cancel": lambda: True})


def test_auto_retains_opposite_faces_and_favors_two_independent_frames():
    cloud, xyz = cloud_with_layers()
    half = len(xyz) // 2
    labels = np.r_[np.full(half, 9), np.arange(half) % 2]
    normals = np.broadcast_to([0., 0., 1.], xyz.shape).copy()
    opts = dict(max_gap=.12, keep_layer="auto", source_ids=labels, registration_verified=True, source_normals=normals, roi=True)
    _, _, removed = process_cloud(cloud, "ghost_cleanup", opts)
    assert len(removed) and (xyz[removed, 2] == 0).all()
    _, _, global_removed = process_cloud(cloud, "ghost_cleanup", {**opts, "roi": False})
    assert len(global_removed) and (xyz[global_removed, 2] == 0).all()
    normals[:half, 2] = -1
    _, _, removed = process_cloud(cloud, "ghost_cleanup", opts)
    assert not len(removed)
