import json
import os
from pathlib import Path
from struct import pack
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QImage, QPainter, QPalette
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QAbstractButton, QDialog, QFileDialog, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QStyle, QStyleOptionFocusRect

import main
from src.project.geometry import Asset, read_geometry
from src.project.library import ProjectLibrary
from src.ui.project_cards import PREVIEW_ROLE


class ProjectStartupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_for(self, predicate, timeout=15):
        deadline = monotonic() + timeout
        while not predicate() and monotonic() < deadline:
            self.app.processEvents()
            sleep(0.01)
        self.assertTrue(predicate(), "Timed out waiting for the background operation")

    def test_new_scan_dialog_saves_the_turntable_algorithm(self):
        with TemporaryDirectory() as directory:
            start = main.create_start_window(Path(directory))
            self.addCleanup(start.close)
            button = start.findChild(QPushButton, "newProject")
            self.assertEqual(button.text(), "新建扫描")
            enabled = []
            illustrations = []

            def configure_scan():
                dialog = self.app.activeModalWidget()
                submit = dialog.findChild(QPushButton, "createScan")
                enabled.append(submit.isEnabled())
                algorithms = [
                    choice for choice in dialog.findChildren(QAbstractButton) if choice.isCheckable()
                ]
                enabled.append([choice.text() for choice in algorithms])
                illustrations.extend((choice.icon().cacheKey(), choice.iconSize().height()) for choice in algorithms)
                turntable = dialog.findChild(QAbstractButton, "scanAlgorithmTurntable")
                if turntable is None:
                    dialog.reject()
                    return
                turntable.click()
                dialog.findChild(QLineEdit, "scanName").setText("支架扫描")
                submit.click()

            QTimer.singleShot(0, configure_scan)
            button.click()
            self.assertEqual(enabled, [False, ["特征拼接", "标记点拼接", "转台标定拼接"]])
            self.addCleanup(start.workbench.close)
            self.assertEqual(len({key for key, _ in illustrations if key}), 3)
            self.assertTrue(all(height >= 60 for _, height in illustrations))
            project = start.workbench.project
            self.assertEqual(project.name, "支架扫描")
            self.assertTrue(start.workbench.findChild(QAbstractButton, "stagePreparation").isChecked())
            self.assertEqual(json.loads(project.path.read_text(encoding="utf-8"))["scan"], {
                "algorithm": "turntable",
            })
            self.assertEqual(start.library.load(project.path).scan, project.scan)

    def test_legacy_scan_configurations_keep_their_algorithm(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.rvcproj"
            for mode, algorithm, name in (
                ("single", None, "无需拼接"),
                ("multi_view", "markers", "标记点拼接"),
                ("multi_view", "global_markers", "全局标记点拼接"),
            ):
                with self.subTest(mode=mode, algorithm=algorithm):
                    path.write_text(json.dumps({
                        "version": 1, "name": "旧扫描", "scan": {"mode": mode, "algorithm": algorithm},
                    }), encoding="utf-8")
                    self.assertEqual(ProjectLibrary.load(path).scan.algorithm_label, name)

    def test_import_project_copies_its_point_cloud_into_the_local_library(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fixture.xyz"
            source.write_text("0 0 0\n1 0 0\n", encoding="ascii")
            external, _ = ProjectLibrary(root / "external").import_asset(source, "point_cloud")
            start = main.create_start_window(root / "local")
            self.addCleanup(start.close)
            button = start.findChild(QPushButton, "openProject")
            self.assertEqual(button.text(), "导入工程")
            with patch("src.ui.start_window.pick_file", return_value=external.path):
                button.click()
            self.wait_for(lambda: start.workbench is not None)
            self.app.processEvents()
            self.addCleanup(start.workbench.close)
            imported = start.workbench.project
            self.assertIn(imported, start.library.list_projects())
            self.assertNotEqual(imported.path, external.path)
            self.assertEqual(imported.asset.path.read_bytes(), external.asset.path.read_bytes())

    def test_unmeasured_loading_progress_animates(self):
        from src.ui.background_task import busy_bar

        bar = busy_bar("Loading")
        self.addCleanup(bar.close)
        bar.show()
        initial = bar.grab().toImage()
        self.wait_for(lambda: bar.grab().toImage() != initial)

    def test_file_picker_keeps_format_filter_and_accepts_local_file(self):
        self.assertTrue(hasattr(main, "configure_ui"))
        main.configure_ui(self.app)
        from src.ui import file_picker

        with TemporaryDirectory() as directory:
            source = Path(directory) / "scan.xyz"
            source.write_text("0 0 0\n", encoding="ascii")
            picker = file_picker.FilePicker(
                None, "导入点云", "点云文件 (*.xyz *.ply)", directory=source.parent, accept_text="导入"
            )
            self.addCleanup(picker.close)
            self.assertEqual(picker.labelText(QFileDialog.DialogLabel.Accept), "导入")
            self.assertEqual(picker.labelText(QFileDialog.DialogLabel.Reject), "取消")
            self.assertEqual(picker.selectedNameFilter(), "点云文件 (*.xyz *.ply)")
            picker.selectFile(source.name)
            picker.accept()
            self.assertEqual(picker.result(), QDialog.DialogCode.Accepted)
            self.assertEqual(Path(picker.selectedFiles()[0]), source)

    def test_card_checkbox_selects_without_opening_workbench(self):
        with TemporaryDirectory() as directory:
            start = main.create_start_window(Path(directory))
            self.addCleanup(start.close)
            start.show()
            self.app.processEvents()
            card = start.project_list.item(0)
            self.assertEqual(card.checkState(), Qt.CheckState.Unchecked)
            bounds = start.project_list.visualItemRect(card)
            position = bounds.topRight() + QPoint(-30, 23)
            QTest.mouseClick(start.project_list.viewport(), Qt.MouseButton.LeftButton, pos=position)
            self.assertEqual(card.checkState(), Qt.CheckState.Checked)
            self.assertIsNone(start.workbench)

    def test_imported_point_cloud_survives_source_removal(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "fixture.xyz"
            source.write_text("".join(f"{i} {i % 20} 0\n" for i in range(20001)), encoding="ascii")
            start = main.create_start_window(root / "projects")
            self.addCleanup(start.close)
            self.assertTrue(hasattr(start, "import_geometry"))
            start.show()
            progress = QSignalSpy(start.loading_bar.valueChanged)
            start.import_geometry(source, "point_cloud")
            self.assertTrue(start.loading_bar.isVisible())
            self.assertFalse(start.findChild(QPushButton, "importPointCloud").isEnabled())
            start.import_geometry(source, "point_cloud")
            self.wait_for(lambda: not start.loading_bar.isVisible())
            self.assertIn(100, [progress.at(i)[0] for i in range(progress.count())])
            source.unlink()
            item, = start.project_list.findItems("fixture", Qt.MatchFlag.MatchExactly)
            self.assertFalse(item.data(PREVIEW_ROLE).isNull())
            start.project_list.itemActivated.emit(item)
            self.assertTrue(start.loading_bar.isVisible())
            start.project_list.itemActivated.emit(item)
            self.wait_for(lambda: start.workbench is not None)
            workbench = start.workbench
            self.assertEqual(len(workbench.viewport.points), 20001)
            self.wait_for(lambda: workbench.viewport.frame is not None)
            self.assertFalse(workbench.loading_bar.isVisible())
            self.assertTrue(workbench.project.asset.path.is_file())
            self.assertEqual(workbench.tree.topLevelItem(1).child(0).text(0), "fixture.xyz")
            workbench.close()

    def test_failed_import_releases_loading_controls(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            start = main.create_start_window(root / "projects")
            self.addCleanup(start.close)
            start.show()
            button = start.findChild(QPushButton, "importModel")
            with patch("src.ui.start_window.QMessageBox.warning") as warning:
                start.import_geometry(root / "missing.stl", "model")
                self.assertFalse(button.isEnabled())
                self.wait_for(lambda: warning.called)
                self.assertTrue(button.isEnabled())
                self.assertFalse(start.loading_bar.isVisible())
                self.assertEqual(len(start.library.list_projects()), 1)

    def test_model_load_preserves_all_triangles(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "large.stl"
            count = 6001
            records = (
                pack("<12fH", 0, 0, 1, i, 0, 0, i + 1, 0, 0, i, 1, 0, 0)
                for i in range(count)
            )
            source.write_bytes(bytes(80) + pack("<I", count) + b"".join(records))
            faces, _ = read_geometry(Asset("model", source, source.name))
            self.assertEqual(len(faces), count)

    def test_drag_updates_model_at_current_camera_before_full_render_finishes(self):
        import numpy as np
        from src.ui.geometry_render import render_geometry
        from src.ui.viewport import PartViewport

        viewport = PartViewport((), np.array([[52.0, 0.0, 20.0]]))
        self.addCleanup(viewport.close)
        viewport.resize(500, 360)
        viewport.show()
        self.wait_for(lambda: viewport.frame is not None)
        old_camera = viewport.frame_key
        start = QPoint(215, 165)
        target = QPoint(290, 187)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        try:
            QTest.mouseMove(viewport, target)
            camera = viewport.camera_key()
            self.assertNotEqual(camera, old_camera)
            reference = render_geometry((), viewport.points, *camera)
            colors = np.frombuffer(reference.constBits(), dtype=np.uint32).reshape(reference.height(), -1)
            y, x = np.argwhere(colors == 0xFF79C7E9)[0]
            visible = viewport.grab().toImage()
            ratio = viewport.devicePixelRatioF()
            self.assertEqual(visible.pixelColor(round(x * ratio), round(y * ratio)).name(), "#79c7e9")
            self.assertEqual(viewport.frame_key, old_camera)
        finally:
            QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=target)
        self.wait_for(lambda: viewport.frame_key == camera)
        viewport.reset_view()
        self.wait_for(lambda: viewport.frame_key == viewport.camera_key())
        self.assertEqual(viewport.frame_key[2:], old_camera[2:])

    def test_right_drag_and_middle_double_click_keep_the_selected_point_fixed_during_rotation(self):
        import numpy as np
        from src.ui.viewport import PartViewport

        viewport = PartViewport((), np.array([[22.0, 10.0, 18.0]]))
        self.addCleanup(viewport.close)
        viewport.resize(500, 360)
        viewport.show()
        self.wait_for(lambda: viewport.frame is not None)

        def point_position():
            return next(
                QPoint(x, y)
                for y in range(viewport.frame.height())
                for x in range(viewport.frame.width())
                if viewport.frame.pixel(x, y) == 0xFF79C7E9
            )

        original = point_position()
        orientation_and_zoom = viewport.rotation, viewport.zoom
        offset = QPoint(30, -20)
        QTest.mousePress(viewport, Qt.MouseButton.RightButton, pos=original)
        QTest.mouseMove(viewport, original + offset)
        QTest.mouseRelease(viewport, Qt.MouseButton.RightButton, pos=original + offset)
        self.wait_for(lambda: viewport.frame_key == viewport.camera_key())
        selected = point_position()
        self.assertEqual(selected, original + offset)
        self.assertEqual((viewport.rotation, viewport.zoom), orientation_and_zoom)

        QTest.mouseDClick(viewport, Qt.MouseButton.MiddleButton, pos=selected)
        self.wait_for(lambda: viewport.frame_key == viewport.camera_key())
        self.assertEqual(point_position(), selected)
        self.assertEqual((viewport.rotation, viewport.zoom), orientation_and_zoom)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=selected)
        QTest.mouseMove(viewport, selected + QPoint(80, 80))
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=selected + QPoint(80, 80))
        self.wait_for(lambda: viewport.frame_key == viewport.camera_key())
        self.assertLessEqual((point_position() - selected).manhattanLength(), 1)

    def test_vertical_rotation_responds_to_a_single_pixel_past_the_old_limit(self):
        from src.ui.geometry_render import project_vector
        from src.ui.viewport import PartViewport

        viewport = PartViewport()
        self.addCleanup(viewport.close)
        viewport.resize(500, 360)
        viewport.show()
        start = QPoint(250, 100)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(viewport, start + QPoint(0, 120))
        front = tuple(row[2] for row in viewport.rotation)
        self.assertGreater(viewport.rotation[2][1], 0)
        target = start + QPoint(0, 121)
        QTest.mouseMove(viewport, target)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=target)
        self.assertGreater(project_vector(front, viewport.rotation)[1], 0.008)

    def test_horizontal_drag_keeps_its_screen_direction_after_crossing_either_pole(self):
        from src.ui.geometry_render import camera_projection, project_vector
        from src.ui.viewport import PartViewport

        viewport = PartViewport()
        self.addCleanup(viewport.close)
        viewport.resize(600, 620)
        viewport.show()
        start = QPoint(280, 310)
        for delta_y in (140, -260):
            with self.subTest(delta_y=delta_y):
                viewport.reset_view()
                QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
                pole = start + QPoint(0, delta_y)
                QTest.mouseMove(viewport, pole)
                basis, _, _ = camera_projection(*viewport.camera_key())
                front = tuple(row[2] for row in basis)
                right = pole + QPoint(20, 0)
                QTest.mouseMove(viewport, right)
                QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=right)
                new_basis, _, _ = camera_projection(*viewport.camera_key())
                self.assertGreater(project_vector(front, new_basis)[0], 0.1)

    def test_demo_rotation_center_hits_the_top_surface_at_the_face_seam(self):
        from math import pi
        from src.ui.geometry_render import camera_rotation
        from src.ui.viewport import PartViewport

        viewport = PartViewport()
        self.addCleanup(viewport.close)
        viewport.resize(500, 360)
        viewport.rotation = camera_rotation(0.0, pi / 2)
        scale = 360 / 145
        viewport.set_rotation_center(QPointF(250 + 20 * scale, 360 * 0.64))
        self.assertAlmostEqual(viewport.pivot[2], 63.0)

    def test_ply_rgb_reaches_point_cloud_preview(self):
        import numpy as np
        from src.ui.geometry_render import render_geometry

        with TemporaryDirectory() as directory:
            source = Path(directory) / "colors.ply"
            source.write_text(
                "ply\nformat ascii 1.0\nelement vertex 2\n"
                "property float x\nproperty float y\nproperty float z\n"
                "property uchar red\nproperty uchar green\nproperty uchar blue\n"
                "end_header\n0 0 0 12 151 224\n1 0 0 209 52 7\n",
                encoding="ascii",
            )
            faces, points = read_geometry(Asset("point_cloud", source, source.name))
            image = render_geometry(faces, points, 500, 360)
            pixels = np.frombuffer(image.constBits(), dtype=np.uint32)
            self.assertIn(0xFF0C97E0, pixels)
            self.assertIn(0xFFD13407, pixels)

    def test_primary_controls_have_icons_in_both_windows(self):
        with TemporaryDirectory() as directory:
            start = main.create_start_window(Path(directory))
            self.addCleanup(start.close)
            for name in ("sessionFilesNav", "settingsNav", "newProject", "openProject"):
                self.assertFalse(start.findChild(QPushButton, name).icon().isNull(), name)
            start.open_project(None)
            workbench = start.workbench
            for name in ("backToProjects", "toggleSample", "resetView"):
                self.assertFalse(workbench.findChild(QAbstractButton, name).icon().isNull(), name)
            workbench.close()

    def test_application_style_suppresses_native_button_focus_rect(self):
        self.assertTrue(hasattr(main, "configure_ui"))
        main.configure_ui(self.app)
        button = QPushButton("Test")
        button.setCheckable(True)
        button.setChecked(True)
        before = QImage(80, 30, QImage.Format.Format_ARGB32)
        before.fill(0)
        image = before.copy()
        option = QStyleOptionFocusRect()
        option.initFrom(button)
        option.rect = image.rect()
        option.state |= QStyle.StateFlag.State_HasFocus | QStyle.StateFlag.State_KeyboardFocusChange
        with QPainter(image) as painter:
            button.style().drawPrimitive(QStyle.PrimitiveElement.PE_FrameFocusRect, option, painter, button)
        self.assertEqual(image, before)

    def test_new_dialogs_use_dark_background_and_readable_text(self):
        main.configure_ui(self.app)
        dialog = QDialog()
        palette = dialog.palette()
        self.assertLess(palette.color(QPalette.ColorRole.Window).lightness(), 64)
        self.assertGreater(palette.color(QPalette.ColorRole.WindowText).lightness(), 192)

    def test_header_uses_compact_left_aligned_text_stage_tabs(self):
        from PySide6.QtWidgets import QFrame
        from src.ui.main_window import MainWindow

        workbench = MainWindow()
        self.addCleanup(workbench.close)
        workbench.show()
        header = workbench.findChild(QFrame, "header")
        self.assertLess(header.height(), 64)
        back = workbench.findChild(QAbstractButton, "backToProjects")
        previous = back.x()
        for name in ("stagePreparation", "stageAcquisition", "stageEditing", "stageInspection", "stageReport"):
            tab = workbench.findChild(QAbstractButton, name)
            self.assertTrue(tab.icon().isNull(), name)
            self.assertGreater(tab.x(), previous, name)
            self.assertLess(tab.height(), header.height(), name)
            previous = tab.x()

    def test_primary_tools_use_large_icons_above_labels(self):
        from PySide6.QtWidgets import QToolButton
        from src.ui.main_window import MainWindow

        workbench = MainWindow()
        self.addCleanup(workbench.close)
        for name in ("locateReference", "toggleSample", "resetView"):
            tool = workbench.findChild(QToolButton, name)
            self.assertIsNotNone(tool, name)
            self.assertEqual(tool.toolButtonStyle(), Qt.ToolButtonStyle.ToolButtonTextUnderIcon, name)
            self.assertGreaterEqual(tool.iconSize().height(), 24, name)
            self.assertGreaterEqual(tool.minimumHeight(), 60, name)

    def test_message_output_appends_timestamped_levels_and_follows_latest(self):
        from src.ui.main_window import MainWindow

        workbench = MainWindow()
        self.addCleanup(workbench.close)
        workbench.show()
        output = workbench.findChild(QPlainTextEdit, "messageOutput")
        self.assertIsNotNone(output)
        self.assertTrue(output.isReadOnly())
        self.assertTrue(hasattr(workbench, "log_message"))
        workbench.log_message("扫描完成")
        workbench.log_message("相机连接不稳定", level="warning")
        workbench.log_message("无法读取相机", level="error")
        for index in range(40):
            workbench.log_message(f"扫描进度 {index}")
        self.app.processEvents()
        text = output.toPlainText()
        self.assertRegex(text, r"\d{2}:\d{2}:\d{2} \[信息\] 扫描完成")
        self.assertRegex(text, r"\d{2}:\d{2}:\d{2} \[警告\] 相机连接不稳定")
        self.assertRegex(text, r"\d{2}:\d{2}:\d{2} \[错误\] 无法读取相机")
        self.assertTrue(text.endswith("扫描进度 39"))
        self.assertEqual(output.verticalScrollBar().value(), output.verticalScrollBar().maximum())

    def test_message_output_clear_removes_history(self):
        from src.ui.main_window import MainWindow

        workbench = MainWindow()
        self.addCleanup(workbench.close)
        output = workbench.findChild(QPlainTextEdit, "messageOutput")
        clear = workbench.findChild(QAbstractButton, "clearMessages")
        self.assertIsNotNone(output)
        self.assertIsNotNone(clear)
        workbench.log_message("待清空的信息")
        clear.click()
        self.assertEqual(output.toPlainText(), "")

    def test_status_bar_opens_and_hides_message_panel_without_losing_logs(self):
        from src.ui.main_window import MainWindow

        workbench = MainWindow()
        self.addCleanup(workbench.close)
        workbench.show()
        output = workbench.findChild(QPlainTextEdit, "messageOutput")
        toggle = workbench.findChild(QAbstractButton, "toggleMessages")
        footer = toggle.parentWidget()
        panel = output.parentWidget()
        self.assertIsNotNone(output)
        self.assertIsNotNone(toggle)
        self.assertEqual(footer.objectName(), "footer")
        self.assertFalse(panel.isVisible())
        workbench.log_message("折叠后保留")
        toggle.click()
        self.assertTrue(panel.isVisible())
        self.assertIn("折叠后保留", output.toPlainText())
        toggle.click()
        self.assertFalse(panel.isVisible())
        self.assertTrue(footer.isVisible())

    def test_workbench_status_bar_refreshes_system_resources(self):
        from src.ui.main_window import MainWindow

        with patch("src.ui.main_window.SystemResourceSampler.sample", side_effect=[
            (None, 33), (24, 35),
        ]):
            workbench = MainWindow()
            self.addCleanup(workbench.close)
            workbench.show()
            self.assertEqual(workbench.cpu_usage.text(), "CPU —")
            self.assertEqual(workbench.memory_usage.text(), "内存 33%")
            workbench.resource_timer.timeout.emit()
            self.assertEqual(workbench.cpu_usage.text(), "CPU 24%")
            self.assertEqual(workbench.memory_usage.text(), "内存 35%")
            workbench.hide()
            self.assertFalse(workbench.resource_timer.isActive())

    def test_workbench_events_are_written_to_message_output(self):
        from src.ui.main_window import MainWindow

        workbench = MainWindow()
        self.addCleanup(workbench.close)
        output = workbench.findChild(QPlainTextEdit, "messageOutput")
        self.assertIsNotNone(output)
        workbench.findChild(QAbstractButton, "stageInspection").click()
        workbench.findChild(QAbstractButton, "toggleSample").click()
        workbench.viewport.frame_failed.emit("GPU 初始化失败")
        text = output.toPlainText()
        self.assertEqual(text.count("[信息] 当前阶段：检测"), 1)
        self.assertEqual(text.count("[信息] 模型已隐藏"), 1)
        self.assertEqual(text.count("[错误] 三维预览生成失败：GPU 初始化失败"), 1)

    def test_stage_ribbon_switches_tools_and_focuses_scan_data(self):
        from src.ui.main_window import MainWindow

        workbench = MainWindow()
        self.addCleanup(workbench.close)
        workbench.show()
        connect_camera = workbench.findChild(QAbstractButton, "connectCamera")
        self.assertTrue(connect_camera.isVisible())
        scan_action = workbench.findChild(QAbstractButton, "locateScanData")
        self.assertIsNotNone(scan_action)
        self.assertFalse(scan_action.isVisible())
        workbench.findChild(QAbstractButton, "stageAcquisition").click()
        self.assertTrue(scan_action.isVisible())
        self.assertFalse(connect_camera.isVisible())
        capture = workbench.findChild(QAbstractButton, "captureFrame")
        self.assertFalse(capture.isEnabled())
        scan_action.click()
        scan_group = workbench.tree.topLevelItem(1)
        self.assertIs(workbench.tree.currentItem(), scan_group)
        self.assertTrue(scan_group.isExpanded())
        workbench.findChild(QAbstractButton, "stageEditing").click()
        self.assertFalse(scan_action.isVisible())
        for name in ("cleanPointCloudOverlap", "filterPointCloud", "buildMesh", "removeMeshFragments", "fillMeshHoles"):
            button = workbench.findChild(QAbstractButton, name)
            self.assertTrue(button.isVisible())
            self.assertFalse(button.isEnabled())

        requests = []
        workbench.stage_tool_requested.connect(requests.append)
        workbench.set_stage_tool_available("cleanPointCloudOverlap", True)
        workbench.findChild(QAbstractButton, "cleanPointCloudOverlap").click()
        self.assertEqual(requests, ["cleanPointCloudOverlap"])

        workbench.findChild(QAbstractButton, "stageReport").click()
        self.assertFalse(scan_action.isVisible())
        self.assertTrue(workbench.findChild(QAbstractButton, "locateResults").isVisible())

    def test_preparation_imports_offline_geometry_into_the_current_tree(self):
        from src.ui.main_window import MainWindow

        with TemporaryDirectory() as directory:
            root = Path(directory)
            project = ProjectLibrary(root / "projects").create("离线测试")
            original_manifest = project.path.read_bytes()
            cloud_path = root / "新建扫描.xyz"
            cloud_path.write_text("0 0 0\n1 0 0\n0 1 0\n", encoding="ascii")
            model_path = root / "新建目录" / "reference.obj"
            model_path.parent.mkdir()
            model_path.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="ascii")
            workbench = MainWindow(project)
            self.addCleanup(workbench.close)
            workbench.show()
            tree = workbench.tree
            reference, scans = (tree.topLevelItem(index) for index in (0, 1))
            for name, source, group, file_filter in (
                ("testImportPointCloud", cloud_path, scans, "*.xyz"),
                ("testImportModel", model_path, reference, "*.obj"),
            ):
                group.setExpanded(False)
                button = workbench.findChild(QAbstractButton, name)
                self.assertIsNotNone(button)
                self.assertTrue(button.isVisible())
                with patch("src.ui.main_window.pick_file", return_value=source) as picker:
                    button.click()
                self.assertIn(file_filter, picker.call_args.args[2])
                self.assertFalse(button.isEnabled())
                with (patch("src.ui.main_window.QMessageBox.warning") as warning,
                      patch.object(workbench.project_scene, "allow", return_value=True)):
                    self.wait_for(button.isEnabled)
                    warning.assert_not_called()
                self.assertEqual(group.childCount(), 1)
                self.assertEqual(group.child(0).text(0), source.name)
                self.assertTrue(group.isExpanded())
                self.assertIs(tree.currentItem(), group.child(0))

            self.assertEqual(len(workbench.viewport.faces), 1)
            tree.setCurrentItem(scans.child(0))
            self.assertEqual(len(workbench.viewport.points), 3)
            self.assertTrue(workbench.viewport.isVisible())
            scans.child(0).setCheckState(0, Qt.CheckState.Unchecked)
            self.assertTrue(workbench.viewport.sample_visible)
            self.assertEqual(len(workbench.viewport.faces), 1)
            reference.child(0).setCheckState(0, Qt.CheckState.Checked)
            self.assertTrue(workbench.viewport.sample_visible)
            self.assertEqual(len(workbench.viewport.faces), 1)
            tree.setCurrentItem(scans.child(0))
            self.assertEqual(reference.child(0).text(0), model_path.name)
            self.assertEqual(scans.child(0).checkState(0), Qt.CheckState.Unchecked)
            self.assertEqual(len(workbench.viewport.faces), 1)
            reference.child(0).setCheckState(0, Qt.CheckState.Unchecked)
            self.assertFalse(workbench.viewport.sample_visible)
            workbench.activate_preview(scans.child(0), force=True)

            cloud_button = workbench.findChild(QAbstractButton, "testImportPointCloud")
            with patch("src.ui.main_window.pick_file", return_value=None):
                cloud_button.click()
            self.assertTrue(cloud_button.isEnabled())
            with (
                patch("src.ui.main_window.pick_file", return_value=root / "missing.xyz"),
                patch("src.ui.main_window.QMessageBox.warning") as warning,
            ):
                cloud_button.click()
                self.wait_for(cloud_button.isEnabled)
                warning.assert_called_once()
            self.assertEqual(scans.child(0).text(0), cloud_path.name)
            self.assertEqual(len(workbench.viewport.points), 3)

            replacement = root / "replacement.xyz"
            replacement.write_text("0 0 0\n1 0 0\n0 1 0\n0 0 1\n", encoding="ascii")
            with patch("src.ui.main_window.pick_file", return_value=replacement):
                cloud_button.click()
            self.wait_for(cloud_button.isEnabled)
            self.assertEqual(scans.childCount(), 1)
            self.assertEqual(scans.child(0).text(0), replacement.name)
            self.assertEqual(len(workbench.viewport.points), 4)
            self.assertEqual(reference.child(0).text(0), model_path.name)
            self.assertEqual(project.path.read_bytes(), original_manifest)
            workbench.findChild(QAbstractButton, "stageAcquisition").click()
            self.assertFalse(cloud_button.isVisible())
            workbench.close()

    def test_camera_tool_opens_device_manager_and_updates_workbench_status(self):
        from types import SimpleNamespace
        from src.ui.main_window import MainWindow

        camera = SimpleNamespace(model="RVC X", serial="RVC-001", transport="GigE", modes=("X2",))
        with patch("src.ui.camera_connection.RvcCameraSession") as session_type:
            session = session_type.return_value
            session.discover.return_value = ("v1.15", [camera])
            session.connect.return_value = (camera, "X2")
            workbench = MainWindow()
            self.addCleanup(workbench.close)
            workbench.show()
            workbench.findChild(QAbstractButton, "connectCamera").click()
            dialog = workbench.findChild(QDialog, "cameraDialog")
            self.assertIsNotNone(dialog)
            self.assertTrue(dialog.isVisible())
            connect = dialog.findChild(QAbstractButton, "openRvcCamera")
            disconnect = dialog.findChild(QAbstractButton, "closeRvcCamera")
            self.wait_for(connect.isEnabled)
            connect.click()
            self.wait_for(disconnect.isEnabled)
            session.connect.assert_called_once_with("RVC-001")
            self.assertIn("RVC X", workbench.camera_status.text())
            dialog.close()
            self.assertIn("RVC X", workbench.camera_status.text())
            workbench.findChild(QAbstractButton, "connectCamera").click()
            dialog = workbench.camera_dialog
            disconnect = dialog.findChild(QAbstractButton, "closeRvcCamera")
            self.assertTrue(disconnect.isEnabled())
            disconnect.click()
            self.wait_for(lambda: workbench.camera_status.text() == "相机未连接")
            dialog.close()
            workbench.close()
            self.wait_for(lambda: not workbench.isVisible())
            session.shutdown.assert_called_once()

    def test_project_tree_draws_the_selected_groups_disclosure_indicator(self):
        from src.ui.main_window import MainWindow

        main.configure_ui(self.app)
        workbench = MainWindow()
        self.addCleanup(workbench.close)
        workbench.show()
        tree = workbench.tree
        group = tree.topLevelItem(1)
        tree.collapseItem(group)
        self.app.processEvents()
        item_rect = tree.visualItemRect(group)
        indicator = item_rect.adjusted(-tree.indentation(), 0, -item_rect.width(), 0)
        unselected = tree.viewport().grab(indicator).toImage()
        tree.setCurrentItem(group)
        self.app.processEvents()
        image = tree.viewport().grab(indicator).toImage()
        self.assertEqual(image, unselected)
        self.assertTrue(any(
            image.pixelColor(x, y).lightness() > 165
            for x in range(image.width()) for y in range(image.height())
        ))
        QTest.mouseClick(tree.viewport(), Qt.MouseButton.LeftButton, pos=indicator.center())
        self.assertTrue(group.isExpanded())

    def test_project_tree_preserves_expansion_and_model_visibility(self):
        with TemporaryDirectory() as directory:
            start = main.create_start_window(Path(directory))
            self.addCleanup(start.close)
            demo, = start.library.list_projects()
            start.open_project(demo)
            workbench = start.workbench
            reference = workbench.tree.topLevelItem(0)
            self.assertGreater(reference.font(0).weight(), reference.child(0).font(0).weight())
            workbench.tree.collapseItem(reference)
            self.assertFalse(reference.isExpanded())
            workbench.tree.expandItem(reference)
            self.assertTrue(reference.isExpanded())
            reference.child(0).setCheckState(0, Qt.CheckState.Unchecked)
            self.assertFalse(workbench.viewport.sample_visible)
            workbench.close()

    def test_settings_dialog_keeps_project_library_visible(self):
        with TemporaryDirectory() as directory:
            start = main.create_start_window(Path(directory))
            self.addCleanup(start.close)
            project = start.library.create("轴套检测")
            start.refresh_projects()
            start.show()

            files = start.findChild(QPushButton, "sessionFilesNav")
            settings = start.findChild(QPushButton, "settingsNav")
            self.assertIsNotNone(files)
            self.assertIsNotNone(settings)
            self.assertTrue(files.isChecked())
            self.assertTrue(start.project_list.isVisible())
            self.assertGreater(settings.y(), files.y())

            settings.click()
            dialog = start.findChild(QDialog, "generalSettings")
            self.assertIsNotNone(dialog)
            self.assertTrue(dialog.isVisible())
            location = dialog.findChild(QLineEdit, "projectDirectory")
            self.assertTrue(location.isVisible())
            self.assertEqual(Path(location.text()), Path(directory))
            self.assertTrue(start.project_list.isVisible())
            dialog.reject()

            files.click()
            self.assertTrue(start.project_list.isVisible())
            item, = start.project_list.findItems(project.name, Qt.MatchFlag.MatchExactly)
            start.project_list.setCurrentItem(item)
            start.findChild(QPushButton, "openSelectedProject").click()
            self.assertEqual(start.workbench.project, project)
            start.workbench.close()

    def test_render_preferences_persist_and_control_cpu_preview(self):
        import numpy as np
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QComboBox, QSpinBox
        from src.project.geometry import PointCloud
        from src.ui.render_settings import RenderSettings
        from src.ui.start_window import StartWindow
        from src.ui.viewport import PartViewport

        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "config.ini"
            start = StartWindow(ProjectLibrary(root / "projects"), QSettings(str(path), QSettings.Format.IniFormat))
            self.addCleanup(start.close)
            start.show()
            start.findChild(QPushButton, "settingsNav").click()
            dialog = start.findChild(QDialog, "generalSettings")
            mode = dialog.findChild(QComboBox, "renderMode")
            self.assertIsNotNone(mode)
            self.assertEqual(mode.currentData(), "auto")
            mode.setCurrentIndex(mode.findData("gpu"))
            dialog.findChild(QSpinBox, "dragPointCount").setValue(3)
            dialog.findChild(QSpinBox, "settledPointCount").setValue(5)
            dialog.findChild(QPushButton, "saveSettings").click()
            restored = RenderSettings.load(QSettings(str(path), QSettings.Format.IniFormat))
            self.assertEqual(restored, RenderSettings("gpu", 3, 5))
            self.app.processEvents()
            start.findChild(QPushButton, "settingsNav").click()
            reopened = next(dialog for dialog in start.findChildren(QDialog, "generalSettings") if dialog.isVisible())
            reopened.findChild(QSpinBox, "dragPointCount").setValue(1)
            reopened.reject()
            self.assertEqual(RenderSettings.load(start.settings_store), restored)

            cloud = PointCloud(np.zeros((12, 3), dtype=np.float32))
            viewport = PartViewport((), cloud, render_settings=RenderSettings("cpu", 3, 5))
            self.addCleanup(viewport.close)
            self.assertEqual(len(viewport.points), 12)
            self.assertEqual(len(viewport.interaction_points), 3)
            self.assertEqual(len(viewport.settled_points), 5)

    def test_existing_gpu_preference_migrates_to_automatic(self):
        from PySide6.QtCore import QSettings
        from src.ui.render_settings import RenderSettings

        with TemporaryDirectory() as directory:
            store = QSettings(str(Path(directory) / "settings.ini"), QSettings.Format.IniFormat)
            store.setValue("render/gpuEnabled", True)
            self.assertTrue(hasattr(RenderSettings.load(store), "mode"))
            self.assertEqual(RenderSettings.load(store).mode, "auto")
            store.setValue("render/gpuEnabled", False)
            self.assertEqual(RenderSettings.load(store).mode, "cpu")

    def test_checked_projects_can_be_loaded_and_switched(self):
        with TemporaryDirectory() as directory:
            start = main.create_start_window(Path(directory))
            self.addCleanup(start.close)
            source = Path(directory) / "B.xyz"
            source.write_text("0 0 0\n1 0 0\n", encoding="ascii")
            imported, _ = start.library.import_asset(source, "point_cloud")
            projects = [start.library.create("A"), imported]
            start.refresh_projects()
            start.show()
            self.assertTrue(start.isMaximized())
            for project in projects:
                item, = start.project_list.findItems(project.name, Qt.MatchFlag.MatchExactly)
                item.setCheckState(Qt.CheckState.Checked)
            button = start.findChild(QPushButton, "openSelectedProject")
            self.assertTrue(button.isEnabled())
            button.click()
            self.wait_for(lambda: start.workbench is not None)
            first = start.workbench
            self.assertEqual(first.project, projects[0])
            self.assertTrue(first.isMaximized())
            self.assertFalse(start.isVisible())
            menu = first.findChild(QPushButton, "batchProjects").menu()
            menu.actions()[1].trigger()
            self.assertEqual(start.workbench.project, projects[1])
            self.assertTrue(start.workbench.isMaximized())
            self.assertFalse(first.isVisible())
            self.assertEqual(len(start.workbench.viewport.points), 2)
            self.wait_for(lambda: start.workbench.viewport.frame is not None)
            start.workbench.close()
            self.assertTrue(start.isMaximized())

    def test_checked_delete_preserves_unselected_project_and_source(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.xyz"
            source.write_text("0 0 0\n1 0 0\n", encoding="ascii")
            start = main.create_start_window(root / "projects")
            self.addCleanup(start.close)
            imported, _ = start.library.import_asset(source, "point_cloud")
            self.assertEqual(imported.path.name, "project.rvcproj")
            self.assertEqual(imported.asset.path.parent, imported.path.parent / "data")
            self.assertEqual(imported.asset.path.read_bytes(), source.read_bytes())
            preview = imported.asset.path.with_suffix(".preview.png")
            preview.write_bytes(b"cached preview")
            empty = start.library.create("empty")
            start.refresh_projects()
            for project in (imported, empty):
                item, = start.project_list.findItems(project.name, Qt.MatchFlag.MatchExactly)
                item.setCheckState(Qt.CheckState.Checked)
            button = start.findChild(QPushButton, "deleteSelectedProjects")
            self.assertTrue(button.isEnabled())
            with patch("src.ui.start_window.QMessageBox.question", return_value=QMessageBox.StandardButton.No):
                button.click()
            self.assertTrue(imported.path.exists())
            with patch("src.ui.start_window.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
                button.click()
            self.wait_for(lambda: not button.isEnabled() and start.loading_task is None)
            self.assertFalse(imported.path.exists())
            self.assertFalse(imported.asset.path.exists())
            self.assertFalse(empty.path.exists())
            self.assertTrue(source.exists())
            trash = start.library.directory / ".trash"
            self.assertFalse(imported.path.parent.exists())
            archived, = trash.glob(f"*/{imported.path.parent.name}/{imported.path.name}")
            self.assertTrue(start.library.load(archived).asset.path.is_file())
            self.assertEqual((archived.parent / "data" / preview.name).read_bytes(), b"cached preview")
            self.assertEqual(len(start.library.list_projects()), 1)

    def test_legacy_import_keeps_data_with_manifest_when_trashed(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            library = ProjectLibrary(root)
            project_id = "a" * 32
            manifest = root / f"{project_id}.rvcproj"
            data = root / project_id / "geometry.xyz"
            data.parent.mkdir()
            data.write_bytes(b"0 0 0\n1 0 0\n")
            manifest.write_text(json.dumps({
                "version": 1,
                "name": "legacy",
                "asset": {"kind": "point_cloud", "path": f"{project_id}/geometry.xyz", "name": "original.xyz"},
            }), encoding="utf-8")
            project, = library.list_projects()
            self.assertEqual(project.asset.path, data)
            self.assertEqual(library.trash_projects([manifest]), [])
            self.assertFalse(manifest.exists())
            self.assertFalse(data.exists())
            archived, = (root / ".trash").glob(f"*/{manifest.name}")
            self.assertEqual(library.load(archived).asset.path.read_bytes(), b"0 0 0\n1 0 0\n")

    def test_new_project_folder_can_move_as_a_unit(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "scan.xyz"
            source.write_bytes(b"0 0 0\n")
            library = ProjectLibrary(root / "projects")
            imported, _ = library.import_asset(source, "point_cloud")
            self.assertNotEqual(imported.path.parent, library.directory)
            destination = root / "backup"
            imported.path.parent.rename(destination)
            restored = library.load(destination / imported.path.name)
            self.assertEqual(restored.asset.path, destination / "data" / "geometry.xyz")
            self.assertEqual(restored.asset.path.read_bytes(), source.read_bytes())

    def test_startup_and_project_round_trip(self):
        with TemporaryDirectory() as directory:
            self.assertTrue(hasattr(main, "create_start_window"))
            start = main.create_start_window(Path(directory))
            self.addCleanup(start.close)
            start.show()
            self.assertTrue(start.isVisible())
            self.assertIsNone(start.workbench)

            project = start.library.create("轴套检测")
            with patch.object(start, "close", wraps=start.close) as close_center:
                start.open_project(project)
                close_center.assert_called_once_with()
            workbench = start.workbench
            self.assertIsNone(workbench.parentWidget())
            self.assertFalse(start.isVisible())
            self.assertTrue(workbench.isVisible())
            self.assertIn("轴套检测", workbench.windowTitle())
            self.assertFalse(workbench.viewport.sample_visible)
            workbench.findChild(QAbstractButton, "backToProjects").click()
            self.assertTrue(start.isVisible())
            self.assertIn(project, start.library.list_projects())
            item, = start.project_list.findItems(project.name, Qt.MatchFlag.MatchExactly)
            start.project_list.itemActivated.emit(item)
            self.assertEqual(start.workbench.project, project)
            start.workbench.close()

    def test_demo_is_installed_and_opens_from_its_preview_card(self):
        with TemporaryDirectory() as directory:
            self.assertTrue(hasattr(main, "create_start_window"))
            start = main.create_start_window(Path(directory))
            self.addCleanup(start.close)
            start.show()
            self.assertIsNone(start.findChild(QPushButton, "openDemo"))
            demo, = start.library.list_projects()
            self.assertTrue(demo.path.is_file())
            self.assertEqual(demo.path.parent, Path(directory))
            card, = start.project_list.findItems(demo.name, Qt.MatchFlag.MatchExactly)
            self.assertFalse(card.data(PREVIEW_ROLE).isNull())
            start.project_list.itemActivated.emit(card)
            workbench = start.workbench
            self.assertEqual(workbench.project, demo)
            self.assertTrue(workbench.viewport.sample_visible)
            splitter = workbench.findChild(QSplitter, "workspaceSplitter")
            self.assertEqual(splitter.count(), 2)
            self.assertEqual(splitter.widget(1).geometry().right(), splitter.contentsRect().right())
            workbench.findChild(QAbstractButton, "stageAcquisition").click()
            self.assertEqual(workbench.stage_index, 1)
            workbench.close()
            reopened = main.create_start_window(Path(directory))
            self.addCleanup(reopened.close)
            self.assertEqual(reopened.library.list_projects(), [demo])
