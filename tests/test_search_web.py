import json
from unittest import mock

from mylar import webserve


def test_search_result_count_tolerates_provider_null_text():
    assert webserve._search_result_count('None') == 0
    assert webserve._search_result_count('25') == 25


def test_series_search_renders_before_comicvine_lookup(monkeypatch):
    database = mock.Mock()
    monkeypatch.setattr(webserve.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(webserve.search_cache, 'purge', lambda **kwargs: 0)
    monkeypatch.setattr(webserve.search_cache, 'register', lambda *args, **kwargs: 'stable-query')
    monkeypatch.setattr(
        webserve.mb,
        'findComic',
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('must be async')),
    )
    monkeypatch.setattr(webserve, 'serve_template', lambda **kwargs: kwargs)

    response = webserve.WebInterface().searchit('Absolute Superman')
    assert response['query_id'] == 'stable-query'
    assert response['query'] == 'Absolute Superman'


def test_search_results_fetch_only_requested_page(monkeypatch):
    database = mock.Mock()
    database.upsert = mock.Mock()
    monkeypatch.setattr(webserve.mylar, 'LOG_LEVEL', 0, raising=False)
    monkeypatch.setattr(webserve.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        webserve.search_cache,
        'get_request',
        lambda *args, **kwargs: {
            'query': 'Absolute Superman',
            'mode': 'series',
            'search_type': 'comic',
            'created_at': '2026-01-01T00:00:00+00:00',
            'expires_at': '2026-01-01T01:00:00+00:00',
        },
    )
    monkeypatch.setattr(webserve.search_cache, 'get_page', lambda *args, **kwargs: None)
    monkeypatch.setattr(webserve.search_cache, 'store_page', lambda *args, **kwargs: None)
    calls = []
    monkeypatch.setattr(
        webserve.mb,
        'findComic',
        lambda *args, **kwargs: calls.append((args, kwargs)) or {
            'results': [{
                'comicid': '1', 'name': 'Absolute Superman', 'publisher': 'DC',
                'comicyear': '2024', 'issues': '20', 'deck': '', 'url': 'https://example.test',
                'type': 'Print', 'description': '', 'haveit': 'No', 'volume': '1',
                'imprint': None, 'comicimage': None, 'comicthumb': None,
            }],
            'total': 60,
        },
    )

    result = json.loads(
        webserve.WebInterface().loadSearchResults(
            query='stable-query', iDisplayStart=25, iDisplayLength=25
        )
    )
    assert calls[0][1]['page'] == 2
    assert calls[0][1]['pageSize'] == 25
    assert calls[0][1]['search_type'] is None
    assert result['iTotalRecords'] == 60
    assert len(result['aaData']) == 1
