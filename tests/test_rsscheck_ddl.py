import pytest

from mylar import rsscheck


class _Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Database:
    def __init__(self, exhausted):
        self.exhausted = exhausted

    def selectone(self, sql, args=None):
        if 'FROM comics' in sql:
            return _Result({'ComicName': 'Example', 'AlternateSearch': None})
        if 'FROM ddl_info' in sql:
            return _Result({'ID': '123-comic'} if self.exhausted else None)
        raise AssertionError(sql)

    def select(self, sql, args=None):
        assert 'FROM rssdb' in sql
        return [{
            'Title': 'Example #1 (2024)',
            'Link': '123',
            'Pubdate': 'Wed, 01 May 2024 00:00:00',
            'Site': 'DDL(GetComics)',
            'Size': '100',
        }]


@pytest.mark.unit
def test_ddl_rss_cache_skips_a_release_already_exhausted_for_series(monkeypatch):
    monkeypatch.setattr(
        rsscheck.db, 'DBConnection', lambda: _Database(exhausted=True)
    )

    assert rsscheck.ddl_dbsearch(
        'Example', '1', comicid='comic', nzbprov='DDL(GetComics)'
    ) == 'no results'


@pytest.mark.unit
def test_ddl_rss_cache_keeps_a_fresh_release(monkeypatch):
    monkeypatch.setattr(
        rsscheck.db, 'DBConnection', lambda: _Database(exhausted=False)
    )

    result = rsscheck.ddl_dbsearch(
        'Example', '1', comicid='comic', nzbprov='DDL(GetComics)'
    )

    assert result['entries'][0]['link'] == '123'
