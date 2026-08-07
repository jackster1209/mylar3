import datetime

import pytest

from mylar import provider_catalog


class _Cursor:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Database:
    def __init__(self, state=None):
        self.state = state
        self.rows = []

    def selectone(self, query, args=None):
        return _Cursor(self.state)

    def action(self, query, args=None, executemany=False):
        assert 'INSERT INTO provider_catalog' in query
        assert executemany is True
        self.rows.extend(args)

    def upsert(self, table, values, keys):
        assert table == 'provider_catalog_state'
        current = dict(self.state or {})
        current.update(keys)
        current.update(values)
        self.state = current


class _Response:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


class _Session:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs.get('params')))
        return _Response(self.pages.pop(0))


@pytest.mark.unit
def test_getcomics_catalog_parser_keeps_only_canonical_release_links():
    entries = provider_catalog.parse_getcomics_catalog(
        '''
        <nav><a href="/dc/">DC Comics</a></nav>
        <ul>
          <li><a href="https://getcomics.org/dc/absolute-batman-21-2026/">
            Absolute Batman #21 (2026)
          </a> June 17, 2026</li>
          <li><a href="https://getcomics.org/dc/superman-2026-annual-1-2026/">
            Superman 2026 Annual #1 (2026)
          </a> July 31, 2026</li>
          <li><a href="https://ads.example/offer-2026/">Offer (2026)</a></li>
        </ul>
        '''
    )

    assert [entry['title'] for entry in entries] == [
        'Absolute Batman #21 (2026)',
        'Superman 2026 Annual #1 (2026)',
    ]
    assert entries[0]['published_date'] == '2026-06-17'
    assert entries[0]['category'] == 'dc'


@pytest.mark.unit
def test_catalog_refresh_is_paginated_persistent_and_ttl_guarded():
    page_one = '''
      <ul><li><a href="/dc/absolute-batman-21-2026/">
      Absolute Batman #21 (2026)</a> June 17, 2026</li></ul>
    '''
    page_two = '''
      <ul><li><a href="/marvel/amazing-spider-man-31-2026/">
      The Amazing Spider-Man #31 (2026)</a> June 17, 2026</li></ul>
    '''
    database = _Database()
    session = _Session([page_one, page_two])
    now = datetime.datetime(2026, 8, 7, tzinfo=datetime.timezone.utc)

    result = provider_catalog.refresh_getcomics(
        session,
        max_pages=2,
        database=database,
        now=now,
    )

    assert result == {'status': 'refreshed', 'entries': 2, 'pages': 2}
    assert len(database.rows) == 2
    assert session.calls[1][1] == {'lcp_page0': 2}
    assert database.state['status'] == 'ready'

    fresh_session = _Session([])
    fresh = provider_catalog.refresh_getcomics(
        fresh_session,
        max_pages=2,
        database=database,
        now=now + datetime.timedelta(hours=1),
    )
    assert fresh == {'status': 'fresh', 'entries': 2, 'pages': 0}
    assert fresh_session.calls == []


@pytest.mark.unit
def test_catalog_refresh_failure_retains_stale_rows():
    class FailingSession:
        def get(self, *args, **kwargs):
            raise RuntimeError('provider unavailable')

    database = _Database({
        'provider': provider_catalog.GETCOMICS_PROVIDER,
        'last_success': '2026-08-06T00:00:00+00:00',
        'entry_count': 400,
    })

    result = provider_catalog.refresh_getcomics(
        FailingSession(),
        database=database,
        now=datetime.datetime(2026, 8, 7, tzinfo=datetime.timezone.utc),
        force=True,
    )

    assert result['status'] == 'failed'
    assert database.rows == []
    assert database.state['status'] == 'stale'
    assert database.state['last_success'] == '2026-08-06T00:00:00+00:00'
