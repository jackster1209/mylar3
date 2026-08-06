import time
from unittest import mock

from mylar import webserve


def test_search_shell_has_no_provider_latency(monkeypatch):
    database = mock.Mock()
    monkeypatch.setattr(webserve.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(webserve.search_cache, 'purge', lambda **kwargs: 0)
    monkeypatch.setattr(webserve.search_cache, 'register', lambda *args, **kwargs: 'query')
    monkeypatch.setattr(webserve, 'serve_template', lambda **kwargs: kwargs)
    monkeypatch.setattr(
        webserve.mb,
        'findComic',
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('provider called')),
    )
    started = time.perf_counter()
    response = webserve.WebInterface().searchit('Absolute Superman')
    elapsed = time.perf_counter() - started
    assert response['query_id'] == 'query'
    assert elapsed < 0.05


def test_pull_refresh_enqueue_has_no_refresh_latency(monkeypatch):
    monkeypatch.setattr(
        webserve.job_manager,
        'run_background',
        lambda *args, **kwargs: True,
    )
    started = time.perf_counter()
    key, queued = webserve._queue_pull_refresh('32', '2026')
    elapsed = time.perf_counter() - started
    assert queued and key == 'pull:refresh:2026:32'
    assert elapsed < 0.05
