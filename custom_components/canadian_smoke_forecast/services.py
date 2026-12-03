"""Read-only forecast action. Registration survives individual entry unloads."""
import voluptuous as vol

from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import config_validation as cv, service
from homeassistant.util import dt as dt_util

from ._vendor.canadian_smoke.models import Location
from .const import DOMAIN
from .projection import project_forecast


def async_register_actions(hass: HomeAssistant) -> None:
    """Register once at domain setup, without capturing a runtime coordinator."""
    async def get_forecast(call: ServiceCall) -> dict:
        entry = service.async_get_config_entry(hass, DOMAIN, call.data['config_entry_id'])
        coordinator = entry.runtime_data
        response = project_forecast(
            coordinator.data.get(entry.entry_id),
            Location(entry.data[CONF_LATITUDE], entry.data[CONF_LONGITUDE]),
            dt_util.utcnow(), coordinator.collector.policy.stale_after,
        )
        return {**response, 'config_entry_id': entry.entry_id, 'location_name': entry.title}

    hass.services.async_register(
        DOMAIN, 'get_forecast', get_forecast,
        schema=vol.Schema({vol.Required('config_entry_id'): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
