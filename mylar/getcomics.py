# -*- coding: utf-8 -*-
# This file is part of Mylar.
#
# Mylar is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# Mylar is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Mylar.  If not, see <http://www.gnu.org/licenses/>.


import requests
import urllib.parse
import os
import sys
import traceback
import errno
import re
import time
import datetime
import unicodedata
import hashlib
import shutil
import tempfile
from bs4 import BeautifulSoup
import requests
import zipfile
import json
from concurrent.futures import ThreadPoolExecutor
import mylar
from remotezip import RemoteZip
from operator import itemgetter
from mylar import (
    db,
    logger,
    helpers,
    search_filer,
    filechecker,
    provider_catalog,
    provider_transport,
)
from mylar.downloaders.jdownloader2 import JDownloader2
from mylar.release_identity import normalize_issue, normalize_series


_GETCOMICS_DASHES = str.maketrans({
    '\u2010': '-',
    '\u2011': '-',
    '\u2012': '-',
    '\u2013': '-',
    '\u2014': '-',
    '\u2212': '-',
})

_DIRECT_DOWNLOAD_SEGMENT_SIZE = 128 * 1024 * 1024
_DIRECT_DOWNLOAD_SEGMENT_ATTEMPTS = 4
_DIRECT_DOWNLOAD_CHUNK_SIZE = 64 * 1024
_DIRECT_DOWNLOAD_PROGRESS_WINDOW = 30
_DIRECT_DOWNLOAD_MIN_WINDOW_BYTES = 1024 * 1024
_DIRECT_DOWNLOAD_PARALLEL_SEGMENT_SIZE = 32 * 1024 * 1024
_GETCOMICS_RELEASE_HOSTS = frozenset((
    'getcomics.org', 'www.getcomics.org',
    'getcomics.info', 'www.getcomics.info',
))


class BoundedRangeRetry(Exception):
    """A resumable direct download exhausted its immediate reconnects."""


def _direct_download_parallel_workers():
    """Return the bounded GetComics CDN range concurrency for this process."""
    raw_count = os.environ.get('MYLAR_CDN_SEGMENTS', '2')
    try:
        return max(1, min(int(raw_count), 2))
    except (TypeError, ValueError):
        return 2


def _trusted_getcomics_release_url(value):
    """Accept only HTTPS release pages on GetComics' official hostnames."""
    try:
        parsed = urllib.parse.urlparse(str(value or ''))
    except (TypeError, ValueError):
        return False
    return bool(
        parsed.scheme == 'https'
        and parsed.netloc.lower() in _GETCOMICS_RELEASE_HOSTS
        and not parsed.username
        and not parsed.password
    )

GETCOMICS_LINK_TYPES = (
    'GC-Main',
    'GC-Mirror',
    'GC-Mega',
    'GC-Media',
    'GC-Pixel',
    'GC-RemoteZip',
    'GC-Terabox',
    'GC-Rootz',
    'GC-Viking',
    'GC-Datanodes',
    'GC-FileQ',
)

GETCOMICS_NATIVE_LINK_TYPES = frozenset((
    'GC-Main',
    'GC-Mirror',
    'GC-Mega',
    'GC-Media',
    'GC-Pixel',
    'GC-RemoteZip',
))

GETCOMICS_JD2_LINK_TYPES = frozenset(GETCOMICS_LINK_TYPES)

_GETCOMICS_SITE_LINK_TYPES = {
    'main server': 'GC-Main',
    'download now': 'GC-Main',
    'mirror download': 'GC-Mirror',
    'mega': 'GC-Mega',
    'mediafire': 'GC-Media',
    'pixeldrain': 'GC-Pixel',
    'remote zip member': 'GC-RemoteZip',
    'terabox': 'GC-Terabox',
    'rootz': 'GC-Rootz',
    'vikingfile': 'GC-Viking',
    'datanodes': 'GC-Datanodes',
    'fileq': 'GC-FileQ',
}


def canonical_link_type(link_type):
    """Normalize persisted aliases to the link types emitted today."""
    if link_type == 'GC_Mirror':
        return 'GC-Mirror'
    return link_type


def link_type_for_site(site):
    """Return the canonical queue link type for a release-page label."""
    return _GETCOMICS_SITE_LINK_TYPES.get(str(site).strip().lower())


def queueable_link_type(site, jd2_available=False):
    """Return whether a recognized host has a downloader in this process."""
    link_type = link_type_for_site(site)
    if native_link_type_available(link_type):
        return True
    return bool(jd2_available and link_type in GETCOMICS_JD2_LINK_TYPES)


def terabox_native_available():
    """Return whether the official CLI and persisted login are installed."""
    data_dir = getattr(mylar, 'DATA_DIR', None)
    config_home = os.environ.get('MYLAR_TERABOX_CONFIG_HOME')
    if not config_home and data_dir:
        config_home = os.path.join(data_dir, 'terabox-cli-home')
    if not config_home:
        return False
    config = os.path.join(config_home, 'terabox', 'config.json')
    return bool(shutil.which('terabox') and os.path.isfile(config))


def native_link_type_available(link_type):
    return bool(
        link_type in GETCOMICS_NATIVE_LINK_TYPES
        or (link_type == 'GC-Terabox' and terabox_native_available())
    )


def jdownloader_required(site):
    """Return whether a recognized release label has no native DDL route."""
    return (
        not queueable_link_type(site, jd2_available=False)
        and queueable_link_type(site, jd2_available=True)
    )


def jdownloader_fallback(site, link_type_failure=None):
    """Use JD2 only when the selected host has no native download route.

    ``link_type_failure`` records a previous candidate failure, not a failure
    of the newly selected candidate. Treating its mere presence as permission
    to hand native Mega or MediaFire links to JD2 skips untried native routes
    and can strand an otherwise healthy direct-download release.
    """
    return jdownloader_required(site)


def _native_terabox_quality_candidate(links, quality_upgrade=False):
    """Prefer the explicitly authorized TeraBox route for quality upgrades."""
    if not quality_upgrade or not terabox_native_available():
        return None
    for candidate in links or []:
        if link_type_for_site(candidate.get('site')) == 'GC-Terabox':
            return candidate
    return None


def _jd2_priority_key(site):
    link_type = link_type_for_site(site)
    if link_type in ('GC-Main', 'GC-Mirror'):
        return 'main'
    return {
        'GC-Mega': 'mega',
        'GC-Media': 'mediafire',
        'GC-Pixel': 'pixeldrain',
        'GC-Terabox': 'terabox',
        'GC-Rootz': 'rootz',
        'GC-Viking': 'vikingfile',
        'GC-Datanodes': 'datanodes',
        'GC-FileQ': 'fileq',
    }.get(link_type)


def _rate_limit_retry_after(response, default=120):
    """Return a bounded cooldown for a throttled HTTP response."""
    return provider_transport.retry_after(response, default=default)


def _iter_byte_ranges(start, total, segment_size=_DIRECT_DOWNLOAD_SEGMENT_SIZE):
    """Yield bounded HTTP ranges so long downloads periodically reconnect."""
    offset = start
    while offset < total:
        end = min(offset + segment_size, total) - 1
        yield offset, end
        offset = end + 1


def _write_bounded_range(
    session, link, headers, destination, range_start, range_end,
    max_attempts=_DIRECT_DOWNLOAD_SEGMENT_ATTEMPTS,
):
    """Write one HTTP byte range, resuming a truncated response in place."""
    cursor = int(range_start)
    failures = 0
    while cursor <= range_end:
        request_headers = dict(headers)
        request_headers['Range'] = 'bytes=%s-%s' % (cursor, range_end)
        written = 0
        advertised_end = range_end
        progress_started = time.monotonic()
        progress_bytes = 0
        try:
            provider_transport.wait(link)
            with session.get(
                link,
                verify=True,
                headers=request_headers,
                stream=True,
                timeout=(30, 30),
            ) as segment:
                if segment.status_code == 429:
                    provider_transport.defer(
                        getattr(segment, 'url', None) or link,
                        _rate_limit_retry_after(segment),
                    )
                    segment.raise_for_status()
                if 500 <= segment.status_code <= 599:
                    raise requests.exceptions.ConnectionError(
                        'Server returned HTTP %s for bounded range %s-%s'
                        % (segment.status_code, cursor, range_end)
                    )
                if segment.status_code != 206:
                    raise IOError(
                        'Server ignored bounded range %s-%s (HTTP %s)'
                        % (cursor, range_end, segment.status_code)
                    )
                content_range = segment.headers.get('Content-Range', '')
                match = re.match(
                    r'bytes\s+(\d+)-(\d+)/(?:\d+|\*)',
                    content_range,
                    re.I,
                )
                if match:
                    response_start = int(match.group(1))
                    advertised_end = int(match.group(2))
                    if (
                        response_start != cursor
                        or advertised_end < cursor
                        or advertised_end > range_end
                    ):
                        raise IOError(
                            'Server returned unexpected Content-Range %s for %s-%s'
                            % (content_range, cursor, range_end)
                        )
                for chunk in segment.iter_content(
                    chunk_size=_DIRECT_DOWNLOAD_CHUNK_SIZE
                ):
                    if chunk:
                        destination.write(chunk)
                        written += len(chunk)
                        progress_bytes += len(chunk)
                        progress_elapsed = time.monotonic() - progress_started
                        if progress_elapsed >= _DIRECT_DOWNLOAD_PROGRESS_WINDOW:
                            if progress_bytes < _DIRECT_DOWNLOAD_MIN_WINDOW_BYTES:
                                raise requests.exceptions.ReadTimeout(
                                    'bounded range made only %s bytes of progress '
                                    'in %.1f seconds'
                                    % (progress_bytes, progress_elapsed)
                                )
                            progress_started = time.monotonic()
                            progress_bytes = 0
        except requests.exceptions.HTTPError:
            raise
        except requests.exceptions.RequestException as error:
            cursor += written
            failures += 1
            if failures >= max(1, int(max_attempts)):
                raise BoundedRangeRetry(
                    'Bounded range %s-%s failed after %s attempts: %s'
                    % (range_start, range_end, failures, error)
                )
            logger.warn(
                '[DDL-RESUME] Range %s-%s was interrupted after %s bytes; '
                'retrying at byte %s (%s/%s).',
                range_start, range_end, written, cursor,
                failures + 1, max_attempts,
            )
            continue

        expected = advertised_end - cursor + 1
        if written == expected:
            cursor += written
            continue
        if written > expected:
            raise IOError(
                'Bounded range %s-%s exceeded advertised length: received %s bytes'
                % (cursor, advertised_end, written)
            )
        cursor += written
        failures += 1
        if failures >= max(1, int(max_attempts)) or written == 0:
            raise BoundedRangeRetry(
                'Incomplete bounded range %s-%s after %s attempts: '
                'received through byte %s'
                % (range_start, range_end, failures, cursor - 1)
            )
        logger.warn(
            '[DDL-RESUME] Range %s-%s ended early after %s bytes; '
            'retrying at byte %s (%s/%s).',
            range_start, range_end, written, cursor,
            failures + 1, max_attempts,
        )
    return cursor - int(range_start)


def _parallel_range_host(url):
    """Use bounded parallel reads only on the measured GetComics CDN."""
    host = str(urllib.parse.urlparse(str(url or '')).hostname or '').casefold()
    return host == 'comicfiles.ru' or host.endswith('.comicfiles.ru')


def _write_parallel_range_batches(
    session, link, headers, destination_path, start, total,
    workers=None,
    segment_size=_DIRECT_DOWNLOAD_PARALLEL_SEGMENT_SIZE,
):
    """Append range batches concurrently without creating sparse target data.

    Each range is first verified in a private temporary file. Only a complete
    batch is appended to the real partial, in byte order, so a worker failure
    or process restart leaves ``os.path.getsize`` as a trustworthy contiguous
    resume offset.
    """
    ranges = list(_iter_byte_ranges(start, total, segment_size))
    if workers is None:
        workers = _direct_download_parallel_workers()
    workers = max(1, int(workers))
    temp_root = os.path.dirname(destination_path) or None

    def fetch(specification):
        range_start, range_end, temp_path = specification
        try:
            with requests.Session() as worker_session:
                try:
                    worker_session.cookies.update(session.cookies)
                except (AttributeError, TypeError):
                    pass
                with open(temp_path, 'wb') as output:
                    written = _write_bounded_range(
                        worker_session,
                        link,
                        headers,
                        output,
                        range_start,
                        range_end,
                    )
            expected = range_end - range_start + 1
            if written != expected or os.path.getsize(temp_path) != expected:
                raise BoundedRangeRetry(
                    'Parallel range %s-%s produced %s of %s bytes'
                    % (range_start, range_end, written, expected)
                )
            return range_start, range_end, temp_path
        except Exception:
            try:
                os.remove(temp_path)
            except OSError:
                pass
            raise

    for offset in range(0, len(ranges), workers):
        batch = ranges[offset:offset + workers]
        specifications = []
        for range_start, range_end in batch:
            handle, temp_path = tempfile.mkstemp(
                prefix=os.path.basename(destination_path) + '.range-',
                suffix='.part',
                dir=temp_root,
            )
            os.close(handle)
            specifications.append((range_start, range_end, temp_path))
        try:
            with ThreadPoolExecutor(max_workers=len(batch)) as executor:
                futures = [
                    executor.submit(fetch, specification)
                    for specification in specifications
                ]
                with open(destination_path, 'ab') as destination:
                    for position, future in enumerate(futures):
                        try:
                            range_start, range_end, temp_path = future.result()
                        except Exception:
                            for pending in futures[position + 1:]:
                                pending.cancel()
                            raise
                        if destination.tell() != range_start:
                            raise IOError(
                                'Parallel append expected offset %s but found %s'
                                % (range_start, destination.tell())
                            )
                        try:
                            with open(temp_path, 'rb') as source:
                                shutil.copyfileobj(
                                    source,
                                    destination,
                                    length=_DIRECT_DOWNLOAD_CHUNK_SIZE,
                                )
                            expected_size = range_end + 1
                            if destination.tell() != expected_size:
                                raise IOError(
                                    'Parallel append ended at %s instead of %s'
                                    % (destination.tell(), expected_size)
                                )
                            # Make each contiguous range durable immediately so
                            # a stalled sibling cannot discard verified work.
                            destination.flush()
                            os.fsync(destination.fileno())
                        except Exception:
                            destination.truncate(range_start)
                            destination.flush()
                            os.fsync(destination.fileno())
                            raise
        finally:
            for _range_start, _range_end, temp_path in specifications:
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
    return total - int(start)


def _write_adaptive_parallel_ranges(
    session, url, headers, destination_path, start, total
):
    """Fall back to one bounded stream when a host rejects parallel ranges."""
    try:
        return _write_parallel_range_batches(
            session, url, headers, destination_path, start, total
        )
    except BoundedRangeRetry as error:
        # The parallel writer appends only fully verified batches. Continue
        # from the resulting contiguous file size rather than repeating or
        # discarding that work when the CDN limits simultaneous connections.
        try:
            fallback_start = os.path.getsize(destination_path)
        except FileNotFoundError:
            # A first-batch failure at byte zero has not created the trusted
            # destination yet. Sequential fallback may create it normally;
            # a missing nonzero resume target would instead create a hole and
            # must remain a hard failure.
            if int(start) != 0:
                raise
            fallback_start = 0
        logger.warn(
            '[DDL-RESUME] Parallel ranges were limited after %s bytes (%s); '
            'continuing sequentially from the verified offset.',
            fallback_start, error,
        )
        with open(destination_path, 'ab') as destination:
            for range_start, range_end in _iter_byte_ranges(
                fallback_start, total
            ):
                _write_bounded_range(
                    session, url, headers, destination,
                    range_start, range_end,
                )
        return total - int(start)


