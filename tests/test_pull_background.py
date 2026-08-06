import json
import datetime
from types import SimpleNamespace

import pytest

import mylar
from mylar import webserve, weeklypullit


def test_pull_refresh_schedules_future_check_separately(monkeypatch):
    scheduled = []
    monkeypatch.setattr(webserve.weeklypull, 'pullit', lambda *args: {'status': 'success'})
    monkeypatch.setattr(
        webserve.job_manager,
        'run_background',
        lambda job_key, job_type, target, **kwargs: scheduled.append((job_key, job_type)) or True,
    )

    assert webserve._pull_refresh_job('32', '2026') == {'status': 'success'}
    assert scheduled == [('pull:future-check', 'pull_future_check')]


def test_pull_refresh_failure_marks_background_job_failed(monkeypatch):
    monkeypatch.setattr(webserve.weeklypull, 'pullit', lambda *args: {'status': 'failure'})

    with pytest.raises(RuntimeError, match='usable Pull List snapshot'):
        webserve._pull_refresh_job('32', '2026')


def test_scheduled_pull_failure_marks_background_job_failed_and_prunes(monkeypatch):
    pruned = []
    monkeypatch.setattr(weeklypullit.weeklypull, 'pullit', lambda: {'status': 'failure'})
    monkeypatch.setattr(weeklypullit.weeklypull, 'future_check', lambda: None)
    monkeypatch.setattr(weeklypullit.db_maintenance, 'prune_ephemeral', lambda: pruned.append(True))

    with pytest.raises(RuntimeError, match='usable Pull List snapshot'):
        weeklypullit._scheduled_pull()

    assert pruned == [True]


class _Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _PullHealthDatabase:
    def __init__(self, scheduler, latest_job):
        self.scheduler = scheduler
        self.latest_job = latest_job

    def selectone(self, query, args=None):
        if 'FROM jobhistory' in query:
            return _Result(self.scheduler)
        if 'FROM background_jobs' in query:
            return _Result(self.latest_job)
        raise AssertionError(query)


def test_pull_health_warns_when_scheduler_paused_and_snapshot_stale(monkeypatch):
    monkeypatch.setattr(mylar, 'CURRENT_WEEKNUMBER', '31')
    monkeypatch.setattr(mylar, 'CURRENT_YEAR', '2026')
    monkeypatch.setattr(mylar, 'BACKENDSTATUS_WS', 'up')
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(ALT_PULL=2))
    database = _PullHealthDatabase(
        {'status': 'Paused', 'next_run_datetime': None},
        {
            'state': 'failed',
            'requested_at': '2026-08-06T17:00:00+00:00',
            'finished_at': '2026-08-06T17:00:01+00:00',
            'error': 'provider unavailable',
        },
    )
    health = webserve._pull_list_health(
        database,
        {'weeknumber': 31, 'year': 2026, 'current_weeknumber': 31},
        [{'CV_Last_Update': '2026-08-05 08:00:00'}],
        now=datetime.datetime(2026, 8, 6, 10, 0, 0),
    )

    assert health['stale'] is True
    assert health['scheduler_status'] == 'Paused'
    assert health['refresh_error'] == 'provider unavailable'
    assert any('paused' in warning for warning in health['warnings'])
    assert any('stale' in warning for warning in health['warnings'])
    assert any('failed' in warning for warning in health['warnings'])


def test_pull_health_is_quiet_for_a_recent_success(monkeypatch):
    monkeypatch.setattr(mylar, 'CURRENT_WEEKNUMBER', '31')
    monkeypatch.setattr(mylar, 'CURRENT_YEAR', '2026')
    monkeypatch.setattr(mylar, 'BACKENDSTATUS_WS', 'up')
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(ALT_PULL=2))
    database = _PullHealthDatabase(
        {'status': 'Waiting', 'next_run_datetime': '2026-08-06 20:00:00'},
        {
            'state': 'completed',
            'requested_at': '2026-08-06T16:00:00+00:00',
            'finished_at': '2026-08-06T16:01:00+00:00',
            'error': None,
        },
    )
    health = webserve._pull_list_health(
        database,
        {'weeknumber': 31, 'year': 2026, 'current_weeknumber': 31},
        [{'CV_Last_Update': '2026-08-06 09:21:00'}],
        now=datetime.datetime(2026, 8, 6, 10, 0, 0),
    )

    assert health['stale'] is False
    assert health['refresh_state'] == 'completed'
    assert health['warnings'] == []


def test_queue_pull_refresh_uses_stable_deduplication_key(monkeypatch):
    calls = []
    monkeypatch.setattr(
        webserve.job_manager,
        'run_background',
        lambda *args, **kwargs: calls.append((args, kwargs)) or True,
    )
    job_key, queued = webserve._queue_pull_refresh('32', '2026')
    assert queued
    assert job_key == 'pull:refresh:2026:32'
    assert calls[0][0][0:2] == ('pull:refresh:2026:32', 'pull_refresh')


def test_pullrecreate_requires_post(monkeypatch):
    interface = webserve.WebInterface()
    monkeypatch.setattr(webserve.cherrypy.request, 'method', 'GET')
    try:
        interface.pullrecreate('32', '2026')
    except webserve.cherrypy.HTTPError as error:
        assert error.status == 405
    else:
        raise AssertionError('GET refresh should be rejected')


def test_pullrecreate_returns_background_job(monkeypatch):
    interface = webserve.WebInterface()
    monkeypatch.setattr(webserve.cherrypy.request, 'method', 'POST')
    monkeypatch.setattr(webserve.mylar, 'BACKENDSTATUS_WS', 'up')
    monkeypatch.setattr(webserve, '_queue_pull_refresh', lambda week, year: ('pull:refresh:2026:32', True))
    response = json.loads(interface.pullrecreate('32', '2026'))
    assert response == {'status': 'queued', 'job_key': 'pull:refresh:2026:32'}
