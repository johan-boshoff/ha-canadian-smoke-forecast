"""Integration constants."""
DOMAIN = 'canadian_smoke_forecast'
MIN_HA_VERSION = '2026.10.4'
# New entries are refused at this count. All locations share one rolling request
# budget (CollectionPolicy.daily_requests); four complete their windows within it.
MAX_LOCATIONS = 4
# Device model for each location's device. ECCC is credited in the attribution only.
DEVICE_MODEL = 'RAQDPS wildfire smoke forecast'