def _response_content_length(response):
    """Return a usable HTTP content length, or zero for chunked responses."""
    try:
        value = int(response.headers.get('Content-Length', 0))
    except (AttributeError, TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _response_total_size(response):
    """Return the complete object size advertised by an HTTP response."""
    try:
        content_range = response.headers.get('Content-Range', '')
    except AttributeError:
        content_range = ''
    match = re.match(
        r'bytes\s+(?:\d+-\d+|\*)/(\d+|\*)', content_range, re.I
    )
    if match and match.group(1) != '*':
        total = int(match.group(1))
        if total > 0:
            return total
    if getattr(response, 'status_code', 200) != 206:
        return _response_content_length(response)
    return 0


def _bounded_response_text(response, timeout=20, max_bytes=8 * 1024 * 1024):
    """Read a provider page with total-time and size limits."""
    started = time.monotonic()
    chunks = []
    received = 0
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        chunks.append(chunk)
        received += len(chunk)
        if received > max_bytes:
            raise requests.exceptions.RequestException(
                'provider page exceeded %s bytes' % max_bytes
            )
        if time.monotonic() - started > max(30, int(timeout) * 2):
            raise requests.exceptions.ReadTimeout(
                'provider page exceeded bounded read time'
            )
    encoding = getattr(response, 'encoding', None) or 'utf-8'
    return b''.join(chunks).decode(encoding, errors='replace')


def _pixeldrain_api_url(response_url):
    """Turn a PixelDrain landing-page redirect into its file endpoint."""
    try:
        parsed = urllib.parse.urlparse(response_url)
    except (TypeError, ValueError):
        return None
    if parsed.hostname not in ('pixeldrain.com', 'www.pixeldrain.com'):
        return None
    parts = [part for part in parsed.path.split('/') if part]
    if len(parts) != 2 or parts[0] != 'u':
        return None
    file_id = parts[1]
    if not re.match(r'^[A-Za-z0-9_-]+$', file_id):
        return None
    return 'https://pixeldrain.com/api/file/%s' % file_id


def _pixeldrain_list_id(response_url):
    """Return a validated PixelDrain list ID from a landing URL."""
    try:
        parsed = urllib.parse.urlparse(response_url)
    except (TypeError, ValueError):
        return None
    if parsed.hostname not in ('pixeldrain.com', 'www.pixeldrain.com'):
        return None
    parts = [part for part in parsed.path.split('/') if part]
    if (
        len(parts) != 2
        or parts[0] != 'l'
        or not re.match(r'^[A-Za-z0-9_-]+$', parts[1])
    ):
        return None
    return parts[1]


def _resume_is_already_complete(response, resume, path):
    """Recognize an HTTP 416 response for a complete local download."""
    if getattr(response, 'status_code', None) != 416 or resume is None:
        return False
    total = _response_total_size(response)
    if not total:
        return False
    try:
        return int(resume) == total == os.path.getsize(path)
    except (OSError, TypeError, ValueError):
        return False


def _validated_resume_filename(database, queue_id, directory, resume):
    """Return the exact persisted partial name only when its size is trusted."""
    if resume is None or not directory:
        return None
    try:
        row = database.selectone(
            'SELECT filename FROM ddl_info WHERE ID=?', [queue_id]
        ).fetchone()
        filename = str(row['filename'] or '') if row else ''
        basename = os.path.basename(filename)
        path = os.path.realpath(os.path.join(directory, basename))
        if (
            not basename
            or basename != filename
            or os.path.dirname(path) != os.path.realpath(directory)
            or os.path.getsize(path) != int(resume)
        ):
            return None
        return basename
    except (OSError, TypeError, ValueError, AttributeError):
        return None


def _normalize_getcomics_text(value):
    """Normalize punctuation and spacing used by GetComics titles."""
    if value is None:
        return ''
    value = str(value).translate(_GETCOMICS_DASHES)
    value = value.replace('\xa0', ' ').replace('\u200b', '')
    return re.sub(r'\s+', ' ', value).strip()


def _getcomics_slug(value):
    """Build the predictable ASCII slug used by GetComics issue pages."""
    normalized = unicodedata.normalize('NFKD', _normalize_getcomics_text(value))
    ascii_value = normalized.encode('ascii', 'ignore').decode('ascii')
    ascii_value = ascii_value.replace('&', ' and ')
    return re.sub(r'-+', '-', re.sub(r'[^a-z0-9]+', '-', ascii_value.lower())).strip('-')


def _getcomics_article_pubdate(soup, fallback_year):
    """Return a provider page's publication date in search-result format."""
    published = soup.find('meta', property='article:published_time')
    published_date = (
        published.get('content', '')[:10]
        if published is not None
        else '%s-01-01' % fallback_year
    )
    try:
        return datetime.datetime.strptime(
            published_date, '%Y-%m-%d'
        ).strftime('%a, %d %b %Y %H:%M:%S')
    except ValueError:
        return 'Wed, 01 Jan %s 00:00:00' % fallback_year


_ONEOFF_OPTIONAL_WORDS = {
    'amazing', 'astonishing', 'incredible', 'invincible', 'mighty',
    'uncanny',
}


def _oneoff_alias_comicnames(comicname, oneoff=False, year=None):
    """Return narrow provider-title aliases, plus one-shot-only variants."""
    normalized = _normalize_getcomics_text(comicname)
    words = normalized.split()
    aliases = []
    if oneoff:
        for position, word in enumerate(words):
            if re.sub(r'[^a-z]', '', word.lower()) not in _ONEOFF_OPTIONAL_WORDS:
                continue
            reduced = ' '.join(words[:position] + words[position + 1:])
            if reduced:
                aliases.append(reduced)

    # ComicVine and GetComics occasionally disagree only on a possessive
    # publisher title (``Harley Quinn's`` vs ``Harley Quinn``), or on whether
    # the generic trailing word ``Special`` is part of a one-shot's series
    # name.  Probe only those deterministic variants; canonical URL, issue,
    # year, and exact alias validation still apply to the returned page.
    without_possessive = re.sub(r"(?<=[A-Za-z])['\u2019]s\b", '', normalized)
    if without_possessive != normalized:
        aliases.append(without_possessive)
    without_special = re.sub(
        r'\s+special\s*$', '', normalized, flags=re.IGNORECASE
    )
    if without_special != normalized:
        aliases.append(without_special)

    # ComicVine can omit the release year from a standalone annual's series
    # name while GetComics places it directly beside ``Annual`` (for example,
    # ``Superman Annual: Year One Thousand`` versus
    # ``Superman 2026 Annual - Year One Thousand``). Add only the two adjacent
    # year placements and retain exact issue/year checks at result validation.
    annual_year = str(year or '')
    if (
        re.fullmatch(r'(?:19|20)\d{2}', annual_year)
        and re.search(r'\bannual\b', normalized, re.IGNORECASE)
        and not re.search(
            r'\b%s\b' % re.escape(annual_year), normalized
        )
    ):
        aliases.append(
            re.sub(
                r'\bannual\b',
                '%s Annual' % annual_year,
                normalized,
                count=1,
                flags=re.IGNORECASE,
            )
        )
        aliases.append(
            re.sub(
                r'\bannual\b',
                'Annual %s' % annual_year,
                normalized,
                count=1,
                flags=re.IGNORECASE,
            )
        )
    return list(dict.fromkeys(aliases))


def _direct_issue_years(year, use_fuzzy=None):
    """Return likely slug years, widening only for explicitly fuzzy series."""
    try:
        base_year = int(year)
    except (TypeError, ValueError):
        return []
    years = [base_year]
    if str(use_fuzzy) == '1':
        years.extend([base_year - 1, base_year + 1, base_year - 2, base_year + 2])
    return years


def _direct_issue_slugs(
    comicname, issue, year, use_fuzzy=None, oneoff=False
):
    """Return canonical issue-page slugs, including legacy no-year pages."""
    comic_slugs = [_getcomics_slug(comicname)]
    # A few legacy GetComics issue URLs omit the low-information preposition
    # "on" even though the canonical page title retains it.  Probe that one
    # deterministic variant and still require the returned page's canonical
    # URL, issue, year, and title to pass normal result verification.
    without_on = re.sub(r'\bon\b', ' ', str(comicname), flags=re.IGNORECASE)
    without_on_slug = _getcomics_slug(without_on)
    if without_on_slug and without_on_slug not in comic_slugs:
        comic_slugs.append(without_on_slug)
    # ComicVine sometimes retains a publisher-brand adjective that the
    # provider omits (for example, Giant-Size Incredible Hulk vs Giant-Size
    # Hulk). Only one-shots receive this extra probe, and the returned page
    # still has to pass canonical URL plus exact title/issue/year validation.
    for alias in _oneoff_alias_comicnames(comicname, oneoff, year):
        alias_slug = _getcomics_slug(alias)
        if alias_slug and alias_slug not in comic_slugs:
            comic_slugs.append(alias_slug)
    issue_slug = _getcomics_slug(issue)
    if not comic_slugs[0] or not issue_slug:
        return []
    slugs = []
    for comic_slug in comic_slugs:
        slugs.extend(
            '%s-%s-%s' % (comic_slug, issue_slug, candidate_year)
            for candidate_year in _direct_issue_years(year, use_fuzzy)
        )
        slugs.append('%s-%s' % (comic_slug, issue_slug))
        if oneoff:
            slugs.extend(
                '%s-%s' % (comic_slug, candidate_year)
                for candidate_year in _direct_issue_years(year, use_fuzzy)
            )
            slugs.append(comic_slug)
    return list(dict.fromkeys(slugs))


def _direct_collected_slugs(comicname, year, booktype):
    """Return deterministic provider slugs for one-volume collected works."""
    title_slug = _getcomics_slug(comicname)
    try:
        year = str(int(str(year)[:4]))
    except (TypeError, ValueError):
        return []
    markers = {
        'GN': ('ogn', 'gn'),
        'HC': ('hc',),
        'TPB': ('tpb',),
    }.get(str(booktype).upper(), ())
    return [
        '%s-%s-%s' % (title_slug, marker, year)
        for marker in markers
        if title_slug
    ]


def _direct_collected_title_matches(title, comicname, year, booktype):
    """Require an exact title, collected marker, and publication year."""
    normalized = _normalize_getcomics_text(title)
    normalized = re.sub(r'\s+-\s+GetComics$', '', normalized, flags=re.I)
    marker = re.search(
        r'\((OGN|GN|HC|TPB)\)', normalized, flags=re.IGNORECASE
    )
    page_year = re.search(r'\(((?:19|20)\d{2})\)\s*$', normalized)
    if marker is None or page_year is None or page_year.group(1) != str(year):
        return False
    expected = str(booktype).upper()
    actual = marker.group(1).upper()
    if expected == 'GN' and actual == 'OGN':
        actual = 'GN'
    if actual != expected:
        return False
    series = normalized[:marker.start()].strip()
    return _pack_series_key(series) == _pack_series_key(comicname)


def _parse_issue_pack_title(title):
    """Parse the common GetComics issue-pack title formats safely."""
    normalized = _normalize_getcomics_text(title)
    year_matches = list(
        re.finditer(r'(?<!\d)((?:19|20)\d{2})\s*-\s*((?:19|20)\d{2})(?!\d)', normalized)
    )
    if year_matches:
        year = '%s-%s' % year_matches[-1].groups()
    else:
        single_years = re.findall(r'(?<![#\d])((?:19|20)\d{2})(?!\d)', normalized)
        year = single_years[-1] if single_years else None

    range_match = None
    # Some long-running series advertise a fractional prelude before the
    # normal numbered run (for example Daredevil Vol. 2 #½-119).  Mylar's
    # pack queue operates on integer ranges, so expose the safely contained
    # #1-last subset here; the fractional issue remains Wanted for a separate
    # exact match.
    fractional_range = re.search(
        r'(?<!\d)#?\s*[¼½¾]\s*-\s*(0*\d{1,3})(?!\d)',
        normalized,
    )
    if fractional_range is not None:
        last = int(fractional_range.group(1))
        if last >= 1:
            range_match = (fractional_range, 1, last)
    for match in re.finditer(
        r'(?<!\d)(#?\s*0*\d{1,3})\s*-\s*(0*\d{1,3})\+?(?!\d)',
        normalized,
    ):
        first = int(re.sub(r'[^0-9]', '', match.group(1)))
        last = int(match.group(2))
        if first <= last:
            if range_match is None:
                range_match = (match, first, last)
            break

    if range_match is None:
        return None

    match, first, last = range_match
    series = normalized[:match.start()].rstrip(' ([{#-')
    if not series:
        return None

    volume_match = re.search(
        r'\bvol(?:ume)?\.?\s*(\d{1,3})\b', series, flags=re.IGNORECASE
    )
    volume = None
    if volume_match:
        volume = str(int(volume_match.group(1)))
        series = '%s %s' % (
            series[:volume_match.start()],
            series[volume_match.end():],
        )
        series = re.sub(
            r'\(\s*(?:new\s*52|rebirth)\s*\)',
            '',
            series,
            flags=re.IGNORECASE,
        )
        series = re.sub(r'\s+', ' ', series).strip(' ([{#-')

    # Rebirth-era collection pages often prefix the regular run with its
    # separate Rebirth #1 special (``Series - Rebirth #1 + #1-50``).  That
    # banner is not part of the watched series name and previously prevented
    # the otherwise exact numbered pack from matching ComicVine metadata.
    series = re.sub(
        r'\s*-\s*rebirth\s*#?\s*1\s*\+\s*$',
        '',
        series,
        flags=re.IGNORECASE,
    ).strip()

    booktype_match = re.search(
        r'\b(TPB|HC|GN|omnibus|collection)\b', normalized, flags=re.IGNORECASE
    )
    gc_booktype = booktype_match.group(1).upper() if booktype_match else 'issue'
    extras_suffix = normalized[match.end():]
    if re.search(
        r'\+\s*(?:TPBs?|HCs?|GNs?|extras?)\b', extras_suffix, re.IGNORECASE
    ):
        gc_booktype = 'issue'
    if gc_booktype in ('OMNIBUS', 'COLLECTION'):
        gc_booktype = 'TPB'

    return {
        'normalized': normalized,
        'series': series,
        'year': year,
        'issues': '#%s - %s' % (first, last),
        'issue_range': list(range(first, last + 1)),
        'volume': volume,
        'annuals': bool(re.search(r'\bannuals?\b', normalized, re.IGNORECASE)),
        'gc_booktype': gc_booktype,
    }


def _issue_ranges_from_release(*labels):
    """Return every plausible issue range advertised by a download label."""
    ranges = []
    for label in labels:
        if not label:
            continue
        # Some complete runs start with a fractional prelude (for example
        # ``#½ - 119``).  The DDL queue only tracks whole-number pack members,
        # so treat this as the safely contained #1-last range just as the
        # provider-index title parser does.  The fractional issue is searched
        # separately and is never credited by the integer pack.
        fractional_range = re.search(
            r'(?<!\d)#?\s*[¼½¾]\s*[-\u2013\u2014]\s*(0*\d{1,3})(?!\d)',
            _normalize_getcomics_text(label),
        )
        if fractional_range is not None:
            last = int(fractional_range.group(1))
            if last >= 1:
                ranges.append(list(range(1, last + 1)))
        for first, last in re.findall(
            r'(?<!\d)(\d{1,4})\s*[-\u2013\u2014]\s*(\d{1,4})(?!\d)',
            str(label),
        ):
            first = int(first)
            last = int(last)
            # Four-digit ranges in GetComics labels are publication years, not issues.
            if first < 1000 and last < 1000 and first <= last:
                issue_range = list(range(first, last + 1))
                if issue_range not in ranges:
                    ranges.append(issue_range)
        if ranges:
            return ranges
    return []


def _issue_range_from_release(*labels):
    """Return the first plausible issue range advertised by a download label."""
    ranges = _issue_ranges_from_release(*labels)
    return ranges[0] if ranges else None


def _reconcile_pack_download(download, comicinfo, packinfo):
    """Limit a candidate pack to the range advertised by the selected download."""
    if not packinfo or packinfo.get('pack') is not True:
        return True

    actual_range = _issue_range_from_release(
        download.get('issues'), download.get('series')
    )
    if actual_range is None:
        logger.warn(
            '[DDL-PACK-SAFETY] Unable to confirm the issue range in the selected '
            'download label. Refusing to queue the pack.'
        )
        return False

    requested_issue = None
    if comicinfo:
        requested_issue = comicinfo[0].get('IssueNumber')
    if requested_issue is not None:
        try:
            requested_issue = int(str(requested_issue))
        except (TypeError, ValueError):
            logger.warn(
                '[DDL-PACK-SAFETY] Requested issue %s is not a whole-number '
                'issue and cannot be verified against download range #%s - %s. '
                'Refusing to queue the pack.'
                % (requested_issue, actual_range[0], actual_range[-1])
            )
            return False
        if requested_issue not in actual_range:
            logger.warn(
                '[DDL-PACK-SAFETY] Selected download range #%s - %s does not '
                'contain requested issue %s. Refusing to queue the pack.'
                % (actual_range[0], actual_range[-1], requested_issue)
            )
            return False

    # A title can be rebooted at issue #1 while an older volume has hundreds
    # of issues under the same name.  GetComics search can return that older
    # archive first (for example, Action Comics #0-904 for the 2011 series).
    # Refuse obviously oversized ranges before any issues are marked Snatched.
    comicid = comicinfo[0].get('ComicID') if comicinfo else None
    if comicid is not None:
        try:
            watched = db.DBConnection().select(
                'SELECT Int_IssueNumber FROM issues WHERE ComicID=?', [comicid]
            )
            watched_numbers = sorted(
                {
                    _issue_base_number(issue['Int_IssueNumber'])
                    for issue in watched
                    if _issue_base_number(issue['Int_IssueNumber']) is not None
                }
            )
        except Exception as e:
            logger.warn(
                '[DDL-PACK-SAFETY] Unable to check watched issue bounds for '
                'ComicID %s: %s. Refusing the pack.' % (comicid, e)
            )
            return False

        if not watched_numbers:
            logger.warn(
                '[DDL-PACK-SAFETY] No watched issue bounds were available for '
                'ComicID %s. Refusing the pack.' % comicid
            )
            return False

        watched_span = max(watched_numbers) - min(watched_numbers) + 1
        maximum_reasonable_span = max(watched_span * 2, watched_span + 10)
        actual_span = actual_range[-1] - actual_range[0] + 1
        if actual_span > maximum_reasonable_span:
            logger.warn(
                '[DDL-PACK-SAFETY] Selected download range #%s - %s '
                'contains %s issues, far beyond the watched series span '
                'of #%s - %s. Refusing likely wrong-volume archive.'
                % (
                    actual_range[0],
                    actual_range[-1],
                    actual_span,
                    watched_numbers[0],
                    watched_numbers[-1],
                )
            )
            return False

    if packinfo.get('persisted_verified') is True:
        packinfo['pack_numbers'] = '#%s - %s' % (
            actual_range[0], actual_range[-1]
        )
        logger.info(
            '[DDL-PACK-SAFETY] Restored persisted verified pack range: %s'
            % packinfo['pack_numbers']
        )
        return True

    pack_issuelist = packinfo.get('pack_issuelist') or {}
    candidate_range = pack_issuelist.get('issue_range') or []
    if not set(actual_range).issubset(set(candidate_range)):
        logger.warn(
            '[DDL-PACK-SAFETY] Selected download range #%s - %s is not contained '
            'in candidate range %s. Refusing to queue the pack.'
            % (actual_range[0], actual_range[-1], packinfo.get('pack_numbers'))
        )
        return False

    candidate_issues = pack_issuelist.get('issues', [])
    filtered_issues = [
        issue
        for issue in candidate_issues
        if _issue_base_number(issue.get('int_iss')) in actual_range
    ]
    selected_issueids = {issue.get('issueid') for issue in filtered_issues}
    candidate_nzbid = comicinfo[0].get('nzbid') if comicinfo else None
    for issue in candidate_issues:
        issueid = issue.get('issueid')
        if issueid in selected_issueids:
            continue
        if mylar.PACK_ISSUEIDS_DONT_QUEUE.get(issueid) == candidate_nzbid:
            mylar.PACK_ISSUEIDS_DONT_QUEUE.pop(issueid, None)
    actual_numbers = '#%s - %s' % (actual_range[0], actual_range[-1])
    # The page parser may have inferred this range from the section title
    # while leaving the individual link's ``issues`` field empty.  Persist
    # the verified, reconciled value on the download itself so ddl_info can
    # later detect advertised members that were absent from the archive.
    download['issues'] = actual_numbers
    pack_issuelist['issue_range'] = actual_range
    pack_issuelist['issues'] = filtered_issues
    packinfo['pack_numbers'] = actual_numbers

    # comicinfo and packinfo share the result with search.verification(), which
    # marks every issue in this list as Snatched after this method succeeds.
    if comicinfo:
        comicinfo[0]['pack_numbers'] = actual_numbers
        comicinfo[0]['pack_issuelist'] = pack_issuelist

    logger.info(
        '[DDL-PACK-SAFETY] Reconciled candidate range to the selected download: %s'
        % actual_numbers
    )
    return True


def _pack_series_key(label):
    parsed = _parse_issue_pack_title(label)
    if parsed is not None:
        label = parsed['series']
    return normalize_series(_normalize_getcomics_text(label)).replace(' ', '')


def _pack_series_article_key(label):
    """Return a series key without low-information English articles."""
    parsed = _parse_issue_pack_title(label)
    if parsed is not None:
        label = parsed['series']
    normalized = normalize_series(_normalize_getcomics_text(label))
    return re.sub(r'\b(?:a|an|the)\b', '', normalized).replace(' ', '')


def _issue_base_number(value):
    """Return the whole-number issue used by a pack's advertised range."""
    if value is None:
        return None
    try:
        return int(value) // 1000
    except (TypeError, ValueError):
        return None


def _single_issue_format_mismatch(
    download, series_name=None, requested_is_annual=None
):
    """Reject an explicitly different annual/special single-issue section.

    Mixed packs such as ``#1 - 22 + Annual`` remain eligible because their
    bounded regular-issue range is still useful.  The fail-closed rule applies
    only when the selected provider section represents one issue and labels
    that issue as a different publication format from the tracked series.
    """
    issue_range = _issue_range_from_release(
        download.get('issues'), download.get('series')
    )
    if issue_range is None or len(issue_range) != 1:
        return False

    candidate = str(download.get('series') or '')
    requested = str(series_name or '')
    candidate_is_annual = bool(re.search(r'\bannuals?\b', candidate, re.I))
    if candidate_is_annual:
        if requested_is_annual is not None:
            return not bool(requested_is_annual)
        if requested:
            return not bool(re.search(r'\bannuals?\b', requested, re.I))

    candidate_is_special = bool(re.search(r'\bspecial\b', candidate, re.I))
    if candidate_is_special and requested:
        requested_is_special = bool(
            re.search(r'\bspecial\b', requested, re.I)
            or re.search(r'\b(?:fcbd|free comic book day)\b', requested, re.I)
        )
        return not requested_is_special
    return False


def _select_pack_download(
    downloads, issue_number, series_name=None, requested_is_annual=None
):
    """Select one bounded download containing the requested whole-number issue."""
    matches = _matching_pack_downloads(
        downloads, issue_number, series_name, requested_is_annual
    )
    if not matches:
        return None

    target_series = _pack_series_key(series_name) if series_name else None
    exact_issue = [
        download
        for download in matches
        if len(
            _issue_range_from_release(
                download.get('issues'), download.get('series')
            )
            or []
        ) == 1
    ]
    if len(exact_issue) == 1:
        return exact_issue[0]
    if len(exact_issue) > 1:
        return None
    if target_series:
        exact_series = [
            download
            for download in matches
            if _pack_series_key(download.get('series')) == target_series
        ]
        if len(exact_series) == 1:
            return exact_series[0]
        if exact_series:
            matches = exact_series
    grouped = {}
    for download in matches:
        issue_range = _issue_range_from_release(
            download.get('issues'), download.get('series')
        )
        if not issue_range:
            continue
        identity = (
            _pack_series_key(download.get('series')),
            tuple(issue_range),
            download.get('year'),
        )
        grouped.setdefault(identity, []).append(download)
    if grouped and target_series:
        narrowest = min(len(identity[1]) for identity in grouped)
        preferred = [
            (identity, downloads)
            for identity, downloads in grouped.items()
            if len(identity[1]) == narrowest
        ]
        if len(preferred) == 1:
            preferred_identity, preferred_downloads = preferred[0]
            preferred_range = set(preferred_identity[1])
            broader = [
                downloads
                for identity, downloads in grouped.items()
                if identity != preferred_identity
            ]
            if broader and all(
                preferred_range < set(
                    _issue_range_from_release(
                        downloads[0].get('issues'),
                        downloads[0].get('series'),
                    ) or []
                )
                and re.search(
                    r'\b(?:vol(?:ume)?\.?\s*\d+|annuals?|extras?)\b',
                    str(downloads[0].get('series') or ''),
                    re.IGNORECASE,
                )
                for downloads in broader
            ):
                return preferred_downloads[0]
    return matches[0] if len(matches) == 1 else None


def _matching_pack_downloads(
    downloads, issue_number, series_name=None, requested_is_annual=None
):
    """Return bounded pack downloads whose advertised range contains the issue."""
    try:
        target_issue = int(str(issue_number))
    except (TypeError, ValueError):
        return []

    matches = []
    target_series = _pack_series_key(series_name) if series_name else None
    for download in downloads:
        issue_range = _issue_range_from_release(
            download.get('issues'), download.get('series')
        )
        if issue_range is None or target_issue not in issue_range:
            continue
        if _single_issue_format_mismatch(
            download, series_name, requested_is_annual
        ):
            continue
        matches.append(download)

    if target_series:
        matches = [
            download
            for download in matches
            if (
                _pack_series_key(download.get('series')) in target_series
                or target_series in _pack_series_key(download.get('series'))
                or _pack_series_article_key(download.get('series'))
                == _pack_series_article_key(series_name)
            )
        ]
    return matches


def _inherit_single_page_pack_range(downloads, pack_numbers, series_name=None):
    """Apply a verified page-level range to otherwise generic pack mirrors.

    Older GetComics pages advertise the issue range in the article title but
    label every mirror only as ``Download Now`` or ``Mirror Download``.  The
    search result has already proven the page-level pack range; requiring each
    mirror label to repeat it makes those safe, single-range pages impossible
    to download.  Never fill a partially labelled or unrelated set, since that
    can indicate a multi-range collection page.
    """
    advertised = _issue_range_from_release(pack_numbers)
    if advertised is None or not downloads:
        return list(downloads)

    parsed_ranges = [
        _issue_range_from_release(
            download.get('issues'), download.get('series')
        )
        for download in downloads
    ]
    if any(issue_range is not None for issue_range in parsed_ranges):
        return list(downloads)

    target_series = (
        _pack_series_article_key(series_name) if series_name else None
    )
    if target_series:
        for download in downloads:
            candidate_series = _pack_series_article_key(
                download.get('series')
            )
            if candidate_series and candidate_series != target_series:
                return list(downloads)

    inherited = []
    for download in downloads:
        candidate = dict(download)
        candidate['issues'] = pack_numbers
        inherited.append(candidate)
    return inherited


def _matching_single_issue_downloads(downloads, issue_number, series_name=None):
    """Keep the requested issue when one provider page contains several issues.

    Unknown/generic labels remain eligible only when the page exposes no exact
    requested label. Explicit labels for another issue are never allowed to win
    merely because their host appeared last in the preference map.
    """
    try:
        int(str(issue_number))
    except (TypeError, ValueError):
        return list(downloads)

    def explicit_issue(download):
        issues = str(download.get('issues') or '').strip()
        match = re.fullmatch(r'#?\s*(\d+)', issues)
        if match:
            return int(match.group(1))
        match = re.search(
            r'#\s*(\d+)(?![\d.])', str(download.get('series') or '')
        )
        return int(match.group(1)) if match else None

    target_issue = int(str(issue_number))
    explicit = [download for download in downloads if explicit_issue(download) is not None]
    if not explicit:
        return list(downloads)

    matches = [
        download for download in explicit
        if explicit_issue(download) == target_issue
    ]
    if matches:
        return matches
    return [download for download in downloads if download not in explicit]


def _matching_download_years(downloads, expected_years):
    """Keep unknown years, but reject explicit non-overlapping sections."""
    expected = {
        int(year) for year in expected_years or []
        if re.fullmatch(r'(?:19|20)\d{2}', str(year))
    }
    if not expected:
        return list(downloads)
    matches = []
    for download in downloads:
        years = [
            int(year) for year in re.findall(
                r'(?:19|20)\d{2}', str(download.get('year') or '')
            )
        ]
        if not years:
            matches.append(download)
            continue
        first, last = min(years), max(years)
        if any(first <= year <= last for year in expected):
            matches.append(download)
    return matches


def _select_split_legacy_pack_download(
    soup, issue_number, series_name=None, include_jd2=False,
    requested_is_annual=None,
):
    """Select the requested sub-pack when a legacy page exposes split ranges."""
    downloads = _parse_legacy_issue_pack_links(
        soup, include_jd2=include_jd2
    )
    advertised_ranges = {
        tuple(_issue_range_from_release(item.get('issues'), item.get('series')) or [])
        for item in downloads
    }
    advertised_ranges.discard(())
    if len(advertised_ranges) < 2 and series_name is None:
        return None
    return _select_pack_download(
        downloads, issue_number, series_name, requested_is_annual
    )


def _getcomics_anchor_site(anchor):
    """Return the recognized GetComics site represented by an anchor."""
    marker = '%s %s' % (
        anchor.get('title', ''), anchor.get_text(' ', strip=True)
    )
    marker = marker.lower()
    if 'pixeldrain' in marker:
        return 'pixeldrain'
    if 'mediafire' in marker:
        return 'mediafire'
    if 'mega' in marker:
        return 'mega'
    if 'terabox' in marker:
        return 'terabox'
    if 'rootz' in marker:
        return 'rootz'
    if 'vikingfile' in marker:
        return 'vikingfile'
    if 'datanodes' in marker:
        return 'datanodes'
    if 'fileq' in marker:
        return 'fileq'
    if 'main server' in marker or 'download now' in marker or 'link 1' in marker:
        return 'download now'
    if 'mirror download' in marker:
        return 'mirror download'
    return None


def _is_read_online_anchor(anchor):
    """Match the section terminator independent of provider capitalization."""
    return str(anchor.get('title', '')).strip().casefold() == 'read online'


def _release_variant(label):
    label = str(label or '')
    if re.search(r'hd[ -]?upscaled', label, re.I):
        return 'HD-Upscaled'
    if re.search(r'sd[ -]?digital', label, re.I):
        return 'SD-Digital'
    if re.search(r'hd[ -]?digital', label, re.I):
        return 'HD-Digital'
    return 'normal'


def _availability_timestamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _response_excerpt(response, limit=512 * 1024):
    """Read enough of a landing page to classify it without fetching a file."""
    chunks = []
    total = 0
    try:
        iterator = response.iter_content(chunk_size=64 * 1024)
    except AttributeError:
        return str(getattr(response, 'text', '') or '')[:limit]
    for chunk in iterator:
        if not chunk:
            continue
        remaining = limit - total
        chunks.append(chunk[:remaining])
        total += min(len(chunk), remaining)
        if total >= limit:
            break
    encoding = getattr(response, 'encoding', None) or 'utf-8'
    return b''.join(chunks).decode(encoding, errors='replace')


def _probe_terabox_path(session, wrapper_url, headers=None, timeout=20):
    """Classify a TeraBox landing page without attempting an archive download."""
    checked_at = _availability_timestamp()
    try:
        response = session.get(
            wrapper_url,
            headers=headers,
            timeout=timeout,
            allow_redirects=True,
            stream=True,
        )
    except requests.RequestException as error:
        return {
            'availability_state': 'temporary',
            'reason': 'TeraBox route check failed: %s' % error,
            'checked_at': checked_at,
        }

    try:
        status = int(response.status_code)
        target_url = str(getattr(response, 'url', '') or wrapper_url)
        target_host = (urllib.parse.urlparse(target_url).hostname or '').lower()
        result = {
            'target_url': target_url,
            'target_host': target_host,
            'checked_at': checked_at,
        }
        if status in (404, 410):
            result.update({
                'availability_state': 'dead',
                'reason': 'TeraBox route returned HTTP %s' % status,
            })
            return result
        if status == 429 or status >= 500:
            result.update({
                'availability_state': 'temporary',
                'reason': 'TeraBox route returned HTTP %s' % status,
            })
            return result
        if status < 200 or status >= 400:
            result.update({
                'availability_state': 'temporary',
                'reason': 'TeraBox route returned HTTP %s' % status,
            })
            return result

        excerpt = _response_excerpt(response).casefold()
        dead_markers = (
            'this link has expired',
            'link has expired',
            'file does not exist',
            'file has been deleted',
            'share link is invalid',
            'the shared files have been canceled',
        )
        if any(marker in excerpt for marker in dead_markers):
            result.update({
                'availability_state': 'dead',
                'reason': 'TeraBox reports that the shared file is unavailable',
            })
        elif any(
            target_host == domain or target_host.endswith('.' + domain)
            for domain in (
                'terabox.com', 'terabox.app', '1024tera.com',
                '1024terabox.com', 'dubox.com'
            )
        ):
            result.update({
                'availability_state': 'live',
                'reason': 'TeraBox landing page is reachable',
            })
        else:
            result.update({
                'availability_state': 'advertised',
                'reason': (
                    'GetComics route is reachable but its TeraBox target was '
                    'not independently confirmed'
                ),
            })
        return result
    finally:
        response.close()


def inspect_release_paths(candidate_url, session=None, headers=None, timeout=20):
    """Return every advertised route and its independently observed state.

    This is deliberately read-only. Native routes are recorded as advertised;
    TeraBox is additionally checked through its landing page because Mylar has
    no native TeraBox downloader and previously flattened that distinction into
    an incorrect ``not_available`` result.
    """
    request_session = session or requests.Session()
    own_session = session is None
    checked_at = _availability_timestamp()
    try:
        try:
            coordinated = provider_transport.coordinated_get(
                request_session,
                candidate_url,
                session_factory=requests.Session,
                close_stale=own_session,
                headers=headers,
                timeout=(timeout, timeout),
                stream=True,
            )
            request_session = coordinated['session']
            own_session = own_session or coordinated['fresh']
            response = coordinated['response']
        except requests.RequestException as error:
            return {
                'success': False,
                'status': 'temporary',
                'reason': 'GetComics page check failed: %s' % error,
                'paths': [],
            }
        try:
            if response.status_code in (404, 410):
                return {
                    'success': False,
                    'status': 'dead',
                    'reason': 'GetComics page returned HTTP %s'
                    % response.status_code,
                    'paths': [],
                }
            if response.status_code == 429 or response.status_code >= 500:
                return {
                    'success': False,
                    'status': 'temporary',
                    'reason': 'GetComics page returned HTTP %s'
                    % response.status_code,
                    'paths': [],
                }
            if response.status_code < 200 or response.status_code >= 400:
                return {
                    'success': False,
                    'status': 'temporary',
                    'reason': 'GetComics page returned HTTP %s'
                    % response.status_code,
                    'paths': [],
                }
            try:
                page_text = _bounded_response_text(response, timeout=timeout)
            except requests.RequestException as error:
                return {
                    'success': False,
                    'status': 'temporary',
                    'reason': 'GetComics page read failed: %s' % error,
                    'paths': [],
                }
            soup = BeautifulSoup(page_text, 'html.parser')
        finally:
            response.close()

        paths = []
        variant = 'normal'
        advertised_size = ''
        for paragraph in soup.find_all('p'):
            text = paragraph.get_text(' ', strip=True)
            linkage = paragraph.find('div', {'class': 'aio-pulse'})
            if linkage is None:
                if all(marker in text for marker in ('Language', 'Year', 'Size')):
                    variant = _release_variant(text)
                    size_match = re.search(
                        r'\bSize\s*:\s*(\d+(?:\.\d+)?\s*(?:KB|MB|GB))',
                        text,
                        re.I,
                    )
                    advertised_size = size_match.group(1) if size_match else ''
                continue

            anchor = paragraph.find('a', href=True)
            if anchor is None or _is_read_online_anchor(anchor):
                continue
            # GetComics commonly emits invalid nested <p> markup. A simple
            # forward-running size variable can therefore leak Part 1's size
            # into Part 2. Resolve the nearest preceding metadata paragraph
            # for every individual button and fingerprint that exact release
            # section.
            section_text = ''
            size_label = anchor.find_previous(
                'strong',
                string=lambda value: bool(
                    value
                    and value.strip().casefold().startswith('size')
                ),
            )
            metadata = size_label.find_parent('p') if size_label else None
            if metadata is not None:
                section_text = metadata.get_text(' ', strip=True)
            path_variant = _release_variant(section_text) if section_text else variant
            size_match = re.search(
                r'\bSize\s*:\s*(\d+(?:\.\d+)?\s*(?:KB|MB|GB))',
                section_text,
                re.I,
            )
            path_size = size_match.group(1) if size_match else advertised_size
            section_identity = ' '.join(
                re.findall(r'[a-z0-9]+', section_text.casefold())
            )
            release_section = (
                hashlib.sha256(section_identity.encode('utf-8')).hexdigest()
                if section_identity else None
            )
            wrapper_url = urllib.parse.urljoin(candidate_url, anchor['href'])
            site = _getcomics_anchor_site(anchor)
            marker = '%s %s' % (
                anchor.get('title', ''), anchor.get_text(' ', strip=True)
            )
            host = site or ('unrecognized: %s' % marker.strip().casefold())
            link_type = link_type_for_site(site) if site else None
            native_supported = native_link_type_available(link_type)
            path = {
                'variant': path_variant,
                'size': path_size,
                'release_section': release_section,
                'host': host,
                'link_type': link_type,
                'wrapper_url': wrapper_url,
                'native_supported': native_supported,
                'availability_state': 'advertised',
                'reason': (
                    'advertised by GetComics'
                    if native_supported
                    else 'advertised but no native Mylar downloader is configured'
                ),
                'checked_at': checked_at,
            }
            if link_type == 'GC-Terabox':
                path.update(
                    _probe_terabox_path(
                        request_session,
                        wrapper_url,
                        headers=headers,
                        timeout=timeout,
                    )
                )
            paths.append(path)
        return {
            'success': True,
            'status': 'available' if paths else 'not_available',
            'reason': None if paths else 'GetComics page has no download paths',
            'paths': paths,
        }
    finally:
        if own_session:
            request_session.close()


def _without_failed_getcomics_links(downloads, link_type_failure):
    """Remove exact mirrors already tried by the current DDL queue item.

    Older callers pass a bare link type and retain the historical host-wide
    exclusion. Queue retries now pass a hashed candidate descriptor so one
    broken format does not suppress a distinct file on the same host.
    """
    return [
        download
        for download in downloads
        if not _getcomics_candidate_failed(download, link_type_failure)
    ]


def _quality_upgrade_downloads(downloads, allow_ai_upscaled=False):
    """Keep automatic upgrades on a genuine HD source when one is advertised.

    HD-Upscaled is eligible only when the library explicitly opts in. An
    unlabelled release remains eligible for the final image-dimension gate,
    but SD-only pages are never downloaded as automatic upgrades.
    """
    # Path probing is issue-scoped and verifies the actual release section.
    # Once it has found native paths, do not mix in links scraped from nearby
    # or related sections on the same page.  Those can be a different volume
    # with the same title (for example a current Wonder Man issue next to the
    # 1991 series pack).
    probed = [item for item in downloads if item.get('quality_probed')]
    if probed:
        downloads = probed
    hd = [
        item for item in downloads
        if str(item.get('site_type', '')).startswith('HD-Digital:')
    ]
    if hd:
        return _largest_quality_release_group(hd), 'HD-Digital'
    if allow_ai_upscaled:
        upscaled = [
            item for item in downloads
            if str(item.get('site_type', '')).startswith('HD-Upscaled:')
        ]
        if upscaled:
            return _largest_quality_release_group(upscaled), 'HD-Upscaled'
    normal = [
        item for item in downloads
        if str(item.get('site_type', '')).startswith('normal:')
    ]
    if normal:
        return _largest_quality_release_group(normal), 'normal'
    return [], None


def _quality_first_wanted_downloads(downloads, prefer_quality=False):
    """Rank an initial acquisition by quality before mirror preference.

    Wanted issues do not have a baseline archive yet, but GetComics still
    advertises enough release identity to avoid downloading an SD or
    unlabelled copy when an HD release is available.  Identity/range filters
    run before this helper; it then keeps the best eligible release variant so
    the existing host-priority loop only breaks ties between its mirrors.
    """
    if not prefer_quality:
        return downloads, None

    for variant in ('HD-Digital', 'HD-Upscaled', 'SD-Digital', 'normal'):
        matches = [
            item for item in downloads
            if str(item.get('site_type', '')).startswith('%s:' % variant)
        ]
        if matches:
            return _largest_quality_release_group(matches), variant
    return downloads, None


def _preferred_download_host(downloads, priority_order):
    """Choose a mirror only after release identity and quality are fixed."""
    priorities = {
        str(host).strip().lower(): position
        for position, host in enumerate(priority_order or [])
    }
    fallback = len(priorities)
    return min(
        enumerate(downloads),
        key=lambda item: (
            priorities.get(
                str(_jd2_priority_key(item[1].get('site')) or '').lower(),
                fallback,
            ),
            item[0],
        ),
    )[1]


def _release_size_bytes(value):
    match = re.search(
        r'(\d+(?:\.\d+)?)\s*(KB|MB|GB)', str(value or ''), re.I
    )
    if not match:
        return None
    scale = {'KB': 1024, 'MB': 1024 ** 2, 'GB': 1024 ** 3}
    return round(float(match.group(1)) * scale[match.group(2).upper()])


def _largest_quality_release_group(downloads):
    """Keep mirrors from one release when a page repeats the same variant.

    GetComics pages can advertise two unlabelled digital releases under the
    same variant name.  Their mirrors are not interchangeable: a 51 MB Shan
    release and a 20 MB Lil release may expose different hosts.  For an
    upgrade attempt, retain the largest advertised release group instead of
    mixing the smaller release's mirrors into the candidate.
    """
    grouped = {}
    order = []
    for item in downloads:
        release_group = item.get('release_group')
        if not release_group:
            return downloads
        if release_group not in grouped:
            grouped[release_group] = []
            order.append(release_group)
        grouped[release_group].append(item)
    if len(grouped) <= 1:
        return downloads

    def advertised_size(group):
        sizes = [
            _release_size_bytes(item.get('size'))
            for item in grouped[group]
        ]
        return max((size for size in sizes if size is not None), default=-1)

    selected = max(order, key=advertised_size)
    return grouped[selected]


def _new_release_section(valid_links, variant, series):
    """Create a unique section key while retaining a canonical variant."""
    key = variant
    suffix = 2
    while key in valid_links:
        key = '%s#%s' % (variant, suffix)
        suffix += 1
    valid_links[key] = {'series': series, 'variant': variant}
    return key


def _prefer_release_url(candidates, preferred_url):
    if not preferred_url:
        return candidates
    preferred = str(preferred_url).rstrip('/')
    return sorted(
        candidates,
        key=lambda item: 0
        if _release_candidate_key(item) == preferred else 1,
    )


def _active_quality_candidate(issueid):
    if not issueid:
        return None
    try:
        from mylar import quality
        return quality.active_upgrade(issueid)
    except Exception as error:
        logger.warn(
            '[QUALITY-UPGRADE] Unable to read active candidate context: %s',
            error,
        )
        return None


def _record_quality_options(
    issueid, mainlink, valid_links, pack=False, comicinfo=None
):
    try:
        from mylar import quality
        options = []
        paths = []
        for section_key, section in valid_links.items():
            links = section.get('links') or []
            if not links:
                continue
            variant = section.get('variant') or section_key.split('#', 1)[0]
            options.append({
                'variant': variant,
                'size': section.get('size') or links[0].get('size'),
                'hosts': [link.get('site') for link in links if link.get('site')],
            })
            for link in links:
                link_type = link_type_for_site(link.get('site'))
                paths.append({
                    'variant': variant,
                    'size': section.get('size') or link.get('size'),
                    'host': link.get('site'),
                    'link_type': link_type,
                    'wrapper_url': link.get('links'),
                    'native_supported': native_link_type_available(link_type),
                    'availability_state': 'advertised',
                    'reason': (
                        'advertised by GetComics'
                        if native_link_type_available(link_type)
                        else 'advertised but no native Mylar downloader is configured'
                    ),
                })
        quality.record_candidate_options(
            issueid, mainlink, options, paths=paths
        )
        if pack and comicinfo:
            requested = str(comicinfo[0].get('IssueNumber') or '').strip()
            if re.fullmatch(r'0*\d+', requested):
                matching_ranges = set()
                matching_links = []
                for section in valid_links.values():
                    for link in section.get('links') or []:
                        issue_range = _issue_range_from_release(
                            link.get('issues'), link.get('series')
                        )
                        if issue_range and int(requested) in issue_range:
                            matching_ranges.add(
                                (issue_range[0], issue_range[-1])
                            )
                            matching_links.append(link)
                if len(matching_ranges) == 1:
                    first_issue, last_issue = next(iter(matching_ranges))
                    year = next((
                        str(link.get('year') or '').strip()
                        for link in matching_links if link.get('year')
                    ), '')
                    title = '%s #%s - %s%s' % (
                        comicinfo[0].get('ComicName'), first_issue, last_issue,
                        ' (%s)' % year if year else '',
                    )
                    quality.record_pack_candidate_siblings(
                        issueid, mainlink, title, first_issue, last_issue
                    )
    except Exception as error:
        logger.warn(
            '[QUALITY-UPGRADE] Unable to record advertised variants: %s', error
        )


def _record_quality_selection(issueid, mainlink, link, only_if_empty=False):
    try:
        from mylar import quality
        variant = str(link.get('site_type') or 'normal').split(':', 1)[0]
        quality.record_candidate_selection(
            issueid,
            mainlink,
            variant,
            link.get('size'),
            link_type_for_site(link.get('site')),
            only_if_empty=only_if_empty,
            path_url=link.get('links'),
        )
    except Exception as error:
        logger.warn(
            '[QUALITY-UPGRADE] Unable to record selected variant: %s', error
        )


def _known_quality_candidate_links(issueid, mainlink, series):
    """Return issue-scoped native paths learned by the quality path probe."""
    try:
        from mylar import quality
        attempt = quality.active_upgrade(issueid)
        candidate_url = attempt['candidate_url'] if attempt else mainlink
        rows = quality.candidate_paths(issueid, candidate_url)
    except Exception as error:
        logger.warn(
            '[QUALITY-UPGRADE] Unable to load probed candidate paths: %s',
            error,
        )
        return []
    links = []
    for path in rows:
        if not path.get('wrapper_url') or not int(
            path.get('native_supported') or 0
        ):
            continue
        # Only path-probe outcomes are authoritative enough to merge into a
        # parsed release.  ``advertised`` merely means a link appeared in the
        # page HTML and may belong to a related/nearby release section.
        if path.get('availability_state') not in ('available', 'live'):
            continue
        if path.get('download_state') not in (None, 'untried'):
            continue
        site = str(path.get('host') or '').strip().casefold()
        if link_type_for_site(site) != path.get('link_type'):
            continue
        links.append({
            'series': series,
            'site': site,
            'year': None,
            'issues': None,
            'size': path.get('advertised_size'),
            'links': path['wrapper_url'],
            'pack': True,
            'site_type': '%s:%s' % (
                path.get('variant') or 'normal', site
            ),
            'release_group': path.get('variant') or 'normal',
            'quality_probed': True,
        })
    return links


def _without_rejected_quality_paths(downloads, candidate_url):
    """Remove paths whose exact archive section proved to be wrong content."""
    from mylar import quality
    return [
        item for item in downloads
        if not quality.candidate_path_rejected(
            candidate_url, item.get('links')
        )
    ]


def _getcomics_candidate_identity(candidate):
    """Return a stable identity for redirects whose encrypted URL rotates."""
    if not candidate:
        return None
    fields = []
    for key in ('series', 'year', 'issues', 'size'):
        value = candidate.get(key)
        fields.append(' '.join(str(value or '').lower().split()))
    if not any(fields):
        return None
    return hashlib.sha256('\x1f'.join(fields).encode('utf-8')).hexdigest()


def getcomics_candidate_failure(link_type, link, candidate=None):
    """Return a log-safe identity for one failed GetComics mirror."""
    candidate_key = None
    if link:
        candidate_key = hashlib.sha256(
            str(link).encode('utf-8')
        ).hexdigest()
    return {
        'link_type': canonical_link_type(link_type),
        'candidate_key': candidate_key,
        'candidate_identity': _getcomics_candidate_identity(candidate),
    }


def _getcomics_candidate_failed(download, failures):
    """Return whether this exact mirror, or its legacy host, already failed."""
    if not failures:
        return False

    link_type = link_type_for_site(download.get('site'))
    candidate = getcomics_candidate_failure(
        link_type, download.get('links')
    )
    for failure in failures:
        if isinstance(failure, dict):
            failed_type = canonical_link_type(failure.get('link_type'))
            if failed_type != link_type:
                continue
            failed_identity = failure.get('candidate_identity')
            if failed_identity is not None:
                if failed_identity == _getcomics_candidate_identity(download):
                    return True
                continue
            failed_key = failure.get('candidate_key')
            if failed_key is None and failure.get('link'):
                failed_key = getcomics_candidate_failure(
                    failed_type, failure['link']
                )['candidate_key']
            if failed_key is None or failed_key == candidate['candidate_key']:
                return True
        elif canonical_link_type(failure) == link_type:
            return True
    return False


def _parse_legacy_issue_pack_links(
    soup, include_mirrors=False, include_jd2=False
):
    """Parse bounded issue sub-packs from legacy collection-page lists."""
    heading = next(
        (
            node
            for node in soup.find_all('h3')
            if 'regular issues' in node.get_text(' ', strip=True).lower()
        ),
        None,
    )
    issue_list = heading.find_next_sibling('ul') if heading is not None else None
    if issue_list is not None:
        # A Regular Issues section can be split across several sibling lists,
        # usually separated by h4 range headings.  Stopping after the first
        # list silently hid later sub-packs (for example Fables #101-149).
        # Stay within this h3 section so TPB and extras lists are not mixed in.
        issue_lists = []
        for node in heading.find_next_siblings():
            if node.name == 'h3':
                break
            if node.name == 'ul':
                issue_lists.append(node)
        items = [
            item
            for current_list in issue_lists
            for item in current_list.find_all('li', recursive=False)
        ]
    else:
        # Older collection pages often expose issue packs in an unlabelled list.
        items = soup.find_all('li')

    links = []
    for item in items:
        label = item.get_text(' ', strip=True)
        issue_range = _issue_range_from_release(label)
        if issue_range is None:
            continue

        download_links = [
            (anchor, _getcomics_anchor_site(anchor))
            for anchor in item.find_all('a', href=True)
        ]
        download_links = [
            (anchor, site)
            for anchor, site in download_links
            if (
                site is not None
                and 'sh.st' not in anchor['href']
                and queueable_link_type(site, jd2_available=include_jd2)
            )
        ]
        if not download_links:
            continue
        if not include_mirrors:
            download_links = download_links[:1]

        year_match = re.search(
            r'\(((?:19|20)\d{2}(?:\s*-\s*(?:19|20)\d{2})?)\)', label
        )
        size_match = re.search(r'\(([\d.]+\s*(?:MB|GB))\)', label, re.IGNORECASE)
        for download_link, site in download_links:
            links.append(
                {
                    'series': label.split(' (', 1)[0].strip(),
                    'site': site,
                    'year': year_match.group(1) if year_match else None,
                    'issues': '#%s - %s' % (issue_range[0], issue_range[-1]),
                    'size': size_match.group(1) if size_match else None,
                    'links': download_link['href'],
                    'pack': True,
                }
            )
    # The section parser can rediscover the same list item with its full
    # ``Link 1 | Link 2`` text appended to the label.  Compare normalized
    # series identities so one archive does not become two ambiguous matches.
    seen = {(_pack_series_key(link['series']), link['links']) for link in links}
    for link in _parse_legacy_section_pack_links(soup):
        key = (_pack_series_key(link['series']), link['links'])
        if key not in seen:
            seen.add(key)
            links.append(link)
    for link in _parse_legacy_collection_contents(soup):
        key = (_pack_series_key(link['series']), link['links'])
        if key not in seen:
            seen.add(key)
            links.append(link)
    for link in _parse_legacy_exact_issue_links(soup):
        key = (_pack_series_key(link['series']), link['links'])
        if key not in seen:
            seen.add(key)
            links.append(link)
    return links


def _response_download_filename(response):
    """Return a decoded filename from a streamed direct-download response."""
    disposition = str(
        getattr(response, 'headers', {}).get('Content-Disposition') or ''
    )
    match = re.search(
        r"filename\*?=(?:UTF-8'')?[\"']?([^\"';]+)",
        disposition,
        re.IGNORECASE,
    )
    if match is not None:
        filename = match.group(1).strip()
    else:
        filename = os.path.basename(
            urllib.parse.urlparse(getattr(response, 'url', '') or '').path
        )
    previous = None
    while filename and filename != previous:
        previous = filename
        filename = urllib.parse.unquote(filename)
    return filename or None


def _select_named_legacy_pack_member(links, issue_title, resolve_filename):
    """Resolve a uniquely named file hidden behind an advertised pack range.

    Some legacy GetComics pages place several individual graphic novels under
    one ``#1-4`` heading.  Their wrapper links are indistinguishable in HTML,
    but the main server exposes each actual filename in redirect headers.  A
    unique title-token match is positive exact-member evidence.
    """
    title_tokens = {
        token for token in re.findall(r'[a-z0-9]+', str(issue_title).casefold())
        if token not in ('a', 'an', 'the', 'and', 'of')
    }
    candidates = [
        link for link in links
        if link_type_for_site(link.get('site')) == 'GC-Main'
    ]
    if not title_tokens or len(candidates) < 2:
        return None
    matches = []
    for link in candidates:
        try:
            filename = resolve_filename(link.get('links'))
        except Exception:
            continue
        filename_tokens = set(
            re.findall(r'[a-z0-9]+', str(filename or '').casefold())
        )
        if title_tokens.issubset(filename_tokens):
            selected = dict(link)
            selected.update({
                'series': os.path.splitext(str(filename))[0],
                'issues': None,
                'pack': False,
            })
            matches.append(selected)
    return matches[0] if len(matches) == 1 else None


def _parse_legacy_exact_issue_links(soup):
    """Parse exact issue downloads embedded beside a broader legacy pack."""
    links = []
    for strong in soup.find_all('strong'):
        label = strong.get_text(' ', strip=True)
        match = re.match(r'^(.*?)\s+#\s*(\d{1,4})\s*$', label)
        if match is None:
            continue

        details = strong.parent.get_text(' ', strip=True)
        download_link = None
        node = strong.parent.find_next_sibling()
        while node is not None and node.name != 'hr':
            competing_heading = node.find('strong')
            if competing_heading is not None:
                competing_label = competing_heading.get_text(' ', strip=True)
                if (
                    _parse_issue_pack_title(competing_label) is not None
                    or re.match(
                        r'^.*?\s+#\s*\d{1,4}\s*$', competing_label
                    )
                ):
                    break
            download_link = next(
                (
                    anchor
                    for anchor in node.find_all('a', href=True)
                    if any(
                        marker in (
                            '%s %s'
                            % (
                                anchor.get('title', ''),
                                anchor.get_text(' ', strip=True),
                            )
                        ).lower()
                        for marker in ('download now', 'main server', 'link 1')
                    )
                ),
                None,
            )
            if download_link is not None:
                break
            node = node.find_next_sibling()
        if download_link is None:
            continue

        issue_number = int(match.group(2))
        year_match = re.search(
            r'\bYear\s*:\s*((?:19|20)\d{2})\b', details, re.IGNORECASE
        )
        size_match = re.search(
            r'\bSize\s*:\s*([\d.]+\s*(?:MB|GB))', details, re.IGNORECASE
        )
        links.append({
            'series': label,
            'site': 'download now',
            'year': year_match.group(1) if year_match else None,
            'issues': '#%s - %s' % (issue_number, issue_number),
            'size': size_match.group(1) if size_match else None,
            'links': download_link['href'],
            'pack': False,
        })
    return links


def _parse_legacy_section_pack_links(soup):
    """Parse pack headings whose download buttons live in following paragraphs."""
    links = []
    for strong in soup.find_all('strong'):
        label = strong.get_text(' ', strip=True)
        parsed = _parse_issue_pack_title(label)
        if parsed is None:
            continue

        download_links = []
        for node in strong.find_all_next(['strong', 'a', 'hr']):
            if node is strong:
                continue
            if node.name == 'hr':
                break
            if node.name == 'strong' and _parse_issue_pack_title(
                node.get_text(' ', strip=True)
            ) is not None:
                break
            if node.name != 'a' or not node.get('href'):
                continue
            site = _getcomics_anchor_site(node)
            if (
                site is not None
                and 'sh.st' not in node['href']
                and queueable_link_type(site)
            ):
                download_links.append((node['href'], site))
        if not download_links:
            continue

        details = strong.parent.get_text(' ', strip=True)
        size_match = re.search(r'([\d.]+\s*(?:MB|GB))', details, re.IGNORECASE)
        links.extend(
            {
                'series': label,
                'site': site,
                'year': parsed['year'],
                'issues': parsed['issues'],
                'size': size_match.group(1) if size_match else None,
                'links': download_link,
                'pack': True,
            }
            for download_link, site in download_links
        )
    return links


def _parse_legacy_collection_contents(soup):
    """Map an archive's advertised contents to its preceding download button."""
    links = []
    for issue_list in soup.find_all('ul'):
        contents = []
        for item in issue_list.find_all('li', recursive=False):
            label = item.get_text(' ', strip=True)
            parsed = _parse_issue_pack_title(label)
            if parsed is not None:
                contents.append((label, parsed))
        if not contents:
            continue

        download_link = None
        for node in issue_list.find_all_previous(['a', 'hr']):
            if node.name == 'hr':
                break
            marker = '%s %s' % (
                node.get('title', ''),
                node.get_text(' ', strip=True),
            )
            if any(
                candidate in marker.lower()
                for candidate in ('download now', 'main server', 'link 1')
            ):
                download_link = node
                break
        if download_link is None:
            continue

        size_match = None
        collection_series = None
        for node in download_link.find_all_previous(['p', 'hr']):
            if node.name == 'hr':
                break
            if node in download_link.parents:
                continue
            size_match = re.search(
                r'([\d.]+\s*(?:MB|GB))',
                node.get_text(' ', strip=True),
                re.IGNORECASE,
            )
            if size_match is not None:
                heading = node.find('strong')
                if heading is not None:
                    collection_series = re.sub(
                        r'\s*\(collection\).*$',
                        '',
                        heading.get_text(' ', strip=True),
                        flags=re.IGNORECASE,
                    )
                break
        for label, parsed in contents:
            # The page's primary series also has its own bounded download section;
            # retaining the collection copy would make that safer choice ambiguous.
            if collection_series and _pack_series_key(
                label
            ) == _pack_series_key(collection_series):
                continue
            links.append(
                {
                    'series': label,
                    'site': 'download now',
                    'year': parsed['year'],
                    'issues': parsed['issues'],
                    'size': size_match.group(1) if size_match else None,
                    'links': download_link['href'],
                    'pack': True,
                }
            )
    return links


def _collection_title_tokens(value):
    """Return the identifying words from a collection item title."""
    normalized = _normalize_getcomics_text(value).lower()
    normalized = re.sub(r'\b(?:19|20)\d{2}\b', ' ', normalized)
    words = re.findall(r'[a-z0-9]+', normalized)
    ignored = {
        'free', 'comic', 'book', 'day', 'fcbd', 'special', 'edition',
        'the', 'and', 'issue', 'vol', 'volume',
    }
    return {
        str(int(word)) if word.isdigit() else word
        for word in words
        if word not in ignored
    }


_INDEXED_COLLECTION_SOURCES = (
    {
        'url': (
            'https://getcomics.org/marvel/'
            'ultimate-marvel-universe-collection-2000-2015/'
        ),
        'title_pattern': r'^(?:ultimate\b|ultimatum\b)',
        'first_year': 2000,
        'last_year': 2015,
    },
)


_REMOTE_ZIP_COLLECTION_SOURCES = (
    {
        'archive_url': (
            'https://light.getcomics.info/Comics%20Marvel/U%20-%20Z/'
            'Ultimate%20Comics%20Ultimates_/Marvel%20Ultimate%20Comics/'
            '1%29Marvel%20Ultimate%20Universe%20%282000-2009%29%20-%20Part%201.zip'
        ),
        'discovery_url': (
            'https://getcomics.org/marvel/'
            'marvel-ultimate-comics-collection/'
        ),
        'title_pattern': r'^(?:ultimate\b|ultimatum\b)',
        'first_year': 2000,
        'last_year': 2009,
        # An exact member is useful; another aggregate hidden inside the ZIP
        # is not. Keep this fallback bounded even if the provider index changes.
        'max_member_size': 256 * 1024 * 1024,
    },
    {
        'archive_url': (
            'https://six.comicfiles.ru/Marvel/P%20-%20T/Secret%20Empire/'
            'Secret%20Empire%20%28001-010%2BFCBD%29%20%282017%29%20'
            'GetComics.INFO.zip'
        ),
        'discovery_url': (
            'https://getcomics.org/marvel/'
            'secret-empire-1-10-fcbd-2017/'
        ),
        'title_pattern': (
            r'^free\s+comic\s+book\s+day\s+2017.*secret\s+empire'
        ),
        'first_year': 2017,
        'last_year': 2017,
        'max_member_size': 128 * 1024 * 1024,
        # This provider names the one-shot with its issue before release tags,
        # rather than at the end. The source scope and full filename pattern
        # together remain stricter than a fuzzy collection match.
        'member_pattern': (
            r'^Free Comic Book Day 2017\s*-\s*Secret Empire\s+0*1\s+'
            r'\(FCBD 2017\).*\.cbz$'
        ),
    },
)


def _remote_zip_collection_sources(comicname, year):
    """Return byte-range archives eligible for an exact title and year."""
    try:
        requested_year = int(str(year)[:4])
    except (TypeError, ValueError):
        return []
    normalized = _normalize_getcomics_text(comicname)
    return [
        source
        for source in _REMOTE_ZIP_COLLECTION_SOURCES
        if (
            source['first_year'] <= requested_year <= source['last_year']
            and re.search(
                source['title_pattern'], normalized, re.IGNORECASE
            )
        )
    ]


def _select_remote_zip_member(
    members, comicname, issue, year, max_member_size, member_pattern=None
):
    """Select one exact comic member from a remote provider ZIP.

    The archive listing is discovery evidence, not permission to guess. A
    member must be a bounded comic archive, name the watched publication year,
    and match the complete watched series key. A numberless member is accepted
    only for issue #1, which covers provider-named one-shots. Ambiguity fails
    closed.
    """
    try:
        requested_issue = int(str(issue))
    except (TypeError, ValueError):
        return None
    requested_year = str(year)[:4]
    if not re.match(r'^(?:19|20)\d{2}$', requested_year):
        return None
    requested_key = _pack_series_key(comicname)
    if not requested_key:
        return None

    matches = []
    for member in members:
        filename = getattr(member, 'filename', '')
        if not filename or getattr(member, 'is_dir', lambda: False)():
            continue
        basename = os.path.basename(filename)
        stem, extension = os.path.splitext(basename)
        if extension.lower() not in ('.cbz', '.cbr', '.cb7', '.pdf'):
            continue
        if re.search(
            r'\b(?:panini|omnibus|deluxe|hardcover|collection|tpb|hc)\b',
            stem,
            re.IGNORECASE,
        ):
            continue
        size = getattr(member, 'file_size', 0)
        crc = getattr(member, 'CRC', 0)
        if not size or size > max_member_size or not crc:
            continue
        years = re.findall(r'(?<!\d)((?:19|20)\d{2})(?!\d)', stem)
        if requested_year not in years:
            continue

        if member_pattern is not None:
            if requested_issue != 1 or re.fullmatch(
                member_pattern, basename, re.IGNORECASE
            ) is None:
                continue
            matches.append(member)
            continue

        comparable = re.sub(
            r'\(\s*%s\s*\)' % re.escape(requested_year),
            ' ',
            stem,
            flags=re.IGNORECASE,
        ).strip()
        issue_match = re.search(
            r'(?:\s+#?\s*0*(\d{1,4}))$', comparable
        )
        if issue_match is None:
            if requested_issue != 1:
                continue
        else:
            if int(issue_match.group(1)) != requested_issue:
                continue
            comparable = comparable[:issue_match.start()].strip()

        if _pack_series_key(comparable) != requested_key:
            continue
        matches.append(member)

    if len(matches) != 1:
        return None
    member = matches[0]
    return {
        'member': member.filename,
        'filename': os.path.basename(member.filename),
        'size': member.file_size,
        'crc': member.CRC,
    }


def _indexed_collection_source_urls(comicname, year):
    """Return aggregate pages eligible for a narrowly scoped title/year.

    These are provider-maintained indexes with individually bounded downloads,
    not omnibus links.  A URL is only a discovery hint: the page parser still
    has to prove an exact series and issue range before it can be returned.
    """
    try:
        requested_year = int(str(year)[:4])
    except (TypeError, ValueError):
        return []
    normalized = _normalize_getcomics_text(comicname)
    return [
        source['url']
        for source in _INDEXED_COLLECTION_SOURCES
        if (
            source['first_year'] <= requested_year <= source['last_year']
            and re.search(
                source['title_pattern'], normalized, re.IGNORECASE
            )
        )
    ]


def _catalog_collection_title_matches(title, comicname):
    """Return whether a catalog title is an exact-series collection page.

    Sitemap titles are only discovery hints.  Keep this deliberately narrow;
    the canonical page parser must still prove a bounded issue range before a
    result can be returned.
    """
    normalized = _normalize_getcomics_text(title)
    match = re.match(
        r'^(.*?)\s+(?:\(\s*)?(?:the\s+)?(?:complete\s+)?'
        r'(?:collection|collected\s+stories)(?:\s*\))?'
        r'(?:\s*\((?:19|20)\d{2}(?:\s*-\s*(?:19|20)\d{2})?\))?\s*$',
        normalized,
        re.IGNORECASE,
    )
    if bool(
        match
        and _pack_series_key(match.group(1)) == _pack_series_key(comicname)
    ):
        return True

    # Sitemap-derived catalog titles lose range punctuation. Admit an exact
    # series prefix followed immediately by a bounded numeric run (for
    # example ``Y The Last Man 1 60 Volume 1 10 Extras``). This is only a
    # discovery hint: the canonical page parser below must still prove one
    # exact-series download subrange containing the requested issue.
    title_slug = _getcomics_slug(normalized)
    series_slug = _getcomics_slug(comicname)
    if not title_slug.startswith(series_slug + '-'):
        return False
    remainder = title_slug[len(series_slug) + 1:]
    # Volume-qualified series pages commonly put the publication volume
    # before the issue run (``Wolverine Vol 3 1 90 Annuals``).  Treat that
    # marker as part of the discovery hint; the canonical page parser and
    # downstream year/volume checks still have to prove the actual download.
    range_match = re.match(
        r'^(?:vol(?:ume)?-0*\d+-)?0*(\d+)-0*(\d+)(?:-|$)',
        remainder,
    )
    if range_match is None:
        return False
    first = int(range_match.group(1))
    last = int(range_match.group(2))
    # A normal single-issue title followed by its publication year loses the
    # punctuation in the sitemap slug (``Wolverine #25 (2026)`` becomes
    # ``wolverine-25-2026``).  Do not let those false ranges consume the
    # bounded collection-page inspection budget.
    return last > first and not 1900 <= last <= 2099


def _catalog_collection_series_key(label):
    """Normalize a collection's ``Series Vol. 1-5`` range label."""
    parsed = _parse_issue_pack_title(label)
    series = parsed['series'] if parsed is not None else label
    series = re.sub(
        r'\bvol(?:ume)?\.?\s*$', '', str(series), flags=re.IGNORECASE
    ).strip()
    return _pack_series_key(series)


def _fcbd_collection_result(title, query):
    """Represent a yearly FCBD collection as the exact watched special.

    Older GetComics FCBD pages expose each book as an individual link, while
    newer pages expose a bounded archive plus an explicit file list. The
    release title itself therefore cannot match a watched ComicVine title. We
    only synthesize a searchable issue when both sides explicitly name the
    same FCBD year; the release-page parser still has to prove that the
    requested title is present before anything is queued.
    """
    comicname = (query or {}).get('comicname')
    issue = (query or {}).get('issue')
    requested_year = str((query or {}).get('year') or '')
    if not comicname or issue in (None, 'None'):
        return None
    if not re.search(
        r'\b(?:fcbd|free\s+comic\s+book\s+day)\b',
        comicname,
        re.IGNORECASE,
    ):
        return None

    collection = re.search(
        r'\bFCBD\s*((?:19|20)\d{2})\b.*\bCollection\b',
        _normalize_getcomics_text(title),
        re.IGNORECASE,
    )
    if collection is None or collection.group(1) != requested_year:
        return None

    return {
        'title': '%s #%s (%s)' % (comicname, issue, requested_year),
        'filename': title,
        'series': comicname,
        'year': requested_year,
        'pack': False,
        'volume': None,
        'annuals': False,
        'gc_booktype': 'issue',
        'issues': None,
    }


def _fcbd_special_core(comicname, year=None):
    """Return the publisher-facing title embedded in a watched FCBD name."""
    normalized = _normalize_getcomics_text(comicname)
    if not re.search(
        r'\b(?:FCBD|Free\s+Comic\s+Book\s+Day)\b',
        normalized,
        re.IGNORECASE,
    ):
        return None
    match = re.match(
        r'^Free\s+Comic\s+Book\s+Day\s+(?:19|20)\d{2}\s*'
        r'[\(\[:\-]*\s*(.*?)\s*[\)\]]*$',
        normalized,
        re.IGNORECASE,
    )
    if match is not None and match.group(1):
        return match.group(1).strip()

    core = re.sub(
        r'\bFCBD\b(?:\s+Special\s+Edition)?(?:\s*:\s*(?:19|20)\d{2})?',
        ' ',
        normalized,
        flags=re.IGNORECASE,
    )
    if year:
        core = re.sub(r'\b%s\b' % re.escape(str(year)), ' ', core)
    core = re.sub(r'\s+', ' ', core).strip(' ()[]:-')
    return core or None


def _fcbd_exact_result(title, query):
    """Match alternate publisher naming for an exact FCBD one-shot."""
    comicname = (query or {}).get('comicname')
    issue = (query or {}).get('issue')
    year = str((query or {}).get('year') or '')
    core = _fcbd_special_core(comicname, year)
    normalized = _normalize_getcomics_text(title)
    if not core or issue in (None, 'None'):
        return None
    if not re.search(r'\bFCBD\b', normalized, re.IGNORECASE):
        return None
    if year not in normalized or _parse_issue_pack_title(normalized) is not None:
        return None

    requested = _collection_title_tokens(core)
    candidate = _collection_title_tokens(normalized)
    if not requested or not requested.issubset(candidate):
        return None
    explicit_issue = re.search(r'#\s*(\d{1,4})\b', normalized)
    if explicit_issue is not None:
        try:
            if int(explicit_issue.group(1)) != int(str(issue)):
                return None
        except (TypeError, ValueError):
            return None

    return {
        'title': '%s #%s (%s)' % (comicname, issue, year),
        'filename': title,
        'series': comicname,
        'year': year,
        'pack': False,
        'volume': None,
        'annuals': False,
        'gc_booktype': 'issue',
        'issues': None,
    }


def _fcbd_exact_queries(comicname, issue, year):
    """Return narrow publisher-title queries for an FCBD special."""
    core = _fcbd_special_core(comicname, year)
    if not core or issue in (None, 'None'):
        return []
    queries = [
        '%s #%s FCBD %s' % (core, issue, year),
        '%s FCBD %s' % (core, year),
    ]
    return list(dict.fromkeys(queries))


def _oneoff_alias_queries(comicname, issue, year, oneoff=False):
    """Try a narrowly relaxed title for common publisher-brand adjectives."""
    if not oneoff or issue in (None, 'None'):
        return []
    return [
        '%s #%s (%s)' % (alias, issue, year)
        for alias in _oneoff_alias_comicnames(comicname, oneoff, year)
    ]


def _oneoff_alias_result(title, query, oneoff=False):
    """Accept an exact title differing only by one approved safe alias."""
    parsed = _parse_issue_pack_title(title)
    if parsed is not None or re.search(
        r'\b(?:TPB|HC|GN|omnibus|collection|deluxe|panini)\b',
        str(title),
        re.IGNORECASE,
    ):
        return None

    issue = str((query or {}).get('issue') or '')
    year = str((query or {}).get('year') or '')
    issue_match = re.search(r'#\s*(\d{1,4})\b', str(title))
    try:
        issue_matches = (
            issue_match is not None
            and int(issue_match.group(1)) == int(issue)
        )
    except (TypeError, ValueError):
        issue_matches = False
    try:
        numberless_issue_one = (
            bool(oneoff) and issue_match is None and int(issue) == 1
        )
    except (TypeError, ValueError):
        numberless_issue_one = False
    title_year = re.search(
        r'\(\s*((?:19|20)\d{2})\s*\)\s*$', str(title)
    )
    if (
        not issue
        or not year
        or not (issue_matches or numberless_issue_one)
        or (
            title_year is not None
            and title_year.group(1) != year
        )
        or (title_year is None and not numberless_issue_one)
    ):
        return None

    candidate_name = re.sub(r'#\s*\d{1,4}\b', ' ', str(title))
    candidate_name = re.sub(
        r'\(\s*(?:19|20)\d{2}\s*\)', ' ', candidate_name
    ).strip(' -')
    requested_name = (query or {}).get('comicname')
    allowed_names = [requested_name]
    allowed_names.extend(
        _oneoff_alias_comicnames(requested_name, oneoff, year)
    )
    if _pack_series_key(candidate_name) not in {
        _pack_series_key(name) for name in allowed_names if name
    }:
        return None

    comicname = query['comicname']
    matched_year = title_year.group(1) if title_year is not None else None
    return {
        'title': (
            '%s #%s (%s)' % (comicname, issue, matched_year)
            if matched_year is not None
            else '%s #%s' % (comicname, issue)
        ),
        'filename': title,
        'series': comicname,
        'year': matched_year,
        'pack': False,
        'volume': None,
        'annuals': False,
        'gc_booktype': 'issue',
        'issues': None,
    }


def _fcbd_collection_query(comicname, year):
    """Return the narrow yearly-collection query for a watched FCBD book."""
    if not comicname or not re.search(
        r'\b(?:fcbd|free\s+comic\s+book\s+day)\b',
        str(comicname),
        re.IGNORECASE,
    ):
        return None
    if not re.match(r'^(?:19|20)\d{2}$', str(year or '')):
        return None
    return 'FCBD %s Collection' % year


def _fcbd_collection_source_urls(comicname, year):
    """Return canonical URL candidates for a yearly FCBD collection.

    GetComics has used several predictable slugs over the years.  These are
    only discovery hints: callers must still prove the canonical page URL,
    matching year, and a unique contained item or archive section.
    """
    if _fcbd_collection_query(comicname, year) is None:
        return []
    base = 'https://getcomics.org/other-comics/'
    return [
        '%sfcbd-%s-collection/' % (base, year),
        '%sfree-comic-book-day-fcbd-%s-collection/' % (base, year),
        '%sfree-comic-book-day-%s-collection/' % (base, year),
    ]


def _fcbd_collection_page_matches(soup, series_name, year=None):
    """Confirm that ``soup`` is the yearly FCBD page for this request."""
    title = soup.find('meta', property='og:title')
    if title is not None:
        title = title.get('content', '')
    else:
        heading = soup.find('h1')
        title = heading.get_text(' ', strip=True) if heading else ''
    return _fcbd_collection_result(
        title,
        {'comicname': series_name, 'issue': '1', 'year': year},
    ) is not None


def _weekly_pack_source_urls(is_info):
    """Return the dated GetComics weekly page nearest a store date.

    ComicVine normally records Tuesday as ``StoreDate`` while GetComics names
    its weekly page for Wednesday.  Keep the discovery window deliberately
    narrow: the next Wednesday, plus the supplied date when it is already a
    Wednesday.  The page parser still has to prove the exact title and issue.
    """
    raw_date = (is_info or {}).get('StoreDate')
    if raw_date in (None, '', '0000-00-00'):
        raw_date = (is_info or {}).get('IssueDate')
    try:
        release_date = datetime.datetime.strptime(
            str(raw_date)[:10], '%Y-%m-%d'
        ).date()
    except (TypeError, ValueError):
        return []

    days_until_wednesday = (2 - release_date.weekday()) % 7
    weekly_date = release_date + datetime.timedelta(
        days=days_until_wednesday
    )
    return [
        'https://getcomics.org/other-comics/%s-weekly-pack/'
        % weekly_date.isoformat()
    ]


def _weekly_pack_page_date(soup):
    """Return the ISO date from a canonical GetComics weekly-page title."""
    title = soup.find('meta', property='og:title')
    title = title.get('content', '') if title is not None else ''
    if not title:
        heading = soup.find('h1')
        title = heading.get_text(' ', strip=True) if heading else ''
    match = re.search(
        r'\b((?:19|20)\d{2})[.-](\d{2})[.-](\d{2})\s+Weekly\s+Pack\b',
        title,
        re.IGNORECASE,
    )
    if match is None:
        return None
    return '%s-%s-%s' % match.groups()


def _weekly_pack_exact_label(label, series_name, issue):
    """Return the provider label when it proves one exact requested issue."""
    normalized = _normalize_getcomics_text(label).split(':', 1)[0].strip()
    match = re.match(r'^(.*?)\s+#\s*([^\s(]+)', normalized)
    if match is None:
        # Standalone annuals are commonly listed without an explicit ``#1``
        # on weekly pages.  Require the exact annual release name and issue 1;
        # never extend this omission to ordinary series or later issues.
        if (
            normalize_issue(issue) == normalize_issue('1')
            and re.search(r'\bannual\b', series_name, re.IGNORECASE)
            and _pack_series_key(normalized) == _pack_series_key(series_name)
        ):
            return normalized
        return None
    def issue_key(value):
        return normalize_issue(value)

    if issue_key(issue) != issue_key(match.group(2)):
        return None
    if _pack_series_key(match.group(1)) != _pack_series_key(series_name):
        return None
    return normalized


def _trusted_persisted_remote_zip_url(value):
    """Accept only provider archive hosts previously persisted by Mylar."""
    try:
        parsed = urllib.parse.urlparse(str(value or ''))
    except (TypeError, ValueError):
        return None
    hostname = (parsed.hostname or '').lower().rstrip('.')
    try:
        explicit_port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != 'https'
        or not parsed.path
        or parsed.username
        or parsed.password
        or explicit_port is not None
    ):
        return None
    if not (
        hostname.endswith('.comicfiles.ru')
        or hostname.endswith('.getcomics.info')
    ):
        return None
    return parsed.geturl()


