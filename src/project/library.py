from dataclasses import asdict, dataclass
import json
import re
from pathlib import Path
from shutil import copy2, copyfile
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from .geometry import Asset, FORMATS, read_geometry
from .scan import ScanSettings
from src.reconstruction.marker_scan import FrameStore, MESH_NAME, registration_path


PROJECT_ID = re.compile(r"[0-9a-f]{32}")
PROJECT_MANIFEST = "project.rvcproj"


@dataclass(frozen=True)
class Project:
    name: str
    path: Path
    sample: str | None = None
    asset: Asset | None = None
    scan: ScanSettings | None = None

    @property
    def acquisition_directory(self):
        if self.path.name != PROJECT_MANIFEST:
            return None
        directory = self.path.parent / "data" / "acquisition"
        return directory if directory.resolve() == directory else None


class ProjectLibrary:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()

    def create(self, name: str, *, scan: ScanSettings | None = None) -> Project:
        name = name.strip()
        if not name:
            raise ValueError("请输入工程名称。")
        project, _ = self._create_package(name, scan=scan)
        return project

    def import_project(self, path: Path):
        project = self.load(path)
        asset = project.asset
        if project.path.parent == self.directory or self._is_package_manifest(project.path):
            return project, read_geometry(asset) if asset is not None else None
        return self._create_package(
            project.name, sample=project.sample, scan=project.scan, asset=asset, copy_preview=True,
            acquisition_source=project.acquisition_directory,
            measurement_source=project.path.parent if project.acquisition_directory is not None else None,
        )

    def import_asset(self, source: Path, kind: str, *, report=None):
        extension = source.suffix.lower()
        if extension.removeprefix(".") not in FORMATS.get(kind, ()):
            raise ValueError("不支持此文件格式。")
        asset = Asset(kind, source, source.name)
        return self._create_package(source.stem.strip() or source.name, asset=asset, report=report)

    def _create_package(
        self, name, *, asset=None, report=None, sample=None, scan=None, copy_preview=False, acquisition_source=None,
        measurement_source=None,
    ):
        self.directory.mkdir(parents=True, exist_ok=True)
        destination = self.directory / uuid4().hex
        data = {"version": 1, "name": name}
        if sample is not None:
            data["sample"] = sample
        if scan is not None:
            data["scan"] = asdict(scan)
        geometry = None
        with TemporaryDirectory(prefix=".creating-", dir=self.directory) as pending:
            package = Path(pending) / destination.name
            data_directory = package / "data"
            data_directory.mkdir(parents=True)
            if asset is not None:
                source = asset.path
                asset_path = data_directory / f"geometry{source.suffix.lower()}"
                if report is None:
                    if measurement_source is None:
                        copyfile(source, asset_path)
                    else:
                        copy2(source, asset_path)
                else:
                    copy_import_file(source, asset_path, report)
                    report("正在读取和处理三维数据", -1)
                geometry = read_geometry(Asset(asset.kind, asset_path, asset.name))
                data["asset"] = {
                    "kind": asset.kind,
                    "path": asset_path.relative_to(package).as_posix(),
                    "name": asset.name,
                }
                if copy_preview:
                    preview = source.with_suffix(".preview.png")
                    if preview.is_file() and preview.resolve().parent == source.parent:
                        copyfile(preview, asset_path.with_suffix(".preview.png"))
            if acquisition_source is not None and acquisition_source.is_dir():
                acquisition = data_directory / "acquisition"
                acquisition.mkdir()
                store = FrameStore(acquisition_source)
                frames = store.all_frames()
                meshes = (frame.with_name(MESH_NAME) for frame in frames if frame.parent != acquisition_source)
                registrations = (registration_path(frame) for frame in frames)
                files = (*frames, *meshes, *registrations, store.result_path)
                for source in files:
                    if source.is_file() and source.resolve() == source:
                        target = acquisition / source.relative_to(acquisition_source)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        copy2(source, target)
            if measurement_source is not None:
                from .measurements import MeasurementStore

                main_asset_paths = None
                if asset is not None and asset.path.is_relative_to(measurement_source):
                    main_asset_paths = (
                        asset.path.relative_to(measurement_source).as_posix(),
                        asset_path.relative_to(package).as_posix(),
                    )
                MeasurementStore(measurement_source).copy_to(package, main_asset_paths=main_asset_paths)
            self._write_project(package / PROJECT_MANIFEST, json.dumps(data, ensure_ascii=False).encode("utf-8"))
            package.rename(destination)
        return self.load(destination / PROJECT_MANIFEST), geometry

    def install_demo(self, source: Path) -> None:
        destination = self.directory / source.name
        removed = self.directory / ".trash"
        if not destination.exists() and not any(removed.glob(f"*/{source.name}")):
            self._write_project(destination, source.read_bytes())

    def trash_projects(self, paths):
        projects = {project.path: project for project in self.list_projects()}
        failures = []
        for path in paths:
            project = projects.get(path)
            if project is None:
                failures.append(f"{path.name}：工程不存在或不在本地工程目录内。")
                continue
            try:
                self._trash_project(project, projects.values())
            except OSError as error:
                failures.append(f"{project.name}：{error}")
            else:
                del projects[path]
        return failures

    def _trash_project(self, project, projects):
        path = project.path
        if path.parent != self.directory:
            self._trash_package(project, projects)
            return
        asset_directory = path.with_suffix("")
        asset = project.asset
        move_assets = (
            asset is not None
            and PROJECT_ID.fullmatch(path.stem)
            and asset.path.parent == asset_directory
            and asset.path.stem == "geometry"
            and asset_directory.is_dir()
            and not any(
                other.path != path and other.asset is not None
                and other.asset.path.is_relative_to(asset_directory)
                for other in projects
            )
        )
        destination = self._new_trash_entry()
        trashed_project = destination / path.name
        try:
            path.rename(trashed_project)
            if move_assets:
                asset_directory.rename(destination / asset_directory.name)
        except OSError:
            if trashed_project.exists():
                trashed_project.rename(path)
            destination.rmdir()
            raise

    def _trash_package(self, project, projects):
        package = project.path.parent
        if not self._is_package_manifest(project.path):
            raise OSError("工程目录无效。")
        if any(
            other.path != project.path and other.asset is not None
            and other.asset.path.is_relative_to(package)
            for other in projects
        ):
            raise OSError("此工程的数据仍被其他本地工程使用。")
        destination = self._new_trash_entry()
        try:
            package.rename(destination / package.name)
        except OSError:
            destination.rmdir()
            raise

    def _new_trash_entry(self):
        trash = self.directory / ".trash"
        if trash.resolve() != trash:
            raise OSError("本地回收目录指向其他位置。")
        destination = trash / uuid4().hex
        destination.mkdir(parents=True)
        return destination

    def _is_package_manifest(self, path):
        return (
            path.name == PROJECT_MANIFEST
            and path.parent.parent == self.directory
            and PROJECT_ID.fullmatch(path.parent.name) is not None
            and path.resolve() == path
        )

    @staticmethod
    def _write_project(destination: Path, data: bytes) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="wb", dir=destination.parent, delete=False
        ) as file:
            pending = Path(file.name)
            try:
                file.write(data)
                file.close()
                pending.replace(destination)
            finally:
                file.close()
                pending.unlink(missing_ok=True)

    @staticmethod
    def load(path: Path) -> Project:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError("工程文件格式或版本无效。")
        name = data.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("工程文件缺少有效的工程名称。")
        sample = data.get("sample")
        if sample not in (None, "flange"):
            raise ValueError("工程文件使用了未知的演示模型。")
        scan = None
        if "scan" in data:
            entry = data["scan"]
            if not isinstance(entry, dict) or "algorithm" not in entry:
                raise ValueError("工程文件的扫描配置无效。")
            scan = ScanSettings(entry["algorithm"])
        asset = None
        path = path.resolve()
        if "asset" in data:
            entry = data["asset"]
            if not isinstance(entry, dict) or not all(
                isinstance(entry.get(key), str) and entry[key] for key in ("kind", "path", "name")
            ):
                raise ValueError("工程文件的几何数据记录无效。")
            relative = Path(entry["path"])
            candidate = (path.parent / relative).resolve()
            if (
                relative.is_absolute()
                or not candidate.is_relative_to(path.parent)
                or relative.suffix.lower().removeprefix(".") not in FORMATS.get(entry["kind"], ())
            ):
                raise ValueError("工程文件的几何数据路径或格式无效。")
            asset = Asset(entry["kind"], candidate, entry["name"])
        return Project(name.strip(), path, sample, asset, scan)

    def list_projects(self) -> list[Project]:
        projects = []
        paths = list(self.directory.glob("*.rvcproj"))
        paths.extend(path for path in self.directory.glob(f"*/{PROJECT_MANIFEST}") if self._is_package_manifest(path))
        for path in paths:
            try:
                if path.resolve() == path:
                    projects.append(self.load(path))
            except (OSError, ValueError):
                # A damaged project should not prevent access to other projects.
                continue
        return sorted(projects, key=lambda project: (project.name.casefold(), project.path))


def copy_import_file(source, destination, report):
    caption = "正在复制文件"
    report(caption, 0)
    with source.open("rb") as incoming, destination.open("wb") as outgoing:
        total = source.stat().st_size
        copied = 0
        previous = 0
        while chunk := incoming.read(4 * 1024 * 1024):
            copied += outgoing.write(chunk)
            percent = min(99, copied * 100 // max(1, total))
            if percent != previous:
                report(caption, percent)
                previous = percent
    report(caption, 100)
