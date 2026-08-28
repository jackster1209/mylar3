# -*- coding: utf-8 -*-
"""Persistent, low-request discovery catalogs for external providers."""

import datetime
import re
import threading
import time
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup

from mylar import db, logger, quality_discovery


GETCOMICS_PROVIDER = 'DDL(GetComics)'
GETCOMICS_CATALOG_TTL = 6 * 60 * 60
GETCOMICS_SITEMAP_BATCH = 20
GETCOMICS_RECENT_PAGES = 3
GETCOMICS_MAX_SITEMAPS = 200
GETCOMICS_MAX_ENTRIES_PER_SITEMAP = 2000
GETCOMICS_REQUEST_DELAY = 0.15
GETCOMICS_RELEASE_CATEGORIES = frozenset(('dc', 'marvel', 'other-comics'))

_CATALOG_REFRESH_LOCK = threading.Lock()
_SITEMAP_NS = {'sm': 'http://www.sitemaps.org/schemas/sitemap/0.9'}


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _isoformat(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc).isoformat()


def _catalog_normalize(value):
    normalized = unicodedata.normalize('NFKD', str(value or ''))
    normalized = normalized.encode('ascii', 'ignore').decode('ascii')
    normalized = normalized.replace('&', ' and ')
    return ' '.join(re.findall(r'[a-z0-9]+', normalized.lower()))


def _published_date(item):
    text = item.get_text(' ', strip=True)
    match = re.search(
        r'\b(January|February|March|April|May|June|July|August|September|'
        r'October|November|December)\s+(\d{1,2}),\s+((?:19|20)\d{2})\b',
        text,
        re.IGNORECASE,
    )
    if match is None:
        return None
    try:
        parsed = datetime.datetime.strptime(match.group(0), '%B %d, %Y')
    except ValueError:
        return None
    return parsed.date().isoformat()


def _canonical_provider_url(value, base_url):
    url = urllib.parse.urljoin(base_url.rstrip('/') + '/', str(value or ''))
    parsed = urllib.parse.urlparse(url)
    expected_host = urllib.parse.urlparse(base_url).netloc.lower()
    if parsed.scheme not in ('http', 'https') or parsed.netloc.lower() != expected_host:
        return None
    path = parsed.path.rstrip('/')
    if not path.lower().endswith('.xml'):
        path += '/'
    return urllib.parse.urlunparse(
        ('https', parsed.netloc.lower(), path, '', '', '')
    )


def _release_path_parts(url):
    parsed = urllib.parse.urlparse(url)
    path_parts = [part for part in parsed.path.split('/') if part]
    if len(path_parts) < 2 or path_parts[0] not in GETCOMICS_RELEASE_CATEGORIES:
        return None
    return path_parts


def _title_from_release_url(url):
    """Build a matcher-friendly fallback title from a canonical post slug."""
    path_parts = _release_path_parts(url)
    if not path_parts:
        return None
    slug = urllib.parse.unquote(path_parts[-1]).strip('-')
    words = [word for word in slug.split('-') if word]
    if not words:
        return None

    year = words[-1] if re.fullmatch(r'(?:19|20)\d{2}', words[-1]) else None
    body = words[:-1] if year else words[:]
    if year and body and re.fullmatch(r'\d+(?:\.\d+)?', body[-1]):
        body[-1] = '#' + body[-1]
    title = ' '.join(body).strip()
    if year:
        title = '%s (%s)' % (title, year)
    return title


