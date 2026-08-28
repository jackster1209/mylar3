from types import SimpleNamespace

import pytest

import mylar
from mylar import search
from mylar import search_filer


def test_pack_year_overlap_uses_requested_issue_year(monkeypatch):
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_number_parser',
        lambda value: SimpleNamespace(asInt=int(value) * 1000),
    )
    issue_info = {
        'issues': [
            {
                'int_iss': 1000,
                'issue_date': '2003-07-01',
                'release_date': '2003-07-01',
            },
            {
                'int_iss': 33000,
                'issue_date': '2005-01-01',
                'release_date': '2005-01-01',
            },
        ]
    }

    assert search_filer.search_check._ddl_pack_years_overlap(
        '1988-2003', issue_info, '2003', requested_issue='1'
    )
    assert not search_filer.search_check._ddl_pack_years_overlap(
        '1988-2003', issue_info, '2003', requested_issue='33'
    )


REAL_FILE_CHECKER = search_filer.filechecker.FileChecker


class DummyFileChecker:
    def __init__(self, *args, **kwargs):
        pass

    def dynamic_replace(self, series):
        return {'mod_seriesname': series}

    def matchIT(self, parsed):
        return {
            'process_status': 'match',
            'justthedigits': None,
            'booktype': parsed['booktype'],
        }


def test_ignored_search_words_use_token_boundaries_for_plain_words():
    matcher = search_filer.search_check()

    assert matcher._ignored_search_words(
        'Dark Nights - Death Metal Guidebook #1 (2020)',
        ['ebook', 'pdf', '.exe'],
    ) == []
    assert matcher._ignored_search_words(
        'Dark Nights companion ebook release',
        ['ebook', 'pdf', '.exe'],
    ) == ['ebook']
    assert matcher._ignored_search_words(
        'payload.exe',
        ['ebook', 'pdf', '.exe'],
    ) == ['.exe']


def search_info(allow_packs):
    return {
        'ComicName': 'Justice League',
        'nzbprov': 'DDL(GetComics)',
        'RSS': 'no',
        'UseFuzzy': None,
        'StoreDate': '2011-08-31',
        'IssueDate': '2011-10-31',
        'digitaldate': '0000-00-00',
        'booktype': 'Print',
        'ignore_booktype': True,
        'SeriesYear': '2011',
        'ComicVersion': 'v2',
        'IssDateFix': 'no',
        'ComicYear': '2011',
        'IssueID': '290431',
        'ComicID': '42488',
        'IssueNumber': '1',
        'manual': False,
        'newznab_host': None,
        'torznab_host': None,
        'oneoff': False,
        'tmpprov': 'DDL(GetComics)',
        'SARC': None,
        'IssueArcID': None,
        'cmloopit': 2,
        'findcomiciss': '1',
        'intIss': 1000,
        'chktpb': 0,
        'provider_stat': {'type': 'DDL', 'lastrun': 0, 'active': True, 'hits': 0, 'id': 200},
        'allow_packs': allow_packs,
    }


def pack_entry(title, filename, year, issues, entry_id):
    return {
        'title': title,
        'pubdate': 'Sun, 08 Jul 2018 00:00:00',
        'filename': filename,
        'size': '287M',
        'pack': True,
        'series': 'Justice League',
        'gc_booktype': 'issue',
        'issues': issues,
        'link': 'https://getcomics.org/dc/justice-league-pack/',
        'year': year,
        'id': entry_id,
        'site': 'DDL(GetComics)',
    }


@pytest.fixture(autouse=True)
def search_environment(monkeypatch):
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(
            IGNORE_SEARCH_WORDS=[],
            USE_MINSIZE=False,
            USE_MAXSIZE=False,
            IGNORE_COVERS=True,
            ZERO_LEVEL_N=None,
        ),
    )
    monkeypatch.setattr(search_filer.filechecker, 'FileChecker', DummyFileChecker)
    monkeypatch.setattr(mylar, 'COMICINFO', [], raising=False)
    monkeypatch.setattr(mylar, 'PACK_ISSUEIDS_DONT_QUEUE', {}, raising=False)
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 1, raising=False)


