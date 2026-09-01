"""Persisted collection quality monitoring and guarded comic upgrades."""

import datetime
import hashlib
import json
import os
import re
import shutil
import statistics
import threading
import urllib.parse
import warnings
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image, ImageFile

import rarfile
if not hasattr(rarfile, 'RarFile'):
    # The bundled dependency can shadow the installed module with an empty
    # package initializer.
    from rarfile import rarfile as rarfile

import mylar
from mylar import db, job_manager, logger, quality_attempts, quality_discovery
from mylar.acquisition_models import (
    AcquisitionCandidate,
    DownloadRoute,
    PackSourceIdentity,
    canonical_url,
)
from mylar.release_identity import normalize_issue, normalize_series, normalize_year


IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp', '.tif', '.tiff'}
TIERS = {'very_low': 0, 'low': 1, 'standard': 2, 'high': 3, 'very_high': 4, 'unknown': -1}
_DRAIN_LOCK = threading.Lock()
_SCHEMA_READY_FILES = set()
ACTIONS = {
    'very_low': 'upgrade_first', 'low': 'upgrade_likely',
    'standard': 'compare_release', 'high': 'probably_keep',
    'very_high': 'probably_keep', 'unknown': 'unknown',
}
MEASURED_REJECTION_MARKERS = (
    'not measurably higher resolution',
    'ComicInfo IssueID does not match',
    'ComicInfo is missing a ComicVine IssueID',
    'materially fewer pages',
    'implausibly more pages',
)
REPEATED_ROUTE_FAILURE_THRESHOLD = 3
REPEATED_ROUTE_BACKOFF_MULTIPLIER = 7
DEFAULT_SETTINGS = {
    'monitor_enabled': 1,
    'auto_upgrade': 0,
    'include_compare': 1,
    'allow_ai_upscaled': 0,
    'scan_interval_hours': 168,
    'candidate_retry_hours': 24,
    'max_auto_upgrades': 48,
    'backup_retention_days': 30,
}
ImageFile.LOAD_TRUNCATED_IMAGES = False


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _schema_cache_key(database):
    filename = getattr(database, 'filename', None)
    if not filename:
        return None
    try:
        return os.path.realpath(db.dbFilename(filename))
    except Exception:
        return str(filename)


def ensure_schema(database=None):
    database = database or db.DBConnection()
    if getattr(database, '_quality_schema_ready', False):
        return database
    schema_key = _schema_cache_key(database)
    if schema_key and schema_key in _SCHEMA_READY_FILES:
        database._quality_schema_ready = True
        database._quality_discovery_schema_ready = True
        return database
    database.action(
        'CREATE TABLE IF NOT EXISTS library_quality('
        'path TEXT PRIMARY KEY, IssueID TEXT, ComicID TEXT, series TEXT, '
        'issue_number TEXT, year TEXT, publisher TEXT, archive_bytes INTEGER, '
        'page_count INTEGER, sample_count INTEGER, median_short_edge INTEGER, '
        'median_long_edge INTEGER, minimum_short_edge INTEGER, minimum_long_edge INTEGER, '
        'median_megapixels REAL, density REAL, dominant_format TEXT, '
        'comicinfo_status TEXT, content_fingerprint TEXT, scan_status TEXT, '
        'error TEXT, quality_tier TEXT, '
        'upgrade_action TEXT, present INTEGER DEFAULT 1, scanned_at TEXT, '
        'last_checked_at TEXT, available_count INTEGER DEFAULT 0, '
        'candidate_title TEXT, candidate_url TEXT, candidate_provider TEXT, '
        'candidate_variant TEXT, candidate_bytes INTEGER, '
        'candidate_options_json TEXT, '
        'automation_status TEXT, last_attempt_at TEXT, last_upgraded_at TEXT, '
        'ownership_status TEXT, canonical_path TEXT, local_comparison TEXT)'
    )
    database.action(
        'CREATE TABLE IF NOT EXISTS quality_scan_runs('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, '
        'finished_at TEXT, status TEXT NOT NULL, archive_count INTEGER DEFAULT 0, '
        'candidate_count INTEGER DEFAULT 0, error TEXT)'
    )
    database.action(
        'CREATE TABLE IF NOT EXISTS quality_upgrade_attempts('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, IssueID TEXT NOT NULL, state TEXT NOT NULL, '
        'candidate_provider TEXT, candidate_url TEXT, candidate_title TEXT, '
        'candidate_resolved_url TEXT, '
        'candidate_variant TEXT, candidate_bytes INTEGER, '
        'candidate_identity_key TEXT, candidate_release_key TEXT, '
        'candidate_options_json TEXT, '
        'baseline_path TEXT NOT NULL, backup_path TEXT, baseline_json TEXT, '
        'candidate_json TEXT, reason TEXT, allow_ai_upscaled INTEGER NOT NULL DEFAULT 0, '
        'created_at TEXT NOT NULL, finished_at TEXT)'
    )
    database.action(
        'CREATE TABLE IF NOT EXISTS quality_candidate_paths('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, IssueID TEXT NOT NULL, '
        'attempt_id INTEGER, candidate_url TEXT NOT NULL, wrapper_key TEXT NOT NULL, '
        'variant TEXT, advertised_size TEXT, candidate_bytes INTEGER, '
        'release_section TEXT, host TEXT, '
        'link_type TEXT, wrapper_url TEXT, target_url TEXT, target_host TEXT, '
        'native_supported INTEGER NOT NULL DEFAULT 0, '
        "availability_state TEXT NOT NULL DEFAULT 'advertised', "
        "download_state TEXT NOT NULL DEFAULT 'untried', reason TEXT, "
        'discovered_at TEXT NOT NULL, checked_at TEXT, attempted_at TEXT)'
    )
    database.action(
        'CREATE TABLE IF NOT EXISTS quality_settings('
        'id INTEGER PRIMARY KEY CHECK(id=1), monitor_enabled INTEGER NOT NULL DEFAULT 1, '
        'auto_upgrade INTEGER NOT NULL DEFAULT 0, include_compare INTEGER NOT NULL DEFAULT 1, '
        'allow_ai_upscaled INTEGER NOT NULL DEFAULT 0, '
        'scan_interval_hours INTEGER NOT NULL DEFAULT 168, '
        'candidate_retry_hours INTEGER NOT NULL DEFAULT 24, '
        'max_auto_upgrades INTEGER NOT NULL DEFAULT 48, '
        'backup_retention_days INTEGER NOT NULL DEFAULT 30)'
    )
    database.action(
        'CREATE TABLE IF NOT EXISTS quality_pack_cache('
        'path TEXT PRIMARY KEY, cache_key TEXT NOT NULL, '
        'source_signature TEXT NOT NULL, manifest_json TEXT NOT NULL, '
        'archive_count INTEGER NOT NULL DEFAULT 0, '
        'total_bytes INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL, '
        'canonical_path TEXT, indexed_at TEXT NOT NULL, last_used_at TEXT)'
    )
    database.action(
        'CREATE TABLE IF NOT EXISTS quality_pack_sources('
        'content_key TEXT NOT NULL, candidate_url TEXT NOT NULL, '
        "resolved_url TEXT NOT NULL DEFAULT '', release_key TEXT, "
        'bound_at TEXT NOT NULL, '
        'PRIMARY KEY(content_key,candidate_url,resolved_url))'
    )
    quality_discovery.ensure_schema(database)
    for table, columns in (
        ('library_quality', (
            ('candidate_variant', 'TEXT'),
            ('candidate_bytes', 'INTEGER'),
            ('candidate_options_json', 'TEXT'),
            ('content_fingerprint', 'TEXT'),
            ('ownership_status', 'TEXT'),
            ('canonical_path', 'TEXT'),
            ('local_comparison', 'TEXT'),
        )),
        ('quality_upgrade_attempts', (
            ('candidate_resolved_url', 'TEXT'),
            ('candidate_variant', 'TEXT'),
            ('candidate_bytes', 'INTEGER'),
            ('candidate_identity_key', 'TEXT'),
            ('candidate_release_key', 'TEXT'),
            ('candidate_options_json', 'TEXT'),
            ('allow_ai_upscaled', 'INTEGER NOT NULL DEFAULT 0'),
        )),
        ('quality_candidate_paths', (
            ('release_section', 'TEXT'),
        )),
        ('quality_settings', (
            ('candidate_retry_hours', 'INTEGER NOT NULL DEFAULT 24'),
            ('allow_ai_upscaled', 'INTEGER NOT NULL DEFAULT 0'),
        )),
    ):
        existing = {
            row['name'] if hasattr(row, 'keys') else row[1]
            for row in database.select('PRAGMA table_info(%s)' % table)
        }
        for column, column_type in columns:
            if column not in existing:
                database.action(
                    'ALTER TABLE %s ADD COLUMN %s %s'
                    % (table, column, column_type)
                )
    database.action(
        'INSERT OR IGNORE INTO quality_settings('
        'id,monitor_enabled,auto_upgrade,include_compare,allow_ai_upscaled,'
        'scan_interval_hours,'
        'candidate_retry_hours,max_auto_upgrades,backup_retention_days) '
        'VALUES(1,1,0,1,0,168,24,48,30)'
    )
    database.action('CREATE INDEX IF NOT EXISTS library_quality_action ON library_quality(present,upgrade_action,available_count)')
    database.action('CREATE INDEX IF NOT EXISTS library_quality_issue ON library_quality(IssueID)')
    database.action('CREATE INDEX IF NOT EXISTS library_quality_fingerprint ON library_quality(content_fingerprint,present)')
    database.action('CREATE INDEX IF NOT EXISTS quality_attempt_issue_state ON quality_upgrade_attempts(IssueID,state)')
    database.action(
        'CREATE UNIQUE INDEX IF NOT EXISTS quality_candidate_path_identity '
        'ON quality_candidate_paths(IssueID,candidate_url,wrapper_key)'
    )
    database.action(
        'CREATE INDEX IF NOT EXISTS quality_candidate_path_state '
        'ON quality_candidate_paths(IssueID,availability_state,download_state)'
    )
    database.action(
        'CREATE INDEX IF NOT EXISTS quality_pack_cache_identity '
        'ON quality_pack_cache(cache_key,state)'
    )
    database.action(
        'CREATE INDEX IF NOT EXISTS quality_pack_source_candidate '
        'ON quality_pack_sources(candidate_url,content_key)'
    )
    if schema_key:
        _SCHEMA_READY_FILES.add(schema_key)
    database._quality_schema_ready = True
    database._quality_discovery_schema_ready = True
    return database


def settings(database=None):
    database = ensure_schema(database)
    row = database.selectone('SELECT * FROM quality_settings WHERE id=1').fetchone()
    return dict(row) if row else dict(DEFAULT_SETTINGS)


def update_settings(values, database=None):
    database = ensure_schema(database)
    clean = {}
    for key in (
        'monitor_enabled', 'auto_upgrade', 'include_compare',
        'allow_ai_upscaled',
    ):
        if key in values:
            clean[key] = int(str(values[key]).lower() in ('1', 'true', 'yes', 'on'))
    for key, minimum, maximum in (
        ('scan_interval_hours', 24, 720),
        ('candidate_retry_hours', 24, 168),
        ('max_auto_upgrades', 1, 100),
        ('backup_retention_days', 1, 365),
    ):
        if key in values:
            clean[key] = max(minimum, min(maximum, int(values[key])))
    if clean:
        database.upsert('quality_settings', clean, {'id': 1})
        quality_discovery.invalidate(database, 'quality settings changed')
    return settings(database)


def _tier(short_edge, long_edge):
    if short_edge is None or long_edge is None:
        return 'unknown'
    if short_edge >= 2000 and long_edge >= 3000:
        return 'very_high'
    if short_edge >= 1600 and long_edge >= 2400:
        return 'high'
    if short_edge >= 1200 and long_edge >= 1800:
        return 'standard'
    if short_edge >= 900 and long_edge >= 1350:
        return 'low'
    return 'very_low'


