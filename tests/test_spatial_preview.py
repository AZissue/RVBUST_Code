import unittest

import numpy as np

from src.project.geometry import PointCloud


class SpatialPreviewTest(unittest.TestCase):
    def test_visible_block_receives_budget_and_rgb_matches_source(self):
        from src.pointcloud.spatial_preview import SpatialPointIndex

        positions = np.array([(0, 0, 0), (1, 0, 0), (100, 0, 0), (101, 0, 0)], dtype=np.float32)
        colors = np.array([0xFF000011, 0xFF000022, 0xFF000033, 0xFF000044], dtype=np.uint32)
        cloud = PointCloud(positions, colors, SpatialPointIndex.build(positions))
        cache = {}
        preview = cloud.preview_for_view(2, np.eye(3), 4, (8, 8), (0, 0, 20, 20), cache=cache)
        np.testing.assert_array_equal(preview.positions, positions[:2])
        np.testing.assert_array_equal(preview.argb, colors[:2])
        self.assertEqual(len(cloud), 4)
        shifted = cloud.preview_for_view(2, np.eye(3), 4, (9, 8), (0, 0, 20, 20), cache=cache)
        self.assertIs(shifted, preview)
        shifted = cloud.preview_for_view(2, np.eye(3), 4, (-392, 8), (0, 0, 20, 20), cache=cache)
        np.testing.assert_array_equal(shifted.argb, colors[2:])

    def test_sparse_visible_block_is_retained_within_budget(self):
        from src.pointcloud.spatial_preview import SpatialPointIndex

        positions = np.array([(0, 0, 0)] * 25 + [(80, 0, 0)], dtype=np.float32)
        index = SpatialPointIndex.build(positions)
        blocks, priorities = index.visible_tiles(4, np.eye(3), 1, (10, 10), (0, 0, 100, 100))
        visible = index.sample_tiles(4, blocks, priorities)
        self.assertEqual(len(visible), 4)
        self.assertEqual(len(np.unique(visible)), 4)
        self.assertIn(25, visible)
        blocks, _ = index.visible_tiles(4, np.eye(3), 1, (-150, -150), (0, 0, 100, 100))
        self.assertEqual(len(blocks), 0)

    def test_offscreen_cloud_renders_a_transparent_frame(self):
        from src.pointcloud.spatial_preview import SpatialPointIndex
        from src.ui.geometry_render import render_geometry

        positions = np.array([(0, 0, 0), (1, 0, 0)], dtype=np.float32)
        cloud = PointCloud(positions, spatial_index=SpatialPointIndex.build(positions))
        image = render_geometry((), cloud, 300, 260, pan=(1000, 1000), point_limit=1)
        pixels = np.frombuffer(image.constBits(), dtype=np.uint32)
        self.assertFalse(pixels.any())

    def test_tiled_preview_distributes_samples_across_source_scan_phase(self):
        from src.pointcloud.spatial_preview import SpatialPointIndex

        positions = np.zeros((4096, 3), dtype=np.float32)
        index = SpatialPointIndex.build(positions)
        tiles = np.array([0])
        selected = index.sample_tiles(1024, tiles, None)
        np.testing.assert_array_equal(selected // 4, np.arange(1024))
        np.testing.assert_array_equal(selected, index.sample_tiles(1024, tiles, None))
        self.assertTrue((np.bincount(selected % 4, minlength=4) > 160).all())

    def test_fallback_preview_distributes_scan_phase_and_preserves_visible_colors(self):
        from src.project.geometry import PointVisibility

        source_ids = np.arange(8192)
        positions = np.column_stack((source_ids, source_ids % 4, np.zeros(len(source_ids))))
        cloud = PointCloud(positions, 0xFF000000 | source_ids.astype(np.uint32))
        sparse_indices = source_ids[1::2]
        mask = source_ids % 2 == 1
        for visibility in (None, PointVisibility(mask, 4096), PointVisibility(mask, 4096, sparse_indices)):
            with self.subTest(visibility=visibility is not None, sparse=visibility is not None
                              and visibility.sparse_indices is not None):
                limit = 2048 if visibility is None else 1024
                preview = cloud.sampled(limit, visibility=visibility)
                selected = preview.positions[:, 0].astype(int)
                ranks = selected if visibility is None else selected // 2
                np.testing.assert_array_equal(ranks // 4, np.arange(limit))
                np.testing.assert_array_equal(preview.argb, cloud.argb[selected])
                np.testing.assert_array_equal(preview.positions, cloud.sampled(limit, visibility=visibility).positions)
                if visibility is not None:
                    self.assertTrue(mask[selected].all())
                self.assertTrue((np.bincount(ranks % 4, minlength=4) > limit * 0.15).all())