@pytest.mark.unit
def test_automatic_getcomics_pack_is_rejected_when_disabled():
    entry = pack_entry(
        'Justice League',
        'Justice League #0 - 36 (2011 - 2015)',
        '2011-2015',
        '#0 - 36',
        'correct-pack',
    )

    assert search_filer.search_check()._process_entry(
        entry, search_info(allow_packs=False)
    ) is None


@pytest.mark.unit
def test_panini_getcomics_pack_is_rejected_when_enabled():
    entry = pack_entry(
        'Justice League by Scott Snyder Panini',
        'Justice League by Scott Snyder - Panini Deluxe Edition #1 - 6',
        '2019',
        '#1 - 6',
        'panini-pack',
    )

    assert search_filer.search_check()._process_entry(
        entry, search_info(allow_packs=True)
    ) is None


@pytest.mark.unit
def test_per_series_getcomics_pack_is_accepted_when_enabled(monkeypatch):
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_find_ids',
        lambda *args: {
            'valid': True,
            'issue_range': list(range(38)),
            'issues': [
                {
                    'issueid': '474567',
                    'int_iss': 37000,
                    'issuenumber': '37',
                    'issue_date': '2015-01-01',
                    'release_date': '2014-12-31',
                }
            ],
        },
    )
    entry = pack_entry(
        'Justice League Dark',
        'Justice League Dark #0 - 37 + Annual (2012-2015)',
        '2012-2015',
        '#0 - 37',
        'jld-pack',
    )

    result = search_filer.search_check()._process_entry(
        entry, search_info(allow_packs=True)
    )

    assert result is not None
    assert result['pack_numbers'] == '#0 - 37'


@pytest.mark.unit
def test_fractional_getcomics_issue_reaches_exact_member_inspection(monkeypatch):
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_find_ids',
        lambda *args: {
            'valid': False,
            'issue_range': list(range(1, 71)),
            'issues': [],
        },
    )
    entry = pack_entry(
        'Fantastic Four',
        'Fantastic Four Vol. 3 #1 - 70 + #500 - 611 (1998-2012)',
        '1998-2012',
        '#1 - 70',
        '94754',
    )
    entry.update({
        'series': 'Fantastic Four',
        'volume': '3',
        'link': 'https://getcomics.org/marvel/fantastic-four-vol-3/',
    })
    info = search_info(allow_packs=True)
    info.update({
        'ComicName': 'Fantastic Four',
        'ComicVersion': 'v3',
        'ComicYear': '1998',
        'SeriesYear': '1998',
        'IssueID': '187422',
        'ComicID': '6211',
        'IssueNumber': '½',
        'findcomiciss': '½',
        'intIss': 500,
        'StoreDate': '1998-12-01',
        'IssueDate': '1998-12-01',
    })

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None
    assert result['pack_issuelist']['exact_member_required'] is True
    assert result['pack_issuelist']['issues'][0]['issueid'] == '187422'


@pytest.mark.unit
def test_decimal_getcomics_catalog_alias_is_accepted(monkeypatch):
    monkeypatch.setattr(search_filer.filechecker, 'FileChecker', REAL_FILE_CHECKER)
    mylar.CONFIG.CUSTOM_ISSUE_EXCEPTIONS = []
    mylar.CONFIG.ZERO_LEVEL_N = '0'
    mylar.CONFIG.ANNUALS_ON = False
    info = search_info(allow_packs=False)
    info.update({
        'ComicName': 'The Amazing Spider-Man',
        'ComicYear': '2014',
        'SeriesYear': '2014',
        'ComicVersion': 'v3',
        'IssueID': '466322',
        'ComicID': '73420',
        'IssueNumber': '1.5',
        'findcomiciss': '1.5',
        'intIss': 1500,
        'StoreDate': '2014-09-10',
        'IssueDate': '2014-11-01',
    })
    entry = {
        'title': 'The Amazing Spider-Man #1.5 (2014)',
        'pubdate': 'Wed, 25 May 2016 00:00:00',
        'filename': 'The Amazing Spider-Man #1.5 (2014)',
        'size': '0M',
        'pack': False,
        'series': 'The Amazing Spider-Man',
        'volume': None,
        'gc_booktype': 'issue',
        'issues': '1.5',
        'link': 'https://getcomics.org/marvel/amazing-spider-man-1-5/',
        'year': '2014',
        'id': 'catalog-decimal',
        'site': 'DDL(GetComics)',
        'catalog': True,
    }

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None


