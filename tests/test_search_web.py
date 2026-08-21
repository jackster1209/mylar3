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


def test_force_search_bypasses_recorded_provider_cooldown(monkeypatch):
    issue = {
        'Type': 'Print',
        'ComicYear': '2014',
        'ComicName': 'The Amazing Spider-Man',
        'Issue_Number': '1.5',
        'ComicID': '73420',
        'IssueID': '466322',
    }
    database = mock.Mock()
    database.selectone.return_value.fetchone.return_value = issue
    queued = []
    reopened = []
    monkeypatch.setattr(webserve.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        webserve.provider_outcomes,
        'make_issue_eligible',
        lambda issueid, database=None: reopened.append((issueid, database)),
    )
    monkeypatch.setattr(
        webserve, 'enqueue_search', lambda item: queued.append(item) or True
    )

    result = json.loads(webserve.WebInterface().forceSearch('466322'))

    assert result['status'] == 'success'
    assert reopened == [('466322', database)]
    assert queued[0]['issueid'] == '466322'
    assert queued[0]['manual'] is False


def test_force_search_supports_annual_issue_ids(monkeypatch):
    annual = {
        'Type': 'Print',
        'ComicYear': '2016',
        'ComicName': 'Action Comics 2023 Annual',
        'Issue_Number': '1',
        'ComicID': '91078',
        'IssueID': '1038102',
    }
    database = mock.Mock()
    database.selectone.return_value.fetchone.side_effect = [None, annual]
    queued = []
    monkeypatch.setattr(webserve.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        webserve.provider_outcomes, 'make_issue_eligible', lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        webserve, 'enqueue_search', lambda item: queued.append(item) or True
    )

    result = json.loads(webserve.WebInterface().forceSearch('1038102'))

    assert result['status'] == 'success'
    assert queued[0]['issueid'] == '1038102'
    assert queued[0]['comicname'] == 'Action Comics 2023 Annual'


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
    monkeypatch.setattr(
        webserve.search_cache,
        'rank_results',
        lambda results, *args, **kwargs: results,
    )
    monkeypatch.setattr(
        webserve,
        '_queue_search_page',
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError('later pages must load only when requested')
        ),
    )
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
    assert calls[0][1]['relevance'] is True
    assert result['iTotalRecords'] == 60
    assert len(result['aaData']) == 1
    assert len(result['aaData'][0]) == 13


def test_search_results_can_restore_collapsed_other_editions(monkeypatch):
    database = mock.Mock()
    monkeypatch.setattr(webserve.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        webserve.search_cache,
        'get_request',
        lambda *args, **kwargs: {'query': 'Spider-Man'},
    )
    page = {
        'results': [
            {
                'comicid': '1', 'name': 'Spider-Man', 'publisher': 'Marvel',
                'comicyear': '2022', 'issues': '12', 'type': 'Print',
                'haveit': 'No', '_other_edition': False,
                '_search_reasons': ['Exact title', 'Marvel: 12 library series'],
                '_search_score': 1500,
            },
            {
                'comicid': '2', 'name': 'Spider-Man', 'publisher': 'Panini España',
                'comicyear': '2022', 'issues': '1', 'type': 'Print',
                'haveit': 'No', '_other_edition': True,
                '_search_reasons': ['Exact title', 'Likely translated/local edition'],
                '_search_score': 1080,
            },
        ],
        'total': 1423,
        'stale': False,
    }
    monkeypatch.setattr(webserve.search_cache, 'get_page', lambda *args, **kwargs: page)

    preferred = json.loads(webserve.WebInterface().loadSearchResults(query='q'))
    all_editions = json.loads(
        webserve.WebInterface().loadSearchResults(
            query='q', show_other_editions='1'
        )
    )

    assert preferred['iTotalRecords'] == 1
    assert preferred['other_editions'] == 1
    assert [row[2] for row in preferred['aaData']] == ['Marvel']
    assert all_editions['iTotalRecords'] == 1423
    assert [row[2] for row in all_editions['aaData']] == ['Marvel', 'Panini España']
