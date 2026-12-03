"""Session-reusing async client. Caller owns and closes the aiohttp session."""
import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import logging
import math
import random
import re
import time
import aiohttp
from . import parsing
from .errors import GeoMetError, InvalidResponse, NetworkError, ServiceError, Unavailable, RateLimited
from ._version import __version__
from .models import Capabilities, Forecast, ForecastBatch, HourResult, LAYER, Location, stamp, utc

_LOG = logging.getLogger(__name__)
ENDPOINT = "https://geo.weather.gc.ca/geomet"
USER_AGENT = f"canadian-smoke/{__version__} (+https://github.com/johan-boshoff/ha-canadian-smoke-forecast)"


def now() -> datetime:
    return datetime.now(timezone.utc)


def query(location: Location, valid: datetime, run: datetime, radius: float = 0.1, pixels: int = 11) -> dict[str, str]:
    """Odd square image, centre pixel, latitude-first EPSG:4326 bounds.

    Reject boxes crossing poles/dateline rather than silently moving the sample.
    Radius is angular degrees, not an assertion of model spatial resolution.
    """
    if not math.isfinite(radius) or not 0 < radius <= 1 or isinstance(pixels, bool) or not isinstance(pixels, int) or pixels < 1 or pixels % 2 != 1:
        raise ValueError("Use radius (0, 1] and a positive odd pixel count")
    lat, lon = location.latitude, location.longitude
    if abs(lat) + radius > 90 or abs(lon) + radius > 180:
        raise ValueError("Sampling box crosses a pole or dateline; use a smaller radius")
    return dict(SERVICE="WMS", VERSION="1.3.0", REQUEST="GetFeatureInfo", LAYERS=LAYER,
                QUERY_LAYERS=LAYER, CRS="EPSG:4326", BBOX=",".join(format(v, ".10g") for v in (lat-radius, lon-radius, lat+radius, lon+radius)),
                WIDTH=str(pixels), HEIGHT=str(pixels), I=str(pixels//2), J=str(pixels//2),
                FORMAT="image/png", INFO_FORMAT="application/json", TIME=stamp(valid), DIM_REFERENCE_TIME=stamp(run))


def select_window(meta: Capabilities, at: datetime) -> tuple[datetime | None, tuple[datetime, ...]]:
    """Newest advertised nonfuture run with an upcoming six-hour candidate window.

    Metadata is not a per-run availability guarantee. Each pair is verified by
    GetFeatureInfo; no older-run fallback silently merges model predictions.
    """
    at = utc(at)
    for run in reversed(meta.reference_time.values):
        if run > at:
            continue
        candidates = [t for t in meta.time.values if t >= at and t >= run]
        for i in range(len(candidates) - 5):
            window = tuple(candidates[i:i+6])
            if all(b-a == timedelta(hours=1) for a, b in zip(window, window[1:])):
                return run, window
    return None, ()


# RFC 9110 delta-seconds are ASCII digits; str.isdigit() also accepts '²' or '١'.
DELTA_SECONDS = re.compile(r"[0-9]+")
LONG_COOLDOWN = timedelta(hours=24)


def retry_deadline(value: str | None, at: datetime, minimum: timedelta) -> datetime:
    """Honor delta-seconds or HTTP-date, never below the minimum cooldown.

    A valid provider delay is honored in full, however long. Malformed, past or
    missing values get the minimum. Delta-seconds too large to represent are
    invalid input, not a permanent stop: they get a conservative 24-hour
    cooldown. Callers keep the later of this and any active cooldown.

    Do not sleep for long Retry-After intervals inside a collection. Defer to the
    caller, retaining the deadline across requests and (via collector) restarts.
    """
    floor = at + minimum
    text = (value or "").strip()
    if DELTA_SECONDS.fullmatch(text):
        try:
            deadline = at + timedelta(seconds=int(text))
        except (ValueError, OverflowError):
            _LOG.warning("Retry-After delay is not representable; using a %d-hour cooldown",
                         LONG_COOLDOWN // timedelta(hours=1))
            return max(floor, at + LONG_COOLDOWN)
    elif text:
        try:
            deadline = utc(parsedate_to_datetime(text))
        except (ValueError, TypeError, OverflowError, IndexError):
            return floor
    else:
        return floor
    if deadline - at > LONG_COOLDOWN:
        _LOG.warning("Upstream requested a cooldown until %s; honoring it", stamp(deadline))
    return max(floor, deadline)


class GeoMetClient:
    def __init__(self, session: aiohttp.ClientSession, *, connect_timeout: float = 5,
                 total_timeout: float = 20, concurrency: int = 2, attempts: int = 3,
                 backoff: float = 0.5, radius: float = 0.1, pixels: int = 11,
                 stale_after: timedelta = timedelta(hours=24),
                 clock: Callable[[], datetime] = now,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 jitter: Callable[[], float] = random.random,
                 throttle_cooldown: timedelta = timedelta(minutes=15),
                 user_agent: str = USER_AGENT):
        if throttle_cooldown <= timedelta(0):
            raise ValueError("Throttle cooldown must be positive")
        if not all(math.isfinite(v) and v > 0 for v in (connect_timeout, total_timeout)):
            raise ValueError("Timeouts must be positive and finite")
        if not isinstance(concurrency, int) or not 1 <= concurrency <= 2 or not isinstance(attempts, int) or not 1 <= attempts <= 5:
            raise ValueError("Concurrency must be 1–2 and attempts 1–5")
        if not math.isfinite(backoff) or not 0 <= backoff <= 10 or stale_after <= timedelta(0):
            raise ValueError("Invalid backoff or staleness threshold")
        query(Location(0, 0), clock(), clock(), radius, pixels)
        self.session = session
        self.user_agent = user_agent
        self.timeout = aiohttp.ClientTimeout(total=total_timeout, connect=connect_timeout)
        self.semaphore = asyncio.Semaphore(concurrency)
        self.attempts, self.backoff = attempts, backoff
        self.radius, self.pixels = radius, pixels
        self.clock, self.sleep, self.jitter = clock, sleep, jitter
        self.stale_after = stale_after
        self.throttle_cooldown = throttle_cooldown
        self.cooldown_until: datetime | None = None
        # Set by ForecastCollector while it collects: request_gate counts and saves
        # each request before it is sent, and can refuse it; on_throttle saves a
        # new cooldown.
        self.request_gate: Callable[[str, bool], Awaitable[None]] | None = None
        self.on_throttle: Callable[[datetime], Awaitable[None]] | None = None

    async def _request(self, params: dict[str, str]) -> bytes:
        operation = params["REQUEST"]
        for attempt in range(self.attempts):
            started = time.monotonic()
            try:
                async with self.semaphore:
                    if self.cooldown_until and self.clock() < self.cooldown_until:
                        raise RateLimited(self.cooldown_until)
                    if self.request_gate:
                        await self.request_gate(operation, attempt > 0)
                    async with self.session.get(ENDPOINT, params=params, timeout=self.timeout,
                                                headers={"User-Agent": self.user_agent}, allow_redirects=False) as response:
                        retry_after = getattr(response, "headers", {}).get("Retry-After")
                        # A 429, or a timeout or server error that says when to retry,
                        # pauses every request until then instead of retrying this one.
                        if response.status == 429 or (response.status in {408, 500, 502, 503, 504} and retry_after):
                            until = retry_deadline(retry_after, utc(self.clock()), self.throttle_cooldown)
                            self.cooldown_until = max(until, self.cooldown_until or until)
                            if self.on_throttle:
                                await self.on_throttle(self.cooldown_until)
                            raise RateLimited(self.cooldown_until)
                        if response.status in {408, 500, 502, 503, 504}:
                            raise NetworkError(f"Transient HTTP {response.status}")
                        if response.status != 200:
                            raise ServiceError(f"HTTP {response.status}")
                        body = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            body.extend(chunk)
                            if len(body) > 8_000_000:
                                raise InvalidResponse("Response exceeds size limit")
                        return bytes(body)
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, aiohttp.ClientResponseError,
                    asyncio.TimeoutError, NetworkError) as exc:
                # ClientResponseError covers malformed status lines and headers from
                # GeoMet or an intermediary. Log only the operation and category:
                # aiohttp's message includes the request URL, whose BBOX locates the user.
                _LOG.warning("%s transient failure attempt=%d category=%s", operation, attempt+1, type(exc).__name__)
                if attempt + 1 == self.attempts:
                    raise NetworkError(f"{operation} failed after {self.attempts} attempts ({type(exc).__name__})") from None
                await self.sleep(min(30, self.backoff * 2**attempt) * (0.5 + self.jitter()/2))
            finally:
                _LOG.debug("%s attempt=%d elapsed=%.3fs", operation, attempt+1, time.monotonic()-started)
        raise AssertionError("Unreachable")

    async def discover(self) -> Capabilities:
        body = await self._request(dict(SERVICE="WMS", VERSION="1.3.0", REQUEST="GetCapabilities", LAYERS=LAYER))
        try:
            result = parsing.capabilities(body, self.clock())
        except GeoMetError:
            _LOG.warning("Capabilities parsing failed")
            raise
        _LOG.debug("Discovered latest advertised run %s", stamp(result.reference_time.values[-1]))
        return result

    async def fetch(self, location: Location, valid: datetime, run: datetime) -> Forecast:
        body = await self._request(query(location, valid, run, self.radius, self.pixels))
        try:
            return parsing.forecast(body, location, valid, run, self.clock())
        except GeoMetError as exc:
            _LOG.warning("Forecast validation failed category=%s", exc.code)
            raise

    async def six_hours(self, location: Location, *, at: datetime | None = None) -> ForecastBatch:
        meta = await self.discover()
        run, window = select_window(meta, at if at is not None else self.clock())
        async def one(valid):
            try:
                return HourResult(valid, value=await self.fetch(location, valid, run))
            except GeoMetError as exc:
                return HourResult(valid, error=exc.code, message=str(exc))
        results = tuple(await asyncio.gather(*(one(t) for t in window)))
        count = sum(item.value is not None for item in results)
        status = "ok" if count == 6 else "partial" if count else "unavailable"
        retrieved = utc(self.clock())
        stale = run is not None and (retrieved-run > self.stale_after or bool(window and window[-1] < retrieved))
        _LOG.info("Six-hour forecast status=%s successful=%d/6 stale=%s", status, count, stale)
        return ForecastBatch(run, location, retrieved, results, status, stale, meta)
