from dataclasses import dataclass, field
import math


@dataclass(frozen=True)
class QualityThresholds:
    min_valid_points: int = 1000
    min_markers: int = 3
    max_rms_mm: float = 2.0

    def validate(self):
        if (
            type(self.min_valid_points) is not int
            or self.min_valid_points < 1
            or type(self.min_markers) is not int
            or not 0 <= self.min_markers <= 24
        ):
            raise ValueError("有效点或圆点阈值无效。")
        if (
            isinstance(self.max_rms_mm, bool)
            or not isinstance(self.max_rms_mm, (int, float))
            or not math.isfinite(self.max_rms_mm)
            or not 0.001 <= self.max_rms_mm <= 100
        ):
            raise ValueError("配准 RMS 阈值无效。")


@dataclass(frozen=True)
class AcquisitionPlan:
    mode: str
    frame_count: int = 12
    interval_s: float = 1.0
    start_angle_deg: float = 0.0
    angle_step_deg: float = 30.0
    settle_s: float = 0.3
    thresholds: QualityThresholds = field(default_factory=QualityThresholds)

    def __post_init__(self):
        self.validate()

    @classmethod
    def timed(cls, frame_count=12, interval_s=1.0, thresholds=QualityThresholds()):
        return cls("timed", frame_count=frame_count, interval_s=interval_s, thresholds=thresholds)

    @classmethod
    def turntable(
        cls, frame_count=12, start_angle_deg=0.0, angle_step_deg=30.0,
        settle_s=0.3, thresholds=QualityThresholds(),
    ):
        return cls(
            "turntable", frame_count=frame_count, start_angle_deg=start_angle_deg,
            angle_step_deg=angle_step_deg, settle_s=settle_s, thresholds=thresholds,
        )

    def validate(self):
        if self.mode not in ("timed", "turntable"):
            raise ValueError("采集模式无效。")
        if type(self.frame_count) is not int or not 1 <= self.frame_count <= 200:
            raise ValueError("采集帧数必须为 1–200。")
        self._validate_number("定时间隔", self.interval_s, 0, 3600)
        self._validate_number("起始角度", self.start_angle_deg, -math.inf, math.inf)
        if self.mode == "turntable":
            self._validate_number("角度步进", self.angle_step_deg, 0.001, 360)
            self._validate_number("稳定等待", self.settle_s, 0, 60)
            angles = self.angles(validate=False)
            if len(set(angles)) != len(angles):
                raise ValueError("采集计划包含重复角度。")
        if not isinstance(self.thresholds, QualityThresholds):
            raise ValueError("质量阈值类型无效。")
        self.thresholds.validate()

    @staticmethod
    def _validate_number(name, value, minimum, maximum):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not minimum <= value <= maximum
        ):
            raise ValueError(f"{name}无效。")

    def angles(self, *, validate=True):
        if validate:
            self.validate()
        if self.mode != "turntable":
            return ()
        return tuple(
            round((self.start_angle_deg + index * self.angle_step_deg) % 360.0, 9)
            for index in range(self.frame_count)
        )
