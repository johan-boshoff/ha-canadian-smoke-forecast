import asyncio
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch
import pytest
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util
from ha_test_compat import MockConfigEntry

DOMAIN='canadian_smoke_forecast'
ROOT=Path(__file__).resolve().parents[1]


def entry(hass, name='Edmonton', latitude=53.54, longitude=-113.50):
    result=MockConfigEntry(domain=DOMAIN,title=name,data={'latitude':latitude,'longitude':longitude,'name':name},unique_id=name)
    result.add_to_hass(hass)
    return result

@pytest.fixture
async def http(hass,monkeypatch,freezer):
    freezer.move_to('2026-11-01T00:10:00+00:00')
    session=async_get_clientsession(hass)
    calls=[]
    class Response:
        status=200
        headers={}
        capabilities=(ROOT/'tests/fixtures/capabilities.xml').read_bytes()
        missing_hours=set()
        content=None
        def __init__(self,params): self.params=params; self.content=self
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def iter_chunked(self,size):
            if self.params['REQUEST']=='GetCapabilities':
                yield self.capabilities
            else:
                data=json.loads((ROOT/'tests/fixtures/forecast.json').read_bytes())
                props=data['features'][0]['properties']
                props['time']=self.params['TIME'];props['dim_reference_time']=self.params['DIM_REFERENCE_TIME']
                # Deterministic by hour: odd hours predict exactly zero, even hours 25 µg/m³.
                hour=props['time'][11:13]
                props['value']=None if hour in self.missing_hours else (0 if int(hour)%2 else 2.5e-8)
                yield json.dumps(data).encode()
    def get(url,**kwargs):
        ledger=json.loads(Path(hass.config.path('.storage',DOMAIN+'.json')).read_text())
        # A persisted reservation exists before even constructing the HTTP context.
        assert len(ledger['requests'])==len(calls)+1
        calls.append(kwargs['params'])
        return Response(kwargs['params'])
    monkeypatch.setattr(session,'get',get)
    return session,calls,Response

async def setup(hass,e):
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN]

async def test_flow_no_network_defaults_duplicates(hass):
    hass.config.latitude=45; hass.config.longitude=-75
    result=await hass.config_entries.flow.async_init(DOMAIN,context={'source':'user'})
    assert result['type']=='form'
    result=await hass.config_entries.flow.async_configure(result['flow_id'],{'latitude':float('nan'),'longitude':0})
    assert result['errors']=={'base':'invalid_location'}
    with patch('custom_components.canadian_smoke_forecast.async_setup_entry',return_value=True):
        result=await hass.config_entries.flow.async_configure(result['flow_id'],{'latitude':53.54,'longitude':-113.5,'name':'Edmonton'})
        assert result['type']=='create_entry'
        duplicate=await hass.config_entries.flow.async_init(DOMAIN,context={'source':'user'},data={'latitude':53.54,'longitude':-113.5})
        assert duplicate['reason']=='already_configured'

async def test_setup_sensor_cache_and_restart(hass,http):
    session,calls,_=http
    e=entry(hass)
    coordinator=await setup(hass,e)
    assert coordinator.collector.client.session is session
    assert calls==[]  # Setup restored disk only, startup is jittered.
    await coordinator.cycle(cache_only=False)
    await hass.async_block_till_done()
    assert len(calls)==7
    states=hass.states.async_all('sensor')
    assert len(states)==3
    state=states[0]
    assert state.state=='0.0'  # The 01:00 prediction is a legitimate zero.
    assert state.attributes['forecast_valid_time']=='2026-11-01T01:00:00+00:00'
    assert 'state_class' not in state.attributes
    retrieved=state.attributes['retrieved_at']
    assert await hass.config_entries.async_unload(e.entry_id)
    assert DOMAIN not in hass.data and coordinator.task is None
    coordinator=await setup(hass,e)
    assert len(calls)==7
    state=hass.states.async_all('sensor')[0]
    assert state.attributes['retrieved_at']==retrieved
    await coordinator.cycle(cache_only=False)
    assert len(calls)==7
    await hass.config_entries.async_unload(e.entry_id)

async def test_two_locations_share_ledger(hass,http):
    _,calls,_=http
    a=entry(hass)
    coordinator=await setup(hass,a)
    b=entry(hass,'Other',51,-114)
    assert await setup(hass,b) is coordinator
    await coordinator.cycle(cache_only=False)
    assert len(calls)==13
    assert sum(c['REQUEST']=='GetCapabilities' for c in calls)==1
    assert len(hass.states.async_all('sensor'))==6
    assert await hass.config_entries.async_unload(a.entry_id)
    assert coordinator.task is not None
    await hass.config_entries.async_unload(b.entry_id)
    assert coordinator.task is None