def parse_getcomics_catalog(page_html, base_url='https://getcomics.org'):
    """Return canonical release links from GetComics' All Comic List page."""
    soup = BeautifulSoup(page_html, 'html.parser')
    entries = []
    seen = set()
    for anchor in soup.find_all('a', href=True):
        title = ' '.join(anchor.get_text(' ', strip=True).split())
        if not title or not (
            re.search(r'\((?:19|20)\d{2}\)', title)
            or re.search(r'\b(?:19|20)\d{2}[.\-]\d{2}[.\-]\d{2}\s+Weekly\s+Pack\b', title, re.I)
        ):
            continue
        canonical_url = _canonical_provider_url(anchor['href'], base_url)
        path_parts = _release_path_parts(canonical_url) if canonical_url else None
        if not path_parts or canonical_url in seen:
            continue
        seen.add(canonical_url)
        item = anchor.find_parent('li') or anchor.parent
        entries.append({
            'provider': GETCOMICS_PROVIDER,
            'source_url': canonical_url,
            'title': title,
            'normalized_title': _catalog_normalize(title),
            'published_date': _published_date(item),
            'category': path_parts[0],
            'source_sitemap': None,
            'title_source': 'html',
        })
    return entries


def parse_getcomics_sitemap_index(index_xml, base_url='https://getcomics.org'):
    """Return ordered Yoast post-sitemap shards and their change markers."""
    root = ET.fromstring(index_xml)
    sources = []
    seen = set()
    for sitemap in root.findall('sm:sitemap', _SITEMAP_NS):
        loc = sitemap.findtext('sm:loc', default='', namespaces=_SITEMAP_NS)
        canonical_url = _canonical_provider_url(loc, base_url)
        if not canonical_url:
            continue
        basename = urllib.parse.urlparse(canonical_url).path.rstrip('/').split('/')[-1]
        if not re.fullmatch(r'post-sitemap\d*\.xml', basename):
            continue
        if canonical_url in seen:
            continue
        seen.add(canonical_url)
        sources.append({
            'source_url': canonical_url,
            'last_modified': sitemap.findtext(
                'sm:lastmod', default=None, namespaces=_SITEMAP_NS
            ),
        })
    if not sources:
        raise ValueError('GetComics sitemap index returned no post sitemaps')
    if len(sources) > GETCOMICS_MAX_SITEMAPS:
        raise ValueError(
            'GetComics sitemap index exceeded safety limit (%s > %s)'
            % (len(sources), GETCOMICS_MAX_SITEMAPS)
        )
    return sources


def parse_getcomics_post_sitemap(
    sitemap_xml,
    source_sitemap,
    base_url='https://getcomics.org',
):
    """Parse one Yoast post-sitemap shard into catalog candidates."""
    root = ET.fromstring(sitemap_xml)
    entries = []
    seen = set()
    for item in root.findall('sm:url', _SITEMAP_NS):
        loc = item.findtext('sm:loc', default='', namespaces=_SITEMAP_NS)
        canonical_url = _canonical_provider_url(loc, base_url)
        path_parts = _release_path_parts(canonical_url) if canonical_url else None
        if not path_parts or canonical_url in seen:
            continue
        title = _title_from_release_url(canonical_url)
        if not title:
            continue
        seen.add(canonical_url)
        last_modified = item.findtext(
            'sm:lastmod', default=None, namespaces=_SITEMAP_NS
        )
        entries.append({
            'provider': GETCOMICS_PROVIDER,
            'source_url': canonical_url,
            'title': title,
            'normalized_title': _catalog_normalize(title),
            'published_date': str(last_modified or '')[:10] or None,
            'category': path_parts[0],
            'source_sitemap': source_sitemap,
            'title_source': 'sitemap_slug',
        })
        if len(entries) > GETCOMICS_MAX_ENTRIES_PER_SITEMAP:
            raise ValueError(
                'GetComics post sitemap exceeded safety limit (%s)'
                % GETCOMICS_MAX_ENTRIES_PER_SITEMAP
            )
    if not entries:
        raise ValueError('GetComics post sitemap returned no release entries')
    return entries


def _state(database):
    return database.selectone(
        'SELECT * FROM provider_catalog_state WHERE provider=?',
        [GETCOMICS_PROVIDER],
    ).fetchone()


