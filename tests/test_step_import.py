from io import BytesIO
from math import radians
import os
import re
import sys
from time import monotonic, sleep
from unittest.mock import patch

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.project.derived_geometry import load_metric_geometry
from src.project.geometry import Asset
from src.project.library import ProjectLibrary


def write_step(path, shape, *, unit="MM", length_unit=1.0):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Interface import Interface_Static
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    old_unit = Interface_Static.CVal_s("write.step.unit")
    try:
        assert Interface_Static.SetCVal_s("write.step.unit", unit)
        writer.Model().SetWriteLengthUnit(length_unit)
        assert writer.Transfer(shape, STEPControl_AsIs) == IFSelect_RetDone
        with BytesIO() as stream:
            assert writer.WriteStream(stream) == IFSelect_RetDone
            path.write_bytes(stream.getvalue())
    finally:
        Interface_Static.SetCVal_s("write.step.unit", old_unit)
    return path


@pytest.fixture
def step_file(tmp_path):
    pytest.importorskip("OCP.STEPControl")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

    folder = tmp_path / "中文 样件"
    folder.mkdir()
    return write_step(folder / "箱体.STEP", BRepPrimAPI_MakeBox(20, 10, 5).Shape())


@pytest.fixture
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def wait_for(app, done):
    deadline = monotonic() + 20
    while not done() and monotonic() < deadline:
        app.processEvents()
        sleep(0.01)
    assert done()


def test_engineering_center_imports_step_and_reopens_from_its_copy(tmp_path, app, step_file):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QFileSystemModel, QMessageBox

    from src.ui.file_picker import FilePicker
    from src.ui.start_window import StartWindow

    projects = ProjectLibrary(tmp_path / "projects")
    window = StartWindow(projects)
    original = step_file.read_bytes()
    alternate = step_file.with_suffix(".stp")
    alternate.write_bytes(original)
    try:
        with patch.object(QMessageBox, "warning") as warning:
            for source in (step_file, alternate):
                with patch("src.ui.start_window.pick_file", return_value=source) as picker:
                    window.browse_geometry("model")
                filters = picker.call_args.args[2]
                assert "*.stp" in filters and "*.step" in filters
                dialog = FilePicker(window, "导入模型", filters, directory=source.parent)
                file_model = dialog.findChild(QFileSystemModel)
                wait_for(
                    app, lambda: file_model.index(str(source)).isValid()
                    and file_model.flags(file_model.index(str(source))) & Qt.ItemFlag.ItemIsEnabled,
                )
                dialog.close()
                dialog.deleteLater()
                wait_for(app, lambda: window.loading_task is None)
                source.unlink()
            warning.assert_not_called()
        imported = [
            project for project in projects.list_projects()
            if project.asset is not None and project.asset.name.startswith("箱体.")
        ]
        assert len(imported) == 2
        assert {p.asset.path.suffix for p in imported} == {".step", ".stp"}
        for project in imported:
            assert project.asset.path.read_bytes() == original
            assert project.asset.path.with_suffix(".preview.png").is_file()
            relocated = tmp_path / ("relocated" + project.asset.path.suffix)
            project.path.parent.rename(relocated)
            reopened, (preview, _) = projects.import_project(relocated / project.path.name)
            assert len(preview) == 12
            mesh = load_metric_geometry(reopened.asset)
            np.testing.assert_allclose(mesh.get_max_bound() - mesh.get_min_bound(), [20, 10, 5])
        from src.ui.main_window import MainWindow

        workbench = MainWindow(reopened, geometry=(preview, ()))
        try:
            assert workbench.geometry_edit.selected(workbench.sample_item) == (reopened.asset, "mm")
        finally:
            workbench.close()
    finally:
        window.close()