@pytest.mark.unit
def test_print_issue_rejects_collected_release_with_matching_volume_number():
    info = search_info(allow_packs=False)
    info.update({
        'ComicName': 'Wonder Woman',
        'ComicYear': '2023',
        'SeriesYear': '2023',
        'IssueID': '986586',
        'ComicID': '149984',
        'IssueNumber': '3',
        'findcomiciss': '3',
        'intIss': 3000,
    })
    entry = {
        'title': 'Wonder Woman Vol. 3 - The Villainy of Our Fears (TPB) (2023)',
        'pubdate': 'Sun, 24 Sep 2023 00:00:00',
        'filename': 'Wonder Woman Vol. 3 - The Villainy of Our Fears (TPB)',
        'size': '742M',
        'pack': False,
        'series': 'Wonder Woman Vol. 3',
        'volume': None,
        'gc_booktype': 'TPB',
        'issues': '3',
        'link': 'https://getcomics.org/dc/wonder-woman-vol-3-tpb/',
        'year': '2023',
        'id': 'wrong-trade',
        'site': 'DDL(GetComics)',
    }

    assert search_filer.search_check()._process_entry(entry, info) is None


@pytest.mark.unit
def test_print_issue_accepts_explicit_bounded_collection_pack_when_enabled(
    monkeypatch,
):
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_find_ids',
        lambda *args: {
            'valid': True,
            'issue_range': list(range(1, 6)),
            'issues': [
                {
                    'issueid': '159533',
                    'int_iss': 1000,
                    'issuenumber': '1',
                    'issue_date': '2000-11-01',
                    'release_date': '2000-11-01',
                }
            ],
        },
    )
    info = search_info(allow_packs=True)
    info.update({
        'ComicName': 'Blacksad',
        'ComicYear': '2000',
        'SeriesYear': '2000',
        'ComicVersion': None,
        'IssueID': '159533',
        'ComicID': '26644',
        'IssueNumber': '1',
        'findcomiciss': '1',
        'intIss': 1000,
        'StoreDate': '2000-11-01',
        'IssueDate': '2000-11-01',
    })
    entry = pack_entry(
        'Blacksad Complete Collection',
        'Blacksad Vol. 1 - 5 (2000-2010)',
        '2000-2010',
        '#1 - 5',
        'blacksad-pack',
    )
    entry['series'] = 'Blacksad'

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None
    assert result['pack_numbers'] == '#1 - 5'


@pytest.mark.unit
def test_getcomics_dict_with_unusual_size_is_not_discarded(monkeypatch):
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_find_ids',
        lambda *args: {
            'valid': True,
            'issue_range': list(range(1, 22)),
            'issues': [
                {
                    'issueid': '441406',
                    'int_iss': 1000,
                    'issuenumber': '1',
                    'issue_date': '2014-03-31',
                    'release_date': '2014-01-08',
                }
            ],
        },
    )
    entry = pack_entry(
        'Avengers World',
        'Avengers World #1 - 21 (2014-2015)',
        '2014-2015',
        '#1 - 21',
        'avengers-world-pack',
    )
    entry['series'] = 'Avengers World'
    entry['size'] = 'Unknown'
    info = search_info(allow_packs=True)
    info.update(
        {
            'ComicName': 'Avengers World',
            'ComicID': '70704',
            'ComicVersion': None,
            'ComicYear': '2014',
            'SeriesYear': '2014',
            'IssueDate': '2014-03-31',
            'StoreDate': '2014-01-08',
        }
    )

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None
    assert result['nzbid'] == 'avengers-world-pack'
    assert result['size'] == 0