async def test_first_missing_zero_stale(hass,http):
    from custom_components.canadian_smoke_forecast.sensor import SmokeForecastSensor
    e=entry(hass);c=await setup(hass,e)
    await c.cycle(cache_only=False)
    sensor=SmokeForecastSensor(c,e)
    snap=c.data[e.entry_id]
    first=replace(snap.forecast[0],value=replace(snap.forecast[0].value,raw_value=0,pm25=0))
    c.data[e.entry_id]=replace(snap,forecast=(first,*snap.forecast[1:]))
    assert sensor.available and sensor.native_value==0
    c.data[e.entry_id]=replace(snap,forecast=(replace(first,value=None,error='missing_data'),*snap.forecast[1:]),status='partial')
    assert not sensor.available and sensor.native_value is None
    c.data[e.entry_id]=replace(snap,stale=True,status='stale')
    assert not sensor.available and sensor.extra_state_attributes['forecast_status']=='stale'
    await hass.config_entries.async_unload(e.entry_id)

async def test_hourly_cache_rotation_and_incremental(hass,http,freezer):
    _,calls,_=http
    e=entry(hass);c=await setup(hass,e)
    await c.cycle(cache_only=False)
    freezer.move_to('2026-11-01T01:00:00+00:00')
    await c.cycle(cache_only=True)
    assert c.data[e.entry_id].valid_count==5
    assert len(calls)==7
    await c.cycle(cache_only=False)
    assert len(calls)==8 # New sixth hour, before hourly metadata renewal.
    assert c.data[e.entry_id].valid_count==6
    await hass.config_entries.async_unload(e.entry_id)

async def test_corrupt_store_fails_closed(hass,http):
    path=Path(hass.config.path('.storage',DOMAIN+'.json'))
    path.parent.mkdir(exist_ok=True);path.write_text('{broken')
    e=entry(hass)
    assert not await hass.config_entries.async_setup(e.entry_id)
    assert http[1]==[] and path.read_text()=='{broken'

async def test_shutdown_cancel(hass,http):
    e=entry(hass);c=await setup(hass,e)
    await c.async_shutdown()
    assert c.task is None and c._stopped
    await hass.config_entries.async_unload(e.entry_id)

async def test_deadlines(hass,http):
    from custom_components.canadian_smoke_forecast.coordinator import network_deadline
    e=entry(hass);c=await setup(hass,e)
    await c.cycle(cache_only=False)
    at=dt_util.utcnow();snap=c.data[e.entry_id]
    assert c.collector.policy.metadata_ttl == timedelta(hours=1)
    assert network_deadline(at,[snap],timedelta(seconds=30))==at+timedelta(minutes=50,seconds=30)
    cooldown=at+timedelta(hours=3)
    assert network_deadline(at,[replace(snap,cooldown_until=cooldown)],timedelta(seconds=30))==cooldown
    assert timedelta(seconds=30)<=c.jitter<=timedelta(seconds=150)
    await hass.config_entries.async_unload(e.entry_id)

async def test_diagnostics_redacted(hass,http):
    from custom_components.canadian_smoke_forecast.diagnostics import async_get_config_entry_diagnostics
    e=entry(hass);c=await setup(hass,e)
    await c.cycle(cache_only=False)
    text=json.dumps(await async_get_config_entry_diagnostics(hass,e))
    assert '53.54' not in text and 'Edmonton' not in text and 'forecast' not in text
    await hass.config_entries.async_unload(e.entry_id)


def test_bundle_matches_canonical(installed_bundle):
    vendor=installed_bundle/'custom_components'/DOMAIN/'_vendor/canadian_smoke'
    for source in (ROOT/'src/canadian_smoke').glob('*.py'):
        assert (vendor/source.name).read_bytes()==source.read_bytes()

async def test_429_persistence_and_cached_sensor(hass,http,freezer):
    _,calls,response=http
    e=entry(hass);c=await setup(hass,e)
    await c.cycle(cache_only=False)
    # Reuse discovered runs for only 30 minutes, so discovery is due again at 00:41,
    # within the same hour. The 48-hour simulations in test_traffic.py cover both
    # 30 minutes and the integration's 1-hour default.
    c.collector.policy=replace(c.collector.policy,metadata_ttl=timedelta(minutes=30))
    freezer.move_to('2026-11-01T00:41:00+00:00')
    response.status=429;response.headers={'Retry-After':'7200'}
    await c.cycle(cache_only=False)
    assert len(calls)==8 and c.data[e.entry_id].status=='ok'
    cooldown=c.data[e.entry_id].cooldown_until
    assert cooldown==dt_util.utcnow()+timedelta(hours=2)
    await hass.config_entries.async_unload(e.entry_id)
    c=await setup(hass,e)
    assert c.network_at>=cooldown
    await c.cycle(cache_only=False)
    assert len(calls)==8 and c.data[e.entry_id].cooldown_until==cooldown
    await hass.config_entries.async_unload(e.entry_id)

