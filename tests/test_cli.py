from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import pytest
from canadian_smoke import __main__ as cli
from canadian_smoke.errors import NetworkError

@pytest.mark.parametrize('status,stale,expected',[('ok',False,0),('partial',False,2),('unavailable',False,3),('ok',True,2)])
async def test_cli_output(monkeypatch,capsys,status,stale,expected):
    result=SimpleNamespace(status=status,stale=stale,model_run=None,forecast=(),to_dict=lambda:{'status':status,'stale':stale})
    monkeypatch.setattr(cli.GeoMetClient,'six_hours',AsyncMock(return_value=result))
    args=SimpleNamespace(connect_timeout=5,total_timeout=20,concurrency=2,latitude=53.54,longitude=-113.5)
    assert await cli.run(args)==expected
    captured=capsys.readouterr()
    assert json.loads(captured.out)['status']==status
    assert 'coverage:' in captured.err

def test_cli_network_failure(monkeypatch,capsys):
    monkeypatch.setattr(cli,'run',AsyncMock(side_effect=NetworkError('exhausted')))
    monkeypatch.setattr('sys.argv',['canadian-smoke','--latitude','53','--longitude','-113'])
    assert cli.main()==3
    assert json.loads(capsys.readouterr().out)['error']=='network_error'


def collector_args(tmp_path, **changes):
    args=dict(connect_timeout=5,total_timeout=20,concurrency=2,latitude=53.54,longitude=-113.5,
              cache=str(tmp_path/'cache.json'),hours=6,acknowledge_large_horizon=False,
              cache_only=True,dry_run=False,force=False,max_requests=24,daily_requests=200,
              stale_after_hours=24,refreshes_per_day=2,installations=1)
    args.update(changes)
    return SimpleNamespace(**args)

async def test_collector_cli_cache_only(tmp_path,monkeypatch,capsys):
    monkeypatch.setattr(cli.GeoMetClient,'discover',AsyncMock(side_effect=AssertionError('network')))
    monkeypatch.setattr(cli.GeoMetClient,'fetch',AsyncMock(side_effect=AssertionError('network')))
    assert await cli.run(collector_args(tmp_path))==3
    data=json.loads(capsys.readouterr().out)
    assert data['requests']['requests']==0 and data['missing_count']==6

async def test_extended_live_requires_acknowledgement(tmp_path,monkeypatch):
    discover=AsyncMock(side_effect=AssertionError('network'))
    monkeypatch.setattr(cli.GeoMetClient,'discover',discover)
    with pytest.raises(ValueError,match='acknowledge'):
        await cli.run(collector_args(tmp_path,hours=24,cache_only=False))
    discover.assert_not_awaited()
