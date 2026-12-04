# Changelog

Notable changes to the Canadian Smoke Forecast integration, newest first.

## 0.4.0 - 2026-12-04

- Each location is now a device, and its sensors have short names after the
  device name, following Home Assistant's naming conventions: "Wildfire smoke
  PM2.5", "Peak wildfire smoke PM2.5", "Forecast status", "Peak time", "Available
  forecast hours" and "Model run". The sensors have their own icons, and the
  forecast status icon shows its state.
- Renaming a location, through **Reconfigure** or **Rename**, renames its device
  and so its sensors. A name you give the device yourself is kept.

**Upgrading from 0.3.2:** existing sensors keep their entity IDs, history and
settings, so automations, scripts and dashboards that use entity IDs keep working.
Their displayed names change to the new form, unless you renamed a sensor. On Home
Assistant 2026.11 or newer, a name you gave a sensor is shown after the device
name. New locations get entity IDs from the new names, for example `sensor.home_wildfire_smoke_pm2_5` instead of
`sensor.home_wildfire_smoke_forecast_pm2_5`.

## 0.3.2 - 2026-12-03

First public release.

- Forecast of wildfire-smoke PM2.5 near the ground for the next six hours, from
  ECCC's RAQDPS model, for up to four locations.
- Sensors for the next hour's forecast, the six-hour peak and the forecast status,
  plus optional sensors for the peak time, the number of available hours and the
  model run.
- A `canadian_smoke_forecast.get_forecast` action that returns the hourly forecast
  for use in automations.
- Setup and location changes from the Home Assistant UI, and a diagnostics
  download for troubleshooting.
- Installation through the Marketplace (Home Assistant 2026.11 or newer), HACS
  (Home Assistant 2026.10.x) or a manual ZIP.
