"""Convert self-contained STEP geometry to an Open3D mesh in millimetres."""

from collections import Counter
from math import degrees, radians
import os
from pathlib import Path


LINEAR_DEFLECTION_MM = 0.1
ANGULAR_DEFLECTION_DEG = degrees(0.3)


def read_step_mesh(path: Path):
    import numpy as np
    import open3d as o3d

    try:
        from OCP.BRep import BRep_Tool
        from OCP.BRepMesh import BRepMesh_IncrementalMesh
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.Interface import Interface_CheckFail
        from OCP.Standard import Standard_Failure
        from OCP.STEPConstruct import STEPConstruct_ExternRefs
        from OCP.STEPControl import STEPControl_Reader
        from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
        from OCP.TopExp import TopExp_Explorer
        from OCP.TopLoc import TopLoc_Location
        from OCP.TopoDS import TopoDS
    except (ImportError, OSError) as error:
        raise ValueError("STEP 导入组件不可用，请按 README 安装或修复。") from error

    try:
        reader = STEPControl_Reader()
        if os.name == "nt" and not str(path.absolute()).isascii():
            # Keep Windows Unicode paths in Python and feed OCCT a buffered stream.
            with path.open("rb") as stream:
                status = reader.ReadStream("model.step", stream)
        else:
            status = reader.ReadFile(os.fspath(path))
        if status != IFSelect_RetDone or reader.WS().ModelCheckList(False).Status() == Interface_CheckFail:
            raise ValueError("STEP 文件无法读取或内容已损坏。")
    except (OSError, RuntimeError, Standard_Failure) as error:
        raise ValueError("STEP 文件无法读取或内容已损坏。") from error

    try:
        references = STEPConstruct_ExternRefs(reader.WS())
        references.LoadExternRefs()
        if references.NbExternRefs():
            raise ValueError("STEP 装配引用了外部零件，请在 CAD 中导出自包含的 STEP 文件。")
        reader.SetSystemLengthUnit(1.0)
        roots = reader.NbRootsForTransfer()
        if not roots:
            raise ValueError("STEP 文件没有可转换的三维形状。")
        if reader.TransferRoots() != roots:
            raise ValueError("STEP 形状转换失败，无法完整读取模型。")
        if reader.WS().TransferReader().LastCheckList().Status() == Interface_CheckFail:
            raise ValueError("STEP 形状转换失败，无法完整读取模型。")
        shape = reader.OneShape()
        if shape.IsNull():
            raise ValueError("STEP 文件没有可转换的三维形状。")
        _check_closed_shells(reader.StepModel(), shape)
    except (RuntimeError, Standard_Failure) as error:
        raise ValueError("STEP 形状转换失败，无法完整读取模型。") from error

    try:
        mesher = BRepMesh_IncrementalMesh(
            shape, LINEAR_DEFLECTION_MM, False, radians(ANGULAR_DEFLECTION_DEG),
        )
        if not mesher.IsDone():
            raise ValueError("STEP 三角化失败，无法生成完整模型。")
        vertex_blocks, triangle_blocks = [], []
        offset = 0
        faces = TopExp_Explorer(shape, TopAbs_FACE)
        while faces.More():
            face = TopoDS.Face_s(faces.Current())
            location = TopLoc_Location()
            triangulation = BRep_Tool.Triangulation_s(face, location)
            if triangulation is None or not triangulation.NbTriangles():
                raise ValueError("STEP 三角化失败，模型含没有有效网格的面。")
            transform = location.Transformation()
            vertices = np.array([
                triangulation.Node(index).Transformed(transform).Coord()
                for index in range(1, triangulation.NbNodes() + 1)
            ])
            triangles = np.array([
                triangulation.Triangle(index).Get()
                for index in range(1, triangulation.NbTriangles() + 1)
            ], dtype=np.int64) - 1
            if not len(vertices) or not np.isfinite(vertices).all():
                raise ValueError("STEP 网格包含无效坐标。")
            if triangles.min() < 0 or triangles.max() >= len(vertices):
                raise ValueError("STEP 网格包含无效三角面索引。")
            if (face.Orientation() == TopAbs_REVERSED) != transform.IsNegative():
                triangles = triangles[:, [0, 2, 1]]
            first, second, third = vertices[triangles].transpose(1, 0, 2)
            triangles = triangles[np.any(np.cross(second - first, third - first) != 0, axis=1)]
            if not len(triangles):
                raise ValueError("STEP 三角化失败，模型含没有有效网格的面。")
            vertex_blocks.append(vertices)
            triangle_blocks.append(triangles + offset)
            offset += len(vertices)
            faces.Next()

        if not triangle_blocks:
            raise ValueError("STEP 文件没有可用的三角网格。")
        mesh = o3d.geometry.TriangleMesh(
            o3d.utility.Vector3dVector(np.concatenate(vertex_blocks)),
            o3d.utility.Vector3iVector(np.concatenate(triangle_blocks).astype(np.int32)),
        )
        mesh.remove_duplicated_vertices()
        mesh.remove_unreferenced_vertices()
        return mesh
    except (RuntimeError, Standard_Failure) as error:
        raise ValueError("STEP 三角化失败，无法生成完整模型。") from error


def _check_closed_shells(model, shape):
    from OCP.BRepCheck import BRepCheck_NoError, BRepCheck_Shell
    from OCP.StepShape import StepShape_ClosedShell, StepShape_EdgeLoop, StepShape_PolyLoop
    from OCP.TopAbs import TopAbs_SHELL
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    # OCCT can downgrade an incomplete solid to an open shell without
    # reporting a transfer failure. Inspect declarations only if shells opened.
    shells = TopExp_Explorer(shape, TopAbs_SHELL)
    while shells.More():
        if BRepCheck_Shell(TopoDS.Shell_s(shells.Current())).Closed() != BRepCheck_NoError:
            break
        shells.Next()
    else:
        return

    for index in range(1, model.NbEntities() + 1):
        shell = model.Entity(index)
        if not isinstance(shell, StepShape_ClosedShell):
            continue
        uses = Counter()
        for face_index in range(1, shell.NbCfsFaces() + 1):
            face = shell.CfsFacesValue(face_index)
            for bound_index in range(1, face.NbBounds() + 1):
                loop = face.BoundsValue(bound_index).Bound()
                if isinstance(loop, StepShape_EdgeLoop):
                    for edge_index in range(1, loop.NbEdgeList() + 1):
                        edge = loop.EdgeListValue(edge_index).EdgeElement()
                        uses[model.Number(edge)] += 1
                elif isinstance(loop, StepShape_PolyLoop):
                    points = [
                        model.Number(loop.PolygonValue(i))
                        for i in range(1, loop.NbPolygon() + 1)
                    ]
                    for a, b in zip(points, points[1:] + points[:1]):
                        uses[tuple(sorted((a, b)))] += 1
        if any(count != 2 for count in uses.values()):
            raise ValueError("STEP 实体拓扑不完整，声明为封闭的壳体存在缺面或未连接边。")
