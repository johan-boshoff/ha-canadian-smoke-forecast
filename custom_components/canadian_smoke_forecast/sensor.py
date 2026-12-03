"""Small forecast summaries; never observations or independent data fetchers."""
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE, EntityCategory, UnitOfDensity
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from ._vendor.canadian_smoke.models import Location
from .const import DEVICE_MODEL, DOMAIN
from .projection import project_forecast


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([
        SmokeForecastSensor(entry.runtime_data, entry),
        *(SmokeSummarySensor(entry.runtime_data, entry, key) for key in SUMMARIES),
    ])


def ha_timestamp(value):
    """Show a response timestamp with a '+00:00' offset, like other HA attributes.

    The action response itself keeps the 'Z' form.
    """
    return dt_util.parse_datetime(value).isoformat() if value else None


def entity_status(status: str) -> str:
    """HA reserves 'unavailable' for an entity it cannot read.

    The schema-v1 action keeps status 'unavailable'; HA entities report 'no_data'.
    """
    return 'no_data' if status == 'unavailable' else status


# Sensor unit uses HA's symbol (U+03BC); the action keeps its schema-v1 'µg/m³'.
PM25_UNIT = UnitOfDensity.MICROGRAMS_PER_CUBIC_METER


class SmokeEntity(CoordinatorEntity, SensorEntity):
    """One device per location; entities carry a short translated name after it."""
    _attr_attribution = 'Data Source: Environment and Climate Change Canada'
    _attr_has_entity_name = True
    # No state_class: values are rolling forecasts, not measurements, so they stay
    # out of long-term statistics.

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, context=entry.entry_id)
        self.entry = entry
        self.entry_id = entry.entry_id
        # The device takes the location's title; renames are applied in __init__.py.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name=entry.title,
            model=DEVICE_MODEL, entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def snapshot(self):
        snapshot = self.coordinator.data.get(self.entry_id)
        location = Location(self.entry.data[CONF_LATITUDE], self.entry.data[CONF_LONGITUDE])
        return snapshot if snapshot and snapshot.requested_location == location else None

    @property
    def view(self):
        return project_forecast(
            self.snapshot,
            Location(self.entry.data[CONF_LATITUDE], self.entry.data[CONF_LONGITUDE]),
            dt_util.utcnow(), self.coordinator.collector.policy.stale_after,
        )

    def troubleshooting(self, snapshot):
        """Sanitized codes that tell a cooldown, a failure and missing data apart."""
        cooldown = snapshot.cooldown_until if snapshot else None
        error = (self.coordinator.last_error if self.coordinator.last_error == 'scheduler_stopped'
                 else self.coordinator.collection_errors.get(self.entry_id))
        return {
            'cooldown_until': cooldown.isoformat() if cooldown and cooldown > dt_util.utcnow() else None,
            'collection_error': error,
            'requests_last_24h': snapshot.requests.daily_used if snapshot else None,
        }


class SmokeForecastSensor(SmokeEntity):
    _attr_native_unit_of_measurement = PM25_UNIT
    _attr_translation_key = 'pm25_forecast'

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = entry.entry_id + '_pm25_forecast'

    @property
    def available(self):
        return self.view['forecast'][0]['usable']

    @property
    def native_value(self):
        first = self.view['forecast'][0]
        return first['pm25'] if first['usable'] else None

    @property
    def extra_state_attributes(self):
        snapshot = self.snapshot
        view = self.view
        first = view['forecast'][0]
        attributes = {
            'forecast_status': entity_status(view['status']),
            'stale': view['stale'],
            'first_hour_available': first['usable'],
            'completeness': view['completeness'],
            'forecast_valid_time': ha_timestamp(first['valid_time']),
            'model_run': ha_timestamp(view['model_run']),
            'retrieved_at': ha_timestamp(first['retrieved_at']),
            'snapshot_evaluated_at': ha_timestamp(view['snapshot_evaluated_at']),
            'source_kind': view['source_kind'],
            'valid_hours': view['window']['available_hours'],
            'missing_hours': view['window']['missing_hours'],
            'warnings': view['warnings'],
            'description': 'Model forecast of total near-surface PM2.5 associated with forest-fire and vegetation-fire plumes; not an observation or AQHI.',
        }
        # HA hides these while this sensor is unavailable; the status sensor keeps them.
        attributes.update(self.troubleshooting(snapshot))
        attributes['requests_this_collection'] = snapshot.requests.requests if snapshot else None
        return attributes


# key (also the translation key and unique ID suffix): (unit, device class, category,
# enabled by default). Names are in strings.json, icons in icons.json.
SUMMARIES = {
    'peak_pm25': (PM25_UNIT, None, None, True),
    'forecast_status': (None, SensorDeviceClass.ENUM, EntityCategory.DIAGNOSTIC, True),
    'peak_time': (None, SensorDeviceClass.TIMESTAMP, None, False),
    'forecast_coverage': ('h', None, EntityCategory.DIAGNOSTIC, False),
    'model_initialization': (None, SensorDeviceClass.TIMESTAMP, EntityCategory.DIAGNOSTIC, False),
}


class SmokeSummarySensor(SmokeEntity):
    def __init__(self, coordinator, entry, key):
        super().__init__(coordinator, entry)
        self.key = key
        unit, device_class, category, enabled = SUMMARIES[key]
        self._attr_translation_key = key
        self._attr_unique_id = entry.entry_id + '_' + key
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_entity_category = category
        self._attr_entity_registry_enabled_default = enabled
        if key == 'forecast_status':
            # Translated states; 'unavailable' stays reserved for real entity failure.
            self._attr_options = ['ok', 'partial', 'stale', 'no_data']

    @property
    def available(self):
        # Status and coverage remain meaningful even when the coordinator has no data.
        return self.native_value is not None

    @property
    def native_value(self):
        view = self.view
        if self.key == 'peak_pm25':
            return view['summary']['peak_pm25']
        if self.key == 'forecast_status':
            return entity_status(view['status'])
        if self.key == 'forecast_coverage':
            return view['window']['available_hours']
        value = view['summary']['peak_valid_time'] if self.key == 'peak_time' else view['model_run']
        return dt_util.parse_datetime(value) if value else None

    @property
    def extra_state_attributes(self):
        view = self.view
        if self.key == 'peak_pm25':
            return {**view['summary'], **view['window'], 'model_run': view['model_run']}
        if self.key == 'forecast_status':
            # Always available, so these remain inspectable when concentrations are not.
            return {**view['window'], 'model_run': view['model_run'], 'stale': view['stale'],
                    'first_hour_available': view['forecast'][0]['usable'],
                    **self.troubleshooting(self.snapshot)}
        if self.key == 'forecast_coverage':
            return {**view['window'], 'model_run': view['model_run'], 'stale': view['stale']}
        return None
