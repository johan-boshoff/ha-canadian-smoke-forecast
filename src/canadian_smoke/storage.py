"""Versioned persistence, validated on load; filesystem work runs in a worker.

Storage implementations must serialize writers across the entire collection,
not only individual saves. JSONStore uses a nonblocking POSIX advisory lock.
"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
import fcntl
import json
import math
import os
from pathlib import Path
import tempfile
from typing import AsyncContextManager, Protocol

from .errors import GeoMetError, InvalidResponse
from .models import Capabilities, Dimension, Forecast, LAYER, Location, plain, stamp
from .parsing import forecast, timestamp, times

MAX_BYTES = 8_000_000
MAX_ENTRIES = 2000


class CacheError(GeoMetError):
    code = "cache_error"


def location_key(location: Location) -> str:
    # Exact normalized IEEE-754 values, no spatial rounding or interpolation.
    return ','.join(float(v or 0).hex() for v in (location.latitude, location.longitude))


def key(location: Location, run: datetime, valid: datetime) -> str:
    return '|'.join((LAYER, location_key(location), stamp(run), stamp(valid)))


@dataclass(frozen=True)
class Failure:
    location: Location
    run: datetime
    valid: datetime
    attempts: int
    retry_at: datetime
    code: str
    permanent: bool = False


@dataclass
class CacheState:
    values: dict[str, Forecast] = field(default_factory=dict)
    failures: dict[str, Failure] = field(default_factory=dict)
    metadata: Capabilities | None = None
    discovery_after: datetime | None = None
    cooldown_until: datetime | None = None
    requests: list[datetime] = field(default_factory=list)
    sampling: tuple[float, int] = (0.1, 11)

    def prune(self, at: datetime, max_entries: int = MAX_ENTRIES) -> None:
        # Drop values and failures for hours more than a day past and keep the newest
        # max_entries of each. Future hours stay even if their run is stale. The
        # request ledger keeps exactly the last 24 hours.
        cutoff = at - timedelta(days=1)
        self.values = dict(sorted(
            ((k, v) for k, v in self.values.items() if v.datetime >= cutoff),
            key=lambda item: (item[1].model_run, item[1].datetime), reverse=True
        )[:max_entries])
        self.failures = dict(sorted(
            ((k, v) for k, v in self.failures.items() if v.valid >= cutoff),
            key=lambda item: (item[1].run, item[1].valid), reverse=True
        )[:max_entries])
        self.requests = [t for t in self.requests if t > at - timedelta(days=1)]

    def encode(self) -> dict:
        return {"schema_version": 1, "validation": "validated", **plain(asdict(self))}


def decode(data: dict) -> CacheState:
    """Fail closed on corruption, including incompatible schemas and bad ledgers.

    Do not reset rate limits implicitly after corruption. The operator can move
    the damaged file aside after inspection; the original is never overwritten.
    """
    try:
        if data['schema_version'] != 1 or data['validation'] != 'validated':
            raise ValueError('unsupported schema')
        state = CacheState()
        if len(data['values']) > MAX_ENTRIES or len(data['failures']) > MAX_ENTRIES or len(data['requests']) > 10000:
            raise ValueError('cache limit')
        radius, pixels = data['sampling']
        if isinstance(radius, bool) or not isinstance(radius, (int, float)) or not math.isfinite(radius) or not 0 < radius <= 1 or type(pixels) is not int or pixels < 1 or pixels % 2 != 1:
            raise ValueError('sampling')
        state.sampling = (radius, pixels)
        for identity, v in data['values'].items():
            loc = Location(**v['requested_location'])
            run, valid = timestamp(v['model_run']), timestamp(v['datetime'])
            sampled = Location(**v['sampled_location'])
            # Rebuild the original GeoMet response and parse it again, so cached
            # values pass the same checks as live ones.
            body = {'type': 'FeatureCollection', 'layer': LAYER, 'features': [{
                'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [sampled.longitude, sampled.latitude]},
                'properties': {'time': stamp(valid), 'dim_reference_time': stamp(run),
                               'value': v['raw_value'], 'title_en': v['title'], 'class': v['classification']}}]}
            parsed = forecast(json.dumps(body).encode(), loc, valid, run, timestamp(v['retrieved_at']))
            if identity != key(loc, run, valid) or type(v['pm25']) not in (int, float) or parsed.pm25 != v['pm25'] or v['unit'] != 'µg/m³' or v['raw_unit'] != 'kg/m³' or valid < run:
                raise ValueError('forecast identity or units')
            state.values[identity] = parsed
        for identity, f in data['failures'].items():
            item = Failure(Location(**f['location']), timestamp(f['run']), timestamp(f['valid']),
                           f['attempts'], timestamp(f['retry_at']), f['code'], f['permanent'])
            if identity != key(item.location, item.run, item.valid) or type(item.attempts) is not int or not 1 <= item.attempts <= 100 or type(item.permanent) is not bool or not isinstance(item.code, str) or len(item.code) > 80:
                raise ValueError('failure record')
            state.failures[identity] = item
        meta = data['metadata']
        if meta is not None:
            def dim(name):
                d = meta[name]
                values = times(d['expression'])
                if values != tuple(timestamp(v) for v in d['values']):
                    raise ValueError('dimension mismatch')
                return Dimension(d['expression'], values, timestamp(d['default']) if d['default'] else None)
            if meta['layer'] != LAYER:
                raise ValueError('layer')
            state.metadata = Capabilities(LAYER, dim('time'), dim('reference_time'), timestamp(meta['retrieved_at']))
        state.discovery_after = timestamp(data['discovery_after']) if data['discovery_after'] else None
        state.cooldown_until = timestamp(data['cooldown_until']) if data['cooldown_until'] else None
        state.requests = [timestamp(t) for t in data['requests']]
        return state
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, GeoMetError) as exc:
        raise CacheError('Corrupt or unsupported cache; original file preserved') from exc


class Storage(Protocol):
    def transaction(self) -> AsyncContextManager[None]: ...
    async def load(self) -> CacheState: ...
    async def save(self, state: CacheState) -> None: ...


class JSONStore:
    """One cache path per installation. Concurrent processes fail without waiting."""
    def __init__(self, path: str | Path):
        self.path = Path(path)

    @asynccontextmanager
    async def transaction(self):
        def acquire():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.path) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                raise CacheError('Cache is in use by another collector') from None
            return fd
        # Shield acquisition so cancellation cannot leak a lock acquired by the worker.
        task = asyncio.create_task(asyncio.to_thread(acquire))
        try:
            fd = await asyncio.shield(task)
        except asyncio.CancelledError:
            fd = await task
            await asyncio.to_thread(os.close, fd)
            raise
        try:
            yield
        finally:
            await asyncio.to_thread(os.close, fd)

    async def load(self) -> CacheState:
        def read():
            try:
                with self.path.open('rb') as handle:
                    body = handle.read(MAX_BYTES + 1)
            except FileNotFoundError:
                return CacheState()
            if len(body) > MAX_BYTES:
                raise CacheError('Cache exceeds size limit')
            try:
                return decode(json.loads(body))
            except (ValueError, UnicodeError, RecursionError) as exc:
                raise CacheError('Invalid cache JSON; original file preserved') from exc
        return await asyncio.to_thread(read)

    async def save(self, state: CacheState) -> None:
        # Freeze the state on the event loop; JSON encoding and disk I/O run off it.
        data = state.encode()
        def write():
            payload = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
            if len(payload) > MAX_BYTES:
                raise CacheError('Cache exceeds size limit')
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=self.path.name + '.', suffix='.tmp', dir=self.path.parent)
            try:
                with os.fdopen(fd, 'wb') as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(name, self.path)
                directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                if os.path.exists(name):
                    os.unlink(name)
        task = asyncio.create_task(asyncio.to_thread(write))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task  # Keep the transaction lock until the atomic write finishes.
            raise
