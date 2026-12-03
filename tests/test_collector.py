"""Offline collector tests, including restarts and model publication transitions."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import AsyncMock

import pytest

from canadian_smoke.client import GeoMetClient, retry_deadline
from canadian_smoke.collector import CollectionPolicy, ForecastCollector, estimate_cost, requested_times
from canadian_smoke.errors import MissingData, NetworkError, RateLimited, ServiceError
from canadian_smoke.models import Capabilities, Dimension, Forecast, Location
from canadian_smoke.parsing import timestamp
from canadian_smoke.storage import CacheError, CacheState, Failure, JSONStore, decode, key, location_key
from test_client import Response, Session, BODY

AT = timestamp('2026-11-01T00:10:00Z')
OLD = timestamp('2026-10-31T12:00:00Z')
NEW = timestamp('2026-11-01T00:00:00Z')
LOC = Location(53.54, -113.50)

class Clock:
    def __init__(self): self.at = AT
    def __call__(self): return self.at
    def advance(self, **kwargs): self.at += timedelta(**kwargs)


def metadata(run, clock, hours=72):
    valid = tuple(run+timedelta(hours=i) for i in range(hours+1))
    runs = (OLD,) if run == OLD else (OLD, NEW)
    return Capabilities('RAQDPS.Sfc_PM2.5-WildfireSmokePlume',
                        Dimension(','.join(t.isoformat() for t in valid), valid, valid[0]),
                        Dimension(','.join(t.isoformat() for t in runs), runs, run), clock())

class FakeClient:
    radius = 0.1
    pixels = 11
    request_gate = None
    on_throttle = None
    def __init__(self, clock):
        self.clock=clock; self.run=OLD; self.fail=set(); self.calls=[]; self.discoveries=0
        self.discovery_error=None; self.hours=72; self.error=MissingData('missing')
    async def discover(self):
        await self.request_gate('GetCapabilities',False)
        self.discoveries+=1
        if self.discovery_error: raise self.discovery_error
        return metadata(self.run,self.clock,self.hours)
    async def fetch(self,loc,valid,run):
        await self.request_gate('GetFeatureInfo',False)
        self.calls.append((loc,valid,run))
        await asyncio.sleep(0)
        if valid.hour in self.fail: raise self.error
        raw = 0 if valid.hour % 2 else 2.5e-8
        return Forecast(valid,run,loc,Location(53.5112,-113.4694),raw,raw*1e9,
                        'surface PM2.5 [kg/m³]',None,self.clock())

@pytest.fixture
def setup(tmp_path):
    clock=Clock(); client=FakeClient(clock); store=JSONStore(tmp_path/'cache.json')
    return clock,client,store,ForecastCollector(client,store,clock=clock,jitter=lambda:0)

async def test_restart_zero_and_nonzero(setup):
    clock,client,store,collector=setup
    first=await collector.collect(LOC)
    assert first.status=='ok' and first.requests.requests==7
    assert first.forecast[0].value.pm25==0
    assert first.forecast[1].value.pm25==25
    restarted=ForecastCollector(client,JSONStore(store.path),clock=clock)
    second=await restarted.collect(LOC)
    assert second.requests.requests==0 and second.requests.cache_hits==6
    assert second.source_kind=='cache' and second.last_successful_collection==AT
    assert len(client.calls)==6
    cache=await store.load()
    assert len(cache.values)==6 and all(v.raw_unit=='kg/m³' for v in cache.values.values())

async def test_incremental_and_cooldown(setup):
    clock,client,store,collector=setup
    client.fail={2}
    first=await collector.collect(LOC)
    assert first.status=='partial' and first.valid_count==5
    await collector.collect(LOC)
    assert len(client.calls)==6
    clock.advance(minutes=16); client.fail=set()
    final=await collector.collect(LOC)
    assert final.status=='ok' and final.requests.point_requests==1
    assert final.requests.cache_hits==5 and final.source_kind=='mixed'

async def test_transition_fallback_then_activate(setup):
    clock,client,store,collector=setup
    old=await collector.collect(LOC)
    clock.advance(minutes=6); client.run=NEW; client.fail={2}
    partial=await collector.collect(LOC,force=True)
    assert partial.model_run==OLD and partial.status=='ok'
    assert partial.candidate_run==NEW and partial.candidate_valid_count==5
    assert partial.latest_advertised_run==NEW
    assert {v.value.model_run for v in partial.forecast}=={OLD}
    clock.advance(minutes=16); client.fail=set()
    complete=await collector.collect(LOC)
    assert complete.model_run==NEW and complete.status=='ok'
    assert complete.requests.point_requests==1
    assert len((await store.load()).values)==12

async def test_failed_discovery_preserves_forecast(setup):
    clock,client,store,collector=setup
    await collector.collect(LOC)
    clock.advance(minutes=6); client.discovery_error=NetworkError('offline')
    result=await collector.collect(LOC,force=True)
    assert result.status=='ok' and result.model_run==OLD
    assert 'discovery_network_error' in result.warnings
    again=await collector.collect(LOC,force=True)
    assert again.requests.requests==0

async def test_previous_coverage_expires(setup):
    clock,client,store,collector=setup
    await collector.collect(LOC)
    clock.advance(hours=1)
    partial=await collector.collect(LOC,cache_only=True)
    assert partial.status=='partial' and partial.valid_count==5
    clock.advance(hours=6)
    empty=await collector.collect(LOC,cache_only=True)
    assert empty.status=='unavailable' and empty.valid_count==0

async def test_stale_policy_independent_of_load(setup):
    clock,client,store,collector=setup
    await collector.collect(LOC)
    collector.policy=replace(collector.policy,stale_after=timedelta(hours=6))
    result=await collector.collect(LOC,cache_only=True)
    assert result.status=='stale' and result.completeness=='complete'
    assert result.last_successful_collection==AT
    clock.advance(minutes=20)
    later=await collector.collect(LOC,cache_only=True)
    assert later.data_age_seconds==1200

async def test_shared_metadata_independent_locations(setup):
    clock,client,store,collector=setup
    await collector.collect(LOC)
    other=Location(51,-114)
    result=await collector.collect(other)
    assert result.requests.metadata_requests==0 and result.requests.point_requests==6
    assert client.discoveries==1
    assert len((await store.load()).values)==12
    assert location_key(Location(0,-0.0))==location_key(Location(0.0,0))
    assert location_key(LOC)!=location_key(Location(53.54000001,-113.5))

@pytest.mark.parametrize('horizon',[1,6,24,73])
async def test_horizons_and_end_of_coverage(setup,horizon):
    clock,client,store,collector=setup
    collector.policy=replace(collector.policy,horizon=horizon,max_requests=100)
    result=await collector.collect(LOC)
    expected=min(horizon,60)  # OLD+72h inclusive; current time is OLD+12h10m.
    assert result.valid_count==expected
    assert result.missing_count==horizon-expected
    assert result.status==('ok' if expected==horizon else 'partial')
    assert [r.datetime for r in result.forecast]==sorted(r.datetime for r in result.forecast)
    assert all(r.datetime > clock() for r in result.forecast)

def test_midnight_future_selection_and_cost():
    at=timestamp('2026-10-31T23:00:00Z')
    times=requested_times(at,6)
    assert times[0]==timestamp('2026-11-01T00:00:00Z')
    assert estimate_cost(73,2,installations=600)['aggregate_daily_before_retries']==88800

async def test_budgets_persist_restart(setup):
    clock,client,store,collector=setup
    collector.policy=replace(collector.policy,max_requests=3,daily_requests=4)
    first=await collector.collect(LOC)
    assert first.requests.requests==3 and first.valid_count==2
    second=ForecastCollector(client,store,policy=collector.policy,clock=clock)
    result=await second.collect(LOC)
    assert result.requests.requests==1 and result.valid_count==3
    result=await second.collect(LOC,force=True)
    assert result.requests.requests==0 and result.requests.daily_used==4
    clock.advance(days=1,minutes=1)
    result=await second.collect(LOC)
    assert result.requests.requests>0

async def test_failure_cycles_bound_and_permanent_errors(setup):
    clock,client,store,collector=setup
    client.fail=set(range(24))
    for delay in (0,16,31,61):
        clock.advance(minutes=delay)
        await collector.collect(LOC)
    # The first future slot is retried only three cycles, even with force.
    valid=AT.replace(minute=0)+timedelta(hours=1)
    assert sum(t==valid for _,t,_ in client.calls)==3
    assert all(f.attempts<=3 for f in (await store.load()).failures.values())

async def test_permanent_errors_not_retried(setup):
    clock,client,store,collector=setup
    client.fail={2}; client.error=ServiceError('HTTP 400')
    await collector.collect(LOC)
    clock.advance(minutes=20)
    result=await collector.collect(LOC,force=True)
    assert result.requests.point_requests==0

async def test_cache_only_dry_run_never_network(setup):
    clock,client,store,collector=setup
    first=await collector.collect(LOC,dry_run=True)
    assert first.requests.requests==0 and first.requests.planned_metadata
    assert not store.path.exists()
    await collector.collect(LOC)
    client.discover=AsyncMock(side_effect=AssertionError('network'))
    client.fetch=AsyncMock(side_effect=AssertionError('network'))
    body=store.path.read_bytes()
    for mode in ({'cache_only':True},{'dry_run':True}):
        result=await collector.collect(LOC,**mode)
        assert result.status=='ok' and result.requests.requests==0
    assert store.path.read_bytes()==body

async def test_pruning(setup):
    clock,client,store,collector=setup
    await collector.collect(LOC)
    state=await store.load()
    state.prune(clock(),max_entries=2)
    assert len(state.values)==2
    state.prune(clock()+timedelta(days=3))
    assert not state.values and not state.requests

@pytest.mark.parametrize('body',[b'{bad', b'[]',b'{"schema_version":999}',b'null'])
async def test_corrupt_and_unsupported(tmp_path,body):
    store=JSONStore(tmp_path/'cache.json'); store.path.write_bytes(body)
    with pytest.raises(CacheError): await store.load()
    assert store.path.read_bytes()==body

async def test_load_revalidates_metadata_and_concentration(setup):
    clock,client,store,collector=setup
    await collector.collect(LOC)
    data=json.loads(store.path.read_bytes())
    identity=next(iter(data['values']))
    data['values'][identity]['pm25']=123
    with pytest.raises(CacheError): decode(data)

async def test_interrupted_atomic_replace_preserves_previous(setup,monkeypatch):
    clock,client,store,collector=setup
    await collector.collect(LOC)
    original=store.path.read_bytes()
    state=await store.load(); state.values.clear()
    def fail(*args): raise OSError('interrupted')
    monkeypatch.setattr('canadian_smoke.storage.os.replace',fail)
    with pytest.raises(OSError): await store.save(state)
    assert store.path.read_bytes()==original
    assert not list(store.path.parent.glob('*.tmp'))

async def test_concurrent_process_lock(setup):
    clock,client,store,collector=setup
    async with store.transaction():
        with pytest.raises(CacheError):
            async with JSONStore(store.path).transaction(): pass

@pytest.mark.parametrize('value,seconds', [('3600',3600),('Sun, 01 Nov 2026 02:10:00 GMT',7200),('bad',900),('-1',900),('0',900)])
def test_retry_after(value,seconds):
    assert retry_deadline(value,AT,timedelta(minutes=15))==AT+timedelta(seconds=seconds)

@pytest.mark.parametrize('status',[429,503])
async def test_http_throttle_no_immediate_retry(status):
    response=Response(status=status); response.headers={'Retry-After':'3600'}
    session=Session([response]); clock=Clock()
    client=GeoMetClient(session,clock=clock,sleep=AsyncMock())
    with pytest.raises(RateLimited): await client.discover()
    with pytest.raises(RateLimited): await client.discover()
    assert len(session.calls)==1
    client.sleep.assert_not_awaited()

async def test_throttle_persisted_across_restart(tmp_path):
    clock=Clock(); response=Response(status=429); response.headers={}
    store=JSONStore(tmp_path/'cache.json')
    client=GeoMetClient(Session([response]),clock=clock)
    result=await ForecastCollector(client,store,clock=clock).collect(LOC)
    assert result.cooldown_until==AT+timedelta(minutes=15)
    session=Session([]); client=GeoMetClient(session,clock=clock)
    restarted=ForecastCollector(client,store,clock=clock)
    result=await restarted.collect(LOC,force=True)
    assert result.requests.requests==0 and not session.calls

async def test_network_retries_count_toward_budget(tmp_path):
    clock=Clock(); session=Session([Response(error=TimeoutError())]*3)
    client=GeoMetClient(session,clock=clock,sleep=AsyncMock())
    collector=ForecastCollector(client,JSONStore(tmp_path/'cache.json'),clock=clock,
                                policy=CollectionPolicy(max_requests=2))
    result=await collector.collect(LOC)
    assert result.requests.requests==2 and result.requests.retries==1
    assert len(session.calls)==2 and result.status=='unavailable'

async def test_sparse_advertised_hours_are_not_invented(setup):
    clock,client,store,collector=setup
    meta=metadata(OLD,clock)
    vals=tuple(t for t in meta.time.values if t.hour!=3)
    meta=replace(meta,time=Dimension(','.join(t.isoformat() for t in vals),vals,None))
    async def discover():
        await client.request_gate('GetCapabilities',False)
        return meta
    client.discover=discover
    result=await collector.collect(LOC)
    assert result.valid_count==5 and result.forecast[2].error=='unavailable'
    assert not any(t.hour==3 for _,t,_ in client.calls)

async def test_incomplete_new_run_and_old_expired_no_mixing(setup):
    clock,client,store,collector=setup
    await collector.collect(LOC)
    clock.advance(hours=1); client.run=NEW; client.fail={3,4}
    result=await collector.collect(LOC)
    assert result.status=='partial' and result.model_run==OLD and result.valid_count==5
    assert result.missing_count==1
    assert {e.value.model_run for e in result.forecast if e.value}=={OLD}

async def test_point_failure_retry_exhaustion_real_client(tmp_path):
    clock=Clock()
    session=Session([Response(BODY)]+[Response(error=TimeoutError()) for _ in range(6)])
    client=GeoMetClient(session,clock=clock,sleep=AsyncMock())
    collector=ForecastCollector(client,JSONStore(tmp_path/'cache.json'),clock=clock,
                                policy=CollectionPolicy(horizon=2,max_requests=20))
    result=await collector.collect(LOC)
    assert result.requests.requests==7 and result.requests.retries==4
    assert result.status=='unavailable'
    assert all(e.error=='network_error' for e in result.forecast)

async def test_parallel_completion_order_does_not_change_output(setup):
    clock,client,store,collector=setup
    original=client.fetch
    completed=[]
    even_done={hour: asyncio.Event() for hour in (2,4,6)}
    async def fetch(loc,valid,run):
        if valid.hour%2: await even_done[valid.hour+1].wait()
        result=await original(loc,valid,run)
        completed.append(valid.hour)
        if not valid.hour%2: even_done[valid.hour].set()
        return result
    client.fetch=fetch
    result=await collector.collect(LOC)
    assert completed[0]==2
    assert [r.datetime.hour for r in result.forecast]==[1,2,3,4,5,6]

async def test_cancelled_collection_reserves_retry_cycle_and_releases_lock(setup):
    clock,client,store,collector=setup
    entered=asyncio.Event()
    async def fetch(loc,valid,run):
        await client.request_gate('GetFeatureInfo',False)
        entered.set()
        await asyncio.Event().wait()
    client.fetch=fetch
    task=asyncio.create_task(collector.collect(LOC))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError): await task
    state=await store.load()
    assert state.failures and all(f.retry_at>AT for f in state.failures.values())
    assert client.request_gate is None
    async with store.transaction(): pass

async def test_metadata_ttl_and_force_floor(setup):
    clock,client,store,collector=setup
    await collector.collect(LOC)
    await collector.collect(LOC,force=True)
    assert client.discoveries==1
    clock.advance(minutes=6)
    result=await collector.collect(LOC,force=True)
    assert client.discoveries==2 and result.requests.point_requests==0
    assert result.next_discovery_at==clock()+timedelta(minutes=30)

async def test_persistent_cooldown_blocks_missing_points(setup):
    clock,client,store,collector=setup
    client.fail={2}
    await collector.collect(LOC)
    state=await store.load(); state.cooldown_until=AT+timedelta(hours=2)
    await store.save(state)
    clock.advance(minutes=20)
    result=await ForecastCollector(client,store,clock=clock).collect(LOC,force=True)
    assert result.requests.requests==0 and result.valid_count==5
    assert result.requests.available_request_budget==0

async def test_future_run_not_selected(setup):
    clock,client,store,collector=setup
    meta=metadata(NEW,clock)
    future=NEW+timedelta(hours=12)
    refs=(OLD,NEW,future)
    meta=replace(meta,reference_time=Dimension(','.join(t.isoformat() for t in refs),refs,future))
    async def discover():
        await client.request_gate('GetCapabilities',False)
        return meta
    client.discover=discover
    result=await collector.collect(LOC)
    assert result.latest_advertised_run==future and result.model_run==NEW

async def test_wrong_cache_keys_rejected(setup):
    clock,client,store,collector=setup
    await collector.collect(LOC)
    data=json.loads(store.path.read_bytes())
    identity=next(iter(data['values']))
    value=data['values'].pop(identity)
    data['values'][key(LOC,NEW,timestamp(value['datetime']))]=value
    with pytest.raises(CacheError): decode(data)

async def test_storage_failure_cancels_workers_before_unlock(setup,monkeypatch):
    clock,client,store,collector=setup
    original=store.save
    count=0
    async def save(state):
        nonlocal count
        count+=1
        if count==6: raise OSError('disk full')
        await original(state)
    monkeypatch.setattr(store,'save',save)
    with pytest.raises(OSError): await collector.collect(LOC)
    assert client.request_gate is None
    async with store.transaction(): pass

async def test_orphan_temporary_file_not_loaded(tmp_path):
    store=JSONStore(tmp_path/'cache.json')
    (tmp_path/'cache.json.interrupted.tmp').write_text('{partial')
    assert not (await store.load()).values

@pytest.mark.parametrize('kwargs',[{'horizon':0},{'horizon':74},{'max_requests':0},{'daily_requests':0},{'retry_delay':timedelta(0)},{'metadata_ttl':timedelta(minutes=1)}])
def test_invalid_policy(kwargs):
    with pytest.raises(ValueError): CollectionPolicy(**kwargs)

async def test_hourly_policy_extends_before_discovery_and_survives_restart(setup):
    clock, client, store, collector = setup
    collector.policy = replace(collector.policy, metadata_ttl=timedelta(hours=1))
    await collector.collect(LOC)
    clock.advance(minutes=50)
    collector = ForecastCollector(client, JSONStore(store.path), policy=collector.policy, clock=clock)
    result = await collector.collect(LOC)
    assert result.requests.metadata_requests == 0
    assert result.requests.point_requests == 1
    assert result.valid_count == 6
    clock.advance(minutes=9, seconds=59)
    collector = ForecastCollector(client, JSONStore(store.path), policy=collector.policy, clock=clock)
    assert (await collector.collect(LOC)).requests.requests == 0
    clock.advance(seconds=1)
    assert (await collector.collect(LOC)).requests.metadata_requests == 1
    assert CollectionPolicy().metadata_ttl == timedelta(minutes=30)


def two_run_cache(at, stale_hours, fresh_hours, stale_run, fresh_run):
    """A cache holding a stale run and a fresh run with distinct values."""
    state = CacheState()
    wanted = requested_times(at, 6)
    for run, hours, raw in ((stale_run, stale_hours, 3e-8), (fresh_run, fresh_hours, 7.5e-9)):
        for index in hours:
            valid = wanted[index]
            state.values[key(LOC, run, valid)] = Forecast(
                valid, run, LOC, Location(53.5112, -113.4694), raw, raw * 1e9,
                'surface PM2.5 [kg/m³]', None, at - timedelta(minutes=30))
    runs = (stale_run, fresh_run)
    valid = tuple(fresh_run + timedelta(hours=i) for i in range(73))
    state.metadata = Capabilities('RAQDPS.Sfc_PM2.5-WildfireSmokePlume',
        Dimension(','.join(t.isoformat() for t in valid), valid, None),
        Dimension(','.join(t.isoformat() for t in runs), runs, None), at - timedelta(minutes=5))
    return state, wanted


@pytest.mark.parametrize('fresh_hours', [(0, 1, 2, 3), (1, 2, 3, 4)])
async def test_fresh_partial_run_beats_stale_partial_run(setup, fresh_hours):
    """Neither run complete: rank by usable (present and fresh) hours."""
    clock, client, store, collector = setup
    clock.at = timestamp('2026-11-02T13:10:00Z')
    stale_run, fresh_run = timestamp('2026-11-01T12:00:00Z'), timestamp('2026-11-02T00:00:00Z')
    state, wanted = two_run_cache(clock.at, range(5), fresh_hours, stale_run, fresh_run)
    await store.save(state)
    result = await collector.collect(LOC, cache_only=True)
    assert result.model_run == fresh_run and not result.stale
    assert result.status == 'partial' and result.valid_count == 4
    assert [h.datetime for h in result.forecast] == list(wanted)
    assert {h.value.model_run for h in result.forecast if h.value} == {fresh_run}
    first = result.forecast[0]
    if 0 in fresh_hours:
        # The user receives the fresh prediction for the first requested hour.
        assert first.value.pm25 == 7.5e-9 * 1e9 and first.value.datetime == wanted[0]
    else:
        # A missing first hour is never filled from the stale run or a later hour.
        assert first.value is None and first.error == 'unavailable'
        assert result.forecast[1].value.datetime == wanted[1]


async def test_fresh_partial_run_beats_complete_stale_run(setup):
    """Usable fresh hours win over a stale run, even one covering every hour."""
    clock, client, store, collector = setup
    clock.at = timestamp('2026-11-02T13:10:00Z')
    stale_run, fresh_run = timestamp('2026-11-01T12:00:00Z'), timestamp('2026-11-02T00:00:00Z')
    state, _ = two_run_cache(clock.at, range(6), range(5), stale_run, fresh_run)
    await store.save(state)
    result = await collector.collect(LOC, cache_only=True)
    assert result.model_run == fresh_run and not result.stale
    assert result.status == 'partial' and result.valid_count == 5
    assert {h.value.model_run for h in result.forecast if h.value} == {fresh_run}


async def test_complete_stale_run_used_when_no_fresh_run_has_usable_hours(setup):
    """With nothing usable from the fresh run, the stale run is shown, labelled stale."""
    clock, client, store, collector = setup
    clock.at = timestamp('2026-11-02T13:10:00Z')
    stale_run, fresh_run = timestamp('2026-11-01T12:00:00Z'), timestamp('2026-11-02T00:00:00Z')
    state, _ = two_run_cache(clock.at, range(6), (), stale_run, fresh_run)
    await store.save(state)
    result = await collector.collect(LOC, cache_only=True)
    assert result.candidate_run == fresh_run
    assert result.model_run == stale_run and result.status == 'stale' and result.completeness == 'complete'


async def test_collection_crossing_hour_boundary_is_evaluated_once(setup):
    """Window and status share the collection's start instant."""
    clock, client, store, collector = setup
    clock.at = start = timestamp('2026-11-01T00:59:57Z')
    fetch = client.fetch
    async def slow_fetch(loc, valid, run):
        clock.advance(seconds=1)  # Each request takes a second and crosses 01:00.
        return await fetch(loc, valid, run)
    client.fetch = slow_fetch
    result = await collector.collect(LOC)
    assert clock.at > timestamp('2026-11-01T01:00:00Z')
    assert result.retrieved_at == start
    assert [h.datetime for h in result.forecast] == list(requested_times(start, 6))
    assert result.forecast[0].datetime == timestamp('2026-11-01T01:00:00Z')
    assert result.status == 'ok' and result.valid_count == 6 and result.forecast[0].error is None
    assert result.requests.point_requests == 6
    # The caller's follow-up after the boundary fetches only the newly needed hour.
    follow_up = await collector.collect(LOC)
    assert follow_up.requests.requests == 1 and follow_up.status == 'ok'
    assert follow_up.forecast[0].datetime == timestamp('2026-11-01T02:00:00Z')
    assert follow_up.forecast[-1].datetime == timestamp('2026-11-01T07:00:00Z')
    assert follow_up.forecast[-1].value.retrieved_at > timestamp('2026-11-01T01:00:00Z')
    assert follow_up.forecast[0].value.retrieved_at < timestamp('2026-11-01T01:00:00Z')
