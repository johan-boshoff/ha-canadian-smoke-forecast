# Forecast action reference

The `canadian_smoke_forecast.get_forecast` action returns the wildfire-smoke
forecast for one location, hour by hour, for the next six hours. This page explains
how to call it, what the response contains and how to use the values safely in
automations and scripts. For what the forecast measures, see
[Understanding forecast data](../README.md#understanding-forecast-data) in the
README.

## Calling the action

In **Developer tools → Actions**, select **Canadian Smoke Forecast: Get forecast**
and choose a location under **Forecast location**. In an automation or script,
save the response in a variable with `response_variable`:

```yaml
actions:
  - action: canadian_smoke_forecast.get_forecast
    data:
      config_entry_id: REPLACE_WITH_YOUR_CONFIG_ENTRY_ID
    response_variable: smoke
```

The easiest way to get the `config_entry_id` is to pick the location in the visual
editor and then switch to YAML. The location must be set up and loaded; otherwise
the action fails with an error.

The action reads the forecast the integration already has. It does not contact
ECCC, refresh the forecast or count toward the request limit, so you can call it as
often as you like. The integration updates the forecast about once an hour. The six
hours move forward on the hour, so the last hour can be empty for a few minutes
until the next update fills it.

## Example: notify when smoke is expected

This automation checks the forecast every hour and sends a notification when the
peak forecast in the next six hours reaches a level you choose. The integration
does not provide health thresholds; 25 µg/m³ below is only an example.

```yaml
alias: Wildfire smoke expected
triggers:
  - trigger: time_pattern
    minutes: "10"
actions:
  - action: canadian_smoke_forecast.get_forecast
    data:
      config_entry_id: REPLACE_WITH_YOUR_CONFIG_ENTRY_ID
    response_variable: smoke
  - condition: template
    value_template: >-
      {{ smoke.schema_version == 1
         and smoke.summary.peak_pm25 is not none
         and smoke.summary.peak_pm25 >= 25 }}
  - action: persistent_notification.create
    data:
      title: Wildfire smoke expected
      message: >-
        {{ smoke.location_name }}: up to {{ smoke.summary.peak_pm25 }} µg/m³
        forecast around
        {{ as_local(as_datetime(smoke.summary.peak_valid_time)).strftime('%H:%M') }}
        ({{ smoke.window.usable_hours }} of {{ smoke.window.requested_hours }}
        hours forecast).
```

To list the individual hours, loop over the usable ones:

```jinja
{% for hour in smoke.forecast if hour.usable and hour.pm25 is not none %}
{{ as_local(as_datetime(hour.valid_time)).strftime('%H:%M') }}: {{ hour.pm25 }} µg/m³
{% endfor %}
```

## Using the values safely

- **Missing is not zero.** An hour without a forecast has `pm25: null`. Check that
  `usable` is true and `pm25` is not null before comparing a value with a number,
  and don't replace missing values with zero, for example with `float(0)`.
- **Zero is a real forecast**, but it does not mean the air is clean: the forecast
  covers wildfire smoke only.
- **Usable means current, not safe.** `usable` is false for missing hours and for
  every hour of a forecast more than 24 hours old. Stale hours keep their `pm25`
  value so you can see it, but the sensors don't show them.
- **Gaps hide peaks.** When hours are missing, the peak in `summary` is the highest
  of the hours that are available, and the real peak could be higher. Don't
  conclude that no hour reaches a level unless `summary.complete_window` is true.
- **Times are in UTC.** Convert them for display, for example with
  `as_local(as_datetime(...))`.
- **Six hours only.** The response cannot tell you about the whole night or
  tomorrow.
- **Plan for changes.** Check that `schema_version` is 1, ignore fields you don't
  recognize, and expect new codes in `error`, `warnings` and `limitations`.

## Response fields

The response describes one location and one model run. ECCC's model runs normally
start at 00:00 and 12:00 UTC, and each run forecasts the next few days hour by
hour. The integration never mixes values from different runs.

| Field | Meaning |
|---|---|
| `schema_version` | Version of this response format, currently `1`. |
| `config_entry_id`, `location_name` | The location you asked for. |
| `requested_location` | The latitude and longitude you configured. |
| `source`, `model`, `layer`, `quantity`, `unit` | Fixed descriptions of the data: ECCC, the RAQDPS model, the wildfire-smoke layer it comes from, and µg/m³. |
| `status` | `ok` (all six hours forecast), `partial` (some missing), `stale` (forecast more than 24 hours old) or `unavailable` (no forecast at all). The forecast status sensor shows `unavailable` as `no_data`. |
| `completeness` | `complete`, `partial` or `unavailable`: how many hours have a value, whether stale or not. |
| `stale`, `stale_after_seconds`, `model_age_seconds` | Whether the forecast is older than the 24-hour limit (86,400 seconds), and how many seconds ago its model run started. |
| `model_run` | When the model run behind these values started. |
| `latest_advertised_run`, `candidate_run` | The newest run ECCC listed at the integration's last check, and the run it is currently filling. Both can be newer than `model_run` while a new run is still being published. |
| `response_generated_at` | When you called the action. |
| `snapshot_evaluated_at` | When the integration last updated this location's forecast. |
| `oldest_retrieval_age_seconds` | Seconds since the oldest value in the response was downloaded. |
| `source_kind` | Whether the last update downloaded the values (`live`), reused saved ones (`cache`), did both (`mixed`) or had none (`none`). It describes the last update, not this action call. |
| `window` | The six hours covered: `start` and `end` (the last hour, inclusive), `requested_hours` (always 6), `available_hours` (hours with a value, including stale ones), `usable_hours` (hours with a value that is not stale) and `missing_hours`. |
| `summary` | `peak_pm25` and `peak_valid_time`, the highest usable value and its hour (null when no hour is usable); `peak_scope`, always `available_hours`; and `complete_window`, true when all six hours have a value. |
| `forecast` | Six entries, one per hour, described below. |
| `warnings` | Short codes about the last update, for example a failed request. |
| `limitations` | Reminders of what the data is not, such as `forecast_not_observation` and `usable_does_not_mean_safe`. |

Each entry in `forecast` has:

| Field | Meaning |
|---|---|
| `valid_time` | The hour the forecast applies to, in UTC. |
| `pm25` | The forecast PM2.5 in µg/m³, or null when missing. |
| `usable` | True when there is a value and the forecast is not stale. |
| `retrieved_at` | When the value was downloaded. It does not change when Home Assistant restarts or the action is called. |
| `sampled_location` | The point of ECCC's 10 km grid the value comes from, usually a few kilometres from your coordinates. |
| `error` | Null when there is a value; otherwise a short code saying why not, such as `unavailable`. |

## Example response

This is an illustration, not a real forecast. The hour at 03:00 UTC is missing, so
the status is `partial`.

```json
{
  "schema_version": 1,
  "config_entry_id": "01JEXAMPLELOCATION000000001",
  "location_name": "Edmonton",
  "requested_location": {"latitude": 53.54, "longitude": -113.5},
  "source": "Environment and Climate Change Canada",
  "model": "RAQDPS",
  "layer": "RAQDPS.Sfc_PM2.5-WildfireSmokePlume",
  "quantity": "total_near_surface_pm25_associated_with_fire_plumes",
  "unit": "µg/m³",
  "response_generated_at": "2026-11-04T01:40:00Z",
  "snapshot_evaluated_at": "2026-11-04T01:33:33Z",
  "model_run": "2026-11-03T12:00:00Z",
  "latest_advertised_run": "2026-11-04T00:00:00Z",
  "candidate_run": "2026-11-04T00:00:00Z",
  "status": "partial",
  "completeness": "partial",
  "stale": false,
  "stale_after_seconds": 86400.0,
  "model_age_seconds": 49200.0,
  "oldest_retrieval_age_seconds": 3360.0,
  "source_kind": "mixed",
  "window": {
    "start": "2026-11-04T02:00:00Z",
    "end": "2026-11-04T07:00:00Z",
    "requested_hours": 6,
    "available_hours": 5,
    "usable_hours": 5,
    "missing_hours": 1
  },
  "summary": {
    "peak_pm25": 16.49,
    "peak_valid_time": "2026-11-04T04:00:00Z",
    "peak_scope": "available_hours",
    "complete_window": false
  },
  "forecast": [
    {"valid_time": "2026-11-04T02:00:00Z", "pm25": 0.0, "usable": true,
     "retrieved_at": "2026-11-04T00:44:00Z",
     "sampled_location": {"latitude": 53.5112, "longitude": -113.4694}, "error": null},
    {"valid_time": "2026-11-04T03:00:00Z", "pm25": null, "usable": false,
     "retrieved_at": null, "sampled_location": null, "error": "unavailable"},
    {"valid_time": "2026-11-04T04:00:00Z", "pm25": 16.49, "usable": true,
     "retrieved_at": "2026-11-04T00:44:00Z",
     "sampled_location": {"latitude": 53.5112, "longitude": -113.4694}, "error": null},
    {"valid_time": "2026-11-04T05:00:00Z", "pm25": 16.29, "usable": true,
     "retrieved_at": "2026-11-04T00:44:00Z",
     "sampled_location": {"latitude": 53.5112, "longitude": -113.4694}, "error": null},
    {"valid_time": "2026-11-04T06:00:00Z", "pm25": 8.2, "usable": true,
     "retrieved_at": "2026-11-04T01:33:32Z",
     "sampled_location": {"latitude": 53.5112, "longitude": -113.4694}, "error": null},
    {"valid_time": "2026-11-04T07:00:00Z", "pm25": 0.0, "usable": true,
     "retrieved_at": "2026-11-04T01:33:33Z",
     "sampled_location": {"latitude": 53.5112, "longitude": -113.4694}, "error": null}
  ],
  "warnings": [],
  "limitations": [
    "forecast_not_observation", "not_fire_attributable_pm25",
    "not_aqhi_or_official_warning", "six_hour_window_only",
    "not_household_level_measurement", "usable_does_not_mean_safe",
    "last_known_metadata_not_current_upstream_verification"
  ]
}
```

## Privacy

The response includes your configured coordinates and the sampled grid point.
Automation traces keep responses, so check traces before sharing them. The
integration's diagnostics download leaves coordinates out.
