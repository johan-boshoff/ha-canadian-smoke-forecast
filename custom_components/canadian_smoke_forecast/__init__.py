"""Canadian smoke forecast integration."""
import asyncio
import logging
from awesomeversion import AwesomeVersion
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntry, ConfigEntryChange
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, Platform, __version__
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.loader import async_get_integration
from homeassistant.exceptions import ConfigEntryNotReady, ConfigEntryError
from ._vendor.canadian_smoke import Location
from ._vendor.canadian_smoke.errors import GeoMetError
from ._vendor.canadian_smoke.models import LAYER
from .const import DOMAIN, MAX_LOCATIONS, MIN_HA_VERSION
from .coordinator import SmokeCoordinator
from .services import async_register_actions

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    async_register_actions(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    async with hass.data.setdefault(DOMAIN + '_lifecycle_lock', asyncio.Lock()):
        return await _async_setup_entry(hass, entry)


async def _async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if AwesomeVersion(__version__) < AwesomeVersion(MIN_HA_VERSION):
        raise ConfigEntryError(f'Requires Home Assistant {MIN_HA_VERSION} or newer')
    coordinator = hass.data.get(DOMAIN)
    if coordinator is None:
        # Read the installed manifest's version for the User-Agent.
        integration = await async_get_integration(hass, DOMAIN)
        coordinator = hass.data[DOMAIN] = SmokeCoordinator(hass)
        coordinator.collector.client.user_agent = (
            f'HomeAssistant-CanadianSmokeForecast/{integration.version} (layer={LAYER})'
        )
        coordinator.set_installation_seed(entry.entry_id)
        # Stop collecting when Home Assistant stops. HA's helper registers a one-time
        # listener and clears its handle before calling async_shutdown, so nothing
        # here needs to unsubscribe it.
        await coordinator.async_register_shutdown()
    try:
        await coordinator.add_location(entry.entry_id, Location(entry.data[CONF_LATITUDE], entry.data[CONF_LONGITUDE]))
        entry.runtime_data = coordinator
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except (GeoMetError, OSError) as exc:
        _LOGGER.error("Forecast cache load failed (%s); preserved without reset", type(exc).__name__)
        await coordinator.remove_location(entry.entry_id)
        if not coordinator.locations:
            await coordinator.async_shutdown()
            hass.data.pop(DOMAIN, None)
        raise ConfigEntryNotReady('Forecast cache could not be safely loaded; see logs') from exc
    except BaseException:
        await coordinator.remove_location(entry.entry_id)
        if not coordinator.locations:
            await coordinator.async_shutdown()
            hass.data.pop(DOMAIN, None)
        raise
    if len(coordinator.locations) > MAX_LOCATIONS:
        # Existing installations keep every entry; new entries are refused by the flow.
        _LOGGER.warning(
            '%d forecast locations share one request budget sized for %d; '
            'forecasts may be incomplete', len(coordinator.locations), MAX_LOCATIONS)
    entry.async_on_unload(_async_follow_title(hass, entry))
    coordinator.start()
    return True


@callback
def _async_follow_title(hass: HomeAssistant, entry: ConfigEntry):
    """Keep the location's device named after the entry title.

    Reconfigure reloads the entry, but Rename in the entry menu only changes the
    title, so follow every entry update. A name the user gave the device wins.
    """
    @callback
    def changed(change: ConfigEntryChange, changed_entry: ConfigEntry) -> None:
        if change is not ConfigEntryChange.UPDATED or changed_entry.entry_id != entry.entry_id:
            return
        registry = dr.async_get(hass)
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
            if (DOMAIN, entry.entry_id) in device.identifiers and device.name != entry.title:
                registry.async_update_device(device.id, name=entry.title)

    return async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, changed)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    async with hass.data.setdefault(DOMAIN + '_lifecycle_lock', asyncio.Lock()):
        return await _async_unload_entry(hass, entry)


async def _async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    coordinator = entry.runtime_data
    if len(coordinator.locations) == 1:
        # Cancel live requests before waiting for the cycle lock.
        await coordinator.async_shutdown()
    await coordinator.remove_location(entry.entry_id)
    if not coordinator.locations:
        hass.data.pop(DOMAIN, None)
    return True
