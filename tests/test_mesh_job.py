from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic

import numpy as np
import pytest

from src.project.geometry import Asset
from src.reconstruction import mesh_job
from src.reconstruction.mesh_processing import ReconstructionCancelled


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job Objects")
def test_mesh_edit_worker_uses_full_source_and_preserves_file(tmp_path):
    import open3d as o3d

    path = tmp_path / "mesh.ply"
    source = o3d.geometry.TriangleMesh.create_box().subdivide_midpoint(4)
    assert o3d.io.write_triangle_mesh(str(path), source)
    original = path.read_bytes()
    asset = Asset("model", path, "box")
    result, metrics = mesh_job.run_mesh_edit_job(
        asset, "simplify", {"target_triangles": 100}, report=None, cancel=Event())
    assert metrics["input_triangles"] == len(source.triangles)
    assert 0 < len(result.triangles) <= 100
    assert path.read_bytes() == original


def test_mesh_edit_budget_applies_before_ply_is_loaded(tmp_path, monkeypatch):
    path = tmp_path / "large.ply"
    path.write_text("ply\nformat binary_little_endian 1.0\nelement vertex 3000000\n"
                    "element face 6000000\nend_header\n")
    monkeypatch.setattr(mesh_job, "_memory_headroom", lambda: (5 * 1024**3, 5 * 1024**3))
    monkeypatch.setattr(mesh_job.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected worker"))
    with pytest.raises(mesh_job.MeshProtectionError, match="6,000,000"):
        mesh_job.run_mesh_edit_job(Asset("model", path, "large"), "smooth", {"iterations": 30},
                                   report=None, cancel=Event())


def test_large_original_is_rejected_before_worker_starts(tmp_path, monkeypatch):
    path = tmp_path / "large.ply"
    path.write_text("ply\nformat binary_little_endian 1.0\nelement vertex 30557640\nend_header\n")
    monkeypatch.setattr(mesh_job.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected worker"))
    with pytest.raises(mesh_job.MeshProtectionError, match="30,557,640"):
        mesh_job.run_mesh_job(Asset("point_cloud", path, "large"), {}, None,
                              report=None, cancel=Event())


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job Objects")
def test_job_rejects_commit_above_limit():
    from src.core.windows_job import WindowsJob

    code = ("import sys; sys.stdin.buffer.read(1); "
            "data = bytearray(512 * 1024**2)")
    with WindowsJob(128 * 1024**2) as job, subprocess.Popen(
        [sys.executable, "-S", "-c", code], stdin=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        job.assign(process.pid)
        _, errors = process.communicate(b"x", timeout=5)
        assert process.returncode != 0
        assert b"WinError" in errors or b"MemoryError" in errors
        assert job.peak_commit() > 0


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job Objects")
@pytest.mark.parametrize("attempt", range(5))
def test_blocked_worker_cancel_cleans_temp_directory(tmp_path, monkeypatch, attempt):
    path = tmp_path / "small.ply"
    path.write_text("ply\nformat ascii 1.0\nelement vertex 10\nend_header\n")
    monkeypatch.setattr(mesh_job, "_memory_headroom", lambda: (12 * 1024**3, 12 * 1024**3))
    monkeypatch.setattr(mesh_job, "_WORKER_BOOTSTRAP",
                        "import sys,time; sys.stdin.buffer.read(1); "
                        "print('METRIX_STAGE \"blocked\"', flush=True); time.sleep(30)")
    folders = []
    original = mesh_job.TemporaryDirectory

    def record_directory(**kwargs):
        directory = original(dir=tmp_path, **kwargs)
        folders.append(Path(directory.name))
        return directory

    monkeypatch.setattr(mesh_job, "TemporaryDirectory", record_directory)
    cancel = Event()
    clicks = []

    def request_cancel(stage):
        if stage == "blocked":
            clicks.append(monotonic())
            cancel.set()

    with pytest.raises(ReconstructionCancelled):
        mesh_job.run_mesh_job(Asset("point_cloud", path, "small"), {}, None,
                              report=request_cancel, cancel=cancel)
    assert len(clicks) == 1
    elapsed = monotonic() - clicks[0]
    print(f"cancel {attempt + 1}: {elapsed:.3f} s")
    assert elapsed < 2
    assert folders and not folders[0].exists()


def test_result_metadata_rejects_before_numpy_load(tmp_path, monkeypatch):
    np.savez(tmp_path / "mesh.npz", vertices=np.zeros((1024, 3)), triangles=np.zeros((2, 3), dtype="i4"),
             vertex_colors=np.zeros((0, 3)), vertex_normals=np.zeros((0, 3)),
             triangle_normals=np.zeros((0, 3)))
    (tmp_path / "metrics.json").write_text("{}")
    monkeypatch.setattr(mesh_job, "_memory_headroom", lambda: (0, 0))
    monkeypatch.setattr(np, "load", lambda *a, **kw: pytest.fail("unexpected array unpack"))
    with pytest.raises(mesh_job.MeshProtectionError, match="结果"):
        mesh_job._read_result(tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job Objects")
def test_memory_pressure_stops_worker_and_reports_stage(tmp_path, monkeypatch):
    path = tmp_path / "small.ply"
    path.write_text("ply\nformat ascii 1.0\nelement vertex 10\nend_header\n")
    headroom = (12 * 1024**3, 12 * 1024**3)
    monkeypatch.setattr(mesh_job, "_memory_headroom", lambda: headroom)
    monkeypatch.setattr(mesh_job, "_WORKER_BOOTSTRAP",
                        "import sys,time; sys.stdin.buffer.read(1); "
                        "print('METRIX_STAGE \"native stage\"', flush=True); time.sleep(30)")

    def on_progress(stage):
        nonlocal headroom
        if stage == "native stage":
            headroom = (1024**3, 12 * 1024**3)

    with pytest.raises(mesh_job.MeshProtectionError, match="native stage"):
        mesh_job.run_mesh_job(Asset("point_cloud", path, "small"), {}, None,
                              report=on_progress, cancel=Event())


def test_result_rejects_partial_archive(tmp_path):
    (tmp_path / "mesh.npz").write_bytes(b"partial")
    with pytest.raises(ValueError, match="读取网格结果失败"):
        mesh_job._read_result(tmp_path)


def test_result_rejects_forged_array_length(tmp_path):
    from zipfile import ZipFile

    with ZipFile(tmp_path / "mesh.npz", "w") as archive, archive.open("vertices.npy", "w") as stream:
        np.lib.format.write_array_header_1_0(
            stream, {"descr": "<f8", "fortran_order": False, "shape": (100_000_000, 3)}
        )
    with pytest.raises(ValueError, match="结果数组长度无效"):
        mesh_job._read_result(tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job Objects")
def test_poisson_worker_matches_direct_mesh_and_can_publish(tmp_path):
    import open3d as o3d

    from src.project.derived_geometry import DerivedGeometryStore, display_geometry, load_metric_geometry, write_metric_geometry
    from src.project.library import ProjectLibrary
    from src.reconstruction.mesh_processing import reconstruct_mesh

    rng = np.random.default_rng(1)
    points = rng.normal(size=(1500, 3))
    points /= np.linalg.norm(points, axis=1, keepdims=True)
    points *= (1 + rng.uniform(-0.01, 0.01, len(points)))[:, None]
    cloud = o3d.geometry.PointCloud(o3d.utility.Vector3dVector(points))
    path = tmp_path / "sphere.ply"
    write_metric_geometry(path, cloud, "point_cloud")
    project, _ = ProjectLibrary(tmp_path / "projects").import_asset(path, "point_cloud")
    parameters = {"method": "poisson", "depth": 5, "density_quantile": 0.1}
    mesh, metrics = mesh_job.run_mesh_job(project.asset, parameters, None, report=None, cancel=Event())
    reference, baseline = reconstruct_mesh(load_metric_geometry(project.asset), parameters)
    assert metrics["working_points"] == baseline["working_points"]
    assert len(mesh.triangles) == pytest.approx(len(reference.triangles), rel=0.01)
    assert metrics["deviation_p95"] == pytest.approx(baseline["deviation_p95"], abs=0.003)
    density = metrics.pop("vertex_density")
    mesh_job.check_mesh_preview_budget(mesh, density)
    display_geometry(mesh, "model")
    store = DerivedGeometryStore(project)
    result = store.publish(project.asset, mesh, "model", "Poisson", "mm", "reconstruct",
                           parameters, metrics, diagnostics=density)
    assert result.asset.path.exists()
    assert len(store.entries()) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Job Objects")
def test_failed_job_assignment_does_not_release_worker(tmp_path, monkeypatch):
    from src.core.windows_job import WindowsJob

    path = tmp_path / "small.ply"
    path.write_text("ply\nformat ascii 1.0\nelement vertex 10\nend_header\n")
    wrote = tmp_path / "worker-started"
    monkeypatch.setattr(mesh_job, "_memory_headroom", lambda: (12 * 1024**3, 12 * 1024**3))
    monkeypatch.setattr(mesh_job, "_WORKER_BOOTSTRAP",
                        "import sys; sys.stdin.buffer.read(1) == b'1' or sys.exit(1); "
                        f"open({str(wrote)!r}, 'w').close()")

    def deny(*_):
        raise OSError("assignment refused")

    monkeypatch.setattr(WindowsJob, "assign", deny)
    with pytest.raises(mesh_job.MeshProtectionError, match="assignment refused"):
        mesh_job.run_mesh_job(Asset("point_cloud", path, "small"), {}, None,
                              report=None, cancel=Event())
    assert not wrote.exists()


def test_completed_result_is_discarded_when_already_cancelled(tmp_path):
    cancel = Event()
    cancel.set()
    with pytest.raises(ReconstructionCancelled):
        mesh_job._read_result(tmp_path, cancel=cancel)