async def test_new_run_partial_fallback_then_complete(hass,http,freezer):
    _,calls,response=http
    e=entry(hass);c=await setup(hass,e)
    await c.cycle(cache_only=False)
    old=c.data[e.entry_id].model_run
    response.capabilities=response.capabilities.replace(b'2026-10-31T12:00:00Z',b'2026-11-01T00:00:00Z')
    response.missing_hours={'02'}
    # Reuse discovered runs for only 30 minutes, so discovery is due again at 00:41,
    # within the same hour. The 48-hour simulations in test_traffic.py cover both
    # 30 minutes and the integration's 1-hour default.
    c.collector.policy=replace(c.collector.policy,metadata_ttl=timedelta(minutes=30))
    freezer.move_to('2026-11-01T00:41:00+00:00')
    await c.cycle(cache_only=False)
    snap=c.data[e.entry_id]
    assert snap.model_run==old and snap.status=='ok' and snap.candidate_valid_count==5
    response.missing_hours=set()
    freezer.move_to('2026-11-01T00:59:59+00:00')
    await c.cycle(cache_only=False)
    assert c.data[e.entry_id].model_run>old
    await hass.config_entries.async_unload(e.entry_id)

async def test_unavailable_upstream_keeps_cached_forecast(hass,http,freezer,monkeypatch):
    session,calls,_=http
    e=entry(hass);c=await setup(hass,e)
    await c.cycle(cache_only=False)
    # Reuse discovered runs for only 30 minutes, so discovery is due again at 00:41,
    # within the same hour. The 48-hour simulations in test_traffic.py cover both
    # 30 minutes and the integration's 1-hour default.
    c.collector.policy=replace(c.collector.policy,metadata_ttl=timedelta(minutes=30))
    freezer.move_to('2026-11-01T00:41:00+00:00')
    def timeout(*args,**kwargs): raise TimeoutError()
    monkeypatch.setattr(session,'get',timeout)
    c.collector.client.sleep=AsyncMock()
    await c.cycle(cache_only=False)
    assert c.data[e.entry_id].status=='ok'
    assert 'discovery_network_error' in c.data[e.entry_id].warnings
    await hass.config_entries.async_unload(e.entry_id)

async def test_scheduler_cached_hour_boundary_during_cooldown(hass,http,monkeypatch):
    from custom_components.canadian_smoke_forecast.coordinator import next_hour
    e=entry(hass);c=await setup(hass,e)
    # Replace the background loop with a deterministically driven instance.
    await c.async_shutdown()
    c._stopped=False
    start=dt_util.utcnow();current=[start];c.clock=lambda:current[0]
    c.network_at=start+timedelta(hours=3)
    seen=[]
    async def sleep(delay): current[0]+=timedelta(seconds=delay)
    async def cycle(*,cache_only):
        seen.append((current[0],cache_only));c._stopped=True
    monkeypatch.setattr('custom_components.canadian_smoke_forecast.coordinator.asyncio.sleep',sleep)
    c.cycle=cycle
    await c._run()
    assert seen==[(next_hour(start),True)]
    await hass.config_entries.async_unload(e.entry_id)

async def test_shutdown_inflight_reservation_survives(hass,http,monkeypatch):
    session,_,_=http
    e=entry(hass);c=await setup(hass,e)
    c.task.cancel();await asyncio.gather(c.task,return_exceptions=True);c.task=None
    entered=asyncio.Event()
    class Blocked:
        async def __aenter__(self):
            entered.set();await asyncio.Event().wait()
        async def __aexit__(self,*args): pass
    monkeypatch.setattr(session,'get',lambda *args,**kwargs:Blocked())
    c.task=hass.async_create_background_task(c.cycle(cache_only=False),'test collection')
    await entered.wait()
    await c.async_shutdown()
    state=await c.storage.load()
    assert len(state.requests)==1
    async with c.storage.transaction(): pass
    await hass.config_entries.async_unload(e.entry_id)

async def test_failed_reservation_never_dispatches(hass,http,monkeypatch):
    e=entry(hass);c=await setup(hass,e)
    async def fail(_state): raise OSError('disk failure')
    monkeypatch.setattr(c.storage,'save',fail)
    await c.cycle(cache_only=False)
    assert not http[1]
    assert e.entry_id not in c.data
    await hass.config_entries.async_unload(e.entry_id)

async def test_manual_refresh_only_reads_cache(hass,http):
    e=entry(hass);c=await setup(hass,e)
    await c.cycle(cache_only=False)
    await c.async_refresh()
    assert len(http[1])==7
    await hass.config_entries.async_unload(e.entry_id)

