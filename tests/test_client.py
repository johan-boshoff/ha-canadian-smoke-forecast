import asyncio
import copy
from datetime import timedelta
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock
import aiohttp
import pytest
import canadian_smoke
from canadian_smoke import GeoMetClient, Location
from canadian_smoke.client import query, select_window
from canadian_smoke.errors import InvalidResponse, MissingData, NetworkError, RateLimited, ServiceError, Unavailable
from canadian_smoke import parsing as p

FIX = Path(__file__).parent / 'fixtures'
BODY = (FIX/'capabilities.xml').read_bytes()
DATA = json.loads((FIX/'forecast.json').read_bytes())
AT = p.timestamp('2026-10-31T23:08:00Z')
VALID = p.timestamp('2026-11-01T00:00:00Z')
RUN = p.timestamp('2026-10-31T12:00:00Z')
LOC = Location(53.54, -113.5)

def parse(data):
    return p.forecast(json.dumps(data).encode(), LOC, VALID, RUN, AT)

def test_recorded_capabilities():
    meta = p.capabilities(BODY, AT)
    assert meta.reference_time.values[-1] == RUN
    assert len(meta.time.values) == 73
    run, window = select_window(meta, AT)
    assert run == RUN and window == tuple(VALID+timedelta(hours=i) for i in range(6))

@pytest.mark.parametrize('expression,count', [('2026-01-01T00:00:00Z/2026-01-02T00:00:00Z/PT1H',25), ('2026-01-01T00:00:00+00:00/2026-01-03T00:00:00Z/P1D',3), ('2026-01-01T00:00:00Z,2026-01-01T00:00:00Z',1), ('2026-01-01T00:00:00Z/2026-01-01T01:00:00Z/PT30M',3)])
def test_intervals(expression,count):
    assert len(p.times(expression)) == count

@pytest.mark.parametrize('expression',['', 'current', '2026-01-01T00:00:00', '2026-01-01T00:00:00Z/2026-01-02T00:00:00Z/PT0H', '2026-01-01T00:00:00Z/2026-01-02T00:00:00Z/P1M', '2026-01-02T00:00:00Z/2026-01-01T00:00:00Z/PT1H', '2026-01-01T00:00:00Z/2026-01-02T00:00:00Z/PT1S'])
def test_bad_intervals(expression):
    with pytest.raises(InvalidResponse): p.times(expression)

def test_inheritance_and_sibling_isolation():
    dims = '<Dimension name="time" units="ISO8601">2026-11-01T00:00:00Z/2026-11-01T05:00:00Z/PT1H</Dimension><Dimension name="reference_time" units="ISO8601">2026-10-31T00:00:00Z</Dimension>'
    xml = f'<WMS_Capabilities xmlns="http://www.opengis.net/wms" version="1.3.0"><Capability><Layer>{dims}<Layer><Name>unrelated</Name><Dimension name="time">bad</Dimension></Layer><Layer><Name>{p.LAYER}</Name><Dimension name="reference_time" units="ISO8601">2026-10-31T12:00:00Z</Dimension></Layer></Layer></Capability></WMS_Capabilities>'
    meta = p.capabilities(xml.encode(), AT)
    assert meta.reference_time.values == (RUN,)
    assert len(meta.time.values) == 6

@pytest.mark.parametrize('body',[b'bad',b'<x/>',BODY.replace(p.LAYER.encode(),b'other'),BODY.replace(b'ISO8601',b'bad')])
def test_bad_capabilities(body):
    with pytest.raises(InvalidResponse): p.capabilities(body, AT)

def test_query():
    q=query(LOC,VALID,RUN)
    assert q['BBOX']=='53.44,-113.6,53.64,-113.4'
    assert q['I']==q['J']=='5' and q['WIDTH']=='11'
    assert q['TIME']=='2026-11-01T00:00:00Z'
    assert q['DIM_REFERENCE_TIME']=='2026-10-31T12:00:00Z'
    with pytest.raises(ValueError): query(Location(90,0),VALID,RUN)
    with pytest.raises(ValueError): query(LOC,VALID,RUN,pixels=2)

@pytest.mark.parametrize('value',[0,1e-9,2.5e-8])
def test_conversion(value):
    data=copy.deepcopy(DATA); data['features'][0]['properties']['value']=value
    result=parse(data)
    assert result.pm25 == pytest.approx(value*1e9)
    assert result.raw_value==value and result.sampled_location != LOC