def _state_is_fresh(state, now, ttl_seconds):
    if (
        not state
        or state['status'] != 'ready'
        or not state['last_success']
        or not state['last_full_success']
        or int(state['source_count'] or 0) < 1
        or int(state['completed_sources'] or 0) != int(state['source_count'] or 0)
    ):
        return False
    try:
        refreshed = datetime.datetime.fromisoformat(state['last_success'])
    except (TypeError, ValueError):
        return False
    if refreshed.tzinfo is None:
        refreshed = refreshed.replace(tzinfo=datetime.timezone.utc)
    return (now - refreshed).total_seconds() < ttl_seconds


def _known_sources(database):
    return {
        row['source_url']: row
        for row in database.select(
            'SELECT source_url, last_modified, status, entry_count '
            'FROM provider_catalog_sources WHERE provider=?',
            [GETCOMICS_PROVIDER],
        )
    }


def _catalog_entry_count(database):
    row = database.selectone(
        'SELECT COUNT(*) AS total FROM provider_catalog WHERE provider=?',
        [GETCOMICS_PROVIDER],
    ).fetchone()
    return int(row['total'] if row else 0)


def _write_entries(database, entries, refreshed_at):
    if not entries:
        return
    rows = [
        (
            entry['provider'],
            entry['source_url'],
            entry['title'],
            entry['normalized_title'],
            entry['published_date'],
            entry['category'],
            refreshed_at,
            entry.get('source_sitemap'),
            entry.get('title_source') or 'sitemap_slug',
        )
        for entry in entries
    ]
    database.action(
        'INSERT INTO provider_catalog('
        'provider, source_url, title, normalized_title, published_date, '
        'category, refreshed_at, source_sitemap, title_source) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) '
        'ON CONFLICT(provider, source_url) DO UPDATE SET '
        "title=CASE WHEN provider_catalog.title_source='html' "
        "AND excluded.title_source='sitemap_slug' THEN provider_catalog.title "
        'ELSE excluded.title END, '
        "normalized_title=CASE WHEN provider_catalog.title_source='html' "
        "AND excluded.title_source='sitemap_slug' "
        'THEN provider_catalog.normalized_title ELSE excluded.normalized_title END, '
        'published_date=COALESCE(excluded.published_date, provider_catalog.published_date), '
        'category=excluded.category, refreshed_at=excluded.refreshed_at, '
        'source_sitemap=COALESCE(excluded.source_sitemap, provider_catalog.source_sitemap), '
        "title_source=CASE WHEN excluded.title_source='html' THEN 'html' "
        'ELSE provider_catalog.title_source END',
        rows,
        executemany=True,
    )


def _fetch(session, url, params=None):
    response = session.get(
        url,
        params=params or {},
        verify=True,
        timeout=(30, 60),
    )
    response.raise_for_status()
    return response.text


def _refresh_recent_titles(
    session,
    database,
    base_url,
    refreshed_at,
    recent_pages,
    request_delay,
):
    written = 0
    for page_number in range(1, max(1, int(recent_pages)) + 1):
        page_html = _fetch(
            session,
            base_url.rstrip('/') + '/sitemap/',
            {} if page_number == 1 else {'lcp_page0': page_number},
        )
        entries = parse_getcomics_catalog(page_html, base_url)
        if not entries:
            raise ValueError(
                'GetComics recent title page %s returned no release entries'
                % page_number
            )
        _write_entries(database, entries, refreshed_at)
        written += len(entries)
        if request_delay and page_number < recent_pages:
            time.sleep(request_delay)
    return written


