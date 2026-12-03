"""Public immutable models; times are UTC and concentrations are predictions."""
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import math
from typing import Literal

LAYER = "RAQDPS.Sfc_PM2.5-WildfireSmokePlume"


def utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("A timezone-aware timestamp is required")
    return value.astimezone(timezone.utc)


def stamp(value: datetime) -> str:
    return utc(value).isoformat().replace("+00:00", "Z")


def plain(value):
    """Convert asdict() output to JSON-compatible values, with times as UTC 'Z' strings."""
    if isinstance(value, datetime):
        return stamp(value)
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(v) for v in value]
    return value


@dataclass(frozen=True)
class Location:
    latitude: float
    longitude: float

    def __post_init__(self) -> None:
        for value, limit in ((self.latitude, 90), (self.longitude, 180)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or abs(value) > limit:
                raise ValueError("Invalid geographic coordinate")


@dataclass(frozen=True)
class Dimension:
    expression: str
    values: tuple[datetime, ...]
    default: datetime | None


@dataclass(frozen=True)
class Capabilities:
    layer: str
    time: Dimension
    reference_time: Dimension
    retrieved_at: datetime


@dataclass(frozen=True)
class Forecast:
    datetime: datetime
    model_run: datetime
    requested_location: Location
    sampled_location: Location
    raw_value: float
    pm25: float
    title: str | None
    classification: str | None
    retrieved_at: datetime
    raw_unit: str = "kg/m³"
    unit: str = "µg/m³"


@dataclass(frozen=True)
class HourResult:
    datetime: datetime
    value: Forecast | None = None
    error: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class ForecastBatch:
    model_run: datetime | None
    requested_location: Location
    retrieved_at: datetime
    forecast: tuple[HourResult, ...]
    status: Literal["ok", "partial", "unavailable"]
    stale: bool
    capabilities: Capabilities
    source: str = "Environment and Climate Change Canada"
    model: str = "RAQDPS"
    layer: str = LAYER
    unit: str = "µg/m³"

    def to_dict(self) -> dict:
        return plain(asdict(self))