async def test_concurrent_location_unload_stops_shared_task(hass,http):
    a=entry(hass);c=await setup(hass,a)
    b=entry(hass,'Other',51,-114);await setup(hass,b)
    assert all(await asyncio.gather(hass.config_entries.async_unload(a.entry_id),hass.config_entries.async_unload(b.entry_id)))
    assert c.task is None and DOMAIN not in hass.data

async def test_stop_event_then_unload_without_unknown_listener(hass,http,caplog):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP
    e=entry(hass);c=await setup(hass,e)
    task=c.task
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert c.task is None and task.done()
    await c.async_shutdown()
    assert await hass.config_entries.async_unload(e.entry_id)
    assert 'Unable to remove unknown' not in caplog.text


async def test_unload_before_stop_removes_listener(hass, http, caplog):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    e = entry(hass)
    coordinator = await setup(hass, e)
    task = coordinator.task
    assert await hass.config_entries.async_unload(e.entry_id)
    assert coordinator._unsub_shutdown is None
    assert task.done() and coordinator.task is None
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    await coordinator.async_shutdown()
    assert 'Unable to remove unknown' not in caplog.text


@pytest.mark.parametrize('phase', ['cache_load', 'platform_setup'])
async def test_failed_setup_cleans_listener(hass, http, monkeypatch, caplog, phase):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP
    from custom_components import canadian_smoke_forecast as integration

    coordinator = integration.SmokeCoordinator(hass)
    monkeypatch.setattr(integration, 'SmokeCoordinator', lambda _hass: coordinator)
    if phase == 'cache_load':
        monkeypatch.setattr(coordinator.storage, 'load', AsyncMock(side_effect=OSError('test failure')))
    else:
        monkeypatch.setattr(hass.config_entries, 'async_forward_entry_setups',
                            AsyncMock(side_effect=RuntimeError('test failure')))
    e = entry(hass)
    assert not await hass.config_entries.async_setup(e.entry_id)
    assert DOMAIN not in hass.data
    assert coordinator.task is None and not coordinator.locations
    assert coordinator._unsub_shutdown is None
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    await coordinator.async_shutdown()
    assert not http[1]
    assert 'Unable to remove unknown' not in caplog.text


async def test_stop_cancels_pending_http_preserving_reservation(hass, http, monkeypatch, caplog):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    session, _, _ = http
    e = entry(hass)
    coordinator = await setup(hass, e)
    coordinator.task.cancel()
    await asyncio.gather(coordinator.task, return_exceptions=True)
    entered = asyncio.Event()

    class PendingRequest:
        async def __aenter__(self):
            entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr(session, 'get', lambda *args, **kwargs: PendingRequest())
    coordinator.task = hass.async_create_background_task(
        coordinator.cycle(cache_only=False), 'test pending request')
    task = coordinator.task
    await entered.wait()
    before = coordinator.storage.path.read_bytes()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert coordinator.task is None and task.cancelled()
    assert coordinator.storage.path.read_bytes() == before
    assert len((await coordinator.storage.load()).requests) == 1
    async with coordinator.storage.transaction():
        pass  # Shutdown waited for the transaction lock to be released.
    assert await hass.config_entries.async_unload(e.entry_id)
    assert 'Unable to remove unknown' not in caplog.text


async def test_stop_and_concurrent_cleanup_wait_for_checkpoint(hass, http, monkeypatch, caplog):
    from threading import Event
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke import storage

    e = entry(hass)
    coordinator = await setup(hass, e)
    coordinator.task.cancel()
    await asyncio.gather(coordinator.task, return_exceptions=True)
    reached_replace = asyncio.Event()
    release_replace = Event()
    original_replace = storage.os.replace
    loop = asyncio.get_running_loop()

    def delayed_replace(source, destination):
        if Path(destination) == coordinator.storage.path and json.loads(Path(source).read_text())['requests']:
            loop.call_soon_threadsafe(reached_replace.set)
            assert release_replace.wait(10), 'test did not release the checkpoint'
        original_replace(source, destination)

    monkeypatch.setattr(storage.os, 'replace', delayed_replace)
    coordinator.task = hass.async_create_background_task(
        coordinator.cycle(cache_only=False), 'test checkpoint')
    task = coordinator.task
    try:
        await reached_replace.wait()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        # Wait until event delivery has begun cancellation, while the real disk
        # checkpoint is deliberately paused before its atomic replacement.
        while not task.cancelling():
            await asyncio.sleep(0)
        cleanup = asyncio.create_task(coordinator.async_shutdown())
        await asyncio.sleep(0)
        assert not task.done() and not cleanup.done()
        assert task.cancelling() == 1
    finally:
        release_replace.set()
    await cleanup
    await hass.async_block_till_done()
    assert task.cancelled() and coordinator.task is None
    assert len((await coordinator.storage.load()).requests) == 1
    assert not http[1]  # Cancellation after reservation never dispatched HTTP.
    async with coordinator.storage.transaction():
        pass
    await coordinator.async_shutdown()
    assert await hass.config_entries.async_unload(e.entry_id)
    assert 'Unable to remove unknown' not in caplog.text