@pytest.mark.unit
def test_getcomics_zero_size_bypasses_optional_minimum(monkeypatch):
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(
            IGNORE_SEARCH_WORDS=[],
            USE_MINSIZE=True,
            MINSIZE='10',
            USE_MAXSIZE=False,
            IGNORE_COVERS=True,
            ZERO_LEVEL_N=None,
        ),
    )
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_find_ids',
        lambda *args: {
            'valid': True,
            'issue_range': list(range(1, 22)),
            'issues': [
                {
                    'issueid': '441406',
                    'int_iss': 1000,
                    'issuenumber': '1',
                    'issue_date': '2014-03-31',
                    'release_date': '2014-01-08',
                }
            ],
        },
    )
    entry = pack_entry(
        'Avengers World',
        'Avengers World #1 - 21 (2014-2015)',
        '2014-2015',
        '#1 - 21',
        'zero-size-pack',
    )
    entry['series'] = 'Avengers World'
    entry['size'] = '0M'
    info = search_info(allow_packs=True)
    info.update({
        'ComicName': 'Avengers World',
        'ComicID': '70704',
        'ComicVersion': None,
        'ComicYear': '2014',
        'SeriesYear': '2014',
        'IssueDate': '2014-03-31',
        'StoreDate': '2014-01-08',
    })

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None
    assert result['nzbid'] == 'zero-size-pack'


@pytest.mark.unit
def test_cached_getcomics_pack_uses_numeric_rss_id(monkeypatch):
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_find_ids',
        lambda *args: {
            'valid': True,
            'issue_range': list(range(38)),
            'issues': [
                {
                    'issueid': '474567',
                    'int_iss': 37000,
                    'issuenumber': '37',
                    'issue_date': '2015-01-01',
                    'release_date': '2014-12-31',
                }
            ],
        },
    )
    entry = pack_entry(
        'Justice League Dark',
        'Justice League Dark #0 - 37 + Annual (2012-2015)',
        '2012-2015',
        '#0 - 37',
        '157619',
    )
    entry['link'] = '157619'
    entry['length'] = str(64 * 1024 * 1024 * 1024)
    info = search_info(allow_packs=True)
    info['RSS'] = 'yes'

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None
    assert result['nzbid'] == '157619'
    assert result['link'] == 'https://getcomics.info/?p=157619'


@pytest.mark.unit
def test_explicit_wrong_volume_pack_is_rejected_when_enabled():
    entry = pack_entry(
        'Justice League Vol. 1',
        'Justice League Vol. 1 #1 - 6 (1987)',
        '1987',
        '#1 - 6',
        '91734',
    )

    assert search_filer.search_check()._process_entry(
        entry, search_info(allow_packs=True)
    ) is None


@pytest.mark.unit
def test_provider_volume_pack_is_accepted_when_watch_volume_is_missing(monkeypatch):
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_find_ids',
        lambda *args: {
            'valid': True,
            'issue_range': list(range(53)),
            'issues': [
                {
                    'issueid': '290431',
                    'int_iss': 1000,
                    'issuenumber': '1',
                    'issue_date': '2011-10-31',
                    'release_date': '2011-08-31',
                },
                {
                    'issueid': '529617',
                    'int_iss': 52000,
                    'issuenumber': '52',
                    'issue_date': '2016-07-01',
                    'release_date': '2016-05-25',
                },
            ],
        },
    )
    entry = pack_entry(
        'Action Comics Vol. 2',
        'Action Comics Vol. 2 #0 - 52 (2012-2016)',
        '2012-2016',
        '#0 - 52',
        '94385',
    )
    entry['series'] = 'Action Comics'
    entry['volume'] = '2'
    info = search_info(allow_packs=True)
    info['ComicName'] = 'Action Comics'
    info['ComicID'] = '42563'
    info['ComicVersion'] = None

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None
    assert result['nzbid'] == '94385'