def _select_weekly_item_page(
    soup, series_name, issue, base_url='https://getcomics.org'
):
    """Return the unique canonical issue-page link advertised by a weekly list."""
    expected_host = urllib.parse.urlparse(base_url).netloc.lower()
    matches = []
    for item in soup.find_all('li'):
        if _weekly_pack_exact_label(
            item.get_text(' ', strip=True), series_name, issue
        ) is None:
            continue
        for anchor in item.find_all('a', href=True):
            marker = '%s %s' % (
                anchor.get('title', ''), anchor.get_text(' ', strip=True)
            )
            if 'download' not in marker.lower() or 'read online' in marker.lower():
                continue
            url = urllib.parse.urljoin(base_url.rstrip('/') + '/', anchor['href'])
            parsed = urllib.parse.urlparse(url)
            path_parts = [part for part in parsed.path.split('/') if part]
            if (
                parsed.scheme not in ('http', 'https')
                or parsed.netloc.lower() != expected_host
                or len(path_parts) < 2
                or path_parts[0] == 'dls'
            ):
                continue
            matches.append(
                urllib.parse.urlunparse(
                    (
                        parsed.scheme,
                        parsed.netloc,
                        parsed.path.rstrip('/') + '/',
                        '',
                        '',
                        '',
                    )
                )
            )
    matches = list(dict.fromkeys(matches))
    return matches[0] if len(matches) == 1 else None


def _select_weekly_pack_archive(soup, series_name, issue, source_date=None):
    """Select one publisher pack only when its file list proves the issue."""
    page_date = _weekly_pack_page_date(soup)
    if page_date is None or (source_date and page_date != source_date):
        return []

    exact_matches = []
    for item in soup.find_all('li'):
        label = _weekly_pack_exact_label(
            item.get_text(' ', strip=True), series_name, issue
        )
        if label is None:
            continue
        item_list = item.find_parent('ul')
        category_heading = (
            item_list.find_previous_sibling('h3') if item_list else None
        )
        if category_heading is None:
            continue
        # Older weekly pages commonly punctuate publisher headings as
        # ``DC COMICS:`` while the matching archive is named ``DC Week``.
        # Normalize the optional suffix and punctuation before constructing
        # the archive prefix; otherwise a proven exact issue is silently
        # discarded and the already-broken individual release is retried.
        category = re.sub(
            r'\s+COMICS\s*[:\-–—]*\s*$',
            '',
            category_heading.get_text(' ', strip=True),
            flags=re.IGNORECASE,
        ).strip(' :-–—')
        if category:
            exact_matches.append((category, label))
    if len(exact_matches) != 1:
        return []

    category, contained_item = exact_matches[0]
    jpg_heading = next(
        (
            heading
            for heading in soup.find_all('h3')
            if heading.get_text(' ', strip=True).upper() == 'JPG'
        ),
        None,
    )
    pack_list = jpg_heading.find_next_sibling('ul') if jpg_heading else None
    if pack_list is None:
        return []

    wanted_prefix = '%s %s Week' % (
        page_date.replace('-', '.'), category
    )
    matches = []
    for item in pack_list.find_all('li', recursive=False):
        label = item.get_text(' ', strip=True)
        if not label.casefold().startswith(wanted_prefix.casefold()):
            continue
        # Weekly pages can advertise the normal publisher archive alongside
        # a separately recompressed WebP edition with the same prefix.  The
        # normal archive is the canonical source and avoids turning one
        # proven pack into a false ambiguity.
        if re.search(r'\(\s*webp\s*\)', label, re.IGNORECASE):
            continue
        size_match = re.search(
            r'\(([\d.]+\s*(?:MB|GB))\)', label, re.IGNORECASE
        )
        links = []
        for anchor in item.find_all('a', href=True):
            site = _getcomics_anchor_site(anchor)
            if site is None or 'sh.st' in anchor['href']:
                continue
            links.append({
                'series': series_name,
                'site': site,
                'year': page_date[:4],
                'issues': None,
                'size': size_match.group(1) if size_match else None,
                'links': anchor['href'],
                'pack': False,
                'contained_item': contained_item,
            })
        if links:
            matches.append(links)
    return matches[0] if len(matches) == 1 else []