async def test_two_locations_reload_preserves_identity_and_shared_state(hass, http):
    """Edmonton and Calgary use isolated values and one durable ledger/task."""
    from homeassistant.helpers import entity_registry as er

    session, calls, _ = http
    a = entry(hass)
    c = await setup(hass, a)
    b = entry(hass, 'Calgary', 51.05, -114.07)
    task = c.task
    assert await setup(hass, b) is c and c.task is task
    assert c.collector.client.session is session
    await c.cycle(cache_only=False)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    identities = {x.unique_id: x.entity_id for x in registry.entities.values() if x.platform == DOMAIN}
    assert len(identities) == 12 and len(set(identities.values())) == 12
    persisted = await c.storage.load()
    assert len(persisted.values) == 12 and len(persisted.requests) == 13
    assert len({v.requested_location for v in persisted.values.values()}) == 2
    before = c.storage.path.read_bytes()
    for _ in range(3):
        assert await hass.config_entries.async_unload(a.entry_id)
        assert c.task is task and not task.done()
        await c.cycle(cache_only=True)
        assert b.entry_id in c.data and c.data[b.entry_id].valid_count == 6
        assert await setup(hass, a) is c and c.task is task
    assert await hass.config_entries.async_unload(a.entry_id)
    assert await hass.config_entries.async_unload(b.entry_id)
    assert task.done() and c.task is None
    restored = await setup(hass, a)
    assert restored is not c
    assert await setup(hass, b) is restored
    assert restored.storage.path.read_bytes() == before
    assert {x.unique_id: x.entity_id for x in registry.entities.values() if x.platform == DOMAIN} == identities
    assert all(s.valid_count == 6 for s in restored.data.values())
    assert len(calls) == 13
    assert sum(call['REQUEST'] == 'GetCapabilities' for call in calls) == 1
    await hass.config_entries.async_unload(a.entry_id)
    await hass.config_entries.async_unload(b.entry_id)


async def test_connection_outage_deadlines_expiry_and_recovery(hass, http, freezer, monkeypatch):
    from aiohttp import ClientConnectionError
    from custom_components.canadian_smoke_forecast.sensor import SmokeForecastSensor

    session, calls, _ = http
    original_get = session.get
    e = entry(hass)
    c = await setup(hass, e)
    # Drive evaluation explicitly; simulated clock jumps must not also wake the scheduler.
    await c.async_shutdown()
    await c.cycle(cache_only=False)
    original_values = (await c.storage.load()).values

    def disconnected(url, **kwargs):
        # Keep the same accounting assertion as successful mocked requests.
        persisted = json.loads(c.storage.path.read_text())
        assert len(persisted['requests']) == len(calls) + 1
        calls.append(kwargs['params'])
        raise ClientConnectionError('simulated upstream connection failure')

    monkeypatch.setattr(session, 'get', disconnected)
    c.collector.client.sleep = AsyncMock()
    freezer.move_to('2026-11-01T01:11:00+00:00')
    await c.cycle(cache_only=False)
    assert len(calls) == 13  # Seven successes, three discovery and three point failures.
    snap = c.data[e.entry_id]
    assert snap.valid_count == 5 and snap.missing_count == 1
    sensor = SmokeForecastSensor(c, e)
    assert sensor.available
    state = await c.storage.load()
    assert state.values == original_values
    assert len(state.failures) == 1
    retry_at = next(iter(state.failures.values())).retry_at
    discovery_after = state.discovery_after
    await hass.config_entries.async_unload(e.entry_id)
    c = await setup(hass, e)
    # Drive evaluation explicitly; simulated clock jumps must not also wake the scheduler.
    await c.async_shutdown()
    await c.cycle(cache_only=False)
    assert len(calls) == 13
    state = await c.storage.load()
    assert state.discovery_after == discovery_after
    assert next(iter(state.failures.values())).retry_at == retry_at
    for hour in range(2, 7):
        freezer.move_to(f'2026-11-01T{hour:02d}:00:00+00:00')
        await c.cycle(cache_only=True)
        snap = c.data[e.entry_id]
        assert snap.valid_count == 6 - hour
        assert all(h.value is None for h in snap.forecast if h.datetime.hour > 6)
        for h in snap.forecast:
            if h.value:
                assert h.value in original_values.values()
        assert len(calls) == 13
    sensor = SmokeForecastSensor(c, e)
    assert not sensor.available and sensor.native_value is None
    assert c.data[e.entry_id].status == 'unavailable'
    monkeypatch.setattr(session, 'get', original_get)
    await c.cycle(cache_only=False)
    assert len(calls) == 20  # One metadata renewal plus six newly relevant hours.
    assert c.data[e.entry_id].status == 'ok' and sensor.available
    assert len((await c.storage.load()).requests) == 20
    await hass.config_entries.async_unload(e.entry_id)