@pytest.mark.unit
def test_pack_with_disjoint_years_is_rejected_when_enabled(monkeypatch):
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_find_ids',
        lambda *args: {
            'valid': True,
            'issue_range': [1, 2, 3, 4, 5, 6],
            'issues': [
                {
                    'issueid': '290431',
                    'int_iss': 1000,
                    'issuenumber': '1',
                    'issue_date': '2011-10-31',
                    'release_date': '2011-08-31',
                }
            ],
        },
    )
    entry = pack_entry(
        'Justice League',
        'Justice League #1 - 6 (1987)',
        '1987',
        '#1 - 6',
        'wrong-year-pack',
    )

    assert search_filer.search_check()._process_entry(
        entry, search_info(allow_packs=True)
    ) is None


@pytest.mark.unit
def test_correct_multiyear_pack_is_accepted_when_enabled(monkeypatch):
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_find_ids',
        lambda *args: {
            'valid': True,
            'issue_range': list(range(0, 37)),
            'issues': [
                {
                    'issueid': '290431',
                    'int_iss': 1000,
                    'issuenumber': '1',
                    'issue_date': '2011-10-31',
                    'release_date': '2011-08-31',
                },
                {
                    'issueid': '531855',
                    'int_iss': 36000,
                    'issuenumber': '36',
                    'issue_date': '2015-03-31',
                    'release_date': '2015-01-21',
                },
            ],
        },
    )
    entry = pack_entry(
        'Justice League',
        'Justice League #0 - 36 (2011 - 2015)',
        '2011-2015',
        '#0 - 36',
        'correct-pack',
    )

    result = search_filer.search_check()._process_entry(
        entry, search_info(allow_packs=True)
    )

    assert result is not None
    assert result['pack'] is True
    assert result['nzbid'] == 'correct-pack'


@pytest.mark.unit
def test_series_start_year_pack_accepts_later_issue(monkeypatch):
    monkeypatch.setattr(
        search_filer.helpers,
        'issue_find_ids',
        lambda *args, **kwargs: {
            'valid': True,
            'issue_range': [1, 2, 3, 4, 5],
            'issues': [{
                'issueid': '267090',
                'int_iss': 4000,
                'issuenumber': '4',
                'issue_date': '2011-05-01',
                'release_date': '2011-03-30',
            }],
        },
    )
    entry = pack_entry(
        'Ultimate X Vol. 1',
        'Ultimate X Vol. 1 #1 - 5 (2010)',
        '2010',
        '#1 - 5',
        'ultimate-x-pack',
    )
    entry['series'] = 'Ultimate X'
    entry['volume'] = '1'
    info = search_info(allow_packs=True)
    info.update({
        'ComicName': 'Ultimate X', 'ComicID': '31375',
        'ComicVersion': None, 'ComicYear': '2011', 'SeriesYear': '2010',
        'IssueID': '267090', 'IssueNumber': '4', 'findcomiciss': '4',
        'intIss': 4000, 'IssueDate': '2011-05-01',
        'StoreDate': '2011-03-30',
    })

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None
    assert result['nzbid'] == 'ultimate-x-pack'
    assert result['SeriesYear'] == '2010'


@pytest.mark.unit
def test_safe_int_rejects_unicode_dash():
    assert search_filer.search_check._safe_int('–') is None
    assert search_filer.search_check._safe_int('2020') == 2020


