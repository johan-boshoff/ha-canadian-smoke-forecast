"""One installation-wide collector and cancellable scheduling loop."""
import asyncio
from datetime import datetime, timedelta
import hashlib
import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from ._vendor.canadian_smoke import GeoMetClient, ForecastCollector, CollectionPolicy, Location
from ._vendor.canadian_smoke.errors import GeoMetError
from ._vendor.canadian_smoke.collector import Snapshot
from .storage import ForecastStorage
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Sanitized warning codes that mean a request failed, most specific first.
# Missing upstream values (missing_data, unavailable) and cooldowns
# (rate_limited, shown as cooldown_until) are not collection failures.
FAILURE_CODES = (
    'discovery_network_error', 'discovery_invalid_response', 'discovery_service_error',
    'discovery_unavailable', 'network_error', 'invalid_response', 'service_error',
    'discovery_budget_exhausted', 'budget_exhausted',
)
# Raised by local storage rather than a request; any later successful load clears them.
LOCAL_ERRORS = ('cache_error', 'storage_error')


def collection_error(snapshot: Snapshot) -> str | None:
    """First failure code from one network collection, or None."""
    warnings = set(snapshot.warnings)
    if 'request_budget_or_cooldown' in warnings and not snapshot.cooldown_until:
        warnings.add('budget_exhausted')
    return next((code for code in FAILURE_CODES if code in warnings), None)


def next_hour(at: datetime) -> datetime:
    return at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def network_deadline(at: datetime, snapshots, jitter: timedelta) -> datetime:
    """When to collect next.

    The earliest of the next hour and each location's next discovery (30 minutes
    from now if none is scheduled or it is already past), plus the installation
    offset, but never before an active cooldown ends.
    """
    deadlines = [next_hour(at)]
    cooldowns = []
    for snapshot in snapshots:
        discovery = snapshot.next_discovery_at
        deadlines.append(discovery if discovery and discovery > at else at + timedelta(minutes=30))
        if snapshot.cooldown_until:
            cooldowns.append(snapshot.cooldown_until)
    return max([min(deadlines) + jitter, *cooldowns])


class SmokeCoordinator(DataUpdateCoordinator[dict[str, Snapshot]]):
    def __init__(self, hass: HomeAssistant):
        # Push snapshots to CoordinatorEntity; custom deadline scheduling below.
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=None)
        self.data = {}
        self.locations: dict[str, Location] = {}
        self.storage = ForecastStorage(hass)
        self.collector = ForecastCollector(
            GeoMetClient(async_get_clientsession(hass)), self.storage,
            policy=CollectionPolicy(metadata_ttl=timedelta(hours=1)),
        )
        self.clock = dt_util.utcnow
        self.jitter = timedelta(seconds=60)
        self.task: asyncio.Task | None = None
        self.network_at: datetime | None = None
        self.last_error: str | None = None
        # Per-entry sanitized code from the latest failed collection; no coordinates.
        self.collection_errors: dict[str, str] = {}
        self._cycle_lock = asyncio.Lock()
        self._shutdown_lock = asyncio.Lock()
        self._stopped = False

    def set_installation_seed(self, seed: str):
        # Config-entry IDs survive restart, contain no geographic coordinates.
        self.jitter = timedelta(seconds=30 + int(hashlib.sha256(seed.encode()).hexdigest()[:8], 16) % 121)

    async def add_location(self, entry_id: str, location: Location):
        async with self._cycle_lock:
            snapshot = await self.collector.collect(location, cache_only=True)
            self.locations[entry_id] = location
            self.async_set_updated_data({**self.data, entry_id: snapshot})

    async def cycle(self, *, cache_only: bool):
        async with self._cycle_lock:
            data = dict(self.data)
            self.last_error = None
            for entry_id, location in list(self.locations.items()):
                try:
                    snapshot = await self.collector.collect(location, cache_only=cache_only)
                except (GeoMetError, OSError) as exc:
                    # Report the error and carry on. An unreadable cache is never
                    # replaced with an empty one, which would reset the request count.
                    code = exc.code if isinstance(exc, GeoMetError) else 'storage_error'
                    self.last_error = 'storage_or_collection_failure'
                    self.collection_errors[entry_id] = code
                    _LOGGER.error('Forecast collection failed (%s); persisted ledger was not reset', code)
                    data.pop(entry_id, None)
                else:
                    data[entry_id] = snapshot
                    if not cache_only:
                        error = collection_error(snapshot)
                        if error:
                            self.collection_errors[entry_id] = error
                        else:
                            self.collection_errors.pop(entry_id, None)
                    elif self.collection_errors.get(entry_id) in LOCAL_ERRORS:
                        self.collection_errors.pop(entry_id)
                    if snapshot.warnings:
                        _LOGGER.debug('Forecast collection warnings: %s', snapshot.warnings)
            self.async_set_updated_data(data)

    async def _async_update_data(self):
        # Manual entity refresh recomputes cache; only the scheduler dispatches HTTP.
        await self.cycle(cache_only=True)
        return self.data

    def start(self):
        if self.task is None and not self._stopped:
            current = self.clock()
            if self.data and all(s.completeness == 'complete' for s in self.data.values()):
                self.network_at = network_deadline(current, self.data.values(), self.jitter)
            else:
                self.network_at = max([current + self.jitter, *(
                    s.cooldown_until for s in self.data.values() if s.cooldown_until)])
            self.task = self.hass.async_create_background_task(self._run(), DOMAIN + ' collection')

    async def _run(self):
        try:
            while not self._stopped:
                current = self.clock()
                deadline = min(next_hour(current), self.network_at)
                await asyncio.sleep(max(0, (deadline - current).total_seconds()))
                if self._stopped:
                    break
                current = self.clock()
                live = current >= self.network_at
                await self.cycle(cache_only=not live)
                if live and self.clock() >= next_hour(current):
                    # The collection crossed HH:00, so the window gained an hour it
                    # never requested. One follow-up fetches only that hour, still
                    # subject to the shared budget and cooldown.
                    await self.cycle(cache_only=False)
                if live:
                    self.network_at = network_deadline(self.clock(), self.data.values(), self.jitter)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Unexpected bugs must be visible, never silently restart a tight loop.
            _LOGGER.exception('Forecast scheduler stopped unexpectedly')
            self.last_error = 'scheduler_stopped'
            self.async_set_updated_data({})

    def relocate(self, entry_id: str, location: Location):
        """Withhold old-coordinate data at once; the caller holds the cycle lock."""
        if entry_id in self.locations:
            self.locations[entry_id] = location
        self.collection_errors.pop(entry_id, None)
        self.async_set_updated_data({k: v for k, v in self.data.items() if k != entry_id})

    async def remove_location(self, entry_id: str):
        async with self._cycle_lock:
            self.locations.pop(entry_id, None)
            self.collection_errors.pop(entry_id, None)
            self.async_set_updated_data({k: v for k, v in self.data.items() if k != entry_id})

    async def async_shutdown(self):
        self._stopped = True
        # Concurrent stop/unload callers must not cancel the collection twice:
        # it may be finishing a cancellation-shielded storage checkpoint.
        async with self._shutdown_lock:
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
                self.task = None
            await super().async_shutdown()