async def test_two_location_cooldown_recovery_and_shared_budget(hass, http, freezer):
    _, calls, response = http
    a = entry(hass)
    c = await setup(hass, a)
    b = entry(hass, 'Calgary', 51.05, -114.07)
    await setup(hass, b)
    await c.cycle(cache_only=False)
    # Reuse discovered runs for only 30 minutes, so discovery is due again at 00:41,
    # within the same hour. The 48-hour simulations in test_traffic.py cover both
    # 30 minutes and the integration's 1-hour default.
    c.collector.policy=replace(c.collector.policy,metadata_ttl=timedelta(minutes=30))
    freezer.move_to('2026-11-01T00:41:00+00:00')
    response.status = 429
    response.headers = {'Retry-After': '7200'}
    await c.cycle(cache_only=False)
    assert len(calls) == 14
    cooldown = c.data[a.entry_id].cooldown_until
    assert c.data[b.entry_id].cooldown_until == cooldown
    await hass.config_entries.async_unload(a.entry_id)
    await hass.config_entries.async_unload(b.entry_id)
    c = await setup(hass, a)
    await setup(hass, b)
    assert c.network_at >= cooldown
    await c.cycle(cache_only=False)
    assert len(calls) == 14
    freezer.move_to(cooldown)
    response.status = 200
    response.headers = {}
    # A smaller test budget verifies the shared cap without weakening defaults.
    c.collector.policy = replace(c.collector.policy, daily_requests=16)
    await c.cycle(cache_only=False)
    assert len(calls) == 16
    assert len((await c.storage.load()).requests) == 16
    assert c.data[a.entry_id].valid_count == 5
    assert c.data[b.entry_id].valid_count == 4
    await c.cycle(cache_only=False)
    assert len(calls) == 16
    await hass.config_entries.async_unload(a.entry_id)
    await hass.config_entries.async_unload(b.entry_id)


@pytest.mark.parametrize('manifest_version', [None, '0.3.2b1'])
@pytest.mark.parametrize('failure_operation', ['GetCapabilities', 'GetFeatureInfo'])
async def test_geomet_user_agent(hass, http, monkeypatch, installed_bundle,
                                 manifest_version, failure_operation):
    """Installed setup sends its identity on discovery, points and every retry."""
    from homeassistant.loader import async_get_integration

    session, calls, _ = http
    defaults = session.headers.copy()
    manifest = json.loads((installed_bundle / 'custom_components' / DOMAIN / 'manifest.json').read_text())
    integration = await async_get_integration(hass, DOMAIN)
    assert str(integration.version) == manifest['version']
    if manifest_version is not None:
        monkeypatch.setitem(integration.manifest, 'version', manifest_version)
    version = manifest_version or manifest['version']
    expected = (
        f'HomeAssistant-CanadianSmokeForecast/{version} '
        '(layer=RAQDPS.Sfc_PM2.5-WildfireSmokePlume)'
    )
    original_get = session.get
    captured = []
    failed = False

    def get(url, **kwargs):
        nonlocal failed
        captured.append((kwargs['params'].copy(), kwargs['headers'].copy()))
        response = original_get(url, **kwargs)
        if kwargs['params']['REQUEST'] == failure_operation and not failed:
            response.status = 503
            failed = True
        return response

    monkeypatch.setattr(session, 'get', get)
    e = entry(hass)
    coordinator = await setup(hass, e)
    coordinator.collector.client.sleep = AsyncMock()
    # Setup resolved the identity; collection must not look it up again.
    monkeypatch.setattr('custom_components.canadian_smoke_forecast.async_get_integration',
                        AsyncMock(side_effect=AssertionError('identity resolved after setup')))
    await coordinator.cycle(cache_only=False)
    assert coordinator.data[e.entry_id].valid_count == 6
    assert failed and len(captured) == len(calls) == 8
    assert all(headers == {'User-Agent': expected} for _, headers in captured)
    assert sum(params['REQUEST'] == 'GetCapabilities' for params, _ in captured) == (
        2 if failure_operation == 'GetCapabilities' else 1)
    # Both attempts use the exact same parameters and identity.
    failed_params = next(params for params, _ in captured if params['REQUEST'] == failure_operation)
    assert sum(params == failed_params for params, _ in captured) == 2
    assert session.headers == defaults
    await hass.config_entries.async_unload(e.entry_id)


# The freezer also moves the loop's monotonic clock, so bound runaway loops in
# simulated time rather than with a short real-time timeout.
SIMULATED_LIMIT = timedelta(days=7).total_seconds()


