import argparse
import hashlib
import json
from pathlib import Path
import sys

import cv2
import numpy as np
import open3d as o3d

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.reconstruction.mesh_processing import reconstruct_mesh


DEFAULT_INPUT = Path(r"E:/jingz/Desktop/拼接点云测试/重建数据测试")
SOURCE_VOXELS = {
    "严格降采样.ply": 0.0,
    "宽松降采样.ply": 0.0,
    "重复点清理.ply": 0.25,
}


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(16 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def json_ready(value):
    if isinstance(value, dict):
        return {key: json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_ready(item) for item in value]
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, Path):
        return str(value)
    return value


def read_binary_stl_soup(path):
    data = Path(path).read_bytes()
    if len(data) < 84:
        raise ValueError("STL 文件头不完整。")
    triangle_count = int.from_bytes(data[80:84], "little")
    if len(data) != 84 + triangle_count * 50:
        raise ValueError("STL 三角面数量与文件大小不一致。")
    records = np.frombuffer(data, dtype=np.dtype((np.uint8, 50)), count=triangle_count, offset=84)
    packed = records.view(np.uint8).reshape(triangle_count, 50)
    return packed[:, 12:48].copy().view("<f4").reshape(triangle_count, 3, 3)


def read_binary_stl(path):
    soup = read_binary_stl_soup(path)
    vertices = soup.reshape(-1, 3).astype(np.float64)
    unique, inverse = np.unique(vertices, axis=0, return_inverse=True)
    return o3d.geometry.TriangleMesh(
        o3d.utility.Vector3dVector(unique),
        o3d.utility.Vector3iVector(inverse.reshape(-1, 3)),
    )


def canonical_triangle_soup(soup):
    canonical = []
    for triangle in soup:
        rotations = (triangle, triangle[[1, 2, 0]], triangle[[2, 0, 1]])
        candidates = [
            tuple(tuple(float(value) for value in vertex) for vertex in rotation)
            for rotation in rotations
        ]
        canonical.append(min(candidates))
    canonical.sort()
    return canonical


def validate_stl_roundtrip(mesh, stl_path):
    restored = read_binary_stl(stl_path)
    expected_vertices = np.asarray(mesh.vertices)
    vertices = np.asarray(restored.vertices)
    triangles = np.asarray(restored.triangles)
    if not len(vertices) or not len(triangles) or not np.isfinite(vertices).all():
        raise ValueError("STL 重读结果为空或包含非法坐标。")
    if len(vertices) != len(expected_vertices) or len(triangles) != len(mesh.triangles):
        raise ValueError("STL 重读后的顶点或三角面数量不一致。")
    expected_soup = expected_vertices[np.asarray(mesh.triangles)].astype(np.float32)
    actual_soup = read_binary_stl_soup(stl_path)
    if canonical_triangle_soup(expected_soup) != canonical_triangle_soup(actual_soup):
        raise ValueError("STL 重读后的坐标或三角面连接不一致。")
    delta = float(np.max(np.abs(
        np.concatenate((vertices.min(axis=0), vertices.max(axis=0)))
        - np.concatenate((expected_vertices.min(axis=0), expected_vertices.max(axis=0)))
    )))
    if delta > 1e-4:
        raise ValueError(f"STL 重读后的坐标偏差超过阈值：{delta:g}")
    return {
        "passed": True,
        "vertices": len(vertices),
        "triangles": len(triangles),
        "bbox_max_abs_delta": delta,
        "coordinates_and_topology_checked": True,
    }


def raster_view(vertices, triangles, axes, image_size=(640, 480)):
    width, height = image_size
    xy = vertices[:, axes]
    low, high = xy.min(axis=0), xy.max(axis=0)
    span = np.maximum(high - low, 1e-9)
    pixels = (xy - low) / span
    margin = 18
    pixels[:, 0] = pixels[:, 0] * (width - 2 * margin) + margin
    pixels[:, 1] = (1 - pixels[:, 1]) * (height - 2 * margin) + margin
    image = np.full((height, width, 3), 245, dtype=np.uint8)
    z = vertices[triangles][:, :, 2].mean(axis=1)
    z_low, z_high = np.percentile(z, [2, 98])
    tones = np.clip((z - z_low) / max(z_high - z_low, 1e-9), 0, 1)
    for triangle, tone in zip(triangles, tones):
        color = (int(80 + 70 * tone), int(125 + 65 * tone), int(165 + 60 * tone))
        cv2.fillPoly(image, [np.rint(pixels[triangle]).astype(np.int32)], color)
    return image


def rasterize_preview(mesh, destination, max_triangles=20000):
    vertices = np.asarray(mesh.vertices)
    triangles = np.asarray(mesh.triangles)
    selected = triangles[np.linspace(0, len(triangles) - 1, min(max_triangles, len(triangles)), dtype=int)]
    preview = np.hstack((
        raster_view(vertices, selected, (0, 1)),
        raster_view(vertices, selected, (0, 2)),
    ))
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = cv2.imencode(".png", preview)[1]
    encoded.tofile(destination)
    return destination


def export_workpiece(source_path, output_dir, voxel_size=0.0):
    source_path = Path(source_path).resolve()
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    cloud = o3d.io.read_point_cloud(str(source_path))
    if not len(cloud.points):
        raise ValueError(f"源点云为空：{source_path}")
    mesh, metrics = reconstruct_mesh(cloud, {"method": "bpa", "voxel_size": voxel_size})
    stem = source_path.stem
    stl_path = output_dir / f"{stem}_BPA.stl"
    if not o3d.io.write_triangle_mesh(str(stl_path), mesh, write_ascii=False):
        raise OSError(f"无法保存 STL：{stl_path}")
    validation = validate_stl_roundtrip(mesh, stl_path)
    preview_path = rasterize_preview(mesh, output_dir / f"{stem}_BPA_预览.png")
    quality_path = output_dir / f"{stem}_BPA_质量.json"
    record = {
        "source_file": str(source_path),
        "source_sha256": sha256(source_path),
        "source_points": len(cloud.points),
        "bounds": {
            "min": np.asarray(cloud.points).min(axis=0).tolist(),
            "max": np.asarray(cloud.points).max(axis=0).tolist(),
        },
        "units_assumed": "mm",
        "method": "bpa",
        "voxel_size": voxel_size,
        "output_stl": str(stl_path),
        "preview": str(preview_path),
        "quality_json": str(quality_path),
        "metrics": json_ready(metrics),
        "validation": validation,
    }
    quality_path.write_text(
        json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description="重建三份后处理工件点云并输出 BPA STL。")
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--voxel-full", type=float, default=0.25)
    args = parser.parse_args(argv)
    output_dir = args.output_dir or args.input_dir / "封装输出"
    records = []
    for name, configured_voxel in SOURCE_VOXELS.items():
        voxel_size = args.voxel_full if name == "重复点清理.ply" else configured_voxel
        record = export_workpiece(args.input_dir / name, output_dir, voxel_size)
        records.append(record)
        print(json.dumps({
            "file": name,
            "triangles": record["metrics"]["triangles"],
            "boundary_edges": record["metrics"].get("boundary_edges"),
            "deviation_p95": record["metrics"].get("deviation_p95"),
            "deviation_rmse": record["metrics"].get("deviation_rmse"),
        }, ensure_ascii=False), flush=True)
    summary = {
        "units_assumed": "mm",
        "surface_kind": "open_triangle_mesh",
        "records": records,
    }
    summary_path = Path(output_dir).resolve() / "封装汇总.json"
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    print(summary_path, flush=True)


if __name__ == "__main__":
    main()
