import datetime

import pytest

from mylar import provider_catalog


class _Cursor:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Database:
    def __init__(self, state=None, catalog=None, sources=None):
        self.state = state
        self.catalog = dict(catalog or {})
        self.sources = dict(sources or {})
        self.rows = []

    def selectone(self, query, args=None):
        if 'provider_catalog_state' in query:
            return _Cursor(self.state)
        if 'COUNT(*) AS total' in query:
            return _Cursor({'total': len(self.catalog)})
        raise AssertionError(query)

    def select(self, query, args=None):
        if 'provider_catalog_sources' in query:
            return list(self.sources.values())
        raise AssertionError(query)

    def action(self, query, args=None, executemany=False):
        assert 'INSERT INTO provider_catalog' in query
        assert executemany is True
        for row in args:
            self.rows.append(row)
            existing = self.catalog.get(row[1])
            if existing and existing[8] == 'html' and row[8] == 'sitemap_slug':
                row = (
                    row[0], row[1], existing[2], existing[3], row[4], row[5],
                    row[6], row[7] or existing[7], existing[8],
                )
            self.catalog[row[1]] = row

    def upsert(self, table, values, keys):
        if table == 'provider_catalog_state':
            current = dict(self.state or {})
            current.update(keys)
            current.update(values)
            self.state = current
            return
        if table == 'provider_catalog_sources':
            current = dict(self.sources.get(keys['source_url']) or {})
            current.update(keys)
            current.update(values)
            self.sources[keys['source_url']] = current
            return
        raise AssertionError(table)


class _Response:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


def test_year_lookup_keeps_legacy_catalog_entries_without_embedded_year():
    seen = {}

    class Database:
        def select(self, query, args):
            seen.update(query=query, args=args)
            return [{'source_url': 'https://getcomics.org/marvel/example-1-5/'}]

    rows = provider_catalog.get_getcomics_candidates(
        '2014', database=Database(), limit=25
    )

    assert rows[0]['source_url'].endswith('/example-1-5/')
    assert "normalized_title NOT GLOB '*19[0-9][0-9]*'" in seen['query']
    assert "normalized_title NOT GLOB '*20[0-9][0-9]*'" in seen['query']
    assert seen['args'] == [
        provider_catalog.GETCOMICS_PROVIDER, '%2014%', '2014', 25
    ]


def test_series_lookup_is_not_filtered_by_individual_issue_year():
    seen = {}

    class Database:
        def select(self, query, args):
            seen.update(query=query, args=args)
            return [{
                'source_url': (
                    'https://getcomics.org/other-comics/'
                    'chew-1-60-tpb-vol-1-11-extras-2009-2017/'
                )
            }]

    rows = provider_catalog.get_getcomics_series_candidates(
        'Chew', database=Database(), limit=25
    )

    assert rows[0]['source_url'].endswith(
        '/chew-1-60-tpb-vol-1-11-extras-2009-2017/'
    )
    assert 'normalized_title LIKE ?' in seen['query']
    assert seen['args'] == [
        provider_catalog.GETCOMICS_PROVIDER, 'chew', 'chew %', 25
    ]


class _Session:
    def __init__(self, responses):
        self.responses = {key: list(value) for key, value in responses.items()}
        self.calls = []

    def get(self, url, **kwargs):
        params = kwargs.get('params') or {}
        key = (url, tuple(sorted(params.items())))
        self.calls.append(key)
        if key not in self.responses or not self.responses[key]:
            raise AssertionError('unexpected request: %r' % (key,))
        value = self.responses[key].pop(0)
        if isinstance(value, Exception):
            raise value
        return _Response(value)


def _index(*sources):
    return '''<?xml version="1.0"?>
    <sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">%s
    <sitemap><loc>https://getcomics.org/category-sitemap.xml</loc></sitemap>
    </sitemapindex>''' % ''.join(
        '<sitemap><loc>%s</loc><lastmod>%s</lastmod></sitemap>' % source
        for source in sources
    )


