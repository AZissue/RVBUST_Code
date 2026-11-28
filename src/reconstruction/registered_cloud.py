from dataclasses import dataclass
import json
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile

import numpy as np


POINT_BYTES = 3 * np.dtype("<f4").itemsize


@dataclass(frozen=True)
class CloudHeader:
    sources: tuple[str, ...]
    transforms: tuple[np.ndarray, ...]
    bounds: np.ndarray | None
    count: int
    offset: int


def read_cloud_header(path):
    with path.open("rb") as file:
        if (
            file.readline() != b"ply\n"
            or file.readline() != b"format binary_little_endian 1.0\n"
        ):
            raise ValueError("现有拼接结果的点云格式无效。")
        sources = []
        transforms = []
        bounds = None
        count = None
        while line := file.readline(8192):
            if line == b"end_header\n":
                offset = file.tell()
                if (
                    count is None
                    or count <= 0
                    or file.seek(0, 2) != offset + count * POINT_BYTES
                ):
                    raise ValueError("现有拼接结果的点数与文件大小不一致。")
                if transforms and len(transforms) != len(sources):
                    raise ValueError("现有拼接结果的帧位姿记录不完整。")
                return CloudHeader(
                    tuple(sources), tuple(transforms), bounds, count, offset
                )
            if line.startswith(b"comment source "):
                sources.append(
                    line.removeprefix(b"comment source ").strip().decode("ascii")
                )
            elif line.startswith(b"comment metrix_transform "):
                transforms.append(
                    read_array(line.removeprefix(b"comment metrix_transform "), (4, 4))
                )
            elif line.startswith(b"comment metrix_bounds "):
                bounds = read_array(
                    line.removeprefix(b"comment metrix_bounds "), (2, 3)
                )
            elif line.startswith(b"element vertex "):
                count = int(line.removeprefix(b"element vertex "))
            if file.tell() > 8 * 1024 * 1024:
                break
    raise ValueError("现有拼接结果缺少完整的 PLY 文件头。")


def read_array(data, shape):
    values = np.asarray(json.loads(data), dtype=float)
    if values.shape != shape or not np.isfinite(values).all():
        raise ValueError("现有拼接结果包含无效的位姿或显示范围。")
    return values


def publish_cloud(
    destination, paths, transforms, bounds, count, blocks, *, previous=None
):
    header = ["ply", "format binary_little_endian 1.0", "comment unit millimeter"]
    for path, transform in zip(paths, transforms):
        header.append(f"comment source {path.name}")
        header.append(
            f"comment metrix_transform {json.dumps(transform.tolist(), separators=(',', ':'))}"
        )
    header += [
        f"comment metrix_bounds {json.dumps(np.asarray(bounds).tolist(), separators=(',', ':'))}",
        f"element vertex {count}",
        "property float x",
        "property float y",
        "property float z",
        "end_header",
    ]
    with NamedTemporaryFile(
        dir=destination.parent, suffix=".tmp", delete=False
    ) as file:
        temporary = Path(file.name)
        try:
            file.write(("\n".join(header) + "\n").encode("ascii"))
            written = 0
            if previous is not None:
                with destination.open("rb") as source:
                    source.seek(previous.offset)
                    copyfileobj(source, file, length=4 * 1024 * 1024)
                written = previous.count
            for points in blocks:
                np.asarray(points, dtype="<f4").tofile(file)
                written += len(points)
            if written != count:
                raise ValueError("扫描帧的数据点数与记录不一致，拼接结果未保存。")
            file.close()
            temporary.replace(destination)
        finally:
            file.close()
            temporary.unlink(missing_ok=True)
