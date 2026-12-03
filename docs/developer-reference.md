# Developer reference

Canadian Smoke Forecast is a Home Assistant (HA) integration that shows the Canadian
government's wildfire-smoke forecast for configured locations. This guide explains
how it works, for anyone who wants to change or extend it: where the data comes
from, how the code is organized, and how a forecast travels from the upstream
service to an HA sensor. Later sections document each part in detail.

The code has two layers. The HA integration handles configuration, scheduling and
entities. It is built on a separate Python library in the same repository, which
fetches, validates and caches the forecasts and has no HA dependency. The library
can also be used on its own, from a command line or another Python program;
[CLI](#cli) and [Python APIs](#python-apis) cover that.

The guide assumes familiarity with Python and asyncio, and with HA custom
integrations for the HA sections. For installation and user-facing behavior, see
[README](../README.md); for the forecast action's response, see the
[forecast action reference](forecast-action.md); for running tests, see
[CONTRIBUTING](../CONTRIBUTING.md); for preparing releases, see
[RELEASING](../RELEASING.md).

## Background: the data source

**ECCC** (Environment and Climate Change Canada) is the Canadian federal
environment department. Its Meteorological Service of Canada (**MSC**) runs
Canada's weather and air-quality forecast models and publishes their output free of
charge, without an API key, under the
[ECCC Data Services End-use Licence](https://eccc-msc.github.io/open-data/licence/readme_en/).

**RAQDPS** (Regional Air Quality Deterministic Prediction System) is MSC's
air-quality model. This project reads one of its outputs, the layer
`RAQDPS.Sfc_PM2.5-WildfireSmokePlume`: predicted near-surface PM2.5 concentration
associated with forest- and vegetation-fire plumes, as hourly values on a grid.
The model covers most of North America on a rotated latitude-longitude grid of
about 10 km. RAQDPS also forecasts other pollutants, such as ozone, nitrogen dioxide
and PM10, but this project reads only the smoke layer.

**MSC GeoMet** is the web service that publishes those grids, at
`https://geo.weather.gc.ca/geomet`. It speaks the standard OGC Web Map Service
(**WMS**) protocol. The project uses two WMS operations:

- `GetCapabilities` (**discovery**): lists which model runs and forecast hours are
  currently published for the layer.
- `GetFeatureInfo` (**point request**): returns the value at one location for one
  model run and one forecast hour.

Every forecast value costs one point request, so request counts, caching and limits
appear throughout this guide.

### Terms

- **Model run:** one execution of the model, identified by its initialization time
  (WMS `reference_time`), normally 00 and 12 UTC. Runs are published some time after
  initialization, sometimes in parts.
- **Valid time:** the hour a prediction applies to (WMS `time`).
- **Advertised:** listed in the latest discovery response.
- **Window:** the six future UTC clock hours a collection asks for, starting at the
  next full hour.
- **Candidate run:** the latest advertised run that the collector tries to fill.
- **Selected run:** the run a snapshot reports. It can differ from the candidate,
  for example when the candidate is still incomplete (see
  [Selection and run transitions](#selection-and-run-transitions)).
- **Snapshot:** the result of one collection for one location: the selected run,
  the window's values or per-hour errors, status, freshness and request counts.
- **Cache:** one JSON file holding retrieved values, failed attempts, discovery
  metadata, the request ledger and any cooldown.
- **Request ledger:** a record of every request in the last 24 hours, used to
  enforce request budgets across restarts. Each entry, a *reservation*, is written
  before its request is sent.
- **Cooldown:** a period during which no requests are sent, because the service
  answered with HTTP 429 or a `Retry-After` header.

## How the code is organized

The two layers live in separate directories:

- **`src/canadian_smoke/`** is a standalone Python library and command-line tool. It
  does not depend on HA.
  - `client.py`: `GeoMetClient`, the HTTP client for discovery and point requests,
    with retries and `Retry-After` handling.
  - `parsing.py`: validation of WMS XML and GeoJSON responses.
  - `models.py`: data types such as `Location` and `Forecast`, and the layer name.
  - `collector.py`: `ForecastCollector`, which decides what to request, enforces
    budgets, selects a run and builds snapshots; `CollectionPolicy` holds its limits.
  - `storage.py`: the cache format and `JSONStore`, its file implementation.
  - `__main__.py`: the CLI.
- **`custom_components/canadian_smoke_forecast/`** is the HA integration.
  - `__init__.py`: entry setup and unload; sets the User-Agent; keeps each
    location's device named after the entry title.
  - `coordinator.py`: `SmokeCoordinator`, which schedules collections for all
    locations and holds the latest snapshots.
  - `config_flow.py`: adding and reconfiguring locations, and the location limit.
  - `sensor.py`: the entities, one device per location. Entity names are in
    `strings.json` (copied to `translations/en.json`), icons in `icons.json`.
  - `projection.py`: turns a snapshot into the six-hour view used by sensors and the
    action.
  - `services.py`: the `get_forecast` action.
  - `storage.py`: places the cache at `.storage/canadian_smoke_forecast.json`.
  - `diagnostics.py`: the redacted diagnostics download.

The integration does not install the library as a package. The release build
(`tools/build_integration.py`) copies `src/canadian_smoke/` into the integration as
`_vendor/canadian_smoke/`, and the integration imports it from there. The
`custom_components/` folder in the repository is therefore not loadable on its own;
HA tests run against a built ZIP (see [CONTRIBUTING](../CONTRIBUTING.md)). Edit
library code only under `src/`.

The standalone collector is one-shot: it has no scheduler, and callers decide when
to collect. The HA integration supplies the schedule; no dashboard is included.
Offline tests are in `tests/` (library) and `tests_ha/` (integration). Release ZIPs
are built locally; see [RELEASING](../RELEASING.md) for the Marketplace/HACS
`canadian_smoke_forecast.zip` and the manual `canadian_smoke_forecast-manual.zip`.

## How a collection works

`ForecastCollector.collect(location)` runs one collection for one location:

1. It locks and loads the cache.
2. If the cached discovery metadata is older than the policy's `metadata_ttl`
   (30 minutes by default, one hour in HA) and requests are allowed, it sends one
   `GetCapabilities` request filtered to the layer.
3. It computes the window and the candidate run, then lists the window's hours that
   the candidate run advertises, that the cache does not already hold, and whose
   earlier failures (if any) are due for a retry.
4. For each of those hours, within the request budgets and outside any cooldown, it
   records the request in the ledger, saves the cache, then sends a `GetFeatureInfo`
   request for a small box around the location (at most two at a time). The response
   gives the value of the model grid point at the centre of the box and that point's
   coordinates (the *sampled* location). Each result is saved as it arrives.
5. It selects the best run from the cache and returns a snapshot.

`cache_only=True` skips steps 2 and 4. `dry_run=True` plans step 4 against cached
metadata without sending anything. The sections from
[Output contract and freshness](#output-contract-and-freshness) onward describe
each step in detail.

## How the Home Assistant integration runs

Each configured location is an HA config entry. All entries share one
`SmokeCoordinator`, one `ForecastCollector` and one cache file, so they share
discovery, request budgets and cooldowns.

- **Setup** loads each location's snapshot from the cache without contacting
  GeoMet. Saving a new or changed location never sends a request.
- **Scheduling.** A background task wakes at every UTC hour and when the next network
  collection is due. On an hourly wake that is not due, it rebuilds every snapshot
  from the cache, so the window moves forward without requests. When a network
  collection is due, it collects every location in turn. The next one is due at the
  next hour or when discovery is next due, whichever is earlier, plus an
  installation-specific offset of 30–150 seconds that spreads installations apart,
  and never before a cooldown ends. If a collection runs past the hour, one follow-up
  collection fetches the newly needed hour.
- **In memory.** The coordinator keeps the latest snapshot for each entry in
  `coordinator.data`. Sensors and the `get_forecast` action read only this, through
  `projection.py`, which maps the snapshot onto the current six-hour window. Reading
  therefore never sends requests or touches the disk.

## Structured hourly forecast action

`canadian_smoke_forecast.get_forecast` is documented for users, with every response
field, an example response and guidance for automations, in the
[forecast action reference](forecast-action.md). This section covers how it works.

`services.py` registers the action once, at domain setup. A call resolves the
selected config entry (`config_entry_id`, the action editor's Forecast location
picker) and returns `project_forecast()` for that entry's snapshot from
`coordinator.data` (see
[How the Home Assistant integration runs](#how-the-home-assistant-integration-runs)),
plus `config_entry_id` and `location_name`. It sends **no requests and does not read
or write the cache**, and it neither refreshes the forecast nor changes scheduling.
Unknown, wrong-domain and unloaded entries are validation errors raised by HA's
`service.async_get_config_entry()`. A loaded entry without forecast data returns a
normal response with `status: "unavailable"` and six explicit missing slots.

`projection.py` builds the response, schema version 1, from one snapshot. It never
selects or merges another run. The window is the six future UTC clock hours at call
time. It moves forward on the hour, but the snapshot changes only when the scheduler
runs, so an hour that entered the window after the last collection is null (error
`not_in_snapshot`) until the next collection fills it. A snapshot for other
coordinates is ignored, and a value whose run, location or valid time does not
match is dropped with error `identity_mismatch`. The sensors use the same
projection: the next-hour sensor shows the first slot and the peak sensor
`summary.peak_pm25`.

Status precedence is no present values → `unavailable`, otherwise stale → `stale`,
otherwise complete → `ok`, else `partial`; `completeness` ignores staleness.
Values are stale when the selected run is older than the policy's `stale_after`
(24 hours), an integration policy rather than an ECCC publication guarantee. Stale
values stay in the response with `usable: false`, and the next-hour and peak
sensors suppress them. `available_hours` counts present values even when stale;
`usable_hours` excludes them. The peak is the highest usable value, null when none
is usable; an all-zero usable window has a real zero peak. Schema v1 keeps
`unavailable`; only the forecast-status sensor reports it as `no_data`
(`entity_status()` in `sensor.py`), because HA reserves `unavailable` for entities
it cannot read.

Forecast valid time, model initialization, each value's original `retrieved_at`,
`snapshot_evaluated_at` and `response_generated_at` have different meanings, and
reading data never renews retrieval time. `source_kind` and `warnings` describe the
collector's last evaluation, not the action call. `latest_advertised_run` and
`candidate_run` are last-known discovery metadata: a candidate can be incomplete,
and an advertised run can be future-dated. Missing-slot `error` strings are
diagnostic codes; no raw upstream messages are returned.

The user reference tells consumers to ignore unknown fields, reject other schema
versions and tolerate new codes, so changes within schema version 1 should be
additive. Discuss any other change in an issue first (see
[CONTRIBUTING](../CONTRIBUTING.md#proposing-changes)).

## Installing the library

Install the library from a checkout with `python -m pip install .` in a virtual
environment; the examples below assume `.venv`. To run the tests, set up the
environments described in [CONTRIBUTING](../CONTRIBUTING.md#offline-checks). JSON
storage uses POSIX file locking (Linux/macOS); other platforms can supply an
alternative storage adapter.

## CLI

The CLI runs one collection and exits. Without `--cache-only` or `--dry-run`, it
sends live HTTP requests to MSC GeoMet: one discovery request when the cached
metadata is older than 30 minutes, plus one point request per missing hour (more
when a request is retried), at most 24 per run and 200 per rolling 24 hours for each
cache file. The tests never do this; they use recorded fixtures and mocked
responses. Example coordinates are public Edmonton city-centre coordinates; sampled
coordinates in example output illustrate the model grid.

```bash
# Conservative default: one-shot collection of six future hours
.venv/bin/python -m canadian_smoke --latitude 53.54 --longitude -113.50

# Repeat to reuse the persistent cache and cached discovery metadata
.venv/bin/python -m canadian_smoke --latitude 53.54 --longitude -113.50

# No GeoMet calls, including no discovery
.venv/bin/python -m canadian_smoke --latitude 53.54 --longitude -113.50 --cache-only

# No GeoMet calls; plan against cached metadata and show remaining request budget
.venv/bin/python -m canadian_smoke --latitude 53.54 --longitude -113.50 --dry-run

# Explicit larger-horizon opt-in; raises the per-collection budget deliberately
.venv/bin/python -m canadian_smoke --latitude 53.54 --longitude -113.50 \
  --hours 24 --acknowledge-large-horizon --max-requests 30
```

Default cache: `.smoke-cache.json` in the working directory (gitignored).
Use `--cache PATH` to select persistent storage. Use the **same cache for all
locations** to share discovery, rolling request limits and upstream cooldowns.
Concurrent processes using that path are rejected; serialize invocations.
The cache contains configured coordinates and should be kept private.

`--force` refreshes metadata subject to the five-minute discovery floor. It does
not refetch successes, reset failed-hour retry cycles, bypass budgets or override
upstream cooldowns. `--hours` accepts 1–73; live requests above six require explicit
acknowledgement. Even an extended horizon requests only advertised future hours.
Dry-run cannot discover a new run offline; without cached metadata it reports that
discovery is required. Its planned point count is a candidate count; remaining
budget and cooldown can prevent some or all requests.

JSON goes to stdout; run, coverage and request counts go to stderr. Redirect stdout
to save output. `--debug` adds attempt timing (including queue wait/backoff).
`--connect-timeout`, `--total-timeout`, `--concurrency` (1–2), `--max-requests`,
`--daily-requests` and `--stale-after-hours` are configurable. `--refreshes-per-day`
and `--installations` affect the printed cost estimate only, not scheduling.
No background service is started. Exit codes: 0 complete/fresh; 2 partial or stale;
3 unavailable or failure. Invalid CLI syntax also uses argparse's exit code 2.

## Python APIs

Use `ForecastCollector` for anything that runs more than once: it owns the cache,
the request budgets and cooldowns. `collect()` sends live requests as described in
[How a collection works](#how-a-collection-works) unless you pass `cache_only=True`.

```python
import asyncio
import aiohttp
from canadian_smoke import (
    CollectionPolicy, ForecastCollector, GeoMetClient, JSONStore, Location,
)

async def main():
    async with aiohttp.ClientSession() as session:
        client = GeoMetClient(session)
        collector = ForecastCollector(client, JSONStore(".smoke-cache.json"),
                                      policy=CollectionPolicy(horizon=6))
        snapshot = await collector.collect(Location(53.54, -113.50))
        print(snapshot.to_dict())  # No additional I/O
        offline = await collector.collect(Location(53.54, -113.50), cache_only=True)

asyncio.run(main())
```

Share a collector/client/store across locations. The caller owns the HTTP session.
Do not use its client concurrently outside the collector: the collector installs
request-accounting hooks for the duration of a collection. Calls on a collector
serialize; point requests within a call have concurrency at most two.

`GeoMetClient` also offers `discover()`, `fetch(location, valid, run)` and
`six_hours(location)`. They send requests directly, without the cache, request
budgets or cooldowns, so use them only for one-off experiments.
For developer use, an explicit `CollectionPolicy(horizon=...)` is the API opt-in
to longer horizons. Inject the same clock into client and collector for simulations.

## Output contract and freshness

This section describes `Snapshot.to_dict()`, which is also what the CLI prints. It
includes `forecast` entries (`datetime`, `value`, `error`, `message`), location,
layer, model, units and source fields, like the plain `six_hours()` result. Snapshots
add selected/latest/candidate runs, candidate count, requested horizon,
completeness, valid/missing counts, actual coverage, ages, request counts, source
kind and cooldown metadata. An abbreviated example:

```json
{
  "source": "Environment and Climate Change Canada",
  "model": "RAQDPS",
  "layer": "RAQDPS.Sfc_PM2.5-WildfireSmokePlume",
  "model_run": "2026-10-31T12:00:00Z",
  "status": "ok",
  "completeness": "complete",
  "stale": false,
  "horizon": 6,
  "valid_count": 6,
  "missing_count": 0,
  "source_kind": "cache",
  "forecast": [{
    "datetime": "2026-11-01T01:00:00Z",
    "value": {"raw_value": 0, "raw_unit": "kg/m³", "pm25": 0.0, "unit": "µg/m³"},
    "error": null,
    "message": null
  }]
}
```

Actual output includes all requested hourly slots and full per-value metadata.
A missing slot is an explicit error, never an invented concentration. Raw kg/m³
is multiplied by **1,000,000,000** for µg/m³; zero is valid and cached.
Source titles/classification and sampled coordinates are retained. The response's
`layer` must be the smoke layer. If it includes a `title_en`, the title must name
the unit kg/m³, or the value is rejected as unexpected unit metadata; without a
title, the value is taken to be in kg/m³, the unit of that layer.

Status precedence: no future valid values → `unavailable`; otherwise exceeding
the configured model-age threshold → `stale`; otherwise complete → `ok`, else
`partial`. The separate `completeness` field remains available when stale.
Default staleness is 24 hours (two nominal model cycles), a conservative operator
policy, **not an ECCC publication guarantee**. Configure it for your use case.

`model_age_seconds` measures initialization age. `data_age_seconds` measures the
oldest included retrieval; `last_successful_collection` is the most recent
successful value retrieval in the selected window, not necessarily a complete
collection. Top-level `retrieved_at` is the snapshot's evaluation instant: when the
collection started. The same instant chooses the window and judges each value, so a
collection that crosses an hour boundary still reports the hours it requested. The
HA scheduler then runs one immediate follow-up collection, which requests only the
newly required hour. Per-value `retrieved_at` is unchanged on reload. `source_kind`
is `live`, `cache`, `mixed` (live and cached within the same run), or `none`.
Loading disk never renews freshness.

## Selection and run transitions

The requested window starts at the **next UTC clock hour**, even at an exact hour.
All timestamps are aware UTC. The collector selects the latest advertised
nonfuture run and fetches only advertised missing hours in the requested window.
Forecast hours beyond availability or in advertised gaps remain missing; they are
not replaced with later hours to falsely fill the requested period.

Every run has independent cached values. Select the run with the most usable hours
(present and fresh), breaking ties by present hours, then freshness, then recency.
A complete fresh run therefore wins, the newest if there are several, and a fresh
partial run wins over any stale run, even a complete one. A stale run is selected
only when no fresh run has a usable hour; it keeps the stale label and its values
stay `usable: false`. Never combine runs. A partial candidate cannot replace a
complete older fresh run. As time advances, an older run may cease covering the
window and become explicitly partial or unavailable. Cached older runs can remain
useful even after disappearing from the advertised run list.

Discovery metadata is cached for 30 minutes by default and shared across locations.
Initialization at 00/12 UTC does not imply immediate publication. Discovery failures
preserve cached metadata and forecasts and delay another discovery attempt. A
snapshot's `next_discovery_at` tells the caller when ordinary discovery is next due,
including any persisted failure delay; the HA scheduler uses it.

## Storage and limits

Version 1 JSON stores validated values, failures, dimension metadata, request
reservations, discovery delay, sampling configuration (the sampling box radius and
image size) and upstream cooldown.
Cache identity is layer + exact normalized floating-point requested coordinates
(`float.hex`, signed zero normalized) + model run + valid time. There is no spatial
rounding; different locations cannot accidentally share a forecast. Changing the
sampling configuration requires a separate cache (and careful aggregate budgeting).

Load revalidates coordinates, timestamps, concentration conversion, units, identity
and dimensions. Unknown schemas/corrupt files raise `CacheError` and are preserved;
no silent reset of the request ledger occurs. Never move or delete a damaged cache
to reset safeguards; for HA, the [README](../README.md#troubleshooting) describes a
recovery that first lets the ledger and any cooldown expire. Interrupted temp files
are ignored; the prior atomic file stays valid.

Writes use a same-directory temporary file, file fsync, atomic replacement and
directory fsync. JSON encoding and filesystem operations run in worker threads;
small state copies occur on the event loop. File locking covers the whole
collection. Cancellation waits for pending writes and workers before unlocking.
Successful hours and request reservations are checkpointed incrementally. Storage
errors abort the update; a request reserved just before interruption can be counted
even if it never reached the network, intentionally conservatively.

The async `Storage` protocol (`transaction`, `load`, `save`) lets alternative
storage backends replace JSON without changing forecast selection. The JSON
implementation retains at most 2,000 values and 2,000 failures, drops entries more
than a day past valid time, and limits files to 8 MB. Newer runs win size pruning.
The rolling request ledger retains the last 24 hours independently of value pruning.

## Responsible request policy

Defaults: 24 actual HTTP attempts per collection, 200 per rolling 24 hours per
cache, concurrency 2, three HTTP attempts per operation. Retries count toward both
budgets. Cached valid hours, including zeroes, are not requested again for the
same run; a newer run's hours are new identities and are requested. Counts
include metadata, point attempts and retries; `cache_hits` counts requested hours
already stored for the candidate run. Reservations are persisted **before** HTTP.
Dispatch must wait for the save to finish durably: a crash after dispatch but before
saving would otherwise erase an actual attempt from the rolling budget. Failed
writes prevent dispatch. Cancellation waits for checkpoint completion before
releasing the storage lock; a crash after reservation but before dispatch may
conservatively count an unused attempt. Never refund such reservations merely
because a response was not received.

Network/transient HTTP failures use bounded exponential jittered backoff. Missing or
invalid hours allow three collection cycles, initially separated by 15 minutes, then
exponential delay with up to 25% jitter. The failure record survives restart.
Permanent service errors are not retried for that location, run and hour. Exhausted
hours wait for a new run; `force` does not reset this policy. All limits are
explicit in `CollectionPolicy`; clock and jitter are injectable.

HTTP 429, or transient responses with `Retry-After`, defer the entire collector.
Both delta-seconds and HTTP-date are supported; the larger of the header and a
15-minute minimum cooldown wins. A valid delay is honored in full, however long, and
a delay over 24 hours is logged as a warning. Invalid or missing headers on 429,
including non-ASCII digits, naive or past dates, use the minimum. ASCII
delta-seconds too large to represent as a date are invalid input rather than a
permanent stop: they get a conservative 24-hour cooldown with a warning. No result
shortens an active cooldown. No long sleeps or immediate throttled retries occur.
One already-in-flight request can finish; subsequent requests and restarts honor the
persisted cooldown.

Use [MSC's usage policy](https://eccc-msc.github.io/open-data/usage-policy/readme_en/):
request needed data, send a meaningful User-Agent, use layer-filtered discovery,
and do not defeat upstream caching. Applications at or above 86,400 requests/day
should contact ECCC. Per-installation limits cannot limit the combined traffic of
all installations. This matters most for library users who request long horizons:
a full 73-hour window (the CLI maximum) collected twice a day, plus discovery, is
148 requests a day before retries (`estimate_cost(73)`), within the default
200-request budget, yet 600 such users would together reach 88,800.

The HA integration sends
`HomeAssistant-CanadianSmokeForecast/<version> (layer=RAQDPS.Sfc_PM2.5-WildfireSmokePlume)`
on every GeoMet request, where `<version>` comes from the installed `manifest.json`
(set in the integration's `__init__.py`). It distinguishes integration requests
from other GeoMet clients; `tests_ha` asserts it on the wire, so update those tests
with any change to the format. The standalone client defaults to
`canadian-smoke/<library version> (+<repository URL>)`, and callers can pass
`GeoMetClient(session, user_agent=...)`.

Project policy is to discuss changes to the default horizon, discovery cadence,
request budgets or location limit with ECCC before release, because those defaults
set the traffic of every installation.

The HA integration refuses a fifth location (`MAX_LOCATIONS` in `const.py`) because
all locations share the 200-request budget. A location's six-hour window costs
about 39 point requests per day, and hourly discovery adds about 24 per
installation. In a fault-free offline simulation over 48 hours
(`tests_ha/test_traffic.py`), four locations peaked at 192 of the 200 requests with
complete windows throughout; five exhausted the budget and left windows
incomplete. Even four locations can have incomplete windows while requests are
retried or new runs are published late. Disabled entries count toward the limit,
because they can be re-enabled without the config flow. The flow is the only way to
create an entry: there is no YAML import or discovery. Only installations that ran
a pre-release build from before the limit can have more than four entries. They
keep them: setup, reload, reconfiguration and removal still work, and setup logs a
warning that forecasts may be incomplete.

`estimate_cost()` reports cold-window costs, assuming each refresh misses cache.
Actual rolling-window usage depends on changing hours, new runs, retries and
locations. A six-hour window refreshed hourly is not merely six requests per day.
Repeated calls within the same window normally use zero HTTP requests.

## Sources and scope

**Data Source: Environment and Climate Change Canada.** This independent project
is not endorsed by ECCC. Code remains Apache-2.0; forecast data is subject to the
ECCC licence linked in [Background: the data source](#background-the-data-source).

The client uses only WMS `GetFeatureInfo` for values; the WCS and OGC API services
linked below are alternatives it does not use. EPSG:4326 WMS 1.3.0 bounds are
latitude-first; sampling uses ±0.1° and centre pixel (5,5) in an 11×11 image.
`radius` and odd `pixels` are configurable. Boxes crossing a pole/dateline are
rejected; outside model coverage, expect missing data. Metadata supports ISO8601
lists and fixed day/hour/minute/second intervals with bounded expansion; ambiguous
calendar/open intervals fail explicitly.

Official references: [WMS](https://eccc-msc.github.io/open-data/msc-geomet/wms_en/),
[WCS](https://eccc-msc.github.io/open-data/msc-geomet/wcs_en/),
[OGC API](https://eccc-msc.github.io/open-data/msc-geomet/ogc_api_en/) and
[RAQDPS](https://eccc-msc.github.io/open-data/msc-data/nwp_raqdps/readme_raqdps_en/)
(describes the wildfire-smoke plume PM2.5 product used here).
