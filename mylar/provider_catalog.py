# -*- coding: utf-8 -*-
"""Persistent, low-request discovery catalogs for external providers."""

import datetime
import re
import threading
import unicodedata
import urllib.parse

from bs4 import BeautifulSoup

from mylar import db, logger


GETCOMICS_PROVIDER = 'DDL(GetComics)'
GETCOMICS_CATALOG_TTL = 6 * 60 * 60
GETCOMICS_CATALOG_PAGES = 3

_CATALOG_REFRESH_LOCK = threading.Lock()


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


def parse_getcomics_catalog(page_html, base_url='https://getcomics.org'):
    """Return canonical release links from GetComics' All Comic List page."""
    soup = BeautifulSoup(page_html, 'html.parser')
    expected_host = urllib.parse.urlparse(base_url).netloc.lower()
    entries = []
    seen = set()
    for anchor in soup.find_all('a', href=True):
        title = ' '.join(anchor.get_text(' ', strip=True).split())
        if not title or not (
            re.search(r'\((?:19|20)\d{2}\)', title)
            or re.search(r'\b(?:19|20)\d{2}[.\-]\d{2}[.\-]\d{2}\s+Weekly\s+Pack\b', title, re.I)
        ):
            continue
        url = urllib.parse.urljoin(base_url.rstrip('/') + '/', anchor['href'])
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ('http', 'https') or parsed.netloc.lower() != expected_host:
            continue
        path_parts = [part for part in parsed.path.split('/') if part]
        if len(path_parts) < 2 or path_parts[0] in (
            'category', 'tag', 'author', 'sitemap', 'page', 'wp-content'
        ):
            continue
        canonical_url = urllib.parse.urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path.rstrip('/') + '/', '', '', '')
        )
        if canonical_url in seen:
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
        })
    return entries


def _state(database):
    return database.selectone(
        'SELECT * FROM provider_catalog_state WHERE provider=?',
        [GETCOMICS_PROVIDER],
    ).fetchone()


def _state_is_fresh(state, now, ttl_seconds):
    if not state or not state['last_success']:
        return False
    try:
        refreshed = datetime.datetime.fromisoformat(state['last_success'])
    except (TypeError, ValueError):
        return False
    if refreshed.tzinfo is None:
        refreshed = refreshed.replace(tzinfo=datetime.timezone.utc)
    return (now - refreshed).total_seconds() < ttl_seconds


def refresh_getcomics(
    session,
    base_url='https://getcomics.org',
    max_pages=GETCOMICS_CATALOG_PAGES,
    ttl_seconds=GETCOMICS_CATALOG_TTL,
    database=None,
    now=None,
    force=False,
):
    """Refresh the persistent catalog, retaining stale rows on any failure."""
    database = database or db.DBConnection()
    now = now or _utcnow()
    state = _state(database)
    if not force and _state_is_fresh(state, now, ttl_seconds):
        return {
            'status': 'fresh',
            'entries': int(state['entry_count'] or 0),
            'pages': 0,
        }

    if not _CATALOG_REFRESH_LOCK.acquire(blocking=False):
        return {'status': 'running', 'entries': 0, 'pages': 0}

    attempted_at = _isoformat(now)
    try:
        collected = {}
        pages = 0
        for page_number in range(1, max(1, int(max_pages)) + 1):
            response = session.get(
                base_url.rstrip('/') + '/sitemap/',
                params={} if page_number == 1 else {'lcp_page0': page_number},
                verify=True,
                timeout=(30, 30),
            )
            response.raise_for_status()
            page_entries = parse_getcomics_catalog(response.text, base_url)
            if not page_entries:
                break
            pages += 1
            before = len(collected)
            collected.update(
                (entry['source_url'], entry) for entry in page_entries
            )
            if len(collected) == before:
                break

        if not collected:
            raise ValueError('GetComics All Comic List returned no release entries')

        refreshed_at = _isoformat(now)
        rows = [
            (
                entry['provider'],
                entry['source_url'],
                entry['title'],
                entry['normalized_title'],
                entry['published_date'],
                entry['category'],
                refreshed_at,
            )
            for entry in collected.values()
        ]
        database.action(
            'INSERT INTO provider_catalog('
            'provider, source_url, title, normalized_title, published_date, '
            'category, refreshed_at) VALUES (?, ?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(provider, source_url) DO UPDATE SET '
            'title=excluded.title, normalized_title=excluded.normalized_title, '
            'published_date=excluded.published_date, category=excluded.category, '
            'refreshed_at=excluded.refreshed_at',
            rows,
            executemany=True,
        )
        database.upsert(
            'provider_catalog_state',
            {
                'last_attempt': attempted_at,
                'last_success': refreshed_at,
                'entry_count': len(rows),
                'status': 'ready',
                'error': None,
            },
            {'provider': GETCOMICS_PROVIDER},
        )
        logger.info(
            '[DDL-PROVIDER-CATALOG] Cached %s GetComics releases from %s page(s).',
            len(rows),
            pages,
        )
        return {'status': 'refreshed', 'entries': len(rows), 'pages': pages}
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
        return {'status': 'failed', 'entries': 0, 'pages': 0, 'error': str(error)}
    finally:
        _CATALOG_REFRESH_LOCK.release()


def get_getcomics_candidates(year=None, database=None, limit=5000):
    """Return cached candidates without making a provider request."""
    database = database or db.DBConnection()
    query = (
        'SELECT source_url, title, normalized_title, published_date, category '
        'FROM provider_catalog WHERE provider=?'
    )
    args = [GETCOMICS_PROVIDER]
    if re.fullmatch(r'(?:19|20)\d{2}', str(year or '')):
        query += ' AND normalized_title LIKE ?'
        args.append('%%%s%%' % year)
    query += ' ORDER BY COALESCE(published_date, refreshed_at) DESC LIMIT ?'
    args.append(int(limit))
    return database.select(query, args)