def _post_sitemap(*entries):
    return '''<?xml version="1.0"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">%s</urlset>''' % ''.join(
        '<url><loc>%s</loc><lastmod>%s</lastmod></url>' % entry
        for entry in entries
    )


def _recent_page(url, title, date='August 7, 2026'):
    return '<ul><li><a href="%s">%s</a> %s</li></ul>' % (url, title, date)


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
    assert entries[0]['title_source'] == 'html'


@pytest.mark.unit
def test_sitemap_index_keeps_only_post_shards_and_forces_https():
    sources = provider_catalog.parse_getcomics_sitemap_index(
        _index(
            ('http://getcomics.org/post-sitemap.xml', '2026-08-07T12:00:00+00:00'),
            ('http://getcomics.org/post-sitemap73.xml', '2026-08-07T12:00:00+00:00'),
        )
    )

    assert sources == [
        {
            'source_url': 'https://getcomics.org/post-sitemap.xml',
            'last_modified': '2026-08-07T12:00:00+00:00',
        },
        {
            'source_url': 'https://getcomics.org/post-sitemap73.xml',
            'last_modified': '2026-08-07T12:00:00+00:00',
        },
    ]


@pytest.mark.unit
def test_post_sitemap_builds_matcher_friendly_release_candidates():
    source = 'https://getcomics.org/post-sitemap73.xml'
    entries = provider_catalog.parse_getcomics_post_sitemap(
        _post_sitemap(
            ('https://getcomics.org/', '2026-08-07T12:00:00+00:00'),
            (
                'https://getcomics.org/news/site-update-2026/',
                '2026-08-07T12:00:00+00:00',
            ),
            (
                'https://getcomics.org/dc/superman-2026-annual-year-one-thousand-1-2026/',
                '2026-07-31T12:00:00+00:00',
            ),
        ),
        source,
    )

    assert entries == [{
        'provider': provider_catalog.GETCOMICS_PROVIDER,
        'source_url': 'https://getcomics.org/dc/superman-2026-annual-year-one-thousand-1-2026/',
        'title': 'superman 2026 annual year one thousand #1 (2026)',
        'normalized_title': 'superman 2026 annual year one thousand 1 2026',
        'published_date': '2026-07-31',
        'category': 'dc',
        'source_sitemap': source,
        'title_source': 'sitemap_slug',
    }]


@pytest.mark.unit
def test_complete_bootstrap_persists_all_shards_and_recent_exact_titles():
    source_one = 'https://getcomics.org/post-sitemap.xml'
    source_two = 'https://getcomics.org/post-sitemap2.xml'
    release_one = 'https://getcomics.org/dc/absolute-batman-21-2026/'
    release_two = 'https://getcomics.org/marvel/amazing-spider-man-31-2026/'
    index = _index(
        (source_one, '2026-08-07T12:00:00+00:00'),
        (source_two, '2026-08-06T12:00:00+00:00'),
    )
    session = _Session({
        ('https://getcomics.org/sitemap_index.xml', ()): [index],
        (source_one, ()): [_post_sitemap((release_one, '2026-08-07T12:00:00+00:00'))],
        (source_two, ()): [_post_sitemap((release_two, '2026-08-06T12:00:00+00:00'))],
        ('https://getcomics.org/sitemap/', ()): [
            _recent_page(release_one, 'Absolute Batman #21 (2026)')
        ],
    })
    database = _Database()
    now = datetime.datetime(2026, 8, 7, tzinfo=datetime.timezone.utc)

    result = provider_catalog.refresh_getcomics(
        session,
        max_sources=None,
        recent_pages=1,
        request_delay=0,
        database=database,
        now=now,
    )

    assert result == {
        'status': 'ready',
        'entries': 2,
        'sources': 2,
        'completed_sources': 2,
        'total_sources': 2,
        'errors': 0,
    }
    assert database.state['status'] == 'ready'
    assert database.state['last_full_success'] == now.isoformat()
    assert database.catalog[release_one][2] == 'Absolute Batman #21 (2026)'
    assert database.catalog[release_one][8] == 'html'