def refresh_getcomics(
    session,
    base_url='https://getcomics.org',
    max_sources=GETCOMICS_SITEMAP_BATCH,
    recent_pages=GETCOMICS_RECENT_PAGES,
    ttl_seconds=GETCOMICS_CATALOG_TTL,
    request_delay=GETCOMICS_REQUEST_DELAY,
    database=None,
    now=None,
    force=False,
):
    """Refresh a resumable complete catalog while retaining stale data."""
    database = database or db.DBConnection()
    now = now or _utcnow()
    state = _state(database)
    if not force and _state_is_fresh(state, now, ttl_seconds):
        return {
            'status': 'fresh',
            'entries': int(state['entry_count'] or 0),
            'sources': 0,
            'completed_sources': int(state['completed_sources'] or 0),
            'total_sources': int(state['source_count'] or 0),
        }

    if not _CATALOG_REFRESH_LOCK.acquire(blocking=False):
        return {'status': 'running', 'entries': 0, 'sources': 0}

    attempted_at = _isoformat(now)
    processed_sources = 0
    errors = []
    try:
        index_xml = _fetch(
            session,
            base_url.rstrip('/') + '/sitemap_index.xml',
        )
        sources = parse_getcomics_sitemap_index(index_xml, base_url)
        known = _known_sources(database)
        pending = [
            source for source in sources
            if source['source_url'] not in known
            or known[source['source_url']]['status'] != 'ready'
            or known[source['source_url']]['last_modified'] != source['last_modified']
        ]
        # Newest shards make an incomplete bootstrap immediately useful.
        pending.sort(key=lambda source: source['last_modified'] or '', reverse=True)
        if max_sources is not None:
            pending = pending[:max(1, int(max_sources))]

        refreshed_at = _isoformat(now)
        for position, source in enumerate(pending):
            try:
                sitemap_xml = _fetch(session, source['source_url'])
                entries = parse_getcomics_post_sitemap(
                    sitemap_xml,
                    source['source_url'],
                    base_url,
                )
                _write_entries(database, entries, refreshed_at)
                database.upsert(
                    'provider_catalog_sources',
                    {
                        'last_modified': source['last_modified'],
                        'refreshed_at': refreshed_at,
                        'entry_count': len(entries),
                        'status': 'ready',
                        'error': None,
                    },
                    {
                        'provider': GETCOMICS_PROVIDER,
                        'source_url': source['source_url'],
                    },
                )
                known[source['source_url']] = {
                    'source_url': source['source_url'],
                    'last_modified': source['last_modified'],
                    'status': 'ready',
                    'entry_count': len(entries),
                }
                processed_sources += 1
            except Exception as error:
                errors.append('%s: %s' % (source['source_url'], error))
                database.upsert(
                    'provider_catalog_sources',
                    {
                        'last_modified': source['last_modified'],
                        'refreshed_at': attempted_at,
                        'status': 'failed',
                        'error': str(error)[:500],
                    },
                    {
                        'provider': GETCOMICS_PROVIDER,
                        'source_url': source['source_url'],
                    },
                )
            if request_delay and position < len(pending) - 1:
                time.sleep(request_delay)

        recent_error = None
        recent_written = 0
        try:
            recent_written = _refresh_recent_titles(
                session,
                database,
                base_url,
                refreshed_at,
                recent_pages,
                request_delay,
            )
        except Exception as error:
            recent_error = str(error)
            errors.append('recent titles: %s' % error)

        current = {
            source['source_url']: source for source in sources
        }
        completed_sources = sum(
            1 for source_url, source in current.items()
            if source_url in known
            and known[source_url]['status'] == 'ready'
            and known[source_url]['last_modified'] == source['last_modified']
        )
        complete = completed_sources == len(sources)
        entry_count = _catalog_entry_count(database)
        status = 'ready' if complete and not errors else 'backfilling'
        if errors and processed_sources == 0 and state and state['last_success']:
            status = 'stale'
        last_full_success = refreshed_at if complete and not errors else (
            state['last_full_success'] if state else None
        )
        database.upsert(
            'provider_catalog_state',
            {
                'last_attempt': attempted_at,
                'last_success': refreshed_at if processed_sources or not pending else (
                    state['last_success'] if state else None
                ),
                'last_full_success': last_full_success,
                'entry_count': entry_count,
                'source_count': len(sources),
                'completed_sources': completed_sources,
                'status': status,
                'error': '; '.join(errors)[:500] if errors else recent_error,
            },
            {'provider': GETCOMICS_PROVIDER},
        )
        if processed_sources or recent_written:
            try:
                quality_discovery.invalidate(
                    database, 'GetComics provider catalog refreshed'
                )
            except Exception as error:
                # Provider catalog adapters used by tests and maintenance
                # tools can intentionally expose only provider tables.
                logger.fdebug(
                    '[DDL-PROVIDER-CATALOG] Quality discovery invalidation '
                    'was unavailable: %s', error,
                )
        logger.info(
            '[DDL-PROVIDER-CATALOG] Catalog %s: %s releases, processed %s '
            'changed shard(s), coverage %s/%s.',
            status,
            entry_count,
            processed_sources,
            completed_sources,
            len(sources),
        )
        return {
            'status': status,
            'entries': entry_count,
            'sources': processed_sources,
            'completed_sources': completed_sources,
            'total_sources': len(sources),
            'errors': len(errors),
        }
    except Exception as error:
        database.upsert(
            'provider_catalog_state',
            {
                'last_attempt': attempted_at,
                'status': 'stale' if state and state['last_success'] else 'failed',
                'error': str(error)[:500],
            },
            {'provider': GETCOMICS_PROVIDER},
        )
        logger.warn(
            '[DDL-PROVIDER-CATALOG] Refresh failed; retaining cached releases: %s',
            error,
        )
        return {
            'status': 'failed',
            'entries': _catalog_entry_count(database),
            'sources': processed_sources,
            'error': str(error),
        }
    finally:
        _CATALOG_REFRESH_LOCK.release()