def drive_scheduler(c, freezer, monkeypatch, *, live_cycles, after_cycle=None):
    """Run the real _run loop on simulated time until it completes live_cycles."""
    real_cycle = c.cycle
    seen = []
    async def cycle(*, cache_only):
        await real_cycle(cache_only=cache_only)
        seen.append((dt_util.utcnow(), cache_only))
        if after_cycle:
            after_cycle(cache_only)
        if sum(not cached for _, cached in seen) == live_cycles:
            c._stopped = True
    async def sleep(delay):
        freezer.tick(timedelta(seconds=delay))
    c.cycle = cycle
    monkeypatch.setattr('custom_components.canadian_smoke_forecast.coordinator.asyncio.sleep', sleep)
    return seen


async def test_malformed_response_keeps_scheduler_and_other_locations(hass, http, freezer, monkeypatch, caplog):
    """An aiohttp ClientResponseError for one location is a bounded network failure."""
    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL
    session, calls, _ = http
    a = entry(hass)
    c = await setup(hass, a)
    b = entry(hass, 'Calgary', 51.05, -114.07)
    await setup(hass, b)
    await c.async_shutdown()
    c._stopped = False
    c.collector.client.sleep = AsyncMock()
    c.network_at = dt_util.utcnow()
    original = session.get
    broken = [True]

    class Malformed:
        def __init__(self, url, params):
            self.url = URL(url).with_query(params)
        async def __aenter__(self):
            # As aiohttp raises it: the message and request URL carry the BBOX.
            info = aiohttp.RequestInfo(self.url, 'GET', CIMultiDictProxy(CIMultiDict()), self.url)
            raise aiohttp.ClientResponseError(info, (), status=400, message='Invalid header token')
        async def __aexit__(self, *args):
            pass

    def get(url, **kwargs):
        response = original(url, **kwargs)  # Reservation-before-dispatch check and call log.
        if broken[0] and kwargs['params'].get('BBOX', '').startswith('53.44'):
            return Malformed(url, kwargs['params'])
        return response
    monkeypatch.setattr(session, 'get', get)
    after_first = {}
    def after_cycle(cache_only):
        if not cache_only and broken[0]:
            broken[0] = False  # Upstream recovers after the first live cycle.
            after_first.update(a=c.data[a.entry_id], b=c.data[b.entry_id], errors=dict(c.collection_errors),
                               status=hass.states.get('sensor.edmonton_forecast_status'))
    seen = drive_scheduler(c, freezer, monkeypatch, live_cycles=2, after_cycle=after_cycle)
    await asyncio.wait_for(c._run(), SIMULATED_LIMIT)
    # The failing location got a sanitized, retryable failure; the other collected.
    assert after_first['a'].valid_count == 0
    assert {h.error for h in after_first['a'].forecast} == {'network_error'}
    assert after_first['errors'] == {a.entry_id: 'network_error'}
    assert after_first['b'].status == 'ok' and after_first['b'].valid_count == 6
    assert after_first['status'].state == 'no_data'
    assert after_first['status'].attributes['collection_error'] == 'network_error'
    # The scheduler stayed alive and a later eligible cycle recovered.
    assert [cached for _, cached in seen] == [False, True, False]
    assert c.last_error is None and c.collection_errors == {}
    assert c.data[a.entry_id].status == 'ok' and c.data[a.entry_id].valid_count == 6
    assert c.network_at > seen[-1][0]
    assert sum('53.44' in call.get('BBOX', '') for call in calls) == 18 + 6  # 3 attempts x 6, then 6.
    assert 'GetFeatureInfo transient failure attempt=3 category=ClientResponseError' in caplog.text
    for private in ('53.44', '113.6', '53.54', 'BBOX', 'geo.weather.gc.ca', 'scheduler stopped'):
        assert private not in caplog.text
    await hass.config_entries.async_unload(a.entry_id)
    await hass.config_entries.async_unload(b.entry_id)


