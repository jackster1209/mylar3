import json

from mylar import webserve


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