def _sample_indexes(count):
    if count <= 3:
        return list(range(count))
    return sorted({1, count // 2, count - 2})


def _issueid_from_web(web):
    match = re.search(
        r'(?:4000-|issue:|Issue ID\s*)(\d+)', web or '', re.I
    )
    return match.group(1) if match else None


def _archive_page_image(info):
    """Exclude platform metadata that merely carries an image extension."""
    path = Path(str(info.filename).replace('\\', '/'))
    if any(part.casefold() == '__macosx' for part in path.parts):
        return False
    if path.name.startswith('._'):
        return False
    return path.suffix.lower() in IMAGE_EXTENSIONS


def _open_comic_archive(path):
    """Open ZIP- or RAR-backed comics through one read-only interface."""
    if zipfile.is_zipfile(path):
        return zipfile.ZipFile(path)
    return rarfile.RarFile(path, mode='r')


def _obvious_extra_page(info):
    """Recognize explicitly named cover variants and scanner credit pages."""
    if not _archive_page_image(info):
        return False
    name = Path(str(info.filename).replace('\\', '/')).name.casefold()
    normalized = ' '.join(re.findall(r'[a-z0-9]+', name))
    return bool(
        re.search(r'\b(?:variant|cover only|covers only)\b', normalized)
        or re.match(r'^zz', name)
    )


def _archive_obvious_extra_pages(path):
    """Count only filename-explicit extras; unknown pages stay protected."""
    try:
        with _open_comic_archive(path) as archive:
            return sum(
                1 for info in archive.infolist()
                if not info.is_dir() and _obvious_extra_page(info)
            )
    except Exception:
        return 0


def archive_content_fingerprint(infos):
    """Hash comic page payloads while ignoring names and mutable metadata.

    ZIP CRC and uncompressed size identify the page bytes without inflating the
    archive.  ComicTagger may rewrite ComicInfo.xml and member names, so neither
    is part of this identity.  Page order is retained to avoid conflating books
    assembled from the same images in a different sequence.
    """
    pages = [info for info in infos if not info.is_dir() and _archive_page_image(info)]
    if not pages:
        return None
    digest = hashlib.sha256()
    for info in pages:
        digest.update(('%08x:%d\n' % (
            int(getattr(info, 'CRC', 0) or 0), info.file_size,
        )).encode('ascii'))
    return digest.hexdigest()


def audit_archive(path, root=None):
    path = Path(path)
    result = {
        'path': str(path), 'IssueID': None, 'series': '', 'issue_number': '',
        'year': '', 'publisher': '', 'archive_bytes': None, 'exists': True,
        'page_count': 0, 'sample_count': 0, 'median_short_edge': None,
        'median_long_edge': None, 'minimum_short_edge': None,
        'minimum_long_edge': None, 'median_megapixels': None, 'density': None,
        'dominant_format': '', 'comicinfo_status': 'missing', 'scan_status': 'ok',
        'content_fingerprint': None, 'error': '',
    }
    try:
        result['archive_bytes'] = path.stat().st_size
        with _open_comic_archive(path) as archive:
            infos = [i for i in archive.infolist() if not i.is_dir()]
            metadata_files = [i for i in infos if Path(i.filename).name.lower() == 'comicinfo.xml']
            if len(metadata_files) == 1:
                xml = ET.fromstring(archive.read(metadata_files[0]))
                result['comicinfo_status'] = 'ok'
                for tag, key in (('Series', 'series'), ('Number', 'issue_number'), ('Year', 'year'), ('Publisher', 'publisher')):
                    result[key] = (xml.findtext(tag) or '').strip()
                result['IssueID'] = _issueid_from_web(xml.findtext('Web') or '')
            elif len(metadata_files) > 1:
                result['comicinfo_status'] = 'multiple'
            images = [i for i in infos if _archive_page_image(i)]
            result['page_count'] = len(images)
            result['content_fingerprint'] = archive_content_fingerprint(images)
            if not images:
                raise ValueError('archive contains no image pages')
            samples = []
            for index in _sample_indexes(len(images)):
                info = images[index]
                with archive.open(info) as source, warnings.catch_warnings():
                    warnings.simplefilter('ignore')
                    with Image.open(source) as image:
                        width, height = image.size
                        short, long = sorted((width, height))
                        mp = width * height / 1000000.0
                        samples.append((short, long, mp, info.file_size / 1024.0 / mp if mp else 0, (image.format or 'unknown').upper()))
            result.update({
                'sample_count': len(samples),
                'median_short_edge': round(statistics.median(x[0] for x in samples)),
                'median_long_edge': round(statistics.median(x[1] for x in samples)),
                'minimum_short_edge': min(x[0] for x in samples),
                'minimum_long_edge': min(x[1] for x in samples),
                'median_megapixels': round(statistics.median(x[2] for x in samples), 2),
                'density': round(statistics.median(x[3] for x in samples), 1),
                'dominant_format': Counter(x[4] for x in samples).most_common(1)[0][0],
            })
    except Exception as error:
        if isinstance(error, FileNotFoundError):
            result['exists'] = False
        result['scan_status'] = 'error'
        result['error'] = '%s: %s' % (type(error).__name__, error)
    if result['scan_status'] == 'ok' and result['page_count'] <= 3:
        result['scan_status'] = 'incomplete'
        result['error'] = 'archive contains only %d comic page(s)' % result['page_count']
    result['quality_tier'] = _tier(result['median_short_edge'], result['median_long_edge'])
    result['upgrade_action'] = 'repair_first' if result['scan_status'] != 'ok' else ACTIONS[result['quality_tier']]
    return result


def _library_path(row):
    location = row['Location']
    if not location:
        return None
    if os.path.isabs(location):
        return os.path.normpath(location)
    return os.path.normpath(os.path.join(row['ComicLocation'] or mylar.CONFIG.DESTINATION_DIR, location))


def _issue_inventory(database):
    """Return canonical file locations and every known issue identity."""
    rows = database.select(
        "SELECT i.IssueID,i.ComicID,i.Location,i.Status,c.ComicLocation "
        "FROM issues i JOIN comics c ON c.ComicID=i.ComicID "
        "UNION ALL "
        "SELECT a.IssueID,a.ComicID,a.Location,a.Status,c.ComicLocation "
        "FROM annuals a JOIN comics c ON c.ComicID=a.ComicID "
        "WHERE NOT a.Deleted"
    )
    paths = {}
    identities = {}
    for row in rows:
        issueid = str(row['IssueID'])
        item = {
            'IssueID': issueid,
            'ComicID': str(row['ComicID']),
            'Status': str(row['Status'] or ''),
            'path': _library_path(row),
        }
        identities.setdefault(issueid, []).append(item)
        if (
            item['path']
            and item['Status'] in ('Downloaded', 'Archived')
        ):
            paths[item['path']] = item
    return paths, identities


def _issue_path_map(database):
    """Compatibility view of canonical Downloaded and Archived locations."""
    paths, _identities = _issue_inventory(database)
    return {
        path: (item['IssueID'], item['ComicID'])
        for path, item in paths.items()
    }


def _quality_dimensions(row):
    return (
        TIERS.get(str(row['quality_tier'] or 'unknown'), -1),
        int(row['median_short_edge'] or 0),
        int(row['median_long_edge'] or 0),
    )


def _archive_page_signature(path):
    """Return an order-independent identity for ZIP- or RAR-backed pages."""
    try:
        with _open_comic_archive(path) as archive:
            pages = [
                (int(getattr(item, 'CRC', 0) or 0), item.file_size)
                for item in archive.infolist()
                if not item.is_dir() and _archive_page_image(item)
            ]
        return tuple(sorted(pages))
    except Exception:
        return ()


def _classify_local_copies(database):
    """Separate healthy extra copies from broken archives and provider work."""
    rows = database.select(
        'SELECT * FROM library_quality WHERE present=1 ORDER BY path'
    )
    by_issue = {}
    for row in rows:
        if row['IssueID']:
            by_issue.setdefault(str(row['IssueID']), []).append(row)

    for row in rows:
        ownership = row['ownership_status']
        if ownership in (
            'story_arc_untracked', 'untracked_collection',
            'untracked_identity', 'unidentified',
        ):
            database.action(
                "UPDATE library_quality SET upgrade_action=CASE WHEN "
                "scan_status='ok' THEN 'review_identity' ELSE 'repair_first' END,"
                'automation_status=? WHERE path=?',
                [ownership, row['path']],
            )
            continue
        if ownership not in ('alternate_copy', 'story_arc_copy'):
            continue
        peers = [
            peer for peer in by_issue.get(str(row['IssueID']), [])
            if peer['path'] != row['path']
            and peer['ownership_status'] in (
                'tracked_primary', 'tracked_archived'
            )
        ]
        if not peers:
            comparison = 'known_identity_without_primary'
            canonical_path = row['canonical_path']
        else:
            canonical = max(
                peers,
                key=lambda peer: (
                    _quality_dimensions(peer),
                    int(peer['page_count'] or 0),
                    int(peer['archive_bytes'] or 0),
                ),
            )
            canonical_path = canonical['path']
            if (
                row['content_fingerprint']
                and row['content_fingerprint'] == canonical['content_fingerprint']
                or _archive_page_signature(row['path'])
                == _archive_page_signature(canonical['path'])
                != ()
            ):
                comparison = 'exact_duplicate'
            elif _quality_dimensions(row) > _quality_dimensions(canonical):
                row_pages = max(
                    1,
                    int(row['page_count'] or 0)
                    - _archive_obvious_extra_pages(row['path']),
                )
                canonical_pages = max(
                    1,
                    int(canonical['page_count'] or 0)
                    - _archive_obvious_extra_pages(canonical['path']),
                )
                comparison = (
                    'local_upgrade_available'
                    if row_pages >= max(1, int(canonical_pages * 0.8))
                    else 'local_upgrade_risky'
                )
            elif _quality_dimensions(row) < _quality_dimensions(canonical):
                comparison = 'local_inferior'
            elif int(row['page_count'] or 0) == int(canonical['page_count'] or 0):
                comparison = 'local_equivalent'
            else:
                comparison = 'local_alternate'
        if ownership == 'story_arc_copy':
            status = (
                'story_arc_duplicate'
                if comparison == 'exact_duplicate'
                else 'story_arc_copy'
            )
        else:
            status = comparison
        database.action(
            'UPDATE library_quality SET canonical_path=?,local_comparison=?,'
            "upgrade_action=CASE WHEN scan_status='ok' THEN 'review_copy' "
            "ELSE 'repair_first' END,automation_status=? WHERE path=?",
            [canonical_path, comparison, status, row['path']],
        )


def scan_library(root=None, workers=6, context=None, database=None):
    database = ensure_schema(database)
    root = Path(root or mylar.CONFIG.DESTINATION_DIR).resolve()
    started = _now()
    cursor = database.action("INSERT INTO quality_scan_runs(started_at,status) VALUES(?,'running')", [started])
    run_id = cursor.lastrowid
    paths = sorted(
        (
            p for p in root.rglob('*')
            if p.suffix.lower() in ('.cbz', '.cbr')
        ),
        key=lambda p: str(p).lower(),
    )
    path_map, identity_map = _issue_inventory(database)
    database.action('UPDATE library_quality SET present=0')
    candidates = 0
    inferred_issueids = set()
    try:
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as executor:
            for index, row in enumerate(executor.map(audit_archive, paths), 1):
                # Cleanup can remove a file after the initial path snapshot.
                # It is absent, not a present broken archive, and must not
                # abort or poison the otherwise valid inventory run.
                if row.get('exists') is False:
                    continue
                normalized_path = os.path.normpath(row['path'])
                mapped = path_map.get(normalized_path)
                if mapped:
                    row['IssueID'] = mapped['IssueID']
                    row['ComicID'] = mapped['ComicID']
                    row['ownership_status'] = (
                        'tracked_archived'
                        if mapped['Status'] == 'Archived'
                        else 'tracked_primary'
                    )
                    row['canonical_path'] = normalized_path
                    row['local_comparison'] = 'canonical'
                else:
                    known = identity_map.get(str(row['IssueID']))
                    if known:
                        row['ComicID'] = known[0]['ComicID']
                        known_canonical = next(
                            (
                                item['path'] for item in known
                                if item['path']
                                and item['Status'] in (
                                    'Downloaded', 'Archived'
                                )
                            ),
                            None,
                        )
                        inferred_primary = next(
                            (
                                item for item in known
                                if not known_canonical
                                and str(row['IssueID']) not in inferred_issueids
                                and item['Status'] in ('Downloaded', 'Archived')
                                and '/StoryArcs/' not in normalized_path
                            ),
                            None,
                        )
                        if inferred_primary:
                            inferred_issueids.add(str(row['IssueID']))
                            row['ownership_status'] = (
                                'tracked_archived'
                                if inferred_primary['Status'] == 'Archived'
                                else 'tracked_primary'
                            )
                            row['canonical_path'] = normalized_path
                            row['local_comparison'] = 'canonical'
                        else:
                            row['ownership_status'] = (
                                'story_arc_copy'
                                if '/StoryArcs/' in normalized_path
                                else 'alternate_copy'
                            )
                            row['canonical_path'] = known_canonical
                        if row['scan_status'] == 'ok':
                            if not inferred_primary:
                                row['upgrade_action'] = 'review_copy'
                            row['error'] = ''
                    else:
                        row['ComicID'] = None
                        if '/StoryArcs/' in normalized_path:
                            row['ownership_status'] = 'story_arc_untracked'
                        elif int(row.get('page_count') or 0) >= 60:
                            row['ownership_status'] = 'untracked_collection'
                        else:
                            row['ownership_status'] = (
                                'untracked_identity'
                                if row['IssueID'] else 'unidentified'
                            )
                        row['canonical_path'] = None
                        row['local_comparison'] = 'unmapped'
                        row['upgrade_action'] = 'repair_first'
                        row['error'] = (
                            'archive ComicVine identity is not tracked by Mylar'
                            if row['IssueID']
                            else 'archive has no ComicVine issue identity'
                        )
                row['present'] = 1
                row['scanned_at'] = _now()
                candidates += int(
                    row.get('ownership_status') == 'tracked_primary'
                    and row['upgrade_action'] in (
                        'upgrade_first', 'upgrade_likely', 'compare_release'
                    )
                )
                values = {key: row.get(key) for key in (
                    'IssueID','ComicID','series','issue_number','year','publisher','archive_bytes',
                    'page_count','sample_count','median_short_edge','median_long_edge','minimum_short_edge',
                    'minimum_long_edge','median_megapixels','density','dominant_format','comicinfo_status',
                    'content_fingerprint','scan_status','error','quality_tier',
                    'upgrade_action','present','scanned_at','ownership_status',
                    'canonical_path','local_comparison')}
                database.upsert('library_quality', values, {'path': row['path']})
                if context and (index % 100 == 0 or index == len(paths)):
                    context.heartbeat(progress=min(90, int(index * 90 / max(1, len(paths)))), result={'scanned': index, 'total': len(paths)})
        _classify_local_copies(database)
        database.action("UPDATE quality_scan_runs SET finished_at=?,status='completed',archive_count=?,candidate_count=? WHERE id=?", [_now(), len(paths), candidates, run_id])
        quality_discovery.invalidate(database, 'library quality scan completed')
        return {'run_id': run_id, 'archives': len(paths), 'candidates': candidates}
    except Exception as error:
        database.action("UPDATE quality_scan_runs SET finished_at=?,status='failed',error=? WHERE id=?", [_now(), str(error), run_id])
        raise


def _normalize(value):
    return ' '.join(re.findall(r'[a-z0-9]+', str(value or '').lower()))


def _parse_timestamp(value):
    if not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


def _recent_candidate_attempts(database, issueid, cooldown_hours):
    now = datetime.datetime.now(datetime.timezone.utc)
    ordinary_cutoff = now - datetime.timedelta(
        hours=max(24, int(cooldown_hours))
    )
    # A candidate whose archive was successfully downloaded and measured is
    # not useful to fetch again every day. Recheck it monthly so a replaced
    # release can still be discovered without consuming the daily upgrade cap.
    measured_rejection_cutoff = now - datetime.timedelta(days=30)
    repeated_route_cutoff = now - datetime.timedelta(
        hours=max(
            7 * 24,
            int(cooldown_hours) * REPEATED_ROUTE_BACKOFF_MULTIPLIER,
        )
    )
    rows = database.select(
        "SELECT candidate_url,candidate_variant,candidate_options_json,"
        "candidate_identity_key,candidate_release_key,state,reason,finished_at "
        "FROM quality_upgrade_attempts WHERE IssueID=? AND state IN "
        "('rejected','download_failed','not_available','completed','rolled_back',"
        "'available','live_unhandled','temporary','paths_available',"
        "'paths_advertised') "
        "ORDER BY id DESC",
        [str(issueid)],
    )
    observed_release_urls = {
        str(row['candidate_url']).rstrip('/')
        for row in database.select(
            'SELECT DISTINCT candidate_url FROM quality_upgrade_attempts '
            'WHERE candidate_url IS NOT NULL AND '
            '(candidate_variant IS NOT NULL '
            'OR candidate_options_json IS NOT NULL)'
        )
    }
    suppressed = set()
    repeated_route_failures = Counter()
    pre_variant_counts = {}
    for attempt in rows:
        # Pre-variant history gets one migration retry so an old SD fallback
        # cannot permanently hide a currently advertised HD release.
        if not attempt['candidate_url']:
            continue
        candidate_url = str(attempt['candidate_url']).rstrip('/')
        finished = _parse_timestamp(attempt['finished_at'])
        reason = str(attempt['reason'] or '').lower()
        identity_key = str(attempt['candidate_identity_key'] or '')
        if (
            identity_key
            and finished is not None
            and finished >= repeated_route_cutoff
            and any(marker in reason for marker in (
                'all download mirrors',
                'all available links',
                'download attempt failed',
                'failed to download',
            ))
        ):
            repeated_route_failures[(candidate_url, identity_key)] += 1
        if (
            not attempt['candidate_variant']
            and not attempt['candidate_options_json']
            and not attempt['candidate_release_key']
            and candidate_url not in observed_release_urls
        ):
            pre_variant_counts[candidate_url] = (
                pre_variant_counts.get(candidate_url, 0) + 1
            )
            if pre_variant_counts[candidate_url] < 2:
                continue
        cutoff = ordinary_cutoff
        if (
            attempt['state'] == 'rejected'
            and any(
                marker in str(attempt['reason'] or '')
                for marker in MEASURED_REJECTION_MARKERS
            )
        ):
            cutoff = measured_rejection_cutoff
        if finished is None or finished >= cutoff:
            suppressed.add(candidate_url)
    suppressed.update(
        candidate_url
        for (candidate_url, _identity_key), count
        in repeated_route_failures.items()
        if count >= REPEATED_ROUTE_FAILURE_THRESHOLD
    )
    return suppressed


def _recent_measured_rejection(database, issueid, candidate_url):
    """Return whether this exact release has a definitive recent rejection."""
    cutoff = datetime.datetime.now(
        datetime.timezone.utc
    ) - datetime.timedelta(days=30)
    rows = database.select(
        "SELECT reason,finished_at FROM quality_upgrade_attempts WHERE "
        "IssueID=? AND state='rejected' AND RTRIM(candidate_url,'/')=? "
        'ORDER BY id DESC',
        [str(issueid), str(candidate_url or '').rstrip('/')],
    )
    for attempt in rows:
        if not any(
            marker in str(attempt['reason'] or '')
            for marker in MEASURED_REJECTION_MARKERS
        ):
            continue
        finished = _parse_timestamp(attempt['finished_at'])
        if finished is None or finished >= cutoff:
            return True
    return False


def _recent_cached_content_failure(
    database, issueid, candidate_url, cache_key=None
):
    """Return whether this exact cached manifest lacked the target issue."""
    if not cache_key:
        return False
    cutoff = datetime.datetime.now(
        datetime.timezone.utc
    ) - datetime.timedelta(days=30)
    rows = database.select(
        "SELECT reason,finished_at FROM quality_upgrade_attempts WHERE "
        "IssueID=? AND state IN ('download_failed','paths_advertised',"
        "'paths_available','live_unhandled','temporary') AND "
        "RTRIM(candidate_url,'/')=? AND candidate_release_key=? "
        'ORDER BY id DESC',
        [
            str(issueid), str(candidate_url or '').rstrip('/'),
            str(cache_key),
        ],
    )
    for attempt in rows:
        if 'post-processing found no matching issue' not in str(
            attempt['reason'] or ''
        ):
            continue
        finished = _parse_timestamp(attempt['finished_at'])
        if finished is None or finished >= cutoff:
            return True
    return False


def _recent_cached_release_attempt(
    database, issueid, candidate_url, cache_key, cooldown_hours,
    content_fingerprint=None,
):
    """Cool down only attempts against this immutable cached member."""
    if not cache_key:
        return False
    now = datetime.datetime.now(datetime.timezone.utc)
    ordinary_cutoff = now - datetime.timedelta(
        hours=max(24, int(cooldown_hours))
    )
    measured_rejection_cutoff = now - datetime.timedelta(days=30)
    rows = database.select(
        "SELECT candidate_release_key,candidate_json,state,reason,finished_at "
        "FROM quality_upgrade_attempts WHERE "
        "IssueID=? AND RTRIM(candidate_url,'/')=? "
        "AND state IN ('rejected','download_failed','not_available','completed',"
        "'rolled_back','available','live_unhandled','temporary',"
        "'paths_available','paths_advertised') ORDER BY id DESC",
        [
            str(issueid), str(candidate_url or '').rstrip('/'),
        ],
    )
    for attempt in rows:
        same_release = (
            str(attempt['candidate_release_key'] or '') == str(cache_key)
        )
        if not same_release and content_fingerprint:
            try:
                candidate = json.loads(attempt['candidate_json'] or '{}')
            except (TypeError, ValueError):
                candidate = {}
            same_release = (
                str(candidate.get('content_fingerprint') or '')
                == str(content_fingerprint)
            )
        if not same_release:
            continue
        cutoff = ordinary_cutoff
        if (
            attempt['state'] == 'rejected'
            and any(
                marker in str(attempt['reason'] or '')
                for marker in MEASURED_REJECTION_MARKERS
            )
        ):
            cutoff = measured_rejection_cutoff
        finished = _parse_timestamp(attempt['finished_at'])
        if finished is None or finished >= cutoff:
            return True
    return False


def _recent_unscoped_attempt(database, issueid, cooldown_hours):
    """Return whether a candidate-less provider search is still cooling down."""
    now = datetime.datetime.now(datetime.timezone.utc)
    ordinary_cutoff = now - datetime.timedelta(
        hours=max(24, int(cooldown_hours))
    )
    measured_rejection_cutoff = now - datetime.timedelta(days=30)
    rows = database.select(
        "SELECT state,reason,finished_at "
        "FROM quality_upgrade_attempts WHERE IssueID=? AND state IN "
        "('rejected','download_failed','not_available','completed','rolled_back',"
        "'available','live_unhandled','temporary','paths_available',"
        "'paths_advertised') ORDER BY id DESC",
        [str(issueid)],
    )
    for attempt in rows:
        # A candidate-less retry can rediscover a release that was adopted by
        # the preceding scoped attempt after catalog discovery rotates or
        # temporarily loses that page.  Cool down every recent attempt for the
        # issue, not only attempts that also lacked a candidate URL.
        cutoff = ordinary_cutoff
        if (
            attempt['state'] == 'rejected'
            and any(
                marker in str(attempt['reason'] or '')
                for marker in MEASURED_REJECTION_MARKERS
            )
        ):
            cutoff = measured_rejection_cutoff
        finished = _parse_timestamp(attempt['finished_at'])
        if finished is None or finished >= cutoff:
            return True
    return False


def _release_matches(row, title, match_years=None):
    if re.search(r'\b\d+\s*[-–—]\s*\d+\b', str(title or '')):
        return False
    if re.search(r'\b(?:collection|omnibus|compendium|tpb|annuals)\b', str(title or ''), re.I):
        return False
    normalized = _normalize(title)
    series = _normalize(row['series'])
    if series.startswith('the '):
        series = series[4:]
    if normalized.startswith('the '):
        normalized = normalized[4:]
    if not series or not normalized.startswith(series + ' '):
        return False
    issue = str(row['issue_number'] or '').strip().lower()
    advertised_issues = re.findall(
        r'#\s*(\d+(?:\.\d+)?[a-z]*)', str(title or ''), re.I
    )
    if len(advertised_issues) != 1:
        return False
    advertised = advertised_issues[0].lower()
    if re.fullmatch(r'0*\d+', issue) and re.fullmatch(r'0*\d+', advertised):
        if int(issue) != int(advertised):
            return False
    elif _normalize(issue) != _normalize(advertised):
        return False
    remainder = normalized[len(series):].strip()
    first = remainder.split()[0] if remainder else ''
    if re.fullmatch(r'0*\d+', issue) and re.fullmatch(r'0*\d+', first):
        issue_matches = int(issue) == int(first)
    else:
        normalized_issue = _normalize(issue)
        issue_matches = (
            remainder == normalized_issue
            or remainder.startswith(normalized_issue + ' ')
        )
    if not issue_matches:
        return False
    years = {
        str(year)[:4] for year in (
            match_years if match_years is not None else [row['year']]
        ) if re.fullmatch(r'(?:19|20)\d{2}', str(year)[:4])
    }
    return not years or any(year in normalized for year in years)


def _pack_title_labels(title, source_url):
    """Retain issue-range punctuation lost by sitemap fallback titles."""
    labels = [str(title or '')]
    try:
        slug = urllib.parse.unquote(
            urllib.parse.urlparse(str(source_url or '')).path.rstrip('/').split('/')[-1]
        )
    except (TypeError, ValueError):
        slug = ''
    if slug:
        # A raw slug such as ``vol-3-1-70`` contains both a volume boundary
        # and an issue range. Protect the volume pair before restoring range
        # punctuation, otherwise it becomes the nonsensical ``vol #3-1`` and
        # an otherwise exact older run is invisible to discovery.
        slug = re.sub(
            r'\bvol(?:ume)?-(\d{1,3})(?=-)',
            r'volQQ\1QQ',
            slug,
            flags=re.IGNORECASE,
        )
        slug = re.sub(
            r'(?<!\d)((?:19|20)\d{2})-((?:19|20)\d{2})(?!\d)',
            r'\1–\2',
            slug,
        )
        slug = re.sub(
            r'(?<!\d)(\d{1,3})-(\d{1,3})(?!\d)',
            r'#\1–\2',
            slug,
        ).replace('-', ' ')
        slug = re.sub(r'\bvolQQ(\d{1,3})QQ\b', r'vol \1', slug)
        labels.append(slug)
    return labels


def _pack_release_matches(
    row, title, source_url, comic_version=None, match_years=None,
    series_year=None,
):
    """Match only a bounded issue archive containing the requested issue."""
    issue = str(row['issue_number'] or '').strip()
    if not re.fullmatch(r'0*\d+', issue):
        return False
    requested = int(issue)
    from mylar import getcomics
    expected_series = getcomics._pack_series_key(row['series'])
    expected_volume = re.sub(r'[^0-9]', '', str(comic_version or ''))
    for label in _pack_title_labels(title, source_url):
        if re.search(
            r'\b(?:epic\s+collection|collection|omnibus|compendium|deluxe|'
            r'tpbs?|hcs?|gns?|books?\s*#?\s*\d+)\b',
            label,
            re.IGNORECASE,
        ):
            continue
        pack = getcomics._parse_issue_pack_title(label)
        if pack is None or pack['gc_booktype'] != 'issue':
            continue
        if getcomics._pack_series_key(pack['series']) != expected_series:
            continue
        if (
            pack['volume'] and expected_volume
            and str(pack['volume']) != expected_volume
        ):
            continue
        requested_years = {
            str(year)[:4] for year in (
                match_years if match_years is not None else [row['year']]
            ) if re.fullmatch(r'(?:19|20)\d{2}', str(year)[:4])
        }
        pack_years = re.findall(r'(?:19|20)\d{2}', str(pack['year'] or ''))
        if requested_years and pack_years:
            first_year = int(pack_years[0])
            last_year = int(pack_years[-1])
            issue_year_matches = any(
                first_year <= int(year) <= last_year
                for year in requested_years
            )
            series_start_matches = (
                re.fullmatch(r'(?:19|20)\d{2}', str(series_year or '')[:4])
                and first_year <= int(str(series_year)[:4]) <= last_year
            )
            # GetComics commonly labels a bounded full-series pack only with
            # the series' first publication year. Later issues still belong to
            # that pack when the exact series, volume and issue range agree.
            if not issue_year_matches and not series_start_matches:
                continue
        ranges = getcomics._issue_ranges_from_release(pack['normalized'])
        if any(requested in issue_range for issue_range in ranges):
            return True
    return False


def _comic_version(database, comicid):
    try:
        row = database.selectone(
            'SELECT ComicVersion FROM comics WHERE ComicID=?', [str(comicid)]
        ).fetchone()
    except Exception:
        return None
    return row['ComicVersion'] if row else None


def _comic_year(database, comicid):
    try:
        row = database.selectone(
            'SELECT ComicYear FROM comics WHERE ComicID=?', [str(comicid)]
        ).fetchone()
    except Exception:
        return None
    return row['ComicYear'] if row else None


def _trusted_release_page_owners(database):
    """Map proven exact-member pages to their single watched ComicID.

    Sitemap titles can omit a pack's publication years, making identically
    named volumes look interchangeable. Two distinct completed exact-member
    acquisitions are durable evidence for one watched run. Mixed-owner pages
    remain unrestricted because crossover and multi-volume packs are valid.
    """
    try:
        rows = database.select(
            "SELECT RTRIM(mainlink,'/') source_url,comicid,"
            'COUNT(DISTINCT issueid) evidence FROM ddl_info WHERE '
            "status='Completed' AND mainlink IS NOT NULL AND comicid IS NOT "
            "NULL AND TRIM(comicid)<>'' AND issueid IS NOT NULL AND "
            "TRIM(issueid)<>'' AND link_type IN "
            "('GC-RemoteZip','GC-CachedPack') GROUP BY "
            "RTRIM(mainlink,'/'),comicid"
        )
    except Exception:
        return {}
    owners = {}
    for row in rows:
        source_url = str(row['source_url'] or '').rstrip('/')
        if not source_url:
            continue
        owners.setdefault(source_url, {})[str(row['comicid'])] = int(
            row['evidence'] or 0
        )
    return {
        source_url: next(iter(evidence))
        for source_url, evidence in owners.items()
        if len(evidence) == 1 and next(iter(evidence.values())) >= 2
    }


def _release_page_spans_multiple_volumes(title, source_url):
    labels = ' '.join(_pack_title_labels(title, source_url))
    volumes = {
        match.group(1)
        for match in re.finditer(
            r'\b(?:vol(?:ume)?|v)[\s-]*([0-9]+)\b', labels,
            re.IGNORECASE,
        )
    }
    return len(volumes) > 1


def _issue_match_years(database, issueid, fallback=None):
    """Return authoritative cover and release years for one tracked issue."""
    years = {str(fallback or '')[:4]}
    for table in ('issues', 'annuals'):
        try:
            row = database.selectone(
                'SELECT IssueDate,ReleaseDate FROM %s WHERE IssueID=? LIMIT 1'
                % table,
                [str(issueid)],
            ).fetchone()
        except Exception:
            row = None
        if row:
            years.update((
                str(row['IssueDate'] or '')[:4],
                str(row['ReleaseDate'] or '')[:4],
            ))
    return {
        year for year in years
        if re.fullmatch(r'(?:19|20)\d{2}', year)
    }


def _row_value(row, key, default=None):
    try:
        value = row[key]
    except (KeyError, TypeError, IndexError):
        return default
    return default if value is None else value


PACK_ARCHIVE_EXTENSIONS = ('.cbr', '.cbz', '.cb7', '.pdf')
PACK_CACHE_PATTERN = re.compile(r'^.+\[__[^/]+__\]$')
PACK_CACHE_NUMERIC_PATTERN = re.compile(r'^.+\[__\d+__\]$')
PACK_MANIFEST_VERSION = 3


def _edge_content_digest(path):
    """Hash a bounded file sample when no archive manifest is available."""
    path = Path(path)
    size = path.stat().st_size
    digest = hashlib.sha256()
    digest.update(str(size).encode('ascii'))
    with path.open('rb') as source:
        if size <= 16 * 1024 * 1024:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(block)
        else:
            digest.update(source.read(128 * 1024))
            source.seek(max(0, size - 128 * 1024))
            digest.update(source.read(128 * 1024))
    return digest.hexdigest()


def _pack_filename_identity(filename):
    """Conservative fallback for the common Series 001 (Year) pack form."""
    stem = Path(str(filename)).stem
    cleaned = re.sub(r'[_]+', ' ', stem)
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    match = re.match(
        r'^(?P<series>.+?)\s+#?(?P<issue>'
        r'0+-0*1|-?\d{1,4}(?:\.\d+)?[\u00bc\u00bd\u00be]?|'
        r'[\u00bc\u00bd\u00be])'
        r'(?=\s|\(|\[|$)',
        cleaned,
    )
    if not match:
        return {'series': '', 'issue_number': '', 'year': ''}
    series = re.sub(r'\s+v\d+$', '', match.group('series'), flags=re.I)
    year = re.search(r'(?<!\d)((?:19|20)\d{2})(?!\d)', cleaned)
    issue_number = match.group('issue')
    if re.fullmatch(r'0+-0*1', issue_number):
        # A common filesystem-safe spelling for issue #-1 inside complete
        # run archives. Final acquisition validation still checks the member
        # against the tracked identity before publication.
        issue_number = '-1'
    else:
        issue_number = normalize_issue(issue_number)
    return {
        'series': series.strip(' .-_'),
        'issue_number': issue_number,
        'year': year.group(1) if year else '',
    }


def _pack_member_record(root, path):
    """Return stable payload and parsed identity for one extracted pack file."""
    path = Path(path)
    relative = path.relative_to(root).as_posix()
    record = {
        'relative_path': relative,
        'bytes': path.stat().st_size,
        'payload_key': None,
        'content_fingerprint': None,
        'is_archive': path.suffix.casefold() in PACK_ARCHIVE_EXTENSIONS,
        'issueid': None,
        'series': '',
        'issue_number': '',
        'year': '',
    }
    if record['is_archive'] and path.suffix.casefold() != '.pdf':
        try:
            with _open_comic_archive(path) as archive:
                infos = [info for info in archive.infolist() if not info.is_dir()]
                payload = hashlib.sha256()
                for info in infos:
                    payload.update(('%s\0%d\0%08x\n' % (
                        str(info.filename).replace('\\', '/'),
                        int(info.file_size),
                        int(getattr(info, 'CRC', 0) or 0),
                    )).encode('utf-8', 'surrogateescape'))
                record['payload_key'] = payload.hexdigest()
                pages = [info for info in infos if _archive_page_image(info)]
                if pages:
                    record['content_fingerprint'] = (
                        archive_content_fingerprint(pages)
                    )
                metadata = [
                    info for info in infos
                    if Path(str(info.filename)).name.casefold() == 'comicinfo.xml'
                ]
                if len(metadata) == 1:
                    xml = ET.fromstring(archive.read(metadata[0]))
                    record.update({
                        'series': (xml.findtext('Series') or '').strip(),
                        'issue_number': (xml.findtext('Number') or '').strip(),
                        'year': (xml.findtext('Year') or '').strip(),
                        'issueid': _issueid_from_web(' '.join((
                            xml.findtext('Web') or '',
                            xml.findtext('Notes') or '',
                        ))),
                    })
        except Exception:
            # Filename identity remains useful for malformed or test fixtures;
            # validation still fails closed before library publication.
            pass
    if record['payload_key'] is None:
        record['payload_key'] = _edge_content_digest(path)
    if record['is_archive']:
        try:
            from mylar import filechecker
            parsed = filechecker.FileChecker(
                str(path.parent), file=path.name, pp_mode=True
            ).listFiles()
        except Exception:
            parsed = None
        if parsed:
            record['issueid'] = record['issueid'] or parsed.get('issueid')
            record['series'] = record['series'] or parsed.get('series_name') or ''
            record['issue_number'] = (
                record['issue_number'] or parsed.get('issue_number') or ''
            )
            record['year'] = record['year'] or parsed.get('issue_year') or ''
        fallback = _pack_filename_identity(path.name)
        record['series'] = record['series'] or fallback['series']
        if re.search(
            r'(?:0+-0*1|[\u00bc\u00bd\u00be])(?=\s|\(|\[|$)',
            path.stem,
        ):
            # The legacy FileChecker tokenizes ``0-1`` as issue zero before
            # the filename fallback sees the filesystem-safe negative issue.
            # Explicit special-number spelling is more precise here.
            record['issue_number'] = (
                fallback['issue_number'] or record['issue_number']
            )
        else:
            record['issue_number'] = (
                record['issue_number'] or fallback['issue_number']
            )
        record['year'] = record['year'] or fallback['year']
    return record


def _pack_manifest(extraction, database=None):
    """Index a pack once and give identical extractions one content identity."""
    root = Path(extraction).resolve()
    if not root.is_dir() or not PACK_CACHE_PATTERN.fullmatch(root.name):
        return None
    files = sorted(
        (path for path in root.rglob('*') if path.is_file()),
        key=lambda path: path.relative_to(root).as_posix().casefold(),
    )
    if not files:
        return None
    if any(path.is_symlink() or root not in path.resolve().parents for path in files):
        logger.warn(
            '[QUALITY-UPGRADE] Refusing pack manifest with linked or escaped '
            'content: %s', root,
        )
        return None
    source_signature = hashlib.sha256(('manifest-v%s\n%s' % (
        PACK_MANIFEST_VERSION,
        '\n'.join('%s\0%d\0%d' % (
            path.relative_to(root).as_posix(),
            path.stat().st_size,
            path.stat().st_mtime_ns,
        )
        for path in files
        ),
    )).encode('utf-8', 'surrogateescape')).hexdigest()
    if database is not None:
        try:
            cached = database.selectone(
                'SELECT manifest_json FROM quality_pack_cache '
                'WHERE path=? AND source_signature=?',
                [str(root), source_signature],
            ).fetchone()
        except Exception:
            cached = None
        if cached:
            database.action(
                'UPDATE quality_pack_cache SET last_used_at=? WHERE path=?',
                [_now(), str(root)],
            )
            return json.loads(cached['manifest_json'])
    members = [_pack_member_record(root, path) for path in files]
    content = hashlib.sha256()
    for member in members:
        content.update(('%s\0%d\0%s\n' % (
            member['relative_path'], member['bytes'], member['payload_key'],
        )).encode('utf-8', 'surrogateescape'))
    manifest = {
        'version': PACK_MANIFEST_VERSION,
        'path': str(root),
        'content_key': content.hexdigest(),
        'source_signature': source_signature,
        'archive_count': sum(item['is_archive'] for item in members),
        'total_bytes': sum(item['bytes'] for item in members),
        'members': members,
    }
    if database is not None:
        database.upsert(
            'quality_pack_cache',
            {
                'cache_key': manifest['content_key'],
                'source_signature': source_signature,
                'manifest_json': json.dumps(manifest, sort_keys=True),
                'archive_count': manifest['archive_count'],
                'total_bytes': manifest['total_bytes'],
                'state': 'indexed',
                'canonical_path': None,
                'indexed_at': _now(),
                'last_used_at': _now(),
            },
            {'path': str(root)},
        )
    return manifest


def _pack_cache_key(
    candidate_url, resolved_url, extraction_name, content_key=None
):
    identity = str(content_key or extraction_name or '')
    return hashlib.sha256(
        ('%s|%s|%s' % (
            str(candidate_url or '').rstrip('/'),
            str(resolved_url or '').rstrip('/'),
            identity,
        )).encode('utf-8')
    ).hexdigest()


def _bind_pack_source(
    database, content_key, candidate_url, resolved_url=None, release_key=None
):
    """Bind immutable pack content to the provider route that supplied it."""
    identity = PackSourceIdentity.create(
        content_key, candidate_url, resolved_url, release_key
    )
    if not identity.content_key or not identity.candidate_url:
        return False
    database.upsert(
        'quality_pack_sources',
        {'release_key': identity.release_key or None, 'bound_at': _now()},
        {
            'content_key': identity.content_key,
            'candidate_url': identity.candidate_url,
            'resolved_url': identity.resolved_url,
        },
    )
    return True


def _cached_pack_release_key(candidate_url, member, fallback=None):
    """Return a stable release key for one member of a mutable pack."""
    member = member or {}
    identity = member.get('content_fingerprint') or member.get('payload_key')
    if not identity:
        return fallback
    return hashlib.sha256(
        ('pack-member-v1|%s|%s' % (
            str(candidate_url or '').rstrip('/'), identity,
        )).encode('utf-8')
    ).hexdigest()


def _cached_pack_member(cached_pack, row):
    """Select one unambiguous member for a tracked issue."""
    target_id = str(_row_value(row, 'IssueID', '') or '')
    target_issue = normalize_issue(_row_value(row, 'issue_number', ''))
    target_series = normalize_series(
        _row_value(row, 'ComicName', '') or _row_value(row, 'series', '')
    )
    target_year = normalize_year(
        _row_value(row, 'year', '') or _row_value(row, 'ComicYear', '')
    )
    members = [
        item for item in cached_pack.get('members', [])
        if item.get('is_archive')
    ]
    exact = [
        item for item in members
        if item.get('issueid') and str(item['issueid']) == target_id
    ]
    if len(exact) == 1:
        return exact[0]
    matches = [
        item for item in members
        if normalize_issue(item.get('issue_number')) == target_issue
        and normalize_series(item.get('series')) == target_series
    ]
    explicit_year = [
        item for item in matches
        if target_year and normalize_year(item.get('year')) == target_year
    ]
    if len(explicit_year) == 1:
        return explicit_year[0]
    without_year = [item for item in matches if not normalize_year(item.get('year'))]
    if len(matches) == 1:
        return matches[0]
    if len(without_year) == 1 and not explicit_year:
        return without_year[0]
    return None


def _active_pack_context(issueid, extraction, database):
    """Index one active upgrade pack and bind the attempt to its contents."""
    attempt = active_upgrade(issueid, database)
    if not attempt:
        return None
    try:
        manifest = _pack_manifest(extraction, database)
    except (OSError, ValueError):
        return None
    if not manifest or not manifest['archive_count']:
        return None
    cache_key = _pack_cache_key(
        attempt['candidate_url'], attempt['candidate_resolved_url'],
        Path(extraction).name, manifest['content_key'],
    )
    _bind_pack_source(
        database, manifest['content_key'], attempt['candidate_url'],
        attempt['candidate_resolved_url'], attempt['candidate_identity_key'],
    )
    database.action(
        'UPDATE quality_upgrade_attempts SET candidate_release_key=? '
        'WHERE id=?',
        [cache_key, attempt['id']],
    )
    return {
        'attempt': attempt,
        'cache_key': cache_key,
        'manifest': manifest,
        'path': str(Path(extraction).resolve()),
    }


def recovered_pack_member(extraction, issueid, database=None):
    """Resolve exactly one member before startup recovery scans a large pack.

    ``None`` means the path is not an applicable active quality pack. A result
    with ``matched=False`` is a proven content mismatch and must not fall back
    to traversing the entire extraction.
    """
    database = ensure_schema(database)
    context = _active_pack_context(issueid, extraction, database)
    if context is None:
        return None
    row = _quality_issue_row(database, issueid)
    if row is None:
        return None
    cached_pack = {
        'path': context['path'],
        'members': context['manifest']['members'],
    }
    member = _cached_pack_member(cached_pack, row)
    if member is None:
        return {
            'matched': False,
            'archive_count': context['manifest']['archive_count'],
            'cache_key': context['cache_key'],
        }
    member_path = Path(context['path'], member['relative_path']).resolve()
    pack_path = Path(context['path']).resolve()
    if pack_path not in member_path.parents or not member_path.is_file():
        return {
            'matched': False,
            'archive_count': context['manifest']['archive_count'],
            'cache_key': context['cache_key'],
        }
    member_key = _cached_pack_release_key(
        context['attempt']['candidate_url'], member, context['cache_key']
    )
    database.action(
        'UPDATE quality_upgrade_attempts SET candidate_release_key=? '
        'WHERE id=?',
        [member_key, context['attempt']['id']],
    )
    return {
        'matched': True,
        'archive_count': context['manifest']['archive_count'],
        'cache_key': member_key,
        'contained_item': member['relative_path'],
        'nzb_name': member_path.name,
        'nzb_folder': str(member_path.parent),
    }


def _cached_pack_extractions(database, candidate_url, issue_number=None):
    """Return safe completed extractions previously fetched for this page."""
    if not candidate_url or not getattr(mylar.CONFIG, 'DDL_LOCATION', None):
        return []
    candidate_identity = canonical_url(candidate_url)
    try:
        attempts = database.select(
            'SELECT candidate_resolved_url,candidate_identity_key '
            'FROM quality_upgrade_attempts '
            'WHERE RTRIM(candidate_url,\'/\')=? '
            'AND candidate_resolved_url IS NOT NULL '
            'ORDER BY id DESC',
            [candidate_identity],
        )
    except Exception:
        return []
    cache_root = os.path.realpath(mylar.CONFIG.DDL_LOCATION)
    seen_resolved = set()
    seen_paths = set()
    caches = []
    try:
        bound_rows = database.select(
            'SELECT s.content_key,s.resolved_url,s.release_key,c.path,'
            'c.manifest_json,c.last_used_at FROM quality_pack_sources s '
            'JOIN quality_pack_cache c ON c.cache_key=s.content_key '
            "WHERE s.candidate_url=? AND c.state='indexed' "
            'ORDER BY c.last_used_at DESC',
            [candidate_identity],
        )
    except Exception:
        bound_rows = []
    for bound in bound_rows:
        extraction = os.path.realpath(bound['path'])
        if (
            os.path.dirname(extraction) != cache_root
            or not os.path.isdir(extraction)
            or extraction in seen_paths
        ):
            continue
        try:
            manifest = _pack_manifest(extraction, database)
        except (OSError, ValueError):
            continue
        if not manifest or not manifest['archive_count']:
            continue
        requested = normalize_issue(issue_number) if issue_number is not None else ''
        member_numbers = {
            normalize_issue(member.get('issue_number'))
            for member in manifest['members']
            if member.get('is_archive') and member.get('issue_number')
        }
        if requested and member_numbers and requested not in member_numbers:
            continue
        resolved = str(bound['resolved_url'] or '').rstrip('/')
        metadata = None
        if resolved:
            try:
                metadata = database.selectone(
                    'SELECT * FROM ddl_info WHERE RTRIM(mainlink,\'/\')=? '
                    "AND pack=1 AND status='Completed' "
                    'ORDER BY updated_date DESC LIMIT 1',
                    [resolved],
                ).fetchone()
            except Exception:
                metadata = None
        extraction_name = os.path.basename(extraction)
        seen_paths.add(extraction)
        caches.append({
            'path': extraction,
            'name': extraction_name,
            'ddl_id': _row_value(metadata, 'ID'),
            'resolved_url': resolved,
            'issues': _row_value(metadata, 'issues'),
            'link': _row_value(metadata, 'link'),
            'issueid': _row_value(metadata, 'issueid'),
            'comicid': _row_value(metadata, 'comicid'),
            'series': _row_value(metadata, 'series'),
            'year': _row_value(metadata, 'year'),
            'archive_count': manifest['archive_count'],
            'archive_bytes': manifest['total_bytes'],
            'content_key': manifest['content_key'],
            'release_identity_key': bound['release_key'],
            'members': manifest['members'],
            'updated_date': str(_row_value(metadata, 'updated_date', '')),
            'explicit_extra': bool(re.search(
                r'\b(?:extras?|covers?|sketchbook|scripts?)\b',
                extraction_name, re.I,
            )),
            'cache_key': _pack_cache_key(
                candidate_identity, resolved, extraction_name,
                manifest['content_key'],
            ),
        })
    for attempt in attempts:
        resolved = str(attempt['candidate_resolved_url'] or '').rstrip('/')
        if not resolved or resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)
        try:
            rows = database.select(
                'SELECT * FROM ddl_info WHERE '
                "RTRIM(mainlink,'/')=? AND pack=1 AND status='Completed' "
                'ORDER BY updated_date DESC',
                [resolved],
            )
        except Exception:
            continue
        for row in rows:
            if issue_number is not None:
                requested = str(issue_number).strip()
                if not re.fullmatch(r'0*\d+', requested):
                    continue
                from mylar import getcomics
                ranges = getcomics._issue_ranges_from_release(row['issues'])
                if not any(int(requested) in issue_range for issue_range in ranges):
                    continue
            filenames = []
            for key in ('tmp_filename', 'filename'):
                filename = os.path.basename(str(_row_value(row, key, '') or ''))
                if filename and filename not in filenames:
                    filenames.append(filename)
            for filename in filenames:
                extraction = os.path.realpath(os.path.join(
                    cache_root, os.path.splitext(filename)[0]
                ))
                try:
                    direct_child = os.path.dirname(extraction) == cache_root
                except ValueError:
                    direct_child = False
                if (
                    not direct_child
                    or '[__' not in os.path.basename(extraction)
                    or not os.path.isdir(extraction)
                    or extraction in seen_paths
                ):
                    continue
                manifest = _pack_manifest(extraction, database)
                if not manifest or not manifest['archive_count']:
                    continue
                seen_paths.add(extraction)
                extraction_name = os.path.basename(extraction)
                caches.append({
                    'path': extraction,
                    'name': extraction_name,
                    'ddl_id': row['ID'],
                    'resolved_url': resolved,
                    'issues': _row_value(row, 'issues'),
                    'link': _row_value(row, 'link'),
                    'issueid': _row_value(row, 'issueid'),
                    'comicid': _row_value(row, 'comicid'),
                    'series': _row_value(row, 'series'),
                    'year': _row_value(row, 'year'),
                    'archive_count': manifest['archive_count'],
                    'archive_bytes': manifest['total_bytes'],
                    'content_key': manifest['content_key'],
                    'release_identity_key': attempt['candidate_identity_key'],
                    'members': manifest['members'],
                    'updated_date': str(_row_value(row, 'updated_date', '')),
                    'explicit_extra': bool(re.search(
                        r'\b(?:extras?|covers?|sketchbook|scripts?)\b',
                        extraction_name,
                        re.I,
                    )),
                    'cache_key': _pack_cache_key(
                        candidate_url, resolved, extraction_name,
                        manifest['content_key'],
                    ),
                })
                _bind_pack_source(
                    database, manifest['content_key'], candidate_url, resolved,
                    attempt['candidate_identity_key'],
                )
    # A release page can expose both its actual issue run and a newer extras
    # archive. Prefer real issue packs first, then the most complete manifest.
    caches.sort(
        key=lambda item: (
            not item['explicit_extra'],
            item['archive_count'],
            item['updated_date'],
        ),
        reverse=True,
    )
    return caches


def _cached_pack_extraction(database, candidate_url, issue_number=None):
    caches = _cached_pack_extractions(database, candidate_url, issue_number)
    return caches[0] if caches else None


def _persist_pack_cache_identity(database, candidate_url, cached_pack):
    """Anchor a cache to an immutable row before its downloader row is reused."""
    cache_id = 'quality-pack-cache-%s' % cached_pack['cache_key'][:24]
    _bind_pack_source(
        database, cached_pack.get('content_key'), candidate_url,
        cached_pack.get('resolved_url'),
        cached_pack.get('release_identity_key'),
    )
    try:
        columns = {
            row['name'] if hasattr(row, 'keys') else row[1]
            for row in database.select('PRAGMA table_info(ddl_info)')
        }
        values = {
            'series': cached_pack.get('series'),
            'year': cached_pack.get('year'),
            'filename': cached_pack['name'],
            'tmp_filename': cached_pack['name'],
            'issueid': cached_pack.get('issueid'),
            'comicid': cached_pack.get('comicid'),
            'link': cached_pack.get('link'),
            'status': 'Completed',
            'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
            'mainlink': cached_pack['resolved_url'],
            'issues': cached_pack.get('issues'),
            'site': 'DDL(GetComics)',
            'pack': 1,
            'link_type': 'GC-QualityPackCache',
        }
        database.upsert(
            'ddl_info',
            {key: value for key, value in values.items() if key in columns},
            {'id': cache_id},
        )
    except Exception as error:
        logger.warn(
            '[QUALITY-UPGRADE] Could not persist pack cache identity %s: %s',
            cache_id, error,
        )
        return None
    return cache_id


def _pack_extras_destination(extraction):
    destination = getattr(mylar.CONFIG, 'DESTINATION_DIR', None)
    if not destination:
        return None
    name = re.sub(r'\[__[^/]+__\]$', '', Path(extraction).name).strip()
    name = re.sub(r'[\\/:*?"<>|]+', '-', name).strip(' .')[:160]
    if not name:
        name = 'Recovered pack'
    return Path(destination).resolve() / 'Pack Extras' / name


def _salvage_pack_leftovers(extraction, manifest, database=None):
    """Preserve content not already represented in the scanned library."""
    source_root = Path(extraction).resolve()
    target_root = _pack_extras_destination(source_root)
    if target_root is None or source_root == target_root or source_root in target_root.parents:
        return None
    known_fingerprints = set()
    if database is not None:
        try:
            known_fingerprints = {
                str(row['content_fingerprint'])
                for row in database.select(
                    'SELECT DISTINCT content_fingerprint FROM library_quality '
                    'WHERE present=1 AND content_fingerprint IS NOT NULL'
                )
                if row['content_fingerprint']
            }
        except Exception:
            known_fingerprints = set()
    copied = 0
    reused = 0
    represented = 0
    for member in manifest['members']:
        source = (source_root / member['relative_path']).resolve()
        if source_root not in source.parents or not source.is_file():
            return None
        if (
            member.get('content_fingerprint')
            and member['content_fingerprint'] in known_fingerprints
        ):
            represented += 1
            continue
        target = target_root / member['relative_path']
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink() or target_root not in target.resolve().parents:
            return None
        if target.is_file():
            existing = _pack_member_record(target_root, target)
            if existing['payload_key'] == member['payload_key']:
                reused += 1
                continue
            target = target.with_name(
                '%s [%s]%s' % (
                    target.stem, member['payload_key'][:10], target.suffix,
                )
            )
            if target.is_file():
                existing = _pack_member_record(target_root, target)
                if existing['payload_key'] == member['payload_key']:
                    reused += 1
                    continue
                return None
        temporary = target.with_name(
            '.%s.mylar-copying%s' % (target.stem, target.suffix)
        )
        if temporary.exists():
            temporary.unlink()
        try:
            shutil.copy2(source, temporary)
            copied_record = _pack_member_record(target_root, temporary)
            if (
                copied_record['bytes'] != member['bytes']
                or copied_record['payload_key'] != member['payload_key']
            ):
                raise OSError('copied pack member did not verify')
            os.replace(temporary, target)
        except Exception as error:
            try:
                temporary.unlink()
            except OSError:
                pass
            logger.warn(
                '[QUALITY-UPGRADE] Could not preserve pack member %s: %s',
                source, error,
            )
            return None
        copied += 1
    logger.info(
        '[QUALITY-UPGRADE] Preserved %s new and %s existing pack file(s) in '
        '%s; skipped %s content-identical library member(s).',
        copied, reused, target_root, represented,
    )
    return {
        'copied': copied, 'existing': reused, 'represented': represented,
        'path': str(target_root),
    }


def _completed_pack_references(database, cache_root):
    references = set()
    try:
        rows = database.select(
            "SELECT filename,tmp_filename FROM ddl_info WHERE pack=1 "
            "AND status='Completed'"
        )
    except Exception:
        return references
    for row in rows:
        for key in ('filename', 'tmp_filename'):
            filename = os.path.basename(str(_row_value(row, key, '') or ''))
            if filename:
                references.add(str(Path(
                    cache_root, os.path.splitext(filename)[0]
                ).resolve()))
    return references


def _discover_pack_manifests(database, cache_root):
    manifests = []
    for path in sorted(Path(cache_root).iterdir(), key=lambda item: item.name.casefold()):
        if (
            not path.is_dir()
            or path.is_symlink()
            or not PACK_CACHE_PATTERN.fullmatch(path.name)
        ):
            continue
        try:
            manifest = _pack_manifest(path, database)
        except (OSError, ValueError) as error:
            logger.warn(
                '[QUALITY-UPGRADE] Could not index pack cache %s: %s',
                path, error,
            )
            continue
        if manifest:
            manifests.append(manifest)
    return manifests


def queue_cached_wanted_member(
    issueid, comicid, database=None, pp_queue=None
):
    """Claim one exact cached pack member before another provider download.

    The cache is only an acquisition source here. The ordinary post-processor
    still performs archive, metadata, series, and issue validation before the
    member can enter the canonical library.
    """
    database = ensure_schema(database)
    issue = database.selectone(
        'SELECT i.IssueID,i.ComicID,i.Issue_Number,i.IssueDate,i.Status,'
        'c.ComicName,c.ComicYear FROM issues i JOIN comics c '
        'ON c.ComicID=i.ComicID WHERE i.IssueID=? AND i.ComicID=? '
        "AND i.Status='Wanted' LIMIT 1",
        [str(issueid), str(comicid)],
    ).fetchone()
    cache_location = getattr(mylar.CONFIG, 'DDL_LOCATION', None)
    if issue is None or not cache_location or not os.path.isdir(cache_location):
        return None

    issue_year = str(issue['IssueDate'] or '')[:4]
    if not re.fullmatch(r'(?:19|20)\d{2}', issue_year):
        issue_year = issue['ComicYear']
    target = {
        'IssueID': str(issue['IssueID']),
        'ComicID': str(issue['ComicID']),
        'issue_number': issue['Issue_Number'],
        'ComicName': issue['ComicName'],
        'ComicYear': issue['ComicYear'],
        'year': issue_year,
    }
    cache_root = Path(cache_location).resolve()
    choices = []
    for manifest in _discover_pack_manifests(database, cache_root):
        member = _cached_pack_member(manifest, target)
        if member is None:
            continue
        root = Path(manifest['path']).resolve()
        member_path = (root / member['relative_path']).resolve()
        if root not in member_path.parents or not member_path.is_file():
            continue
        download_id = 'pack-cache-%s-%s' % (
            manifest['content_key'][:24], str(issueid),
        )
        try:
            prior = database.selectone(
                'SELECT status FROM ddl_info WHERE ID=?', [download_id]
            ).fetchone()
        except Exception:
            prior = None
        if prior and prior['status'] == 'Failed':
            continue
        choices.append((
            int(bool(member.get('issueid'))),
            int(member.get('bytes') or 0),
            manifest,
            member,
            member_path,
            download_id,
        ))
    if not choices:
        return None

    _identity, _size, manifest, member, member_path, download_id = max(
        choices, key=lambda item: item[:2]
    )
    from mylar import helpers
    condition = helpers.check_file_condition(member_path)
    if not condition['status']:
        logger.warn(
            '[PACK-CACHE-INGEST] Ignoring invalid cached member %s: %s',
            member_path, condition['quality'],
        )
        return None

    columns = {
        row['name'] if hasattr(row, 'keys') else row[1]
        for row in database.select('PRAGMA table_info(ddl_info)')
    }
    if 'ID' not in columns and 'id' not in columns:
        return None
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')
    values = {
        'series': '%s #%s' % (issue['ComicName'], issue['Issue_Number']),
        'year': issue_year,
        'filename': Path(manifest['path']).name,
        'tmp_filename': Path(manifest['path']).name,
        'size': '%s B' % int(member.get('bytes') or 0),
        'issueid': str(issueid),
        'comicid': str(comicid),
        'link': None,
        'status': 'Completed',
        'remote_filesize': str(int(member.get('bytes') or 0)),
        'updated_date': now,
        'mainlink': 'cached-pack:%s' % manifest['content_key'],
        'issues': str(issue['Issue_Number']),
        'site': 'DDL(GetComics)',
        'submit_date': now,
        'pack': 0,
        'link_type': 'GC-CachedPack',
        'contained_item': member['relative_path'],
    }
    database.upsert(
        'ddl_info',
        {key: value for key, value in values.items() if key in columns},
        {'id': download_id},
    )
    transitioned = database.action(
        "UPDATE issues SET Status='Snatched' WHERE IssueID=? AND ComicID=? "
        "AND Status='Wanted'",
        [str(issueid), str(comicid)],
    )
    if int(getattr(transitioned, 'rowcount', 0)) != 1:
        database.action(
            "UPDATE ddl_info SET status='Failed' WHERE ID=?", [download_id]
        )
        return None
    try:
        snatched_columns = {
            row['name'] if hasattr(row, 'keys') else row[1]
            for row in database.select('PRAGMA table_info(snatched)')
        }
        history = {
            'ComicName': issue['ComicName'],
            'ComicID': str(comicid),
            'Issue_Number': issue['Issue_Number'],
            'DateAdded': helpers.now(),
            'Status': 'Snatched',
            'Provider': 'DDL(Pack Cache)',
        }
        controls = {
            key: history[key]
            for key in ('IssueID', 'Status', 'Provider')
            if key in history and key in snatched_columns
        }
        if 'IssueID' in snatched_columns:
            controls['IssueID'] = str(issueid)
        if controls:
            database.upsert(
                'snatched',
                {
                    key: value for key, value in history.items()
                    if key in snatched_columns and key not in controls
                },
                controls,
            )
    except Exception as error:
        logger.warn(
            '[PACK-CACHE-INGEST] Could not record Snatched history for '
            'IssueID %s: %s', issueid, error,
        )

    (pp_queue or mylar.PP_QUEUE).put({
        'nzb_name': member_path.name,
        'nzb_folder': str(member_path.parent),
        'failed': False,
        'issueid': str(issueid),
        'comicid': str(comicid),
        'apicall': True,
        'ddl': True,
        'download_info': {
            'provider': 'DDL',
            'id': download_id,
            'series': issue['ComicName'],
            'contained_item': member['relative_path'],
        },
    })
    logger.info(
        '[PACK-CACHE-INGEST] Reusing verified cached member for %s #%s: %s',
        issue['ComicName'], issue['Issue_Number'], member_path,
    )
    return {
        'download_id': download_id,
        'path': str(member_path),
        'contained_item': member['relative_path'],
    }


def prune_cached_pack_extractions(database=None, keep_urls=None):
    """Deduplicate packs, salvage leftovers, then remove only proven caches."""
    database = ensure_schema(database)
    active = database.selectone(
        "SELECT COUNT(*) count FROM quality_upgrade_attempts WHERE state IN "
        "('prepared','searching','snatched','validating')"
    ).fetchone()
    if active and int(active['count'] or 0):
        return 0
    try:
        active_ddl = database.selectone(
            "SELECT COUNT(*) count FROM ddl_info WHERE status IN "
            "('Queued','Downloading','Processing')"
        ).fetchone()
    except Exception:
        active_ddl = None
    if active_ddl and int(active_ddl['count'] or 0):
        return 0
    cache_location = getattr(mylar.CONFIG, 'DDL_LOCATION', None)
    if not cache_location or not os.path.isdir(cache_location):
        return 0
    cache_root = Path(cache_location).resolve()
    keep = {canonical_url(url) for url in (keep_urls or []) if url}
    protected_content = set()
    if keep:
        marks = ','.join('?' for _ in keep)
        protected_content = {
            row['content_key'] for row in database.select(
                'SELECT DISTINCT content_key FROM quality_pack_sources '
                'WHERE candidate_url IN (%s)' % marks,
                sorted(keep),
            )
        }
    removed = set()
    manifests = _discover_pack_manifests(database, cache_root)
    references = _completed_pack_references(database, cache_root)
    by_content = {}
    for manifest in manifests:
        by_content.setdefault(manifest['content_key'], []).append(manifest)
    for duplicates in by_content.values():
        if len(duplicates) < 2:
            continue
        duplicates.sort(key=lambda item: (
            item['path'] in references,
            os.path.getmtime(item['path']),
        ), reverse=True)
        keeper = duplicates[0]
        for duplicate in duplicates[1:]:
            path = Path(duplicate['path']).resolve()
            if (
                path.parent != cache_root
                or not PACK_CACHE_NUMERIC_PATTERN.fullmatch(path.name)
            ):
                continue
            shutil.rmtree(path)
            removed.add(str(path))
            database.action(
                "UPDATE quality_pack_cache SET state='deduplicated',"
                'canonical_path=? WHERE path=?',
                [keeper['path'], str(path)],
            )
            logger.info(
                '[QUALITY-UPGRADE] Removed byte-equivalent duplicate pack '
                'extraction: %s (retained %s)', path, keeper['path'],
            )

    # Explicit extras are not issue upgrade sources. Preserve their unique
    # contents in the library once, then retire the cache copy.
    now = datetime.datetime.now().timestamp()
    for manifest in manifests:
        path = Path(manifest['path']).resolve()
        if str(path) in removed or not path.exists():
            continue
        if not re.search(
            r'\b(?:extras?|covers?|sketchbook|scripts?|screenplay)\b',
            path.name, re.I,
        ):
            continue
        if (
            path.parent != cache_root
            or not PACK_CACHE_NUMERIC_PATTERN.fullmatch(path.name)
            or now - path.stat().st_mtime < 6 * 60 * 60
        ):
            continue
        salvaged = _salvage_pack_leftovers(path, manifest, database)
        if salvaged is None:
            continue
        shutil.rmtree(path)
        removed.add(str(path))
        database.action(
            "UPDATE quality_pack_cache SET state='salvaged',canonical_path=? "
            'WHERE path=?', [salvaged['path'], str(path)],
        )
        logger.info(
            '[QUALITY-UPGRADE] Removed fully preserved extras cache: %s', path,
        )

    for row in database.select(
        'SELECT DISTINCT candidate_url FROM quality_upgrade_attempts '
        'WHERE candidate_url IS NOT NULL AND candidate_resolved_url IS NOT NULL'
    ):
        candidate_url = canonical_url(row['candidate_url'])
        if candidate_url in keep:
            continue
        cached = _cached_pack_extraction(database, candidate_url)
        if cached and cached['path'] not in removed:
            if cached.get('content_key') in protected_content:
                continue
            path = Path(cached['path']).resolve()
            if (
                path.parent != cache_root
                or not PACK_CACHE_NUMERIC_PATTERN.fullmatch(path.name)
            ):
                continue
            manifest = _pack_manifest(path, database)
            salvaged = (
                _salvage_pack_leftovers(path, manifest, database)
                if manifest else None
            )
            if salvaged is None:
                continue
            shutil.rmtree(path)
            removed.add(str(path))
            database.action(
                "UPDATE quality_pack_cache SET state='salvaged',"
                'canonical_path=? WHERE path=?',
                [salvaged['path'], str(path)],
            )
            logger.info(
                '[QUALITY-UPGRADE] Removed drained pack extraction after '
                'preserving remaining content: %s', path,
            )

    # Older builds renamed a retained extraction's ``[__issueid__]`` suffix
    # as different members reused it. That can sever the filename link back to
    # ddl_info and leave a fully drained manifest behind forever. Only retire
    # these orphans after the drain has no candidate URL left to protect, the
    # directory has been idle for six hours, and no completed downloader row
    # still names the exact path. The same verified salvage used above remains
    # mandatory before removing any content.
    if not keep:
        for manifest in manifests:
            path = Path(manifest['path']).resolve()
            if str(path) in removed or not path.exists():
                continue
            if (
                path.parent != cache_root
                or not PACK_CACHE_NUMERIC_PATTERN.fullmatch(path.name)
                or str(path) in references
                or now - path.stat().st_mtime < 6 * 60 * 60
            ):
                continue
            cached = database.selectone(
                'SELECT state FROM quality_pack_cache WHERE path=?',
                [str(path)],
            ).fetchone()
            if cached and cached['state'] != 'indexed':
                continue
            salvaged = _salvage_pack_leftovers(path, manifest, database)
            if salvaged is None:
                continue
            shutil.rmtree(path)
            removed.add(str(path))
            database.action(
                "UPDATE quality_pack_cache SET state='salvaged',"
                'canonical_path=? WHERE path=?',
                [salvaged['path'], str(path)],
            )
            logger.info(
                '[QUALITY-UPGRADE] Removed aged orphan pack extraction after '
                'preserving remaining content: %s', path,
            )

        # Empty recovery directories have no manifest to salvage. Apply the
        # identical age, reference, and direct-child gates before retiring
        # them so interrupted fresh extractions are never mistaken for debris.
        for path in cache_root.iterdir():
            path = path.resolve()
            if (
                not path.is_dir()
                or path.is_symlink()
                or path.parent != cache_root
                or not PACK_CACHE_NUMERIC_PATTERN.fullmatch(path.name)
                or str(path) in references
                or now - path.stat().st_mtime < 6 * 60 * 60
            ):
                continue
            try:
                next(path.iterdir())
            except StopIteration:
                path.rmdir()
                removed.add(str(path))
                logger.info(
                    '[QUALITY-UPGRADE] Removed aged empty pack recovery '
                    'directory: %s', path,
                )
    return len(removed)


def discover_candidates(database=None):
    database = ensure_schema(database)
    discovery_generation = quality_discovery.current_generation(database)
    config = settings(database)
    actions = ['upgrade_first', 'upgrade_likely']
    if config['include_compare']:
        actions.append('compare_release')
    database.action(
        "UPDATE library_quality SET available_count=0,candidate_title=NULL,"
        "candidate_url=NULL,candidate_provider=NULL,candidate_variant=NULL,"
        "candidate_bytes=NULL,candidate_options_json=NULL,"
        "automation_status=CASE WHEN local_comparison='exact_duplicate' "
        "THEN 'story_arc_duplicate' ELSE 'story_arc_copy' END WHERE present=1 "
        "AND path LIKE '%/StoryArcs/%'"
    )
    inactive_marks = ','.join('?' for _ in actions)
    database.action(
        "UPDATE library_quality SET available_count=0,candidate_title=NULL,"
        "candidate_url=NULL,candidate_provider=NULL,candidate_variant=NULL,"
        "candidate_bytes=NULL,candidate_options_json=NULL,"
        "automation_status=CASE "
        "WHEN ownership_status IN ('alternate_copy','story_arc_copy') "
        "THEN COALESCE(local_comparison,ownership_status) "
        "ELSE upgrade_action END WHERE present=1 "
        "AND path NOT LIKE '%%/StoryArcs/%%' AND upgrade_action NOT IN (%s)"
        % inactive_marks,
        actions,
    )
    database.action(
        "UPDATE library_quality SET available_count=0,candidate_title=NULL,"
        "candidate_url=NULL,candidate_provider=NULL,candidate_variant=NULL,"
        "candidate_bytes=NULL,candidate_options_json=NULL,"
        "automation_status=COALESCE(local_comparison,'alternate_copy') "
        "WHERE present=1 AND ownership_status='alternate_copy'"
    )
    marks = ','.join('?' for _ in actions)
    candidate_issueids = (
        "SELECT IssueID FROM library_quality WHERE present=1 "
        "AND IssueID IS NOT NULL AND scan_status='ok' "
        "AND COALESCE(ownership_status,'tracked_primary')='tracked_primary' "
        "AND path NOT LIKE '%%/StoryArcs/%%' AND upgrade_action IN (%s)"
        % marks
    )
    rows = database.select(
        "SELECT * FROM library_quality WHERE present=1 AND IssueID IS NOT NULL "
        "AND scan_status='ok' AND path NOT LIKE '%%/StoryArcs/%%' "
        "AND COALESCE(ownership_status,'tracked_primary')='tracked_primary' "
        "AND IssueID IN (%s) ORDER BY IssueID, "
        "CASE WHEN year IS NULL OR TRIM(year)='' THEN 1 ELSE 0 END, "
        "median_short_edge DESC,scanned_at DESC" % candidate_issueids,
        actions,
    )
    available = 0
    checked = _now()
    trusted_page_owners = _trusted_release_page_owners(database)
    seen_issueids = set()
    checked_count = 0
    for row in rows:
        issueid = str(row['IssueID'])
        if issueid in seen_issueids:
            continue
        seen_issueids.add(issueid)
        checked_count += 1
        database.action(
            "UPDATE library_quality SET last_checked_at=?,available_count=0,"
            "candidate_title=NULL,candidate_url=NULL,candidate_provider=NULL,"
            "candidate_variant=NULL,candidate_bytes=NULL,"
            "candidate_options_json=NULL,automation_status=CASE "
            "WHEN local_comparison='exact_duplicate' THEN "
            "'story_arc_duplicate' ELSE 'story_arc_copy' END "
            "WHERE IssueID=? AND present=1 AND path LIKE '%/StoryArcs/%'",
            [checked, issueid],
        )
        if row['upgrade_action'] not in actions:
            database.action(
                "UPDATE library_quality SET last_checked_at=?,available_count=0,"
                "candidate_title=NULL,candidate_url=NULL,candidate_provider=NULL,"
                "candidate_variant=NULL,candidate_bytes=NULL,"
                "candidate_options_json=NULL,automation_status="
                "COALESCE(local_comparison,'alternate_copy') "
                "WHERE IssueID=? AND present=1 "
                "AND ownership_status='alternate_copy'",
                [checked, issueid],
            )
            continue
        series = _normalize(row['series'])
        tokens = [
            token for token in series.split()
            if len(token) > 2 and token not in ('the', 'and', 'for')
        ][:3]
        candidates = []
        if tokens:
            query = 'SELECT provider,source_url,title,published_date FROM provider_catalog WHERE ' + ' AND '.join('normalized_title LIKE ?' for _ in tokens) + ' ORDER BY published_date DESC LIMIT 1250'
            candidates = database.select(query, ['%%%s%%' % token for token in tokens])
        owned_candidates = []
        for item in candidates:
            source_url = str(item['source_url'] or '').rstrip('/')
            owner = trusted_page_owners.get(source_url)
            if (
                owner
                and owner != str(row['ComicID'])
                and not _release_page_spans_multiple_volumes(
                    item['title'], source_url
                )
            ):
                continue
            owned_candidates.append(item)
        candidates = owned_candidates
        match_years = _issue_match_years(database, issueid, row['year'])
        exact_matches = [
            item for item in candidates
            if _release_matches(row, item['title'], match_years)
        ]
        version = _comic_version(database, row['ComicID'])
        series_year = _comic_year(database, row['ComicID'])
        pack_matches = [
            item for item in candidates
            if _pack_release_matches(
                row, item['title'], item['source_url'], version, match_years,
                series_year,
            )
        ]
        suppressed = _recent_candidate_attempts(
            database, row['IssueID'], config['candidate_retry_hours']
        )
        eligible_exact = [
            item for item in exact_matches
            if str(item['source_url']).rstrip('/') not in suppressed
        ]
        eligible_packs = [
            item for item in pack_matches
            if str(item['source_url']).rstrip('/') not in suppressed
        ]
        # Prefer exact issue pages while any remain usable, but do not let an
        # exhausted exact page permanently mask a bounded run pack containing
        # the same issue. Both sets remain in the availability count so the UI
        # reflects the full search scope.
        matches = exact_matches + [
            item for item in pack_matches if item not in exact_matches
        ]
        eligible = eligible_exact or eligible_packs
        best = (eligible or matches or [None])[0]
        prior = None
        if best:
            prior = database.selectone(
                "SELECT candidate_variant,candidate_bytes,candidate_options_json "
                "FROM quality_upgrade_attempts WHERE IssueID=? AND candidate_url=? "
                "ORDER BY id DESC LIMIT 1",
                [str(row['IssueID']), best['source_url']],
            ).fetchone()
        status = 'available' if eligible else ('cooldown' if matches else 'not_available')
        database.action(
            "UPDATE library_quality SET last_checked_at=?,available_count=?,"
            "candidate_title=?,candidate_url=?,candidate_provider=?,"
            "candidate_variant=?,candidate_bytes=?,candidate_options_json=?,"
            "automation_status=? WHERE IssueID=? AND present=1 "
            "AND COALESCE(ownership_status,'tracked_primary')="
            "'tracked_primary' AND path NOT LIKE '%/StoryArcs/%'",
            [checked, len(matches), best['title'] if best else None, best['source_url'] if best else None,
             best['provider'] if best else None,
             prior['candidate_variant'] if prior else None,
             prior['candidate_bytes'] if prior else None,
             prior['candidate_options_json'] if prior else None,
             status, issueid],
        )
        available += int(bool(eligible))
    result = {
        'checked': checked_count,
        'available': available,
        'include_compare': bool(config['include_compare']),
    }
    quality_discovery.mark_completed(
        database,
        discovery_generation,
        next_discovery_at=(
            datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(hours=config['candidate_retry_hours'])
        ),
    )
    return result


def refresh_candidate_paths(
    database=None, issueid=None, limit=100, force=False, context=None
):
    """Inspect advertised GetComics routes without queueing a download."""
    from mylar import getcomics

    database = ensure_schema(database)
    where = [
        "q.present=1",
        "COALESCE(q.ownership_status,'tracked_primary')='tracked_primary'",
        "q.candidate_url IS NOT NULL",
        "q.candidate_provider IN ('DDL(GetComics)','GetComics')",
        "q.upgrade_action IN ('upgrade_first','upgrade_likely','compare_release')",
    ]
    args = []
    if issueid is not None:
        where.append('q.IssueID=?')
        args.append(str(issueid))
    rows = database.select(
        'SELECT q.IssueID,q.candidate_url,q.upgrade_action '
        'FROM library_quality q WHERE %s GROUP BY q.IssueID,q.candidate_url '
        "ORDER BY CASE q.upgrade_action WHEN 'upgrade_first' THEN 0 "
        "WHEN 'upgrade_likely' THEN 1 ELSE 2 END"
        % ' AND '.join(where),
        args,
    )
    checked = recorded = live_unhandled = 0
    config = settings(database)
    retry_hours = config['candidate_retry_hours']
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        hours=retry_hours
    )
    for row in rows:
        if not force:
            latest = database.selectone(
                'SELECT MAX(checked_at) checked_at FROM quality_candidate_paths '
                'WHERE IssueID=? AND candidate_url=?',
                [str(row['IssueID']), str(row['candidate_url']).rstrip('/')],
            ).fetchone()
            last_checked = _parse_timestamp(
                latest['checked_at'] if latest else None
            )
            gained_native_terabox = False
            if getcomics.terabox_native_available():
                gained_native_terabox = bool(database.selectone(
                    'SELECT 1 FROM quality_candidate_paths WHERE IssueID=? '
                    'AND candidate_url=? AND link_type=? '
                    'AND native_supported=0 AND availability_state IN (?,?) '
                    'LIMIT 1',
                    [
                        str(row['IssueID']),
                        str(row['candidate_url']).rstrip('/'),
                        'GC-Terabox', 'live', 'advertised',
                    ],
                ).fetchone())
            if (
                last_checked and last_checked >= cutoff
                and not gained_native_terabox
            ):
                continue
        if checked >= max(1, int(limit)):
            break
        result = getcomics.inspect_release_paths(row['candidate_url'])
        checked += 1
        if result.get('paths'):
            current_keys = {
                _candidate_path_key(path.get('wrapper_url'))
                for path in result['paths']
                if path.get('wrapper_url')
            }
            for prior_path in candidate_paths(
                row['IssueID'], row['candidate_url'], database
            ):
                if prior_path['wrapper_key'] not in current_keys:
                    database.action(
                        "UPDATE quality_candidate_paths SET "
                        "availability_state='dead',reason=?,checked_at=? "
                        'WHERE id=?',
                        [
                            'route is no longer advertised by GetComics',
                            _now(), prior_path['id'],
                        ],
                    )
            recorded += record_candidate_paths(
                row['IssueID'], row['candidate_url'], result['paths'], database
            )
        elif result.get('status') in ('dead', 'not_available'):
            database.action(
                "UPDATE quality_candidate_paths SET availability_state='dead',"
                'reason=?,checked_at=? WHERE IssueID=? AND candidate_url=?',
                [
                    result.get('reason'), _now(), str(row['IssueID']),
                    str(row['candidate_url']).rstrip('/'),
                ],
            )
        summary = candidate_path_summary(
            row['IssueID'], row['candidate_url'], database
        )
        observed_status = summary['status']
        if not result.get('paths') and result.get('status') == 'temporary':
            observed_status = 'temporary'
        elif not result.get('paths') and result.get('status') in (
            'dead', 'not_available'
        ):
            observed_status = 'not_available'
        if observed_status in (
            'available', 'live_unhandled', 'temporary', 'not_available'
        ):
            database.action(
                'UPDATE library_quality SET automation_status=? '
                "WHERE IssueID=? AND present=1 AND path NOT LIKE '%/StoryArcs/%' "
                "AND COALESCE(ownership_status,'tracked_primary')="
                "'tracked_primary' "
                "AND COALESCE(automation_status,'') NOT IN ("
                "'cooldown','searching','snatched','validating',"
                "'local_duplicate','duplicate_copy')",
                [observed_status, str(row['IssueID'])],
            )
        live_unhandled += int(observed_status == 'live_unhandled')
        if context is not None:
            context.heartbeat()
    return {
        'checked': checked,
        'paths_recorded': recorded,
        'live_unhandled': live_unhandled,
    }


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _backup(path, issueid):
    source = Path(path)
    directory = Path(mylar.DATA_DIR) / 'backups' / 'quality-upgrades' / str(issueid)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    destination = directory / ('%s-%s' % (stamp, source.name))
    shutil.copy2(source, destination)
    if source.stat().st_size != destination.stat().st_size or _sha256(source) != _sha256(destination):
        destination.unlink(missing_ok=True)
        raise IOError('quality-upgrade backup verification failed')
    # copy2 intentionally preserves the source archive's mtime, but retention
    # is based on when this rollback copy was created. Give the verified backup
    # its own creation timestamp so an older comic is not pruned immediately.
    destination.touch()
    return str(destination)