def _select_legacy_collection_archive(soup, series_name, year=None):
    """Select a bounded FCBD archive whose file list names the watched book."""
    requested = _collection_title_tokens(series_name)
    if not requested:
        return []

    matches = []
    for heading in soup.find_all('h3'):
        if heading.get_text(' ', strip=True).upper() != 'FILE LIST':
            continue
        file_list = heading.find_next_sibling('ul')
        if file_list is None:
            continue

        item_matches = []
        for item in file_list.find_all('li', recursive=False):
            label = item.get_text(' ', strip=True)
            candidate = _collection_title_tokens(label)
            if candidate and requested.issubset(candidate):
                item_matches.append((len(candidate - requested), label))
        if not item_matches:
            continue
        item_matches.sort(key=lambda match: match[0])
        if (
            len(item_matches) > 1
            and item_matches[0][0] == item_matches[1][0]
        ):
            continue

        download_container = None
        node = heading.find_previous_sibling()
        while node is not None:
            if node.name in ('h2', 'h3', 'hr'):
                break
            if any(
                _getcomics_anchor_site(anchor) is not None
                for anchor in node.find_all('a', href=True)
            ):
                download_container = node
                break
            node = node.find_previous_sibling()
        if download_container is None:
            continue

        details = download_container.get_text(' ', strip=True)
        size_match = re.search(
            r'([\d.]+\s*(?:MB|GB))', details, re.IGNORECASE
        )
        links = []
        for anchor in download_container.find_all('a', href=True):
            site = _getcomics_anchor_site(anchor)
            if site is None or 'sh.st' in anchor['href']:
                continue
            links.append({
                'series': series_name,
                'site': site,
                'year': year,
                'issues': None,
                'size': size_match.group(1) if size_match else None,
                'links': anchor['href'],
                'pack': False,
                'contained_item': item_matches[0][1],
            })
        if links:
            matches.append((item_matches[0][0], links))

    if not matches:
        return []
    matches.sort(key=lambda match: match[0])
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        return []
    return matches[0][1]


def _select_legacy_collection_item(soup, series_name, year=None):
    """Select an individually linked comic from a legacy collection page."""
    requested = _collection_title_tokens(series_name)
    if not requested:
        return []

    matches = []
    for item in soup.find_all('li'):
        label = item.get_text(' ', strip=True).split(':', 1)[0].strip()
        candidate = _collection_title_tokens(label)
        if not candidate or not requested.issubset(candidate):
            continue

        size_match = re.search(r'\(([\d.]+\s*(?:MB|GB))\)', label, re.IGNORECASE)
        links = []
        for anchor in item.find_all('a', href=True):
            site = _getcomics_anchor_site(anchor)
            if site is None:
                continue
            links.append(
                {
                    'series': label,
                    'site': site,
                    'year': year,
                    'issues': None,
                    'size': size_match.group(1) if size_match else None,
                    'links': anchor['href'],
                    'pack': False,
                }
            )
        if links:
            matches.append((len(candidate - requested), links))

    if not matches:
        return []
    matches.sort(key=lambda match: match[0])
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        return []
    return matches[0][1]


def _requested_comic_context(comicinfo, comicid, dbconn):
    """Recover watched-series context for fresh and persisted queue items."""
    try:
        requested_series = comicinfo[0].get('ComicName')
        requested_year = comicinfo[0].get('ComicYear')
    except (IndexError, TypeError, AttributeError):
        requested_series = requested_year = None
    if requested_series or not comicid:
        return requested_series, requested_year

    row = dbconn.selectone(
        'SELECT ComicName, ComicYear FROM comics WHERE ComicID=?', [comicid]
    ).fetchone()
    if row is None:
        return None, None
    return row['ComicName'], row['ComicYear']


def _prefer_pack_search(is_info):
    """Prefer pack discovery when enabled globally or for this watched series."""
    return bool(
        mylar.CONFIG.PACK_PRIORITY
        or (is_info is not None and is_info.get('allow_packs') is True)
    )


def _ddl_queue_id(
    release_id, comicid, is_pack, position=None, issue_range=None
):
    """Keep watched issues from colliding when one page serves many books."""
    queue_id = str(release_id)
    already_scoped = False
    if comicid:
        comic_scope = '-%s' % comicid
        already_scoped = (
            queue_id.endswith(comic_scope)
            or '%s-' % comic_scope in queue_id
        )
        if not already_scoped:
            queue_id = '%s%s' % (queue_id, comic_scope)
    if is_pack and issue_range:
        coverage = _issue_range_from_release(issue_range)
        if coverage:
            range_scope = '-%s-%s' % (coverage[0], coverage[-1])
            if not queue_id.endswith(range_scope):
                queue_id = '%s%s' % (queue_id, range_scope)
    if position is not None and not (
        already_scoped and queue_id.endswith('-%s' % position)
    ):
        queue_id = '%s-%s' % (queue_id, position)
    return queue_id


def _ddl_exact_member_queue_id(release_id, comicid, issueid):
    """Scope one release page's individually addressable member by IssueID."""
    queue_id = _ddl_queue_id(release_id, comicid, False)
    return _ddl_queue_id(queue_id, issueid, False)


def _ddl_retry_queue_id(record_id, position=1):
    """Reuse the persisted row for a retry instead of orphaning it."""
    if position == 1:
        return str(record_id)
    return '%s-retry-%s' % (record_id, position)


def _ddl_record_is_active(dbconn, record_id, retry_record_id=None):
    """Return whether another queue row already owns this release.

    A mirror retry deliberately reuses its original ``ddl_info`` row.  That
    row is still marked Downloading while the worker selects the replacement,
    so it must not be treated as a competing owner of itself.
    """
    if retry_record_id is not None and str(record_id) == str(retry_record_id):
        return False
    row = dbconn.selectone(
        'SELECT status FROM ddl_info WHERE ID=?', [record_id]
    ).fetchone()
    return row is not None and row['status'] in (
        'Queued', 'Downloading', 'Processing'
    )


def _release_candidate_key(candidate):
    """Return the stable release-page key for a verified search result."""
    try:
        entry = candidate.get('entry', candidate)
        value = entry.get('link') or entry.get('id')
    except AttributeError:
        return None
    if value is None:
        return None
    return str(value).rstrip('/')


def _release_candidate_is_failed(candidate, failed_release_keys):
    """Match exhausted releases by canonical URL or stable GetComics post ID."""
    key = _release_candidate_key(candidate)
    try:
        entry = candidate.get('entry', candidate)
        post_id = entry.get('id')
    except AttributeError:
        post_id = None
    if post_id is not None:
        # Search-page article IDs use ``post-123`` while persisted DDL rows
        # and page parsing use ``123``.  Normalize the presentation prefix so
        # a rejected page cannot re-enter as a supposedly fresh candidate and
        # prevent bounded weekly/collection fallbacks from running.
        post_id = re.sub(r'^post-', '', str(post_id)).strip()
    return bool(
        (key is not None and key in failed_release_keys)
        or (post_id is not None and 'id:%s' % post_id in failed_release_keys)
    )


def _failed_release_record_key(record_id):
    """Recover the candidate ID without collapsing hashed catalog IDs."""
    value = str(record_id or '')
    hashed = re.match(r'^((?:catalog|quality)-[0-9a-f]{16})(?:-|$)', value)
    if hashed:
        return hashed.group(1)
    return value.split('-', 1)[0]


def _failed_release_keys(issueid, comicid, dbconn=None):
    """Return exhausted release pages relevant to this issue or series."""
    if issueid is None and comicid is None:
        return set()
    myDB = dbconn or db.DBConnection()
    requested_issue = None
    if issueid is not None:
        for table in ('issues', 'annuals'):
            try:
                issue_row = myDB.selectone(
                    'SELECT Int_IssueNumber FROM %s WHERE IssueID=?' % table,
                    [issueid],
                ).fetchone()
            except Exception:
                issue_row = None
            if issue_row is not None:
                requested_issue = _issue_base_number(
                    issue_row['Int_IssueNumber']
                )
                break
    try:
        rows = myDB.select(
            "SELECT ID, mainlink, updated_date, pack, issues, series "
            "FROM ddl_info WHERE "
            "status='Failed' AND (comicid=? OR issueid=?)",
            [comicid, issueid],
        )
    except Exception as err:
        logger.warn(
            '[DDL-CANDIDATES] Unable to read exhausted release history: %s',
            err,
        )
        return set()
    failed = set()
    cooldown_start = datetime.datetime.now() - datetime.timedelta(hours=6)
    for row in rows:
        try:
            failed_pack = bool(row['pack'])
        except (KeyError, TypeError, IndexError):
            failed_pack = False
        if failed_pack and requested_issue is not None:
            failed_range = _issue_range_from_release(
                row['issues'], row['series']
            )
            if failed_range and requested_issue not in failed_range:
                # One GetComics page can expose several independent bounded
                # downloads. Exhausting #21-40 must not suppress #41-60.
                continue
        try:
            updated_date = row['updated_date']
        except (KeyError, TypeError, IndexError):
            updated_date = None
        if updated_date:
            try:
                if datetime.datetime.strptime(
                    str(updated_date), '%Y-%m-%d %H:%M'
                ) < cooldown_start:
                    continue
            except ValueError:
                pass
        if row['mainlink']:
            failed.add(str(row['mainlink']).rstrip('/'))
        try:
            record_id = row['ID']
        except (KeyError, TypeError):
            record_id = None
        if record_id:
            failed.add('id:%s' % _failed_release_record_key(record_id))
    return failed


def _prioritize_release_candidates(
    candidates, failed_release_keys, prefer_pack=False
):
    """Put fresh matching releases before previously exhausted releases."""
    unique = []
    seen = set()
    for candidate in candidates:
        key = _release_candidate_key(candidate)
        if key is not None and key in seen:
            continue
        if key is not None:
            seen.add(key)
        unique.append(candidate)

    by_pack = sorted(
        unique,
        key=itemgetter('pack'),
        reverse=prefer_pack,
    )
    fresh = [
        candidate
        for candidate in by_pack
        if not _release_candidate_is_failed(candidate, failed_release_keys)
    ]
    exhausted = [
        candidate
        for candidate in by_pack
        if _release_candidate_is_failed(candidate, failed_release_keys)
    ]
    return fresh + exhausted


def _search_page_limit(queryline, query, is_info):
    """Bound only the broad title-only fallback for numbered issues."""
    if (
        is_info is not None
        and is_info.get('chktpb') == 0
        and queryline.strip().casefold()
        == str(query.get('comicname', '')).strip().casefold()
    ):
        return 5
    return None


def _select_remote_zip_label_member(members, label, max_member_size):
    """Select one archive member proven by a provider's exact issue label."""
    requested = _collection_title_tokens(label)
    ranked = []
    for member in members:
        filename = getattr(member, 'filename', '')
        size = getattr(member, 'file_size', 0)
        try:
            size = int(size)
        except (TypeError, ValueError):
            continue
        if (
            not filename
            or _cover_only_pack_member(filename)
            or os.path.splitext(filename)[1].lower()
            not in ('.cbz', '.cbr', '.cb7', '.pdf')
            or not 0 < size <= max_member_size
        ):
            continue
        tokens = _collection_title_tokens(filename)
        missing = requested - tokens
        # Provider filenames occasionally omit one connective series word
        # (for example "Tour") while the weekly page's exact file list keeps
        # it.  Permit one non-numeric omission only inside this already
        # publisher/date-bounded pack, then still require one unique best
        # member.  Never relax the requested issue number.
        if requested and len(missing) <= 1 and not any(
            token.isdigit() for token in missing
        ):
            ranked.append((
                len(missing), len(tokens - requested), filename.lower(), member
            ))
    ranked.sort(key=lambda item: (item[0], item[1], item[2]))
    if not ranked:
        return None
    best_score = ranked[0][:2]
    best = [item[3] for item in ranked if item[:2] == best_score]
    return best[0] if len(best) == 1 else None


def _cover_only_pack_member(filename):
    """Identify provider members advertised as alternate-cover payloads."""
    basename = os.path.basename(str(filename or ''))
    return bool(re.search(
        r'\b(?:variant(?:\s+cover)?|cover\s+variant|virgin\s+cover|'
        r'sketch\s+cover|covers?\s+only|vc)\b',
        basename,
        re.IGNORECASE,
    ))


def _select_remote_zip_issue_member(
    members, comicname, issue, expected_years, max_member_size
):
    """Select one exact watched issue from a range-addressable pack.

    Pack members often include release tags after the issue number, so the
    simpler collection-label matcher is not sufficient here.  Reuse Mylar's
    filename parser, then require an exact series key, exact issue number, an
    expected watched year, a bounded comic archive, and a unique result.
    """
    try:
        requested_issue = helpers.issue_number_parser(issue).asInt
    except (AttributeError, TypeError, ValueError):
        return None
    expected_years = {
        str(year)[:4]
        for year in expected_years or []
        if re.match(r'^(?:19|20)\d{2}', str(year or ''))
    }
    requested_series = _pack_series_key(comicname)
    if not requested_series:
        return None

    matches = []
    for member in members:
        filename = getattr(member, 'filename', '')
        size = getattr(member, 'file_size', 0)
        crc = getattr(member, 'CRC', 0)
        try:
            size = int(size)
            crc = int(crc)
        except (TypeError, ValueError):
            continue
        basename = os.path.basename(filename)
        if (
            not filename
            or getattr(member, 'is_dir', lambda: False)()
            or os.path.splitext(basename)[1].lower()
            not in ('.cbz', '.cbr', '.cb7', '.pdf')
            or not 0 < size <= max_member_size
            or not crc
            or _cover_only_pack_member(basename)
            or re.search(
                r'\b(?:panini|omnibus|deluxe|hardcover|collection|tpb|hc)\b',
                basename,
                re.IGNORECASE,
            )
        ):
            continue
        try:
            parse_basename = re.sub(
                r'(?i)_C2_BC', '¼', basename
            )
            parse_basename = re.sub(
                r'(?i)_C2_BD', '½', parse_basename
            )
            parse_basename = re.sub(
                r'(?i)_C2_BE', '¾', parse_basename
            )
            parse_basename = helpers.strip_ddl_trailing_release_date(
                parse_basename
            )
            parsed = filechecker.FileChecker(
                file=parse_basename, watchcomic=comicname
            ).listFiles()
            parsed_issue = helpers.issue_number_parser(
                parsed.get('issue_number')
            ).asInt
        except (AttributeError, TypeError, ValueError):
            continue
        if (
            parsed.get('parse_status') != 'success'
            or _pack_series_key(parsed.get('series_name')) != requested_series
            or parsed_issue != requested_issue
        ):
            continue
        parsed_year = str(parsed.get('issue_year') or '')[:4]
        if expected_years and parsed_year not in expected_years:
            # Cover dates routinely cross a calendar boundary.  Some provider
            # filenames preserve both the cover year and an exact release date
            # (for example ``Criminal 03 (2007) ... 12 20 2006``).  Accept the
            # adjacent cover year only when the member name itself also
            # contains one of the watched years; series and issue still have
            # to match exactly and the result must remain unique.
            filename_years = set(
                re.findall(r'(?<!\d)((?:19|20)\d{2})(?!\d)', basename)
            )
            if not expected_years.intersection(filename_years):
                continue
        matches.append(member)
    if len(matches) == 1:
        return matches[0]
    if matches:
        # Event packs can contain the numbered issue and a separately named
        # digital companion such as ``Avengers vs. X-Men 006 Infinite``.
        # Both parse to the watched series/number, but only the regular issue
        # is a valid replacement candidate. Keep ambiguity fail-closed unless
        # removing explicit companion labels leaves exactly one. Explicit
        # cover-only/variant members were already excluded before parsing.
        primary = [
            member for member in matches
            if not re.search(
                r'\b0*\d+(?:\.\d+)?\s+(?:infinite|program|preview|'
                r'covers?\s+only)\b',
                os.path.basename(getattr(member, 'filename', '')),
                re.IGNORECASE,
            )
        ]
        if len(primary) == 1:
            return primary[0]
    return None


def _pixeldrain_pack_issue_member(
    session,
    headers,
    link,
    comicname,
    issue,
    expected_years,
    max_member_size=512 * 1024 * 1024,
):
    """Return exact-member metadata when a pack mirror supports ZIP ranges.

    PixelDrain exposes a stable API URL directly.  GetComics' main-server
    links instead redirect to an ordinary range-addressable ZIP, so accept
    that form only after the final response proves byte ranges, a bounded
    content length, and ZIP content.  RemoteZip then reads only the archive
    index and the DDL worker later fetches only the verified member.
    """
    archive_url = _pixeldrain_api_url(link)
    if archive_url is None:
        response = session.get(
            link,
            verify=True,
            headers=headers,
            allow_redirects=True,
            stream=True,
            timeout=(30, 30),
        )
        try:
            archive_url = _pixeldrain_api_url(
                response.headers.get('Location', '')
            )
            if archive_url is None:
                response_url = getattr(response, 'url', link)
                archive_url = _pixeldrain_api_url(response_url)
            if archive_url is None:
                try:
                    content_length = int(
                        response.headers.get('Content-Length') or 0
                    )
                except (TypeError, ValueError):
                    content_length = 0
                content_type = str(
                    response.headers.get('Content-Type') or ''
                ).split(';', 1)[0].strip().lower()
                disposition = str(
                    response.headers.get('Content-Disposition') or ''
                ).lower()
                response_url = getattr(response, 'url', link)
                is_zip = any((
                    content_type in ('application/zip', 'application/x-zip-compressed'),
                    '.zip' in disposition,
                    str(response_url).lower().split('?', 1)[0].endswith('.zip'),
                ))
                if (
                    getattr(response, 'status_code', 0) in (200, 206)
                    and response.headers.get('Accept-Ranges', '').lower()
                    == 'bytes'
                    and 0 < content_length <= 100 * 1024 * 1024 * 1024
                    and is_zip
                ):
                    archive_url = response_url
        finally:
            response.close()
    if archive_url is None:
        return None

    cooling = provider_transport.remaining(archive_url)
    if cooling > 0:
        raise provider_transport.HostCooldown(
            archive_url, int(cooling) + 1
        )
    try:
        with RemoteZip(
            archive_url,
            session=session,
            headers=headers,
            timeout=(30, 60),
        ) as archive:
            member = _select_remote_zip_issue_member(
                archive.infolist(),
                comicname,
                issue,
                expected_years,
                max_member_size,
            )
    except requests.exceptions.Timeout:
        # A remote ZIP index probe can otherwise serialize an entire Wanted
        # sweep behind the same dead archive host.  Share one short circuit
        # break across issues, then continue with the page's other mirrors.
        provider_transport.defer(archive_url, 300)
        raise
    if member is None:
        return None
    return {
        'remote_zip_url': archive_url,
        'remote_zip_member': member.filename,
        'remote_zip_crc': str(member.CRC),
        'remote_zip_member_size': member.file_size,
        'filename': os.path.basename(member.filename),
        'size': '%.1f MB' % (member.file_size / (1024.0 * 1024.0)),
    }


def _select_pixeldrain_list_file(files, label, max_file_size):
    """Select one downloadable comic from a PixelDrain list by exact label."""
    requested = _collection_title_tokens(label)
    ranked = []
    blocked = {
        'file_rate_limited_captcha_required',
        'virus_detected_captcha_required',
    }
    for entry in files or []:
        name = str(entry.get('name') or '')
        try:
            size = int(entry.get('size'))
        except (TypeError, ValueError):
            continue
        if (
            not entry.get('id')
            or entry.get('can_download') is False
            or entry.get('availability') in blocked
            or os.path.splitext(name)[1].lower()
            not in ('.cbz', '.cbr', '.cb7', '.pdf')
            or not 0 < size <= max_file_size
        ):
            continue
        tokens = _collection_title_tokens(name)
        if requested and requested.issubset(tokens):
            ranked.append((len(tokens - requested), name.lower(), entry))
    ranked.sort(key=lambda item: (item[0], item[1]))
    if not ranked:
        return None
    best_extra = ranked[0][0]
    best = [item[2] for item in ranked if item[0] == best_extra]
    return best[0] if len(best) == 1 else None


