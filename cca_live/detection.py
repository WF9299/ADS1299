"""Confirm a CCA candidate only after consecutive qualifying windows."""
from dataclasses import dataclass


@dataclass(frozen=True)
class DetectionSettings:
    min_rho: float = 2.20
    min_margin: float = 0.050
    min_windows: int = 2

    def __post_init__(self) -> None:
        if not 0 <= self.min_rho <= 20 or not 0 <= self.min_margin <= 20:
            raise ValueError("门限与差值门限须在 0–20 内")
        if type(self.min_windows) is not int or not 1 <= self.min_windows <= 20:
            raise ValueError("连续窗口数须为 1–20 的整数")


S2_DEFAULT_DETECTION = DetectionSettings(min_rho=1.60, min_margin=0.060, min_windows=2)
NORM_DEFAULT_DETECTION = DetectionSettings(min_rho=2.20, min_margin=0.050, min_windows=2)
CLASSIC_DEFAULT_DETECTION = DetectionSettings(min_rho=0.240, min_margin=0.005, min_windows=2)


def default_detection(method: str) -> DetectionSettings:
    """Return recommended detection thresholds for the selected CCA method."""
    if method == "classic_cca":
        return CLASSIC_DEFAULT_DETECTION
    if method == "norm_cca":
        return NORM_DEFAULT_DETECTION
    return S2_DEFAULT_DETECTION


@dataclass(frozen=True)
class Decision:
    order: tuple[int, ...] = ()
    margin: float | None = None
    consecutive: int = 0
    confirmed_index: int | None = None
    below_rho: bool = False
    below_margin: bool = False


class FrequencyGate:
    def __init__(self, settings: DetectionSettings):
        self.settings = settings
        self._candidate = None
        self._consecutive = 0

    def update(self, scores: tuple[float, ...]) -> Decision:
        if not scores:
            self._candidate = None
            self._consecutive = 0
            return Decision()

        order = tuple(sorted(range(len(scores)), key=scores.__getitem__, reverse=True))
        winner = order[0]
        margin = scores[winner] - scores[order[1]] if len(order) >= 2 else None
        below_rho = scores[winner] < self.settings.min_rho
        below_margin = margin is not None and margin < self.settings.min_margin
        if below_rho or below_margin:
            self._candidate = None
            self._consecutive = 0
        else:
            self._consecutive = self._consecutive + 1 if self._candidate == winner else 1
            self._candidate = winner

        confirmed = winner if self._consecutive >= self.settings.min_windows else None
        return Decision(order, margin, self._consecutive, confirmed, below_rho, below_margin)