def _discard_backup(path):
    if not path:
        return False
    backup = Path(path)
    root = (Path(mylar.DATA_DIR) / 'backups' / 'quality-upgrades').resolve()
    try:
        backup.resolve().relative_to(root)
    except (OSError, ValueError):
        logger.warn('[QUALITY-UPGRADE] Refusing to remove backup outside %s', root)
        return False
    try:
        backup.unlink(missing_ok=True)
        return True
    except OSError as error:
        logger.warn('[QUALITY-UPGRADE] Could not remove unused backup %s: %s', backup, error)
        return False


def _rearm_exhausted_getcomics(issueid, candidate_url, database):
    """Retry an exhausted release when one of its native paths is live again."""
    if candidate_path_summary(issueid, candidate_url, database)['status'] != 'available':
        return 0
    try:
        result = database.action(
            "UPDATE ddl_info SET status='Rearmed',updated_date=? "
            "WHERE issueid=? AND status='Failed' AND site='DDL(GetComics)'",
            [datetime.datetime.now().strftime('%Y-%m-%d %H:%M'), str(issueid)],
        )
    except Exception as error:
        logger.warn(
            '[QUALITY-UPGRADE] Could not rearm exhausted GetComics history '
            'for IssueID %s: %s', issueid, error,
        )
        return 0
    count = max(0, int(getattr(result, 'rowcount', 0)))
    if count:
        logger.info(
            '[QUALITY-UPGRADE] Rearmed %s exhausted GetComics record(s) for '
            'IssueID %s because a native candidate path is live.',
            count, issueid,
        )
    return count