@pytest.mark.parametrize('value',[None,'0','bad',True,float('nan'),float('inf'),-1,[],{}])
def test_bad_values(value):
    data=copy.deepcopy(DATA); data['features'][0]['properties']['value']=value
    with pytest.raises(MissingData if value is None else InvalidResponse): parse(data)

@pytest.mark.parametrize('key',['time','dim_reference_time'])
def test_time_mismatch(key):
    data=copy.deepcopy(DATA); data['features'][0]['properties'][key]='2026-01-01T00:00:00Z'
    with pytest.raises(InvalidResponse): parse(data)

@pytest.mark.parametrize('data',[{},[],{'type':'FeatureCollection','layer':p.LAYER,'features':None}])
def test_bad_structure(data):
    with pytest.raises(InvalidResponse): parse(data)

def test_empty_and_missing():
    data=copy.deepcopy(DATA); data['features']=[]
    with pytest.raises(MissingData): parse(data)
    del data['features']
    with pytest.raises(InvalidResponse): parse(data)

@pytest.mark.parametrize('body,error',[(b'not json',InvalidResponse),(b'<html/>',InvalidResponse),(b'<ServiceExceptionReport><ServiceException code="InvalidDimensionValue">bad</ServiceException></ServiceExceptionReport>',Unavailable),(b'<ExceptionReport><Exception exceptionCode="Other"/></ExceptionReport>',ServiceError)])
def test_bad_bodies(body,error):
    with pytest.raises(error): p.forecast(body,LOC,VALID,RUN,AT)

class Response:
    def __init__(self, body=BODY, status=200, error=None, tracker=None):
        self.body,self.status,self.error,self.tracker=body,status,error,tracker
        self.content=self
    async def __aenter__(self):
        if self.error: raise self.error
        if self.tracker is not None:
            self.tracker[0]+=1; self.tracker[1]=max(self.tracker)
        return self
    async def __aexit__(self,*args):
        if self.tracker is not None: self.tracker[0]-=1
    async def iter_chunked(self,size):
        await asyncio.sleep(0)
        yield self.body

class Session:
    def __init__(self,responses): self.responses=iter(responses); self.calls=[]
    def get(self,*args,**kwargs):
        self.calls.append(kwargs); return next(self.responses)

@pytest.mark.parametrize('failure',[asyncio.TimeoutError(),aiohttp.ClientConnectionError()])
async def test_retry_success_and_exhaustion(failure):
    session=Session([Response(error=failure),Response()]); sleep=AsyncMock()
    client=GeoMetClient(session,sleep=sleep,jitter=lambda:0,clock=lambda:AT)
    await client.discover()
    assert sleep.await_args.args==(0.25,)
    assert len(session.calls)==2 and session.calls[0]['headers']['User-Agent'].startswith('canadian-smoke')
    client=GeoMetClient(Session([Response(error=failure)]*3),sleep=sleep,clock=lambda:AT)
    with pytest.raises(NetworkError): await client.discover()

async def test_http_retry_and_no_retry_invalid():
    session=Session([Response(status=503),Response()])
    await GeoMetClient(session,sleep=AsyncMock()).discover()
    for response,error in [(Response(status=403),ServiceError),(Response(b'bad'),InvalidResponse)]:
        session=Session([response])
        with pytest.raises(error): await GeoMetClient(session).discover()
        assert len(session.calls)==1

async def test_semaphore_and_cancellation():
    tracker=[0,0]
    client=GeoMetClient(Session([Response(tracker=tracker) for _ in range(6)]))
    await asyncio.gather(*(client.discover() for _ in range(6)))
    assert tracker == [0,2]
    client=GeoMetClient(Session([Response(error=asyncio.CancelledError())]))
    with pytest.raises(asyncio.CancelledError): await client.discover()

