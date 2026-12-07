import numpy as np
import open3d as o3d
import pytest


def _sphere():
    index = np.arange(600)
    z = 1 - (index + 0.5) * 2 / len(index)
    theta = index * np.pi * (3 - np.sqrt(5))
    radius = np.sqrt(1 - z * z)
    points = np.column_stack((radius * np.cos(theta), radius * np.sin(theta), z))
    return o3d.geometry.PointCloud(o3d.utility.Vector3dVector(points * 0.05 + [10, 20, 30]))


def _open_boxes():
    mesh = o3d.geometry.TriangleMesh.create_box(0.04, 0.03, 0.02)
    mesh.remove_triangles_by_index([8, 9])
    return mesh + o3d.geometry.TriangleMesh(mesh).translate([0.10, 0, 0])


def test_full_resolution_working_cloud_above_old_limit():
    from src.reconstruction.mesh_processing import _spacing_distances, _working_cloud

    indices = np.arange(200_001)
    xyz = np.column_stack((indices % 500, indices // 500, np.zeros(len(indices))))
    cloud = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(xyz))
    working, origin, invalid, duplicates = _working_cloud(cloud, 0)
    assert len(working.points) == len(xyz)
    assert invalid == duplicates == 0
    np.testing.assert_allclose(np.asarray(working.points) + origin, xyz)
    distances = _spacing_distances(working)
    assert 0 < len(distances) < len(xyz)
    np.testing.assert_allclose(distances, 1)


def test_large_reconstruction_keeps_mesh_and_skips_costly_diagnostics(monkeypatch):
    from src.reconstruction import mesh_processing

    monkeypatch.setattr(mesh_processing, "_MAX_MESH_TRIANGLES", 10)
    mesh, quality = mesh_processing.reconstruct_mesh(_sphere(), {"method": "bpa"})
    assert quality["triangles"] == len(mesh.triangles) > 10
    assert quality["diagnostics_skipped"]
    edited, edit_quality = mesh_processing.edit_mesh(mesh, "doctor", {})
    assert edit_quality["triangles"] == len(edited.triangles) > 10
    assert edit_quality["diagnostics_skipped"]
    assert mesh_processing.mesh_boundary_view(edited, session=True)[1].shape[1] == 2


def test_large_interaction_preview_retains_continuous_faces(monkeypatch):
    from src.project import geometry

    mesh = o3d.geometry.TriangleMesh.create_box().subdivide_midpoint(5)
    mesh.compute_triangle_normals()
    monkeypatch.setattr(geometry, "INTERACTION_DECIMATION_LIMIT", 512)
    preview = geometry.mesh_for_interaction(mesh)
    edges = np.sort(preview.triangles[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2), axis=1)
    _, counts = np.unique(edges, axis=0, return_counts=True)
    assert np.all(counts == 2)


def test_large_preview_preserves_separated_thin_layers(monkeypatch):
    from src.project import geometry

    layer = o3d.geometry.TriangleMesh(
        o3d.utility.Vector3dVector([[0., 0., 0.], [10., 0., 0.], [0., 10., 0.]]),
        o3d.utility.Vector3iVector([[0, 1, 2]]),
    )
    mesh = layer + o3d.geometry.TriangleMesh(layer).translate((0, 0, .01))
    mesh.compute_triangle_normals()
    monkeypatch.setattr(geometry, "INTERACTION_DECIMATION_LIMIT", 1)
    preview = geometry.mesh_for_interaction(mesh)
    heights = preview.vertices[preview.triangles, 2]
    np.testing.assert_allclose(np.sort(heights[:, 0]), [0., .11])
    assert np.all(np.ptp(heights, axis=1) == 0)


def test_large_mesh_preview_does_not_modify_output(monkeypatch):
    from src.project import geometry

    mesh = _open_boxes()
    mesh.vertices = o3d.utility.Vector3dVector(
        np.vstack((np.asarray(mesh.vertices), np.asarray(mesh.vertices)[0]))
    )
    mesh.compute_triangle_normals()
    vertices = np.asarray(mesh.vertices).copy()
    triangles = np.asarray(mesh.triangles).copy()
    normals = np.asarray(mesh.triangle_normals).copy()
    monkeypatch.setattr(geometry, "INTERACTION_TRIANGLES", 4)
    monkeypatch.setattr(geometry, "INTERACTION_DECIMATION_LIMIT", 100)

    preview = geometry.mesh_for_interaction(mesh)

    assert 0 < len(preview.triangles) <= 4
    np.testing.assert_array_equal(mesh.vertices, vertices)
    np.testing.assert_array_equal(mesh.triangles, triangles)


def test_bpa_preserves_metric_coordinate_frame():
    from src.reconstruction.mesh_processing import reconstruct_mesh

    cloud = _sphere()
    mesh, quality = reconstruct_mesh(cloud, {"method": "bpa"})

    assert len(mesh.triangles) > 500
    assert mesh.get_center() == pytest.approx([10, 20, 30], abs=0.002)
    assert mesh.get_max_bound() - mesh.get_min_bound() == pytest.approx([0.1] * 3, abs=0.002)
    assert quality["deviation_p95"] < 0.002
    assert not cloud.has_normals()


def test_reconstruction_reports_native_orientation_failure_and_honors_cancel(monkeypatch):
    from src.reconstruction.mesh_processing import ReconstructionCancelled, reconstruct_mesh

    stages = []

    def fail_orientation(*args):
        raise RuntimeError("native qhull failure")

    monkeypatch.setattr(o3d.geometry.PointCloud, "orient_normals_consistent_tangent_plane", fail_orientation)
    with pytest.raises(ValueError, match="统一法线方向.*600.*native qhull failure"):
        reconstruct_mesh(_sphere(), {"method": "bpa"}, report=stages.append)
    assert any("600" in message and "局部法线" in message for message in stages)
    assert not any("生成网格" in message for message in stages)

    stages.clear()
    with pytest.raises(ReconstructionCancelled):
        reconstruct_mesh(_sphere(), {}, report=stages.append, cancelled=lambda: bool(stages))
    assert len(stages) == 1 and "工作点" in stages[0]


def test_bpa_preserves_a_planar_opening_wider_than_its_ball_diameters():
    from src.reconstruction.mesh_processing import list_mesh_boundaries, reconstruct_mesh

    x, y = np.meshgrid(np.arange(-12, 13), np.arange(-12, 13))
    points = np.column_stack((x.ravel(), y.ravel(), np.zeros(x.size))) * 0.002
    points = points[np.max(np.abs(points), axis=1) >= 0.010]
    cloud = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(points))

    mesh, quality = reconstruct_mesh(cloud, {"method": "bpa"})
    boundaries = list_mesh_boundaries(mesh)

    assert quality["components"] == 1
    assert len(boundaries) == 2
    assert all(boundary["closed"] for boundary in boundaries)
    assert min(boundary["diameter"] for boundary in boundaries) == pytest.approx(0.023, abs=0.002)