def _quality_issue_row(database, issueid):
    return database.selectone(
        "SELECT q.*,c.ComicName,c.ComicYear,c.Type FROM library_quality q "
        "JOIN comics c ON c.ComicID=q.ComicID WHERE q.IssueID=? AND q.present=1 "
        "AND COALESCE(q.ownership_status,'tracked_primary')='tracked_primary' "
        "ORDER BY CASE WHEN q.path LIKE '%/StoryArcs/%' THEN 1 ELSE 0 END, "
        "CASE WHEN q.year IS NULL OR TRIM(q.year)='' THEN 1 ELSE 0 END, "
        "q.scanned_at DESC LIMIT 1",
        [str(issueid)],
    ).fetchone()


def _create_upgrade_attempt(row, database, allow_ai_upscaled):
    candidate = AcquisitionCandidate.from_mapping(row)
    backup = _backup(row['path'], row['IssueID'])
    cursor = database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_provider,"
        'candidate_url,candidate_title,candidate_identity_key,baseline_path,'
        'backup_path,baseline_json,allow_ai_upscaled,created_at) '
        "VALUES(?,'prepared',?,?,?,?,?,?,?,?,?)",
        [
            str(row['IssueID']), candidate.provider,
            candidate.candidate_url or None, candidate.title,
            candidate.release_key, row['path'], backup,
            json.dumps(dict(row), default=str), allow_ai_upscaled, _now(),
        ],
    )
    return cursor.lastrowid, backup


