# Changelog

Notable changes to the Canadian Smoke Forecast integration, newest first.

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
