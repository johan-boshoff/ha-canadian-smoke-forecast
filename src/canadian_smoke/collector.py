"""One-shot incremental collection; scheduling belongs to the caller."""
import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
import random
from typing import Callable

from .client import GeoMetClient, now
from .errors import GeoMetError, ServiceError, RateLimited, BudgetExceeded
from .models import Forecast, HourResult, LAYER, Location, plain, utc
from .storage import CacheState, Failure, Storage, key


@dataclass(frozen=True)
class CollectionPolicy:
    """Request and freshness limits for a ForecastCollector.

    horizon: hours to forecast, starting with the next whole hour.
    max_requests: requests allowed in one collection, retries included.
    daily_requests: requests allowed in any rolling 24 hours, kept across restarts.
    metadata_ttl: how long discovered model runs are reused before discovering again.
    discovery_floor: minimum time between discovery attempts, even when forced.
    retry_delay: wait before retrying a failed hour, doubled for each failed cycle;
        also the wait before discovering again after a failed discovery.
    max_failure_cycles: failed cycles after which an hour is no longer retried.
    stale_after: age of a model run after which its values are stale: still
        reported, but no longer usable.
    """
    horizon: int = 6
    max_requests: int = 24
    daily_requests: int = 200
    metadata_ttl: timedelta = timedelta(minutes=30)
    discovery_floor: timedelta = timedelta(minutes=5)
    retry_delay: timedelta = timedelta(minutes=15)
    max_failure_cycles: int = 3
    stale_after: timedelta = timedelta(hours=24)

    def __post_init__(self):
        for value, upper in ((self.horizon, 73), (self.max_requests, 500), (self.daily_requests, 10000), (self.max_failure_cycles, 10)):
            if type(value) is not int or not 1 <= value <= upper:
                raise ValueError('Invalid collector limit')
        if any(value <= timedelta(0) for value in (self.metadata_ttl, self.discovery_floor, self.retry_delay, self.stale_after)):
            raise ValueError('Policy intervals must be positive')
        if self.metadata_ttl < self.discovery_floor:
            raise ValueError('Metadata TTL must be at least the discovery floor')


def requested_times(at: datetime, horizon: int) -> tuple[datetime, ...]:
    """Strictly future UTC clock hours, starting with the next whole hour."""
    start = utc(at).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return tuple(start + timedelta(hours=i) for i in range(horizon))


def estimate_cost(horizon: int = 6, refreshes_per_day: int = 2,
                  locations: int = 1, installations: int = 1) -> dict[str, int]:
    """Cold-window upper estimate before retries; metadata shared across locations."""
    if any(type(v) is not int or v < 1 for v in (horizon, refreshes_per_day, locations, installations)):
        raise ValueError('Estimate inputs must be positive integers')
    daily = refreshes_per_day * (1 + horizon * locations)
    return {'cold_cycle': 1 + horizon * locations, 'daily_before_retries': daily,
            'aggregate_daily_before_retries': daily * installations}


@dataclass
class RequestReport:
    requests: int = 0
    metadata_requests: int = 0
    point_requests: int = 0
    retries: int = 0
    cache_hits: int = 0
    planned_points: int = 0
    daily_used: int = 0
    planned_metadata: bool = False
    available_request_budget: int = 0


@dataclass(frozen=True)
class Snapshot:
    model_run: datetime | None
    latest_advertised_run: datetime | None
    requested_location: Location
    retrieved_at: datetime  # Evaluation instant (collection start); values retain retrieval times.
    forecast: tuple[HourResult, ...]
    status: str
    stale: bool
    completeness: str
    horizon: int
    valid_count: int
    missing_count: int
    coverage_start: datetime | None
    coverage_end: datetime | None
    model_age_seconds: float | None
    data_age_seconds: float | None
    last_successful_collection: datetime | None
    source_kind: str
    requests: RequestReport
    next_discovery_at: datetime | None
    cooldown_until: datetime | None
    candidate_run: datetime | None
    candidate_valid_count: int
    warnings: tuple[str, ...] = ()
    source: str = 'Environment and Climate Change Canada'
    model: str = 'RAQDPS'
    layer: str = LAYER
    unit: str = 'µg/m³'

    def to_dict(self) -> dict:
        return plain(asdict(self))


