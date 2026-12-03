"""Projection contract tests use only detached immutable forecast fixtures."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

AT = datetime(2026, 11, 1, 0, 10, tzinfo=timezone.utc)


@pytest.fixture
def sample():
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke.collector import Snapshot, RequestReport, requested_times
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke.models import Forecast, HourResult, Location
    location = Location(53.54, -113.5)
    run = AT.replace(hour=0, minute=0)
    hours = tuple(HourResult(t, Forecast(t, run, location, Location(53.51, -113.47),
                  v / 1e9, v, None, None, AT - timedelta(minutes=5)))
                  for t, v in zip(requested_times(AT, 6), [0, 5, 20, 20, 3, 0]))
    return Snapshot(run, run + timedelta(hours=12), location, AT, hours,
                    'ok', False, 'complete', 6, 6, 0, hours[0].datetime,
                    hours[-1].datetime, 600, 300, AT - timedelta(minutes=5),
                    'cache', RequestReport(), None, None, run, 6)


def project(sample, at=AT, stale_after=timedelta(hours=24)):
    from custom_components.canadian_smoke_forecast.projection import project_forecast
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke.models import Location
    return project_forecast(sample, Location(53.54, -113.5), at, stale_after)


def test_complete_peak_tie_and_provenance(sample):
    before = deepcopy(sample)
    view = project(sample)
    assert view['status'] == 'ok'
    assert view['summary'] == {'peak_pm25': 20, 'peak_valid_time': '2026-11-01T03:00:00Z',
                               'peak_scope': 'available_hours', 'complete_window': True}
    assert view['model_run'] != view['latest_advertised_run']
    assert view['candidate_run'] == view['model_run']
    assert view['oldest_retrieval_age_seconds'] == 300
    assert view['forecast'][0]['retrieved_at'] == '2026-11-01T00:05:00Z'
    assert json.loads(json.dumps(view)) == view
    view['warnings'].append('consumer mutation')
    view['forecast'][0]['pm25'] = 999
    assert sample == before


@pytest.mark.parametrize('missing', [(0,), (0, 1, 2, 3, 4, 5)])
def test_missing(sample, missing):
    sample = replace(sample, forecast=tuple(replace(h, value=None, error='missing_data')
                     if i in missing else h for i, h in enumerate(sample.forecast)))
    view = project(sample)
    assert view['forecast'][0]['pm25'] is None
    assert not view['forecast'][0]['usable']
    assert view['window']['missing_hours'] == len(missing)
    assert view['summary']['complete_window'] is False
    assert view['status'] == ('partial' if len(missing) == 1 else 'unavailable')
    assert (view['summary']['peak_pm25'] is None) == (len(missing) == 6)


def test_zero_peak(sample):
    sample = replace(sample, forecast=tuple(replace(h, value=replace(h.value, pm25=0, raw_value=0)) for h in sample.forecast))
    view = project(sample)
    assert view['summary']['peak_pm25'] == 0
    assert view['summary']['peak_valid_time'] == view['window']['start']
    assert all(h['usable'] for h in view['forecast'])


@pytest.mark.parametrize('offset, count', [(timedelta(minutes=49, seconds=59), 6),
    (timedelta(minutes=50), 5), (timedelta(hours=6), 0), (timedelta(days=1), 0)])
def test_window_advance(sample, offset, count):
    view = project(sample, AT + offset)
    assert len(view['forecast']) == 6
    assert view['window']['available_hours'] == count
    assert len({h['valid_time'] for h in view['forecast']}) == 6
    assert view['snapshot_evaluated_at'] == '2026-11-01T00:10:00Z'
    if count < 6:
        assert view['forecast'][-1]['error'] == 'not_in_snapshot'


def test_stale_cutoff_and_precedence(sample):
    assert project(sample, stale_after=timedelta(minutes=10))['status'] == 'ok'
    view = project(sample, stale_after=timedelta(minutes=9))
    assert view['status'] == 'stale' and view['completeness'] == 'complete'
    assert view['forecast'][2]['pm25'] == 20
    assert view['window']['usable_hours'] == 0
    assert view['summary']['peak_pm25'] is None
    assert not any(h['usable'] for h in view['forecast'])
    assert project(sample, AT + timedelta(days=2))['status'] == 'unavailable'


def test_no_snapshot():
    view = project(None)
    assert view['status'] == 'unavailable' and view['model_run'] is None
    assert len(view['forecast']) == 6 and view['window']['missing_hours'] == 6
    assert view['snapshot_evaluated_at'] is None


def test_identity_guards(sample):
    from custom_components.canadian_smoke_forecast._vendor.canadian_smoke.models import Location
    assert project(replace(sample, requested_location=Location(51, -114)))['model_run'] is None
    wrong = replace(sample.forecast[0], value=replace(sample.forecast[0].value, model_run=AT))
    view = project(replace(sample, forecast=(wrong, *sample.forecast[1:])))
    assert view['forecast'][0]['error'] == 'identity_mismatch'
    assert view['window']['available_hours'] == 5
    assert view['model_run'] == project(sample)['model_run']