def get_getcomics_candidates(year=None, database=None, limit=10000):
    """Return cached candidates without making a provider request."""
    database = database or db.DBConnection()
    query = (
        'SELECT source_url, title, normalized_title, published_date, category '
        'FROM provider_catalog WHERE provider=?'
    )
    args = [GETCOMICS_PROVIDER]
    if re.fullmatch(r'(?:19|20)\d{2}', str(year or '')):
        # Older sitemap-only entries can have no release year in either their
        # title or slug (for example ``amazing-spider-man-1-5``). Keep those
        # candidates in the bounded local match set; downstream identity
        # parsing still has to prove series and issue before the URL is used.
        query += (
            ' AND (normalized_title LIKE ? OR substr(published_date, 1, 4)=? '
            "OR (normalized_title NOT GLOB '*19[0-9][0-9]*' "
            "AND normalized_title NOT GLOB '*20[0-9][0-9]*'))"
        )
        args.extend(['%%%s%%' % year, str(year)])
    query += ' ORDER BY COALESCE(published_date, refreshed_at) DESC LIMIT ?'
    args.append(int(limit))
    return database.select(query, args)


def get_getcomics_series_candidates(series, database=None, limit=1000):
    """Return cached release pages whose title starts with an exact series.

    Collection pages commonly advertise a publication span instead of the
    requested issue's individual year.  A year-filtered catalog lookup can
    therefore hide an otherwise exact issue archive (for example a 2009-2017
    collection while searching for an issue dated 2015).  This lookup remains
    local and bounded; callers must still prove release identity and contents.
    """
    database = database or db.DBConnection()
    normalized = _catalog_normalize(series)
    if not normalized:
        return []
    return database.select(
        'SELECT source_url, title, normalized_title, published_date, category '
        'FROM provider_catalog WHERE provider=? '
        'AND (normalized_title=? OR normalized_title LIKE ?) '
        'ORDER BY COALESCE(published_date, refreshed_at) DESC LIMIT ?',
        [GETCOMICS_PROVIDER, normalized, normalized + ' %', int(limit)],
    )
