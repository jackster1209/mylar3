import pytest
from types import SimpleNamespace

import mylar
from mylar import search, search_filer


def _scenario(allow_packs=True):
    return {
        'ComicName': 'Justice League Dark',
        'tmp_IssueNumber': '37',
        'ComicYear': '2014',
        'SeriesYear': '2011',
        'Publisher': 'DC Comics',
        'IssueDate': '2014-12-01',
        'StoreDate': '2014-12-24',
        'current_prov': {'DDL(GetComics)': {'type': 'DDL'}},
        'send_prov_count': 1,
        'IssDateFix': '12',
        'IssueID': '474567',
        'UseFuzzy': '0',
        'newznab_host': None,
        'ComicVersion': None,
        'SARC': None,
        'IssueArcID': None,
        'RSS': 'no',
        'ComicID': '42996',
        'issuetitle': None,
        'unaltered_ComicName': 'Justice League Dark',
        'oneoff': False,
        'cmloopit': 2,
        'manual': False,
        'torznab_host': None,
        'digitaldate': '0000-00-00',
        'booktype': 'Print',
        'chktpb': 0,
        'ignore_booktype': False,
        'allow_packs': allow_packs,
        'smode': None,
    }


@pytest.mark.unit
def test_search_matrix_forwards_per_series_pack_flag(monkeypatch):
    captured = {}

    def fake_nzb_search(*args, **kwargs):
        captured.update(kwargs)
        return {'status': False}

    monkeypatch.setattr(search, 'NZB_SEARCH', fake_nzb_search)

    search.search_the_matrix(_scenario(allow_packs=True))

    assert captured['allow_packs'] is True


@pytest.mark.unit
def test_getcomics_verifier_receives_quality_upgrade_context(monkeypatch):
    captured = {}

    class Checker:
        @staticmethod
        def checker(entries, is_info):
            captured.update(is_info)
            return 'no results'

    monkeypatch.setattr(
        mylar, 'CONFIG',
        SimpleNamespace(
            ENABLE_TORRENT_SEARCH=False,
            ENABLE_32P=False,
            ALLOW_PACKS=False,
            ZERO_LEVEL_N=None,
        ),
    )
    monkeypatch.setattr(
        search.rsscheck, 'ddl_dbsearch',
        lambda *args, **kwargs: {'entries': [{'title': 'unused'}]},
    )
    monkeypatch.setattr(search.search_filer, 'search_check', Checker)

    search.NZB_SEARCH(
        'Gotham Central', '31', '2005', '2003', 'DC Comics',
        '2005-07-01', '2005-05-25',
        {'DDL(GetComics)': {
            'type': 'DDL', 'lastrun': 0, 'active': True, 'hits': 0, 'id': 200,
        }}, 0, 'no', '106990', None,
        RSS='yes', ComicID='9958', allow_packs=True,
        booktype='Print', requested_issue_number='31', upgrade=True,
        cmloopit=2,
    )

    assert captured['allow_packs'] is True
    assert captured['upgrade'] is True


@pytest.mark.unit
def test_search_matrix_forwards_canonical_one_shot_issue(monkeypatch):
    captured = {}

    def fake_nzb_search(*args, **kwargs):
        captured.update(kwargs)
        return {'status': False}

    scenario = _scenario()
    scenario['tmp_IssueNumber'] = None
    scenario['requested_issue_number'] = '0'
    scenario['oneoff'] = True
    scenario['cmloopit'] = 4
    monkeypatch.setattr(search, 'NZB_SEARCH', fake_nzb_search)

    search.search_the_matrix(scenario)

    assert captured['requested_issue_number'] == '0'


@pytest.mark.unit
def test_getcomics_issue_pack_matches_digital_series_booktype():
    checker = search_filer.search_check()

    assert checker._booktype_matches('Digital', 'issue') is True
    assert checker._booktype_matches('Print', 'issue') is True
    assert checker._booktype_matches('Digital', 'TPB') is False


@pytest.mark.unit
def test_scheduler_queues_only_one_issue_per_pack_enabled_series():
    queued_pack_series = set()

    assert search._skip_duplicate_pack_queue(True, 'want', '42488', queued_pack_series) is False
    assert search._skip_duplicate_pack_queue(True, 'want', '42488', queued_pack_series) is True
    assert queued_pack_series == {'42488'}


@pytest.mark.unit
def test_scheduler_does_not_limit_non_pack_or_non_issue_searches():
    queued_pack_series = set()

    assert search._skip_duplicate_pack_queue(False, 'want', '42488', queued_pack_series) is False
    assert search._skip_duplicate_pack_queue(True, 'story_arc', '42488', queued_pack_series) is False
    assert queued_pack_series == set()


@pytest.mark.unit
def test_scheduler_limits_series_when_global_ddl_packs_are_enabled():
    queued_pack_series = set()

    assert search._skip_duplicate_pack_queue(
        False, 'want', '42488', queued_pack_series, global_allow_packs=True
    ) is False
    assert search._skip_duplicate_pack_queue(
        False, 'want', '42488', queued_pack_series, global_allow_packs=True
    ) is True
    assert queued_pack_series == {'42488'}


@pytest.mark.unit
def test_scheduler_searches_oldest_missing_issue_first_for_pack_series():
    results = [
        {'ComicID': 'pack', 'StoreDate': '2024-03-01', 'mode': 'want'},
        {'ComicID': 'normal', 'StoreDate': '2024-02-01', 'mode': 'want'},
        {'ComicID': 'pack', 'StoreDate': '2024-01-01', 'mode': 'want'},
        {'ComicID': 'normal', 'StoreDate': '2024-04-01', 'mode': 'want'},
    ]

    ordered = search._ordered_search_results(results, {'pack'})

    assert [row['StoreDate'] for row in ordered if row['ComicID'] == 'pack'] == [
        '2024-01-01',
        '2024-03-01',
    ]
    assert [row['StoreDate'] for row in ordered if row['ComicID'] == 'normal'] == [
        '2024-04-01',
        '2024-02-01',
    ]


@pytest.mark.unit
def test_global_packs_search_oldest_missing_issue_for_every_watched_series():
    results = [
        {'ComicID': '42488', 'StoreDate': '2014-12-01', 'mode': 'want'},
        {'ComicID': '42488', 'StoreDate': '2011-09-01', 'mode': 'want'},
    ]

    ordered = search._ordered_search_results(
        results, global_allow_packs=True
    )

    assert [row['StoreDate'] for row in ordered] == [
        '2011-09-01',
        '2014-12-01',
    ]