def _cached_pack_covers_issue(cached_pack, issue_number):
    requested = str(issue_number or '').strip()
    if not re.fullmatch(r'0*\d+', requested):
        return False
    from mylar import getcomics
    ranges = getcomics._issue_ranges_from_release(cached_pack.get('issues'))
    return any(int(requested) in issue_range for issue_range in ranges)


def _queue_cached_pack_attempt(
    row, attempt_id, cached_pack, member, observed, database
):
    member_path = Path(cached_pack['path'], member['relative_path']).resolve()
    pack_path = Path(cached_pack['path']).resolve()
    if pack_path not in member_path.parents or not member_path.is_file():
        raise ValueError('cached pack member is no longer available')
    release_key = _cached_pack_release_key(
        row['candidate_url'], member, cached_pack['cache_key']
    )
    if not quality_attempts.transition(
        database, attempt_id, 'snatched', expected='prepared', values={
            'candidate_resolved_url': cached_pack['resolved_url'],
            'candidate_variant': (
                observed['candidate_variant'] if observed else None
            ),
            'candidate_bytes': observed['candidate_bytes'] if observed else None,
            'candidate_release_key': release_key,
            'candidate_options_json': (
                observed['candidate_options_json'] if observed else None
            ),
        },
    ):
        raise RuntimeError('cached pack attempt is no longer prepared')
    columns = {
        item['name'] if hasattr(item, 'keys') else item[1]
        for item in database.select('PRAGMA table_info(ddl_info)')
    }
    values = {
        'series': row['ComicName'],
        'year': row['year'],
        'filename': cached_pack['name'],
        'tmp_filename': cached_pack['name'],
        'issueid': str(row['IssueID']),
        'comicid': row['ComicID'],
        'link': cached_pack.get('link'),
        'status': 'Completed',
        'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
        'mainlink': cached_pack['resolved_url'],
        'issues': cached_pack.get('issues'),
        'site': 'DDL(GetComics)',
        'pack': 1,
        'link_type': 'GC-CachedPack',
        'contained_item': member['relative_path'],
    }
    database.upsert(
        'ddl_info',
        {key: value for key, value in values.items() if key in columns},
        {'id': 'quality-cache-%s' % attempt_id},
    )
    database.action(
        "UPDATE library_quality SET automation_status='snatched',"
        'last_attempt_at=? WHERE IssueID=? AND present=1 '
        "AND COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
        [_now(), str(row['IssueID'])],
    )
    download_id = 'quality-cache-%s' % attempt_id
    mylar.PP_QUEUE.put({
        'nzb_name': member_path.name,
        'nzb_folder': str(member_path.parent),
        'failed': False,
        'issueid': str(row['IssueID']),
        'comicid': row['ComicID'],
        'apicall': True,
        'ddl': True,
        'download_info': {
            'provider': 'DDL',
            'id': download_id,
            'series': row['ComicName'],
            'contained_item': member['relative_path'],
        },
    })


def _cached_pack_sibling_rows(database, row, cached_pack):
    rows = database.select(
        "SELECT q.*,c.ComicName,c.ComicYear,c.Type FROM library_quality q "
        'JOIN comics c ON c.ComicID=q.ComicID WHERE q.present=1 AND '
        "COALESCE(q.ownership_status,'tracked_primary')='tracked_primary' AND "
        "q.path NOT LIKE '%/StoryArcs/%' AND q.upgrade_action IN "
        "('upgrade_first','upgrade_likely','compare_release') AND "
        "q.available_count>0 AND q.ComicID=? AND RTRIM(q.candidate_url,'/')=? "
        'ORDER BY CASE q.upgrade_action WHEN \'upgrade_first\' THEN 0 '
        "WHEN 'upgrade_likely' THEN 1 ELSE 2 END,q.median_short_edge ASC,"
        'q.IssueID',
        [str(row['ComicID']), str(row['candidate_url']).rstrip('/')],
    )
    seen = {str(row['IssueID'])}
    for sibling in rows:
        sibling_id = str(sibling['IssueID'])
        if sibling_id in seen:
            continue
        seen.add(sibling_id)
        if not _cached_pack_covers_issue(cached_pack, sibling['issue_number']):
            continue
        yield sibling


def queue_upgrade(issueid, database=None, batch_limit=None):
    from mylar.queues.search import enqueue_search
    database = ensure_schema(database)
    row = _quality_issue_row(database, issueid)
    if not row:
        raise ValueError('IssueID is not a scanned, tracked library issue')
    active = database.selectone("SELECT id FROM quality_upgrade_attempts WHERE IssueID=? AND state IN ('prepared','searching','snatched','validating')", [str(issueid)]).fetchone()
    if active:
        return {'queued': False, 'reason': 'upgrade already active', 'attempt_id': active['id']}
    if row['candidate_url']:
        _rearm_exhausted_getcomics(issueid, row['candidate_url'], database)
    config = settings(database)
    allow_ai_upscaled = int(bool(config['allow_ai_upscaled']))
    attempt_id, backup = _create_upgrade_attempt(
        row, database, allow_ai_upscaled
    )
    allow_packs = not row['candidate_url'] or _pack_release_matches(
        row, row['candidate_title'], row['candidate_url'],
        _comic_version(database, row['ComicID']),
        series_year=row['ComicYear'],
    )
    cached_pack = (
        _cached_pack_extraction(
            database, row['candidate_url'], row['issue_number']
        )
        if allow_packs else None
    )
    if cached_pack:
        member = _cached_pack_member(cached_pack, row)
        if member is None:
            cached_pack = None
    if cached_pack:
        _persist_pack_cache_identity(database, row['candidate_url'], cached_pack)
        observed = database.selectone(
            'SELECT candidate_variant,candidate_bytes,candidate_options_json '
            'FROM quality_upgrade_attempts WHERE RTRIM(candidate_url,\'/\')=? '
            'AND (candidate_variant IS NOT NULL '
            'OR candidate_options_json IS NOT NULL) ORDER BY id DESC LIMIT 1',
            [str(row['candidate_url']).rstrip('/')],
        ).fetchone()
        _queue_cached_pack_attempt(
            row, attempt_id, cached_pack, member, observed, database
        )
        attempt_ids = [attempt_id]
        limit = max(1, int(
            config['max_auto_upgrades'] if batch_limit is None else batch_limit
        ))
        for sibling in _cached_pack_sibling_rows(database, row, cached_pack):
            if len(attempt_ids) >= limit:
                break
            sibling_id = str(sibling['IssueID'])
            if database.selectone(
                'SELECT 1 FROM quality_upgrade_attempts WHERE IssueID=? AND '
                "state IN ('prepared','searching','snatched','validating') LIMIT 1",
                [sibling_id],
            ).fetchone():
                continue
            if not _known_source_upgrade(
                sibling, allow_ai_upscaled=bool(allow_ai_upscaled)
            ):
                continue
            sibling_member = _cached_pack_member(cached_pack, sibling)
            if sibling_member is None:
                continue
            sibling_release_key = _cached_pack_release_key(
                row['candidate_url'], sibling_member,
                cached_pack['cache_key'],
            )
            if _recent_cached_content_failure(
                database, sibling_id, row['candidate_url'],
                sibling_release_key,
            ):
                continue
            if _recent_cached_release_attempt(
                database, sibling_id, row['candidate_url'],
                sibling_release_key, config['candidate_retry_hours'],
                sibling_member.get('content_fingerprint'),
            ):
                continue
            sibling_attempt = None
            sibling_backup = None
            try:
                sibling_attempt, sibling_backup = _create_upgrade_attempt(
                    sibling, database, allow_ai_upscaled
                )
                _queue_cached_pack_attempt(
                    sibling, sibling_attempt, cached_pack, sibling_member,
                    observed, database
                )
            except Exception as error:
                logger.warn(
                    '[QUALITY-UPGRADE] Could not fan out cached pack to '
                    'IssueID %s: %s', sibling_id, error,
                )
                if sibling_attempt is not None:
                    quality_attempts.transition(
                        database, sibling_attempt, 'rejected',
                        expected='prepared',
                        reason='cached pack fan-out queue failed: %s' % error,
                    )
                    _discard_backup(sibling_backup)
                continue
            attempt_ids.append(sibling_attempt)
        logger.info(
            '[QUALITY-UPGRADE] Reusing cached pack extraction for %s issue(s) '
            'starting with IssueID %s: %s',
            len(attempt_ids), issueid, cached_pack['path'],
        )
        return {
            'queued': True, 'attempt_id': attempt_id,
            'attempt_ids': attempt_ids, 'queued_count': len(attempt_ids),
            'backup_path': backup, 'reused_pack': True,
        }
    item = {'comicname': row['ComicName'], 'seriesyear': row['ComicYear'], 'issuenumber': row['issue_number'], 'issueid': str(issueid), 'comicid': row['ComicID'], 'booktype': row['Type'], 'manual': False, 'upgrade_search': True, 'upgrade_attempt_id': attempt_id, 'allow_packs': allow_packs}
    if not enqueue_search(item):
        quality_attempts.transition(
            database, attempt_id, 'rejected', expected='prepared',
            reason='search already queued',
        )
        _discard_backup(backup)
        _enqueue_drain_refill(database)
        return {'queued': False, 'reason': 'search already queued', 'attempt_id': attempt_id}
    if not quality_attempts.transition(
        database, attempt_id, 'searching', expected='prepared'
    ):
        raise RuntimeError('quality attempt is no longer prepared')
    database.action(
        "UPDATE library_quality SET automation_status='searching',last_attempt_at=? "
        "WHERE IssueID=? AND present=1 AND "
        "COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
        [_now(), str(issueid)],
    )
    return {
        'queued': True, 'attempt_id': attempt_id, 'attempt_ids': [attempt_id],
        'queued_count': 1, 'backup_path': backup,
    }


