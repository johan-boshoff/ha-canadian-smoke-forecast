"""Pure, time-aware presentation of one selected run; never fetch or select runs."""
from datetime import datetime, timedelta

from ._vendor.canadian_smoke.collector import Snapshot, requested_times
from ._vendor.canadian_smoke.models import LAYER, Location, stamp, utc

HORIZON = 6


def project_forecast(
    snapshot: Snapshot | None,
    location: Location,
    at: datetime,
    stale_after: timedelta,
) -> dict:
    """Build a detached JSON view, rejecting old-coordinate or mixed-run values."""
    at = utc(at)
    if snapshot is not None and snapshot.requested_location != location:
        snapshot = None
    wanted = requested_times(at, HORIZON)
    run = snapshot.model_run if snapshot else None
    age = (at - run).total_seconds() if run else None
    stale = bool(snapshot and (snapshot.stale or (age is not None and age > stale_after.total_seconds())))
    entries = {hour.datetime: hour for hour in snapshot.forecast} if snapshot else {}
    rows = []
    retrievals = []
    for valid in wanted:
        hour = entries.get(valid)
        value = hour.value if hour else None
        error = hour.error if hour else 'not_in_snapshot'
        if value is not None and (
            value.model_run != run or value.requested_location != location
            or value.datetime != valid or run is None or run > at
        ):
            value = None
            error = 'identity_mismatch'
        if value is not None:
            retrievals.append(value.retrieved_at)
        rows.append({
            'valid_time': stamp(valid),
            'pm25': value.pm25 if value else None,
            'usable': value is not None and not stale,
            'retrieved_at': stamp(value.retrieved_at) if value else None,
            'sampled_location': {
                'latitude': value.sampled_location.latitude,
                'longitude': value.sampled_location.longitude,
            } if value else None,
            'error': None if value else error or 'unavailable',
        })
    count = len(retrievals)
    usable = [row for row in rows if row['usable']]
    peak = max(usable, key=lambda row: row['pm25'], default=None)
    completeness = 'complete' if count == HORIZON else 'partial' if count else 'unavailable'
    status = 'unavailable' if not count else 'stale' if stale else 'ok' if count == HORIZON else 'partial'
    return {
        'schema_version': 1,
        'requested_location': {'latitude': location.latitude, 'longitude': location.longitude},
        'source': 'Environment and Climate Change Canada',
        'model': 'RAQDPS',
        'layer': LAYER,
        'quantity': 'total_near_surface_pm25_associated_with_fire_plumes',
        'unit': 'µg/m³',
        'response_generated_at': stamp(at),
        'snapshot_evaluated_at': stamp(snapshot.retrieved_at) if snapshot else None,
        'model_run': stamp(run) if run else None,
        'latest_advertised_run': stamp(snapshot.latest_advertised_run) if snapshot and snapshot.latest_advertised_run else None,
        'candidate_run': stamp(snapshot.candidate_run) if snapshot and snapshot.candidate_run else None,
        'status': status,
        'completeness': completeness,
        'stale': stale,
        'stale_after_seconds': stale_after.total_seconds(),
        'model_age_seconds': age,
        'oldest_retrieval_age_seconds': max(0, (at - min(retrievals)).total_seconds()) if retrievals else None,
        'source_kind': snapshot.source_kind if snapshot else 'none',
        'window': {
            'start': stamp(wanted[0]), 'end': stamp(wanted[-1]),
            'requested_hours': HORIZON, 'available_hours': count,
            'usable_hours': len(usable), 'missing_hours': HORIZON - count,
        },
        'summary': {
            'peak_pm25': peak['pm25'] if peak else None,
            'peak_valid_time': peak['valid_time'] if peak else None,
            'peak_scope': 'available_hours', 'complete_window': count == HORIZON,
        },
        'forecast': rows,
        'warnings': list(snapshot.warnings) if snapshot else [],
        'limitations': [
            'forecast_not_observation', 'not_fire_attributable_pm25',
            'not_aqhi_or_official_warning', 'six_hour_window_only',
            'not_household_level_measurement', 'usable_does_not_mean_safe',
            'last_known_metadata_not_current_upstream_verification',
        ],
    }
