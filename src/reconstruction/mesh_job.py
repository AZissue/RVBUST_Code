"""Run reconstruction and mesh edits in a supervised worker with bounded memory."""

import json
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
from zipfile import BadZipFile, ZipFile

import numpy as np

from src.core.system_resources import SystemResourceSampler
from src.project.derived_geometry import ply_element_counts, point_cloud_header_count
from .mesh_processing import ReconstructionCancelled

_GIB = 1024**3
_RESERVE = 4 * _GIB
_MIN_WORKER_BUDGET = 512 * 1024**2
_CANCEL_GRACE = 0.5
_ORIGINAL_POINT_LIMITS = {"bpa": 784_115, "poisson": 120_000, "planar": 784_115}
_EDIT_COST = {
    # Base bytes per vertex and triangle, including working copies and native scratch.
    "doctor": (160, 240), "fragments": (200, 300), "smooth": (320, 230),
    "simplify": (280, 1150), "boundaries": (240, 380), "patch": (320, 460),
    "undo": (180, 190),
}
_EDIT_NAMES = {
    "doctor": "网格医生", "fragments": "删除浮片", "smooth": "平滑", "simplify": "减面",
    "boundaries": "提取开放边界", "patch": "局部补洞", "undo": "撤销补洞",
}
_BOUNDARY_OPERATIONS = {"boundaries", "patch", "undo"}
_ARRAYS = {
    "vertices": ("f8", 3), "triangles": ("i4", 3), "vertex_colors": ("f8", 3),
    "vertex_normals": ("f8", 3), "triangle_normals": ("f8", 3), "vertex_density": ("f8", None),
}
_REQUIRED_ARRAYS = _ARRAYS.keys() - {"vertex_density"}
# -S prevents loading site packages before the parent has assigned the process.
_WORKER_BOOTSTRAP = (
    "import sys; "
    "sys.stdin.buffer.read(1) == b'1' or sys.exit(1); "
    "import runpy, site; site.main(); "
    "runpy.run_module('src.reconstruction.mesh_job', run_name='__main__', alter_sys=True)"
)


class MeshProtectionError(RuntimeError):
    """A mesh task could not be safely started, continued, or displayed."""


def _memory_headroom():
    return SystemResourceSampler().memory_headroom_bytes()