def test_poisson_density_tracks_remaining_vertices_after_trim():
    from src.reconstruction.mesh_processing import reconstruct_mesh

    mesh, quality = reconstruct_mesh(_sphere(), {"method": "poisson", "depth": 5, "density_quantile": 0.1})

    assert quality["density_removed_vertices"] > 0
    assert len(mesh.vertices) == len(quality["vertex_density"])
    assert quality["vertex_density"].min() >= quality["density_cutoff"]


def test_fill_requires_an_explicit_boundary_and_changes_only_its_faces():
    from src.reconstruction.mesh_processing import edit_mesh, list_mesh_boundaries

    mesh = _open_boxes()
    boundaries = list_mesh_boundaries(mesh)
    assert len(boundaries) == 2
    assert all(boundary["edge_count"] == 4 and boundary["closed"] for boundary in boundaries)
    with pytest.raises(ValueError):
        edit_mesh(mesh, "fill", {})
    with pytest.raises(ValueError):
        edit_mesh(mesh, "fill", {"boundary_id": 1, "max_diameter": 0.01})

    result, quality = edit_mesh(mesh, "fill", {"boundary_id": 1, "max_diameter": 0.1})

    assert len(result.triangles) == len(mesh.triangles) + 2
    assert np.asarray(result.triangles)[-2:].max() < 8
    assert quality["boundary_edges"] == 4
    assert len(list_mesh_boundaries(mesh)) == 2


def test_fragment_removal_keeps_qualifying_component_and_source():
    from src.reconstruction.mesh_processing import edit_mesh

    main = o3d.geometry.TriangleMesh.create_box()
    small = o3d.geometry.TriangleMesh.create_tetrahedron().translate([5, 0, 0])
    mesh = main + small

    result, quality = edit_mesh(mesh, "fragments", {"min_triangles": 5})

    assert len(mesh.triangles) == 16
    assert len(result.triangles) == 12
    assert quality["components"] == 1
    assert quality["watertight"] is True


