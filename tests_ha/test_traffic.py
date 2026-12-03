"""Deterministic 48-hour HTTP simulations; no publication SLA is implied."""
import asyncio
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


async def simulate(hass, monkeypatch, tmp_path, minutes, locations, scenario):
    from custom_components.canadian_smoke_forecast.coordinator import (
        SmokeCoordinator, network_deadline, next_hour)
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke import Location

    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    now = [start + timedelta(minutes=10)]
    calls, successes, detected = [], set(), {}
    totals = Counter()
    ages, coverage, ledger_sizes = [], [], []
    per_location = Counter()
    faults = Counter()
    path = tmp_path / f'{minutes}-{locations}-{scenario}.json'
    point_template = json.loads((Path(__file__).parents[1] / 'tests/fixtures/forecast.json').read_text())

    def published():
        # Hypothetical 40-minute publication lag after 00/12 UTC initialization.
        t = now[0] - timedelta(minutes=40)
        return t.replace(hour=(t.hour // 12)*12, minute=0, second=0, microsecond=0)

    def get(url, **kwargs):
        p = kwargs['params']; op = p['REQUEST']; at = now[0]
        persisted = json.loads(path.read_text())
        assert len(persisted['requests']) == 1 + sum(t > at-timedelta(days=1) for t, _ in calls)
        calls.append((at, dict(p)))
        if op != 'GetCapabilities': per_location[p['BBOX']] += 1
        status, headers = 200, {}
        elapsed = (at-start).total_seconds()/3600
        if scenario == 'failures':
            if 2 <= elapsed < 3 and faults['timeout'] == 0:
                faults['timeout'] += 1
                raise TimeoutError()
            if 4 <= elapsed < 5 and faults['http'] == 0:
                faults['http'] += 1; status = 500
            if 6 <= elapsed < 7 and faults['429'] == 0:
                faults['429'] += 1; status = 429; headers = {'Retry-After': '7200'}
            if op != 'GetCapabilities' and p['TIME'][11:13] == '16': status = 400
        if scenario == 'publication' and 12.66 <= elapsed < 13.5 and op == 'GetCapabilities':
            faults['discovery'] += 1
            raise TimeoutError()
        run = published()
        if op == 'GetCapabilities':
            stamp = lambda t: t.isoformat()
            body = (f'<WMS_Capabilities xmlns="http://www.opengis.net/wms" version="1.3.0"><Capability><Layer><Name>RAQDPS.Sfc_PM2.5-WildfireSmokePlume</Name>'
                    f'<Dimension name="time" units="ISO8601">{stamp(run)}/{stamp(run+timedelta(hours=72))}/PT1H</Dimension>'
                    f'<Dimension name="reference_time" units="ISO8601">{stamp(run)}</Dimension>'
                    '</Layer></Capability></WMS_Capabilities>').encode()
            if status == 200: detected.setdefault(run, at)
        else:
            data = json.loads(json.dumps(point_template))
            props = data['features'][0]['properties']
            props.update(time=p['TIME'], dim_reference_time=p['DIM_REFERENCE_TIME'], value=0)
            requested_run = datetime.fromisoformat(p['DIM_REFERENCE_TIME'])
            if scenario == 'publication' and at < requested_run + timedelta(hours=2) and int(p['TIME'][11:13]) % 3 == 0:
                props['value'] = None
            identity = (p['BBOX'], p['TIME'], p['DIM_REFERENCE_TIME'])
            if status == 200 and props['value'] is not None:
                assert identity not in successes, 'successful cached point was refetched'
                successes.add(identity)
            body = json.dumps(data).encode()
        class Response:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def iter_chunked(self, size): yield body
        response = Response(); response.status = status; response.headers = headers; response.content = response
        return response

    async def create():
        c = SmokeCoordinator(hass)
        c.storage.path = path
        c.clock = c.collector.clock = c.collector.client.clock = lambda: now[0]
        c.collector.client.sleep = AsyncMock()
        c.collector.jitter = c.collector.client.jitter = lambda: 0
        c.collector.policy = replace(c.collector.policy, metadata_ttl=timedelta(minutes=minutes))
        c.jitter = timedelta(seconds=60)
        monkeypatch.setattr(c.collector.client.session, 'get', get)
        for i in range(locations): await c.add_location(str(i), Location(50+i, -110))
        return c

    c = await create()
    if scenario == 'budget':
        # Real persisted reservations, mirrored in the mock's independent ledger.
        state = await c.storage.load()
        state.requests = [start]*195
        calls.extend((start, {'REQUEST': 'seed'}) for _ in range(195))
        await c.storage.save(state)
    due = now[0] + c.jitter
    restarted = False
    while now[0] < start + timedelta(hours=48, minutes=10):
        now[0] = min(next_hour(now[0]), due)
        if now[0] >= start + timedelta(hours=48, minutes=10): break
        live = now[0] >= due
        before = len(calls)
        await c.cycle(cache_only=not live)
        for s in c.data.values():
            assert len({h.value.model_run for h in s.forecast if h.value}) <= 1
            assert all(h.value.pm25 == 0 for h in s.forecast if h.value)
            assert s.requests.requests <= 24 and s.requests.daily_used <= 200
            totals['cache_hits'] += s.requests.cache_hits
            totals['retries'] += s.requests.retries
            ledger_sizes.append(s.requests.daily_used)
            if live:
                coverage.append(s.valid_count)
                if s.model_age_seconds is not None: ages.append(s.model_age_seconds/3600)
        if not live: assert len(calls) == before
        if live: due = network_deadline(now[0], c.data.values(), c.jitter)
        if scenario == 'restart' and not restarted and now[0] >= start+timedelta(hours=23):
            # Restart one second before the pending deadline; all objects are rebuilt.
            now[0] = due-timedelta(seconds=1)
            saved = path.read_bytes(); await c.async_shutdown(); c = await create()
            assert path.read_bytes() == saved
            # Use the actual warm/partial startup decision, then drive its deadline offline.
            c.start()
            due = c.network_at
            c.task.cancel()
            await asyncio.gather(c.task, return_exceptions=True)
            c.task = None
            restarted = True
        if scenario == 'failures' and not restarted and faults['429']:
            saved = path.read_bytes(); n = len(calls)
            await c.async_shutdown(); c = await create()
            await c.cycle(cache_only=False)
            assert len(calls) == n and path.read_bytes() == saved
            restarted = True
    await c.async_shutdown()
    measured = [(t,p) for t,p in calls if p['REQUEST'] != 'seed']
    metadata = sum(p['REQUEST']=='GetCapabilities' for _,p in measured)
    delays = [(t-r-timedelta(minutes=40)).total_seconds()/60 for r,t in detected.items() if r >= start]
    result = dict(ttl=minutes, locations=locations, scenario=scenario, metadata=metadata,
                  points=len(measured)-metadata, total=len(measured), **totals,
                  point_attempts_by_location=list(per_location.values()),
                  min_coverage=min(coverage), incomplete_cycles=sum(v<6 for v in coverage),
                  max_model_age_hours=round(max(ages),3), max_ledger=max(ledger_sizes),
                  detection_minutes=[round(x,3) for x in delays])
    if scenario in ('normal','restart'):
        assert min(coverage)==6
        assert max(delays) <= minutes+2
    if scenario == 'publication': assert faults['discovery'] >= 3
    if scenario == 'budget': assert result['max_ledger']==200
    if scenario == 'failures': assert faults == {'timeout':1,'http':1,'429':1}
    return result


@pytest.mark.parametrize(('locations', 'scenario'), [(1,'normal'), (2,'normal'), (3,'normal'), (3,'publication'), (3,'failures'), (3,'restart'), (3,'budget')])
async def test_multiday(hass, monkeypatch, tmp_path, locations, scenario):
    results = [await simulate(hass, monkeypatch, tmp_path, ttl, locations, scenario) for ttl in (30,60)]
    if scenario in ('normal','restart'):
        assert results[1]['metadata'] < results[0]['metadata']
        assert results[1]['points'] <= results[0]['points']
    print('TRAFFIC ' + json.dumps(results, sort_keys=True))


async def test_supported_location_capacity(hass, monkeypatch, tmp_path):
    """MAX_LOCATIONS keeps full coverage without upstream faults; one more cannot."""
    from custom_components.canadian_smoke_forecast.const import MAX_LOCATIONS
    supported = await simulate(hass, monkeypatch, tmp_path, 60, MAX_LOCATIONS, 'normal')
    assert supported['min_coverage'] == 6 and supported['incomplete_cycles'] == 0
    # 192 of 200: little headroom remains for retries or delayed publication.
    assert supported['max_ledger'] == 192
    over = await simulate(hass, monkeypatch, tmp_path, 60, MAX_LOCATIONS + 1, 'capacity')
    assert over['max_ledger'] == 200 and over['min_coverage'] < 6 and over['incomplete_cycles'] > 0
    print('CAPACITY ' + json.dumps([supported, over], sort_keys=True))