def test_workbench_imports_step_for_current_session(tmp_path, app, step_file):
    from PySide6.QtWidgets import QMessageBox

    from src.ui.main_window import MainWindow

    project = ProjectLibrary(tmp_path / "projects").create("离线测试")
    original = project.path.read_bytes()
    window = MainWindow(project)
    try:
        with patch.object(QMessageBox, "warning") as warning:
            with patch("src.ui.main_window.pick_file", return_value=step_file) as picker:
                window.browse_test_geometry("model")
            wait_for(app, lambda: window.import_task is None)
            warning.assert_not_called()
        assert "*.stp" in picker.call_args.args[2] and "*.step" in picker.call_args.args[2]
        assert window.tree.currentItem().text(0) == step_file.name
        assert len(window.viewport.faces) == 12
        assert project.path.read_bytes() == original
        item, faces = window.tree.currentItem(), window.viewport.faces
        invalid = tmp_path / "invalid.STP"
        invalid.write_bytes(b"not a STEP file")
        with patch.object(QMessageBox, "warning") as warning:
            with patch("src.ui.main_window.pick_file", return_value=invalid):
                window.browse_test_geometry("model")
            wait_for(app, lambda: window.import_task is None)
            warning.assert_called_once()
            assert "损坏" in warning.call_args.args[2]
        assert window.tree.currentItem() is item
        assert window.viewport.faces is faces
    finally:
        window.close()


def test_step_rejects_damaged_file_without_leaving_an_engineering_package(tmp_path, step_file):
    projects = ProjectLibrary(tmp_path / "projects")
    damaged = tmp_path / "damaged.step"
    damaged.write_bytes(b"not a STEP file")
    with pytest.raises(ValueError, match="STEP.*损坏"):
        projects.import_asset(damaged, "model")
    assert list(projects.directory.iterdir()) == []
    assert projects.import_asset(step_file, "model")[0].asset.path.is_file()


def test_step_dependency_failure_leaves_other_mesh_formats_available(tmp_path, step_file):
    obj = tmp_path / "triangle.obj"
    obj.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="ascii")
    with patch.dict(sys.modules, {"OCP.STEPControl": None}):
        with pytest.raises(ValueError, match="STEP 导入组件不可用"):
            load_metric_geometry(Asset("model", step_file, step_file.name))
        assert len(load_metric_geometry(Asset("model", obj, obj.name)).triangles) == 1


def test_step_converts_inch_coordinates_to_millimetres(tmp_path, step_file):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

    path = write_step(
        tmp_path / "inch.step", BRepPrimAPI_MakeBox(25.4, 12.7, 6.35).Shape(),
        unit="INCH", length_unit=25.4,
    )
    assert b"CONVERSION_BASED_UNIT('INCH'" in path.read_bytes()
    mesh = load_metric_geometry(Asset("model", path, path.name))
    np.testing.assert_allclose(mesh.get_max_bound() - mesh.get_min_bound(), [25.4, 12.7, 6.35], atol=0.01)


def test_step_preserves_repeated_instances_rotation_and_surface_winding(tmp_path, step_file):
    from OCP.BRep import BRep_Builder
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS_Compound
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Trsf, gp_Vec

    model = BRepPrimAPI_MakeBox(20, 10, 5).Shape()
    transform = gp_Trsf()
    transform.SetRotation(gp_Ax1(gp_Pnt(), gp_Dir(0, 0, 1)), radians(90))
    transform.SetTranslationPart(gp_Vec(50, 0, 0))
    builder = BRep_Builder()
    assembly = TopoDS_Compound()
    builder.MakeCompound(assembly)
    builder.Add(assembly, model)
    builder.Add(assembly, model.Moved(TopLoc_Location(transform)))

    path = write_step(tmp_path / "assembly.stp", assembly)
    mesh = load_metric_geometry(Asset("model", path, path.name))
    vertices = np.asarray(mesh.vertices)
    triangles = np.asarray(mesh.triangles)
    assert len(triangles) == 24
    first, second = vertices[vertices[:, 0] < 30], vertices[vertices[:, 0] > 30]
    np.testing.assert_allclose(first.max(axis=0), [20, 10, 5], atol=1e-8)
    np.testing.assert_allclose(second.min(axis=0), [40, 0, 0], atol=1e-8)
    np.testing.assert_allclose(second.max(axis=0), [50, 20, 5], atol=1e-8)
    mesh.compute_triangle_normals()
    centers = vertices[triangles].mean(axis=1)
    origins = np.where(centers[:, :1] < 30, [10, 5, 2.5], [45, 10, 2.5])
    assert np.all(np.sum((centers - origins) * np.asarray(mesh.triangle_normals), axis=1) > 0)


