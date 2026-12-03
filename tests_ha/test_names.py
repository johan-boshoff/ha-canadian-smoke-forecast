"""A device per location, short translated entity names, and upgrades from 0.3.2."""
import json

from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.entity_registry import RegistryEntryDisabler

from test_integration import DOMAIN, ROOT, entry, http, setup  # noqa: F401

COMPONENT = ROOT / 'custom_components' / DOMAIN
# key: (entity ID a new install gets for location 'Edmonton', short name, enabled by default)
NEW = {
    'pm25_forecast': ('sensor.edmonton_wildfire_smoke_pm2_5', 'Wildfire smoke PM2.5', True),
    'peak_pm25': ('sensor.edmonton_peak_wildfire_smoke_pm2_5', 'Peak wildfire smoke PM2.5', True),
    'forecast_status': ('sensor.edmonton_forecast_status', 'Forecast status', True),
    'peak_time': ('sensor.edmonton_peak_time', 'Peak time', False),
    'forecast_coverage': ('sensor.edmonton_available_forecast_hours', 'Available forecast hours', False),
    'model_initialization': ('sensor.edmonton_model_run', 'Model run', False),
}
# key: entity ID that 0.3.2 created for location 'Edmonton', from its long names
OLD = {
    'pm25_forecast': 'sensor.edmonton_wildfire_smoke_forecast_pm2_5',
    'peak_pm25': 'sensor.edmonton_peak_forecast_pm2_5_among_available_hours',
    'forecast_status': 'sensor.edmonton_forecast_status',
    'peak_time': 'sensor.edmonton_forecast_peak_time',
    'forecast_coverage': 'sensor.edmonton_available_forecast_hours',
    'model_initialization': 'sensor.edmonton_model_initialization',
}


def entities(hass, e):
    return {item.unique_id.removeprefix(e.entry_id + '_'): item
            for item in er.async_get(hass).entities.values() if item.config_entry_id == e.entry_id}


def device(hass, e):
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), e.entry_id)
    assert len(devices) == 1
    return devices[0]


async def test_new_location_gets_a_device_and_short_names(hass, http):
    e = entry(hass)
    await setup(hass, e)
    location = device(hass, e)
    assert location.identifiers == {(DOMAIN, e.entry_id)}
    assert (location.name, location.model, location.manufacturer) == (
        'Edmonton', 'RAQDPS wildfire smoke forecast', None)
    assert location.entry_type is dr.DeviceEntryType.SERVICE
    items = entities(hass, e)
    assert set(items) == set(NEW)
    for key, (entity_id, name, enabled) in NEW.items():
        item = items[key]
        assert (item.entity_id, item.device_id, item.has_entity_name) == (entity_id, location.id, True)
        assert (item.translation_key, item.original_name) == (key, name)
        assert (item.disabled_by is None) is enabled
        assert item.icon is None and item.original_icon is None  # Icons come from icons.json.
        if enabled:
            assert hass.states.get(entity_id).name == 'Edmonton ' + name
    await hass.config_entries.async_unload(e.entry_id)


async def test_upgrade_from_0_3_2_keeps_entity_ids(hass, http):
    e = entry(hass)
    registry = er.async_get(hass)
    for key, entity_id in OLD.items():
        # As 0.3.2 registered them: no device, full names, three disabled by default.
        registry.async_get_or_create(
            'sensor', DOMAIN, e.entry_id + '_' + key, config_entry=e,
            suggested_object_id=entity_id.removeprefix('sensor.'), has_entity_name=False,
            original_name='Edmonton ' + entity_id.removeprefix('sensor.edmonton_').replace('_', ' '),
            disabled_by=None if NEW[key][2] else RegistryEntryDisabler.INTEGRATION)
    await setup(hass, e)
    location = device(hass, e)
    items = entities(hass, e)
    for key, entity_id in OLD.items():
        item = items[key]
        assert item.entity_id == entity_id  # Automations, dashboards and history keep working.
        assert (item.device_id, item.has_entity_name, item.original_name) == (location.id, True, NEW[key][1])
        assert (item.disabled_by is None) is NEW[key][2]
    assert hass.states.get(OLD['pm25_forecast']).name == 'Edmonton Wildfire smoke PM2.5'
    assert len(registry.entities) == len(OLD)
    await hass.config_entries.async_unload(e.entry_id)


async def test_device_follows_location_title(hass, http):
    e = entry(hass)
    await setup(hass, e)
    status = NEW['forecast_status'][0]
    # Rename in the entry menu changes only the title, without a reload.
    hass.config_entries.async_update_entry(e, title='Cabin')
    await hass.async_block_till_done()
    assert device(hass, e).name == 'Cabin'
    assert hass.states.get(status).name == 'Cabin Forecast status'
    assert entities(hass, e)['forecast_status'].entity_id == status
    # A name the user gives the device wins over the title.
    dr.async_get(hass).async_update_device(device(hass, e).id, name_by_user='Lake house')
    await hass.async_block_till_done()
    hass.config_entries.async_update_entry(e, title='Cottage')
    await hass.async_block_till_done()
    assert hass.states.get(status).name == 'Lake house Forecast status'
    # Unrelated entries and changes leave the device alone.
    other = entry(hass, 'Calgary', 51.05, -114.07)
    await setup(hass, other)
    hass.config_entries.async_update_entry(other, title='Banff')
    await hass.async_block_till_done()
    assert (device(hass, e).name, device(hass, other).name) == ('Cottage', 'Banff')
    await hass.config_entries.async_unload(other.entry_id)
    await hass.config_entries.async_unload(e.entry_id)
    # Once unloaded, the location no longer follows its title.
    hass.config_entries.async_update_entry(e, title='Unloaded')
    await hass.async_block_till_done()
    assert device(hass, e).name == 'Cottage'


def test_every_entity_has_a_name_and_known_icons():
    strings = json.loads((COMPONENT / 'strings.json').read_text())['entity']['sensor']
    icons = json.loads((COMPONENT / 'icons.json').read_text())['entity']['sensor']
    assert {key: value['name'] for key, value in strings.items()} == {k: v[1] for k, v in NEW.items()}
    assert set(icons) <= set(NEW)
    assert set(icons['forecast_status']['state']) == set(strings['forecast_status']['state'])
    assert (COMPONENT / 'translations/en.json').read_bytes() == (COMPONENT / 'strings.json').read_bytes()