@pytest.mark.unit
def test_getcomics_annual_candidate_requires_explicit_annual_marker():
    checker = search_filer.search_check()
    regular_issue = {
        'title': 'Detective Comics #1112 (2026)',
        'filename': 'Detective Comics 1112 (2026)',
        'series': 'Detective Comics',
    }
    annual_issue = {
        'title': 'Detective Comics 2026 Annual #1 (2026)',
        'filename': 'Detective Comics 2026 Annual 001 (2026)',
        'series': 'Detective Comics 2026 Annual',
    }

    assert not checker._ddl_annual_marker_matches(
        regular_issue, 'Detective Comics 2026 Annual'
    )
    assert checker._ddl_annual_marker_matches(
        annual_issue, 'Detective Comics 2026 Annual'
    )
    assert checker._ddl_annual_marker_matches(
        regular_issue, 'Detective Comics'
    )


@pytest.mark.unit
def test_exact_getcomics_issue_can_ignore_stale_postdate(monkeypatch):
    class ExactIssueFileChecker:
        def __init__(self, *args, **kwargs):
            pass

        def listFiles(self):
            return {
                'parse_status': 'success',
                'issue_number': '9',
                'issue_year': '2021',
            }

    monkeypatch.setattr(
        search_filer.filechecker, 'FileChecker', ExactIssueFileChecker
    )
    entry = {
        'title': 'X-Factor #9 (2021)',
        'site': 'DDL(GetComics)',
        'pack': False,
    }

    assert search_filer.search_check._ddl_exact_issue_can_ignore_postdate(
        entry, '9', '2021-09-01', '0000-00-00'
    )
    assert not search_filer.search_check._ddl_exact_issue_can_ignore_postdate(
        entry, '8', '2021-09-01', '0000-00-00'
    )
    assert not search_filer.search_check._ddl_exact_issue_can_ignore_postdate(
        entry, '9', '2020-09-01', '0000-00-00'
    )
    assert search_filer.search_check._ddl_exact_issue_can_ignore_postdate(
        entry, '9', '2020-09-01', '2021-05-01'
    )


@pytest.mark.unit
def test_early_exact_release_is_scoped_to_matching_sibling_volume(monkeypatch):
    class FakeDatabase:
        def select(self, query, args):
            assert args == ['Legends of the Dark Knight', '4', '880306']
            return [{
                'IssueID': '843939',
                'ReleaseDate': '2021-04-23',
                'IssueDate': '2021-04-23',
                'DigitalDate': '0000-00-00',
            }]

    monkeypatch.setattr(
        search_filer.db, 'DBConnection', lambda: FakeDatabase()
    )

    assert search_filer.search_check._ddl_postdate_matches_other_watched_volume(
        '880306',
        'Legends of the Dark Knight',
        '4',
        '2021-04-27',
        '2021-10-01',
        '2021-08-17',
    )
    assert not search_filer.search_check._ddl_postdate_matches_other_watched_volume(
        '880306',
        'Legends of the Dark Knight',
        '4',
        '2021-08-18',
        '2021-10-01',
        '2021-08-17',
    )


@pytest.mark.unit
def test_getcomics_explicit_dual_number_is_narrowly_recognized():
    checker = search_filer.search_check()
    entry = {
        'title': 'The Mortal Thor #14 (#800) (2026)',
        'site': 'DDL(GetComics)',
        'pack': False,
    }

    assert checker._ddl_explicit_issue_numbers(entry) == {14000, 800000}
    assert checker._ddl_explicit_issue_matches(entry, '800')
    assert checker._ddl_explicit_issue_matches(entry, '14')
    assert checker._ddl_parser_title(entry, '800') == (
        'The Mortal Thor #14 (2026)'
    )
    assert not checker._ddl_explicit_issue_matches(entry, '801')
    assert checker._ddl_parser_title(entry, '801') == entry['title']
    assert not checker._ddl_explicit_issue_matches(
        {**entry, 'title': 'The Mortal Thor #14 (800) (2026)'}, '800'
    )
    assert not checker._ddl_explicit_issue_matches(
        {**entry, 'pack': True}, '800'
    )


