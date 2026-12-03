# Canadian Smoke Forecast

![Canadian Smoke Forecast icon](custom_components/canadian_smoke_forecast/brand/icon.png)

See whether wildfire smoke is forecast to reach your home in the next few hours.
This integration brings the wildfire-smoke forecast from Environment and Climate
Change Canada (ECCC) into Home Assistant, so you can be warned, or let automations
act, before the smoke arrives. It forecasts wildfire smoke only, not other
pollutants or overall air quality.

## Who this is for

People who want to act on smoke **before** it arrives, for example to:

- close windows, turn off outdoor-air ventilation or start an air purifier when
  smoke is forecast within the next few hours;
- get a notification that smoke is expected later today;
- chart or analyse the model's hourly smoke forecast for a specific place.

## Who this is not for

People who mainly want to know how healthy the air is right now, or who want
forecasts of other pollutants. Most people are better served by one of these:

- The built-in [Environment Canada integration](https://www.home-assistant.io/integrations/environment_canada).
  Its Air Quality Health Index (AQHI) sensor gives ECCC's health-based index on a
  1–10+ scale.
- [Environment Canada Weather](https://github.com/olivierplante/ec-weather), a
  Marketplace app with its own weather card that shows the AQHI alongside
  forecasts and weather alerts.
- Another weather or air-quality integration, or an air-quality sensor in your home.

This integration only predicts wildfire smoke a few hours ahead. It does not
forecast other pollutants such as ozone or nitrogen dioxide, measure air quality,
give a health index or issue official warnings.

## Features and requirements

- Six hourly forecasts per location of fine particles (PM2.5) in wildfire smoke,
  from ECCC's RAQDPS air-quality model, for up to four locations.
- Coverage of most of North America, not only Canada (see
  [Understanding forecast data](#understanding-forecast-data)).
- Sensors for the next hour's smoke level, the six-hour peak and the forecast status
  (see [Available entities](#available-entities)).
- Setup and changes through the Home Assistant UI.
- An action that returns the hourly forecast for use in automations.
- Requires Home Assistant **2026.10.4 or newer** and internet access.

<!-- ha-marketplace:exclude-start -->
## Installation

The installation route depends on your Home Assistant version:

| Home Assistant | Route |
|---|---|
| 2026.11 or newer | Built-in Marketplace |
| 2026.10.4 to 2026.10.x | HACS |
| Any supported version | Manual installation of `canadian_smoke_forecast-manual.zip` |

Releases older than 2026.10.4 are not supported. Home Assistant 2026.11 replaced
HACS with the built-in Marketplace and blocks the HACS custom integration, so the
HACS route works only on 2026.10.x.

### Marketplace (Home Assistant 2026.11 or newer)

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=johan-boshoff&repository=ha-canadian-smoke-forecast&category=integration)

The button opens this repository in your Home Assistant's Marketplace. If the
Marketplace offers to add the repository first, confirm it. Without the button, go
to **Settings → Marketplace**, select **Add from link** and enter
`https://github.com/johan-boshoff/ha-canadian-smoke-forecast`. If asked for a
type, choose **Integration**. Adding a repository this way needs the Marketplace's
GitHub connection. Install a released version from the repository page. Updates
appear under **Settings → Updates** and need a restart.

### HACS (Home Assistant 2026.10.x)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=johan-boshoff&repository=ha-canadian-smoke-forecast&category=integration)

The button opens this repository in HACS. If HACS does not show it, open the
three-dots menu in HACS, select **Custom repositories** and enter the same URL with
type **Integration**. Then download a released version and restart Home Assistant.

### Manual installation

Download `canadian_smoke_forecast-manual.zip` from the latest release; the other
ZIP is for the Marketplace and HACS and does not work for manual installation.
Extract it into your Home Assistant configuration directory (the folder
containing `configuration.yaml`) and restart Home Assistant. Do not copy the
`custom_components` folder from the repository source instead: it is incomplete
without the build step.
<!-- ha-marketplace:exclude-end -->

## Configuration

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=canadian_smoke_forecast)

Or open **Settings → Devices & services → Add integration → Canadian Smoke Forecast**.
Enter a name, latitude and longitude; the coordinates default to your Home
Assistant home location. To add another location, add the integration again.

The first forecast normally appears within a few minutes. A location added while
others are already set up can take up to about an hour, because it joins their
hourly updates. Either can take longer if ECCC's service is unavailable or has
asked the integration to pause.

**Up to four locations.** All locations share a limit of 200 requests to ECCC per
24 hours (see [Request traffic](#request-traffic)). Four locations fit within it; a
fifth would leave gaps in the forecasts, so it is refused. Disabled locations count
toward the four.

To change a location's name or coordinates, choose **Reconfigure** from its menu.
It keeps its entities and their history, and the location's device and sensor
names follow the new name. If you change the coordinates, the old forecast is
cleared at once and the new one appears with the next update, normally within an
hour. If you want separate history for a new place, add a new location instead.

## Available entities

Each location is a device, named after the location, with these sensors. Their
names start with the device name, for example "Home Wildfire smoke PM2.5":

- **Wildfire smoke PM2.5:** the forecast smoke level for the next hour, in µg/m³.
  It is unavailable when that hour's forecast is missing or stale.
- **Peak wildfire smoke PM2.5:** the highest forecast smoke level in the next six
  hours. If some hours are missing, it is the highest of the hours that are
  available, so the real peak could be higher.
- **Forecast status:** how complete and current the forecast is, not how healthy
  the air is:
  - `ok`: all six hours are forecast.
  - `partial`: some hours are missing.
  - `stale`: the forecast is more than 24 hours old.
  - `no_data`: there is no forecast for the next six hours to show. Its
    `collection_error` attribute says why when requests failed or updates
    stopped.

  Its attributes help with [troubleshooting](#troubleshooting) and stay visible
  when the PM2.5 sensors are unavailable.

  To detect a missing forecast in an automation trigger, condition or template,
  test for `no_data`, not `unavailable`. The status sensor is `unavailable` only
  when Home Assistant cannot read it, for example because the location is not
  loaded.

Three more sensors are turned off by default. To use one, find it under
**Settings → Devices & services → Entities** (you may need to show disabled
entities) and enable it in its settings:

- **Peak time:** when the peak forecast smoke level is expected.
- **Available forecast hours:** how many of the next six hours have a forecast
  (0–6), including stale ones.
- **Model run:** when ECCC's model started the run that produced the forecast.

The sensors show only the current forecast. Their history shows how the forecast
changed over time, not a chart of the hours ahead; for the hour-by-hour forecast,
use the action below.

## Hourly forecast action

The `canadian_smoke_forecast.get_forecast` action returns the forecast for each of
the next six hours, for use in automations and scripts. Try it in **Developer
tools → Actions**, choosing a location under **Forecast location**. An automation
can save the result in a variable:

```yaml
actions:
  - action: canadian_smoke_forecast.get_forecast
    data:
      config_entry_id: REPLACE_WITH_YOUR_CONFIG_ENTRY_ID
    response_variable: smoke
```

The action reads the forecast the integration already has; it does not contact
ECCC or refresh the forecast. Times in the result are in UTC. An hour without a
forecast has no value rather than zero, so check that an hour has a value and is
marked usable before comparing it with a number. The
[detailed response reference](docs/forecast-action.md) describes every field and
has a complete example automation and response.

## Understanding forecast data

Each value is a forecast of fine particles (PM2.5) near the ground in wildfire
smoke, in micrograms per cubic metre (µg/m³). Pollution from other sources, such
as traffic, industry or wood stoves, is not included outside smoke, so zero does
not mean the air is clean. A missing value means there is no forecast for that
hour; it is not the same as zero.

A forecast more than 24 hours old is marked stale: the status shows `stale` and the
PM2.5 sensors become unavailable.

Each value covers an area about 10 km across around your location, not your exact
address. The forecast covers most of North America. ECCC does not publish a
precise boundary; its
[wildfire smoke forecast maps](https://weather.gc.ca/firework/index_e.html) show
the area. The integration accepts any coordinates, but outside that area there is
no forecast and the status shows `no_data`.

## Request traffic

Forecast values are saved on disk, so an hour already retrieved from a model run
for a location, including a zero, is not requested again from that run, even after
a restart. Each update requests only the hours still missing for a location. When
ECCC publishes a newer model run, normally twice a day, its forecasts for the
coming hours are new and are requested too. Calling the forecast action
or saving settings sends no requests. Once an hour, the integration also checks
which forecasts ECCC has published; one check serves all locations.

Each installation can make at most 200 requests in any 24 hours, shared by all
locations and kept across restarts. Failed requests are retried a limited number of
times, and all requests pause while ECCC's service asks for a pause. The
[developer reference](docs/developer-reference.md#responsible-request-policy)
explains the exact limits.

## Troubleshooting

Start with the forecast status sensor. Its state and attributes stay visible when
the PM2.5 sensors are unavailable:

| What you see on forecast status | Meaning |
|---|---|
| `no_data` or `partial`, with `cooldown_until` set | ECCC's service asked the integration to pause. Requests resume after that time; restarting Home Assistant does not end the pause sooner. |
| `no_data` with `collection_error: scheduler_stopped` | Updates stopped after an unexpected error. No forecast is shown for any location: the PM2.5 sensors are unavailable and the forecast action returns `status: "unavailable"`. Restart Home Assistant to start updates again, and please [report the problem](CONTRIBUTING.md#reporting-problems) with the error from the logs. |
| `collection_error` set to another code | The latest update failed, in part or completely. `network_error`: ECCC's service could not be reached or did not answer properly. `invalid_response`: it answered with data the integration could not use. `service_error`: it reported an error. `budget_exhausted`: the request limit was reached. `storage_error` or `cache_error`: the integration's saved data could not be read or written. Codes starting with `discovery_` mean the error happened during the hourly check for newly published forecasts: `discovery_network_error`, `discovery_invalid_response`, `discovery_service_error` and `discovery_budget_exhausted` mean the same as above, and `discovery_unavailable` means ECCC's service reported that the forecast was not available. |
| `no_data` or `partial`, neither set | Some or all hours have no forecast yet: the first update has not run, the location is outside the forecast area, ECCC has not published those hours yet, or they are waiting to be retried. |
| `stale` | The forecast is more than 24 hours old. |
| `unavailable` | Home Assistant cannot read the entity, for example because the location failed to set up or is not loaded. Check it under **Settings → Devices & services**. The forecast action returns an error for a location that is not loaded. |

- **No forecast yet:** after setup, allow a few minutes, or up to about an hour
  for an added location.
- **Next-hour sensor unavailable:** the next hour has no usable forecast. The
  sensor never shows a later hour instead. Check the forecast status and that the
  coordinates are inside the forecast area.
- **Stale or partial for a long time:** ECCC sometimes publishes forecasts late or
  in parts. The integration checks for new forecasts every hour and keeps using
  the hours it already has.
- **Network problems:** check Home Assistant's internet connection and its logs.
  Forecasts already retrieved stay in use until they become stale, and failed
  requests are retried automatically.
- **Request limit reached after a restart:** the limit counts the last 24 hours
  across all locations, including before the restart. Requests resume as older
  ones drop out of that count.
- **Setup keeps failing with "Forecast cache could not be safely loaded":** the
  integration's saved data cannot be read. If you recently installed an older
  version, reinstall the newer one first. Otherwise, the saved data, which also
  records recent requests, needs to be set aside. To stay within the request limit
  while doing so, disable every Canadian Smoke Forecast location and wait at least
  24 hours, or longer if the logs mention a pause from ECCC that ends later. Then
  stop Home Assistant, rename `.storage/canadian_smoke_forecast.json` (for example
  to `….json.corrupt`) and keep it for your report. Start Home Assistant and enable
  the locations again. Please don't delete or edit the file to get around the
  request limit.

To report a problem, see [Reporting problems](CONTRIBUTING.md#reporting-problems).

## Privacy, attribution and licensing

Your configured coordinates are sent to ECCC with each forecast request and saved
in Home Assistant's `.storage` folder. The forecast action's result includes the
coordinates, and automation traces can keep it. Diagnostics leave the coordinates
out; check logs and traces before sharing them publicly.

**Data Source: Environment and Climate Change Canada.** This is an independent
project, not endorsed by ECCC. Project code and original branding use
[Apache-2.0](LICENSE). Forecast data is governed separately by the
[ECCC Data Services End-use Licence](https://eccc-msc.github.io/open-data/licence/readme_en/)
and [MSC usage policy](https://eccc-msc.github.io/open-data/usage-policy/readme_en/).

## Limitations and uninstallation

The forecast covers only the next six hours, so it cannot tell you about the whole
night or tomorrow.

To uninstall, remove every Canadian Smoke Forecast location under **Settings →
Devices & services**. Then uninstall the integration where you installed it from
(the Marketplace or HACS), or for a manual installation delete the
`custom_components/canadian_smoke_forecast` folder, and restart Home Assistant.

The file `.storage/canadian_smoke_forecast.json` and the `.lock` file next to it
stay behind. They hold the saved forecasts and the record of recent requests, so
the request limit still applies if you reinstall. Delete them, with Home Assistant
stopped, only if you are removing the integration for good.

## Development and contributing

See [CONTRIBUTING](CONTRIBUTING.md) for reporting problems, proposing changes and
running the tests, and [CHANGELOG](CHANGELOG.md) for changes. The forecast code is
also available as a Python library and command-line tool that do not need Home
Assistant; the [developer reference](docs/developer-reference.md) covers both.