def test_fill_rejects_a_cap_that_would_duplicate_an_existing_triangle():
    from src.reconstruction.mesh_processing import edit_mesh

    mesh = o3d.geometry.TriangleMesh(
        o3d.utility.Vector3dVector([[0, 0, 0], [0.01, 0, 0], [0, 0.01, 0]]),
        o3d.utility.Vector3iVector([[0, 1, 2]]),
    )
    with pytest.raises(ValueError):
        edit_mesh(mesh, "fill", {"boundary_id": 1, "max_diameter": 0.05})


def test_doctor_removes_reversed_duplicate_faces_and_zero_area_faces():
    from src.reconstruction.mesh_processing import edit_mesh

    mesh = o3d.geometry.TriangleMesh.create_box()
    triangles = np.asarray(mesh.triangles)
    mesh.triangles = o3d.utility.Vector3iVector(np.vstack((triangles, triangles[0, ::-1], [0, 0, 1])))

    result, quality = edit_mesh(mesh, "doctor", {})

    assert quality["removed_triangles"] == 2
    assert quality["watertight"] is True
    assert len(result.triangles) == 12
    assert len(mesh.triangles) == 14


def test_smoothing_keeps_unused_vertices_finite_and_preserves_face_indices():
    from src.reconstruction.mesh_processing import edit_mesh

    mesh = o3d.geometry.TriangleMesh.create_box()
    vertices = np.vstack([np.asarray(mesh.vertices), [10., 20., 30.]])
    mesh.vertices = o3d.utility.Vector3dVector(vertices)
    smoothed, _ = edit_mesh(mesh, "smooth", {"iterations": 2})
    np.testing.assert_array_equal(np.asarray(smoothed.vertices)[-1], vertices[-1])
    np.testing.assert_array_equal(smoothed.triangles, mesh.triangles)


def test_smoothing_retains_faces_while_simplification_reduces_them():
    from src.reconstruction.mesh_processing import edit_mesh

    mesh = o3d.geometry.TriangleMesh.create_sphere(radius=0.04, resolution=10)
    before = np.array(mesh.vertices)
    smoothed, _ = edit_mesh(mesh, "smooth", {"iterations": 2})
    simplified, _ = edit_mesh(mesh, "simplify", {"target_triangles": 40})

    np.testing.assert_array_equal(smoothed.triangles, mesh.triangles)
    assert not np.allclose(smoothed.vertices, before)
    assert len(simplified.triangles) == 40
    np.testing.assert_array_equal(mesh.vertices, before)

def test_interaction_preset_accepts_target_above_existing_mesh():
    from src.reconstruction.mesh_processing import edit_mesh

    mesh = o3d.geometry.TriangleMesh.create_box().translate([12, 3, -4])
    result, metrics = edit_mesh(mesh, "simplify", {"target_triangles": 1600, "interaction_preset": True})
    assert metrics["triangles"] == 12
    np.testing.assert_array_equal(result.vertices, mesh.vertices)
    np.testing.assert_array_equal(result.triangles, mesh.triangles)


