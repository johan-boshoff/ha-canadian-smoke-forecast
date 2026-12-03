"""Real HA action, registry and reconfiguration tests with mocked upstream."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import service
from homeassistant.util import dt as dt_util

from test_integration import DOMAIN, entry, http, setup  # noqa: F401


async def forecast(hass, config_entry_id):
    return await hass.services.async_call(DOMAIN, 'get_forecast',
        {'config_entry_id': config_entry_id}, blocking=True, return_response=True)


def registered(hass, e):
    return {item.unique_id.removeprefix(e.entry_id + '_'): item
            for item in er.async_get(hass).entities.values() if item.config_entry_id == e.entry_id}


async def reconfigure(hass, e, data):
    flow = await hass.config_entries.flow.async_init(DOMAIN,
        context={'source': 'reconfigure', 'entry_id': e.entry_id})
    assert flow['step_id'] == 'reconfigure'
    return await hass.config_entries.flow.async_configure(flow['flow_id'], data)


async def test_action_schema_zero_io_and_missing(hass, http, monkeypatch):
    e = entry(hass)
    c = await setup(hass, e)
    await c.cycle(cache_only=False)
    before = c.storage.path.read_bytes()
    snapshot = c.data[e.entry_id]
    original = snapshot.to_dict()
    deadline = c.network_at
    def forbidden(*args, **kwargs):
        raise AssertionError('Read interface attempted I/O')
    with monkeypatch.context() as guard:
        for target, method in [(c.collector, 'collect'), (c.storage, 'load'), (c.storage, 'save'),
                               (c.storage, 'transaction'), (http[0], 'get')]:
            guard.setattr(target, method, forbidden)
        for _ in range(3):
            result = await forecast(hass, e.entry_id)
            assert result['schema_version'] == 1 and result['config_entry_id'] == e.entry_id
            assert result['location_name'] == 'Edmonton'
            assert result['status'] == 'ok'
            assert len(result['forecast']) == 6
            assert any(row['pm25'] == 0 for row in result['forecast'])
            assert result == json.loads(json.dumps(result))
        c.async_set_updated_data({})
        result = await forecast(hass, e.entry_id)
        assert result['status'] == 'unavailable'
        assert all(row['pm25'] is None for row in result['forecast'])
    assert c.network_at == deadline and len(http[1]) == 7
    assert c.storage.path.read_bytes() == before
    assert snapshot.to_dict() == original
    await hass.config_entries.async_unload(e.entry_id)


async def test_action_selection_and_lifecycle(hass, http):
    a = entry(hass)
    c = await setup(hass, a)
    b = entry(hass, 'Calgary', 51, -114)
    await setup(hass, b)
    await c.cycle(cache_only=False)
    for e in (a, b):
        assert (await forecast(hass, e.entry_id))['requested_location']['latitude'] == e.data['latitude']
    for invalid in ['not-an-entry']:
        with pytest.raises(ServiceValidationError):
            await forecast(hass, invalid)
    from ha_test_compat import MockConfigEntry
    wrong = MockConfigEntry(domain='other', data={})
    wrong.add_to_hass(hass)
    with pytest.raises(ServiceValidationError):
        await forecast(hass, wrong.entry_id)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(DOMAIN, 'get_forecast', {}, blocking=True, return_response=True)
    await hass.config_entries.async_unload(a.entry_id)
    with pytest.raises(ServiceValidationError):
        await forecast(hass, a.entry_id)
    assert (await forecast(hass, b.entry_id))['status'] == 'ok'
    await hass.config_entries.async_unload(b.entry_id)
    assert hass.services.has_service(DOMAIN, 'get_forecast')
    restored = await setup(hass, a)
    assert restored is not c
    assert (await forecast(hass, a.entry_id))['status'] == 'ok'
    assert len(http[1]) == 13
    descriptions = await service.async_get_all_descriptions(hass)
    assert descriptions[DOMAIN]['get_forecast']['fields']['config_entry_id']['selector'] == {
        'config_entry': {'integration': DOMAIN}}
    await hass.config_entries.async_unload(a.entry_id)


async def test_action_atomic_snapshot_replacement(hass, http):
    e = entry(hass)
    c = await setup(hass, e)
    await c.cycle(cache_only=False)
    original = c.data[e.entry_id]
    missing = replace(original, forecast=tuple(replace(h, value=None) for h in original.forecast))
    async def replace_data():
        for snap in (missing, original) * 10:
            c.async_set_updated_data({e.entry_id: snap})
            await asyncio.sleep(0)
    async def read():
        for _ in range(20):
            view = await forecast(hass, e.entry_id)
            assert view['window']['available_hours'] in (0, 6)
    await asyncio.gather(replace_data(), read())
    assert len(http[1]) == 7
    await hass.config_entries.async_unload(e.entry_id)


async def test_entities_defaults_optional_and_no_io(hass, http, monkeypatch):
    from custom_components.canadian_smoke_forecast.sensor import SmokeForecastSensor, SmokeSummarySensor, SUMMARIES
    e = entry(hass)
    c = await setup(hass, e)
    await c.cycle(cache_only=False)
    items = registered(hass, e)
    assert len(items) == 6
    assert {key for key, item in items.items() if item.disabled_by is None} == {'pm25_forecast', 'peak_pm25', 'forecast_status'}
    registry = er.async_get(hass)
    for key in ('peak_time', 'forecast_coverage', 'model_initialization'):
        assert items[key].disabled_by == er.RegistryEntryDisabler.INTEGRATION
        registry.async_update_entity(items[key].entity_id, disabled_by=None)
    await hass.config_entries.async_reload(e.entry_id)
    await hass.async_block_till_done()
    c = e.runtime_data
    assert len([s for s in hass.states.async_all('sensor') if s.state != 'unavailable']) == 6
    def forbidden(*args, **kwargs):
        raise AssertionError('Entity performed I/O')
    with monkeypatch.context() as guard:
        guard.setattr(c.collector, 'collect', forbidden)
        guard.setattr(c.storage, 'load', forbidden)
        guard.setattr(c.storage, 'save', forbidden)
        guard.setattr(http[0], 'get', forbidden)
        for sensor in [SmokeForecastSensor(c, e), *(SmokeSummarySensor(c, e, key) for key in SUMMARIES)]:
            assert sensor.available
            assert sensor.native_value is not None
            attrs = sensor.extra_state_attributes or {}
            assert 'forecast' not in attrs
            assert sensor.state_class is None
    assert registered(hass, e)['pm25_forecast'].unique_id == e.entry_id + '_pm25_forecast'
    await hass.config_entries.async_unload(e.entry_id)
    assert not c._listeners and c.task is None


async def test_summary_states_and_boundary(hass, http, freezer):
    from custom_components.canadian_smoke_forecast.sensor import SmokeForecastSensor, SmokeSummarySensor
    e = entry(hass)
    c = await setup(hass, e)
    await c.cycle(cache_only=False)
    # Stop scheduled work; deliberately inspect an aging in-memory window.
    await c.async_shutdown()
    snap = c.data[e.entry_id]
    zero = replace(snap, forecast=tuple(replace(h, value=replace(h.value, pm25=0)) for h in snap.forecast))
    c.async_set_updated_data({e.entry_id: zero})
    peak = SmokeSummarySensor(c, e, 'peak_pm25')
    status = SmokeSummarySensor(c, e, 'forecast_status')
    assert peak.native_value == 0 and peak.available
    assert status.native_value == 'ok'
    partial = replace(zero, forecast=(replace(zero.forecast[0], value=None), *zero.forecast[1:]))
    c.async_set_updated_data({e.entry_id: partial})
    assert status.native_value == 'partial'
    assert peak.native_value == 0 and not peak.extra_state_attributes['complete_window']
    assert not SmokeForecastSensor(c, e).available
    c.async_set_updated_data({e.entry_id: replace(partial, stale=True)})
    assert status.native_value == 'stale' and status.available
    assert not peak.available
    assert SmokeSummarySensor(c, e, 'forecast_coverage').native_value == 5
    assert SmokeSummarySensor(c, e, 'model_initialization').available
    c.async_set_updated_data({e.entry_id: zero})
    freezer.move_to('2026-11-01T01:00:00Z')
    assert (await forecast(hass, e.entry_id))['window']['available_hours'] == 5
    assert SmokeForecastSensor(c, e).extra_state_attributes['forecast_valid_time'] == '2026-11-01T02:00:00+00:00'
    c.async_set_updated_data({})
    assert status.available and status.native_value == 'no_data'
    await hass.config_entries.async_unload(e.entry_id)


@pytest.mark.parametrize('coords', [(float('nan'), 0), (90, 0), (0, 180), (float('inf'), 0)])
async def test_reconfigure_invalid_unchanged(hass, http, coords):
    e = entry(hass)
    c = await setup(hass, e)
    original = (dict(e.data), e.title, e.unique_id, c.task)
    result = await reconfigure(hass, e, {'name': 'Bad', 'latitude': coords[0], 'longitude': coords[1]})
    assert result['errors'] == {'base': 'invalid_location'}
    assert (dict(e.data), e.title, e.unique_id, c.task) == original
    assert http[1] == []
    await hass.config_entries.async_unload(e.entry_id)


def prefix(device_name):
    from awesomeversion import AwesomeVersion
    from homeassistant.const import __version__
    return device_name + ' ' if AwesomeVersion(__version__) >= AwesomeVersion('2026.11.0') else ''


async def test_reconfigure_name_identity_and_reload(hass, http):
    e = entry(hass)
    c = await setup(hass, e)
    await c.cycle(cache_only=False)
    registry = er.async_get(hass)
    items = registered(hass, e)
    registry.async_update_entity(items['pm25_forecast'].entity_id, name='My forecast')
    before = c.storage.path.read_bytes()
    original_ids = {k: (v.unique_id, v.entity_id) for k, v in items.items()}
    old_task = c.task
    for name in ('Home', 'Work', 'Home'):
        result = await reconfigure(hass, e, {**e.data, 'name': name})
        assert result['reason'] == 'reconfigure_successful'
        await hass.async_block_till_done()
        assert e.state is ConfigEntryState.LOADED and e.title == name
        assert {k: (v.unique_id, v.entity_id) for k, v in registered(hass, e).items()} == original_ids
        assert e.runtime_data.storage.path.read_bytes() == before
        assert (await forecast(hass, e.entry_id))['location_name'] == name
        # The user's entity name is kept. HA 2026.11 and newer show it after the device
        # name, which follows the title.
        assert hass.states.get(items['pm25_forecast'].entity_id).name == prefix(name) + 'My forecast'
    assert old_task.done() and c.task is None and not c._listeners
    assert len(http[1]) == 7
    await hass.config_entries.async_unload(e.entry_id)


async def test_reconfigure_coordinates_preserve_shared_state(hass, http):
    a = entry(hass)
    c = await setup(hass, a)
    b = entry(hass, 'Calgary', 51, -114)
    await setup(hass, b)
    await c.cycle(cache_only=False)
    # Persist a real cooldown in the temporary test cache.
    state = await c.storage.load()
    state.cooldown_until = dt_util.utcnow() + timedelta(hours=2)
    async with c.storage.transaction():
        await c.storage.save(state)
    before = c.storage.path.read_bytes()
    b_snapshot = c.data[b.entry_id]
    task = c.task
    old_ids = {k: v.entity_id for k, v in registered(hass, a).items()}
    result = await reconfigure(hass, a, {'name': 'Moved', 'latitude': 52, 'longitude': -110})
    assert result['reason'] == 'reconfigure_successful'
    await hass.async_block_till_done()
    assert a.runtime_data is c and b.runtime_data is c and c.task is task
    assert c.data[b.entry_id] is b_snapshot
    view = await forecast(hass, a.entry_id)
    assert view['status'] == 'unavailable' and view['requested_location']['latitude'] == 52
    assert (await forecast(hass, b.entry_id))['status'] == 'ok'
    assert c.data[a.entry_id].cooldown_until == state.cooldown_until
    assert c.storage.path.read_bytes() == before and len(http[1]) == 13
    assert {k: v.entity_id for k, v in registered(hass, a).items()} == old_ids
    from custom_components.canadian_smoke_forecast.config_flow import location_identity
    assert a.unique_id == location_identity(c.locations[a.entry_id])
    await reconfigure(hass, a, {'name': 'Edmonton', 'latitude': 53.54, 'longitude': -113.5})
    await hass.async_block_till_done()
    assert (await forecast(hass, a.entry_id))['status'] == 'ok'
    assert c.storage.path.read_bytes() == before and len(http[1]) == 13
    await hass.config_entries.async_unload(a.entry_id)
    assert c.task is task and not task.done()
    await hass.config_entries.async_unload(b.entry_id)
    assert c.task is None and not c._listeners


async def test_duplicate_disabled_location_and_new_flow(hass, http):
    from homeassistant.config_entries import ConfigEntryDisabler
    a = entry(hass)
    await setup(hass, a)
    b = entry(hass, 'Zero', 0, 0)
    await hass.config_entries.async_set_disabled_by(b.entry_id, ConfigEntryDisabler.USER)
    original = dict(a.data)
    result = await reconfigure(hass, a, {'latitude': -0.0, 'longitude': 0.0})
    assert result['reason'] == 'already_configured' and dict(a.data) == original
    result = await hass.config_entries.flow.async_init(DOMAIN, context={'source':'user'},
        data={'latitude': -0.0, 'longitude': 0.0})
    assert result['reason'] == 'already_configured'
    await hass.config_entries.async_unload(a.entry_id)


async def test_old_coordinate_guard_before_reload(hass, http):
    from custom_components.canadian_smoke_forecast.sensor import SmokeForecastSensor
    e = entry(hass)
    c = await setup(hass, e)
    await c.cycle(cache_only=False)
    hass.config_entries.async_update_entry(e, data={**e.data, 'latitude': 52})
    view = await forecast(hass, e.entry_id)
    assert view['status'] == 'unavailable' and view['model_run'] is None
    assert not SmokeForecastSensor(c, e).available
    await hass.config_entries.async_unload(e.entry_id)


async def test_simultaneous_reconfigure_same_coordinates(hass, http):
    a = entry(hass)
    c = await setup(hass, a)
    b = entry(hass, 'Calgary', 51, -114)
    await setup(hass, b)
    flows = [await hass.config_entries.flow.async_init(DOMAIN,
        context={'source':'reconfigure', 'entry_id': e.entry_id}) for e in (a, b)]
    results = await asyncio.gather(*(
        hass.config_entries.flow.async_configure(f['flow_id'],
            {'latitude': 52, 'longitude': -110, 'name': 'Moved'}) for f in flows))
    await hass.async_block_till_done()
    assert sum(r.get('reason') == 'reconfigure_successful' for r in results) == 1
    assert any(r.get('reason') in ('already_configured', 'already_in_progress') for r in results)
    assert sum(e.data['latitude'] == 52 for e in (a, b)) == 1
    assert c is a.runtime_data is b.runtime_data
    assert http[1] == []
    await hass.config_entries.async_unload(a.entry_id)
    await hass.config_entries.async_unload(b.entry_id)


async def test_noop_reconfigure_does_not_reload(hass, http):
    from custom_components.canadian_smoke_forecast.config_flow import location_identity
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke.models import Location
    e = entry(hass)
    c = await setup(hass, e)
    hass.config_entries.async_update_entry(e, unique_id=location_identity(Location(53.54, -113.5)))
    task = c.task
    with patch.object(hass.config_entries, 'async_schedule_reload') as reload:
        result = await reconfigure(hass, e, dict(e.data))
        assert result['reason'] == 'reconfigure_successful'
        reload.assert_not_called()
    assert c.task is task and http[1] == []
    await hass.config_entries.async_unload(e.entry_id)


async def test_reconfigure_reload_failure_retains_ledger(hass, http):
    e = entry(hass)
    c = await setup(hass, e)
    await c.cycle(cache_only=False)
    before = c.storage.path.read_bytes()
    with patch('custom_components.canadian_smoke_forecast.storage.ForecastStorage.load',
               side_effect=OSError('simulated read failure')):
        result = await reconfigure(hass, e, {**e.data, 'latitude': 52})
        assert result['reason'] == 'reconfigure_successful'
        await hass.async_block_till_done()
        assert e.state is ConfigEntryState.SETUP_RETRY
        assert e.data['latitude'] == 52
        with pytest.raises(ServiceValidationError):
            await forecast(hass, e.entry_id)
        assert c.storage.path.read_bytes() == before and len(http[1]) == 7
    assert await hass.config_entries.async_reload(e.entry_id)
    await hass.async_block_till_done()
    assert (await forecast(hass, e.entry_id))['status'] == 'unavailable'
    assert c.storage.path.read_bytes() == before
    await hass.config_entries.async_unload(e.entry_id)


async def test_reconfigure_waits_for_collection(hass, http):
    e = entry(hass)
    c = await setup(hass, e)
    await c.cycle(cache_only=False)
    await c._cycle_lock.acquire()
    work = asyncio.create_task(reconfigure(hass, e, {'name': 'Moved', 'latitude': 52, 'longitude': -110}))
    try:
        await asyncio.sleep(0)
        assert e.data['latitude'] == 53.54
        assert (await forecast(hass, e.entry_id))['requested_location']['latitude'] == 53.54
    finally:
        c._cycle_lock.release()
    assert (await work)['reason'] == 'reconfigure_successful'
    await hass.async_block_till_done()
    view = await forecast(hass, e.entry_id)
    assert view['requested_location']['latitude'] == 52 and view['status'] == 'unavailable'
    assert len(http[1]) == 7 and c.task is None
    await hass.config_entries.async_unload(e.entry_id)


def state_of(hass, e, key):
    """Read an entity's state from HA's state machine, as automations see it."""
    return hass.states.get(registered(hass, e)[key].entity_id)


async def test_status_states_distinguish_no_data_cooldown_failure_and_entity_failure(hass, http, freezer, monkeypatch):
    from homeassistant.const import STATE_UNAVAILABLE
    session, calls, _ = http
    e = entry(hass)
    c = await setup(hass, e)
    await c.async_shutdown()  # Drive collection explicitly.
    ids = {key: item.entity_id for key, item in registered(hass, e).items()}
    assert ids['forecast_status'] == 'sensor.edmonton_forecast_status'
    assert registered(hass, e)['forecast_status'].unique_id == e.entry_id + '_forecast_status'

    # Working integration, no forecast values yet: available entity reporting no_data.
    status = state_of(hass, e, 'forecast_status')
    assert status.state == 'no_data'
    assert status.attributes['options'] == ['ok', 'partial', 'stale', 'no_data']
    assert status.attributes['missing_hours'] == 6 and status.attributes['first_hour_available'] is False
    assert status.attributes['cooldown_until'] is None and status.attributes['collection_error'] is None
    assert state_of(hass, e, 'pm25_forecast').state == STATE_UNAVAILABLE
    assert state_of(hass, e, 'peak_pm25').state == STATE_UNAVAILABLE
    assert (await forecast(hass, e.entry_id))['status'] == 'unavailable'  # Schema v1 unchanged.

    # Upstream cooldown: visible on the status entity while concentrations are unavailable.
    state = await c.storage.load()
    state.cooldown_until = dt_util.utcnow() + timedelta(hours=2)
    async with c.storage.transaction():
        await c.storage.save(state)
    await c.cycle(cache_only=False)  # The gate refuses every request.
    await hass.async_block_till_done()
    status = state_of(hass, e, 'forecast_status')
    assert status.state == 'no_data' and calls == []
    assert status.attributes['cooldown_until'] == state.cooldown_until.isoformat()
    assert status.attributes['collection_error'] is None
    main = state_of(hass, e, 'pm25_forecast')
    assert main.state == STATE_UNAVAILABLE and 'cooldown_until' not in main.attributes

    # Collection failure: a sanitized code, no cooldown.
    state = await c.storage.load()
    state.cooldown_until = None
    async with c.storage.transaction():
        await c.storage.save(state)
    freezer.tick(timedelta(minutes=16))  # Past the refused discovery's retry delay.
    original = session.get
    def offline(url, **kwargs):
        original(url, **kwargs)  # Keep the fixture's reservation-before-dispatch check.
        raise TimeoutError()
    monkeypatch.setattr(session, 'get', offline)
    c.collector.client.sleep = AsyncMock()
    await c.cycle(cache_only=False)
    await hass.async_block_till_done()
    status = state_of(hass, e, 'forecast_status')
    assert status.state == 'no_data' and status.attributes['cooldown_until'] is None
    assert status.attributes['collection_error'] == 'discovery_network_error'
    assert status.attributes['requests_last_24h'] == 3
    # A cache-only refresh does not hide the failure of the last network attempt.
    await c.cycle(cache_only=True)
    await hass.async_block_till_done()
    assert state_of(hass, e, 'forecast_status').attributes['collection_error'] == 'discovery_network_error'

    # Recovery, including a legitimate numeric zero for the first hour.
    monkeypatch.setattr(session, 'get', original)
    freezer.tick(timedelta(minutes=16))  # Past the discovery retry delay.
    await c.cycle(cache_only=False)
    await hass.async_block_till_done()
    status = state_of(hass, e, 'forecast_status')
    assert status.state == 'ok' and status.attributes['collection_error'] is None
    main = state_of(hass, e, 'pm25_forecast')
    assert main.state == '0.0' and main.attributes['forecast_status'] == 'ok'
    assert main.attributes['unit_of_measurement'] == 'μg/m³'  # HA's symbol (U+03BC).
    assert state_of(hass, e, 'peak_pm25').state == '25.0'
    assert (await forecast(hass, e.entry_id))['unit'] == 'µg/m³'  # Schema v1 unchanged.

    # Genuine entity unavailability: HA itself cannot read the entity.
    assert await hass.config_entries.async_unload(e.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(ids['forecast_status']).state == STATE_UNAVAILABLE


async def test_status_shows_storage_failure_when_snapshot_is_withheld(hass, http, monkeypatch):
    e = entry(hass)
    c = await setup(hass, e)
    await c.async_shutdown()
    async def fail(_state):
        raise OSError('disk failure')
    with monkeypatch.context() as broken:
        broken.setattr(c.storage, 'save', fail)
        await c.cycle(cache_only=False)
        await hass.async_block_till_done()
    status = state_of(hass, e, 'forecast_status')
    assert status.state == 'no_data' and status.attributes['collection_error'] == 'storage_error'
    assert http[1] == []  # Fail closed: the failed reservation never dispatched.
    await c.cycle(cache_only=True)  # Storage works again.
    await hass.async_block_till_done()
    assert state_of(hass, e, 'forecast_status').attributes['collection_error'] is None
    await hass.config_entries.async_unload(e.entry_id)


@pytest.mark.parametrize('first_hour_in_fresh_run', [True, False])
async def test_fresh_partial_run_reaches_sensor_and_action(hass, http, freezer, first_hour_in_fresh_run):
    """Neither run complete: the fresh run's usable hours win over stale presence."""
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke.collector import requested_times
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke.models import (
        Capabilities, Dimension, Forecast, Location)
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke.parsing import timestamp
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke.storage import key
    e = entry(hass)
    c = await setup(hass, e)
    await c.async_shutdown()
    freezer.move_to('2026-11-02T13:10:00+00:00')
    at = dt_util.utcnow()
    location = Location(53.54, -113.5)
    stale_run, fresh_run = timestamp('2026-11-01T12:00:00Z'), timestamp('2026-11-02T00:00:00Z')
    wanted = requested_times(at, 6)
    fresh_hours = range(4) if first_hour_in_fresh_run else range(1, 5)
    state = await c.storage.load()
    for run, hours, raw in ((stale_run, range(5), 2.5e-8), (fresh_run, fresh_hours, 1e-8)):
        for index in hours:
            state.values[key(location, run, wanted[index])] = Forecast(
                wanted[index], run, location, Location(53.5112, -113.4694), raw, raw * 1e9,
                None, None, at - timedelta(minutes=30))
    valid = tuple(fresh_run + timedelta(hours=i) for i in range(73))
    state.metadata = Capabilities('RAQDPS.Sfc_PM2.5-WildfireSmokePlume',
        Dimension(','.join(t.isoformat() for t in valid), valid, None),
        Dimension(f'{stale_run.isoformat()},{fresh_run.isoformat()}', (stale_run, fresh_run), None),
        at - timedelta(minutes=5))
    async with c.storage.transaction():
        await c.storage.save(state)
    await c.cycle(cache_only=True)
    await hass.async_block_till_done()
    assert c.data[e.entry_id].model_run == fresh_run
    view = await forecast(hass, e.entry_id)
    assert view['model_run'] == '2026-11-02T00:00:00Z' and view['status'] == 'partial' and not view['stale']
    assert view['window']['usable_hours'] == 4
    assert {row['pm25'] for row in view['forecast'] if row['pm25'] is not None} == {10.0}
    assert state_of(hass, e, 'forecast_status').state == 'partial'
    assert state_of(hass, e, 'peak_pm25').state == '10.0'
    main = state_of(hass, e, 'pm25_forecast')
    first = view['forecast'][0]
    assert first['valid_time'] == '2026-11-02T14:00:00Z'
    if first_hour_in_fresh_run:
        assert first['usable'] and first['pm25'] == 10.0
        assert main.state == '10.0' and main.attributes['model_run'] == '2026-11-02T00:00:00+00:00'
        assert main.attributes['forecast_valid_time'] == '2026-11-02T14:00:00+00:00'
    else:
        # Never substituted from the stale run or from a later hour.
        assert first['pm25'] is None and not first['usable'] and first['error'] == 'unavailable'
        assert main.state == 'unavailable'
    await hass.config_entries.async_unload(e.entry_id)