class GC(object):

    def cookie_receipt(self, main_url=None):
        #self.session_path = self.session_path if self.session_path is not None else os.path.join(mylar.CONFIG.SECURE_DIR, ".gc_cookies.dat")

        # if main_url is not None, it's being passed via the test on the config page.
        flare_test = False
        if main_url is None:
            if mylar.CONFIG.ENABLE_FLARESOLVERR:
                # (ie. http://192.168.2.2:8191/v1 )
                main_url = mylar.CONFIG.FLARESOLVERR_URL
            else:
                main_url = mylar.GC_URL
        else:
            flare_test = True

        test_success = False
        if not os.path.exists(self.session_path):

            if any([mylar.CONFIG.ENABLE_FLARESOLVERR, flare_test is True]):
                logger.fdebug('[GC_Cookie_Creator] GetComics Session cookie does not exist. Attempting to create.')
                #get the coookies here for use down-below
                get_cookies = self.session.post(
                              main_url,
                              json={'url': mylar.GC_URL, 'cmd': 'request.get'},
                              verify=False,
                              headers=self.flare_headers,
                              timeout=30,
                              )
                if get_cookies.status_code == 200:
                    try:
                        gc_json = get_cookies.json()
                        gc_cookie = gc_json['solution']['cookies']
                        with open(self.session_path, 'w') as f:
                            json.dump(gc_cookie, f)
                    except Exception as e:
                        logger.warn('[GC_Cookie_Saver] Unable to save cookie to file - will try to recreate later.')
                    else:
                        logger.fdebug('[GC_Cookie_Saver] Successfully saved cookie to file.')
                        for c in gc_cookie:
                           self.session.cookies.set(name=c['name'], value=c['value'])
                        test_success = True
            else:
                # if flaresolverr isn't used and the cookies file doesn't already exist
                #  - no need to store cookies since they're empty normally.
                #  - if GC starts to send it with the headers, then we can enable this
                pass
                #get_cookies = self.session.get(
                #              main_url,
                #              verify=True,
                #              headers=self.headers,
                #              timeout=30,
                #              )
                #if get_cookies.status_code == 200:
                #    try:
                #        gc_cookie = get_cookies.cookies.get_dict()
                #        with open(self.session_path, 'w') as f:
                #            json.dump(gc_cookie, f)
                #    except Exception as e:
                #        logger.warn('[GC_Cookie_Saver] Unable to save cookie to file - will try to recreate later. Error: %s' % e)
                #        if os.path.isfile(self.session_path):
                #            os.remove(self.session_path)
                #    else:
                #        if gc_cookie is not None:
                #            logger.fdebug('[GC_Cookie_Saver] Successfully saved cookie to file.')
                #            for c in gc_cookie:
                #               self.session.cookies.set(name=c['name'], value=c['value'])
                #        test_success = True

        else:
            logger.fdebug('[GC_Cookie_Loader] GetComics Session cookie found. Attempting to load...')
            try:
                with open(self.session_path, 'r') as f:
                    gc_load = json.load(f)
                    for c in gc_load:
                       self.session.cookies.set(name=c['name'], value=c['value'])
            except Exception as e:
                #logger.warn('[GC_Cookie_Loader] Unable to load cookie from file - will recreate. Error: %s' % e)
                if os.path.isfile(self.session_path):
                    os.remove(self.session_path)
            else:
                logger.fdebug('[GC_Cookie_Loader] Successfully loaded cookie from file.')
                test_success = True

        if flare_test is True:
            return test_success


    def __init__(self, query=None, issueid=None, comicid=None, oneoff=False, session_path=None, provider_stat=None):

        self.valreturn = []

        self.flare_headers = {
            'Content-type': 'application/json'
        }

        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:40.0) Gecko/20100101 Firefox/40.1',
            'Referer': mylar.GC_URL,
        }

        self.session = requests.Session()

        if mylar.CONFIG.ENABLE_PROXY:
            self.session.proxies.update({
                'http':  mylar.CONFIG.HTTP_PROXY,
                'https': mylar.CONFIG.HTTPS_PROXY
            })

        self.session_path = session_path if session_path is not None else os.path.join(mylar.CONFIG.SECURE_DIR, ".gc_cookies.dat")

        self.url = mylar.GC_URL

        self.query = query  #{'comicname', 'issue', year'}

        self.comicid = comicid

        self.issueid = issueid

        self.oneoff = oneoff

        self.search_format = ['"%s #%s (%s)"', '%s #%s (%s)', '%s #%s', '%s %s']

        self.pack_receipts = ['+ TPBs', '+TPBs', '+ TPB', '+TPB', 'TPB', '+ Deluxe Books', '+ Annuals', '+Annuals', ' & ']

        self.provider_stat = provider_stat

        self.jd2 = None
        if mylar.CONFIG.JD2_ENABLE and mylar.CONFIG.JD2_URL:
            try:
                self.jd2 = JDownloader2(base_url=mylar.CONFIG.JD2_URL)
                logger.fdebug('[JD2] Initialized JD2 helper in GetComics.')
            except Exception as err:
                logger.warn('[JD2] Unable to initialize helper: %s', err)
                self.jd2 = None

    def _get(self, url, **kwargs):
        """Issue one host-coordinated GET and retain any clean session."""
        coordinated = provider_transport.coordinated_get(
            self.session,
            url,
            session_factory=requests.Session,
            block=False,
            **kwargs
        )
        self.session = coordinated['session']
        return coordinated['response']

    def search(self,is_info=None):

        self.cookie_receipt()

        # ``oneoff`` describes how the row was queued (weekly/story-arc), not
        # whether its watched series is a ComicVine One-Shot. Provider title
        # aliases and predictable one-shot URLs need the latter as well.
        self.title_oneoff = bool(
            getattr(self, 'oneoff', False)
            or (is_info or {}).get('booktype') == 'One-Shot'
        )

        if (
            self.title_oneoff
            and self.query.get('issue') in (None, 'None')
            and (is_info or {}).get(
                'requested_issue_number', (is_info or {}).get('IssueNumber')
            ) not in (None, 'None')
        ):
            # Mylar historically blanked the issue component for one-shots,
            # even though ComicVine stores their real #0/#1. Preserve it for
            # exact URL and title matching.
            self.query['issue'] = str(
                is_info.get('requested_issue_number', is_info.get('IssueNumber'))
            )

        try:
            prefer_pack = _prefer_pack_search(is_info)
            quality_candidate = _active_quality_candidate(
                self.issueid or (is_info or {}).get('IssueID')
            )
            preferred_release_url = (
                quality_candidate['candidate_url']
                if quality_candidate else None
            )
            failed_releases = _failed_release_keys(
                self.issueid or (is_info or {}).get('IssueID'),
                self.comicid or (is_info or {}).get('ComicID'),
            )
            deferred_matches = []
            deferred_pack_matches = []
            verified_matches = []
            reversed_order = True
            if is_info is not None:
                if is_info['chktpb'] == 0:
                    logger.debug('removing query from loop that accounts for no issue number')
                else:
                    self.search_format.insert(0, self.query['comicname'])
                    logger.debug('setting no issue number query to be first due to no issue number')

            fcbd_query = _fcbd_collection_query(
                self.query.get('comicname'), self.query.get('year')
            )
            if fcbd_query is None:
                search_steps = [
                    (search_format, False)
                    for search_format in self.search_format
                ]
                for oneoff_query in _oneoff_alias_queries(
                    self.query.get('comicname'),
                    self.query.get('issue'),
                    self.query.get('year'),
                    self.title_oneoff,
                ):
                    search_steps.append((oneoff_query, False))
            else:
                # ComicVine's FCBD titles rarely match the publisher-facing
                # release name.  Skip four redundant broad forms and try only
                # the two exact core-title queries before the proven yearly
                # collection page, reducing throttling and lookup latency.
                search_steps = []
            for fcbd_exact_query in _fcbd_exact_queries(
                self.query.get('comicname'),
                self.query.get('issue'),
                self.query.get('year'),
            ):
                search_steps.append((fcbd_exact_query, False))
            if prefer_pack:
                # Exhaust issue-number searches before trying a broad
                # collection query.  This keeps automatic pack recovery from
                # replacing an available exact issue merely because a TPB was
                # easier for WordPress search to rank.
                search_steps.append(
                    (
                        '%s %s'
                        % (self.query['comicname'], self.query['year']),
                        True,
                    )
                )

            # Quality discovery has already selected and validated one
            # canonical GetComics release page. Reuse that exact page before
            # any year-scoped catalog lookup or WordPress search. Issue-run
            # packs are commonly published years after the individual issue,
            # so looking them up by the issue year can otherwise miss the
            # known release and needlessly trip provider throttling.
            quality_matches = search_filer.search_check().check_for_results(
                self.quality_candidate_results(is_info, quality_candidate),
                is_info,
                prefer_pack=prefer_pack,
                deprioritize_keys=failed_releases,
            )
            quality_matches = _prioritize_release_candidates(
                quality_matches,
                failed_releases,
                prefer_pack=prefer_pack,
            )
            if quality_matches and not _release_candidate_is_failed(
                quality_matches[0], failed_releases
            ):
                logger.info(
                    '[QUALITY-UPGRADE] Reusing the verified candidate page '
                    'for %s #%s.',
                    self.query.get('comicname'),
                    self.query.get('issue'),
                )
                return quality_matches

            persisted_remote_matches = []
            if prefer_pack:
                persisted_remote_matches = (
                    search_filer.search_check().check_for_results(
                        self.persisted_remote_zip_results(is_info),
                        is_info,
                        prefer_pack=False,
                        deprioritize_keys=failed_releases,
                    )
                )
                persisted_remote_matches = _prioritize_release_candidates(
                    persisted_remote_matches,
                    failed_releases,
                    prefer_pack=False,
                )
            if (
                persisted_remote_matches
                and not _release_candidate_is_failed(
                    persisted_remote_matches[0], failed_releases
                )
            ):
                logger.info(
                    '[DDL-REMOTE-ZIP] Reused a proven sibling archive for '
                    '%s #%s.',
                    self.query.get('comicname'),
                    self.query.get('issue'),
                )
                return persisted_remote_matches

            # A series-level backfill explicitly sets allow_packs.  In that
            # mode, try the provider's exact indexed run before probing one
            # predictable issue URL; otherwise a 50-issue verified archive
            # degrades into 50 separate searches and downloads.  Pack title,
            # volume, year, watched bounds, and selected subrange are still
            # validated before anything is marked Snatched.
            catalog_matches = search_filer.search_check().check_for_results(
                self.catalog_results(is_info),
                is_info,
                prefer_pack=prefer_pack,
                deprioritize_keys=failed_releases,
            )
            catalog_matches = _prioritize_release_candidates(
                catalog_matches,
                failed_releases,
                prefer_pack=prefer_pack,
            )
            catalog_matches = _prefer_release_url(
                catalog_matches, preferred_release_url
            )
            if catalog_matches and not _release_candidate_is_failed(
                catalog_matches[0], failed_releases
            ):
                logger.info(
                    '[DDL-PROVIDER-CATALOG] Found a cached canonical release '
                    'for %s #%s.',
                    self.query.get('comicname'),
                    self.query.get('issue'),
                )
                return catalog_matches

            catalog_collection_matches = []
            if prefer_pack:
                catalog_collection_matches = (
                    search_filer.search_check().check_for_results(
                        self.catalog_collection_results(is_info),
                        is_info,
                        prefer_pack=True,
                        deprioritize_keys=failed_releases,
                    )
                )
                catalog_collection_matches = _prioritize_release_candidates(
                    catalog_collection_matches,
                    failed_releases,
                    prefer_pack=True,
                )
                if (
                    catalog_collection_matches
                    and not _release_candidate_is_failed(
                        catalog_collection_matches[0], failed_releases
                    )
                ):
                    logger.info(
                        '[DDL-PROVIDER-COLLECTION] Found a verified catalog '
                        'subrange for %s #%s.',
                        self.query.get('comicname'),
                        self.query.get('issue'),
                    )
                    return catalog_collection_matches

            direct_matches = search_filer.search_check().check_for_results(
                self.direct_issue_results(is_info),
                is_info,
                prefer_pack=False,
                deprioritize_keys=failed_releases,
            )
            direct_matches = _prioritize_release_candidates(
                direct_matches,
                failed_releases,
                prefer_pack=False,
            )
            if direct_matches and not _release_candidate_is_failed(
                direct_matches[0], failed_releases
            ):
                logger.info(
                    '[DDL-DIRECT-ISSUE] Found predictable issue page for %s #%s.',
                    self.query.get('comicname'),
                    self.query.get('issue'),
                )
                return direct_matches

            indexed_pack_matches = []
            if prefer_pack:
                indexed_pack_matches = (
                    search_filer.search_check().check_for_results(
                        self.indexed_pack_results(is_info),
                        is_info,
                        prefer_pack=True,
                        deprioritize_keys=failed_releases,
                    )
                )
                indexed_pack_matches = _prioritize_release_candidates(
                    indexed_pack_matches,
                    failed_releases,
                    prefer_pack=True,
                )
                if indexed_pack_matches and not _release_candidate_is_failed(
                    indexed_pack_matches[0], failed_releases
                ):
                    logger.info(
                        '[DDL-PROVIDER-INDEX] Found an exact indexed range '
                        'for %s #%s.',
                        self.query.get('comicname'),
                        self.query.get('issue'),
                    )
                    return indexed_pack_matches

            direct_collected_matches = (
                search_filer.search_check().check_for_results(
                    self.direct_collected_results(is_info),
                    is_info,
                    prefer_pack=False,
                    deprioritize_keys=failed_releases,
                )
            )
            direct_collected_matches = _prioritize_release_candidates(
                direct_collected_matches,
                failed_releases,
                prefer_pack=False,
            )
            if direct_collected_matches and not _release_candidate_is_failed(
                direct_collected_matches[0], failed_releases
            ):
                logger.info(
                    '[DDL-DIRECT-COLLECTED] Found predictable %s page for %s.',
                    (is_info or {}).get('booktype'),
                    self.query.get('comicname'),
                )
                return direct_collected_matches
            if direct_matches:
                logger.info(
                    '[DDL-CANDIDATES] Predictable issue page was previously '
                    'exhausted; searching for another matching release.'
                )
                deferred_matches.extend(direct_matches)
            if catalog_matches:
                logger.info(
                    '[DDL-CANDIDATES] Cached catalog release was previously '
                    'exhausted; searching for another matching release.'
                )
                deferred_matches.extend(catalog_matches)
            if catalog_collection_matches:
                logger.info(
                    '[DDL-CANDIDATES] Catalog collection was previously '
                    'exhausted; searching for another matching release.'
                )
                deferred_matches.extend(catalog_collection_matches)

            for sf, pack_fallback in search_steps:
                verified_matches = []
                sf_issue = self.query['issue']
                if is_info['chktpb'] == 1 and self.query['comicname'] == sf:
                    comicname = re.sub(r'[\&\:\?\,\/\-]', '', self.query['comicname'])
                    comicname = re.sub("\\band\\b", '', comicname, flags=re.I)
                    comicname = re.sub("\\bthe\\b", '', comicname, flags=re.I)
                    queryline = re.sub(r'\s+', ' ', comicname)
                else:
                    if any([self.query['issue'] == 'None', self.query['issue'] is None]):
                        sf_issue = None
                    if sf.count('%s') == 3:
                        if sf == self.search_format[1]:
                            #don't modify the specific query that is around quotation marks.
                            if any([r'/' in self.query['comicname'], r':' in self.query['comicname']]):
                                self.query['comicname'] = re.sub(r'[/|:]', ' ', self.query['comicname'])
                                self.query['comicname'] = re.sub(r'\s+', ' ', self.query['comicname'])
                        if sf_issue is None:
                            splits = sf.split(' ')
                            splits.pop(1)
                            queryline = ' '.join(splits) % (self.query['comicname'], self.query['year'])
                        else:
                            queryline = sf % (self.query['comicname'], sf_issue, self.query['year'])
                    else:
                        #logger.fdebug('[%s] self.search_format: %s' % (len(self.search_format), sf))
                        if len(self.search_format) == 5 and sf == self.search_format[4]:
                            splits = sf.split(' ')
                            splits.pop(1)
                            queryline = ' '.join(splits) % (self.query['comicname'])
                        else:
                            sf_count = len([m.start() for m in re.finditer('(?=%s)', sf)])
                            if sf_count == 0:
                                # this is the injected search format above that's already replaced values
                                queryline = sf
                            elif sf_count == 2:
                                queryline = sf % (self.query['comicname'], sf_issue)
                            elif sf_count == 3:
                                queryline = sf % (self.query['comicname'], sf_issue, self.query['year'])
                            else:
                                queryline = sf % (self.query['comicname'])

                if not queryline:
                    continue

                logger.fdebug('[DDL-QUERY] Query set to: %s' % queryline)

                result_generator = self.perform_search_queries(
                    queryline,
                    max_pages=_search_page_limit(queryline, self.query, is_info),
                )
                sfs = search_filer.search_check()
                matches = sfs.check_for_results(
                    result_generator,
                    is_info,
                    prefer_pack=pack_fallback,
                    deprioritize_keys=failed_releases,
                )
                if prefer_pack and not pack_fallback:
                    # Pack-shaped results can appear in issue-specific search
                    # pages.  Save them while every exact query gets a chance;
                    # the broad collection query is not guaranteed to rank the
                    # same otherwise-valid release.
                    deferred_pack_matches.extend(
                        match for match in matches if match['pack']
                    )
                    matches = [match for match in matches if not match['pack']]
                if matches:
                    deferred_matches.extend(matches)
                    verified_matches = _prioritize_release_candidates(
                        deferred_matches,
                        failed_releases,
                        prefer_pack=pack_fallback,
                    )
                    logger.fdebug('verified_matches: %s' % (verified_matches,))
                    if not _release_candidate_is_failed(
                        verified_matches[0], failed_releases
                    ):
                        break
                logger.fdebug('sleep...%s%s' % (mylar.CONFIG.DDL_QUERY_DELAY, 's'))
                time.sleep(mylar.CONFIG.DDL_QUERY_DELAY)

            if prefer_pack and not verified_matches and deferred_pack_matches:
                deferred_matches.extend(deferred_pack_matches)
                verified_matches = _prioritize_release_candidates(
                    deferred_matches,
                    failed_releases,
                    prefer_pack=True,
                )

            has_fresh_match = bool(
                verified_matches
                and not _release_candidate_is_failed(
                    verified_matches[0], failed_releases
                )
            )
            if not has_fresh_match and fcbd_query is not None:
                collection_matches = (
                    search_filer.search_check().check_for_results(
                        self.fcbd_collection_results(is_info),
                        is_info,
                        prefer_pack=False,
                        deprioritize_keys=failed_releases,
                    )
                )
                if collection_matches:
                    logger.info(
                        '[DDL-FCBD-COLLECTION] Found a verified yearly '
                        'collection section for %s.',
                        self.query.get('comicname'),
                    )
                    deferred_matches.extend(collection_matches)
                    verified_matches = _prioritize_release_candidates(
                        deferred_matches,
                        failed_releases,
                        prefer_pack=False,
                    )
                    has_fresh_match = bool(
                        verified_matches
                        and not _release_candidate_is_failed(
                            verified_matches[0], failed_releases
                        )
                    )
            if not has_fresh_match:
                weekly_matches = (
                    search_filer.search_check().check_for_results(
                        # Ordinary candidates are exhausted at this point.
                        # Skip the individual page advertised by the weekly
                        # list, because it can be the same broken page, and
                        # inspect the exact publisher-pack member instead.
                        self.weekly_pack_results(
                            is_info, prefer_archive=True
                        ),
                        is_info,
                        prefer_pack=False,
                        deprioritize_keys=failed_releases,
                    )
                )
                if weekly_matches:
                    logger.info(
                        '[DDL-WEEKLY-PACK] Found an exact issue in a bounded '
                        'publisher pack for %s #%s.',
                        self.query.get('comicname'),
                        self.query.get('issue'),
                    )
                    deferred_matches.extend(weekly_matches)
                    verified_matches = _prioritize_release_candidates(
                        deferred_matches,
                        failed_releases,
                        prefer_pack=False,
                    )
                    has_fresh_match = bool(
                        verified_matches
                        and not _release_candidate_is_failed(
                            verified_matches[0], failed_releases
                        )
                    )
            if prefer_pack and not has_fresh_match:
                indexed_matches = search_filer.search_check().check_for_results(
                    self.indexed_collection_results(is_info),
                    is_info,
                    prefer_pack=True,
                    deprioritize_keys=failed_releases,
                )
                if indexed_matches:
                    logger.info(
                        '[DDL-INDEXED-COLLECTION] Found a verified bounded '
                        'sub-archive for %s #%s.',
                        self.query.get('comicname'),
                        self.query.get('issue'),
                    )
                    deferred_matches.extend(indexed_matches)
                    verified_matches = _prioritize_release_candidates(
                        deferred_matches,
                        failed_releases,
                        prefer_pack=True,
                    )

            if not has_fresh_match:
                remote_member_matches = (
                    search_filer.search_check().check_for_results(
                        self.remote_zip_collection_results(is_info),
                        is_info,
                        prefer_pack=False,
                        deprioritize_keys=failed_releases,
                    )
                )
                if remote_member_matches:
                    logger.info(
                        '[DDL-REMOTE-ZIP] Found one verified exact member for '
                        '%s #%s; only that member will be fetched.',
                        self.query.get('comicname'),
                        self.query.get('issue'),
                    )
                    deferred_matches.extend(remote_member_matches)
                    verified_matches = _prioritize_release_candidates(
                        deferred_matches,
                        failed_releases,
                        prefer_pack=False,
                    )

            if not verified_matches:
                verified_matches = _prioritize_release_candidates(
                    deferred_matches,
                    failed_releases,
                    prefer_pack=prefer_pack,
                )

        except provider_transport.HostCooldown as error:
            from mylar.search import TransientSearchError
            raise TransientSearchError(
                error.retry_after,
                'GetComics host cooldown is still active',
            )
        except requests.exceptions.Timeout as e:
            logger.warn(
                'Timeout occured fetching data from DDL: %s' % e
            )
            return 'no results'
        except requests.exceptions.ConnectionError as e:
            logger.warn(
                '[WARNING] Connection refused to DDL site, stopped by a small tank.'
                ' Error returned as : %s' % e
            )
            if any(
                [
                    errno.ETIMEDOUT,
                    errno.ECONNREFUSED,
                    errno.EHOSTDOWN,
                    errno.EHOSTUNREACH,
                ]
            ):
                helpers.disable_provider('DDL', 'Connection Refused.')
            return 'no results'
        except Exception as err:
            logger.warn(
                '[WARNING] Unable to scrape remote site, stopped by a small tank.'
                ' Error returned as : %s' % err
            )
            if 'Unable to identify Cloudflare IUAM' in str(err):
                helpers.disable_provider(
                    'DDL', 'Unable to identify Cloudflare IUAM Javascript on website'
                )

            # since we're capturing exceptions here, searches from the search module
            # won't get capture. So we need to do this so they get tracked.
            exc_type, exc_value, exc_tb = sys.exc_info()
            filename, line_num, func_name, err_text = traceback.extract_tb(
                exc_tb
            )[-1]
            tracebackline = traceback.format_exc()

            except_line = {
                'exc_type': exc_type,
                'exc_value': exc_value,
                'exc_tb': exc_tb,
                'filename': filename,
                'line_num': line_num,
                'func_name': func_name,
                'err': str(err),
                'err_text': err_text,
                'traceback': tracebackline,
                'comicname': None,
                'issuenumber': None,
                'seriesyear': None,
                'issueid': self.issueid,
                'comicid': self.comicid,
                'mode': None,
                'booktype': None,
            }

            helpers.log_that_exception(except_line)

            return 'no results'
        else:
            ordered = _prioritize_release_candidates(
                verified_matches,
                failed_releases,
                prefer_pack=prefer_pack,
            )
            fresh = [
                candidate
                for candidate in ordered
                if not _release_candidate_is_failed(
                    candidate, failed_releases
                )
            ]
            if ordered and not fresh:
                logger.info(
                    '[DDL-CANDIDATES] All verified releases are inside the '
                    'six-hour exhausted-release cooldown.'
                )
            return fresh

    def quality_candidate_results(self, is_info, quality_candidate):
        """Yield the exact release selected by the quality catalog scan."""
        if not quality_candidate or not quality_candidate['candidate_url']:
            return

        from mylar import quality

        title = quality_candidate['candidate_title'] or ''
        url = str(quality_candidate['candidate_url'])
        if not _trusted_getcomics_release_url(url):
            logger.warn(
                '[QUALITY-UPGRADE] Refusing candidate outside trusted '
                'GetComics HTTPS hosts: %s', url,
            )
            return

        pack_info = None
        labels = quality._pack_title_labels(title, url)
        for label in labels:
            parsed = self.check_for_pack(
                label, issue_in_pack=self.query.get('issue')
            )
            if parsed is None:
                continue
            if pack_info is None or parsed['pack']:
                pack_info = parsed
            if parsed['pack']:
                break
        if pack_info is None:
            return
        if pack_info['pack']:
            requested = str(self.query.get('issue') or '').strip()
            if re.fullmatch(r'0*\d+', requested):
                requested = int(requested)
                for issue_range in _issue_ranges_from_release(*labels):
                    if requested not in issue_range:
                        continue
                    pack_info = dict(pack_info)
                    pack_info['issues'] = '#%s - %s' % (
                        min(issue_range), max(issue_range)
                    )
                    break

        created = str(quality_candidate['created_at'] or '')[:10]
        try:
            pubdate = datetime.datetime.strptime(
                created, '%Y-%m-%d'
            ).strftime('%a, %d %b %Y %H:%M:%S')
        except ValueError:
            pubdate = 'Wed, 01 Jan %s 00:00:00' % self.query.get('year')
        yield {
            'title': pack_info['title'],
            'pubdate': pubdate,
            'filename': pack_info['filename'],
            'size': '0M',
            'pack': pack_info['pack'],
            'series': pack_info['series'],
            'volume': pack_info['volume'] if pack_info['pack'] else None,
            'gc_booktype': pack_info['gc_booktype'],
            'issues': pack_info['issues'],
            'link': url,
            'year': pack_info['year'],
            'id': 'quality-%s' % hashlib.sha256(
                url.encode('utf-8')
            ).hexdigest()[:16],
            'site': 'DDL(GetComics)',
            'quality_candidate': True,
        }

    def catalog_results(self, is_info):
        """Yield exact candidates from the persistent provider catalog."""
        try:
            candidates = provider_catalog.get_getcomics_candidates(
                self.query.get('year')
            )
        except Exception as error:
            logger.warn(
                '[DDL-PROVIDER-CATALOG] Cached lookup failed; continuing with '
                'normal provider discovery: %s',
                error,
            )
            return

        expected_host = urllib.parse.urlparse(self.url).netloc.lower()
        for candidate in candidates:
            title = _normalize_getcomics_text(candidate['title'])
            url = str(candidate['source_url'] or '')
            if urllib.parse.urlparse(url).netloc.lower() != expected_host:
                continue
            if (
                re.search(
                    r'\bannuals?\b',
                    str(self.query.get('comicname') or ''),
                    re.IGNORECASE,
                )
                and not re.search(r'\bannuals?\b', title, re.IGNORECASE)
            ):
                # The normal-series catalog often contains a newer four-digit
                # issue (for example #1112) beside annual #1.  Do not feed it
                # into the legacy annual-year compatibility matcher.
                continue
            pack_info = _oneoff_alias_result(
                title,
                self.query,
                getattr(self, 'title_oneoff', getattr(self, 'oneoff', False)),
            )
            if pack_info is None:
                pack_info = _fcbd_exact_result(title, self.query)
            if pack_info is None:
                pack_info = self.check_for_pack(
                    title, issue_in_pack=self.query.get('issue')
                )
            if pack_info is None:
                continue

            requested_issue = str(self.query.get('issue') or '').strip()
            if re.fullmatch(r'\d+\.\d+', requested_issue):
                # Sitemap slugs replace decimal punctuation with a hyphen, so
                # an old exact page can arrive as ``series 1 5``. Once the
                # complete title is proven to be only the requested series and
                # those decimal components, restore the punctuation before the
                # legacy search parser sees it; otherwise it can misread #1.5
                # as issue #5 or a 1-5 range.
                issue_tokens = ' '.join(requested_issue.split('.'))
                series = normalize_series(_normalize_getcomics_text(
                    self.query.get('comicname')
                ))
                decimal_title = normalize_series(title)
                series_aliases = {series}
                if series.startswith('the '):
                    series_aliases.add(series[4:])
                if decimal_title in {
                    '%s %s' % (alias, issue_tokens)
                    for alias in series_aliases if alias
                }:
                    canonical = '%s #%s (%s)' % (
                        self.query.get('comicname'),
                        requested_issue,
                        self.query.get('year'),
                    )
                    pack_info = dict(pack_info)
                    pack_info.update({
                        'title': canonical,
                        'filename': canonical,
                        'series': self.query.get('comicname'),
                        'issues': requested_issue,
                        'year': self.query.get('year'),
                    })

            published = candidate['published_date']
            try:
                pubdate = datetime.datetime.strptime(
                    str(published), '%Y-%m-%d'
                ).strftime('%a, %d %b %Y %H:%M:%S')
            except (TypeError, ValueError):
                pubdate = 'Wed, 01 Jan %s 00:00:00' % self.query.get('year')
            yield {
                'title': pack_info['title'],
                'pubdate': pubdate,
                'filename': pack_info['filename'],
                'size': '0M',
                'pack': pack_info['pack'],
                'series': pack_info['series'],
                'volume': pack_info['volume'] if pack_info['pack'] else None,
                'gc_booktype': pack_info['gc_booktype'],
                'issues': pack_info['issues'],
                'link': url,
                'year': pack_info['year'],
                'id': 'catalog-%s' % hashlib.sha256(
                    url.encode('utf-8')
                ).hexdigest()[:16],
                'site': 'DDL(GetComics)',
                'catalog': True,
            }

    def direct_issue_results(self, is_info):
        """Probe predictable issue URLs before relying on WordPress search."""
        requested_issue = self.query.get('issue')
        if requested_issue in (None, 'None'):
            requested_issue = (is_info or {}).get(
                'requested_issue_number', (is_info or {}).get('IssueNumber')
            )
        if (
            is_info is None
            or is_info.get('chktpb') != 0
            or requested_issue in (None, 'None')
        ):
            return

        categories = ['other-comics', 'marvel', 'dc']
        comicid = is_info.get('ComicID')
        if comicid:
            comic = db.DBConnection().selectone(
                'SELECT ComicPublisher FROM comics WHERE ComicID=?', [comicid]
            ).fetchone()
            publisher = comic['ComicPublisher'].lower() if comic else ''
            if 'marvel' in publisher:
                categories = ['marvel']
            elif publisher == 'dc' or publisher.startswith('dc '):
                categories = ['dc']

        title_oneoff = bool(
            getattr(self, 'title_oneoff', False)
            or getattr(self, 'oneoff', False)
            or (is_info or {}).get('booktype') == 'One-Shot'
        )
        candidate_years = [str(self.query.get('year'))]
        for field in ('StoreDate', 'IssueDate', 'digitaldate', 'DigitalDate'):
            match = re.match(
                r'^((?:19|20)\d{2})-(\d{2})',
                str(is_info.get(field) or ''),
            )
            if match and match.group(1) not in candidate_years:
                candidate_years.append(match.group(1))
            if match and title_oneoff:
                issue_year = int(match.group(1))
                month = int(match.group(2))
                adjacent_year = None
                if month in (11, 12):
                    adjacent_year = str(issue_year + 1)
                elif month in (1, 2, 3):
                    adjacent_year = str(issue_year - 1)
                if adjacent_year and adjacent_year not in candidate_years:
                    candidate_years.append(adjacent_year)
        direct_slugs = []
        for candidate_year in candidate_years:
            direct_slugs.extend(
                _direct_issue_slugs(
                    self.query.get('comicname'),
                    requested_issue,
                    candidate_year,
                    is_info.get('UseFuzzy'),
                    title_oneoff,
                )
            )
        for slug in dict.fromkeys(direct_slugs):
            for category in categories:
                url = '%s/%s/%s/' % (self.url.rstrip('/'), category, slug)
                response = self._get(
                    url,
                    verify=True,
                    headers=self.headers,
                    timeout=(30, 30),
                )
                if response.status_code != 200:
                    continue

                soup = BeautifulSoup(response.text, 'html.parser')
                canonical = soup.find('meta', property='og:url')
                body_classes = soup.body.get('class', []) if soup.body else []
                post_id = re.search(r'postid-(\d+)', str(body_classes))
                if (
                    canonical is None
                    or canonical.get('content', '').rstrip('/') != url.rstrip('/')
                    or post_id is None
                ):
                    continue

                title_meta = soup.find('meta', property='og:title')
                title = _normalize_getcomics_text(
                    title_meta.get('content') if title_meta else ''
                )
                title = re.sub(r'\s+-\s+GetComics$', '', title, flags=re.I)
                pack_info = None
                for candidate_year in candidate_years:
                    alias_query = dict(self.query)
                    alias_query.update({
                        'issue': requested_issue,
                        'year': candidate_year,
                    })
                    pack_info = _oneoff_alias_result(
                        title,
                        alias_query,
                        oneoff=title_oneoff,
                    )
                    if pack_info is not None:
                        break
                if pack_info is None:
                    pack_info = self.check_for_pack(
                        title, issue_in_pack=requested_issue
                    )
                if pack_info is None:
                    continue

                text_content = ' '.join(soup.get_text(' ', strip=True).split())
                if pack_info.get('year') is None:
                    page_year = re.search(
                        r'\bYear\s*:\s*((?:19|20)\d{2})\b',
                        text_content,
                        re.IGNORECASE,
                    )
                    if (
                        page_year is None
                        or page_year.group(1) not in candidate_years
                    ):
                        continue
                    pack_info['year'] = page_year.group(1)
                    pack_info['title'] = '%s (%s)' % (
                        pack_info['title'], page_year.group(1)
                    )
                size_match = re.search(
                    r'Size\s*:\s*([0-9.]+)\s*(MB|GB)', text_content, re.I
                )
                size = '0M'
                if size_match:
                    suffix = 'M' if size_match.group(2).upper() == 'MB' else 'G'
                    size = '%s%s' % (size_match.group(1), suffix)

                pubdate = _getcomics_article_pubdate(
                    soup, self.query.get('year')
                )

                yield {
                    'title': pack_info['title'],
                    'pubdate': pubdate,
                    'filename': pack_info['filename'],
                    'size': size,
                    'pack': pack_info['pack'],
                    'series': pack_info['series'],
                    'volume': pack_info['volume'] if pack_info['pack'] else None,
                    'gc_booktype': pack_info['gc_booktype'],
                    'issues': pack_info['issues'],
                    'link': url,
                    'year': pack_info['year'],
                    'id': post_id.group(1),
                    'site': 'DDL(GetComics)',
                }

    def catalog_collection_results(self, is_info):
        """Inspect exact-series catalog collections for a bounded subrange."""
        if not (is_info or {}).get('allow_packs'):
            return
        comicname = self.query.get('comicname')
        requested_issue = self.query.get('issue')
        if requested_issue in (None, 'None'):
            requested_issue = (is_info or {}).get(
                'requested_issue_number', (is_info or {}).get('IssueNumber')
            )
        if not comicname or requested_issue in (None, 'None'):
            return

        try:
            candidates = provider_catalog.get_getcomics_series_candidates(
                comicname
            )
        except Exception as error:
            logger.warn(
                '[DDL-PROVIDER-COLLECTION] Cached lookup failed; continuing '
                'with normal provider discovery: %s',
                error,
            )
            return

        expected_host = urllib.parse.urlparse(self.url).netloc.lower()
        seen_urls = set()
        inspected = 0
        for candidate in candidates:
            title = _normalize_getcomics_text(candidate['title'])
            url = str(candidate['source_url'] or '')
            if (
                url in seen_urls
                or urllib.parse.urlparse(url).netloc.lower() != expected_host
                or not _catalog_collection_title_matches(title, comicname)
            ):
                continue
            seen_urls.add(url)
            inspected += 1
            if inspected > 8:
                break

            response = self._get(
                url,
                verify=True,
                headers=self.headers,
                timeout=(30, 30),
            )
            if response.status_code != 200:
                continue
            soup = BeautifulSoup(response.text, 'html.parser')
            canonical = soup.find('meta', property='og:url')
            body_classes = soup.body.get('class', []) if soup.body else []
            post_id = re.search(r'postid-(\d+)', str(body_classes))
            if (
                canonical is None
                or canonical.get('content', '').rstrip('/') != url.rstrip('/')
                or post_id is None
            ):
                continue

            downloads = _parse_legacy_issue_pack_links(
                soup,
                include_mirrors=True,
                include_jd2=getattr(self, 'jd2', None) is not None,
            )
            exact_series_key = _pack_series_key(comicname)
            matches = [
                download
                for download in _matching_pack_downloads(
                    downloads, requested_issue, comicname
                )
                if _catalog_collection_series_key(
                    download.get('series')
                ) == exact_series_key
            ]
            identities = {
                (
                    _catalog_collection_series_key(download.get('series')),
                    download.get('issues'),
                    download.get('year'),
                )
                for download in matches
            }
            if len(identities) != 1:
                # Some aggregate pages advertise both the original numbered
                # issues and collected ``Volume 1-10`` books. If exactly one
                # overlapping option is not explicitly a volume run, retain
                # that issue archive. A page with multiple issue-like ranges
                # remains ambiguous and fail-closed.
                issue_matches = [
                    download for download in matches
                    if not re.search(
                        r'\bvol(?:ume)?\.?\s*#?\d+\s*-\s*#?\d+\b',
                        _normalize_getcomics_text(download.get('series')),
                        re.IGNORECASE,
                    )
                ]
                issue_identities = {
                    (
                        _catalog_collection_series_key(
                            download.get('series')
                        ),
                        download.get('issues'),
                        download.get('year'),
                    )
                    for download in issue_matches
                }
                if len(issue_identities) == 1:
                    matches = issue_matches
                    identities = issue_identities
            if len(identities) != 1:
                # Legacy collection pages can expose a bounded sub-pack and
                # then repeat the same links beneath a page-level whole-run
                # label.  Prefer the unique narrowest proven issue range: it
                # downloads less data and avoids treating that duplicated
                # whole-run label as an ambiguous second archive.  Equal-size
                # alternatives remain ambiguous and fail closed.
                by_identity = {}
                for download in matches:
                    issue_range = _issue_range_from_release(
                        download.get('issues'), download.get('series')
                    )
                    if not issue_range:
                        continue
                    identity = (
                        _catalog_collection_series_key(
                            download.get('series')
                        ),
                        download.get('issues'),
                        download.get('year'),
                    )
                    by_identity.setdefault(identity, (len(issue_range), []))[1].append(
                        download
                    )
                if by_identity:
                    narrowest = min(size for size, _ in by_identity.values())
                    preferred = [
                        (identity, grouped)
                        for identity, (size, grouped) in by_identity.items()
                        if size == narrowest
                    ]
                    if len(preferred) == 1:
                        identity, matches = preferred[0]
                        identities = {identity}
            if len(identities) != 1:
                continue
            selected = matches[0]
            filename = '%s %s (%s)' % (
                comicname,
                selected['issues'],
                selected.get('year') or self.query.get('year'),
            )
            yield {
                'title': filename,
                'pubdate': _getcomics_article_pubdate(
                    soup, self.query.get('year')
                ),
                'filename': filename,
                'size': selected.get('size') or '0M',
                'pack': True,
                'series': comicname,
                'volume': None,
                'gc_booktype': 'issue',
                'issues': selected['issues'],
                'link': url,
                'year': selected.get('year') or self.query.get('year'),
                'id': post_id.group(1),
                'site': 'DDL(GetComics)',
                'catalog_collection': True,
            }

    def direct_collected_results(self, is_info):
        """Probe exact OGN/GN/HC/TPB URLs for one-volume watched works."""
        booktype = str((is_info or {}).get('booktype') or '').upper()
        if booktype not in ('GN', 'HC', 'TPB'):
            return
        comicname = self.query.get('comicname')
        year = str(self.query.get('year'))
        for slug in _direct_collected_slugs(comicname, year, booktype):
            for category in ('other-comics', 'marvel', 'dc'):
                url = '%s/%s/%s/' % (self.url.rstrip('/'), category, slug)
                response = self._get(
                    url,
                    verify=True,
                    headers=self.headers,
                    timeout=(30, 30),
                )
                if response.status_code != 200:
                    continue
                soup = BeautifulSoup(response.text, 'html.parser')
                canonical = soup.find('meta', property='og:url')
                body_classes = soup.body.get('class', []) if soup.body else []
                post_id = re.search(r'postid-(\d+)', str(body_classes))
                title_meta = soup.find('meta', property='og:title')
                title = title_meta.get('content', '') if title_meta else ''
                if (
                    canonical is None
                    or canonical.get('content', '').rstrip('/')
                    != url.rstrip('/')
                    or post_id is None
                    or not _direct_collected_title_matches(
                        title, comicname, year, booktype
                    )
                ):
                    continue
                text_content = ' '.join(soup.get_text(' ', strip=True).split())
                size_match = re.search(
                    r'Size\s*:\s*([0-9.]+)\s*(MB|GB)', text_content, re.I
                )
                size = '0M'
                if size_match:
                    size = '%s%s' % (
                        size_match.group(1),
                        'M' if size_match.group(2).upper() == 'MB' else 'G',
                    )
                yield {
                    'title': '%s (%s) (%s)' % (comicname, booktype, year),
                    'pubdate': _getcomics_article_pubdate(soup, year),
                    'filename': '%s (%s) (%s)' % (
                        comicname, booktype, year
                    ),
                    'size': size,
                    'pack': False,
                    'series': comicname,
                    'volume': None,
                    'gc_booktype': booktype,
                    'issues': None,
                    'link': url,
                    'year': year,
                    'id': post_id.group(1),
                    'site': 'DDL(GetComics)',
                    # The canonical URL, page title, collected-work marker,
                    # and year were all verified above.  Preserve that proof
                    # so the issue-oriented filename parser does not reject
                    # an intentionally unnumbered graphic novel.
                    'exact_collected': True,
                }
                return

    def indexed_pack_results(self, is_info):
        """Query GetComics' native post index for exact series ranges.

        WordPress' normal HTML search can require many throttled pages for a
        common title.  Its read-only REST search index returns the canonical
        post title, URL, and ID in one request; the normal pack verifier still
        enforces series, volume, issue range, and watched-year overlap.
        """
        if (
            not (is_info or {}).get('allow_packs')
            or getattr(self, 'session', None) is None
        ):
            return
        comicname = self.query.get('comicname')
        series_year = (is_info or {}).get('SeriesYear') or self.query.get('year')
        response = self._get(
            '%s/wp-json/wp/v2/search' % self.url.rstrip('/'),
            params={
                'search': '%s %s' % (comicname, series_year),
                'per_page': 100,
                'type': 'post',
                'subtype': 'post',
            },
            verify=True,
            headers=self.headers,
            timeout=(30, 30),
        )
        if response.status_code != 200:
            logger.warn(
                '[DDL-PROVIDER-INDEX] GetComics post index returned HTTP %s.',
                response.status_code,
            )
            return
        try:
            results = response.json()
        except (TypeError, ValueError):
            logger.warn('[DDL-PROVIDER-INDEX] GetComics returned invalid JSON.')
            return
        if not isinstance(results, list):
            return

        pubdate = datetime.datetime.now(datetime.timezone.utc).strftime(
            '%a, %d %b %Y %H:%M:%S %z'
        )
        for result in results:
            if not isinstance(result, dict):
                continue
            title = BeautifulSoup(
                str(result.get('title') or ''), 'html.parser'
            ).get_text(' ', strip=True)
            pack_info = _parse_issue_pack_title(title)
            url = str(result.get('url') or '')
            post_id = result.get('id')
            if pack_info is None or not url.startswith(self.url) or not post_id:
                continue
            # A single legacy page can advertise disjoint numbering eras, such
            # as ``#1-70 + #500-611``.  Emit one verified candidate per range
            # so the normal issue matcher can discover either era without
            # pretending the unadvertised gap is part of the archive.
            issue_ranges = _issue_ranges_from_release(pack_info['normalized'])
            for issue_range in issue_ranges or [pack_info['issue_range']]:
                yield {
                    'title': pack_info['normalized'],
                    'pubdate': pubdate,
                    'filename': pack_info['normalized'],
                    'size': '0M',
                    'pack': True,
                    'series': pack_info['series'],
                    'volume': pack_info['volume'],
                    'gc_booktype': pack_info['gc_booktype'],
                    'issues': '#%s - %s' % (issue_range[0], issue_range[-1]),
                    'link': url,
                    'year': pack_info['year'],
                    'id': str(post_id),
                    'site': 'DDL(GetComics)',
                }

    def indexed_collection_results(self, is_info):
        """Yield exact downloads proven by a provider-maintained index."""
        comicname = self.query.get('comicname')
        requested_issue = self.query.get('issue')
        if requested_issue in (None, 'None'):
            requested_issue = (is_info or {}).get(
                'requested_issue_number', (is_info or {}).get('IssueNumber')
            )
        if requested_issue in (None, 'None'):
            return

        for url in _indexed_collection_source_urls(
            comicname, self.query.get('year')
        ):
            response = self._get(
                url,
                verify=True,
                headers=self.headers,
                timeout=(30, 30),
            )
            if response.status_code != 200:
                continue
            soup = BeautifulSoup(response.text, 'html.parser')
            canonical = soup.find('meta', property='og:url')
            body_classes = soup.body.get('class', []) if soup.body else []
            post_id = re.search(r'postid-(\d+)', str(body_classes))
            if (
                canonical is None
                or canonical.get('content', '').rstrip('/') != url.rstrip('/')
                or post_id is None
            ):
                continue

            downloads = _parse_legacy_issue_pack_links(
                soup,
                include_mirrors=True,
                include_jd2=getattr(self, 'jd2', None) is not None,
            )
            exact_series_key = _pack_series_key(comicname)
            downloads = [
                download
                for download in downloads
                if _pack_series_key(download.get('series'))
                == exact_series_key
            ]
            selected = _select_pack_download(
                _matching_pack_downloads(
                    downloads, requested_issue, comicname
                ),
                requested_issue,
                comicname,
            )
            if selected is not None:
                filename = '%s %s (%s)' % (
                    selected['series'],
                    selected['issues'],
                    selected['year'],
                )
                if re.search(r'\bpanini\b', filename, re.IGNORECASE):
                    continue
                yield {
                    'title': '%s (%s)' % (
                        selected['series'], selected['year']
                    ),
                    'pubdate': 'Fri, 10 Aug 2018 00:00:00',
                    'filename': filename,
                    'size': selected.get('size') or '0M',
                    'pack': True,
                    'series': selected['series'],
                    'volume': None,
                    'gc_booktype': 'issue',
                    'issues': selected['issues'],
                    'link': url,
                    'year': selected['year'],
                    'id': post_id.group(1),
                    'site': 'DDL(GetComics)',
                    'indexed_collection': True,
                }
                continue

            selected_items = _select_legacy_collection_item(
                soup, comicname, self.query.get('year')
            )
            if not selected_items:
                continue
            label = selected_items[0]['series']
            if re.search(r'\bpanini\b', label, re.IGNORECASE):
                continue
            yield {
                'title': '%s #%s (%s)' % (
                    comicname, requested_issue, self.query.get('year')
                ),
                'pubdate': 'Fri, 10 Aug 2018 00:00:00',
                'filename': label,
                'size': selected_items[0].get('size') or '0M',
                'pack': False,
                'series': comicname,
                'volume': None,
                'gc_booktype': 'issue',
                'issues': None,
                'link': url,
                'year': self.query.get('year'),
                'id': post_id.group(1),
                'site': 'DDL(GetComics)',
                'indexed_collection': True,
            }

    def weekly_pack_results(self, is_info, prefer_archive=False):
        """Yield one exact issue proven inside its dated publisher pack."""
        comicname = self.query.get('comicname')
        issue = self.query.get('issue')
        if issue in (None, 'None'):
            issue = (is_info or {}).get(
                'requested_issue_number', (is_info or {}).get('IssueNumber')
            )
        if not comicname or issue in (None, 'None'):
            return

        for url in _weekly_pack_source_urls(is_info):
            response = self._get(
                url, verify=True, headers=self.headers, timeout=(30, 30)
            )
            if response.status_code != 200:
                continue
            soup = BeautifulSoup(response.text, 'html.parser')
            canonical = soup.find('meta', property='og:url')
            body_classes = soup.body.get('class', []) if soup.body else []
            post_id = re.search(r'postid-(\d+)', str(body_classes))
            if (
                canonical is None
                or canonical.get('content', '').rstrip('/') != url.rstrip('/')
                or post_id is None
            ):
                continue
            item_page = None
            if not prefer_archive:
                item_page = _select_weekly_item_page(
                    soup, comicname, issue, base_url=self.url
                )
            if item_page is not None:
                logger.info(
                    '[DDL-WEEKLY-ITEM] Following the exact issue page for '
                    '%s #%s instead of downloading a publisher pack.',
                    comicname,
                    issue,
                )
                yield {
                    'title': '%s #%s (%s)' % (
                        comicname, issue, self.query.get('year')
                    ),
                    'pubdate': _getcomics_article_pubdate(
                        soup, self.query.get('year')
                    ),
                    'filename': '%s #%s (%s)' % (
                        comicname, issue, self.query.get('year')
                    ),
                    'size': '0M',
                    'pack': False,
                    'series': comicname,
                    'volume': None,
                    'gc_booktype': 'issue',
                    'issues': None,
                    'link': item_page,
                    'year': self.query.get('year'),
                    'id': 'weekly-item-%s' % hashlib.sha256(
                        item_page.encode('utf-8')
                    ).hexdigest()[:16],
                    'site': 'DDL(GetComics)',
                    'weekly_item_page': True,
                }
                return

            selected = _select_weekly_pack_archive(
                soup,
                comicname,
                issue,
                source_date=url.rstrip('/').rsplit('/', 1)[-1].replace(
                    '-weekly-pack', ''
                ),
            )
            if not selected:
                continue
            result = {
                'title': '%s #%s (%s)' % (
                    comicname, issue, self.query.get('year')
                ),
                'pubdate': _getcomics_article_pubdate(
                    soup, self.query.get('year')
                ),
                'filename': selected[0]['contained_item'],
                'size': selected[0].get('size') or '0M',
                'pack': False,
                'series': comicname,
                'volume': None,
                'gc_booktype': 'issue',
                'issues': None,
                'link': url,
                'year': self.query.get('year'),
                'id': post_id.group(1),
                'site': 'DDL(GetComics)',
                'weekly_pack': True,
            }

            # PixelDrain supports byte ranges, so inspect the ZIP directory
            # and queue only the exact proven comic instead of downloading a
            # multi-gigabyte publisher pack and discarding nearly all of it.
            ordered_links = sorted(
                selected,
                key=lambda item: (
                    item.get('site') != 'pixeldrain',
                    item.get('site') != 'download now',
                ),
            )
            inspection_error = None
            for download in ordered_links:
                if download.get('site') not in ('pixeldrain', 'download now'):
                    continue
                try:
                    redirect = self._get(
                        download['links'],
                        verify=True,
                        headers=self.headers,
                        allow_redirects=False,
                        timeout=(30, 30),
                    )
                    try:
                        archive_url = _pixeldrain_api_url(
                            redirect.headers.get('Location', '')
                        )
                    finally:
                        redirect.close()
                    if archive_url is None:
                        continue
                    with RemoteZip(
                        archive_url,
                        session=self.session,
                        headers=self.headers,
                        timeout=(30, 60),
                    ) as archive:
                        member = _select_remote_zip_label_member(
                            archive.infolist(),
                            selected[0]['contained_item'],
                            512 * 1024 * 1024,
                        )
                    if member is None:
                        continue
                    result.update({
                        'filename': member.filename,
                        'size': '%.1f MB' % (
                            member.file_size / (1024.0 * 1024.0)
                        ),
                        'remote_zip_url': archive_url,
                        'remote_zip_member': member.filename,
                        'remote_zip_crc': str(member.CRC),
                        'remote_zip_member_size': member.file_size,
                    })
                    logger.info(
                        '[DDL-WEEKLY-PACK] Verified one range-addressable '
                        'member; the full publisher pack will not be downloaded.'
                    )
                    break
                except Exception as error:
                    inspection_error = error
            if not result.get('remote_zip_member') and inspection_error:
                logger.warn(
                    '[DDL-WEEKLY-PACK] Unable to inspect PixelDrain pack '
                    'index; retaining full-pack fallback: %s',
                    inspection_error,
                )
            yield result

    def remote_zip_collection_results(self, is_info):
        """Yield one exact comic addressable inside a remote aggregate ZIP."""
        comicname = self.query.get('comicname')
        year = self.query.get('year')
        issue = self.query.get('issue')
        if issue in (None, 'None'):
            issue = (is_info or {}).get(
                'requested_issue_number', (is_info or {}).get('IssueNumber')
            )
        if issue in (None, 'None'):
            return

        for source in _remote_zip_collection_sources(comicname, year):
            try:
                with RemoteZip(
                    source['archive_url'],
                    session=self.session,
                    headers=self.headers,
                    timeout=(30, 60),
                ) as archive:
                    selected = _select_remote_zip_member(
                        archive.infolist(),
                        comicname,
                        issue,
                        year,
                        source['max_member_size'],
                        source.get('member_pattern'),
                    )
            except Exception as error:
                logger.warn(
                    '[DDL-REMOTE-ZIP] Unable to inspect bounded archive index '
                    '%s: %s',
                    source['archive_url'],
                    error,
                )
                continue
            if selected is None:
                continue
            yield {
                'title': '%s #%s (%s)' % (comicname, issue, year),
                'pubdate': 'Wed, 01 Jul %s 00:00:00' % year,
                'filename': selected['filename'],
                'size': '%.1f MB' % (selected['size'] / (1024.0 * 1024.0)),
                'pack': False,
                'series': comicname,
                'volume': None,
                'gc_booktype': 'issue',
                'issues': None,
                'link': source['discovery_url'],
                'year': year,
                'id': 'remotezip-%08x' % selected['crc'],
                'site': 'DDL(GetComics)',
                'remote_zip_url': source['archive_url'],
                'remote_zip_member': selected['member'],
                'remote_zip_crc': str(selected['crc']),
                'remote_zip_member_size': selected['size'],
            }

    def persisted_remote_zip_results(self, is_info):
        """Reuse a completed sibling's proven range archive for one issue."""
        requested_issue = self.query.get('issue')
        if requested_issue in (None, 'None'):
            requested_issue = (is_info or {}).get(
                'requested_issue_number', (is_info or {}).get('IssueNumber')
            )
        comicid = self.comicid or (is_info or {}).get('ComicID')
        comicname = self.query.get('comicname')
        if not comicid or not comicname or requested_issue in (None, 'None'):
            return

        expected_years = [self.query.get('year')]
        for field in ('StoreDate', 'IssueDate', 'digitaldate', 'DigitalDate'):
            match = re.match(
                r'^((?:19|20)\d{2})', str((is_info or {}).get(field) or '')
            )
            if match and match.group(1) not in expected_years:
                expected_years.append(match.group(1))

        rows = db.DBConnection().select(
            'SELECT ID, link, mainlink FROM ddl_info '
            'WHERE comicid=? AND status=? AND link_type=? '
            'AND remote_zip_member IS NOT NULL '
            'ORDER BY updated_date DESC',
            [str(comicid), 'Completed', 'GC-RemoteZip'],
        )
        seen = set()
        for row in rows or []:
            archive_url = _trusted_persisted_remote_zip_url(row['link'])
            if archive_url is None or archive_url in seen:
                continue
            seen.add(archive_url)
            try:
                selected = _pixeldrain_pack_issue_member(
                    self.session,
                    self.headers,
                    archive_url,
                    comicname,
                    requested_issue,
                    expected_years,
                )
            except Exception as error:
                logger.warn(
                    '[DDL-REMOTE-ZIP] Unable to inspect proven sibling '
                    'archive %s: %s',
                    archive_url,
                    error,
                )
                continue
            if selected is None:
                continue
            release_url = row['mainlink']
            if not _trusted_getcomics_release_url(release_url):
                continue
            yield {
                'title': '%s #%s (%s)' % (
                    comicname, requested_issue, self.query.get('year')
                ),
                'pubdate': 'Wed, 01 Jan %s 00:00:00'
                % self.query.get('year'),
                'filename': selected['filename'],
                'size': selected['size'],
                'pack': False,
                'series': comicname,
                'volume': None,
                'gc_booktype': 'issue',
                'issues': None,
                'link': release_url,
                'year': self.query.get('year'),
                'id': 'persisted-%s' % hashlib.sha256(
                    ('%s:%s' % (archive_url, requested_issue)).encode('utf-8')
                ).hexdigest()[:16],
                'site': 'DDL(GetComics)',
                'remote_zip_url': selected['remote_zip_url'],
                'remote_zip_member': selected['remote_zip_member'],
                'remote_zip_crc': selected['remote_zip_crc'],
                'remote_zip_member_size': selected[
                    'remote_zip_member_size'
                ],
            }
            return

    def fcbd_collection_results(self, is_info):
        """Yield only a proven item or bounded archive from an FCBD page."""
        comicname = self.query.get('comicname')
        year = self.query.get('year')
        issue = self.query.get('issue')
        if issue in (None, 'None'):
            issue = (is_info or {}).get(
                'requested_issue_number', (is_info or {}).get('IssueNumber')
            )
        if issue in (None, 'None'):
            return

        for url in _fcbd_collection_source_urls(comicname, year):
            response = self._get(
                url,
                verify=True,
                headers=self.headers,
                timeout=(30, 30),
            )
            if response.status_code != 200:
                continue
            soup = BeautifulSoup(response.text, 'html.parser')
            canonical = soup.find('meta', property='og:url')
            body_classes = soup.body.get('class', []) if soup.body else []
            post_id = re.search(r'postid-(\d+)', str(body_classes))
            if (
                canonical is None
                or canonical.get('content', '').rstrip('/') != url.rstrip('/')
                or post_id is None
                or not _fcbd_collection_page_matches(soup, comicname, year)
            ):
                continue

            selected = _select_legacy_collection_item(soup, comicname, year)
            if not selected:
                selected = _select_legacy_collection_archive(
                    soup, comicname, year
                )
            if not selected:
                continue
            label = selected[0].get('contained_item') or selected[0]['series']
            yield {
                'title': '%s #%s (%s)' % (comicname, issue, year),
                'pubdate': _getcomics_article_pubdate(soup, year),
                'filename': label,
                'size': selected[0].get('size') or '0M',
                'pack': False,
                'series': comicname,
                'volume': None,
                'gc_booktype': 'issue',
                'issues': None,
                'link': url,
                'year': year,
                'id': post_id.group(1),
                'site': 'DDL(GetComics)',
                'fcbd_collection': True,
            }

    def loadsite(self, id, link):

        title = os.path.join(mylar.CONFIG.CACHE_DIR, 'html_cache', 'getcomics-' + id)
        logger.fdebug('now loading info from local html to resolve via url: %s' % link)

        self.cookie_receipt()
        #logger.fdebug('session cookies: %s' % (self.session.cookies,))
        coordinated = provider_transport.coordinated_get(
            self.session,
            link,
            session_factory=requests.Session,
            verify=True,
            headers=self.headers,
            stream=True,
            timeout=(30, 30),
        )
        self.session = coordinated['session']
        t = coordinated['response']

        if coordinated['fresh'] and t.status_code == 200:
            logger.info(
                '[DDL-RATE-LIMIT] Fresh release-page session succeeded '
                'after the persistent session was throttled.'
            )
        if t.status_code == 429:
            retry_after = coordinated['retry_after'] or _rate_limit_retry_after(t)
            t.close()
            logger.warn(
                '[DDL-RATE-LIMIT] GetComics throttled release-page loading. '
                'Preserving any prior cache and retrying in %s seconds.',
                retry_after,
            )
            return {
                'success': False,
                'transient': True,
                'retry_after': retry_after,
                'shared_cooldown': False,
                'throttle_key': coordinated['throttle_key'],
            }
        if t.status_code != 200:
            logger.warn(
                '[DDL] Unable to load release page %s (HTTP %s).',
                id,
                t.status_code,
            )
            t.close()
            return {'success': False, 'status_code': t.status_code}

        with open(title + '.html', 'wb') as f:
            for chunk in t.iter_content(chunk_size=64 * 1024):
                if chunk:  # filter out keep-alive new chunks
                    f.write(chunk)
        return {'success': True}

    def perform_search_queries(self, queryline, max_pages=None):
        next_url = self.url
        seen_urls = set()
        pages_fetched = 0
        while next_url is not None:
            pause_the_search = mylar.CONFIG.DDL_QUERY_DELAY
            diff = mylar.search.check_time(self.provider_stat['lastrun']) # only limit the search queries - the other calls should be direct and not as intensive
            if diff < pause_the_search:
                logger.info('[PROVIDER-SEARCH-DELAY][DDL] Waiting %s seconds before we fetch a search page again...' % (pause_the_search - int(diff)))
                time.sleep(pause_the_search - int(diff))
            else:
                logger.fdebug('[PROVIDER-SEARCH-DELAY][DDL] Last search page fetch took place %s seconds ago. We\'re clear...' % (int(diff)))

            gc_page = self._get(
                next_url + '/',
                params={'s': queryline},
                verify=True,
                headers=self.headers,
                timeout=(30,30)
            )

            # Either comms problems with the page, dead link, or a cloudflare issue
            if gc_page.status_code != 200:
                logger.warn(f"Search request not returned by GetComics (Code:{gc_page.status_code}).  This may be a CloudFlare block.")
                break
            
            page_html = gc_page.text

            write_time = time.time()
            mylar.search.last_run_check(write={'DDL(GetComics)': {'id': 200, 'active': True, 'lastrun': write_time, 'type': 'DDL', 'hits': self.provider_stat['hits']+1}})
            self.provider_stat['lastrun'] = write_time
            page_results, next_url = self.parse_search_result(page_html, gc_page.status_code)
            pages_fetched += 1

            #logger.fdebug('page_results: %s' % page_results)
            possible_choices = []
            for result in page_results:
                if 'Weekly' not in self.query.get('comicname', "") and 'Weekly' in result.get('title', ""):
                    continue
                if result["link"] in seen_urls:
                    continue
                seen_urls.add(result["link"])
                #if not mylar.CONFIG.PACK_PRIORITY:
                #    possible_choices.append(result)
                #else:
                yield result

            if max_pages is not None and pages_fetched >= max_pages:
                if next_url is not None:
                    logger.info(
                        '[DDL-QUERY] Stopping broad title-only fallback after '
                        '%s pages.' % max_pages
                    )
                break

            #if not mylar.CONFIG.PACK_PRIORITY and possible_choices:
            #    logger.info('[pack-last choices] possible choices to check before page-loading next page..: %s' % possible_choices)
            #    yield possible_choices

    def parse_search_result(self, page_html, status_code):
        resultlist = []
        soup = BeautifulSoup(page_html, 'html.parser')

        articles = soup.find_all("article")
        page_list = soup.find("ul", {"class": "page-numbers"})
        # A single-page result has "NO MORE ARTICLES" instead of numbers
        page_no = total_pages = "1"
        if page_list is not None:
            page_numbers = page_list.find_all("li")
            if len(page_numbers):
                total_pages = page_numbers[-1].text
            current_page_span = page_list.find("span", class_="current")
            if current_page_span is not None:
                page_no = current_page_span.text

        logger.info(f'There are {len(articles)} results on page {page_no} (of {total_pages}) [Status Code: {status_code}]')

        for f in articles:
            id = f.get('id')
            lk = f.find('a', href=True)
            titlefind = f.find("h1", {"class": "post-title"})
            dateline = f.find('time', datetime=True)
            if not all([id, lk, titlefind, dateline]):
                logger.warn(
                    '[DDL-PARSER] Ignoring malformed GetComics search article '
                    'with missing id, link, title, or date.'
                )
                continue
            link = lk['href']
            title = titlefind.get_text(strip=True)
            title = _normalize_getcomics_text(title)

            try:
                pack_checker = _oneoff_alias_result(
                    title,
                    self.query,
                    getattr(
                        self,
                        'title_oneoff',
                        getattr(self, 'oneoff', False),
                    ),
                )
                if pack_checker is None:
                    pack_checker = _fcbd_exact_result(title, self.query)
                if pack_checker is None:
                    pack_checker = _fcbd_collection_result(title, self.query)
                if pack_checker is None:
                    pack_checker = self.check_for_pack(
                        title, issue_in_pack=self.query['issue']
                    )
            except Exception as error:
                logger.warn(
                    '[DDL-PARSER] Ignoring malformed search result %r: %s',
                    title,
                    error,
                )
                continue
            if pack_checker:
                issues = pack_checker['issues']
                gc_booktype = pack_checker['gc_booktype']
                pack = pack_checker['pack']
                series = pack_checker['series']
                volume = pack_checker['volume']
                title = pack_checker['title']
                filename = pack_checker['filename']
                year = pack_checker['year']
            else:
                if any(
                    [
                        'Marvel Week+' in title,
                        'INDIE Week+' in title,
                        'Image Week' in title,
                        'DC Week+' in title,
                    ]
                ):
                    continue
                else:
                    pack = False
                    issues = None
                    filename = series = title = None

            needle_style = "text-align: center;"
            option_find = f.find("p", {"style": needle_style})
            i = 0
            size = '0M'
            if option_find is None:
                # Some search results have the "option_find" HTML as escaped
                # text instead of actual HTML: try to salvage a option_find in
                # that case
                excerpt = f.find("p", class_="post-excerpt")
                if excerpt is not None and needle_style in excerpt.text:
                    option_find = BeautifulSoup(excerpt.text, "html.parser").find("p", {"style": needle_style})
                else:
                    continue
            while i <= 2 and option_find is not None:
                option_find = option_find.find_next(string=True)
                if option_find is None:
                    break
                if 'Year' in str(option_find):
                    year_node = option_find.find_next(string=True)
                    if year_node is None:
                        break
                    year = re.sub(r'\|', '', str(year_node)).strip()
                    if pack is True:
                        title = re.sub(r'\(' + re.escape(year) + r'\)', '', title).strip()
                else:
                    size = option_find.find_next(string=True)
                    if size is None:
                        break
                    size = str(size)
                    if all(
                        [
                            re.sub(':', '', size).strip() != 'Size',
                            len(re.sub(r'[^0-9]', '', size).strip()) > 0,
                        ]
                    ):
                        if all(
                                  [
                                      '-' in size,
                                      re.sub(r'[^0-9]', '', size).strip() == '',
                                  ]
                        ):
                            size = None
                        if 'MB' in size:
                            size = re.sub('MB', 'M', size).strip()
                        if 'GB' in size:
                            size = re.sub('GB', 'G', size).strip()
                        if '//' in size:
                            nwsize = size.find('//')
                            size = re.sub(r'\[', '', size[:nwsize]).strip()
                        elif '/' in size:
                            nwsize = size.find('/')
                            size = re.sub(r'\[', '', size[:nwsize]).strip()
                        if '-' in size:
                            size = None
                    else:
                        size = '0M'
                i += 1
            datefull = dateline['datetime']
            datestamp = time.mktime(time.strptime(datefull, "%Y-%m-%d"))
            resultlist.append(
                {
                    "title": title,
                    "pubdate": datetime.datetime.fromtimestamp(
                        float(datestamp)
                    ).strftime('%a, %d %b %Y %H:%M:%S'),
                    "filename": filename,
                    "size": re.sub(' ', '', size).strip(),
                    "pack": pack,
                    "series": series,
                    "volume": volume if pack else None,
                    "gc_booktype": gc_booktype,
                    "issues": issues,
                    "link": link,
                    "year": year,
                    "id": re.sub('post-', '', id).strip(),
                    "site": 'DDL(GetComics)',
                }
            )
            if pack:
                pck = 'yes'
                fname = filename
            else:
                pck = 'no'
                fname = title
            logger.fdebug('%s [%s] [PACK: %s]' % (fname, size, pck))

        older_posts_a = soup.find("a", class_="pagination-older")
        next_page = None
        if older_posts_a is not None:
            next_page = older_posts_a.get("href")

        return resultlist, next_page

    def queue_remote_zip_download(
        self, id, mainlink, comicinfo, packinfo, entry
    ):
        """Persist and queue one previously verified remote ZIP member."""
        required = (
            'remote_zip_url',
            'remote_zip_member',
            'remote_zip_crc',
            'remote_zip_member_size',
        )
        if not all(entry.get(field) not in (None, '') for field in required):
            logger.warn(
                '[DDL-REMOTE-ZIP] Refusing incomplete exact-member metadata.'
            )
            return {'success': False, 'links_exhausted': True}

        extension = os.path.splitext(entry['remote_zip_member'])[1].lower()
        if extension not in ('.cbz', '.cbr', '.cb7', '.pdf'):
            logger.warn(
                '[DDL-REMOTE-ZIP] Refusing non-comic archive member %s.',
                entry['remote_zip_member'],
            )
            return {'success': False, 'links_exhausted': True}

        first = comicinfo[0]
        pack_issues = (
            (first.get('pack_issuelist') or {}).get('issues') or []
        )
        comicid = self.comicid or first.get('ComicID')
        issueid = self.issueid or first.get('IssueID')
        oneoff = self.oneoff
        if oneoff is None:
            oneoff = first.get('oneoff')
        if comicid is None or issueid is None:
            logger.warn(
                '[DDL-REMOTE-ZIP] Missing watched comic/issue identity; '
                'refusing exact-member queue entry.'
            )
            return {'success': False, 'links_exhausted': True}

        # This path queues one verified member, not the surrounding archive
        # pack. Keep the shared match state consistent so search.verification
        # marks only this issue as Snatched.
        first['pack'] = False
        first['pack_numbers'] = None
        first['pack_issuelist'] = None

        # A single remote archive can provide multiple exact members for the
        # same watched series.  Scope those rows by IssueID as well as ComicID
        # so a later member cannot overwrite an active/completed sibling row.
        mod_id = _ddl_exact_member_queue_id(id, comicid, issueid)
        size = entry.get('size') or '0M'
        series = entry.get('series') or first.get('ComicName')
        year = entry.get('year') or first.get('comyear')
        values = {
            'series': series,
            'year': year,
            'size': size,
            'issues': None,
            'issueid': issueid,
            'comicid': comicid,
            'link': entry['remote_zip_url'],
            'mainlink': mainlink,
            'site': 'DDL(GetComics)',
            'pack': False,
            'link_type': 'GC-RemoteZip',
            'remote_zip_member': entry['remote_zip_member'],
            'remote_zip_crc': str(entry['remote_zip_crc']),
            'remote_zip_member_size': entry['remote_zip_member_size'],
            'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
            'status': 'Queued',
        }
        myDB = db.DBConnection()
        myDB.upsert('ddl_info', values, {'id': mod_id})

        reset_siblings = []
        for sibling in pack_issues:
            sibling_id = sibling.get('issueid')
            if sibling_id in (None, issueid):
                continue
            result = myDB.action(
                'UPDATE issues SET Status=? '
                'WHERE IssueID=? AND Status=? '
                'AND NOT EXISTS ('
                'SELECT 1 FROM ddl_info '
                'WHERE issueid=? AND link_type=? '
                'AND status IN (?, ?, ?))',
                [
                    'Wanted',
                    sibling_id,
                    'Snatched',
                    sibling_id,
                    'GC-RemoteZip',
                    'Queued',
                    'Downloading',
                    'Completed',
                ],
            )
            if getattr(result, 'rowcount', 0) > 0:
                reset_siblings.append(sibling_id)
        if reset_siblings:
            logger.info(
                '[DDL-REMOTE-ZIP] Exact-member outcome superseded the pack '
                'fallback; returned %s sibling issue status(es) to Wanted.',
                len(reset_siblings),
            )

        payload = {
            'link': entry['remote_zip_url'],
            'mainlink': mainlink,
            'series': series,
            'year': year,
            'size': size,
            'comicid': comicid,
            'issueid': issueid,
            'oneoff': oneoff,
            'id': mod_id,
            'link_type': 'GC-RemoteZip',
            'filename': entry.get('filename'),
            'comicinfo': comicinfo,
            'packinfo': packinfo,
            'contained_item': None,
            'site': 'DDL(GetComics)',
            'remote_filesize': entry['remote_zip_member_size'],
            'remote_zip_member': entry['remote_zip_member'],
            'remote_zip_crc': str(entry['remote_zip_crc']),
            'remote_zip_member_size': entry['remote_zip_member_size'],
            'resume': None,
        }
        mylar.DDL_QUEUE.put(payload)
        logger.info(
            '[DDL-REMOTE-ZIP] Queued exact member %s (%s bytes).',
            entry['remote_zip_member'],
            entry['remote_zip_member_size'],
        )
        return {
            'success': True,
            'site': 'GC-RemoteZip',
            'exact_member': True,
        }

    def parse_downloadresults(
        self,
        id,
        mainlink,
        comicinfo=None,
        packinfo=None,
        link_type_failure=None,
        allow_full_pack=True,
    ):
        exact_named_member = False
        try:
            remote_entry = comicinfo[0].get('entry', {})
        except (IndexError, TypeError, AttributeError):
            remote_entry = {}
        if remote_entry.get('remote_zip_member'):
            return self.queue_remote_zip_download(
                id, mainlink, comicinfo, packinfo, remote_entry
            )

        try:
            booktype = comicinfo[0]['booktype']
        except Exception:
            booktype = None

        pack = pack_numbers = pack_issuelist = None
        logger.fdebug('packinfo: %s' % (packinfo,))

        if packinfo is not None:
            pack = packinfo['pack']
            pack_numbers = packinfo['pack_numbers']
            pack_issuelist = packinfo['pack_issuelist']
        else:
            try:
                pack = comicinfo[0]['pack']
            except Exception as e:
                pack = False

        myDB = db.DBConnection()
        series = None
        year = None
        size = None
        title = os.path.join(mylar.CONFIG.CACHE_DIR, 'html_cache', 'getcomics-' + id)

        if not os.path.exists(title + '.html'):
            logger.fdebug('Unable to locate local cached html file - attempting to retrieve page results again..')
            load_result = self.loadsite(id, mainlink)
            if load_result and load_result.get('transient'):
                return load_result
            if load_result and load_result.get('success') is False:
                return {
                    'success': False,
                    'links_exhausted': link_type_failure,
                }

        soup = BeautifulSoup(open(title + '.html', encoding='utf-8'), 'html.parser')

        i = 0
        possible_more = None
        valid_links = {}
        multiple_links = None
        gather_links = []
        count_bees = 0
        looped_thru_once = True

        beeswax = soup.findAll("p", {"style": "text-align: center;"})
        logger.info('[DDL-GATHERER-OF-LINKAGE] Now compiling release information & available links...')
        while True:
            #logger.fdebug('count_bees: %s' % count_bees)
            try:
                f = beeswax[count_bees]
                option_find = beeswax[count_bees]
                linkage = f.find("div", {"class": "aio-pulse"})
            except Exception as e:
                if looped_thru_once is False:
                    valid_links[multiple_links].update({'links': gather_links})
                break

            #logger.fdebug('linkage: %s' % linkage)
            if not linkage:
                linkage_test = f.text.strip()
                if 'support and donation' in linkage_test:
                    if looped_thru_once is False:
                        valid_links[multiple_links].update({'links': gather_links})
                    #logger.fdebug('detected end of links - breaking out here...')
                    break

                if looped_thru_once and all(
                    [
                     'Language' in linkage_test,
                     'Year' in linkage_test,
                     'Size' in linkage_test,
                    ]
                ):
                    #logger.fdebug('detected headers of title - ignoring this portion...')
                    while True:
                        prev_option = option_find
                        option_find = option_find.findNext(text=True)
                        if (i == 0 and series is None):
                            series = option_find
                            #logger.fdebug('series: %s' % series)
                            if 'upscaled' in series.lower():
                                variant = 'HD-Upscaled'
                                section_series = re.sub('(hd-upscaled)', '', series, re.IGNORECASE).strip()
                            elif 'sd-digital' in series.lower():
                                variant = 'SD-Digital'
                                section_series = re.sub('(sd-digital)', '', series, re.IGNORECASE).strip()
                            elif 'hd-digital' in series.lower():
                                variant = 'HD-Digital'
                                section_series = re.sub('(hd-digital)', '', series, re.IGNORECASE).strip()
                            else:
                                # if no distinction btwn HD/SD and it's just one section...
                                variant = 'normal'
                                section_series = series
                            multiple_links = _new_release_section(
                                valid_links, variant, section_series
                            )
                            #logger.fdebug('valid_links : %s' % (valid_links))
                        elif 'Year' in option_find:
                            year = option_find.findNext(text=True)
                            year = re.sub(r'\|', '', year).strip()
                            valid_links[multiple_links].update({'year': year})
                            #logger.fdebug('valid_links [%s] : %s' % (multiple_links, valid_links))
                        else:
                            if 'Size' in prev_option:
                                size = option_find  # .findNext(text=True)
                                possible_more = f.next_sibling
                                valid_links[multiple_links].update({'size': size})
                                #logger.fdebug('valid_links [%s] : %s' % (multiple_links, valid_links))

                                looped_thru_once = False
                                break
                        i += 1

            else:
                lk = f.find('a')
                #logger.fdebug('lk: %s' % lk)
                #logger.fdebug('looped_thru_once: %s / lk[title]: %s' % (looped_thru_once, lk['title']))
                if looped_thru_once is False and _is_read_online_anchor(lk):
                    #logger.fdebug('read online section discovered...bypassing and ignoring...')
                    valid_links[multiple_links].update({'links': gather_links})
                    looped_thru_once = True
                    gather_links = []
                    i = 0
                    series = None
                else:
                    t_site = re.sub('link', '', lk['title'].lower()).strip()
                    ltf = _getcomics_candidate_failed(
                        {'site': t_site, 'links': lk['href']},
                        link_type_failure,
                    )
                    if ltf:
                        logger.fdebug(
                            '[REDO-FAILURE-DETECTION] detected previous '
                            'invalid candidate for %s - ignoring this result '
                            'and seeing if anything else can be downloaded.'
                            % t_site
                        )

                    if not ltf:
                        if 'sh.st' not in lk['href']:
                            gather_links.append({
                                 "series": series,
                                 "site": t_site,
                                 "year": year,
                                 "issues": None,
                                 "size": size,
                                 "links": lk['href'],
                                 "pack": pack
                            })
                            #logger.fdebug('gather_links so far: %s' % gather_links)
            count_bees +=1

        #logger.fdebug('final valid_links: %s' % (valid_links))
        if pack is not True:
            requested_series, requested_year = _requested_comic_context(
                comicinfo, self.comicid, myDB
            )
            selected_collection_links = _select_legacy_collection_item(
                soup, requested_series, requested_year
            )
            if not selected_collection_links:
                selected_collection_links = _select_legacy_collection_archive(
                    soup, requested_series, requested_year
                )
            if not selected_collection_links:
                try:
                    requested_issue = comicinfo[0].get('IssueNumber')
                    source_date = _weekly_pack_page_date(soup)
                except (IndexError, TypeError, AttributeError):
                    requested_issue = source_date = None
                selected_collection_links = _select_weekly_pack_archive(
                    soup,
                    requested_series,
                    requested_issue,
                    source_date=source_date,
                )
            if selected_collection_links:
                selected_collection_links = _without_failed_getcomics_links(
                    selected_collection_links, link_type_failure
                )
                if not selected_collection_links:
                    logger.warn(
                        '[DDL-COLLECTION-SAFETY] Every supported mirror for '
                        'the exact collection item %s has already failed.'
                        % requested_series
                    )
                    return {
                        'success': False,
                        'links_exhausted': link_type_failure,
                    }
                logger.info(
                    '[DDL-COLLECTION-SAFETY] Selected the individually linked '
                    'collection item or explicitly indexed archive for %s.'
                    % requested_series
                )
                valid_links = {
                    'normal': {
                        'series': selected_collection_links[0]['series'],
                        'links': selected_collection_links,
                    }
                }
            elif _fcbd_collection_page_matches(
                soup, requested_series, requested_year
            ):
                logger.warn(
                    '[DDL-COLLECTION-SAFETY] The yearly FCBD page does not '
                    'uniquely list %s or expose a supported archive containing '
                    'it. Refusing to queue an unrelated collection section.'
                    % requested_series
                )
                return {
                    'success': False,
                    'links_exhausted': link_type_failure,
                }

        if pack is True:
            try:
                requested_issue = comicinfo[0].get('IssueNumber')
            except (IndexError, TypeError, AttributeError):
                requested_issue = None
            try:
                requested_series = comicinfo[0].get('ComicName')
            except (IndexError, TypeError, AttributeError):
                requested_series = None
            legacy_links = _parse_legacy_issue_pack_links(
                soup,
                include_mirrors=True,
                include_jd2=getattr(self, 'jd2', None) is not None,
            )
            issue = myDB.selectone(
                'SELECT IssueName,IssueDate,ReleaseDate,0 AS IsAnnual FROM issues '
                'WHERE IssueID=? UNION ALL SELECT IssueName,IssueDate,'
                'ReleaseDate,1 AS IsAnnual FROM annuals WHERE IssueID=? '
                'AND NOT Deleted LIMIT 1',
                [str(self.issueid), str(self.issueid)],
            ).fetchone()
            requested_is_annual = bool(issue and issue['IsAnnual'])
            matching_issue_links = _matching_pack_downloads(
                legacy_links, requested_issue, requested_series,
                requested_is_annual,
            )

            def resolve_filename(wrapper_url):
                # Release discovery deliberately fails fast while a provider
                # host is cooling down. Once an exact candidate page has
                # already been selected, however, these bounded header probes
                # must join the shared pacing wait; otherwise the first
                # HostCooldown is swallowed by the fail-closed title matcher
                # and the valid individual files look like one ambiguous pack.
                coordinated = provider_transport.coordinated_get(
                    self.session,
                    wrapper_url,
                    session_factory=requests.Session,
                    verify=True,
                    headers=self.headers,
                    allow_redirects=True,
                    stream=True,
                    timeout=(30, 30),
                )
                self.session = coordinated['session']
                response = coordinated['response']
                try:
                    if response.status_code not in (200, 206):
                        logger.fdebug(
                            '[DDL-PACK-SAFETY] Named-member header probe '
                            'returned HTTP %s.',
                            response.status_code,
                        )
                        return None
                    return _response_download_filename(response)
                finally:
                    response.close()

            named_member = _select_named_legacy_pack_member(
                matching_issue_links,
                issue['IssueName'] if issue is not None else None,
                resolve_filename,
            )
            if named_member is not None:
                if issue is not None:
                    for date_value in (issue['IssueDate'], issue['ReleaseDate']):
                        if re.match(r'^(?:19|20)\d{2}', str(date_value or '')):
                            named_member['year'] = str(date_value)[:4]
                            break
                named_member = _without_failed_getcomics_links(
                    [named_member], link_type_failure
                )
                if not named_member:
                    return {
                        'success': False,
                        'links_exhausted': link_type_failure,
                    }
                logger.info(
                    '[DDL-PACK-SAFETY] Resolved individually named legacy '
                    'member for IssueID %s: %s',
                    self.issueid,
                    named_member[0]['series'],
                )
                valid_links = {
                    'normal': {
                        'series': named_member[0]['series'],
                        'links': named_member,
                    }
                }
                pack = False
                packinfo = None
                exact_named_member = True
                comicinfo[0]['pack'] = False
                comicinfo[0]['pack_numbers'] = None
                comicinfo[0]['pack_issuelist'] = None
            else:
                selected_legacy_link = _select_split_legacy_pack_download(
                    soup,
                    requested_issue,
                    requested_series,
                    include_jd2=getattr(self, 'jd2', None) is not None,
                    requested_is_annual=requested_is_annual,
                )
            if not exact_named_member and selected_legacy_link is not None:
                selected_range = _issue_range_from_release(
                    selected_legacy_link.get('issues'),
                    selected_legacy_link.get('series'),
                )
                selected_series = _pack_series_key(
                    selected_legacy_link.get('series')
                )
                matching_legacy_links = [
                    link
                    for link in _parse_legacy_issue_pack_links(
                        soup,
                        include_mirrors=True,
                        include_jd2=getattr(self, 'jd2', None) is not None,
                    )
                    if (
                        _issue_range_from_release(
                            link.get('issues'), link.get('series')
                        )
                        == selected_range
                        and _pack_series_key(link.get('series'))
                        == selected_series
                    )
                ]
                matching_legacy_links = _without_failed_getcomics_links(
                    matching_legacy_links, link_type_failure
                )
                if not matching_legacy_links:
                    logger.warn(
                        '[DDL-PACK-SAFETY] Every supported mirror for legacy '
                        'subrange %s has already failed.'
                        % selected_legacy_link['issues']
                    )
                    return {
                        'success': False,
                        'links_exhausted': link_type_failure,
                    }
                logger.info(
                    '[DDL-PACK-SAFETY] Selected %s supported mirror(s) for '
                    'legacy split-pack subrange %s and requested issue %s.'
                    % (
                        len(matching_legacy_links),
                        selected_legacy_link['issues'],
                        requested_issue,
                    )
                )
                valid_links = {
                    'normal': {
                        'series': selected_legacy_link['series'],
                        'links': matching_legacy_links,
                    }
                }
            elif not exact_named_member and not any(
                section.get('links') for section in valid_links.values()
            ):
                legacy_links = _matching_pack_downloads(
                    legacy_links, requested_issue, requested_series,
                    requested_is_annual,
                )
                if legacy_links:
                    valid_links.setdefault('normal', {'series': series})
                    valid_links['normal']['links'] = legacy_links

        quality_upgrade = _active_quality_candidate(self.issueid)
        if quality_upgrade:
            known_links = _known_quality_candidate_links(
                self.issueid, mainlink, series
            )
            existing_urls = {
                str(link.get('links'))
                for section in valid_links.values()
                for link in section.get('links', [])
            }
            for known_link in known_links:
                if str(known_link['links']) in existing_urls:
                    continue
                variant = known_link.get('release_group') or 'normal'
                section = valid_links.setdefault(
                    variant,
                    {'series': known_link['series'], 'links': []},
                )
                if not known_link.get('year'):
                    section_years = {
                        str(link.get('year')).strip()
                        for link in section.get('links', [])
                        if str(link.get('year') or '').strip()
                    }
                    if len(section_years) == 1:
                        known_link = dict(known_link)
                        known_link['year'] = section_years.pop()
                section.setdefault('links', []).append(known_link)
                existing_urls.add(str(known_link['links']))
            _record_quality_options(
                self.issueid, mainlink, valid_links,
                pack=pack is True, comicinfo=comicinfo,
            )

        tmp_links = []
        tmp_sites = []
        site_position = {}
        cntr = 0
        link = None

        for k,y in valid_links.items():
           section_variant = y.get('variant') or k.split('#', 1)[0]
           for a in y['links']:
               raw_site = a['site'].lower()
               link_type = link_type_for_site(raw_site)
               if link_type is None:
                   continue
               if not queueable_link_type(
                   raw_site, jd2_available=getattr(self, 'jd2', None) is not None
               ):
                   logger.info(
                       '[DDL-HOST-ROUTING] Skipping %s because it requires '
                       'JDownloader and JD2 is not configured.',
                       a['site'],
                   )
                   continue
               if link_type == 'GC-Mirror':
                   normalized_site = 'mirror download'
               elif link_type == 'GC-Main':
                   normalized_site = 'download now'
               else:
                   normalized_site = _jd2_priority_key(raw_site)
               d_site = '%s:%s' % (section_variant, normalized_site)
               tmp_a = dict(a)
               tmp_a['site_type'] = d_site
               tmp_a['release_group'] = k
               tmp_links.append(tmp_a)
               tmp_sites.append(d_site)
               site_position[d_site] = cntr
               logger.fdebug('%s -- %s' % (d_site, a['series']))
               cntr +=1

        wanted_preferred_variant = None
        if quality_upgrade:
            unsuppressed_links = _without_rejected_quality_paths(
                tmp_links, mainlink
            )
            if len(unsuppressed_links) != len(tmp_links):
                logger.info(
                    '[QUALITY-UPGRADE] Suppressed %s proven wrong-content '
                    'release path(s) on %s.',
                    len(tmp_links) - len(unsuppressed_links), mainlink,
                )
            tmp_links = unsuppressed_links
            tmp_sites = [item['site_type'] for item in tmp_links]
            site_position = {
                item['site_type']: position
                for position, item in enumerate(tmp_links)
            }
        if quality_upgrade and pack is not True:
            from mylar import quality
            original_links = tmp_links
            tmp_links, required_variant = _quality_upgrade_downloads(
                tmp_links,
                allow_ai_upscaled=quality.ai_upscaled_allowed(self.issueid),
            )
            if not tmp_links:
                if original_links:
                    _record_quality_selection(
                        self.issueid, mainlink, original_links[0],
                        only_if_empty=True,
                    )
                logger.info(
                    '[QUALITY-UPGRADE] No allowed HD-Digital, HD-Upscaled, or '
                    'unlabelled candidate is available on %s; refusing '
                    'lower-source fallback.',
                    mainlink,
                )
                return {
                    'success': False,
                    'links_exhausted': link_type_failure,
                }
            tmp_sites = [item['site_type'] for item in tmp_links]
            site_position = {
                item['site_type']: position
                for position, item in enumerate(tmp_links)
            }

            logger.info(
                '[QUALITY-UPGRADE] Restricting %s to %s across %s mirror(s).',
                mainlink, required_variant, len(tmp_links),
            )

        if pack is not True:
            try:
                requested_issue = comicinfo[0].get('IssueNumber')
                requested_series = comicinfo[0].get('ComicName')
            except (IndexError, TypeError, AttributeError):
                requested_issue = requested_series = None
            issue_links = _matching_single_issue_downloads(
                tmp_links, requested_issue, requested_series
            )
            if not issue_links and tmp_links:
                logger.warn(
                    '[DDL-ISSUE-SAFETY] Every explicitly labelled download on '
                    'the release page is for a different issue than %s. '
                    'Refusing to queue it.',
                    requested_issue,
                )
                return {
                    'success': False,
                    'links_exhausted': link_type_failure,
                }
            if len(issue_links) != len(tmp_links):
                logger.info(
                    '[DDL-ISSUE-SAFETY] Filtered %s unrelated issue option(s) '
                    'from a shared release page for issue %s.',
                    len(tmp_links) - len(issue_links),
                    requested_issue,
                )
            tmp_links = issue_links
            tmp_sites = [item['site_type'] for item in tmp_links]
            site_position = {
                item['site_type']: position
                for position, item in enumerate(tmp_links)
            }

            if not quality_upgrade:
                tmp_links, wanted_preferred_variant = _quality_first_wanted_downloads(
                    tmp_links,
                    prefer_quality=mylar.CONFIG.DDL_PREFER_UPSCALED,
                )
                if wanted_preferred_variant:
                    tmp_sites = [item['site_type'] for item in tmp_links]
                    site_position = {
                        item['site_type']: position
                        for position, item in enumerate(tmp_links)
                    }
                    logger.info(
                        '[WANTED-QUALITY] Restricting initial acquisition to '
                        '%s across %s mirror(s) before host preference.',
                        wanted_preferred_variant, len(tmp_links),
                    )

        if pack is True:
            first = comicinfo[0]
            expected_years = {
                str(value)[:4]
                for value in (
                    first.get('IssueDate'),
                    first.get('StoreDate'),
                    first.get('digitaldate'),
                    first.get('comyear'),
                    first.get('ComicYear'),
                    first.get('SeriesYear'),
                )
                if re.match(r'^(?:19|20)\d{2}', str(value or ''))
            }
            year_matching_links = _matching_download_years(
                tmp_links, expected_years
            )
            if not year_matching_links:
                logger.warn(
                    '[DDL-PACK-SAFETY] Download section years do not overlap '
                    'the watched issue years %s. Refusing to queue the pack.',
                    sorted(expected_years),
                )
                return {
                    'success': False,
                    'links_exhausted': link_type_failure,
                }
            if len(year_matching_links) != len(tmp_links):
                logger.info(
                    '[DDL-PACK-SAFETY] Removed %s download option(s) whose '
                    'section year does not match the watched issue.',
                    len(tmp_links) - len(year_matching_links),
                )
            tmp_links = year_matching_links
            try:
                int(str(first.get('IssueNumber')))
                fractional_issue = False
            except (TypeError, ValueError):
                fractional_issue = True

            if fractional_issue:
                remote_matches = []
                for candidate in tmp_links:
                    if candidate.get('site', '').lower() not in (
                        'pixeldrain', 'download now', 'main server'
                    ):
                        continue
                    try:
                        remote_member = _pixeldrain_pack_issue_member(
                            self.session,
                            self.headers,
                            candidate['links'],
                            first.get('ComicName'),
                            first.get('IssueNumber'),
                            expected_years,
                        )
                    except Exception as error:
                        logger.warn(
                            '[DDL-REMOTE-ZIP] Unable to inspect fractional-issue '
                            'pack candidate: %s',
                            error,
                        )
                        continue
                    if remote_member is not None:
                        remote_matches.append(remote_member)
                if len(remote_matches) == 1:
                    entry = dict(first.get('entry') or {})
                    entry.update(remote_matches[0])
                    entry.update({
                        'series': first.get('ComicName'),
                        'year': first.get('comyear') or first.get('ComicYear'),
                    })
                    logger.info(
                        '[DDL-REMOTE-ZIP] Verified exact fractional issue %s '
                        'inside one range-addressable pack; skipping the full '
                        'archive.',
                        first.get('IssueNumber'),
                    )
                    return self.queue_remote_zip_download(
                        id, mainlink, comicinfo, None, entry
                    )
                if len(remote_matches) > 1:
                    logger.warn(
                        '[DDL-REMOTE-ZIP] Multiple pack archives contained '
                        'fractional issue %s; refusing the ambiguous result.',
                        first.get('IssueNumber'),
                    )
                else:
                    logger.warn(
                        '[DDL-REMOTE-ZIP] No exact fractional issue %s was '
                        'proven in the available range-addressable packs.',
                        first.get('IssueNumber'),
                    )
                return {
                    'success': False,
                    'links_exhausted': link_type_failure,
                }

            tmp_links = _inherit_single_page_pack_range(
                tmp_links, pack_numbers, requested_series
            )
            matching_links = _matching_pack_downloads(
                tmp_links, requested_issue, requested_series
            )
            if not matching_links:
                logger.warn(
                    '[DDL-PACK-SAFETY] None of the available download subranges '
                    'contains requested issue %s for series %r (page range %r; '
                    'candidates: %r). Refusing to queue the pack.'
                    % (
                        requested_issue,
                        requested_series,
                        pack_numbers,
                        [
                            (candidate.get('series'), candidate.get('issues'))
                            for candidate in tmp_links
                        ],
                    )
                )
                return {
                    'success': False,
                    'links_exhausted': link_type_failure,
                }
            if len(matching_links) != len(tmp_links):
                logger.info(
                    '[DDL-PACK-SAFETY] Filtered %s download option(s) down to %s '
                    'mirror(s) containing requested issue %s.'
                    % (len(tmp_links), len(matching_links), requested_issue)
                )
            tmp_links = matching_links
            tmp_sites = [item['site_type'] for item in tmp_links]
            site_position = {
                item['site_type']: position
                for position, item in enumerate(tmp_links)
            }

            if not quality_upgrade:
                tmp_links, wanted_preferred_variant = _quality_first_wanted_downloads(
                    tmp_links,
                    prefer_quality=mylar.CONFIG.DDL_PREFER_UPSCALED,
                )
                if wanted_preferred_variant:
                    tmp_sites = [item['site_type'] for item in tmp_links]
                    site_position = {
                        item['site_type']: position
                        for position, item in enumerate(tmp_links)
                    }
                    logger.info(
                        '[WANTED-QUALITY] Restricting initial pack acquisition '
                        'to %s across %s mirror(s) before host preference.',
                        wanted_preferred_variant, len(tmp_links),
                    )

            # Prove an exact range-addressable member before normal mirror
            # preference collapses this list to one full-pack download, and
            # before the full-pack span guard rejects an otherwise usable
            # archive. A failed inspection changes nothing: the normal pack
            # safety and mirror-selection paths still run below.
            for candidate in tmp_links:
                if candidate.get('site', '').lower() not in (
                    'pixeldrain',
                    'download now',
                    'mirror download',
                    'main server',
                ):
                    continue
                try:
                    remote_member = _pixeldrain_pack_issue_member(
                        self.session,
                        self.headers,
                        candidate['links'],
                        first.get('ComicName'),
                        first.get('IssueNumber'),
                        expected_years,
                    )
                except Exception as error:
                    logger.warn(
                        '[DDL-REMOTE-ZIP] Unable to inspect pack mirror; '
                        'trying the remaining safe candidates: %s',
                        error,
                    )
                    continue
                if remote_member is None:
                    continue
                entry = dict(first.get('entry') or {})
                entry.update(remote_member)
                entry.update({
                    'series': first.get('ComicName'),
                    'year': first.get('comyear') or first.get('ComicYear'),
                })
                logger.info(
                    '[DDL-REMOTE-ZIP] Verified exact issue %s inside a '
                    'range-addressable pack mirror; skipping the full archive.',
                    first.get('IssueNumber'),
                )
                return self.queue_remote_zip_download(
                    id, mainlink, comicinfo, None, entry
                )


        #logger.fdebug('tmp_links: %s' % (tmp_links))
        logger.fdebug('tmp_sites: %s' % (tmp_sites))
        logger.fdebug('site_position: %s' % (site_position))
        link_types = ('HD-Upscaled', 'SD-Digital', 'HD-Digital')
        link_matched = False
        native_terabox = _native_terabox_quality_candidate(
            tmp_links, quality_upgrade
        )
        if native_terabox is not None:
            link = native_terabox
            series = link['series']
            link_matched = True
            logger.info(
                '[TERABOX] Authorized native quality-upgrade route detected; '
                'attempting %s before external mirror fallbacks.', series,
            )
        elif len(tmp_links) == 1:
            link = tmp_links[0]
            series = link['series']
            logger.info('only one available item that can be downloaded via %s - %s. Let\'s do this..' % (link['site'], series))
            link_matched = True
        elif len(tmp_links) > 1 and wanted_preferred_variant:
            link = _preferred_download_host(
                tmp_links, mylar.CONFIG.DDL_PRIORITY_ORDER
            )
            series = link['series']
            link_matched = True
            logger.info(
                '[WANTED-QUALITY] Selected %s mirror for %s after global '
                'quality ranking.',
                link.get('site'), wanted_preferred_variant,
            )
        elif len(tmp_links) > 1:
            logger.info('Multiple available download options (%s) - checking configuration to see which to grab...' % (" ,".join(tmp_sites)))
            site_check = [y for x in link_types for y in tmp_sites if x in y]
            for ddlp in mylar.CONFIG.DDL_PRIORITY_ORDER:
                force_title = False
                site_lp = ddlp
                logger.fdebug('priority ddl enabled - checking %s' % site_lp)
                if site_check: #any([('HD-Upscaled', 'SD-Digital', 'HD-Digital') in tmp_sites]):
                    if mylar.CONFIG.DDL_PREFER_UPSCALED:
                        if not link_matched and site_lp == 'mega':
                            sub_site_chk = [y for y in tmp_sites if 'mega' in y]
                            if sub_site_chk:
                                if any('HD-Upscaled' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Upscaled:mega']]
                                    logger.info('[MEGA] HD-Upscaled preference detected...attempting %s' % kk['series'])
                                    link_matched = True
                                elif any('HD-Digital' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Digital:mega']]
                                    logger.info('[MEGA] HD-Digital preference detected...attempting %s' % kk['series'])
                                    link_matched = True

                        elif not link_matched and site_lp == 'pixeldrain':
                            sub_site_chk = [y for y in tmp_sites if 'pixel' in y]
                            if sub_site_chk:
                                if any('HD-Upscaled' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Upscaled:pixeldrain']]
                                    logger.info('[PixelDrain] HD-Upscaled preference detected...attempting %s' % kk['series'])
                                    link_matched = True
                                elif any('HD-Digital' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Digital:pixeldrain']]
                                    logger.info('[PixelDrain] HD-Digital preference detected...attempting %s' % kk['series'])
                                    link_matched = True

                        elif not link_matched and site_lp == 'mediafire':
                            sub_site_chk = [y for y in tmp_sites if 'mediafire' in y]
                            if sub_site_chk:
                                if any('HD-Upscaled' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Upscaled:mediafire']]
                                    logger.info('[mediafire] HD-Upscaled preference detected...attempting %s' % kk['series'])
                                    link_matched = True
                                elif any('HD-Digital' in ssc for ssc in sub_site_chk):
                                    kk = tmp_links[site_position['HD-Digital:mediafire']]
                                    logger.info('[mediafire] HD-Digital preference detected...attempting %s' % kk['series'])
                                    link_matched = True

                        elif not link_matched and site_lp == 'main':
                            sub_site_chk = [y for y in tmp_sites if 'download now' in y]
                            if any('HD-Upscaled' in ssc for ssc in sub_site_chk):
                                kk = tmp_links[site_position['HD-Upscaled:download now']]
                                logger.info('[MAIN-SERVER] HD-Upscaled preference detected...attempting %s' % kk['series'])
                                link_matched = True
                            elif any('HD-Digital' in ssc for ssc in sub_site_chk):
                                kk = tmp_links[site_position['HD-Digital:download now']]
                                logger.info('[MAIN-SERVER] HD-Digital preference detected...attempting %s' % kk['series'])
                                link_matched = True

                    if not link_matched and site_lp == 'mega':
                        sub_site_chk = [y for y in tmp_sites if 'mega' in y]
                        if sub_site_chk:
                            try:
                               kk = tmp_links[site_position['SD-Digital:mega']]
                               logger.info('[MEGA] SD-Digital preference detected...attempting %s' % kk['series'])
                               link_matched = True
                            except KeyError:
                                kk = tmp_links[site_position['normal:mega']]
                                logger.info('[MEGA] mega preference detected...attempting %s' % kk['series'])
                                link_matched = True

                    elif not link_matched and site_lp == 'pixeldrain':
                        sub_site_chk = [y for y in tmp_sites if 'pixel' in y]
                        if sub_site_chk:
                            try:
                                kk = tmp_links[site_position['SD-Digital:pixeldrain']]
                                logger.info('[PixelDrain] SD-Digital preference detected...attempting %s' % kk['series'])
                                link_matched = True
                            except KeyError:
                                kk = tmp_links[site_position['normal:pixeldrain']]
                                logger.info('[PixelDrain] PixelDrain preference detected...attempting %s' % kk['series'])
                                link_matched = True

                    elif not link_matched and site_lp == 'mediafire':
                        sub_site_chk = [y for y in tmp_sites if 'mediafire' in y]
                        if sub_site_chk:
                            try:
                                kk = tmp_links[site_position['SD-Digital:mediafire']]
                                logger.info('[mediafire] SD-Digital preference detected...attempting %s' % kk['series'])
                                link_matched = True
                            except KeyError:
                                kk = tmp_links[site_position['normal:mediafire']]
                                logger.info('[mediafire] mediafire preference detected...attempting %s' % kk['series'])
                                link_matched = True

                    elif not link_matched and site_lp == 'main':
                        try:
                            kk = tmp_links[site_position['SD-Digital:download now']]
                            logger.info('[MAIN-SERVER] SD-Digital preference detected...attempting %s' % kk['series'])
                            link_matched = True
                        except Exception as e:
                            try:
                                kk = tmp_links[site_position['SD-Digital:mirror download']]
                                logger.info('[MIRROR-SERVER] SD-Digital preference detected...attempting %s' % kk['series'])
                                link_matched = True
                            except KeyError:
                                try:
                                    kk = tmp_links[site_position['normal:download now']]
                                    logger.info('[MAIN-SERVER] main preference detected...attempting %s' % kk['series'])
                                    link_matched = True
                                except KeyError:
                                    kk = tmp_links[site_position['normal:mirror download']]
                                    logger.info('[MIRROR-SERVER] main-mirror preference detected...attempting %s' % kk['series'])
                                    link_matched = True

                    if link_matched:
                        link = kk
                        series = link['series']
                        #logger.fdebug('link: %s' % link)
                else:
                   if not link_matched and site_lp == 'mega':
                       sub_site_chk = [y for y in tmp_sites if 'mega' in y]
                       if sub_site_chk:
                           try:
                               link = tmp_links[site_position['normal:mega']]
                               link_matched = True
                           except Exception as e:
                               link = tmp_links[site_position['normal:mega link']]
                               link_matched = True
                   elif not link_matched and site_lp == 'pixeldrain':
                       sub_site_chk = [y for y in tmp_sites if 'pixel' in y]
                       if sub_site_chk:
                           try:
                               link = tmp_links[site_position['normal:pixeldrain']]
                               link_matched = True
                           except Exception as e:
                               logger.info('[PIXELDRAIN] Unable to attain proper link...')
                               link_matched = False
                   elif not link_matched and site_lp == 'mediafire':
                       sub_site_chk = [y for y in tmp_sites if 'mediafire' in y]
                       if sub_site_chk:
                           try:
                               link = tmp_links[site_position['normal:mediafire']]
                               link_matched = True
                           except Exception as e:
                               logger.info('[mediafire] Unable to attain proper link...')
                               link_matched = False
                   elif not link_matched and site_lp == 'main':
                       if 'download now' in tmp_sites:
                           link = tmp_links[site_position['normal:download now']]
                       elif 'mirror download' in tmp_sites:
                           link = tmp_links[site_position['normal:mirror download']]
                       else:
                           link = tmp_links[0]
                           force_title = True
                       if 'sh.st' in link:
                           logger.fdebug('[Paywall-link detected] this is not a valid link')
                           link_matched = False
                       else:
                           if force_title:
                               series = link['series']
                           link_matched = True

            if not link_matched and tmp_links:
                # Hosts handled by JDownloader are intentionally absent from
                # the native four-host preference list. Keep one stable row
                # as the queue owner while passing every recognized mirror to
                # JD2 below.
                link = tmp_links[0]
                series = link['series']
                link_matched = True

        else:
            logger.info('No valid items available that I am able to download from. Not downloading...')
            return {'success': False, 'links_exhausted': link_type_failure}

        if quality_upgrade:
            _record_quality_selection(self.issueid, mainlink, link)

        dl_selection = link['site']

        logger.fdebug(
            '[%s] Now downloading: %s [%s] / %s ... this can take a while'
            ' (go get some take-out)...' % (dl_selection, series, year, size)
        )

        links = []

        if link is None and possible_more.name == 'ul':
            try:
                bb = possible_more.findAll('li')
            except Exception:
                pass
            else:
                for x in bb:
                    linkline = x.find('a')
                    try:
                        tmp = linkline['href']
                    except Exception:
                        continue

                    site = linkline.findNext(text=True)
                    #logger.fdebug('servertype: %s' % (site))

                    if tmp:
                        if any(
                            [
                                'run.php' in linkline['href'],
                                'go.php' in linkline['href'],
                                'comicfiles.ru' in linkline['href'],
                                ('links.php' in linkline['href'] and site == 'Main Server'),
                            ]
                        ):
                            volume = x.findNext(text=True)
                            if '\u2013' in volume:
                                volume = re.sub(r'\u2013', '-', volume)
                            # volume label contains series, issue(s), year(s), and size
                            series_st = volume.find('(')
                            issues_st = volume.find('#')
                            series = volume[:series_st]
                            if any([issues_st == -1, series_st == -1]):
                                issues = None
                            else:
                                series = volume[:issues_st].strip()
                                issues = volume[issues_st + 1 : series_st].strip()
                                ver_check = self.pack_check(issues, packinfo)
                                if ver_check is False:
                                    #logger.fdebug('ver_check is False - ignoring')
                                    continue

                            if issues is None and any([booktype == 'Print', booktype is None, booktype == 'Digital']):
                                continue
                            year_end = volume.find(')', series_st + 1)
                            year = re.sub(
                                r'[\(\)]', '', volume[series_st + 1 : year_end]
                            ).strip()
                            size_end = volume.find(')', year_end + 1)
                            size = re.sub(
                                r'[\(\)]', '', volume[year_end + 1 : size_end]
                            ).strip()
                            linked = linkline['href']
                            #site = linkline.findNext(text=True)
                            if site == 'Main Server':
                                links.append(
                                    {
                                        "series": series,
                                        "site": site,
                                        "year": year,
                                        "issues": issues,
                                        "size": size,
                                        "links": linked,
                                        "pack": pack
                                    }
                                )
        else:
            if booktype != 'TPB' and pack is False:
                logger.fdebug('Extra links detected, possibly different booktypes - but booktype set to %s' % booktype)
            else:
                check_extras = soup.findAll("h3")
                for sb in check_extras:
                    header = sb.findNext(text=True)
                    if header == 'TPBs' and booktype == 'TPB':
                        nxt = sb.next_sibling
                        if nxt.name == 'ul':
                            bb = nxt.findAll('li')
                            for x in bb:
                                volume = x.findNext(text=True)
                                if '\u2013' in volume:
                                    volume = re.sub(r'\u2013', '-', volume)
                                series_st = volume.find('(')
                                issues_st = volume.find('#')
                                series = volume[:issues_st].strip()
                                issues = volume[issues_st:series_st].strip()
                                year_end = volume.find(')', series_st + 1)
                                year = re.sub(
                                    r'[\(\)\|]', '', volume[series_st + 1 : year_end]
                                ).strip()
                                size_end = volume.find(')', year_end + 1)
                                size = re.sub(
                                    r'[\(\)\|]', '', volume[year_end + 1 : size_end]
                                ).strip()
                                linkline = x.find('a')
                                linked = linkline['href']
                                site = linkline.findNext(text=True)
                                links.append(
                                    {
                                        "series": series,
                                        "volume": volume,
                                        "site": site,
                                        "year": year,
                                        "issues": issues,
                                        "size": size,
                                        "links": linked,
                                        "pack": pack
                                    }
                                )

        if all([link is None, len(links) == 0]):
            logger.warn(
                'Unable to retrieve any valid immediate download links.'
                ' They might not exist.'
            )
            return {'success': False, 'links_exhausted': link_type_failure}
        if all([link is not None, len(links) == 0]):
            logger.info(
                'Only one item discovered, changing queue length to accomodate: %s [%s]'
                % (link, type(link))
            )
            links = [link]
        elif len(links) > 0:
            if link is not None:
                links.append(link)
                logger.fdebug(
                    '[DDL-QUEUE] Making sure we download the original item in addition'
                    ' to the extra packs.'
                )
            if len(links) > 1:
                logger.fdebug(
                    '[DDL-QUEUER] This pack has been broken up into %s separate packs -'
                    ' queueing each in sequence for your enjoyment.' % len(links)
                )

        if pack is True:
            if len(links) > 1:
                selected_link = _select_pack_download(
                    links, comicinfo[0].get('IssueNumber')
                )
                if selected_link is not None:
                    logger.info(
                        '[DDL-PACK-SAFETY] Selected the only download subrange '
                        'containing issue %s.' % comicinfo[0].get('IssueNumber')
                    )
                    links = [selected_link]
            if len(links) != 1:
                logger.warn(
                    '[DDL-PACK-SAFETY] The selected pack resolves to %s separate '
                    'downloads and no unique subrange contains the requested issue, '
                    'so its exact issue coverage cannot be confirmed. '
                    'Refusing to queue the pack.' % len(links)
                )
                return {'success': False, 'links_exhausted': link_type_failure}
            if not _reconcile_pack_download(links[0], comicinfo, packinfo):
                return {'success': False, 'links_exhausted': link_type_failure}

            selected = links[0]
            if selected.get('site', '').lower() in (
                'pixeldrain', 'download now', 'main server'
            ):
                first = comicinfo[0]
                expected_years = {
                    str(value)[:4]
                    for value in (
                        first.get('IssueDate'),
                        first.get('StoreDate'),
                        first.get('digitaldate'),
                        first.get('comyear'),
                        first.get('ComicYear'),
                    )
                    if re.match(r'^(?:19|20)\d{2}', str(value or ''))
                }
                try:
                    remote_member = _pixeldrain_pack_issue_member(
                        self.session,
                        self.headers,
                        selected['links'],
                        first.get('ComicName'),
                        first.get('IssueNumber'),
                        expected_years,
                    )
                except Exception as error:
                    logger.warn(
                        '[DDL-REMOTE-ZIP] Unable to inspect pack mirror; '
                        'retaining normal full-pack fallback: %s',
                        error,
                    )
                else:
                    if remote_member is not None:
                        entry = dict(first.get('entry') or {})
                        entry.update(remote_member)
                        entry.update({
                            'series': first.get('ComicName'),
                            'year': first.get('comyear') or first.get('ComicYear'),
                        })
                        logger.info(
                            '[DDL-REMOTE-ZIP] Verified exact issue %s inside '
                            'a range-addressable pack; skipping the full archive.',
                            first.get('IssueNumber'),
                        )
                        return self.queue_remote_zip_download(
                            id, mainlink, comicinfo, None, entry
                        )

        if pack and not allow_full_pack:
            logger.info(
                '[DDL-PACK-SAFETY] Refusing a normal full-pack fallback for '
                'an annual/special search without a verified exact member.'
            )
            return {'success': False, 'links_exhausted': True}

        cnt = 1
        for x in links:
            queue_comicid = self.comicid or comicinfo[0].get('ComicID')
            queue_issueid = self.issueid or comicinfo[0].get('IssueID')
            if link_type_failure is not None:
                # ``id`` is already a ddl_info record ID when this parser is
                # called after a failed link. Re-scoping it creates a second
                # row and leaves the original stuck as Downloading forever.
                mod_id = _ddl_retry_queue_id(id, cnt)
            else:
                mod_id = _ddl_queue_id(
                    id,
                    queue_comicid,
                    x['pack'],
                    cnt if len(links) > 1 else None,
                    x.get('issues') or x.get('series'),
                )
                if exact_named_member:
                    mod_id = _ddl_queue_id(mod_id, queue_issueid, False)

            lt_site = x['site'].lower()
            link_type = link_type_for_site(lt_site)
            if link_type is None:
                logger.warn('[GC-Site-Unknown] Unknown site detected...%s' % lt_site)
                link_type = 'Unknown'

            if _ddl_record_is_active(
                myDB,
                mod_id,
                retry_record_id=id if link_type_failure is not None else None,
            ):
                logger.info(
                    '[DDL-QUEUE] Release %s is already active; reusing its '
                    'persisted queue ownership.',
                    mod_id,
                )
                return {
                    'success': True,
                    'site': link_type,
                    'exact_member': exact_named_member,
                    'already_active': True,
                }

            if self.issueid is None:
                self.issueid = queue_issueid
            if self.comicid is None:
                self.comicid = comicinfo[0]['ComicID']
            if self.oneoff is None:
                self.oneoff = comicinfo[0]['oneoff']

            ctrlval = {'id': mod_id}
            vals = {
                'series': x['series'],
                'year': x['year'],
                'size': x['size'],
                'issues': x['issues'],
                'issueid': self.issueid,
                'comicid': self.comicid,
                'link': x['links'],
                'mainlink': mainlink,
                'site': 'DDL(GetComics)',
                'pack': x['pack'],
                'contained_item': x.get('contained_item'),
                'link_type': link_type,
                # A lower-priority mirror selected after another candidate
                # failed has already consumed this release's grace retry.
                # Persist it so a restart cannot loop on the same limited host.
                'host_retry_count': 1 if link_type_failure else 0,
                'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
                'status': 'Queued',
            }
            myDB.upsert('ddl_info', vals, ctrlval)

            #tmp_filename = None
            #if any([link_type == 'Mega', link_type == 'Mega Link']):
                # this is needed so that we assign some tmp filename
                # (it will get renamed upon completion anyways)
                #tmp_filename = comicinfo[0]['nzbtitle']
                
            tmp_filename = '%s (%s)' % (x['series'], x['year'])    

            queue_payload = {
                'link': x['links'],
                'mainlink': mainlink,
                'series': x['series'],
                'year': x['year'],
                'size': x['size'],
                'comicid': self.comicid,
                'issueid': self.issueid,
                'oneoff': self.oneoff,
                'id': mod_id,
                'link_type': link_type,
                'host_retry_count': vals['host_retry_count'],
                'filename': tmp_filename,
                'comicinfo': comicinfo,
                'packinfo': packinfo,
                'contained_item': x.get('contained_item'),
                'site': 'DDL(GetComics)',
                'remote_filesize': 0,
                'resume': None,
            }

            if self.jd2 is not None and jdownloader_fallback(
                x['site'], link_type_failure
            ):
                
                jd2_priority_links = {}
                jd2_priority_list = ["HIGHEST", "HIGH", "DEFAULT", "LOWEST"]
                jd2_priority_map = {}
                
                for i, site in enumerate(mylar.CONFIG.DDL_PRIORITY_ORDER):
                    jd2_priority_map[site] = jd2_priority_list[i] if i < len(jd2_priority_list) else "LOWEST"
                    
                if isinstance(tmp_links, list):
                    for entry in tmp_links:
                        if isinstance(entry, dict):
                            url = entry.get('links')
                            jd2_lt_site = entry.get('site', '').lower()
                            priority_key = _jd2_priority_key(jd2_lt_site)
                            if url and priority_key:
                                jd2_priority_links[url] = jd2_priority_map.get(
                                    priority_key, 'LOWEST'
                                )
            
                jd2_queue_payload = dict(queue_payload)
                jd2_queue_payload.update({
                    'jd2_job_id': 0,
                    'jd2_priority_links': jd2_priority_links,
                })
                try:
                    mylar.JD2_QUEUE.put(jd2_queue_payload)
                    logger.info('[JD2] Enqueued %s for downloading.', tmp_filename)
                except Exception as err:
                    logger.warn('[JD2] Unable to enqueue %s for downloading: %s', tmp_filename, err)
            else:
                mylar.DDL_QUEUE.put(queue_payload)
            cnt += 1

        return {
            'success': True,
            'site': link_type,
            'exact_member': exact_named_member,
        }

    def downloadit(self, id, link, mainlink, resume=None, issueid=None, remote_filesize=0, link_type=None):
        #logger.fdebug('[%s] %s -- mainlink: %s' % (id, link, mainlink))
        if 'sh.st' in link:
            logger.fdebug('[Paywall-link detected] This is not a valid link, this should be requeued to search to gather all available links')
            return {
               "success": False,
               "link_type": link_type}

        parallel_downloads = getattr(mylar, 'DDL_WORKER_COUNT', 1) > 1
        if mylar.DDL_LOCK is True and not parallel_downloads:
            logger.fdebug(
                '[DDL] Another item is currently downloading via DDL. Only one item can'
                ' be downloaded at a time using DDL. Patience.'
            )
            return
        elif not parallel_downloads:
            mylar.DDL_LOCK = True

        myDB = db.DBConnection()
        if id not in mylar.DDL_QUEUED:
            mylar.DDL_QUEUED.append(id)
        filename = None
        resume_filename = _validated_resume_filename(
            myDB, id, mylar.CONFIG.DDL_LOCATION, resume
        )
        if resume is not None and resume_filename is None:
            logger.warn(
                '[DDL-RESUME] Persisted partial is missing or does not match '
                'the recorded %s-byte offset; restarting this file safely.',
                resume,
            )
            resume = None
        self.cookie_receipt()
        try:
            with requests.Session() as s:
                if resume is not None:
                    logger.info(
                        '[DDL-RESUME] Attempting to resume from: %s bytes' % resume
                    )
                    self.headers['Range'] = 'bytes=%d-' % resume

                coordinated = provider_transport.coordinated_get(
                    self.session,
                    link,
                    session_factory=requests.Session,
                    verify=True,
                    headers=self.headers,
                    stream=True,
                    timeout=(30, 30),
                )
                self.session = coordinated['session']
                t = coordinated['response']
                fresh_direct_response = bool(coordinated['fresh'])

                if fresh_direct_response and t.status_code in (200, 206):
                    logger.info(
                        '[DDL-RATE-LIMIT] Fresh direct-download session '
                        'succeeded after the persistent session was throttled.'
                    )
                if t.status_code == 429:
                    retry_after = (
                        coordinated['retry_after']
                        or _rate_limit_retry_after(t)
                    )
                    t.close()
                    logger.warn(
                        '[DDL-RATE-LIMIT] GetComics returned HTTP 429. '
                        'Deferring this host for %s seconds without failing '
                        'or rotating the queued item.',
                        retry_after,
                    )
                    mylar.DDL_LOCK = False
                    return {
                        'success': False,
                        'filename': filename,
                        'path': None,
                        'link_type': link_type,
                        'transient': True,
                        'retry_after': retry_after,
                        'shared_cooldown': False,
                        'throttle_key': coordinated['throttle_key'],
                    }

                # Some GetComics "Download Now" links redirect to a
                # PixelDrain HTML landing page even though the archive itself
                # remains available from PixelDrain's file endpoint.  Feeding
                # that 4 KB page to archive validation made a healthy weekly
                # pack look exhausted.  Follow the provider boundary here so
                # the normal size/range/CRC checks operate on the real ZIP.
                pixeldrain_api = _pixeldrain_api_url(t.url)
                if pixeldrain_api:
                    logger.info(
                        '[DDL-PIXELDRAIN] Redirect resolved to a PixelDrain '
                        'landing page; switching to the file API.'
                    )
                    t.close()
                    link = pixeldrain_api
                    t = self._get(
                        link,
                        verify=True,
                        headers=self.headers,
                        stream=True,
                        timeout=(30,30),
                    )
                    t.raise_for_status()

                response_filename = os.path.basename(
                    urllib.parse.unquote(t.url)
                )
                if 'GetComics.INFO' in response_filename:
                    response_filename = re.sub(
                        'GetComics.INFO', '', response_filename, re.I
                    ).strip()
                response_file, response_ext = os.path.splitext(
                    response_filename
                )
                response_filename = '%s[__%s__]%s' % (
                    response_file, issueid, response_ext
                )
                if resume_filename is not None:
                    # A shared pack queue row can be rebound to another issue
                    # before restart. Continue the exact persisted partial;
                    # injecting the new IssueID would create an empty filename
                    # and append response ranges at the old nonzero offset.
                    response_filename = resume_filename
                resumed_path = os.path.join(
                    mylar.CONFIG.DDL_LOCATION, response_filename
                )
                if _resume_is_already_complete(t, resume, resumed_path):
                    remote_filesize = _response_total_size(t)
                    myDB.upsert(
                        'ddl_info',
                        {
                            'filename': response_filename,
                            'remote_filesize': remote_filesize,
                        },
                        {'id': id},
                    )
                    logger.info(
                        '[DDL-RESUME] Local file is already complete at %s '
                        'bytes; continuing to validation.',
                        remote_filesize,
                    )
                    t.close()
                    mylar.DDL_LOCK = False
                    return self.zip_zip(
                        id, resumed_path, response_filename
                    )
                t.raise_for_status()

                filename = response_filename

                logger.fdebug('filename: %s' % filename)

                response_filesize = _response_total_size(t)
                if response_filesize and response_filesize != int(
                    remote_filesize or 0
                ):
                    if remote_filesize:
                        logger.info(
                            '[DDL] Replacing stale queued filesize %s with '
                            'server-advertised size %s.',
                            remote_filesize,
                            response_filesize,
                        )
                    remote_filesize = response_filesize

                if remote_filesize == 0:
                    remote_filesize = _response_total_size(t)
                    if remote_filesize == 0 and 'run.php-urls' not in link:
                        retry_link = re.sub('run.php-url=', 'run.php-urls', link)
                        retry_link = re.sub('go.php-url=', 'run.php-urls', retry_link)
                        if retry_link != link:
                            t.close()
                            link = retry_link
                            t = self._get(
                                link,
                                verify=True,
                                headers=self.headers,
                                stream=True,
                                timeout=(30,30)
                            )
                            t.raise_for_status()
                            filename = os.path.basename(
                                urllib.parse.unquote(t.url)
                            )
                            if 'GetComics.INFO' in filename:
                                filename = re.sub(
                                    'GetComics.INFO', '', filename, re.I
                                ).strip()
                            file, ext = os.path.splitext(filename)
                            filename = '%s[__%s__]%s' % (file, issueid, ext)
                            remote_filesize = _response_total_size(t)

                    if remote_filesize:
                        logger.fdebug('remote filesize: %s' % remote_filesize)
                    else:
                        logger.warn(
                            '[DDL] Server did not provide Content-Length; streaming '
                            'the response and validating the completed file instead.'
                        )

                # write the filename to the db for tracking purposes...
                myDB.upsert(
                    'ddl_info',
                    {'filename': filename, 'remote_filesize': remote_filesize},
                    {'id': id},
                )

                if mylar.CONFIG.DDL_LOCATION is not None and not os.path.isdir(
                    mylar.CONFIG.DDL_LOCATION
                ):
                    checkdirectory = mylar.filechecker.validateAndCreateDirectory(
                        mylar.CONFIG.DDL_LOCATION, True
                    )
                    if not checkdirectory:
                        logger.warn(
                            '[ABORTING] Error trying to validate/create DDL download'
                            ' directory: %s.' % mylar.CONFIG.DDL_LOCATION
                        )
                        return {
                           "success": False,
                           "filename": filename,
                           "path": None,
                           "link_type": link_type}

                dst_path = os.path.join(mylar.CONFIG.DDL_LOCATION, filename)

                if resume is None:
                    if os.path.exists(dst_path):
                        logger.fdebug('%s already exists - resume not enabled - let us hammer thine' % dst_path)
                        try:
                            os.remove(dst_path)
                        except Exception as e:
                            file, ext = os.path.splitext(filename)
                            filename = '%s.1%s' % (file, ext)
                            dst_path = os.path.join(mylar.CONFIG.DDL_LOCATION, filename)
                            logger.warn(
                                '[ERROR: %s] Unable to remove already existing file.'
                                ' Creating tmp file @%s so it can download.' % (e, filename)
                            )

                start = int(resume or 0)
                total = int(remote_filesize or 0)
                supports_ranges = (
                    t.status_code == 206
                    or t.headers.get('Accept-Ranges', '').lower() == 'bytes'
                )
                mode = 'ab' if resume is not None else 'wb'
                if supports_ranges and total and not fresh_direct_response:
                    response_url = t.url
                    t.close()
                    remaining = total - start
                    if (
                        remaining >= _DIRECT_DOWNLOAD_PARALLEL_SEGMENT_SIZE * 2
                        and _parallel_range_host(response_url)
                    ):
                        logger.info(
                            '[DDL-RESUME] Downloading %s remaining bytes from '
                            'the GetComics CDN in %s verified parallel ranges.',
                            remaining, _direct_download_parallel_workers(),
                        )
                        # An earlier interrupted process may have left only
                        # uncommitted per-range files. They are never part of
                        # the trusted contiguous resume offset.
                        prefix = os.path.basename(dst_path) + '.range-'
                        for cached_name in os.listdir(
                            os.path.dirname(dst_path) or '.'
                        ):
                            if (
                                cached_name.startswith(prefix)
                                and cached_name.endswith('.part')
                            ):
                                try:
                                    os.remove(os.path.join(
                                        os.path.dirname(dst_path), cached_name
                                    ))
                                except OSError:
                                    pass
                        _write_adaptive_parallel_ranges(
                            self.session,
                            link,
                            self.headers,
                            dst_path,
                            start,
                            total,
                        )
                    else:
                        with open(dst_path, mode) as f:
                            for range_start, range_end in _iter_byte_ranges(
                                start, total
                            ):
                                _write_bounded_range(
                                    self.session,
                                    link,
                                    self.headers,
                                    f,
                                    range_start,
                                    range_end,
                                )
                else:
                    with open(dst_path, mode) as f:
                        for chunk in t.iter_content(chunk_size=1024 * 1024):
                            if chunk:
                                f.write(chunk)

        except BoundedRangeRetry as e:
            resume_at = 0
            try:
                resume_at = os.path.getsize(dst_path)
            except (OSError, TypeError):
                pass
            logger.warn(
                '[DDL-RESUME] %s; preserving %s bytes for a delayed retry.',
                e, resume_at,
            )
            mylar.DDL_LOCK = False
            return {
                'success': False,
                'filename': filename,
                'path': None,
                'link_type': link_type,
                'transient': True,
                'retry_after': 30,
                'shared_cooldown': False,
                'host_retry_limit': 12,
                'resume': resume_at,
            }

        except requests.exceptions.HTTPError as e:
            status_code = getattr(e.response, 'status_code', None)
            if status_code == 429:
                retry_after = _rate_limit_retry_after(e.response)
                throttle_key = provider_transport.host_key(
                    getattr(e.response, 'url', None) or link
                )
                provider_transport.defer(throttle_key, retry_after)
                logger.warn(
                    '[DDL-RATE-LIMIT] GetComics returned HTTP 429. Deferring '
                    'this host for %s seconds without failing or rotating the '
                    'queued item.',
                    retry_after,
                )
                mylar.DDL_LOCK = False
                return {
                    'success': False,
                    'filename': filename,
                    'path': None,
                    'link_type': link_type,
                    'transient': True,
                    'retry_after': retry_after,
                    'shared_cooldown': False,
                    'throttle_key': throttle_key,
                }
            logger.error('[ERROR] %s' % e)
            mylar.DDL_LOCK = False
            return {
               "success": False,
               "filename": filename,
               "path": None,
               "link_type": link_type}

        except requests.exceptions.Timeout as e:
            logger.error('[ERROR] download has timed out due to inactivity...: %s', e)
            mylar.DDL_LOCK = False
            return {
               "success": False,
               "filename": filename,
               "path": None,
               "link_type": link_type}

        except Exception as e:
            logger.error('[ERROR] %s' % e)
            mylar.DDL_LOCK = False
            return {
               "success": False,
               "filename": filename,
               "path": None,
               "link_type": link_type}
        else:
            mylar.DDL_LOCK = False
            return self.zip_zip(id, dst_path, filename)


    def zip_zip(self, id, dst_path, filename):
        if os.path.isfile(dst_path):
            if dst_path.endswith('.zip'):
                new_path = os.path.join(
                    mylar.CONFIG.DDL_LOCATION, re.sub('.zip', '', filename).strip()
                )
                logger.info(
                    'Zip file detected.'
                    ' Unzipping into new modified path location: %s' % new_path
                )
                try:
                    zip_f = zipfile.ZipFile(dst_path, 'r')
                    zip_f.extractall(new_path)
                    zip_f.close()
                except Exception as e:
                    logger.warn(
                        '[ERROR: %s] Unable to extract zip file: %s' % (e, new_path)
                    )
                    return {"success": False, "filename": filename, "path": None}
                else:
                    try:
                        os.remove(dst_path)
                    except Exception as e:
                        logger.warn(
                            '[ERROR: %s] Unable to remove zip file from %s after'
                            ' extraction.' % (e, dst_path)
                        )
                    filename = None
            else:
                new_path = dst_path
            return {"success": True, "filename": filename, "path": new_path}

        mylar.DDL_LOCK = False
        return {"success": False, "filename": filename, "path": None}

    def check_for_pack(self, title, issue_in_pack=None):

        og_title = title

        parsed_pack = _parse_issue_pack_title(title)
        if parsed_pack is not None:
            display_title = parsed_pack['series']
            if parsed_pack['year'] is not None:
                display_title += ' (%s)' % parsed_pack['year']
            return {
                'title': display_title,
                'filename': og_title,
                'series': parsed_pack['series'],
                'year': parsed_pack['year'],
                'pack': True,
                'volume': parsed_pack['volume'],
                'annuals': parsed_pack['annuals'],
                'gc_booktype': parsed_pack['gc_booktype'],
                'issues': parsed_pack['issues'],
            }

        volume_label = None
        annuals = False
        issues = None
        pack = False

        filename = series = title

        #logger.fdebug('pack: %s' % pack)
        tpb = False
        gc_booktype = None
        # see if it's a pack type

        volume_issues = None
        title_length = len(title)

        # find the year
        year = None
        year_check = re.search(r'(\d{4}-\d{4})', title, flags=re.I)
        if not year_check:
            year_check = re.findall(r'(\d{4})', title, flags=re.I)
            if year_check:
                for yc in year_check:
                    if title[title.find(yc)-1] != '#':
                        if yc.startswith('19') or yc.startswith('20'):
                            year = yc
                            logger.fdebug('year: %s' % year)
                            break
            else:
                #logger.fdebug('no year found within name...')
                year = None
        else:
            year = year_check.group()
            #logger.fdebug('year range: %s' % year)

        if year is not None:
            title = re.sub(year, '', title).strip()
            title = re.sub(r'\(\)', '', title).strip()

        issfind_st = title.find('#')
        #logger.fdebug('issfind_st: %s' % issfind_st)
        if issfind_st != -1:
            issfind_en = title.find('-', issfind_st)
        else:
           # if it's -1, odds are it's a range, so need to work back
            issfind_en = title.find('-')
            #logger.fdebug('issfind_en: %s' % issfind_en)
            #logger.fdebug('issfind_en-2: %s' % issfind_en -2)
            # An unnumbered short title can have no dash at all (for example,
            # ``Ye (2019)`` becomes ``Ye`` after year removal).  ``find``
            # returns -1 in that case, and indexing ``-3`` used to abort the
            # entire catalog scan before a later exact issue could be seen.
            if issfind_en >= 2 and title[issfind_en -2].isdigit():
                issfind_st = issfind_en -2
                #logger.fdebug('issfind_st: %s' % issfind_st)
            #logger.fdebug('rfind: %s' % title.lower().rfind('vol'))
            if title.lower().rfind('vol') != -1:
                #logger.fdebug('yes')
                vol_find = title.lower().rfind('vol')
                logger.fdebug('vol_find: %s' % vol_find)
                if vol_find+2 == issfind_st:  #vol 1 - 5
                    issfind_st = vol_find+3
                if vol_find+3 == issfind_st:  #vol. 1 - 5
                    issfind_st = vol_find+4

        #logger.fdebug('issfind_en: %s' % issfind_en)
        if issfind_en != -1:
            if (
                issfind_en + 2 < len(title)
                and title[issfind_en + 1] == ' '
                and title[issfind_en + 2].isdigit()
            ):
                iss_en = title.find(' ', issfind_en + 2)
                #logger.info('iss_en: %s [%s]' % (iss_en, title[iss_en +2]))
                if iss_en == -1:
                    iss_en = len(title)
                if iss_en != -1:
                    #logger.info('issfind_st: %s' % issfind_st)
                    issues = title[issfind_st : iss_en]
                    if title.lower().rfind('vol') == issfind_st -5 or title.lower().rfind('vol') == issfind_st -4:
                        series = '%s %s' % (title[:title.lower().rfind('vol')].strip(), title[iss_en:].strip())
                        logger.info('new series: %s' % series)
                        volume_issues = issues
                        if len(title) - 6 > title.lower().rfind('tpb') > 1:
                            gc_booktype = 'TPB'
                        elif len(title) - 6 > title.lower().rfind('gn') > 1:
                            gc_booktype = 'GN'
                        elif len(title) - 6 > title.lower().rfind('hc') > 1:
                            gc_booktype = 'HC'
                        elif len(title) - 6 > title.lower().rfind('one-shot') > 1:
                            gc_booktype = 'One-Shot'
                        else:
                            gc_booktype = 'TPB/GN/HC/One-Shot'
                        tpb = True
                    #else:
                    t1 = title.lower().rfind('volume')
                    vcheck = 'volume'
                    if t1 == -1:
                        t1 = title.lower().rfind('vol.')
                        vcheck = 'vol.'
                        if t1 == -1:
                            t1 = title.lower().rfind('vol')
                            vcheck = 'vol'
                    if t1 != -1:
                        #logger.fdebug('vcheck: %s' % (len(vcheck)))
                        #logger.fdebug('title.find: %s' % title.lower().find(' ', t1))
                        vv = title.lower().find(' ', title.lower().find(' ', t1)+1)
                        #logger.fdebug('vv: %s' % vv)
                        if tpb:
                            volume_label = title[t1:t1+len(vcheck)].strip()
                        else:
                            volume_label = title[t1:vv].strip()
                        logger.fdebug('volume discovered: %s' % volume_label)

                    pack = True
                    logger.fdebug('issues: %s' % issues)
            elif (
                issfind_en + 1 < len(title)
                and title[issfind_en + 1].isdigit()
            ):
                iss_en = title.find(' ', issfind_en + 1)
                if iss_en != -1:
                    issues = title[issfind_st + 1 : iss_en]
                    pack = True


        # to handle packs that are denoted without a # sign being present.
        # if there's a dash, check to see if both sides of the dash are numeric.
        logger.fdebug('pack: [%s] %s' % (type(pack),pack))
        if (
            not pack
            and issfind_en >= 1
            and issfind_en + 2 < len(title)
        ):
            #logger.fdebug('title: %s' % title)
            #logger.fdebug('title[issfind_en+1]: %s' % title[issfind_en +1])
            #logger.fdebug('title[issfind_en+2]: %s' % title[issfind_en +2])
            #logger.fdebug('title[issfind_en-1]: %s' % title[issfind_en -1])
            if all(
                   [
                       title[issfind_en + 1] == ' ',
                       title[issfind_en + 2].isdigit(),
                   ]
            ) and all(
                   [
                       title[issfind_en -1] == ' ',
                   ]
            ):
                spaces = [m.start() for m in re.finditer(' ', title)]
                dashfind = title.find('–')
                space_beforedash = title.find(' ', dashfind - 1)
                space_afterdash = title.find(' ', dashfind + 1)
                if not title[space_afterdash+1].isdigit():
                    pass
                else:
                    iss_end = title.find(' ', space_afterdash + 1)
                    if iss_end == -1:
                        iss_end = len(title)
                    set_sp = None
                    for sp in spaces:
                        if sp < space_beforedash:
                            prior_sp = sp
                        else:
                            set_sp = prior_sp
                            break
                    if title[set_sp:space_beforedash].strip().isdigit():
                        issues = title[set_sp:iss_end].strip()
                        pack = True
        # if it's a pack - remove the issue-range and the possible issue years
        # (cause it most likely will span) and pass thru as separate items
        if series is None:
            series = title
        if pack is True or pack is False:
            #f_iss = series.find('#')
            #if f_iss != -1:
            #    series = '%s%s'.strip() % (title[:f_iss-1], title[f_iss+1:])
            #series = re.sub(issues, '', series).strip()
            # kill any brackets in the issue line here.
            #issgggggggues = re.sub(r'[\(\)\[\]]', '', issues).strip()
            #if series.endswith('#'):
            #    series = series[:-1].strip()
            #title += ' #1'  # we add this dummy value back in so the parser won't choke as we have the issue range stored already

            #if year is not None:
            #    title += ' (%s)' % year
            logger.fdebug('pack_check: %s/ title: %s' % (pack, title))
            og_series = series
            if pack is False:
                f_iss = title.find('#')
                #logger.fdebug('f_iss: %s' % f_iss)
                if f_iss != -1:
                    series = '%s'.strip() % (title[:f_iss-1])
                    #logger.fdebug('changed_title: %s' % series)
            #logger.fdebug('title: %s' % title)
            issues = r'%s' % issues
            title = re.sub(re.escape(issues), '', title).strip()
            # kill any brackets in the issue line here.
            #logger.fdebug('issues-before: %s' % issues)
            issues = re.sub(r'[\(\)\[\]]', '', issues).strip()
            #logger.fdebug('issues-after: %s' % issues)
            if series.endswith('#'):
                series = series[:-1].strip()

            og_series = series

            crap = re.findall(r"\(.*?\)", title)
            for c in crap:
                # These are literal fragments captured from provider text, not
                # regular expressions. A label such as ``(+ Extensive
                # Prequels)`` otherwise raises ``nothing to repeat`` and
                # aborts the entire search page before safe fallbacks run.
                title = title.replace(c, '').strip()
            if crap:
                title= re.sub(r'[\(\)\[\]]', '', title).strip()

            pr = [x for x in self.pack_receipts if x in title]
            nott = title
            for x in pr:
                #logger.fdebug('removing %s from %s' % (x, title))
                try:
                    if x == 'TPB':
                        if gc_booktype is None:
                            gc_booktype = 'TPB'
                        tpb = True
                    # may have to put HC/GN/One_shot in here as well...
                    if 'Annual' in x:
                        annuals = True
                    if ' &' in x and title.rfind(x) <= len(title) + 3:
                        x = title[title.rfind(x):]
                    nt = nott.replace(x, '').strip()
                    #logger.fdebug('[%s] new nott: %s' % (x, nott))
                except Exception as e:
                    #logger.warn('error: %s' % e)
                    pass
                else:
                    nott = nt

            #logger.fdebug('title: %s' % title)
            #logger.fdebug('final nott: %s' % nott)
            if nott != title:
                series = re.sub(r'\s+', ' ', nott).strip()
                series = re.sub(r'[\(\)\[\]]', '', series).strip()
                title = re.sub(r'\s+', ' ', nott).strip()
                title = re.sub(r'[\(\)\[\]]', '', title).strip()
            else:
                series = re.sub(r'\s+', ' ', nott).strip()

            if pack is True:
                if year is not None:
                    title += ' (%s)' % year
                else:
                    title = '%s #%s (%s)' % (title, self.query['issue'], self.query['year'])
            else:
                title = series = filename
                #if all([year is not None, year not in title]):
                #    title += ' (%s)' % year
            #logger.fdebug('final title: %s' % (title))

            if volume_label:
                series = re.sub(volume_label, '', series, flags=re.I).strip()
                volume_label = re.sub('[^0-9]', '', volume_label).strip()

            if tpb and gc_booktype is None:
                gc_booktype = 'TPB'
            else:
                if gc_booktype is None:
                    gc_booktype = 'issue'

            logger.fdebug('title: %s' % title)
            logger.fdebug('series: %s' % series)
            logger.fdebug('filename: %s' % filename)
            logger.fdebug('year: %s' % year)
            logger.fdebug('pack: %s' % pack)
            logger.fdebug('tpb/gn/hc: %s' % tpb)
            if all([pack, tpb]):
                logger.fdebug('volumes: %s' % volume_issues)
            else:
                if volume_label:
                    logger.fdebug('volume: %s' % volume_label)
                if annuals:
                    logger.fdebug('annuals: %s' % annuals)
                logger.fdebug('issues: %s' % issues)

            return {'title': title,
                    'filename': filename,
                    'series': series,
                    'year': year,
                    'pack': pack,
                    'volume': volume_label,
                    'annuals': annuals,
                    'gc_booktype': gc_booktype,
                    'issues': issues}
        else:
            return None

    def pack_check(self, issues, packinfo):
        try:
            pack_numbers = packinfo['pack_numbers']
            issue_range = packinfo['pack_issuelist']['issue_range']
            ist = re.sub('#', '', issues).strip()
            iss = ist.find('-')
            first_iss = issues[:iss].strip()
            last_iss = issues[iss+1:].strip()
            if all([int(first_iss) in issue_range, int(last_iss) in issue_range]):
                logger.fdebug('first issue(%s) and last issue (%s) of ddl link fall within pack range of %s' % (first_iss, last_iss, pack_numbers))
                return True
        except Exception as e:
            pass

        return False

    def issue_list(self, pack):
        # packlist = [x.strip() for x in pack.split(',)]
        packlist = pack.replace('+', ' ').replace(',', ' ').split()
        #logger.fdebug(packlist)
        plist = []
        pack_issues = []
        for pl in packlist:
            if '-' in pl:
                plist.append(
                    list(
                        range(int(pl[: pl.find('-')]), int(pl[pl.find('-') + 1 :]) + 1)
                    )
                )
            else:
                if 'TPBs' not in pl:
                    plist.append(int(pl))
                else:
                    plist.append('TPBs')

        for pi in plist:
            if type(pi) == list:
                for x in pi:
                    pack_issues.append(x)
            else:
                pack_issues.append(pi)

        pack_issues.sort()
        logger.fdebug("pack_issues: %s" % pack_issues)


# if __name__ == '__main__':
#    ab = GC(sys.argv[1]) #'justice league aquaman') #sys.argv[0])
#    #c = ab.search()
#    b = ab.loadsite('test', sys.argv[2])
#    c = ab.parse_downloadresults('test', '60MB')
#    #c = ab.issue_list(sys.argv[2])