class ForecastCollector:
    """Collect forecasts for any number of locations, one collection at a time.

    Share one instance, store and client across locations. Do not use the client
    concurrently outside this collector: it replaces the client's request hooks
    while collecting.
    """
    def __init__(self, client: GeoMetClient, store: Storage, *,
                 policy: CollectionPolicy = CollectionPolicy(),
                 clock: Callable[[], datetime] = now,
                 jitter: Callable[[], float] = random.random):
        self.client, self.store, self.policy = client, store, policy
        self.clock, self.jitter = clock, jitter
        self._lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()

    async def collect(self, location: Location, *, cache_only: bool = False,
                      dry_run: bool = False, force: bool = False) -> Snapshot:
        async with self._lock, self.store.transaction():
            state = await self.store.load()
            sampling = (self.client.radius, self.client.pixels)
            if not state.values and not state.requests and state.metadata is None:
                state.sampling = sampling
            if state.sampling != sampling:
                # Different sampling parameters cannot reuse values for the same point.
                from .storage import CacheError
                raise CacheError('Sampling configuration differs; use a separate cache')
            at = utc(self.clock())
            state.prune(at)
            report = RequestReport()
            warnings: list[str] = []
            live_keys: set[str] = set()
            offline = cache_only or dry_run

            async def save():
                async with self._save_lock:
                    await self.store.save(state)

            async def gate(operation: str, retry: bool):
                async with self._save_lock:
                    current = utc(self.clock())
                    state.prune(current)
                    if state.cooldown_until and current < state.cooldown_until:
                        raise RateLimited(state.cooldown_until)
                    if report.requests >= self.policy.max_requests or len(state.requests) >= self.policy.daily_requests:
                        raise BudgetExceeded('Request budget exhausted')
                    state.requests.append(current)
                    report.requests += 1
                    report.retries += int(retry)
                    if operation == 'GetCapabilities':
                        report.metadata_requests += 1
                    else:
                        report.point_requests += 1
                    # Reserve before dispatch. A crash can overcount but cannot lose a request.
                    await self.store.save(state)

            async def throttle(until: datetime):
                state.cooldown_until = max(until, state.cooldown_until or until)
                await save()

            old_gate, old_throttle = self.client.request_gate, self.client.on_throttle
            self.client.request_gate, self.client.on_throttle = gate, throttle
            try:
                due = state.metadata is None or at - state.metadata.retrieved_at >= self.policy.metadata_ttl
                allowed = state.discovery_after is None or at >= state.discovery_after
                report.planned_metadata = allowed and (due or force)
                if not offline and report.planned_metadata:
                    state.discovery_after = at + self.policy.discovery_floor
                    await save()
                    try:
                        state.metadata = await self.client.discover()
                    except GeoMetError as exc:
                        warnings.append('discovery_' + exc.code)
                        state.discovery_after = max(state.discovery_after, at + self.policy.retry_delay)
                    await save()
                meta = state.metadata
                runs = [r for r in meta.reference_time.values if r <= at] if meta else []
                candidate = max(runs, default=None)
                wanted = requested_times(at, self.policy.horizon)
                advertised = set(meta.time.values) if meta else set()
                eligible = []
                if candidate:
                    for valid in wanted:
                        identity = key(location, candidate, valid)
                        if identity in state.values:
                            report.cache_hits += 1
                            continue
                        failure = state.failures.get(identity)
                        if valid not in advertised or valid < candidate:
                            continue
                        if failure and (failure.permanent or failure.attempts >= self.policy.max_failure_cycles or at < failure.retry_at):
                            continue
                        eligible.append(valid)
                report.planned_points = len(eligible)

                async def retrieve(valid: datetime):
                    identity = key(location, candidate, valid)
                    previous = state.failures.get(identity)
                    cycles = previous.attempts + 1 if previous else 1
                    delay = self.policy.retry_delay * (2 ** (cycles - 1)) * (1 + self.jitter() * 0.25)
                    # Reserve a cycle before I/O so interrupted processes cannot retry immediately.
                    state.failures[identity] = Failure(location, candidate, valid, cycles, at + delay, 'interrupted')
                    await save()
                    try:
                        value = await self.client.fetch(location, valid, candidate)
                    except GeoMetError as exc:
                        if isinstance(exc, (BudgetExceeded, RateLimited)):
                            # Not this hour's fault: restore its previous failure record.
                            # The budget and cooldown that stopped it are saved separately.
                            if previous:
                                state.failures[identity] = previous
                            else:
                                state.failures.pop(identity, None)
                        else:
                            state.failures[identity] = Failure(location, candidate, valid, cycles,
                                                               at + delay, exc.code, isinstance(exc, ServiceError))
                        warnings.append(exc.code)
                    else:
                        state.values[identity] = value
                        state.failures.pop(identity, None)
                        live_keys.add(identity)
                    await save()

                # Two workers at most; don't enqueue a whole horizon behind a rate limit.
                if not offline:
                    for index in range(0, len(eligible), 2):
                        if report.requests >= self.policy.max_requests or len(state.requests) >= self.policy.daily_requests or (state.cooldown_until and self.clock() < state.cooldown_until):
                            warnings.append('request_budget_or_cooldown')
                            break
                        tasks = [asyncio.create_task(retrieve(t)) for t in eligible[index:index+2]]
                        try:
                            await asyncio.gather(*tasks)
                        except BaseException:
                            # Finish/cancel workers before restoring hooks or releasing storage.
                            for task in tasks:
                                task.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                            raise
                    state.prune(utc(self.clock()))
                    await save()
                elif dry_run and meta is None:
                    warnings.append('no_cached_metadata_discovery_required')
                report.daily_used = len(state.requests)
                report.available_request_budget = max(0, min(self.policy.max_requests - report.requests, self.policy.daily_requests - len(state.requests)))
                if state.cooldown_until and at < state.cooldown_until:
                    report.available_request_budget = 0
                    warnings.append("rate_limited")
                # Evaluate at the same instant that chose the window. A collection
                # crossing HH:00 must not turn its own first hour into a gap.
                return self._snapshot(state, location, wanted, candidate, report, live_keys, warnings, at)
            finally:
                self.client.request_gate, self.client.on_throttle = old_gate, old_throttle

    def _snapshot(self, state: CacheState, location: Location, wanted: tuple[datetime, ...],
                  candidate: datetime | None, report: RequestReport, live_keys: set[str],
                  warnings: list[str], at: datetime) -> Snapshot:
        runs = {v.model_run for v in state.values.values() if v.requested_location == location and v.model_run <= at}
        if candidate:
            runs.add(candidate)
        def values(run):
            return [state.values.get(key(location, run, valid)) for valid in wanted]
        def fresh(run):
            return at - run <= self.policy.stale_after
        def rank(run):
            present = sum(v is not None and v.datetime > at for v in values(run))
            # Usable means present and fresh; stale presence only breaks ties.
            return (present if fresh(run) else 0, present, fresh(run), run)
        # The run with the most usable hours wins, so a complete fresh run comes first
        # (newest on a tie) and a stale run is chosen only when no fresh run has any
        # usable hours. Runs are never combined.
        selected = max(runs, key=rank, default=None)
        entries = []
        selected_values: list[Forecast] = []
        selected_live = 0
        for valid in wanted:
            identity = key(location, selected, valid) if selected else None
            value = state.values.get(identity) if identity else None
            if value is not None and valid > at:
                entries.append(HourResult(valid, value=value))
                selected_values.append(value)
                selected_live += int(identity in live_keys)
            else:
                failure = state.failures.get(identity) if identity else None
                entries.append(HourResult(valid, error=failure.code if failure else 'unavailable'))
        count = len(selected_values)
        stale = bool(selected is not None and not fresh(selected))
        completeness = 'complete' if count == len(wanted) else 'partial' if count else 'unavailable'
        status = 'unavailable' if not count else 'stale' if stale else 'ok' if completeness == 'complete' else 'partial'
        latest = max(state.metadata.reference_time.values) if state.metadata else None
        data_times = [v.retrieved_at for v in selected_values]
        return Snapshot(selected, latest, location, at, tuple(entries), status, stale,
                        completeness, len(wanted), count, len(wanted)-count,
                        selected_values[0].datetime if count else None,
                        selected_values[-1].datetime if count else None,
                        (at-selected).total_seconds() if selected else None,
                        max(0, (at-min(data_times)).total_seconds()) if count else None,
                        max(data_times) if count else None,
                        'live' if count and selected_live == count else 'mixed' if selected_live else 'cache' if count else 'none',
                        report, max(filter(None, (state.discovery_after,
                            state.metadata.retrieved_at + self.policy.metadata_ttl if state.metadata else None)), default=None),
                        state.cooldown_until, candidate,
                        sum(v is not None for v in values(candidate)) if candidate else 0,
                        tuple(sorted(set(warnings))))