@pytest.mark.unit
def test_getcomics_dual_number_matches_watched_legacy_issue(monkeypatch):
    class DualNumberFileChecker:
        def __init__(self, *args, **kwargs):
            self.file = kwargs.get('file')

        def listFiles(self):
            assert self.file == 'The Mortal Thor #14 (2026)'
            return {
                'booktype': 'issue',
                'parse_status': 'success',
                'issue_number': '14',
                'issue_year': '2026',
                'series_volume': None,
            }

        def matchIT(self, parsed):
            return {
                'process_status': 'match',
                'justthedigits': '14',
                'booktype': parsed['booktype'],
            }

    monkeypatch.setattr(
        search_filer.filechecker, 'FileChecker', DualNumberFileChecker
    )
    info = search_info(allow_packs=False)
    info.update({
        'ComicName': 'The Mortal Thor',
        'ComicID': '166460',
        'IssueID': '1188293',
        'ComicYear': '2025',
        'SeriesYear': '2025',
        'IssueDate': '2026-10-01',
        'StoreDate': '2026-08-19',
        'ComicVersion': None,
        'IssueNumber': '800',
        'findcomiciss': '800',
        'intIss': 800000,
    })
    entry = {
        'title': 'The Mortal Thor #14 (#800) (2026)',
        'pubdate': 'Wed, 19 Aug 2026 00:00:00',
        'filename': 'The Mortal Thor #14 (#800) (2026)',
        'size': '90M',
        'pack': False,
        'series': 'The Mortal Thor',
        'gc_booktype': 'issue',
        'issues': None,
        'link': 'https://getcomics.org/marvel/the-mortal-thor-14-800-2026/',
        'year': '2026',
        'id': 'dual-number-thor',
        'site': 'DDL(GetComics)',
    }

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None
    assert result['IssueID'] == '1188293'
    assert result['IssueNumber'] == '800'


@pytest.mark.unit
def test_getcomics_dual_number_rejects_different_legacy_issue(monkeypatch):
    class DualNumberFileChecker:
        def __init__(self, *args, **kwargs):
            pass

        def listFiles(self):
            return {
                'booktype': 'issue',
                'parse_status': 'success',
                'issue_number': '14',
                'issue_year': '2026',
                'series_volume': None,
            }

        def matchIT(self, parsed):
            return {
                'process_status': 'match',
                'justthedigits': '14',
                'booktype': parsed['booktype'],
            }

    monkeypatch.setattr(
        search_filer.filechecker, 'FileChecker', DualNumberFileChecker
    )
    info = search_info(allow_packs=False)
    info.update({
        'ComicName': 'The Mortal Thor',
        'ComicYear': '2025',
        'SeriesYear': '2025',
        'IssueDate': '2026-10-01',
        'StoreDate': '2026-08-19',
        'ComicVersion': None,
        'IssueNumber': '800',
        'findcomiciss': '800',
        'intIss': 800000,
    })
    entry = {
        'title': 'The Mortal Thor #14 (#801) (2026)',
        'pubdate': 'Wed, 19 Aug 2026 00:00:00',
        'filename': 'The Mortal Thor #14 (#801) (2026)',
        'size': '90M',
        'pack': False,
        'series': 'The Mortal Thor',
        'gc_booktype': 'issue',
        'issues': None,
        'link': 'https://getcomics.org/marvel/wrong/',
        'year': '2026',
        'id': 'wrong-dual-number-thor',
        'site': 'DDL(GetComics)',
    }

    assert search_filer.search_check()._process_entry(entry, info) is None