async def add_location(hass, latitude, name=None):
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={'source': 'user'})
    if flow['type'] != 'form':
        return flow
    return await hass.config_entries.flow.async_configure(
        flow['flow_id'], {'latitude': latitude, 'longitude': -110, 'name': name or f'L{latitude}'})


async def test_location_limit_fourth_fifth_disabled_and_reconfigure(hass, http):
    from homeassistant.config_entries import ConfigEntryDisabler
    from custom_components.canadian_smoke_forecast.const import MAX_LOCATIONS
    assert MAX_LOCATIONS == 4
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={'source': 'user'})
    assert flow['description_placeholders'] == {'max_locations': '4'}
    await hass.config_entries.flow.async_configure(flow['flow_id'], {'latitude': 50, 'longitude': -110})
    for latitude in (51, 52, 53):  # The fourth entry is still accepted.
        assert (await add_location(hass, latitude))['type'] == 'create_entry'
    await hass.async_block_till_done()
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 4 and all(x.state is ConfigEntryState.LOADED for x in entries)
    refused = await add_location(hass, 54)
    assert refused['type'] == 'abort' and refused['reason'] == 'too_many_locations'
    assert refused['description_placeholders'] == {'max_locations': '4', 'daily_requests': '200'}
    direct = await hass.config_entries.flow.async_init(DOMAIN, context={'source': 'user'},
        data={'latitude': 54, 'longitude': -110})
    assert direct['reason'] == 'too_many_locations'
    # Rename, coordinate edit and reload remain available at the limit.
    assert (await reconfigure(hass, entries[0], {'name': 'Renamed', 'latitude': 50, 'longitude': -110}))['reason'] == 'reconfigure_successful'
    assert (await reconfigure(hass, entries[1], {'name': 'Moved', 'latitude': 45, 'longitude': -75}))['reason'] == 'reconfigure_successful'
    await hass.async_block_till_done()
    assert entries[0].title == 'Renamed' and entries[1].data['latitude'] == 45
    assert await hass.config_entries.async_reload(entries[2].entry_id)
    # A disabled entry keeps its slot: it can be re-enabled without this flow.
    await hass.config_entries.async_set_disabled_by(entries[3].entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert (await add_location(hass, 54))['reason'] == 'too_many_locations'
    # Removal frees a slot.
    await hass.config_entries.async_remove(entries[3].entry_id)
    await hass.async_block_till_done()
    assert (await add_location(hass, 54))['type'] == 'create_entry'
    await hass.async_block_till_done()
    assert len(http[1]) == 0
    for item in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_unload(item.entry_id)


async def test_overlapping_flows_cannot_both_claim_last_slot(hass, http):
    for latitude in (50, 51, 52):
        assert (await add_location(hass, latitude))['type'] == 'create_entry'
    flows = [await hass.config_entries.flow.async_init(DOMAIN, context={'source': 'user'}) for _ in range(2)]
    assert all(flow['type'] == 'form' for flow in flows)
    results = await asyncio.gather(*(hass.config_entries.flow.async_configure(
        flow['flow_id'], {'latitude': 60 + i, 'longitude': -110}) for i, flow in enumerate(flows)))
    await hass.async_block_till_done()
    assert sorted(r['type'] for r in results) == ['abort', 'create_entry']
    assert next(r for r in results if r['type'] == 'abort')['reason'] == 'too_many_locations'
    assert len(hass.config_entries.async_entries(DOMAIN)) == 4
    from custom_components.canadian_smoke_forecast.config_flow import PENDING
    assert not hass.data.get(PENDING)  # Reservations end with their flows.
    for item in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_unload(item.entry_id)


async def test_entry_being_set_up_is_counted_once(hass, http):
    # HA adds the entry, sets it up and only then removes its flow, so the entry and
    # its flow's reservation both exist while setup runs.
    import custom_components.canadian_smoke_forecast as integration
    from custom_components.canadian_smoke_forecast.config_flow import PENDING
    for latitude in (50, 51):
        assert (await add_location(hass, latitude))['type'] == 'create_entry'
    await hass.async_block_till_done()
    real_setup = integration.async_setup_entry
    entered, release = asyncio.Event(), asyncio.Event()

    async def held_setup(hass_, item):
        if item.title == 'L52':
            entered.set()
            await release.wait()
        return await real_setup(hass_, item)

    with patch.object(integration, 'async_setup_entry', held_setup):
        third = hass.async_create_task(add_location(hass, 52))
        await entered.wait()
        assert len(hass.config_entries.async_entries(DOMAIN)) == 3 and hass.data[PENDING]
        assert (await add_location(hass, 53))['type'] == 'create_entry'
        assert (await add_location(hass, 54))['reason'] == 'too_many_locations'
        release.set()
        assert (await third)['type'] == 'create_entry'
    await hass.async_block_till_done()
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 4 and all(x.state is ConfigEntryState.LOADED for x in entries)
    assert not hass.data.get(PENDING)
    assert (await add_location(hass, 54))['reason'] == 'too_many_locations'
    assert len(http[1]) == 0
    for item in entries:
        await hass.config_entries.async_unload(item.entry_id)


async def test_existing_installation_above_limit_keeps_working(hass, http, caplog):
    entries = [entry(hass, f'L{i}', 50 + i, -110) for i in range(6)]
    c = await setup(hass, entries[0])  # Component setup loads every existing entry.
    assert all(item.state is ConfigEntryState.LOADED for item in entries)
    assert len(c.locations) == 6 and 'share one request budget sized for 4' in caplog.text
    assert await hass.config_entries.async_reload(entries[0].entry_id)
    assert (await reconfigure(hass, entries[1], {'name': 'Renamed', 'latitude': 51, 'longitude': -110}))['reason'] == 'reconfigure_successful'
    await hass.async_block_till_done()
    assert (await add_location(hass, 70))['reason'] == 'too_many_locations'
    for item in entries[:3]:
        await hass.config_entries.async_remove(item.entry_id)
    await hass.async_block_till_done()
    assert (await add_location(hass, 70))['type'] == 'create_entry'
    await hass.async_block_till_done()
    assert len(c.locations) == 4
    for item in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_unload(item.entry_id)
