"""HA-managed path with durable request-accounting storage."""
from homeassistant.core import HomeAssistant
from ._vendor.canadian_smoke.storage import JSONStore
from .const import DOMAIN


class ForecastStorage(JSONStore):
    """Installation-wide ledger; never removed when a location is unloaded."""

    def __init__(self, hass: HomeAssistant):
        super().__init__(hass.config.path('.storage', DOMAIN + '.json'))