@pytest.mark.unit
def test_incomplete_bootstrap_resumes_even_inside_normal_ttl():
    sources = [
        ('https://getcomics.org/post-sitemap%s.xml' % number, '2026-08-0%sT12:00:00+00:00' % number)
        for number in (1, 2, 3)
    ]
    index = _index(*sources)
    recent_url = 'https://getcomics.org/dc/recent-1-2026/'
    database = _Database()
    now = datetime.datetime(2026, 8, 7, tzinfo=datetime.timezone.utc)

    def session_for(source):
        release = 'https://getcomics.org/dc/release-%s-2026/' % source[0][-5]
        return _Session({
            ('https://getcomics.org/sitemap_index.xml', ()): [index],
            (source[0], ()): [_post_sitemap((release, source[1]))],
            ('https://getcomics.org/sitemap/', ()): [
                _recent_page(recent_url, 'Recent #1 (2026)')
            ],
        })

    first = provider_catalog.refresh_getcomics(
        session_for(sources[2]),
        max_sources=1,
        recent_pages=1,
        request_delay=0,
        database=database,
        now=now,
    )
    second = provider_catalog.refresh_getcomics(
        session_for(sources[1]),
        max_sources=1,
        recent_pages=1,
        request_delay=0,
        database=database,
        now=now + datetime.timedelta(minutes=30),
    )

    assert first['status'] == 'backfilling'
    assert first['completed_sources'] == 1
    assert second['status'] == 'backfilling'
    assert second['completed_sources'] == 2


@pytest.mark.unit
def test_ready_catalog_uses_ttl_without_provider_requests():
    now = datetime.datetime(2026, 8, 7, tzinfo=datetime.timezone.utc)
    database = _Database(state={
        'provider': provider_catalog.GETCOMICS_PROVIDER,
        'last_success': now.isoformat(),
        'last_full_success': now.isoformat(),
        'entry_count': 72000,
        'source_count': 73,
        'completed_sources': 73,
        'status': 'ready',
        'error': None,
    })
    session = _Session({})

    result = provider_catalog.refresh_getcomics(
        session,
        database=database,
        now=now + datetime.timedelta(hours=1),
    )

    assert result == {
        'status': 'fresh',
        'entries': 72000,
        'sources': 0,
        'completed_sources': 73,
        'total_sources': 73,
    }
    assert session.calls == []


@pytest.mark.unit
def test_legacy_bounded_catalog_is_not_mistaken_for_complete_coverage():
    now = datetime.datetime(2026, 8, 7, tzinfo=datetime.timezone.utc)
    state = {
        'last_success': now.isoformat(),
        'last_full_success': None,
        'source_count': 0,
        'completed_sources': 0,
        'status': 'ready',
    }

    assert provider_catalog._state_is_fresh(state, now, 6 * 60 * 60) is False


@pytest.mark.unit
def test_catalog_refresh_failure_retains_stale_rows():
    now = datetime.datetime(2026, 8, 7, tzinfo=datetime.timezone.utc)
    existing_url = 'https://getcomics.org/dc/existing-1-2025/'
    database = _Database(
        state={
            'provider': provider_catalog.GETCOMICS_PROVIDER,
            'last_success': '2026-08-06T00:00:00+00:00',
            'last_full_success': '2026-08-06T00:00:00+00:00',
            'entry_count': 1,
            'source_count': 1,
            'completed_sources': 1,
            'status': 'ready',
        },
        catalog={existing_url: ('row',)},
    )
    session = _Session({
        ('https://getcomics.org/sitemap_index.xml', ()): [
            RuntimeError('provider unavailable')
        ],
    })

    result = provider_catalog.refresh_getcomics(
        session,
        database=database,
        now=now,
        force=True,
    )

    assert result['status'] == 'failed'
    assert result['entries'] == 1
    assert list(database.catalog) == [existing_url]
    assert database.state['status'] == 'stale'
    assert database.state['last_success'] == '2026-08-06T00:00:00+00:00'
