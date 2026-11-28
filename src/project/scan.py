from dataclasses import dataclass


SCAN_ALGORITHMS = {
    "features": "特征拼接",
    "markers": "标记点拼接",
    "turntable": "转台标定拼接",
}
LEGACY_ALGORITHMS = {"global_markers": "全局标记点拼接", None: "无需拼接"}


@dataclass(frozen=True)
class ScanSettings:
    algorithm: str | None

    def __post_init__(self):
        if self.algorithm is not None and (
            not isinstance(self.algorithm, str)
            or self.algorithm not in SCAN_ALGORITHMS and self.algorithm not in LEGACY_ALGORITHMS
        ):
            raise ValueError("工程文件的拼接算法无效。")

    @property
    def algorithm_label(self):
        if self.algorithm in SCAN_ALGORITHMS:
            return SCAN_ALGORITHMS[self.algorithm]
        return LEGACY_ALGORITHMS[self.algorithm]
