from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFormLayout, QLabel, QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from src.acquisition.plans import AcquisitionPlan, QualityThresholds


class AcquisitionSetupDialog(QDialog):
    def __init__(self, plan=None, parent=None, *, start=False):
        super().__init__(parent)
        plan = plan or AcquisitionPlan.timed()
        self.setObjectName("acquisitionSetupDialog")
        self.setWindowTitle("自动采集方案")
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.mode = QComboBox()
        self.mode.setObjectName("acquisitionMode")
        self.mode.addItem("固定帧数与时间间隔", "timed")
        self.mode.addItem("模拟转台按角度采集", "turntable")
        self.mode.setCurrentIndex(self.mode.findData(plan.mode))
        form.addRow("采集模式", self.mode)
        self.frame_count = QSpinBox()
        self.frame_count.setRange(1, 200)
        self.frame_count.setValue(plan.frame_count)
        form.addRow("采集帧数", self.frame_count)
        self.interval_seconds = QDoubleSpinBox()
        self.interval_seconds.setRange(0, 3600)
        self.interval_seconds.setDecimals(2)
        self.interval_seconds.setSuffix(" 秒")
        self.interval_seconds.setValue(plan.interval_s)
        form.addRow("帧后等待", self.interval_seconds)
        self.start_angle = QDoubleSpinBox()
        self.start_angle.setRange(-3600, 3600)
        self.start_angle.setDecimals(3)
        self.start_angle.setSuffix(" °")
        self.start_angle.setValue(plan.start_angle_deg)
        form.addRow("起始角度", self.start_angle)
        self.angle_step = QDoubleSpinBox()
        self.angle_step.setRange(0.001, 360)
        self.angle_step.setDecimals(3)
        self.angle_step.setSuffix(" °")
        self.angle_step.setValue(plan.angle_step_deg)
        form.addRow("角度步进", self.angle_step)
        self.settle_seconds = QDoubleSpinBox()
        self.settle_seconds.setRange(0, 60)
        self.settle_seconds.setDecimals(2)
        self.settle_seconds.setSuffix(" 秒")
        self.settle_seconds.setValue(plan.settle_s)
        form.addRow("到位稳定等待", self.settle_seconds)
        self.min_valid_points = QSpinBox()
        self.min_valid_points.setRange(1, 1_000_000_000)
        self.min_valid_points.setValue(plan.thresholds.min_valid_points)
        form.addRow("最少有效点", self.min_valid_points)
        self.min_markers = QSpinBox()
        self.min_markers.setRange(0, 24)
        self.min_markers.setValue(plan.thresholds.min_markers)
        form.addRow("最少有效圆点", self.min_markers)
        self.max_rms = QDoubleSpinBox()
        self.max_rms.setRange(0.001, 100)
        self.max_rms.setDecimals(3)
        self.max_rms.setSuffix(" mm")
        self.max_rms.setValue(plan.thresholds.max_rms_mm)
        form.addRow("最大配准 RMS", self.max_rms)
        self.error = QLabel()
        self.error.setObjectName("acquisitionSetupError")
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        self.button_box.button(QDialogButtonBox.StandardButton.Ok).setText(
            "开始采集" if start else "保存方案"
        )
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

    def plan(self):
        thresholds = QualityThresholds(
            self.min_valid_points.value(), self.min_markers.value(), self.max_rms.value(),
        )
        if self.mode.currentData() == "turntable":
            return AcquisitionPlan.turntable(
                frame_count=self.frame_count.value(),
                start_angle_deg=self.start_angle.value(),
                angle_step_deg=self.angle_step.value(),
                settle_s=self.settle_seconds.value(),
                thresholds=thresholds,
            )
        return AcquisitionPlan.timed(
            frame_count=self.frame_count.value(),
            interval_s=self.interval_seconds.value(),
            thresholds=thresholds,
        )

    def accept(self):
        try:
            self.plan()
        except ValueError as error:
            self.error.setText(str(error))
            return
        super().accept()


class QualityDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("acquisitionQualityDialog")
        self.setWindowTitle("采集质量检查")
        self.resize(820, 480)
        layout = QVBoxLayout(self)
        self.summary = QLabel()
        self.summary.setObjectName("qualitySummary")
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.details = QTableWidget(0, 7)
        self.details.setObjectName("qualityFrames")
        self.details.setHorizontalHeaderLabels(("帧", "角度", "有效点", "圆点", "RMS", "状态", "警告与错误"))
        self.details.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.details.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.details.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.details, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def set_summary(self, summary, frames):
        self.details.setRowCount(0)
        if summary is None:
            self.summary.setText("暂无采集任务记录。")
            return
        self.summary.setText(
            f"质量结果：{'通过' if summary.passed else '警告'}\n"
            f"计划 {summary.planned} 帧 · 成功 {summary.succeeded} 帧 · 失败 {summary.failed} 帧 · "
            f"完成 {summary.completion_percent:.1f}%\n"
            f"有效点不足 {summary.insufficient_points} 帧 · 圆点不足 {summary.insufficient_markers} 帧 · "
            f"最大 RMS {summary.max_rms_mm:.3f} mm" if summary.max_rms_mm is not None else
            f"质量结果：{'通过' if summary.passed else '警告'}\n"
            f"计划 {summary.planned} 帧 · 成功 {summary.succeeded} 帧 · 失败 {summary.failed} 帧 · "
            f"完成 {summary.completion_percent:.1f}%\n"
            f"有效点不足 {summary.insufficient_points} 帧 · 圆点不足 {summary.insufficient_markers} 帧 · 最大 RMS 不适用"
        )
        self.details.setRowCount(len(frames))
        for row, frame in enumerate(frames):
            values = (
                str(frame.index + 1),
                "—" if frame.angle_deg is None else f"{frame.angle_deg:g}°",
                "—" if frame.valid_points is None else f"{frame.valid_points:,}",
                "—" if frame.valid_markers is None else f"{frame.valid_markers}/{frame.total_markers or 0}",
                "—" if frame.rms_mm is None else f"{frame.rms_mm:.3f} mm",
                "失败" if frame.error else "已保存",
                "；".join(value for value in (frame.warning, frame.error) if value),
            )
            for column, value in enumerate(values):
                self.details.setItem(row, column, QTableWidgetItem(value))