def search_finished(issueid, found, database=None):
    database = ensure_schema(database)
    attempt = database.selectone("SELECT id,baseline_path,candidate_url FROM quality_upgrade_attempts WHERE IssueID=? AND state='searching' ORDER BY id DESC LIMIT 1", [str(issueid)]).fetchone()
    if not attempt:
        return
    if found:
        if not quality_attempts.transition(
            database, attempt['id'], 'snatched', expected='searching'
        ):
            return
        database.action(
            "UPDATE library_quality SET automation_status='snatched' "
            "WHERE IssueID=? AND present=1 AND "
            "COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
            [str(issueid)],
        )
    else:
        path_state = candidate_path_summary(
            issueid, attempt['candidate_url'], database
        )['status']
        state = {
            'live_unhandled': 'live_unhandled',
            'temporary': 'temporary',
            'available': 'available',
            'advertised': 'paths_advertised',
        }.get(path_state, 'not_available')
        reason = (
            'provider search exhausted'
            if state == 'not_available'
            else 'provider search exhausted but a GetComics path remains %s'
            % state.replace('_', ' ')
        )
        if not quality_attempts.transition(
            database, attempt['id'], state, expected='searching', reason=reason
        ):
            return
        database.action(
            'UPDATE library_quality SET automation_status=? '
            "WHERE IssueID=? AND present=1 AND "
            "COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
            [state, str(issueid)],
        )
        full_attempt = database.selectone('SELECT backup_path FROM quality_upgrade_attempts WHERE id=?', [attempt['id']]).fetchone()
        _discard_backup(full_attempt['backup_path'] if full_attempt else None)
        _restore_downloaded(issueid, database)
        _enqueue_drain_refill(database)


def active_upgrade(issueid, database=None):
    database = ensure_schema(database)
    return database.selectone(
        "SELECT * FROM quality_upgrade_attempts WHERE IssueID=? AND state IN ('searching','snatched','validating') ORDER BY id DESC LIMIT 1",
        [str(issueid)],
    ).fetchone()


def ai_upscaled_allowed(issueid, database=None):
    """Return the opt-in captured by the active replacement attempt."""
    attempt = active_upgrade(issueid, database)
    return bool(attempt and int(attempt['allow_ai_upscaled'] or 0))


def _size_bytes(value):
    match = re.search(r'(\d+(?:\.\d+)?)\s*(KB|MB|GB)', str(value or ''), re.I)
    if not match:
        return None
    scale = {'KB': 1024, 'MB': 1024 ** 2, 'GB': 1024 ** 3}
    return round(float(match.group(1)) * scale[match.group(2).upper()])


def _candidate_path_key(wrapper_url):
    return DownloadRoute.wrapper_key_for(wrapper_url)


def _candidate_path_rejected(database, candidate_url, wrapper_url):
    """Match a path to content already proven wrong for this release.

    Modern rows carry a release-section identity. Older GetComics pages do
    not, and their encrypted wrapper URLs can rotate while the advertised
    archive and size remain unchanged. In that legacy case, inherit a prior
    same-size content mismatch instead of downloading the same wrong pack
    again under each new wrapper URL.
    """
    try:
        return bool(database.selectone(
            'SELECT 1 FROM quality_candidate_paths selected WHERE '
            'selected.candidate_url=? AND selected.wrapper_key=? AND ('
            "selected.download_state='content_mismatch' OR ("
            'selected.release_section IS NOT NULL AND EXISTS ('
            'SELECT 1 FROM quality_candidate_paths rejected WHERE '
            'rejected.candidate_url=selected.candidate_url AND '
            'rejected.release_section=selected.release_section AND '
            "rejected.download_state='content_mismatch')) OR ("
            'selected.release_section IS NULL AND '
            'selected.candidate_bytes IS NOT NULL AND EXISTS ('
            'SELECT 1 FROM quality_candidate_paths rejected WHERE '
            'rejected.candidate_url=selected.candidate_url AND '
            'rejected.release_section IS NULL AND '
            'rejected.candidate_bytes=selected.candidate_bytes AND '
            "rejected.download_state='content_mismatch'))) LIMIT 1",
            [str(candidate_url).rstrip('/'), _candidate_path_key(wrapper_url)],
        ).fetchone())
    except Exception:
        return False


def record_candidate_paths(
    issueid, candidate_url, paths, database=None, attempt_id=None
):
    """Persist every advertised GetComics route without flattening its state."""
    database = ensure_schema(database)
    if attempt_id is None:
        attempt = active_upgrade(issueid, database)
        attempt_id = attempt['id'] if attempt else None
    recorded = 0
    now = _now()
    for path in paths or []:
        route = DownloadRoute.from_mapping(candidate_url, path)
        if not route.wrapper_url:
            continue
        candidate_identity = route.candidate_url
        wrapper_key = route.wrapper_key
        existing = database.selectone(
            'SELECT download_state,discovered_at FROM quality_candidate_paths '
            'WHERE IssueID=? AND candidate_url=? AND wrapper_key=?',
            [str(issueid), candidate_identity, wrapper_key],
        ).fetchone()
        values = {
            'variant': route.variant,
            'advertised_size': route.advertised_size,
            'candidate_bytes': _size_bytes(route.advertised_size),
            'host': route.host,
            'link_type': route.link_type or None,
            'wrapper_url': route.wrapper_url,
            'target_url': route.target_url or None,
            'target_host': route.target_host or None,
            'native_supported': int(route.native_supported),
            'availability_state': route.availability_state,
            'download_state': (
                existing['download_state'] if existing else 'untried'
            ),
            'reason': route.reason or None,
            'discovered_at': existing['discovered_at'] if existing else now,
            'checked_at': route.checked_at or now,
        }
        # A GetComics page may contain multiple same-variant archives (split
        # packs, an SD/HD pair, or an issue beside an older collected run).
        # Keep the section identity learned by the page probe so a failed
        # selected archive cannot be reported as recoverable merely because a
        # different section still has an untried mirror.
        if route.release_section:
            values['release_section'] = route.release_section
        if attempt_id is not None:
            values['attempt_id'] = attempt_id
        database.upsert(
            'quality_candidate_paths',
            values,
            {
                'IssueID': str(issueid),
                'candidate_url': candidate_identity,
                'wrapper_key': wrapper_key,
            },
        )
        if (
            values['download_state'] in (None, 'untried')
            and _candidate_path_rejected(
                database, candidate_identity, route.wrapper_url
            )
        ):
            database.action(
                "UPDATE quality_candidate_paths SET "
                "download_state='content_mismatch',attempted_at=?,reason=? "
                'WHERE IssueID=? AND candidate_url=? AND wrapper_key=? AND '
                "COALESCE(download_state,'untried')='untried'",
                [
                    now,
                    'same legacy release content was already proven not to '
                    'contain the requested tracked issue',
                    str(issueid), candidate_identity, wrapper_key,
                ],
            )
        recorded += 1
    return recorded


def record_candidate_path_outcome(
    issueid, wrapper_url, download_state, reason=None, database=None
):
    database = ensure_schema(database)
    attempt = active_upgrade(issueid, database)
    if not attempt or not wrapper_url:
        return False
    values = {
        'download_state': str(download_state),
        'attempted_at': _now(),
    }
    if reason:
        values['reason'] = str(reason)
    result = database.action(
        'UPDATE quality_candidate_paths SET %s '
        'WHERE IssueID=? AND candidate_url=? AND wrapper_key=?'
        % ','.join('%s=?' % key for key in values),
        list(values.values()) + [
            str(issueid), str(attempt['candidate_url'] or '').rstrip('/'),
            _candidate_path_key(wrapper_url),
        ],
    )
    return bool(getattr(result, 'rowcount', 0))


def candidate_path_rejected(candidate_url, wrapper_url, database=None):
    """Return whether this exact path or its release section is wrong content."""
    if not candidate_url or not wrapper_url:
        return False
    database = ensure_schema(database)
    return _candidate_path_rejected(database, candidate_url, wrapper_url)


def _reject_non_issue_pack_path(
    issueid, attempt, database, download_id=None
):
    """Suppress a proven content mismatch for every sibling on the release."""
    source = None
    try:
        if download_id:
            source = database.selectone(
                'SELECT link FROM ddl_info WHERE ID=? AND link IS NOT NULL LIMIT 1',
                [str(download_id)],
            ).fetchone()
        if not source:
            source = database.selectone(
                'SELECT link FROM ddl_info WHERE ID=? AND link IS NOT NULL LIMIT 1',
                ['quality-cache-%s' % attempt['id']],
            ).fetchone()
        if not source:
            source = database.selectone(
                'SELECT link FROM ddl_info WHERE issueid=? AND status=? '
                'AND link IS NOT NULL AND (RTRIM(mainlink,\'/\')=? OR '
                'RTRIM(mainlink,\'/\')=?) ORDER BY rowid DESC LIMIT 1',
                [
                    str(issueid), 'Completed',
                    str(attempt['candidate_url'] or '').rstrip('/'),
                    str(attempt['candidate_resolved_url'] or '').rstrip('/'),
                ],
            ).fetchone()
    except Exception:
        return 0
    wrapper_url = source['link'] if source else None
    if not wrapper_url:
        return 0
    candidate_url = str(attempt['candidate_url'] or '').rstrip('/')
    wrapper_key = _candidate_path_key(wrapper_url)
    selected = database.selectone(
        'SELECT release_section,candidate_bytes FROM quality_candidate_paths WHERE '
        'candidate_url=? AND wrapper_key=? ORDER BY id DESC LIMIT 1',
        [candidate_url, wrapper_key],
    ).fetchone()
    reason = (
        'downloaded archive did not contain the requested tracked issue; '
        'release path suppressed for sibling upgrades'
    )
    args = [reason, _now(), candidate_url]
    where = 'candidate_url=? AND wrapper_key=?'
    args.append(wrapper_key)
    if selected and selected['release_section']:
        if selected['candidate_bytes']:
            where = (
                'candidate_url=? AND (release_section=? OR '
                '(release_section IS NULL AND candidate_bytes=?))'
            )
            args[-1:] = [
                selected['release_section'], selected['candidate_bytes'],
            ]
        else:
            where = 'candidate_url=? AND release_section=?'
            args[-1] = selected['release_section']
    elif selected and selected['candidate_bytes']:
        # Rows recorded before release-section identities were introduced can
        # still be rotated wrappers for the exact same advertised archive.
        # Suppress only equally sized legacy rows; distinct modern sections
        # and differently sized packs remain eligible.
        where = (
            'candidate_url=? AND release_section IS NULL '
            'AND candidate_bytes=?'
        )
        args[-1:] = [selected['candidate_bytes']]
    result = database.action(
        "UPDATE quality_candidate_paths SET download_state='content_mismatch',"
        'reason=?,attempted_at=? WHERE %s' % where,
        args,
    )
    count = max(0, int(getattr(result, 'rowcount', 0)))
    if count:
        logger.info(
            '[QUALITY-UPGRADE] Suppressed mismatched pack path for %s sibling '
            'candidate record(s): %s', count, wrapper_url,
        )
    return count


def candidate_paths(issueid, candidate_url=None, database=None):
    database = ensure_schema(database)
    query = 'SELECT * FROM quality_candidate_paths WHERE IssueID=?'
    args = [str(issueid)]
    if candidate_url:
        query += ' AND candidate_url=?'
        args.append(str(candidate_url).rstrip('/'))
    query += ' ORDER BY candidate_url,variant,candidate_bytes DESC,host'
    return [dict(row) for row in database.select(query, args)]


def _candidate_path_effective_state(path):
    availability = str(path.get('availability_state') or 'unknown')
    download = str(path.get('download_state') or 'untried')
    if download == 'completed':
        return 'completed'
    if availability == 'dead':
        return 'dead'
    if availability == 'blocked':
        return 'blocked'
    if availability == 'temporary' or download == 'temporary':
        return 'temporary'
    if not int(path.get('native_supported') or 0):
        if availability == 'live':
            return 'live_unhandled'
        if availability == 'advertised':
            return 'external_advertised'
        return 'unhandled'
    if download in ('failed', 'content_mismatch'):
        return 'failed'
    if download == 'selected':
        return 'selected'
    if availability == 'live':
        return 'available'
    if availability == 'advertised':
        return 'advertised'
    return 'unknown'


def candidate_path_summary(issueid, candidate_url=None, database=None):
    rows = candidate_paths(issueid, candidate_url, database)
    attempt = active_upgrade(issueid, database)
    if attempt and rows:
        attempt_started = _parse_timestamp(attempt['created_at'])
        attempted_rows = []
        for row in rows:
            attempted_at = _parse_timestamp(row.get('attempted_at'))
            if (
                row.get('download_state') not in (None, 'untried')
                and (
                    attempt_started is None
                    or attempted_at is None
                    or attempted_at >= attempt_started
                )
            ):
                attempted_rows.append(row)
        selected_sections = {
            row.get('release_section') for row in attempted_rows
            if row.get('release_section')
        }
        if len(selected_sections) == 1:
            selected_section = next(iter(selected_sections))
            rows = [
                row for row in rows
                if row.get('release_section') == selected_section
            ]
        elif attempt['candidate_bytes']:
            # Backward-compatible fallback for paths recorded before section
            # identities existed. Size is less precise, but still prevents a
            # 1.2 GB sibling pack from keeping a failed 1.5 GB pack alive.
            sized = [
                row for row in rows
                if row.get('candidate_bytes') == attempt['candidate_bytes']
            ]
            if sized and any(row in sized for row in attempted_rows):
                rows = sized
    states = Counter(_candidate_path_effective_state(row) for row in rows)
    if states['available'] or states['selected']:
        status = 'available'
    elif states['live_unhandled']:
        status = 'live_unhandled'
    elif states['advertised'] or states['external_advertised']:
        status = 'advertised'
    elif states['temporary']:
        status = 'temporary'
    elif states['blocked']:
        status = 'blocked'
    elif states['failed']:
        status = 'cooldown'
    elif rows and states['dead'] == len(rows):
        status = 'not_available'
    else:
        status = 'unknown'
    return {'status': status, 'counts': dict(states), 'paths': rows}


def _adopt_candidate_url(issueid, candidate_url, attempt, database):
    """Bind a deep provider-search result to its previously unscoped attempt."""
    candidate_url = str(candidate_url or '').strip()
    if not candidate_url or attempt['candidate_url']:
        return False
    database.action(
        'UPDATE quality_upgrade_attempts SET candidate_url=?,candidate_provider=? '
        'WHERE id=? AND candidate_url IS NULL',
        [candidate_url, 'DDL(GetComics)', attempt['id']],
    )
    database.action(
        'UPDATE library_quality SET candidate_url=?,candidate_provider=? '
        "WHERE IssueID=? AND present=1 AND "
        "COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
        [candidate_url, 'DDL(GetComics)', str(issueid)],
    )
    logger.info(
        '[QUALITY-UPGRADE] Bound deep provider search for IssueID %s to %s.',
        issueid, candidate_url,
    )
    return True


def record_pack_candidate_siblings(
    issueid, candidate_url, candidate_title, first_issue, last_issue,
    database=None,
):
    """Expose one verified pack page to other target issues in its series."""
    database = ensure_schema(database)
    current = database.selectone(
        'SELECT ComicID FROM library_quality WHERE IssueID=? AND present=1 '
        "AND COALESCE(ownership_status,'tracked_primary')='tracked_primary' "
        'ORDER BY CASE WHEN path LIKE \'%/StoryArcs/%\' THEN 1 ELSE 0 END '
        'LIMIT 1',
        [str(issueid)],
    ).fetchone()
    if not current or not current['ComicID'] or not candidate_url:
        return 0
    try:
        first_issue = int(first_issue)
        last_issue = int(last_issue)
    except (TypeError, ValueError):
        return 0
    if first_issue > last_issue:
        first_issue, last_issue = last_issue, first_issue
    rows = database.select(
        'SELECT path,IssueID,issue_number,candidate_url,automation_status '
        'FROM library_quality WHERE ComicID=? AND present=1 '
        "AND COALESCE(ownership_status,'tracked_primary')='tracked_primary' "
        "AND upgrade_action IN ('upgrade_first','upgrade_likely',"
        "'compare_release') AND path NOT LIKE '%/StoryArcs/%'",
        [current['ComicID']],
    )
    shared = 0
    for row in rows:
        issue_number = str(row['issue_number'] or '').strip()
        if not re.fullmatch(r'0*\d+', issue_number):
            continue
        if int(issue_number) not in range(first_issue, last_issue + 1):
            continue
        if row['candidate_url'] and (
            str(row['candidate_url']).rstrip('/')
            != str(candidate_url).rstrip('/')
        ):
            continue
        status = (
            row['automation_status']
            if str(row['IssueID']) == str(issueid)
            else 'available'
        )
        database.action(
            'UPDATE library_quality SET candidate_title=?,candidate_url=?,'
            'candidate_provider=?,available_count=MAX(COALESCE(available_count,0),1),'
            'automation_status=? WHERE path=?',
            [
                candidate_title, candidate_url, 'DDL(GetComics)', status,
                row['path'],
            ],
        )
        shared += int(str(row['IssueID']) != str(issueid))
    if shared:
        logger.info(
            '[QUALITY-UPGRADE] Shared verified pack %s with %s sibling target(s) '
            'for ComicID %s.',
            candidate_url, shared, current['ComicID'],
        )
    return shared


def record_candidate_options(
    issueid, candidate_url, options, database=None, paths=None
):
    database = ensure_schema(database)
    attempt = active_upgrade(issueid, database)
    if not attempt:
        return False
    _adopt_candidate_url(issueid, candidate_url, attempt, database)
    clean = []
    for option in options or []:
        clean.append({
            'variant': str(option.get('variant') or 'normal'),
            'size': str(option.get('size') or '').strip(),
            'bytes': _size_bytes(option.get('size')),
            'hosts': sorted(set(option.get('hosts') or [])),
        })
    payload = json.dumps(clean, sort_keys=True)
    database.action(
        'UPDATE quality_upgrade_attempts SET candidate_options_json=? WHERE id=?',
        [payload, attempt['id']],
    )
    database.action(
        'UPDATE library_quality SET candidate_options_json=? '
        "WHERE IssueID=? AND present=1 AND "
        "COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
        [payload, str(issueid)],
    )
    if paths:
        record_candidate_paths(
            issueid, candidate_url, paths, database, attempt_id=attempt['id']
        )
    return True


def record_candidate_selection(
    issueid, candidate_url, variant, size, link_type, database=None,
    only_if_empty=False, path_url=None,
):
    database = ensure_schema(database)
    attempt = active_upgrade(issueid, database)
    if not attempt:
        return False
    _adopt_candidate_url(issueid, candidate_url, attempt, database)
    if only_if_empty and attempt['candidate_variant']:
        return False
    variant = str(variant or 'normal')
    candidate_bytes = _size_bytes(size)
    release_key = hashlib.sha256(
        ('%s|%s|%s' % (
            str(candidate_url or '').rstrip('/'),
            variant.casefold(),
            candidate_bytes or str(size or '').strip().casefold(),
        )).encode('utf-8')
    ).hexdigest()
    database.action(
        'UPDATE quality_upgrade_attempts SET candidate_resolved_url=?,candidate_variant=?,candidate_bytes=?,candidate_release_key=? WHERE id=?',
        [candidate_url, variant, candidate_bytes, release_key, attempt['id']],
    )
    database.action(
        'UPDATE library_quality SET candidate_variant=?,candidate_bytes=? '
        "WHERE IssueID=? AND present=1 AND "
        "COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
        [variant, candidate_bytes, str(issueid)],
    )
    logger.info(
        '[QUALITY-UPGRADE] Selected %s candidate (%s) for IssueID %s via %s.',
        variant, str(size or 'unknown size').strip(), issueid, link_type,
    )
    if path_url:
        record_candidate_path_outcome(
            issueid, path_url, 'selected', database=database
        )
    return True


def download_failed(
    issueid, reason, database=None, reject_pack_content=False,
    download_id=None, pack_path=None,
):
    database = ensure_schema(database)
    attempt = active_upgrade(issueid, database)
    if not attempt:
        return False
    if pack_path:
        # Persist the immutable manifest identity before recording the
        # terminal state. The selector can cool down this exact content while
        # still allowing a genuinely different pack later.
        _active_pack_context(issueid, pack_path, database)
        attempt = active_upgrade(issueid, database) or attempt
    suppressed_paths = (
        _reject_non_issue_pack_path(
            issueid, attempt, database, download_id=download_id
        )
        if reject_pack_content else 0
    )
    path_state = candidate_path_summary(
        issueid, attempt['candidate_url'], database
    )['status']
    state = {
        'live_unhandled': 'live_unhandled',
        'temporary': 'temporary',
        'available': 'paths_available',
        'advertised': 'paths_advertised',
    }.get(path_state, 'download_failed')
    final_reason = str(reason)
    if state == 'live_unhandled':
        final_reason += '; a live GetComics path remains but has no native downloader'
    elif state == 'temporary':
        final_reason += '; a GetComics path remains temporarily unavailable'
    elif state == 'paths_available':
        final_reason += '; another native GetComics path remains available'
    elif state == 'paths_advertised':
        final_reason += '; another GetComics path remains advertised but unverified'
    if suppressed_paths:
        final_reason += '; mismatched release path suppressed for sibling upgrades'
    if not quality_attempts.transition(
        database, attempt['id'], state,
        expected=('searching', 'snatched'), reason=final_reason,
    ):
        return False
    database.action(
        'UPDATE library_quality SET automation_status=? '
        "WHERE IssueID=? AND present=1 AND "
        "COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
        [state, str(issueid)],
    )
    _discard_backup(attempt['backup_path'])
    _restore_downloaded(issueid, database)
    _enqueue_drain_refill(database)
    return True