@pytest.mark.parametrize('failures,status',[(set(),'ok'),({1},'partial'),(set(range(6)),'unavailable')])
async def test_batch_order_partial(failures,status):
    client=GeoMetClient(Session([]),clock=lambda:AT)
    client.discover=AsyncMock(return_value=p.capabilities(BODY,AT))
    async def fetch(location,valid,run):
        hour=int((valid-VALID).total_seconds()/3600)
        await asyncio.sleep((6-hour)*0.001)
        if hour in failures: raise MissingData('No feature')
        data=copy.deepcopy(DATA); data['features'][0]['properties']['time']=valid.isoformat()
        return p.forecast(json.dumps(data).encode(),location,valid,run,AT)
    client.fetch=fetch
    batch=await client.six_hours(LOC)
    assert batch.status==status and not batch.stale
    assert [r.datetime for r in batch.forecast]==[VALID+timedelta(hours=i) for i in range(6)]
    assert sum(r.error is not None for r in batch.forecast)==len(failures)
    json.dumps(batch.to_dict(),allow_nan=False)

async def test_run_transition_and_no_window():
    client=GeoMetClient(Session([]),clock=lambda:AT)
    next_body=BODY.replace(b'2026-10-31T12:00:00Z',b'2026-11-01T00:00:00Z')
    first=p.capabilities(BODY,AT)
    second=p.capabilities(next_body,VALID)
    assert select_window(first,AT)[0]==RUN
    assert select_window(second,VALID)[0]==VALID
    assert select_window(second,VALID+timedelta(days=10))==(None,())
    client.discover=AsyncMock(return_value=first)
    batch=await client.six_hours(LOC,at=VALID+timedelta(days=10))
    assert batch.status=='unavailable' and batch.forecast==()

async def test_staleness():
    client=GeoMetClient(Session([]),clock=lambda:AT+timedelta(days=2))
    client.discover=AsyncMock(return_value=p.capabilities(BODY,AT))
    client.fetch=AsyncMock(side_effect=MissingData('missing'))
    assert (await client.six_hours(LOC,at=AT)).stale

@pytest.mark.parametrize('mutation', ['layer','geometry','coordinate','value_missing','unit','duplicate'])
def test_additional_validation(mutation):
    data=copy.deepcopy(DATA)
    if mutation=='layer': data['layer']='wrong'
    if mutation=='geometry': data['features'][0]['geometry']['type']='Polygon'
    if mutation=='coordinate': data['features'][0]['geometry']['coordinates']=[0,100]
    if mutation=='value_missing': del data['features'][0]['properties']['value']
    if mutation=='unit': data['features'][0]['properties']['title_en']='PM2.5 [ug/m3]'
    if mutation=='duplicate': data['features']*=2
    with pytest.raises(InvalidResponse): parse(data)

async def test_oversized_response():
    with pytest.raises(InvalidResponse):
        await GeoMetClient(Session([Response(b'x'*8_000_001)])).discover()

def test_nomatch_and_xml_entities():
    with pytest.raises(Unavailable):
        p.xml_root(b'<ServiceExceptionReport><ServiceException code="NoMatch" locator="time"/></ServiceExceptionReport>')
    with pytest.raises(InvalidResponse):
        p.xml_root(b'<!DOCTYPE x [<!ENTITY x "boom">]><x>&x;</x>')


@pytest.mark.parametrize('override', [None, 'caller-product/7.8 (custom identity)'])
async def test_user_agent_default_and_override(override):
    expected = override or f'canadian-smoke/{canadian_smoke.__version__} (+https://github.com/johan-boshoff/ha-canadian-smoke-forecast)'
    session = Session([Response(status=503), Response(), Response(json.dumps(DATA).encode())])
    options = {} if override is None else {'user_agent': override}
    client = GeoMetClient(session, sleep=AsyncMock(), clock=lambda: AT, **options)
    await client.discover()
    await client.fetch(LOC, VALID, RUN)
    assert len(session.calls) == 3
    assert all(call['headers'] == {'User-Agent': expected} for call in session.calls)


# Upstream response defects must surface as GeoMetError, never as exceptions
# that escape the collector and stop the scheduler for every location.
@pytest.mark.parametrize('body', [b'[' * 200000, b'{"a":' * 200000])
def test_deeply_nested_geojson_is_invalid(body):
    with pytest.raises(InvalidResponse):
        p.forecast(body, LOC, VALID, RUN, AT)


@pytest.mark.parametrize('encoding', ['x-unknown', 'euc-jp'])
def test_unsupported_xml_encoding_is_invalid(encoding):
    body = f'<?xml version="1.0" encoding="{encoding}"?><WMS_Capabilities/>'.encode()
    with pytest.raises(InvalidResponse):
        p.capabilities(body, AT)
    with pytest.raises(InvalidResponse):
        p.forecast(body, LOC, VALID, RUN, AT)


