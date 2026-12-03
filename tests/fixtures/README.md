# Fixture provenance

`capabilities.xml` is the 19 KB layer-filtered WMS 1.3.0 GetCapabilities response
retrieved from https://geo.weather.gc.ca/geomet on 2026-10-31, with
LAYERS=RAQDPS.Sfc_PM2.5-WildfireSmokePlume. It includes the normal Exception format
declaration that initially exposed a parser bug. Retained intact for regression
coverage; no credentials or user locations are included.

`forecast.json` is written by hand, not recorded from an HTTP response. It is a
minimal GeoJSON `GetFeatureInfo` response in the form the parser expects, for one
grid point near Edmonton. Its model run (2026-10-31T12:00Z) and valid time
(2026-11-01T00:00Z) are among those advertised in `capabilities.xml`.

Data Source: Environment and Climate Change Canada.
Data licence: https://eccc-msc.github.io/open-data/licence/readme_en/