def _restore_downloaded(issueid, database):
    database.action("UPDATE issues SET Status='Downloaded' WHERE IssueID=?", [str(issueid)])
    database.action("UPDATE annuals SET Status='Downloaded' WHERE IssueID=?", [str(issueid)])


def validate_replacement(issueid, candidate_path, database=None):
    database = ensure_schema(database)
    attempt = database.selectone("SELECT * FROM quality_upgrade_attempts WHERE IssueID=? AND state IN ('snatched','searching') ORDER BY id DESC LIMIT 1", [str(issueid)]).fetchone()
    if not attempt:
        return {'upgrade': False, 'accepted': True}
    baseline = json.loads(attempt['baseline_json'])
    candidate = audit_archive(candidate_path)
    reasons = []
    candidate_label = Path(candidate_path).name.casefold()
    if (
        not int(attempt['allow_ai_upscaled'] or 0)
        and re.search(r'\bupscaled\b|\bai[- _]?\d{3,4}p\b', candidate_label)
    ):
        reasons.append('candidate is explicitly AI-upscaled')
    if candidate['scan_status'] != 'ok': reasons.append(candidate['error'] or 'archive scan failed')
    if not candidate['IssueID']:
        reasons.append('candidate ComicInfo is missing a ComicVine IssueID')
    elif str(candidate['IssueID']) != str(issueid):
        reasons.append('ComicInfo IssueID does not match')
    baseline_pages = max(1, int(baseline.get('page_count') or 1))
    baseline_story_pages = max(
        1,
        baseline_pages - _archive_obvious_extra_pages(attempt['baseline_path']),
    )
    candidate_story_pages = max(
        0,
        candidate['page_count'] - _archive_obvious_extra_pages(candidate_path),
    )
    if candidate_story_pages < max(1, int(baseline_story_pages * 0.8)):
        reasons.append('candidate has materially fewer pages')
    baseline_incomplete = (
        baseline.get('scan_status') in ('error', 'incomplete')
        or baseline_pages <= 3
    )
    if (
        not baseline_incomplete
        and candidate['page_count'] > max(baseline_pages * 2, baseline_pages + 50)
    ):
        reasons.append('candidate has implausibly more pages than the issue')
    old_short, old_long = baseline.get('median_short_edge') or 0, baseline.get('median_long_edge') or 0
    new_short, new_long = candidate.get('median_short_edge') or 0, candidate.get('median_long_edge') or 0
    tier_gain = TIERS.get(candidate['quality_tier'], -1) > TIERS.get(baseline.get('quality_tier'), -1)
    dimension_gain = new_short >= old_short * 1.15 and new_long >= old_long * 1.15
    no_regression = new_short >= old_short * 0.98 and new_long >= old_long * 0.98
    if not ((tier_gain and no_regression) or dimension_gain): reasons.append('candidate is not measurably higher resolution')
    accepted = not reasons
    state = 'validating' if accepted else 'rejected'
    if not quality_attempts.transition(
        database, attempt['id'], state, expected=('snatched', 'searching'),
        reason='; '.join(reasons) or 'quality improvement verified',
        values={'candidate_json': json.dumps(candidate, default=str)},
    ):
        return {'upgrade': False, 'accepted': True}
    if not accepted:
        _restore_downloaded(issueid, database)
        database.action(
            "UPDATE library_quality SET automation_status='rejected' "
            "WHERE IssueID=? AND present=1 AND "
            "COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
            [str(issueid)],
        )
        _discard_backup(attempt['backup_path'])
        _enqueue_drain_refill(database)
    return {'upgrade': True, 'accepted': accepted, 'reason': '; '.join(reasons), 'attempt_id': attempt['id'], 'candidate': candidate}


def complete_replacement(issueid, destination, database=None):
    database = ensure_schema(database)
    attempt = database.selectone("SELECT * FROM quality_upgrade_attempts WHERE IssueID=? AND state='validating' ORDER BY id DESC LIMIT 1", [str(issueid)]).fetchone()
    if not attempt:
        return False
    candidate = record_archive_quality(
        destination,
        issueid,
        database=database,
        extra={
            'automation_status': 'upgraded',
            'last_upgraded_at': _now(),
            'ownership_status': 'tracked_primary',
            'canonical_path': os.path.normpath(str(destination)),
            'local_comparison': 'canonical',
        },
    )
    if os.path.normpath(attempt['baseline_path']) != os.path.normpath(str(destination)):
        database.action('UPDATE library_quality SET present=0 WHERE path=?', [attempt['baseline_path']])
    _classify_local_copies(database)
    cleanup_reason = _remove_replaced_baseline(attempt, destination)
    reason = 'replacement installed and re-audited'
    if cleanup_reason:
        reason += '; %s' % cleanup_reason
    if not quality_attempts.transition(
        database, attempt['id'], 'completed', expected='validating',
        reason=reason,
        values={'candidate_json': json.dumps(candidate, default=str)},
    ):
        return False
    _recover_shared_pack_attempts(database)
    _enqueue_drain_refill(database)
    return True


def _notification_dimensions(values):
    short = int(values.get('median_short_edge') or 0)
    long = int(values.get('median_long_edge') or 0)
    if not short or not long:
        return None
    tier = str(values.get('quality_tier') or 'unknown').replace('_', ' ').title()
    return '%s %s×%s' % (tier, short, long)


def _notification_archive_size(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None
    for unit in ('B', 'KB', 'MB', 'GB'):
        if value < 1024 or unit == 'GB':
            return '%s %s' % (
                int(value) if unit == 'B' else ('%.1f' % value).rstrip('0').rstrip('.'),
                unit,
            )
        value /= 1024.0
    return None


def completed_upgrade_notification(issueid, database=None):
    """Describe the latest completed replacement in owner-useful terms."""
    database = ensure_schema(database)
    attempt = database.selectone(
        "SELECT * FROM quality_upgrade_attempts WHERE IssueID=? "
        "AND state='completed' ORDER BY id DESC LIMIT 1",
        [str(issueid)],
    ).fetchone()
    if not attempt:
        return None
    try:
        baseline = json.loads(attempt['baseline_json'] or '{}')
        candidate = json.loads(attempt['candidate_json'] or '{}')
    except (TypeError, ValueError):
        baseline, candidate = {}, {}

    facts = {}
    old_dimensions = _notification_dimensions(baseline)
    new_dimensions = _notification_dimensions(candidate)
    if old_dimensions and new_dimensions:
        facts['Quality'] = '%s → %s' % (old_dimensions, new_dimensions)
    old_pages = int(baseline.get('page_count') or 0)
    new_pages = int(candidate.get('page_count') or 0)
    if old_pages or new_pages:
        facts['Pages'] = '%s → %s' % (old_pages or '?', new_pages or '?')
    release = []
    if attempt['candidate_variant']:
        release.append(str(attempt['candidate_variant']))
    archive_size = _notification_archive_size(candidate.get('archive_bytes'))
    if archive_size:
        release.append(archive_size)
    if release:
        facts['Release'] = ' · '.join(release)

    retention = int(settings(database)['backup_retention_days'])
    return {
        'state': 'upgraded',
        'provider': attempt['candidate_provider'],
        'detail': (
            'ComicVine identity, archive, page coverage, and resolution '
            'checks passed.'
        ),
        'facts': facts,
        'next_step': (
            'Rollback backup retained for up to %s days.' % retention
            if attempt['backup_path']
            else 'Replacement installed and re-audited in its final location.'
        ),
        'user_action': 'No action needed.',
    }


def record_archive_quality(path, issueid, comicid=None, database=None, extra=None):
    """Immediately add an accepted archive to the duplicate/quality inventory."""
    database = ensure_schema(database)
    if comicid is None:
        issue = database.selectone(
            'SELECT ComicID FROM issues WHERE IssueID=? UNION ALL '
            'SELECT ComicID FROM annuals WHERE IssueID=? AND NOT Deleted LIMIT 1',
            [str(issueid), str(issueid)],
        ).fetchone()
        comicid = issue['ComicID'] if issue else None
    candidate = audit_archive(path)
    values = {
        key: candidate.get(key)
        for key in (
            'series', 'issue_number', 'year', 'publisher', 'archive_bytes',
            'page_count', 'sample_count', 'median_short_edge',
            'median_long_edge', 'minimum_short_edge', 'minimum_long_edge',
            'median_megapixels', 'density', 'dominant_format',
            'comicinfo_status', 'content_fingerprint', 'scan_status', 'error',
            'quality_tier', 'upgrade_action',
        )
    }
    values.update({
        'IssueID': str(issueid),
        'ComicID': None if comicid is None else str(comicid),
        'present': 1,
        'scanned_at': _now(),
    })
    values.update(extra or {})
    database.upsert('library_quality', values, {'path': str(path)})
    return candidate


def _recover_shared_pack_attempts(database):
    """Defer sibling attempts superseded by a completed shared pack cache."""
    try:
        completed_urls = database.select(
            'SELECT RTRIM(a.candidate_url,\'/\') candidate_url,'
            'MAX(a.finished_at) completed_at '
            'FROM quality_upgrade_attempts a JOIN ddl_info d ON d.pack=1 '
            "AND d.status='Completed' AND ("
            "RTRIM(d.mainlink,'/')=RTRIM(a.candidate_url,'/') OR "
            "RTRIM(d.mainlink,'/')=RTRIM(a.candidate_resolved_url,'/')) "
            "WHERE a.state='completed' AND a.candidate_url IS NOT NULL "
            "GROUP BY RTRIM(a.candidate_url,'/')"
        )
    except Exception:
        return 0
    recovered = 0
    for completed in completed_urls:
        candidate_url = completed['candidate_url']
        attempts = database.select(
            'SELECT a.* FROM quality_upgrade_attempts a WHERE a.state IN '
            "('prepared','searching','snatched') AND RTRIM(a.candidate_url,'/')=? "
            'AND a.created_at<? AND NOT EXISTS (SELECT 1 FROM ddl_info d '
            "WHERE d.ID='quality-cache-'||a.id AND d.status='Completed')",
            [candidate_url, completed['completed_at']],
        )
        for attempt in attempts:
            if not quality_attempts.transition(
                database, attempt['id'], 'deferred',
                expected=('prepared', 'searching', 'snatched'),
                reason='superseded by completed shared pack cache',
            ):
                continue
            database.action(
                "UPDATE library_quality SET automation_status='available' "
                "WHERE IssueID=? AND present=1 AND "
                "COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
                [str(attempt['IssueID'])],
            )
            _discard_backup(attempt['backup_path'])
            _restore_downloaded(attempt['IssueID'], database)
            recovered += 1
    if recovered:
        logger.info(
            '[QUALITY-UPGRADE] Deferred %s duplicate active attempt(s) in '
            'favor of completed shared pack caches.', recovered,
        )
    return recovered


def _remove_replaced_baseline(attempt, destination):
    """Remove the superseded archive only when its verified backup is intact."""
    baseline = Path(attempt['baseline_path'])
    replacement = Path(destination)
    if os.path.normpath(str(baseline)) == os.path.normpath(str(replacement)):
        return None
    if not baseline.exists():
        return None
    backup_path = attempt['backup_path']
    backup = Path(backup_path) if backup_path else None
    try:
        same_directory = baseline.resolve().parent == replacement.resolve().parent
        backup_verified = (
            backup is not None and backup.is_file()
            and baseline.stat().st_size == backup.stat().st_size
            and _sha256(baseline) == _sha256(backup)
        )
        if not replacement.is_file() or not same_directory or not backup_verified:
            logger.warn(
                '[QUALITY-UPGRADE] Retaining superseded baseline %s because '
                'the replacement location or rollback copy could not be verified.',
                baseline,
            )
            return 'superseded baseline retained for safety'
        baseline.unlink()
        logger.info(
            '[QUALITY-UPGRADE] Removed superseded baseline after verified '
            'replacement: %s', baseline,
        )
        return 'superseded baseline removed'
    except OSError as error:
        logger.warn(
            '[QUALITY-UPGRADE] Could not remove superseded baseline %s: %s',
            baseline, error,
        )
        return 'superseded baseline cleanup failed'


def fail_replacement(issueid, reason, database=None):
    database = ensure_schema(database)
    attempt = database.selectone("SELECT * FROM quality_upgrade_attempts WHERE IssueID=? AND state='validating' ORDER BY id DESC LIMIT 1", [str(issueid)]).fetchone()
    if not attempt:
        return False
    if not quality_attempts.transition(
        database, attempt['id'], 'failed', expected='validating',
        reason=str(reason),
    ):
        return False
    database.action(
        "UPDATE library_quality SET automation_status='failed' "
        "WHERE IssueID=? AND present=1 AND "
        "COALESCE(ownership_status,'tracked_primary')='tracked_primary'",
        [str(issueid)],
    )
    _restore_downloaded(issueid, database)
    _enqueue_drain_refill(database)
    return True


def _fully_readable_cbz(path):
    """Inflate and decode every ZIP- or RAR-backed comic page."""
    try:
        with _open_comic_archive(path) as archive:
            if hasattr(archive, 'testzip'):
                bad_member = archive.testzip()
                if bad_member:
                    return False, 'CRC failure in %s' % bad_member
            pages = [
                item for item in archive.infolist()
                if not item.is_dir() and _archive_page_image(item)
            ]
            if not pages:
                return False, 'archive contains no comic pages'
            for item in pages:
                with archive.open(item) as source, warnings.catch_warnings():
                    warnings.simplefilter('ignore')
                    with Image.open(source) as image:
                        image.load()
        return True, ''
    except Exception as error:
        return False, '%s: %s' % (type(error).__name__, error)


def promote_local_upgrade(path, database=None, allow_page_reduction=False):
    """Make a verified higher-resolution alternate Mylar's canonical file."""
    database = ensure_schema(database)
    row = database.selectone(
        'SELECT * FROM library_quality WHERE path=? AND present=1',
        [str(path)],
    ).fetchone()
    if not row or row['ownership_status'] != 'alternate_copy':
        raise ValueError('path is not a scanned primary-library alternate')
    if row['local_comparison'] not in (
        'local_upgrade_available', 'local_upgrade_risky',
    ):
        raise ValueError('alternate is not higher resolution than its canonical')
    canonical = database.selectone(
        'SELECT * FROM library_quality WHERE path=? AND present=1',
        [row['canonical_path']],
    ).fetchone()
    if not canonical or canonical['ownership_status'] not in (
        'tracked_primary', 'tracked_archived',
    ):
        raise ValueError('tracked canonical archive is missing')
    source = Path(row['path'])
    target = Path(canonical['path'])
    source_audit = audit_archive(source)
    target_audit = audit_archive(target)
    if source_audit['scan_status'] != 'ok' or target_audit['scan_status'] != 'ok':
        raise ValueError('source or canonical archive did not pass its audit')
    if (
        str(source_audit['IssueID']) != str(row['IssueID'])
        or str(target_audit['IssueID']) != str(row['IssueID'])
    ):
        raise ValueError('live ComicVine identity does not match the inventory')
    if _quality_dimensions(source_audit) <= _quality_dimensions(target_audit):
        raise ValueError('alternate is no longer higher resolution')
    source_pages = max(
        1,
        source_audit['page_count'] - _archive_obvious_extra_pages(source),
    )
    target_pages = max(
        1,
        target_audit['page_count'] - _archive_obvious_extra_pages(target),
    )
    if (
        not allow_page_reduction
        and source_pages < max(1, int(target_pages * 0.8))
    ):
        raise ValueError('higher-resolution alternate may contain fewer pages')
    readable, reason = _fully_readable_cbz(source)
    if not readable:
        raise ValueError('higher-resolution alternate failed full decode: %s' % reason)
    issue = database.selectone(
        "SELECT 'issues' source,Location,Status,ComicID FROM issues "
        'WHERE IssueID=? UNION ALL SELECT \'annuals\' source,Location,Status,'
        'ComicID FROM annuals WHERE IssueID=? AND NOT Deleted LIMIT 1',
        [str(row['IssueID']), str(row['IssueID'])],
    ).fetchone()
    comic = database.selectone(
        'SELECT ComicLocation FROM comics WHERE ComicID=?',
        [row['ComicID']],
    ).fetchone()
    if not issue or not comic or not comic['ComicLocation']:
        raise ValueError('tracked Mylar issue location cannot be resolved')
    comic_root = Path(comic['ComicLocation']).resolve()
    try:
        new_location = str(source.resolve().relative_to(comic_root))
    except ValueError:
        raise ValueError('alternate is outside the tracked comic directory')
    current = {
        'Location': issue['Location'], 'ComicLocation': comic['ComicLocation'],
    }
    if os.path.normpath(_library_path(current) or '') != os.path.normpath(str(target)):
        raise ValueError('Mylar canonical location changed since the scan')
    database.action(
        'UPDATE %s SET Location=? WHERE IssueID=?' % issue['source'],
        [new_location, str(row['IssueID'])],
    )
    database.action(
        "UPDATE library_quality SET ownership_status='alternate_copy',"
        'canonical_path=? WHERE path=?',
        [str(source), str(target)],
    )
    database.action(
        'UPDATE library_quality SET ownership_status=?,canonical_path=?, '
        "local_comparison='canonical',automation_status='local_upgrade_promoted' "
        'WHERE path=?',
        [canonical['ownership_status'], str(source), str(source)],
    )
    _classify_local_copies(database)
    return {
        'promoted': True,
        'IssueID': str(row['IssueID']),
        'path': str(source),
        'previous_path': str(target),
        'page_reduction_override': bool(allow_page_reduction),
    }


def _local_copy_cleanup_check(row, canonical):
    """Prove that an alternate can be removed without reducing the library."""
    if row['ownership_status'] != 'alternate_copy':
        return False, 'only primary-library alternate copies are eligible'
    if row['local_comparison'] not in ('exact_duplicate', 'local_inferior'):
        return False, 'copy is not proven identical or lower quality'
    if not row['IssueID'] or str(row['IssueID']) != str(canonical['IssueID']):
        return False, 'canonical ComicVine identity does not match'
    if canonical['ownership_status'] not in ('tracked_primary', 'tracked_archived'):
        return False, 'canonical copy is not tracked by Mylar'
    source = Path(row['path'])
    target = Path(canonical['path'])
    if not source.is_file() or not target.is_file():
        return False, 'source or canonical archive is missing'
    if '/StoryArcs/' in os.path.normpath(str(source)):
        return False, 'StoryArc copies are retained'
    source_audit = audit_archive(source)
    target_audit = audit_archive(target)
    if source_audit['scan_status'] != 'ok' or target_audit['scan_status'] != 'ok':
        return False, 'source or canonical archive did not pass its audit'
    if (
        str(source_audit['IssueID']) != str(row['IssueID'])
        or str(target_audit['IssueID']) != str(row['IssueID'])
    ):
        return False, 'live ComicVine identity does not match the inventory'
    if row['local_comparison'] == 'exact_duplicate':
        if _archive_page_signature(source) != _archive_page_signature(target):
            return False, 'page payloads are no longer identical'
    else:
        if _quality_dimensions(source_audit) >= _quality_dimensions(target_audit):
            return False, 'canonical archive is not measurably higher quality'
        source_story_pages = max(
            1,
            source_audit['page_count'] - _archive_obvious_extra_pages(source),
        )
        target_story_pages = max(
            0,
            target_audit['page_count'] - _archive_obvious_extra_pages(target),
        )
        if target_story_pages < max(1, int(source_story_pages * 0.8)):
            return False, 'canonical archive may contain materially fewer pages'
    readable, reason = _fully_readable_cbz(target)
    if not readable:
        return False, 'canonical archive failed full decode: %s' % reason
    return True, ''


def local_copy_cleanup_candidates(database=None):
    """Return a verified dry-run list of removable local alternates."""
    database = ensure_schema(database)
    rows = database.select(
        "SELECT * FROM library_quality WHERE present=1 AND "
        "ownership_status='alternate_copy' AND local_comparison IN "
        "('exact_duplicate','local_inferior') ORDER BY IssueID,path"
    )
    results = []
    for row in rows:
        canonical = database.selectone(
            'SELECT * FROM library_quality WHERE path=? AND present=1',
            [row['canonical_path']],
        ).fetchone()
        eligible, reason = (
            _local_copy_cleanup_check(row, canonical)
            if canonical else (False, 'canonical inventory row is missing')
        )
        results.append({
            'path': row['path'],
            'IssueID': row['IssueID'],
            'canonical_path': row['canonical_path'],
            'comparison': row['local_comparison'],
            'archive_bytes': int(row['archive_bytes'] or 0),
            'eligible': eligible,
            'reason': reason,
        })
    return results


def cleanup_local_copies(confirm=False, database=None):
    """Back up, verify, and remove only proven redundant primary-library files."""
    database = ensure_schema(database)
    candidates = local_copy_cleanup_candidates(database)
    if not confirm:
        return {
            'dry_run': True,
            'eligible': sum(item['eligible'] for item in candidates),
            'bytes': sum(
                item['archive_bytes'] for item in candidates if item['eligible']
            ),
            'candidates': candidates,
        }
    library_root = Path(mylar.CONFIG.DESTINATION_DIR).resolve()
    run_name = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    backup_root = (
        Path(mylar.DATA_DIR) / 'backups' / 'quality-copy-cleanup' / run_name
    )
    removed = []
    skipped = []
    for item in candidates:
        if not item['eligible']:
            skipped.append(item)
            continue
        source = Path(item['path']).resolve()
        try:
            relative = source.relative_to(library_root)
        except ValueError:
            item['reason'] = 'source is outside the configured comics root'
            skipped.append(item)
            continue
        backup = backup_root / relative
        try:
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, backup)
            if source.stat().st_size != backup.stat().st_size:
                raise OSError('backup size does not match')
            source_hash = _sha256(source)
            if source_hash != _sha256(backup):
                raise OSError('backup checksum does not match')
            source.unlink()
            database.action(
                "UPDATE library_quality SET present=0,automation_status='cleaned' "
                'WHERE path=?',
                [str(source)],
            )
            item.update({
                'backup_path': str(backup),
                'sha256': source_hash,
                'removed_at': _now(),
            })
            removed.append(item)
        except Exception as error:
            if not source.exists() and backup.is_file():
                try:
                    shutil.copy2(backup, source)
                except OSError:
                    pass
            item['reason'] = '%s: %s' % (type(error).__name__, error)
            skipped.append(item)
    if removed or skipped:
        backup_root.mkdir(parents=True, exist_ok=True)
        manifest = backup_root / 'manifest.json'
        manifest.write_text(
            json.dumps({'removed': removed, 'skipped': skipped}, indent=2),
            encoding='utf-8',
        )
    return {
        'dry_run': False,
        'removed': len(removed),
        'bytes': sum(item['archive_bytes'] for item in removed),
        'skipped': len(skipped),
        'backup_root': str(backup_root) if (removed or skipped) else None,
        'items': removed + skipped,
    }


