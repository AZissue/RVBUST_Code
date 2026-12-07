"""Versioned measurement records for local project packages."""

import json
from pathlib import Path
from shutil import copy2
from uuid import uuid4

from .geometry import point_source_revision
from .library import ProjectLibrary


UNIT_TO_MM = {"mm": 1.0, "m": 1000.0, "in": 25.4}
FORMAT_VERSION = 1
DIRECTORY = Path("data") / "measurements"
MEASUREMENT_KINDS = ("distance", "plane", "plane_pair", "circle")


class MeasurementStore:
    def __init__(self, package: Path):
        self.package = package.resolve()
        self.directory = self.package / DIRECTORY

    def source_path(self, source):
        relative = Path(source)
        if relative.is_absolute() or ".." in relative.parts or relative.parts[:1] != ("data",):
            raise ValueError("请选择工程内保存的点云。")
        path = self.package / relative
        if path.resolve() != path:
            raise ValueError("测量源路径无效。")
        return path

    def source_id(self, path):
        if not path.is_relative_to(self.package):
            raise ValueError("请选择工程内保存的点云。")
        source = path.relative_to(self.package).as_posix()
        self.source_path(source)
        return source

    def current(self, record):
        try:
            return point_source_revision(self.source_path(record["source"])) == tuple(record["revision"])
        except (OSError, ValueError):
            return False

    def entries(self):
        if self.directory.resolve() != self.directory:
            return
        for path in sorted(self.directory.glob("*.json")):
            if path.resolve() != path:
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                self.source_path(record["source"])
                if (record["version"] == FORMAT_VERSION and record["id"] == path.stem
                        and record["kind"] in MEASUREMENT_KINDS and record["unit"] in UNIT_TO_MM
                        and isinstance(record["revision"], list) and len(record["revision"]) == 2
                        and isinstance(record["result"], dict)):
                    yield record
            except (KeyError, TypeError, ValueError, OSError):
                continue

    def save(self, record):
        if not self.current(record):
            raise ValueError("源点云已变化，请重新打开后测量。")
        if self.directory.resolve() != self.directory:
            raise ValueError("工程测量目录无效。")
        record = {**record, "version": FORMAT_VERSION, "id": uuid4().hex}
        path = self.directory / f"{record['id']}.json"
        ProjectLibrary._write_project(path, json.dumps(record, ensure_ascii=False, allow_nan=False).encode("utf-8"))
        return record

    def copy_to(self, package, *, main_asset_paths=None):
        destination = package / DIRECTORY
        for record in self.entries():
            destination.mkdir(parents=True, exist_ok=True)
            filename = f"{record['id']}.json"
            if main_asset_paths is not None and record["source"] == main_asset_paths[0]:
                adjusted = {**record, "source": main_asset_paths[1]}
                ProjectLibrary._write_project(
                    destination / filename, json.dumps(adjusted, ensure_ascii=False).encode("utf-8"),
                )
            else:
                copy2(self.directory / filename, destination / filename)
            source = self.source_path(record["source"])
            relative = source.relative_to(self.package)
            if (relative.parts[:2] == ("data", "derived") and len(relative.parts) == 4
                    and relative.name == "geometry.ply" and source.is_file()):
                metadata = source.with_name("asset.json")
                if metadata.is_file() and metadata.resolve() == metadata:
                    target = package / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    copy2(source, target)
                    copy2(metadata, target.with_name(metadata.name))