def test_deeply_nested_capabilities_walk_iteratively():
    dims = ('<Dimension name="time" units="ISO8601">2026-11-01T00:00:00Z/2026-11-01T05:00:00Z/PT1H</Dimension>'
            '<Dimension name="reference_time" units="ISO8601">2026-10-31T12:00:00Z</Dimension>')
    depth = 5000  # Far beyond the default recursion limit.
    def document(name):
        return (f'<WMS_Capabilities xmlns="http://www.opengis.net/wms" version="1.3.0"><Capability><Layer>{dims}'
                + '<Layer>' * depth + f'<Name>{name}</Name>' + '</Layer>' * depth
                + '</Layer></Capability></WMS_Capabilities>').encode()
    meta = p.capabilities(document(p.LAYER), AT)
    assert meta.reference_time.values == (RUN,) and len(meta.time.values) == 6
    with pytest.raises(InvalidResponse):
        p.capabilities(document('other'), AT)


@pytest.fixture
async def malformed_geomet(socket_enabled, monkeypatch):
    """Loopback server whose responses aiohttp rejects (invalid header line)."""
    paths = []
    async def handle(reader, writer):
        request = await reader.readuntil(b'\r\n\r\n')
        paths.append(request.split(b' ', 2)[1].decode())
        writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nBad Header Without Colon\r\n\r\n{}')
        await writer.drain()
        writer.close()
    server = await asyncio.start_server(handle, '127.0.0.1', 0)
    url = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/geomet'
    monkeypatch.setattr('canadian_smoke.client.ENDPOINT', url)
    yield url, paths
    server.close()
    await server.wait_closed()


@pytest.mark.parametrize('operation', ['GetCapabilities', 'GetFeatureInfo'])
async def test_malformed_http_response_is_bounded_sanitized_network_error(malformed_geomet, caplog, operation):
    url, paths = malformed_geomet
    caplog.set_level(logging.DEBUG, logger='canadian_smoke')
    async with aiohttp.ClientSession() as session:
        client = GeoMetClient(session, sleep=AsyncMock(), clock=lambda: AT)
        with pytest.raises(NetworkError) as error:
            if operation == 'GetCapabilities':
                await client.discover()
            else:
                await client.fetch(LOC, VALID, RUN)
    # The real aiohttp exception, retried within the bounded attempts.
    assert len(paths) == 3 and all(f'REQUEST={operation}' in path for path in paths)
    assert 'BBOX=53.44' in paths[0] or operation == 'GetCapabilities'
    assert str(error.value) == f'{operation} failed after 3 attempts (ClientResponseError)'
    assert error.value.__cause__ is None and error.value.__suppress_context__
    assert f'{operation} transient failure attempt=3 category=ClientResponseError' in caplog.text
    for private in ('53.44', '113.6', 'BBOX', url.split('/geomet')[0]):
        assert private not in caplog.text


@pytest.mark.parametrize('value,seconds', [
    ('²', 900), ('1²', 900), ('١٢٣', 900), (' 3600 ', 3600),  # Only ASCII delta-seconds.
    ('31536000', 31536000),  # A valid long provider delay is honoured in full.
    ('9' * 30, 86400), ('9' * 5000, 86400),  # Unrepresentable: bounded, not permanent.
    ('Sun, 01 Nov 2026 02:10:00 -0000', 900),  # Naive HTTP-date is malformed.
])
def test_retry_after_malformed_unrepresentable_and_long(value, seconds):
    from canadian_smoke.client import retry_deadline
    assert retry_deadline(value, AT, timedelta(minutes=15)) == AT + timedelta(seconds=seconds)


async def test_bad_retry_after_never_shortens_active_cooldown():
    class Throttled:
        def __init__(self, retry_after):
            self.status, self.headers, self.content = 429, {'Retry-After': retry_after}, self
        async def __aenter__(self):
            await asyncio.sleep(0)  # Both requests are in flight before either answers.
            return self
        async def __aexit__(self, *args):
            pass
    session = Session([Throttled('31536000'), Throttled('²')])
    client = GeoMetClient(session, clock=lambda: AT)
    results = await asyncio.gather(client.discover(), client.discover(), return_exceptions=True)
    assert len(session.calls) == 2 and all(isinstance(r, RateLimited) for r in results)
    assert client.cooldown_until == AT + timedelta(days=365)