def prune_backups(database=None):
    config = settings(database)
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=config['backup_retention_days'])
    removed = 0
    for name in ('quality-upgrades', 'quality-copy-cleanup'):
        root = Path(mylar.DATA_DIR) / 'backups' / name
        if not root.exists():
            continue
        for path in root.rglob('*.cbz'):
            if datetime.datetime.fromtimestamp(path.stat().st_mtime, datetime.timezone.utc) < cutoff:
                path.unlink()
                removed += 1
    return removed


def monitor(force_scan=False, discover=True, auto=None, context=None, database=None):
    database = ensure_schema(database)
    config = settings(database)
    if not config['monitor_enabled'] and not force_scan:
        return {'status': 'disabled'}
    latest = database.selectone("SELECT finished_at FROM quality_scan_runs WHERE status='completed' ORDER BY id DESC LIMIT 1").fetchone()
    stale = True
    if latest and latest['finished_at']:
        scanned = datetime.datetime.fromisoformat(latest['finished_at'].replace('Z', '+00:00'))
        stale = datetime.datetime.now(datetime.timezone.utc) - scanned >= datetime.timedelta(hours=config['scan_interval_hours'])
    result = {}
    if force_scan or stale:
        result['scan'] = scan_library(context=context, database=database)
    if discover:
        result['discovery'] = discover_candidates(database)
        result['paths'] = refresh_candidate_paths(
            database=database,
            limit=250,
            force=force_scan,
            context=context,
        )
    should_auto = config['auto_upgrade'] if auto is None else bool(auto)
    drain_result = {'active': 0, 'capacity': 0, 'queued': [], 'remaining': 0}
    if should_auto:
        drain_result = drain(database, maintenance=True)
    result['drain'] = drain_result
    result['queued'] = drain_result['queued']
    try:
        from mylar.downloaders import terabox
        if terabox.configured():
            result['terabox_cleanup'] = terabox.TeraBox().cleanup_pending(
                database=database
            )
    except Exception as error:
        logger.warn('[TERABOX] Scheduled staging cleanup failed: %s', error)
        result['terabox_cleanup'] = {
            'checked': 0, 'completed': 0, 'failed': 1,
        }
    result['backups_pruned'] = prune_backups(database)
    return result


def automatic_candidates(database=None, limit=3):
    database = ensure_schema(database)
    rows = database.select(
        "SELECT q.IssueID,q.ComicID,q.series,q.issue_number,q.year,"
        "q.candidate_url,q.automation_status,q.candidate_variant,"
        "q.candidate_options_json FROM library_quality q "
        "WHERE q.present=1 AND (q.available_count>0 OR "
        "(q.candidate_url IS NULL AND q.automation_status='not_available')) "
        "AND q.upgrade_action IN ('upgrade_first','upgrade_likely','compare_release') "
        "AND COALESCE(q.ownership_status,'tracked_primary')='tracked_primary' "
        "AND q.path NOT LIKE '%/StoryArcs/%' "
        "GROUP BY q.IssueID "
        "ORDER BY CASE q.upgrade_action WHEN 'upgrade_first' THEN 0 "
        "WHEN 'upgrade_likely' THEN 1 ELSE 2 END,q.median_short_edge ASC"
    )
    config = settings(database)
    retry_hours = config['candidate_retry_hours']
    eligible = []
    selected_urls = set()
    selected_unscoped_comics = {
        str(row['ComicID'] or row['IssueID'])
        for row in database.select(
            'SELECT q.ComicID,a.IssueID FROM quality_upgrade_attempts a '
            'LEFT JOIN library_quality q ON q.IssueID=a.IssueID AND q.present=1 '
            "WHERE a.state IN ('prepared','searching','snatched','validating') "
            'AND a.candidate_url IS NULL GROUP BY a.IssueID'
        )
    }
    observed_variants = {}
    for attempt in database.select(
        'SELECT candidate_url,candidate_variant,candidate_options_json '
        'FROM quality_upgrade_attempts WHERE candidate_url IS NOT NULL '
        'AND (candidate_variant IS NOT NULL '
        'OR candidate_options_json IS NOT NULL)'
    ):
        candidate_url = str(attempt['candidate_url']).rstrip('/')
        variants = observed_variants.setdefault(candidate_url, set())
        if attempt['candidate_variant']:
            variants.add(str(attempt['candidate_variant']))
        try:
            variants.update(
                str(option.get('variant') or '')
                for option in json.loads(
                    attempt['candidate_options_json'] or '[]'
                )
                if option.get('variant')
            )
        except (TypeError, ValueError, AttributeError):
            pass
    active_urls = {
        str(row['candidate_url'] or '').rstrip('/')
        for row in database.select(
            'SELECT candidate_url FROM quality_upgrade_attempts WHERE state IN '
            "('prepared','searching','snatched','validating')"
        )
        if row['candidate_url']
    }
    for row in rows:
        candidate_url = str(row['candidate_url'] or '').rstrip('/')
        if not _known_source_upgrade(
            row, observed_variants.get(candidate_url),
            allow_ai_upscaled=bool(config['allow_ai_upscaled']),
        ):
            continue
        if candidate_url and (
            candidate_url in active_urls or candidate_url in selected_urls
        ):
            continue
        if not candidate_url:
            unscoped_key = str(row['ComicID'] or row['IssueID'])
            if unscoped_key in selected_unscoped_comics:
                continue
            if _recent_unscoped_attempt(
                database, row['IssueID'], retry_hours
            ):
                continue
            eligible.append(row)
            selected_unscoped_comics.add(unscoped_key)
            if len(eligible) >= max(1, int(limit)):
                break
            continue
        suppressed = _recent_candidate_attempts(
            database, row['IssueID'], retry_hours
        )
        recovery = _native_recovery_available(
            database, row['IssueID'], candidate_url
        )
        if candidate_url in suppressed:
            cached_pack = _cached_pack_extraction(
                database, candidate_url, row['issue_number']
            )
            if cached_pack:
                member = _cached_pack_member(cached_pack, row)
                if 'members' in cached_pack and member is None:
                    # An unrelated or ambiguous retained pack cannot prove
                    # that a new issue-specific release exists. Treat it like
                    # no applicable cache so it cannot bypass a measured
                    # rejection and redownload the same provider result.
                    if _recent_measured_rejection(
                        database, row['IssueID'], candidate_url
                    ):
                        continue
                    if not recovery:
                        continue
                else:
                    cache_key = _cached_pack_release_key(
                        candidate_url, member, cached_pack.get('cache_key')
                    )
                    if _recent_cached_content_failure(
                        database, row['IssueID'], candidate_url, cache_key,
                    ):
                        continue
                    if _recent_cached_release_attempt(
                        database, row['IssueID'], candidate_url, cache_key,
                        retry_hours,
                        member.get('content_fingerprint') if member else None,
                    ):
                        continue
                    if not cache_key and _recent_measured_rejection(
                        database, row['IssueID'], candidate_url
                    ):
                        continue
            else:
                if _recent_measured_rejection(
                    database, row['IssueID'], candidate_url
                ):
                    continue
                if not recovery:
                    continue
        elif row['automation_status'] == 'cooldown':
            prior = database.selectone(
                'SELECT 1 FROM quality_upgrade_attempts WHERE IssueID=? '
                "AND RTRIM(candidate_url,'/')=? LIMIT 1",
                [str(row['IssueID']), candidate_url],
            ).fetchone()
            if not prior:
                continue
        eligible.append(row)
        if candidate_url:
            selected_urls.add(candidate_url)
        if len(eligible) >= max(1, int(limit)):
            break
    return eligible


def _known_source_upgrade(
    row, observed_variants=None, allow_ai_upscaled=False
):
    """Exclude pages known to offer only disallowed source variants.

    Discovery keeps these pages visible for manual comparison, but the
    automatic drain must agree with GetComics' source-quality gate. Upscaled
    releases are eligible only after the library opts in. Unknown or malformed
    observations remain eligible so their links can be inspected.
    """
    variants = []
    try:
        options = json.loads(row['candidate_options_json'] or '[]')
        variants = [str(option.get('variant') or '') for option in options]
    except (TypeError, ValueError, AttributeError):
        pass
    if not variants and row['candidate_variant']:
        variants = [str(row['candidate_variant'])]
    if not variants and observed_variants:
        variants = [str(variant) for variant in observed_variants if variant]
    variants = [variant for variant in variants if variant]
    if not variants:
        return True
    accepted = {'HD-Digital', 'normal'}
    if allow_ai_upscaled:
        accepted.add('HD-Upscaled')
    return any(variant in accepted for variant in variants)


def _native_recovery_available(database, issueid, candidate_url):
    """Bypass a stale failure only for a newly usable native TeraBox path."""
    latest = database.selectone(
        'SELECT state,reason,finished_at FROM quality_upgrade_attempts WHERE IssueID=? '
        "AND RTRIM(candidate_url,'/')=? ORDER BY id DESC LIMIT 1",
        [str(issueid), str(candidate_url).rstrip('/')],
    ).fetchone()
    if not latest or latest['state'] not in (
        'available', 'download_failed', 'not_available', 'paths_available',
        'paths_advertised', 'live_unhandled', 'temporary',
    ):
        return False
    failed_at = _parse_timestamp(latest['finished_at'])
    rows = database.select(
        'SELECT checked_at FROM quality_candidate_paths WHERE IssueID=? '
        'AND candidate_url=? AND link_type=? AND native_supported=1 '
        "AND availability_state='live' AND download_state='untried'",
        [str(issueid), str(candidate_url).rstrip('/'), 'GC-Terabox'],
    )
    # Sibling mirrors already known when an attempt exhausted are not new
    # recovery evidence.  Without this timestamp gate the same release can be
    # requeued on every refill while its stale untried sibling remains in the
    # path table.  A genuinely new/native path is recorded by a later probe.
    return any(
        failed_at is None
        or (
            _parse_timestamp(row['checked_at']) is not None
            and _parse_timestamp(row['checked_at']) > failed_at
        )
        for row in rows
    )


def active_upgrade_count(database=None):
    database = ensure_schema(database)
    row = database.selectone(
        "SELECT COUNT(DISTINCT IssueID) count FROM quality_upgrade_attempts "
        "WHERE state IN ('prepared','searching','snatched','validating')"
    ).fetchone()
    return int(row['count'] if row else 0)


def _primary_acquisition_backlog(database):
    """Count Wanted/Snatched library work that must outrank upgrades."""
    row = database.selectone(
        "SELECT SUM(pending) count FROM ("
        "SELECT COUNT(*) pending FROM issues "
        "WHERE Status IN ('Wanted','Snatched') UNION ALL "
        "SELECT COUNT(*) pending FROM annuals "
        "WHERE Status IN ('Wanted','Snatched') AND NOT Deleted)"
    ).fetchone()
    return int(row['count'] if row and row['count'] is not None else 0)


def drain(database=None, maintenance=False):
    """Continuously fill open upgrade slots without imposing a daily quota."""
    database = ensure_schema(database)
    _recover_shared_pack_attempts(database)
    config = settings(database)
    if not config['monitor_enabled'] or not config['auto_upgrade']:
        return {
            'status': 'disabled', 'active': 0, 'capacity': 0,
            'queued': [], 'remaining': 0,
        }
    primary_backlog = _primary_acquisition_backlog(database)
    if primary_backlog:
        active = active_upgrade_count(database)
        logger.info(
            '[QUALITY-UPGRADE] Deferring automatic drain while %s Wanted or '
            'Snatched primary acquisition(s) remain.', primary_backlog,
        )
        return {
            'status': 'primary_backlog', 'primary_backlog': primary_backlog,
            'active': active,
            'capacity': max(1, int(config['max_auto_upgrades'])),
            'queued': [], 'remaining': 0,
        }
    with _DRAIN_LOCK:
        active = active_upgrade_count(database)
        capacity = max(1, int(config['max_auto_upgrades']))
        observed_generation = quality_discovery.current_generation(database)
        rediscovered = None
        candidate_scan_skipped = False
        if active == 0 and quality_discovery.due(database):
            # A library row stores only its currently selected release page.
            # Input generations rotate that page once after a completed wave
            # or other material change; unchanged one-minute drains stay cheap.
            rediscovered = discover_candidates(database)
            candidates = automatic_candidates(database, 2000)
        elif (
            active == 0
            and not maintenance
            and quality_discovery.exhausted(database)
        ):
            candidates = []
            candidate_scan_skipped = True
        else:
            candidates = automatic_candidates(database, 2000)
        queued = []
        for row in candidates:
            open_slots = max(0, capacity - active)
            if not open_slots:
                break
            try:
                item = queue_upgrade(
                    row['IssueID'], database, batch_limit=open_slots
                )
            except ValueError as error:
                # A standalone archive can carry a ComicVine IssueID without
                # being mapped to a tracked Mylar issue. Keep it visible for
                # repair, but never let it abort every scheduled drain pass.
                database.action(
                    "UPDATE library_quality SET upgrade_action='repair_first',"
                    "automation_status='not_tracked',available_count=0,"
                    "candidate_title=NULL,candidate_url=NULL,"
                    "candidate_provider=NULL,candidate_variant=NULL,"
                    "candidate_bytes=NULL,candidate_options_json=NULL "
                    "WHERE IssueID=? AND present=1",
                    [str(row['IssueID'])],
                )
                item = {
                    'queued': False,
                    'reason': str(error),
                    'IssueID': str(row['IssueID']),
                }
                logger.warn(
                    '[QUALITY-UPGRADE] Skipping untracked archive identity '
                    'IssueID %s: %s', row['IssueID'], error,
                )
            queued.append(item)
            if item.get('queued'):
                active += max(1, int(item.get('queued_count', 1)))
        result = {
            'active': active,
            'capacity': capacity,
            'queued': queued,
            'remaining': max(0, len(candidates) - len(queued)),
        }
        if rediscovered is not None:
            result['rediscovered'] = rediscovered
        elif active == 0 and not candidates:
            result['rediscovery'] = {'status': 'fresh'}
        if candidate_scan_skipped:
            result['candidate_scan'] = {'status': 'exhausted'}
        elif active == 0:
            quality_discovery.mark_drained(database, observed_generation)
        if active == 0 and (
            maintenance or rediscovered is not None or bool(candidates)
        ):
            result['pack_cache_pruned'] = prune_cached_pack_extractions(
                database,
                keep_urls=[row['candidate_url'] for row in candidates],
            )
        elif active == 0:
            result['pack_cache_pruned'] = 0
        return result


def enqueue_monitor(force_scan=False, discover=True, auto=None):
    if not force_scan and discover and auto is None:
        try:
            database = db.DBConnection()
            latest = database.selectone(
                "SELECT finished_at FROM background_jobs WHERE "
                "job_type='quality_monitor' AND state='completed' "
                'ORDER BY finished_at DESC LIMIT 1'
            ).fetchone()
            finished = _parse_timestamp(
                latest['finished_at'] if latest else None
            )
            if (
                finished is not None
                and finished >= datetime.datetime.now(
                    datetime.timezone.utc
                ) - datetime.timedelta(hours=1)
            ):
                logger.info(
                    '[QUALITY-UPGRADE] Skipping scheduled quality monitor; '
                    'a monitor completed within the last hour.'
                )
                return False
        except Exception:
            # Minimal test and maintenance databases may not include the
            # durable job table. The reservation remains the final guard.
            pass
    suffix = datetime.datetime.now().strftime('%Y%m%d%H%M') if force_scan else 'scheduled'
    return job_manager.enqueue('quality-monitor:%s' % suffix, 'quality_monitor', {'force_scan': bool(force_scan), 'discover': bool(discover), 'auto': auto}, lease_seconds=43200, max_attempts=1)


def enqueue_drain():
    return job_manager.enqueue(
        'quality-drain:scheduled', 'quality_drain', {},
        lease_seconds=900, max_attempts=1,
    )


def _enqueue_drain_refill(database):
    """Refill a slot as soon as one upgrade reaches a terminal state."""
    try:
        if not settings(database)['auto_upgrade']:
            return False
        return job_manager.enqueue(
            'quality-drain:refill', 'quality_drain', {},
            lease_seconds=900, max_attempts=1, priority=1,
            database=database,
        )
    except Exception:
        # Minimal test/repair databases may not own the durable-jobs schema.
        # The one-minute scheduled drain remains the runtime fallback.
        return False


def snapshot(database=None, limit=1000):
    database = ensure_schema(database)
    counts = {row['quality_tier']: row['count'] for row in database.select('SELECT quality_tier,COUNT(*) count FROM library_quality WHERE present=1 GROUP BY quality_tier')}
    actions = {row['upgrade_action']: row['count'] for row in database.select('SELECT upgrade_action,COUNT(*) count FROM library_quality WHERE present=1 GROUP BY upgrade_action')}
    automation = {row['automation_status']: row['count'] for row in database.select("SELECT COALESCE(automation_status,'unknown') automation_status,COUNT(*) count FROM library_quality WHERE present=1 GROUP BY automation_status")}
    ownership = {row['ownership_status']: row['count'] for row in database.select('SELECT COALESCE(ownership_status,\'unknown\') ownership_status,COUNT(*) count FROM library_quality WHERE present=1 GROUP BY ownership_status')}
    comparisons = {row['local_comparison']: row['count'] for row in database.select('SELECT COALESCE(local_comparison,\'none\') local_comparison,COUNT(*) count FROM library_quality WHERE present=1 GROUP BY local_comparison')}
    rows = [dict(row) for row in database.select("SELECT * FROM library_quality WHERE present=1 AND upgrade_action IN ('repair_first','review_identity','review_copy','upgrade_first','upgrade_likely','compare_release') ORDER BY CASE upgrade_action WHEN 'repair_first' THEN 0 WHEN 'review_identity' THEN 1 WHEN 'review_copy' THEN 2 WHEN 'upgrade_first' THEN 3 WHEN 'upgrade_likely' THEN 4 ELSE 5 END,available_count DESC,median_short_edge ASC LIMIT ?", [int(limit)])]
    latest = database.selectone('SELECT * FROM quality_scan_runs ORDER BY id DESC LIMIT 1').fetchone()
    attempts = [dict(row) for row in database.select('SELECT * FROM quality_upgrade_attempts ORDER BY id DESC LIMIT 50')]
    attempt_states = {row['state']: row['count'] for row in database.select('SELECT state,COUNT(*) count FROM quality_upgrade_attempts GROUP BY state')}
    active_attempts = [dict(row) for row in database.select(
        "SELECT id,IssueID,state,candidate_provider,candidate_url,candidate_title,"
        "created_at FROM quality_upgrade_attempts WHERE state IN "
        "('prepared','searching','snatched','validating') ORDER BY id"
    )]
    paths = [dict(row) for row in database.select(
        'SELECT * FROM quality_candidate_paths ORDER BY checked_at DESC,id DESC'
    )]
    by_candidate = {}
    by_issue = {}
    path_counts = Counter()
    for path in paths:
        path['effective_state'] = _candidate_path_effective_state(path)
        path_counts[path['effective_state']] += 1
        by_candidate.setdefault(
            (str(path['IssueID']), str(path['candidate_url']).rstrip('/')),
            [],
        ).append(path)
        by_issue.setdefault(str(path['IssueID']), []).append(path)
    for row in rows:
        row['candidate_paths'] = by_candidate.get(
            (
                str(row.get('IssueID')),
                str(row.get('candidate_url') or '').rstrip('/'),
            ),
            [],
        )
    for attempt in attempts:
        attempt['candidate_paths'] = by_candidate.get(
            (
                str(attempt.get('IssueID')),
                str(attempt.get('candidate_url') or '').rstrip('/'),
            ),
            by_issue.get(str(attempt.get('IssueID')), []),
        )
    return {
        'settings': settings(database),
        'tier_counts': counts,
        'action_counts': actions,
        'automation_counts': automation,
        'ownership_counts': ownership,
        'local_comparison_counts': comparisons,
        'path_counts': dict(path_counts),
        'candidates': rows,
        'latest_scan': dict(latest) if latest else None,
        'attempts': attempts,
        'attempt_state_counts': attempt_states,
        'active_attempts': active_attempts,
        'generated_at': _now(),
    }