def _budget(headroom):
    if headroom is None:
        return 0
    physical, commit = headroom
    return max(0, min(physical * 7 // 10, physical - _RESERVE, commit - _RESERVE))


def _original_input_issue(count, parameters, budget):
    method = parameters.get("method", "bpa")
    if count is None or parameters.get("voxel_size", 0) != 0:
        return None
    limit = _ORIGINAL_POINT_LIMITS.get(method)
    if limit is not None and (count > limit or budget < 256 * 1024**2 + 4096 * count):
        return (f"原点输入 {count:,} 点，超出 {method.upper()} 当前已验证的原点工作范围或内存预算。"
                "请设置工作体素，或选择已保存的降采样资产。")
    return None


def mesh_input_status(count, parameters):
    budget = _budget(_memory_headroom())
    issue = _original_input_issue(count, parameters, budget)
    if issue is None and budget < _MIN_WORKER_BUDGET:
        issue = "当前内存余量不足，或系统内存保护不可用。请释放内存后重试。"
    return budget, issue


def _read_output(stream, messages):
    try:
        for line in stream:
            messages.put(line)
    finally:
        messages.put(None)


def _monitor(process, limits, job, messages, cancel, report, budget):
    stage = "启动网格工作进程"
    cancel_at = None
    next_sample = 0
    output_closed = False
    while not output_closed or process.poll() is None:
        now = monotonic()
        if cancel.is_set():
            if cancel_at is None:
                (job / "cancel").touch()
                cancel_at = now
            if process.poll() is None and now - cancel_at >= _CANCEL_GRACE:
                limits.terminate()
        elif now >= next_sample and process.poll() is None:
            next_sample = now + 0.1
            headroom = _memory_headroom()
            if headroom is None or min(headroom) < _RESERVE:
                peak = limits.peak_commit()
                message = _protection_message(stage, budget, peak, "系统内存余量低于保护阈值或无法读取")
                limits.terminate()
                raise MeshProtectionError(message)
        if output_closed:
            try:
                process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass
            continue
        try:
            line = messages.get(timeout=0.1)
        except Empty:
            continue
        if line is None:
            output_closed = True
        elif line.startswith("METRIX_STAGE "):
            message = json.loads(line[len("METRIX_STAGE "):])
            if not message.partition(" · ")[0].endswith("完成"):
                stage = message
            if report is not None and cancel_at is None:
                report(message)
    return stage, limits.peak_commit()


def _protection_message(stage, budget, peak, reason):
    return (f"内存保护已停止网格计算 · {stage} · {reason} · "
            f"提交预算 {budget / _GIB:.2f} GiB · 工作进程峰值提交 {peak / _GIB:.2f} GiB")


def run_mesh_job(asset, parameters, subset, *, report, cancel, upstream=None):
    if cancel.is_set():
        raise ReconstructionCancelled()
    count = len(subset[0]) if subset is not None else point_cloud_header_count(asset.path)
    budget, issue = mesh_input_status(count, parameters)
    if issue:
        raise MeshProtectionError(f"提交前检查 · {issue}")
    method = parameters.get("method", "bpa").upper()
    input_description = f"{method} · 输入 {count:,} 点" if count is not None else f"{method} · 输入点数未知"
    needs_support = method == "PLANAR" or (method == "BPA" and parameters.get("auto_fill_small_holes") is True)
    if subset is not None or not needs_support:
        upstream = None
    return _run_worker(asset, parameters, budget, input_description, report=report, cancel=cancel, subset=subset,
                       upstream=upstream)


def _check_edit_budget(operation, parameters, vertices, faces, budget, *, file_bytes=0):
    vertex_bytes, face_bytes = _EDIT_COST[operation]
    base = 384 * 1024**2
    if operation == "smooth":
        try:
            iterations = min(30, max(1, int(parameters.get("iterations", 5))))
        except (TypeError, ValueError, OverflowError):
            iterations = 30
        # Conservative headroom for the longer smoothing run.
        vertex_bytes += 8 * iterations
    expected = max(base + vertices * vertex_bytes + faces * face_bytes, base + 12 * file_bytes)
    if budget < max(expected, _MIN_WORKER_BUDGET):
        description = f"{faces:,} 面" if faces else "面数待读取"
        raise MeshProtectionError(
            f"内存保护 · {_EDIT_NAMES[operation]} · {description} · "
            f"预计 {max(expected, _MIN_WORKER_BUDGET) / _GIB:.2f} GiB · 可用预算 {budget / _GIB:.2f} GiB")


def run_mesh_edit_job(asset, operation, parameters, *, report, cancel, working_mesh=None):
    if cancel.is_set():
        raise ReconstructionCancelled()
    if working_mesh is None:
        counts = ply_element_counts(asset.path, ("vertex", "face"))
        vertices, faces = counts.get("vertex", 0), counts.get("face", 0)
        file_bytes = 0 if counts.keys() >= {"vertex", "face"} else asset.path.stat().st_size
    else:
        vertices, faces = len(working_mesh.vertices), len(working_mesh.triangles)
        file_bytes = 0
    budget = _budget(_memory_headroom())
    _check_edit_budget(operation, parameters, vertices, faces, budget, file_bytes=file_bytes)
    description = f"{_EDIT_NAMES[operation]} · " + (f"{faces:,} 面" if faces else "面数待读取")
    return _run_worker(asset, parameters, budget, description, report=report, cancel=cancel,
                       operation=operation, working_mesh=working_mesh)


def _run_worker(asset, parameters, budget, input_description, *, report, cancel, subset=None,
                operation="reconstruct", working_mesh=None, upstream=None):
    from src.core.windows_job import WindowsJob

    if report is not None:
        report(f"网格内存预算 · {input_description} · {budget / _GIB:.2f} GiB")
    with TemporaryDirectory(prefix="metrix-mesh-") as directory:
        job = Path(directory)
        request = {"path": str(asset.path.resolve()), "kind": asset.kind, "name": asset.name,
                   "parameters": parameters, "budget": budget, "operation": operation}
        if upstream is not None:
            request["upstream"] = upstream
        if subset is not None:
            rows, request["source_count"] = subset
            np.save(job / "rows.npy", rows, allow_pickle=False)
        if working_mesh is not None:
            _save_mesh(job / "source.npz", working_mesh)
        (job / "request.json").write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
        if cancel.is_set():
            raise ReconstructionCancelled()
        with (job / "stderr.log").open("wb") as errors, subprocess.Popen(
            [sys.executable, "-S", "-u", "-c", _WORKER_BOOTSTRAP, str(job)],
            cwd=Path(__file__).resolve().parents[2], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=errors, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            reader = None
            try:
                with WindowsJob(budget) as limits:
                    limits.assign(process.pid)
                    messages = Queue()
                    reader = Thread(target=_read_output, args=(process.stdout, messages), daemon=True)
                    reader.start()
                    process.stdin.write("1")
                    process.stdin.close()
                    stage, peak = _monitor(process, limits, job, messages, cancel, report, budget)
            except OSError as error:
                raise MeshProtectionError(f"网格进程保护失败 · {input_description} · {error}") from error
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                if reader is not None:
                    reader.join()
            status = process.returncode

        if cancel.is_set():
            raise ReconstructionCancelled()
        protection = job / "protection.txt"
        if protection.is_file():
            raise MeshProtectionError(_protection_message(
                stage, budget, peak, protection.read_text(encoding="utf-8")))
        failure = job / "failure.txt"
        if failure.is_file():
            message = failure.read_text(encoding="utf-8")
            if "bad_alloc" in message or "Unable to allocate" in message:
                raise MeshProtectionError(_protection_message(stage, budget, peak, message))
            raise ValueError(message)
        if status:
            with (job / "stderr.log").open("rb") as errors:
                length = errors.seek(0, 2)
                errors.seek(max(0, length - 8192))
                detail = errors.read().decode("utf-8", errors="replace").strip()
            if (status & 0xFFFFFFFF) == 0xC0000017 or "bad_alloc" in detail or "MemoryError" in detail:
                raise MeshProtectionError(_protection_message(stage, budget, peak, "原生内存分配失败"))
            raise RuntimeError(f"{stage} · 网格工作进程退出（退出码 {status}） · "
                               f"{input_description} · 预算 {budget / _GIB:.2f} GiB · "
                               f"峰值提交 {peak / _GIB:.2f} GiB · {detail}")
        if report is not None:
            report(f"工作进程完成 · {input_description} · 峰值提交 {peak / _GIB:.2f} GiB · 预算 {budget / _GIB:.2f} GiB")
        return _read_result(job, cancel=cancel)


def _result_array_bytes(path):
    sizes = {}
    counts = {}
    with ZipFile(path) as archive:
        for info in archive.infolist():
            name = info.filename.removesuffix(".npy")
            if not info.filename.endswith(".npy") or name not in _ARRAYS or name in sizes:
                raise ValueError("网格结果数组名无效。")
            dtype_name, columns = _ARRAYS[name]
            with archive.open(info) as stream:
                version = np.lib.format.read_magic(stream)
                if version != (1, 0):
                    raise ValueError("网格结果数组版本无效。")
                shape, fortran, dtype = np.lib.format.read_array_header_1_0(stream)
                expected_shape = (columns,) if columns is not None else ()
                if (not shape or tuple(shape[1:]) != expected_shape or shape[0] < 0 or
                        fortran or dtype != np.dtype(dtype_name)):
                    raise ValueError("网格结果数组维度或类型无效。")
                size = shape[0] * (columns or 1) * dtype.itemsize
                if info.file_size != stream.tell() + size:
                    raise ValueError("网格结果数组长度无效。")
                sizes[name] = size
                counts[name] = shape[0]
    if not _REQUIRED_ARRAYS <= sizes.keys() or not counts["vertices"] or not counts["triangles"]:
        raise ValueError("网格结果缺少必需的几何数组。")
    if (counts["vertex_colors"] not in (0, counts["vertices"]) or
            counts["vertex_normals"] not in (0, counts["vertices"]) or
            counts["triangle_normals"] not in (0, counts["triangles"]) or
            ("vertex_density" in counts and counts["vertex_density"] != counts["vertices"])):
        raise ValueError("网格结果数组数量不一致。")
    return sum(sizes.values())


def _check_result_budget(array_bytes, *, factor):
    expected = factor * array_bytes + 128 * 1024**2
    if expected > _budget(_memory_headroom()):
        raise MeshProtectionError("内存保护已停止网格计算 · 结果预览 · 当前内存余量不足以读取或显示网格。")


def check_mesh_preview_budget(mesh, diagnostics):
    array_bytes = sum(np.asarray(getattr(mesh, name)).nbytes for name in _REQUIRED_ARRAYS)
    if diagnostics is not None:
        array_bytes += diagnostics.nbytes
    _check_result_budget(array_bytes, factor=5)


def _read_result(job, *, cancel=None):
    if cancel is not None and cancel.is_set():
        raise ReconstructionCancelled()

    import open3d as o3d

    path = job / "mesh.npz"
    try:
        array_bytes = _result_array_bytes(path)
        edge_path, id_path = job / "boundary-edges.npy", job / "boundary-ids.npy"
        boundary_bytes = edge_path.stat().st_size + id_path.stat().st_size if edge_path.is_file() else 0
        metrics_path = job / "metrics.json"
        # Decoding loop indices into Python lists can expand the JSON substantially.
        _check_result_budget(array_bytes + boundary_bytes + 3 * metrics_path.stat().st_size, factor=6)
        if cancel is not None and cancel.is_set():
            raise ReconstructionCancelled()
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        with np.load(path, allow_pickle=False) as arrays:
            mesh = o3d.geometry.TriangleMesh(
                o3d.utility.Vector3dVector(arrays["vertices"]),
                o3d.utility.Vector3iVector(arrays["triangles"]),
            )
            for name in ("vertex_colors", "vertex_normals", "triangle_normals"):
                if cancel is not None and cancel.is_set():
                    raise ReconstructionCancelled()
                setattr(mesh, name, o3d.utility.Vector3dVector(arrays[name]))
            if "vertex_density" in arrays.files:
                metrics["vertex_density"] = arrays["vertex_density"]
        if boundary_bytes:
            edges = np.load(edge_path, allow_pickle=False)
            ids = np.load(id_path, allow_pickle=False)
            loops = {int(key): loop for key, loop in metrics.pop("boundary_loops").items()}
            metrics["boundary_data"] = (edges, ids, loops)
        if cancel is not None and cancel.is_set():
            raise ReconstructionCancelled()
        repair = metrics.get("auto_small_holes")
        if repair is not None:
            keys = ("patch_start", "patch_triangles", "filled", "considered")
            if (not isinstance(repair, dict)
                    or any(type(repair.get(key)) is not int or repair[key] < 0 for key in keys)
                    or repair["patch_start"] + repair["patch_triangles"] != len(mesh.triangles)
                    or bool(repair["patch_triangles"]) != bool(repair["filled"])
                    or repair["filled"] > repair["patch_triangles"]
                    or repair["filled"] > repair["considered"]
                    or not isinstance(repair.get("skipped"), dict)
                    or any(type(count) is not int or count < 0 for count in repair["skipped"].values())
                    or ("fallback" in repair and not isinstance(repair["fallback"], str))):
                raise ValueError("自动补小孔的结果统计与网格不一致。")
    except MemoryError as error:
        raise MeshProtectionError("内存保护已停止网格计算 · 网格结果导入时分配失败。") from error
    except (OSError, ValueError, BadZipFile) as error:
        raise ValueError(f"读取网格结果失败 · {error}") from error
    return mesh, metrics


def _save_mesh(path, mesh, density=None):
    arrays = {key: np.asarray(getattr(mesh, key)) for key in _REQUIRED_ARRAYS}
    if density is not None:
        arrays["vertex_density"] = density
    np.savez(path, **arrays)


def _edit_in_worker(job, source, request, report):
    from .mesh_processing import edit_mesh, fill_mesh_patch, mesh_boundary_view, undo_mesh_patch

    operation, parameters, budget = request["operation"], request["parameters"], request["budget"]
    _check_edit_budget(operation, parameters, len(source.vertices), len(source.triangles), budget)
    report(f"{_EDIT_NAMES[operation]} · {len(source.triangles):,} 面")
    if operation not in _BOUNDARY_OPERATIONS:
        return edit_mesh(source, operation, parameters)
    mesh, metrics = source, {}
    if operation == "patch":
        mesh, info = fill_mesh_patch(source, parameters["boundary"], parameters["mode"],
                                     original_faces=parameters["original_faces"])
        metrics["patch_info"] = {**info, "previous_vertices": len(source.vertices),
                                 "previous_faces": len(source.triangles)}
    elif operation == "undo":
        mesh = undo_mesh_patch(source, parameters["previous_vertices"], parameters["previous_faces"])
    report(f"提取开放边界 · {len(mesh.triangles):,} 面")
    boundaries, edges, ids = mesh_boundary_view(mesh, session=True)
    np.save(job / "boundary-edges.npy", edges, allow_pickle=False)
    np.save(job / "boundary-ids.npy", ids, allow_pickle=False)
    metrics["boundary_loops"] = {info["id"]: loop for info, loop in boundaries if loop}
    return mesh, metrics


def _worker(job):
    import open3d as o3d
    from src.project.derived_geometry import load_metric_geometry, load_metric_subset
    from src.project.geometry import Asset
    from .mesh_processing import reconstruct_mesh

    def report(text):
        print("METRIX_STAGE " + json.dumps(text), flush=True)

    def cancelled():
        return (job / "cancel").exists()

    try:
        request = json.loads((job / "request.json").read_text(encoding="utf-8"))
        asset = Asset(request["kind"], Path(request["path"]), request["name"])
        if cancelled():
            return
        operation = request.get("operation", "reconstruct")
        method = request["parameters"].get("method", "bpa").upper()
        report(f"读取源点云 · {method}" if operation == "reconstruct"
               else f"读取完整网格 · {_EDIT_NAMES[operation]}")
        source_path = job / "source.npz"
        if source_path.is_file():
            with np.load(source_path, allow_pickle=False) as arrays:
                source = o3d.geometry.TriangleMesh(
                    o3d.utility.Vector3dVector(arrays["vertices"]), o3d.utility.Vector3iVector(arrays["triangles"]))
                source.vertex_colors = o3d.utility.Vector3dVector(arrays["vertex_colors"])
        elif "source_count" in request:
            rows = np.load(job / "rows.npy", allow_pickle=False)
            source = load_metric_subset(asset, rows, request["source_count"])
        else:
            source = load_metric_geometry(asset)
        if operation == "reconstruct":
            issue = _original_input_issue(len(source.points), request["parameters"], request["budget"])
            if issue:
                raise MeshProtectionError(issue)
            mesh, metrics = reconstruct_mesh(source, request["parameters"], report=report, cancelled=cancelled,
                                             upstream=request.get("upstream") if "source_count" not in request else None)
        else:
            mesh, metrics = _edit_in_worker(job, source, request, report)
        if cancelled():
            return
        report("传递网格结果")
        _save_mesh(job / "mesh.npz", mesh, metrics.pop("vertex_density", None))
        (job / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    except ReconstructionCancelled:
        return
    except (MeshProtectionError, MemoryError) as error:
        (job / "protection.txt").write_text(str(error) or "工作进程内存分配失败", encoding="utf-8")
    except Exception as error:
        (job / "failure.txt").write_text(str(error) or type(error).__name__, encoding="utf-8")


if __name__ == "__main__":
    _worker(Path(sys.argv[1]))