@pytest.mark.parametrize("raycast", [False, True])
def test_boundary_picker_uses_visible_edges_and_open_interiors(monkeypatch, raycast):
    from src.ui.mesh_boundary_view import BoundaryView

    if raycast:
        monkeypatch.setattr(BoundaryView, "RAYCAST_THRESHOLD", 0)

    # Two overlapping openings, with the rear one hidden by a foreground face.
    projected = np.array([
        [10, 10, 0], [30, 10, 0], [30, 30, 0], [10, 30, 0],
        [8, 8, 1], [35, 8, 1], [35, 35, 1], [8, 35, 1],
        [0, 0, 2], [40, 0, 2], [40, 40, 2], [0, 40, 2],
    ])
    loops = {1: [0, 1, 2, 3], 2: [4, 5, 6, 7]}
    edges = np.array([[i, (i // 4) * 4 + (i + 1) % 4] for i in range(8)])
    ids = np.repeat([1, 2], 4)
    assert BoundaryView(projected, [], edges, ids, loops, 50, 50).pick((20, 20)) is None
    assert BoundaryView(projected, [], edges, ids, {1: loops[1]}, 50, 50).pick((20, 20)) == 1
    covered = BoundaryView(projected, [[8, 9, 10], [8, 10, 11]], edges, ids, loops, 50, 50)
    assert covered.pick((10, 10)) is None
    assert not len(covered.visible_segments)


def test_large_mesh_fill_checks_intersections_with_added_faces(monkeypatch):
    from src.reconstruction import mesh_processing

    mesh = _open_boxes()
    points = np.asarray(mesh.vertices)
    boundary = mesh_processing._boundaries(mesh)[0][0][1]
    perimeter = points[boundary]
    center = perimeter.mean(axis=0)
    offset = (perimeter[0] - center) * 0.15
    # Separate triangle lying in the center of the proposed cap.
    patch = o3d.geometry.TriangleMesh(
        o3d.utility.Vector3dVector([center + offset, center - offset, center + (perimeter[1] - center) * 0.15]),
        o3d.utility.Vector3iVector([[0, 1, 2]]),
    )
    monkeypatch.setattr(mesh_processing, "_SELF_INTERSECTION_LIMIT", 1)
    with pytest.raises(ValueError, match="相交|重叠"):
        mesh_processing.edit_mesh(mesh + patch, "fill", {"boundary_id": 1, "max_diameter": 0.1})


def test_planar_fill_rejects_a_warped_boundary():
    from src.reconstruction import mesh_processing

    mesh = _open_boxes()
    boundary = mesh_processing._boundaries(mesh)[0][0][1]
    vertices = np.asarray(mesh.vertices)
    normal_axis = np.argmin(np.ptp(vertices[boundary], axis=0))
    vertices[boundary[::2], normal_axis] += 0.02
    before = np.asarray(mesh.triangles).copy()
    with pytest.raises(ValueError, match="偏离平面"):
        mesh_processing.edit_mesh(mesh, "fill", {"boundary_id": 1, "max_diameter": 0.1})
    np.testing.assert_array_equal(mesh.triangles, before)


def test_bpa_batch_fills_supported_small_loops_only(tmp_path):
    from src.reconstruction.mesh_small_holes import fill_supported_small_holes
    from src.reconstruction.mesh_processing import _edge_counts

    n = 27
    vertices = np.asarray([(i * .25, j * .25, 0) for j in range(n) for i in range(n)])
    holes = {(5, 5): 2, (13, 13): 2, (20, 20): 2, (5, 16): 4}
    triangles = []
    for j in range(n - 1):
        for i in range(n - 1):
            if any(a <= i < a + size and b <= j < b + size for (a, b), size in holes.items()):
                continue
            k = j * n + i
            triangles.extend(((k, k + 1, k + n + 1), (k, k + n + 1, k + n)))
    triangles = np.asarray(triangles)
    used = np.unique(triangles)
    scan = [vertices[used]]
    for a, b in [(5, 5), (13, 13)]:
        scan.append(np.asarray([((a + x) * .25, (b + y) * .25, 0)
                                for x in (.3, .8, 1.3, 1.7) for y in (.3, .8, 1.3, 1.7)]))
    mesh = o3d.geometry.TriangleMesh(o3d.utility.Vector3dVector(vertices), o3d.utility.Vector3iVector(triangles))
    result, report = fill_supported_small_holes(mesh, np.concatenate(scan), millimeters_per_unit=1.0,
                                                cancelled=lambda: False)
    assert report["filled"] == 2
    assert report["patch_start"] == len(triangles)
    assert report["skipped"]["测点支撑不足"] == 1
    assert len(_edge_counts(triangles)[0]) - len(_edge_counts(np.asarray(result.triangles))[0]) == 16
    np.testing.assert_array_equal(result.vertices, vertices)
    np.testing.assert_array_equal(np.asarray(result.triangles)[:len(triangles)], triangles)
    np.testing.assert_array_equal(mesh.triangles, triangles)

    from src.project.derived_geometry import write_metric_geometry
    from src.reconstruction.mesh_support import file_identity

    points = np.concatenate(scan)
    parent = tmp_path / "geometry.ply"
    write_metric_geometry(parent, o3d.geometry.PointCloud(o3d.utility.Vector3dVector(points)), "point_cloud")
    reference = {"path": str(parent), "source_id": "data/derived/parent/geometry.ply",
                 "count": len(points), "identity": file_identity(parent.stat())}
    with_parent, evidence = fill_supported_small_holes(mesh, scan[0], millimeters_per_unit=1.0,
                                                       upstream=reference)
    assert evidence["filled"] == 2
    assert evidence["evidence"]["source_id"] == reference["source_id"]
    np.testing.assert_array_equal(with_parent.triangles, result.triangles)
    parent.unlink()
    unchanged, fallback = fill_supported_small_holes(mesh, scan[0], millimeters_per_unit=1.0,
                                                       upstream=reference)
    assert fallback["filled"] == 0 and fallback["evidence"]["fallback"]
    np.testing.assert_array_equal(unchanged.triangles, triangles)

    from src.reconstruction.mesh_processing import ReconstructionCancelled

    with pytest.raises(ReconstructionCancelled):
        fill_supported_small_holes(mesh, np.concatenate(scan), millimeters_per_unit=1.0, cancelled=lambda: True)
    np.testing.assert_array_equal(mesh.triangles, triangles)


def test_planar_regions_reduce_flat_faces_and_preserve_hole_and_step():
    from src.reconstruction.mesh_processing import _edge_counts
    from src.reconstruction.mesh_planar_regions import remesh_planar_regions

    n = 16
    vertices = np.asarray([(i * .25, j * .25, 0.) for j in range(n) for i in range(n)])
    triangles = []
    for j in range(n - 1):
        for i in range(n - 1):
            if 6 <= i < 9 and 6 <= j < 9 or 11 <= i and j in (2, 3):
                continue
            a = j * n + i
            triangles.extend(((a, a + 1, a + n + 1), (a, a + n + 1, a + n)))
    vertices = np.vstack((vertices, vertices[:n] + [0, 0, .2]))
    wall = [(i, n*n+i, n*n+i+1) for i in range(n-1)]
    wall += [(i, n*n+i+1, i+1) for i in range(n-1)]
    triangles = np.asarray(triangles + wall)
    mesh = o3d.geometry.TriangleMesh(o3d.utility.Vector3dVector(vertices), o3d.utility.Vector3iVector(triangles))
    reduced, stats = remesh_planar_regions(mesh, spacing=.25, millimeters_per_unit=1.0)
    assert len(reduced.triangles) < len(triangles) / 2
    assert stats["regions"] >= 1
    np.testing.assert_array_equal(reduced.vertices, vertices)
    faces = np.asarray(reduced.triangles)
    np.testing.assert_array_equal(_edge_counts(faces)[0], _edge_counts(triangles)[0])
    assert {(i, i+1) for i in range(n-1)} <= {
        tuple(sorted((a, b))) for face in faces for a, b in zip(face, np.roll(face, -1))
    }


@pytest.mark.parametrize("curvature", ["cylinder", "sphere"])
def test_adaptive_curved_patch_improves_known_surface(curvature):
    from src.reconstruction.mesh_processing import fill_mesh_patch, list_mesh_boundaries

    step = 0.2
    points = []
    for j in range(-5, 6):
        for i in range(-5, 6):
            x, y = i * step, j * step
            r2 = x*x + (y*y if curvature == "sphere" else 0)
            points.append((x, y, 2 - np.sqrt(4 - r2)))
    faces = []
    for j in range(10):
        for i in range(10):
            if 3 <= i < 7 and 3 <= j < 7:
                continue
            a = j * 11 + i
            faces.extend([(a, a + 1, a + 12), (a, a + 12, a + 11)])
    mesh = o3d.geometry.TriangleMesh(o3d.utility.Vector3dVector(points), o3d.utility.Vector3iVector(faces))
    hole = min(list_mesh_boundaries(mesh), key=lambda item: item["diameter"])
    flat, _ = fill_mesh_patch(mesh, hole["id"], "planar")
    curved, info = fill_mesh_patch(mesh, hole["id"], "curved")
    assert info["mode"] == "curved"
    np.testing.assert_array_equal(np.asarray(curved.vertices)[:len(points)], points)
    np.testing.assert_array_equal(np.asarray(curved.triangles)[:len(faces)], faces)

    def error(patched):
        v = np.asarray(patched.vertices)[np.asarray(patched.triangles)[len(faces):]].mean(axis=1)
        r2 = v[:, 0]**2 + (v[:, 1]**2 if curvature == "sphere" else 0)
        return np.quantile(abs(v[:, 2] - (2 - np.sqrt(4 - r2))), .95)

    assert error(curved) < error(flat) * 0.7

    def seam_angle(patched):
        patched.compute_triangle_normals()
        triangles = np.asarray(patched.triangles)
        normals = np.asarray(patched.triangle_normals)
        loop = info["boundary_vertices"]
        angles = []
        for a, b in zip(loop, loop[1:] + loop[:1]):
            owners = np.flatnonzero((triangles == a).any(axis=1) & (triangles == b).any(axis=1))
            assert len(owners) == 2
            angles.append(np.arccos(np.clip(normals[owners[0]] @ normals[owners[1]], -1, 1)))
        return np.median(angles)

    assert seam_angle(curved) < seam_angle(flat)

    layer = o3d.geometry.TriangleMesh(
        o3d.utility.Vector3dVector([[-.1, -.1, .075], [.1, -.1, .075], [0, .1, .075]]),
        o3d.utility.Vector3iVector([[0, 1, 2]]),
    )
    with pytest.raises(ValueError, match="另一层"):
        fill_mesh_patch(mesh + layer, hole["id"], "curved")