def test_step_tessellates_curved_model_with_through_hole(tmp_path, step_file):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder

    blank = BRepPrimAPI_MakeCylinder(10, 5).Shape()
    tool = BRepPrimAPI_MakeCylinder(4, 5).Shape()
    path = write_step(tmp_path / "flange.step", BRepAlgoAPI_Cut(blank, tool).Shape())
    mesh = load_metric_geometry(Asset("model", path, path.name))
    assert len(mesh.triangles) > 40
    assert mesh.is_watertight()
    radii = np.linalg.norm(np.asarray(mesh.vertices)[:, :2], axis=1)
    np.testing.assert_allclose(radii.min(), 4)
    np.testing.assert_allclose(radii.max(), 10)


def test_step_rejects_wire_only_model(tmp_path, step_file):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge
    from OCP.gp import gp_Pnt

    wire = BRepBuilderAPI_MakeEdge(gp_Pnt(), gp_Pnt(20, 0, 0)).Edge()
    path = write_step(tmp_path / "edge.step", wire)
    with pytest.raises(ValueError, match="STEP.*没有.*三角网格"):
        load_metric_geometry(Asset("model", path, path.name))


def test_step_rejects_solid_with_missing_face(tmp_path, step_file):
    damaged = tmp_path / "open-solid.step"
    contents, replacements = re.subn(
        rb"(CLOSED_SHELL\('',\(#\d+),#\d+",
        rb"\1",
        step_file.read_bytes(),
        count=1,
    )
    assert replacements == 1
    damaged.write_bytes(contents)
    with pytest.raises(ValueError, match="STEP.*实体.*拓扑"):
        load_metric_geometry(Asset("model", damaged, damaged.name))


def test_step_accepts_open_surface(tmp_path, step_file):
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.gp import gp_Dir, gp_Pln, gp_Pnt

    plane = gp_Pln(gp_Pnt(), gp_Dir(0, 0, 1))
    path = write_step(tmp_path / "surface.step", BRepBuilderAPI_MakeFace(plane, 0, 20, 0, 10).Face())
    mesh = load_metric_geometry(Asset("model", path, path.name))
    assert len(mesh.triangles) == 2
    assert not mesh.is_watertight()


def test_step_rejects_assembly_with_external_references(tmp_path, step_file):
    from OCP.BRep import BRep_Builder
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPCAFControl import STEPCAFControl_Writer
    from OCP.STEPControl import STEPControl_AsIs
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDocStd import TDocStd_Document
    from OCP.TopoDS import TopoDS_Compound
    from OCP.XCAFDoc import XCAFDoc_DocumentTool

    doc = TDocStd_Document(TCollection_ExtendedString("XmlXCAF"))
    assembly = TopoDS_Compound()
    builder = BRep_Builder()
    builder.MakeCompound(assembly)
    builder.Add(assembly, BRepPrimAPI_MakeBox(20, 10, 5).Shape())
    XCAFDoc_DocumentTool.ShapeTool_s(doc.Main()).AddShape(assembly)
    writer = STEPCAFControl_Writer()
    assert writer.Transfer(doc, STEPControl_AsIs, "external-")
    path = tmp_path / "assembly.step"
    assert writer.Write(str(path)) == IFSelect_RetDone
    for part in tmp_path.glob("external-*"):
        part.unlink()
    with pytest.raises(ValueError, match="STEP 装配引用了外部零件"):
        load_metric_geometry(Asset("model", path, path.name))