async def test_scheduler_follows_up_after_hour_boundary(hass, http, freezer, monkeypatch):
    """What the user sees after a live collection crosses HH:00."""
    session, calls, _ = http
    e = entry(hass)
    c = await setup(hass, e)
    await c.async_shutdown()
    c._stopped = False
    freezer.move_to('2026-11-01T00:59:57+00:00')
    c.network_at = dt_util.utcnow()
    original = session.get
    def slow(url, **kwargs):
        freezer.tick(timedelta(seconds=1))  # Each request takes a second.
        return original(url, **kwargs)
    monkeypatch.setattr(session, 'get', slow)
    seen = drive_scheduler(c, freezer, monkeypatch, live_cycles=2)
    await asyncio.wait_for(c._run(), SIMULATED_LIMIT)
    assert [cached for _, cached in seen] == [False, False]  # Immediate follow-up.
    assert seen[0][0] > dt_util.parse_datetime('2026-11-01T01:00:00Z')
    assert len(calls) == 8 and calls[-1]['TIME'] == '2026-11-01T07:00:00Z'
    view = await hass.services.async_call(DOMAIN, 'get_forecast', {'config_entry_id': e.entry_id},
                                          blocking=True, return_response=True)
    assert view['status'] == 'ok' and view['window']['start'] == '2026-11-01T02:00:00Z'
    assert view['window']['end'] == '2026-11-01T07:00:00Z'
    assert [row['valid_time'][11:13] for row in view['forecast']] == ['02', '03', '04', '05', '06', '07']
    assert all(row['usable'] for row in view['forecast'])
    # Each slot keeps its own retrieval time; only the follow-up's hour is newer.
    persisted = {v.datetime: v.retrieved_at for v in (await c.storage.load()).values.values()}
    for row in view['forecast']:
        assert dt_util.parse_datetime(row['retrieved_at']) == persisted[dt_util.parse_datetime(row['valid_time'])]
    assert view['forecast'][-1]['retrieved_at'] > max(row['retrieved_at'] for row in view['forecast'][:-1])
    assert min(persisted.values()) < dt_util.parse_datetime('2026-11-01T01:00:00Z')
    main = hass.states.get('sensor.edmonton_wildfire_smoke_forecast_pm2_5')
    assert main.state == '25.0'  # The 02:00 prediction (even hours are 25).
    assert main.attributes['forecast_valid_time'] == '2026-11-01T02:00:00+00:00'
    assert main.attributes['retrieved_at'] == dt_util.parse_datetime(view['forecast'][0]['retrieved_at']).isoformat()
    assert hass.states.get('sensor.edmonton_forecast_status').state == 'ok'
    await hass.config_entries.async_unload(e.entry_id)


async def test_diagnostics_while_setup_retries(hass, http):
    """Diagnostics work when the cache cannot be loaded."""
    from custom_components.canadian_smoke_forecast.diagnostics import async_get_config_entry_diagnostics
    path = Path(hass.config.path('.storage', DOMAIN + '.json'))
    path.parent.mkdir(exist_ok=True)
    path.write_text('{broken')
    e = entry(hass)
    assert not await hass.config_entries.async_setup(e.entry_id)
    result = await async_get_config_entry_diagnostics(hass, e)
    assert result['status'] == 'not_loaded' and result['entry_state'] == 'setup_retry'
    assert result['setup_error'] == e.reason
    assert '53.54' not in json.dumps(result) and path.read_text() == '{broken'


async def test_user_agent_on_the_wire(hass, freezer, monkeypatch, installed_bundle, socket_enabled):
    """Bytes actually sent through HA's shared session, including retries."""
    from aiohttp import web
    freezer.move_to('2026-11-01T00:10:00+00:00')
    capabilities = (ROOT / 'tests/fixtures/capabilities.xml').read_bytes()
    point = json.loads((ROOT / 'tests/fixtures/forecast.json').read_text())
    received, failed = [], set()

    async def handle(request):
        operation = request.query['REQUEST']
        received.append((operation, request.headers.get('User-Agent')))
        if operation not in failed:
            failed.add(operation)
            return web.Response(status=503)  # One retry of each operation.
        if operation == 'GetCapabilities':
            return web.Response(body=capabilities, content_type='text/xml')
        data = json.loads(json.dumps(point))
        data['features'][0]['properties'].update(
            time=request.query['TIME'], dim_reference_time=request.query['DIM_REFERENCE_TIME'], value=1e-8)
        return web.json_response(data)

    app = web.Application()
    app.router.add_get('/geomet', handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = runner.addresses[0][1]
    monkeypatch.setattr('custom_components.canadian_smoke_forecast._vendor.canadian_smoke.client.ENDPOINT',
                        f'http://127.0.0.1:{port}/geomet')
    try:
        e = entry(hass)
        c = await setup(hass, e)
        await c.async_shutdown()
        c.collector.client.sleep = AsyncMock()
        await c.cycle(cache_only=False)
        assert c.data[e.entry_id].valid_count == 6
        version = json.loads((installed_bundle / 'custom_components' / DOMAIN / 'manifest.json').read_text())['version']
        operations = [operation for operation, _ in received]
        assert operations.count('GetCapabilities') == 2 and operations.count('GetFeatureInfo') == 7
        assert {agent for _, agent in received} == {
            f'HomeAssistant-CanadianSmokeForecast/{version} (layer=RAQDPS.Sfc_PM2.5-WildfireSmokePlume)'}
        await hass.config_entries.async_unload(e.entry_id)
    finally:
        await runner.cleanup()