@pytest.mark.unit
def test_one_shot_matcher_uses_canonical_zero_after_query_is_unnumbered(
    monkeypatch,
):
    class ExactOneShotFileChecker:
        def __init__(self, *args, **kwargs):
            pass

        def listFiles(self):
            return {
                'booktype': 'issue',
                'parse_status': 'success',
                'issue_number': '0',
                'issue_year': '2015',
                'series_volume': None,
            }

        def matchIT(self, parsed):
            return {
                'process_status': 'match',
                'justthedigits': '0',
                'booktype': parsed['booktype'],
            }

    monkeypatch.setattr(
        search_filer.filechecker, 'FileChecker', ExactOneShotFileChecker
    )
    info = search_info(allow_packs=False)
    info.update({
        'ComicName': 'Free Comic Book Day 2015 (Secret Wars)',
        'ComicYear': '2015',
        'SeriesYear': '2015',
        'IssueDate': '2015-05-01',
        'StoreDate': '2015-05-06',
        'booktype': 'One-Shot',
        'ignore_booktype': False,
        'IssueNumber': None,
        'requested_issue_number': '0',
        'oneoff': True,
        'cmloopit': 4,
        'findcomiciss': None,
        'intIss': None,
    })
    entry = {
        'title': 'Free Comic Book Day 2015 (Secret Wars) #0 (2015)',
        'pubdate': 'Sun, 10 May 2015 00:00:00',
        'filename': 'FCBD 2015 Collection',
        'size': '30M',
        'pack': False,
        'series': info['ComicName'],
        'gc_booktype': 'issue',
        'issues': None,
        'link': 'https://getcomics.org/other-comics/fcbd-2015-collection/',
        'year': '2015',
        'id': 'fcbd-2015',
        'site': 'DDL(GetComics)',
    }

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None
    assert result['IssueNumber'] == '0'


@pytest.mark.unit
def test_exact_collected_work_bypasses_issue_filename_inference():
    info = search_info(allow_packs=False)
    info.update({
        'ComicName': 'My Heroes Have Always Been Junkies',
        'ComicID': '114255',
        'IssueID': '688152',
        'ComicYear': '2018',
        'SeriesYear': '2018',
        'IssueDate': '2018-10-10',
        'StoreDate': '2018-10-10',
        'booktype': 'GN',
        'ignore_booktype': False,
        'ComicVersion': None,
        'chktpb': 2,
    })
    entry = {
        'title': 'My Heroes Have Always Been Junkies (GN) (2018)',
        'pubdate': 'Wed, 10 Oct 2018 00:00:00',
        'filename': 'My Heroes Have Always Been Junkies (GN) (2018)',
        'size': '126M',
        'pack': False,
        'series': info['ComicName'],
        'gc_booktype': 'GN',
        'issues': None,
        'link': 'https://getcomics.org/other-comics/my-heroes-have-always-been-junkies-ogn-2018/',
        'year': '2018',
        'id': '132017',
        'site': 'DDL(GetComics)',
        'exact_collected': True,
    }

    result = search_filer.search_check()._process_entry(entry, info)

    assert result is not None
    assert result['IssueID'] == '688152'
    assert result['pack'] is False


@pytest.mark.unit
def test_first_result_skips_malformed_entry(monkeypatch):
    checker = search_filer.search_check()
    valid = {'title': 'valid', 'pack': False}

    def process(entry, _is_info):
        if entry['title'] == 'broken':
            raise ValueError('bad parser input')
        return valid

    monkeypatch.setattr(checker, '_process_entry', process)

    assert checker.check_for_first_result(
        [{'title': 'broken'}, {'title': 'valid'}], {}, prefer_pack=False
    ) is valid


@pytest.mark.unit
def test_checker_skips_malformed_entry(monkeypatch):
    checker = search_filer.search_check()
    valid = {'title': 'valid', 'pack': False}

    def process(entry, _is_info):
        if entry['title'] == 'broken':
            raise KeyError('series')
        return valid

    monkeypatch.setattr(checker, '_process_entry', process)

    assert checker.checker(
        [{'title': 'broken'}, {'title': 'valid'}], {}
    ) == [valid]


@pytest.mark.unit
def test_one_shot_keeps_explicit_alternate_issue_number():
    assert not search._search_as_unnumbered_one_shot(
        'One-Shot', 'JSA', '101'
    )
    assert search._search_as_unnumbered_one_shot('One-Shot', 'JSA', '1')
    assert not search._search_as_unnumbered_one_shot('Print', 'JSA', '1')
    assert not search._search_as_unnumbered_one_shot(
        'Print', 'Superman Annual: Year One Thousand', '1'
    )
