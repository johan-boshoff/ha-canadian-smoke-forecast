"""ECCC GeoMet wildfire-smoke plume forecasts; no Home Assistant dependency."""
from ._version import __version__
from .client import GeoMetClient
from .models import Forecast, ForecastBatch, Location
from .errors import GeoMetError

__all__ = ["GeoMetClient", "Forecast", "ForecastBatch", "Location", "GeoMetError"]

from .collector import CollectionPolicy, ForecastCollector, Snapshot
from .storage import JSONStore

__all__ += ["CollectionPolicy", "ForecastCollector", "Snapshot", "JSONStore"]
