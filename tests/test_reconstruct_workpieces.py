import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import open3d as o3d

from scripts.reconstruct_test_workpieces import export_workpiece, read_binary_stl, validate_stl_roundtrip


class ReconstructWorkpiecesTest(unittest.TestCase):
    def test_export_workpiece_roundtrip_preserves_coordinates_and_source(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "合成带孔工件.ply"
            points = np.array([
                (x, y, 10.0)
                for x in range(-5, 6)
                for y in range(-5, 6)
                if x * x + y * y >= 4
            ], dtype=np.float64)
            cloud = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(points))
            self.assertTrue(o3d.io.write_point_cloud(str(source), cloud))
            source_hash = hashlib.sha256(source.read_bytes()).hexdigest()

            record = export_workpiece(source, root / "输出")

            self.assertEqual(source_hash, hashlib.sha256(source.read_bytes()).hexdigest())
            stl = Path(record["output_stl"])
            self.assertTrue(stl.is_file())
            self.assertTrue(Path(record["preview"]).is_file())
            self.assertTrue(Path(record["quality_json"]).is_file())
            self.assertTrue(record["validation"]["passed"])
            self.assertEqual(record["method"], "bpa")
            np.testing.assert_array_equal(record["bounds"]["min"], points.min(axis=0))
            np.testing.assert_array_equal(record["bounds"]["max"], points.max(axis=0))
            self.assertEqual(record["units_assumed"], "mm")
            quality = json.loads(Path(record["quality_json"]).read_text(encoding="utf-8"))
            self.assertEqual(quality["source_sha256"], source_hash)
            self.assertGreater(quality["metrics"]["triangles"], 0)

            mesh = read_binary_stl(stl)
            self.assertEqual(record["validation"]["triangles"], len(mesh.triangles))
            self.assertEqual(record["validation"]["vertices"], len(mesh.vertices))

    def test_validation_rejects_internal_coordinate_and_topology_corruption(self):
        with TemporaryDirectory() as directory:
            stl = Path(directory) / "square.stl"
            mesh = o3d.geometry.TriangleMesh(
                o3d.utility.Vector3dVector(np.array([
                    [-1, -1, 0], [0, -1, 0], [0, 0, 0], [-1, 0, 0], [0, 0, 1],
                ], dtype=np.float64)),
                o3d.utility.Vector3iVector(np.array([[0, 1, 2], [0, 2, 3], [1, 2, 4]], dtype=np.int32)),
            )
            mesh.compute_triangle_normals()
            self.assertTrue(o3d.io.write_triangle_mesh(str(stl), mesh, write_ascii=False))
            self.assertTrue(validate_stl_roundtrip(mesh, stl)["passed"])

            moved = o3d.geometry.TriangleMesh(mesh)
            moved.vertices[2][2] += 0.5
            with self.assertRaisesRegex(ValueError, "坐标或三角面连接"):
                validate_stl_roundtrip(moved, stl)

            reconnected = o3d.geometry.TriangleMesh(mesh)
            reconnected.triangles[0][1], reconnected.triangles[0][2] = (
                reconnected.triangles[0][2], reconnected.triangles[0][1],
            )
            with self.assertRaisesRegex(ValueError, "坐标或三角面连接"):
                validate_stl_roundtrip(reconnected, stl)


if __name__ == "__main__":
    unittest.main()
