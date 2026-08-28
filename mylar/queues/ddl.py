"""DDL queue worker functions."""

import datetime
import os
import re
import shutil
import threading
import time
import zipfile

import mylar
from remotezip import RemoteZip
from .. import logger, helpers
from mylar import db, getcomics, notifiers, provider_transport
from mylar.downloaders import mediafire, mega, pixeldrain, terabox


_DOWNLOAD_LOCKS = {}
_DOWNLOAD_LOCKS_GUARD = threading.Lock()
_STUCK_ALERTED = set()
_DEFAULT_THROTTLE_KEY = 'provider:getcomics'


def _record_quality_path(item, state, reason=None, database=None):
    """Persist one exact route outcome when this is a quality upgrade."""
    try:
        from mylar import quality
        quality.record_candidate_path_outcome(
            item.get('issueid'),
            item.get('link'),
            state,
            reason=reason,
            database=database,
        )
    except Exception as error:
        logger.warn(
            '[QUALITY-UPGRADE] Unable to record candidate path state: %s',
            error,
        )


def _extend_rate_limit_backoff(seconds, key=None):
    """Extend one provider host's cooldown and return its deadline."""
    return provider_transport.defer(key or _DEFAULT_THROTTLE_KEY, seconds)


def _wait_for_rate_limit_backoff(key=None):
    """Honor the selected provider host's shared request boundary."""
    return provider_transport.wait(key or _DEFAULT_THROTTLE_KEY)


def _rate_limit_backoff_remaining(key=None):
    return provider_transport.remaining(key or _DEFAULT_THROTTLE_KEY)


def _schedule_item_retry(queue, item, seconds):
    """Retry one host-limited item later without pausing healthy workers."""
    try:
        seconds = max(1, int(seconds))
    except (TypeError, ValueError):
        seconds = 120
    timer = threading.Timer(seconds, queue.put, args=(item,))
    timer.daemon = True
    timer.start()


def _item_throttle_key(item):
    return (
        item.get('_throttle_key')
        or item.get('link')
        or item.get('mainlink')
        or _DEFAULT_THROTTLE_KEY
    )


def _download_record_lock(record_id):
    """Return the process-local lock that serializes one ddl_info row."""
    with _DOWNLOAD_LOCKS_GUARD:
        return _DOWNLOAD_LOCKS.setdefault(str(record_id), threading.Lock())


def _record_getcomics_failure(failures, record_id, failure):
    """Record an exact failure, then fail over host-wide after one repeat.

    GetComics redirect tokens and lightly reformatted release metadata can
    change between page loads.  Exact identity gets one chance to preserve a
    distinct same-host candidate; a second failure proves that continuing on
    the host is unsafe and would otherwise create a tight retry loop.
    """
    bucket = failures.setdefault(record_id, [])
    bucket.append(failure)
    failed_type = getcomics.canonical_link_type(
        failure.get('link_type') if isinstance(failure, dict) else failure
    )
    same_host = sum(
        getcomics.canonical_link_type(
            item.get('link_type') if isinstance(item, dict) else item
        ) == failed_type
        for item in bucket
    )
    if same_host >= 2 and not any(
        not isinstance(item, dict)
        and getcomics.canonical_link_type(item) == failed_type
        for item in bucket
    ):
        bucket.append(failed_type)
    return bucket


def ddl_worker_count():
    """Return the bounded number of concurrent direct-download workers."""
    raw_count = os.environ.get('MYLAR_DDL_WORKERS', '1')
    try:
        worker_count = int(raw_count)
    except (TypeError, ValueError):
        logger.warn(
            '[DDL-QUEUE] Invalid MYLAR_DDL_WORKERS value %r; using 1 worker.',
            raw_count,
        )
        return 1
    return max(1, min(worker_count, 4))


def _row_value(row, key, default=None):
    try:
        value = row[key]
    except (KeyError, TypeError, IndexError):
        return default
    return default if value is None else value


def _persisted_comicinfo(myDB, item):
    """Rebuild the search context needed by a persisted DDL queue row."""
    comic = myDB.selectone(
        "SELECT * FROM comics WHERE ComicID=? AND ComicName != 'None'",
        [item['comicid']],
    ).fetchone()
    issue = myDB.selectone(
        'SELECT * FROM issues WHERE IssueID=?', [item['issueid']]
    ).fetchone()
    oneoff = False
    if issue is None:
        issue = myDB.selectone(
            'SELECT * FROM annuals WHERE IssueID=?', [item['issueid']]
        ).fetchone()
    if comic is None:
        oneoff = True

    issue_number = _row_value(issue, 'Issue_Number')
    if issue_number is None:
        issue_number = _row_value(issue, 'IssueNumber')
    comic_name = _row_value(comic, 'ComicName', item['series'])
    comic_year = _row_value(item, 'year')
    if issue is not None:
        issue_date = _row_value(issue, 'IssueDate')
        if issue_date not in (None, '0000-00-00'):
            comic_year = str(issue_date)[:4]
    booktype = _row_value(comic, 'Corrected_Type')
    if booktype is None:
        booktype = _row_value(comic, 'Type', 'Print')

    return ([{
        'ComicID': item['comicid'],
        'IssueID': item['issueid'],
        'ComicName': comic_name,
        'ComicYear': comic_year,
        'IssueNumber': issue_number,
        'booktype': booktype,
        'pack': bool(_row_value(item, 'pack', False)),
        'pack_numbers': _row_value(item, 'issues'),
        'pack_issuelist': None,
        'oneoff': oneoff,
        'nzbid': _row_value(item, 'mainlink'),
    }], oneoff)


def _persisted_queue_payload(myDB, item):
    comicinfo, oneoff = _persisted_comicinfo(myDB, item)
    is_pack = bool(_row_value(item, 'pack', False))
    resume = None
    if (
        _row_value(item, 'link_type') in ('GC-Main', 'GC-Mirror')
        and mylar.CONFIG.DDL_AUTORESUME is True
    ):
        filename = _row_value(item, 'filename')
        if filename:
            try:
                resume = os.path.getsize(
                    os.path.join(mylar.CONFIG.DDL_LOCATION, filename)
                )
            except OSError:
                pass

    return {
        'link': item['link'],
        'mainlink': item['mainlink'],
        'series': item['series'],
        'year': item['year'],
        'size': item['size'],
        'comicid': item['comicid'],
        'issueid': item['issueid'],
        'oneoff': oneoff,
        'id': item['id'],
        'link_type': item['link_type'],
        'filename': _row_value(
            item, 'filename', _row_value(item, 'tmp_filename')
        ),
        'comicinfo': comicinfo,
        'packinfo': {
            'pack': True,
            'pack_numbers': _row_value(item, 'issues'),
            'pack_issuelist': None,
            'persisted_verified': True,
        } if is_pack else None,
        'contained_item': _row_value(item, 'contained_item'),
        'remote_zip_member': _row_value(item, 'remote_zip_member'),
        'remote_zip_crc': _row_value(item, 'remote_zip_crc'),
        'remote_zip_member_size': _row_value(item, 'remote_zip_member_size'),
        'host_retry_count': _row_value(item, 'host_retry_count', 0),
        'site': item['site'],
        'remote_filesize': _row_value(item, 'remote_filesize', 0),
        'resume': resume,
    }


def recover_persisted_downloads(queue, pp_queue):
    """Restore interrupted DDL and post-processing work after startup."""
    myDB = db.DBConnection()
    interrupted = myDB.select(
        "SELECT * FROM ddl_info WHERE status IN ('Queued', 'Downloading') "
        "AND jd2_job_id IS NULL ORDER BY rowid"
    )
    recovered = 0
    for item in interrupted:
        if item['id'] in mylar.DDL_QUEUED:
            continue
        if item['status'] == 'Downloading':
            myDB.upsert('ddl_info', {'status': 'Queued'}, {'id': item['id']})
        payload = _persisted_queue_payload(myDB, item)
        mylar.DDL_QUEUED.append(item['id'])
        queue.put(payload)
        recovered += 1

    postprocess_recovered = 0
    completed = myDB.select(
        "SELECT d.* FROM ddl_info d JOIN issues i ON i.IssueID=d.issueid "
        "AND i.ComicID=d.comicid "
        "WHERE d.status='Completed' AND i.Status='Snatched' "
        "AND NOT EXISTS (SELECT 1 FROM ddl_info active WHERE "
        "active.issueid=d.issueid AND active.ID!=d.ID AND "
        "active.status IN ('Queued','Downloading')) "
        "UNION ALL "
        "SELECT d.* FROM ddl_info d JOIN annuals a ON a.IssueID=d.issueid "
        "AND a.ComicID=d.comicid "
        "WHERE d.status='Completed' AND a.Status='Snatched' "
        "AND NOT EXISTS (SELECT 1 FROM ddl_info active WHERE "
        "active.issueid=d.issueid AND active.ID!=d.ID AND "
        "active.status IN ('Queued','Downloading')) "
        "UNION "
        "SELECT d.* FROM ddl_info d WHERE d.status='Completed' AND EXISTS ("
        "SELECT 1 FROM quality_upgrade_attempts q WHERE q.IssueID=d.issueid "
        "AND q.state IN ('searching','snatched','validating') "
        "AND (RTRIM(COALESCE(d.mainlink,''),'/')="
        "RTRIM(COALESCE(q.candidate_url,''),'/') OR "
        "RTRIM(COALESCE(d.mainlink,''),'/')="
        "RTRIM(COALESCE(q.candidate_resolved_url,''),'/'))) "
        "AND NOT EXISTS (SELECT 1 FROM ddl_info active WHERE "
        "active.issueid=d.issueid AND active.ID!=d.ID AND "
        "active.status IN ('Queued','Downloading'))"
    )
    seen_paths = set()
    for item in completed:
        filenames = []
        for key in ('tmp_filename', 'filename'):
            filename = _row_value(item, key)
            if filename and filename not in filenames:
                if filename.lower().endswith('.zip'):
                    extracted = os.path.splitext(filename)[0]
                    if extracted not in filenames:
                        filenames.append(extracted)
                filenames.append(filename)
                # Post-processing removes Mylar's issue-id suffix before it
                # performs duplicate and metadata checks. If that later stage
                # is interrupted, ddl_info can still contain the suffixed
                # downloader name while only the clean file remains in cache.
                clean_filename = re.sub(
                    r'\[__[^]]+__\](?=\.[^.]+$)', '', filename
                )
                if clean_filename != filename and clean_filename not in filenames:
                    filenames.append(clean_filename)
        path = None
        for filename in filenames:
            candidate = os.path.join(mylar.CONFIG.DDL_LOCATION, filename)
            if os.path.isdir(candidate):
                path = candidate
                break
            if not os.path.isfile(candidate):
                continue
            if not candidate.lower().endswith('.zip'):
                path = candidate
                break

            extracted = os.path.splitext(candidate)[0]
            logger.info(
                '[DDL-STARTUP-RECOVERY] Extracting persisted ZIP pack to %s.',
                extracted,
            )
            try:
                with zipfile.ZipFile(candidate, 'r') as zip_file:
                    zip_file.extractall(extracted)
            except (OSError, zipfile.BadZipFile) as error:
                logger.warn(
                    '[DDL-STARTUP-RECOVERY] Unable to extract persisted ZIP '
                    'pack %s: %s',
                    candidate,
                    error,
                )
                continue
            try:
                os.remove(candidate)
            except OSError as error:
                logger.warn(
                    '[DDL-STARTUP-RECOVERY] Extracted %s but could not remove '
                    'the source ZIP: %s',
                    candidate,
                    error,
                )
            path = extracted
            break
        contained_item = _row_value(item, 'contained_item')
        path_key = (path, str(contained_item or ''))
        if path is None or path_key in seen_paths:
            continue
        seen_paths.add(path_key)
        filename = os.path.basename(path)
        quality_recovery = None
        if os.path.isdir(path):
            try:
                from mylar import quality
                quality_recovery = quality.recovered_pack_member(
                    path, item['issueid'], myDB
                )
            except Exception as error:
                logger.warn(
                    '[DDL-STARTUP-RECOVERY] Could not resolve an exact '
                    'quality pack member in %s: %s', path, error,
                )
        if quality_recovery and not quality_recovery['matched']:
            logger.info(
                '[DDL-STARTUP-RECOVERY] Skipping full traversal of %s: none '
                'of its %s archive members matches quality IssueID %s.',
                path, quality_recovery['archive_count'], item['issueid'],
            )
            quality.download_failed(
                item['issueid'],
                'startup recovery found no matching issue in the downloaded '
                'archive',
                myDB,
                reject_pack_content=True,
                download_id=item['id'],
                pack_path=path,
            )
            continue
        if quality_recovery and quality_recovery['matched']:
            filename = quality_recovery['nzb_name']
            path = quality_recovery['nzb_folder']
            contained_item = quality_recovery['contained_item']
            myDB.upsert(
                'ddl_info', {'contained_item': contained_item},
                {'ID': item['id']},
            )
            logger.info(
                '[DDL-STARTUP-RECOVERY] Resolved exact quality pack member: %s',
                contained_item,
            )
        elif contained_item and os.path.isdir(path):
            pack_root = os.path.realpath(path)
            exact_member = os.path.realpath(os.path.join(
                pack_root, str(contained_item)
            ))
            try:
                safely_contained = (
                    os.path.commonpath([pack_root, exact_member]) == pack_root
                )
            except ValueError:
                safely_contained = False
            if not safely_contained or not os.path.isfile(exact_member):
                logger.warn(
                    '[DDL-STARTUP-RECOVERY] Refusing missing or escaped cached '
                    'pack member for IssueID %s: %s',
                    item['issueid'], contained_item,
                )
                myDB.upsert(
                    'ddl_info', {'status': 'Failed'}, {'ID': item['id']}
                )
                for table in ('issues', 'annuals'):
                    try:
                        myDB.action(
                            "UPDATE %s SET Status='Wanted' WHERE IssueID=? "
                            "AND Status='Snatched'" % table,
                            [str(item['issueid'])],
                        )
                    except Exception:
                        pass
                continue
            filename = os.path.basename(exact_member)
            path = os.path.dirname(exact_member)
            logger.info(
                '[DDL-STARTUP-RECOVERY] Resolved exact cached pack member: %s',
                contained_item,
            )
        pp_queue.put({
            'nzb_name': filename,
            'nzb_folder': path,
            'failed': False,
            'issueid': item['issueid'],
            'comicid': item['comicid'],
            'apicall': True,
            'ddl': True,
            'download_info': {
                'provider': 'DDL',
                'id': item['id'],
                'series': item['series'],
                'contained_item': contained_item,
            },
        })
        postprocess_recovered += 1

    if recovered or postprocess_recovered:
        logger.info(
            '[DDL-STARTUP-RECOVERY] Restored %s download(s) and %s '
            'post-processing item(s).',
            recovered,
            postprocess_recovered,
        )
    return {
        'downloads': recovered,
        'postprocessing': postprocess_recovered,
    }


def _single_file_pack_matches_trigger(item, filename):
    """Reject a pack response that is visibly a different single issue."""
    try:
        if item['comicinfo'][0]['pack'] is not True:
            return True
        downloaded_issue = helpers.ddl_single_file_issue_number(filename)
        if downloaded_issue is None:
            return True
        try:
            requested_issue = helpers.issue_number_parser(
                item['comicinfo'][0]['IssueNumber']
            ).asInt
        except Exception:
            requested_issue = int(
                round(float(item['comicinfo'][0]['IssueNumber']) * 1000)
            )
        return downloaded_issue == requested_issue
    except (KeyError, TypeError, ValueError):
        return True


def _remove_cache_tree(path):
    """Remove an extracted provider directory only inside the DDL cache."""
    if not path or not os.path.isdir(path):
        return False
    cache = os.path.realpath(mylar.CONFIG.DDL_LOCATION)
    tree = os.path.realpath(path)
    try:
        inside_cache = os.path.commonpath([cache, tree]) == cache
    except ValueError:
        return False
    if not inside_cache or tree == cache:
        return False
    try:
        shutil.rmtree(tree)
    except OSError as error:
        logger.warn(
            '[DDL-CACHE] Unable to remove extracted collection %s: %s',
            tree,
            error,
        )
        return False
    return True


def _isolate_contained_collection_item(item, download):
    """Keep the one proven comic from a bounded multi-title collection.

    Newer FCBD pages offer explicit file lists but download each part as a
    ZIP.  Match the provider's contained-item label against archive filenames,
    require one best valid comic, move only that file to the cache root, and
    discard the rest before post-processing sees it.
    """
    label = item.get('contained_item')
    if not label or not download.get('success'):
        return download
    extracted = download.get('path')
    if not extracted or not os.path.isdir(extracted):
        return {
            'success': False,
            'filename': download.get('filename'),
            'path': None,
            'links_exhausted': True,
            'link_type_failure': item.get('link_type'),
        }

    requested = getcomics._collection_title_tokens(label)
    ranked = []
    for root, _, filenames in os.walk(extracted):
        for filename in filenames:
            if os.path.splitext(filename)[1].lower() not in (
                '.cbz', '.cbr', '.pdf', '.cb7'
            ):
                continue
            candidate = os.path.join(root, filename)
            if os.path.islink(candidate):
                continue
            tokens = getcomics._collection_title_tokens(filename)
            if requested and requested.issubset(tokens):
                ranked.append((len(tokens - requested), candidate))

    ranked.sort(key=lambda match: (match[0], match[1].lower()))
    best = []
    if ranked:
        best = [candidate for extra, candidate in ranked if extra == ranked[0][0]]
    if len(best) != 1:
        logger.warn(
            '[DDL-COLLECTION-SAFETY] Expected one extracted file matching %s '
            'but found %s. Refusing the archive.',
            label,
            len(best),
        )
        _remove_cache_tree(extracted)
        return {
            'success': False,
            'filename': download.get('filename'),
            'path': None,
            'links_exhausted': True,
            'link_type_failure': item.get('link_type'),
        }

    source = best[0]
    condition = helpers.check_file_condition(source)
    if not condition['status']:
        logger.warn(
            '[DDL-COLLECTION-SAFETY] Extracted item %s failed archive '
            'validation: %s.',
            source,
            condition['quality'],
        )
        _remove_cache_tree(extracted)
        return {
            'success': False,
            'filename': os.path.basename(source),
            'path': None,
            'links_exhausted': True,
            'link_type_failure': item.get('link_type'),
        }

    base, extension = os.path.splitext(os.path.basename(source))
    base = re.sub(r'\[__[^]]+__\]$', '', base)
    target_name = '%s[__%s__]%s' % (base, item['issueid'], extension)
    target = os.path.join(mylar.CONFIG.DDL_LOCATION, target_name)
    if os.path.isfile(target):
        existing = helpers.check_file_condition(target)
        if not existing['status']:
            os.remove(target)
        else:
            _remove_cache_tree(extracted)
            return {
                'success': True,
                'filename': target_name,
                'path': target,
            }
    elif os.path.exists(target):
        logger.warn(
            '[DDL-COLLECTION-SAFETY] Refusing to replace non-file cache '
            'target %s.',
            target,
        )
        _remove_cache_tree(extracted)
        return {
            'success': False,
            'filename': target_name,
            'path': None,
            'links_exhausted': True,
            'link_type_failure': item.get('link_type'),
        }
    shutil.move(source, target)
    _remove_cache_tree(extracted)
    logger.info(
        '[DDL-COLLECTION-SAFETY] Isolated %s from the bounded collection and '
        'discarded unrelated files.',
        target_name,
    )
    return {'success': True, 'filename': target_name, 'path': target}


def _download_remote_zip_member(item):
    """Fetch exactly one verified comic from a range-capable remote ZIP."""
    member = item.get('remote_zip_member')
    expected_crc = item.get('remote_zip_crc')
    expected_size = item.get('remote_zip_member_size')
    try:
        expected_crc = int(expected_crc)
        expected_size = int(expected_size)
    except (TypeError, ValueError):
        expected_crc = expected_size = 0
    if not member or not expected_crc or expected_size <= 0:
        logger.warn(
            '[DDL-REMOTE-ZIP] Queue item %s has incomplete member integrity '
            'metadata; refusing it.',
            item.get('id'),
        )
        return {
            'success': False,
            'filename': None,
            'path': None,
            'links_exhausted': True,
            'link_type_failure': 'GC-RemoteZip',
        }

    basename = member.replace('\\', '/').rsplit('/', 1)[-1]
    stem, extension = os.path.splitext(basename)
    if extension.lower() not in ('.cbz', '.cbr', '.cb7', '.pdf'):
        logger.warn(
            '[DDL-REMOTE-ZIP] Refusing non-comic member %s.', member
        )
        return {
            'success': False,
            'filename': basename,
            'path': None,
            'links_exhausted': True,
            'link_type_failure': 'GC-RemoteZip',
        }

    issue_scope = re.sub(r'[^a-zA-Z0-9_-]+', '', str(item['issueid']))
    target_name = '%s[__%s__]%s' % (stem, issue_scope, extension)
    target = os.path.join(mylar.CONFIG.DDL_LOCATION, target_name)
    temporary = '%s.remotezip-part' % target
    os.makedirs(mylar.CONFIG.DDL_LOCATION, exist_ok=True)

    if os.path.isfile(target):
        existing = helpers.check_file_condition(target)
        if os.path.getsize(target) == expected_size and existing['status']:
            logger.info(
                '[DDL-REMOTE-ZIP] Reusing validated exact member %s.', target
            )
            db.DBConnection().upsert(
                'ddl_info',
                {'filename': target_name, 'remote_filesize': expected_size},
                {'id': item['id']},
            )
            return {
                'success': True,
                'filename': target_name,
                'path': target,
            }
        try:
            os.remove(target)
        except OSError:
            pass
    elif os.path.exists(target):
        logger.warn(
            '[DDL-REMOTE-ZIP] Refusing non-file cache target %s.', target
        )
        return {
            'success': False,
            'filename': target_name,
            'path': None,
            'links_exhausted': True,
            'link_type_failure': 'GC-RemoteZip',
        }

    try:
        if os.path.exists(temporary):
            os.remove(temporary)
        for attempt in range(2):
            try:
                client = getcomics.GC()
                client.cookie_receipt()
                with RemoteZip(
                    item['link'],
                    session=client.session,
                    headers=client.headers,
                    timeout=(30, 60),
                ) as archive:
                    info = archive.getinfo(member)
                    if (
                        info.file_size != expected_size
                        or info.CRC != expected_crc
                    ):
                        raise ValueError(
                            'provider member changed (expected size/CRC '
                            '%s/%s, got %s/%s)'
                            % (
                                expected_size,
                                expected_crc,
                                info.file_size,
                                info.CRC,
                            )
                        )
                    with archive.open(info, 'r') as source, open(
                        temporary, 'wb'
                    ) as dest:
                        shutil.copyfileobj(source, dest, length=1024 * 1024)
                break
            except Exception as range_error:
                if (
                    attempt == 0
                    and "doesn't support range requests"
                    in str(range_error).lower()
                ):
                    logger.warn(
                        '[DDL-REMOTE-ZIP] Provider omitted range support for '
                        '%s; retrying once with a fresh session.', member,
                    )
                    continue
                raise
        if os.path.getsize(temporary) != expected_size:
            raise IOError(
                'incomplete member: expected %s bytes, received %s'
                % (expected_size, os.path.getsize(temporary))
            )
        os.replace(temporary, target)
        db.DBConnection().upsert(
            'ddl_info',
            {'filename': target_name, 'remote_filesize': expected_size},
            {'id': item['id']},
        )
        logger.info(
            '[DDL-REMOTE-ZIP] Extracted only %s (%s bytes) from the remote '
            'aggregate archive.',
            member,
            expected_size,
        )
        return {'success': True, 'filename': target_name, 'path': target}
    except Exception as error:
        logger.error(
            '[DDL-REMOTE-ZIP] Exact-member download failed for %s: %s',
            member,
            error,
        )
        try:
            os.remove(temporary)
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            logger.warn(
                '[DDL-REMOTE-ZIP] Unable to remove partial member %s: %s',
                temporary,
                cleanup_error,
            )
        result = {
            'success': False,
            'filename': target_name,
            'path': None,
            'link_type_failure': 'GC-RemoteZip',
        }
        message = str(error).lower()
        if any(
            marker in message
            for marker in (
                'read timed out',
                'network unreachable',
                'network is unreachable',
                'failed to establish a new connection',
                'max retries exceeded',
                "doesn't support range requests",
            )
        ):
            result.update({
                'transient': True,
                'retry_after': 30,
                'shared_cooldown': False,
                'host_retry_limit': 6,
            })
            logger.warn(
                '[DDL-REMOTE-ZIP] Preserving %s for a bounded host retry.',
                member,
            )
        else:
            result['links_exhausted'] = True
        return result


def _download_getcomics_item(item, remote_filesize=0):
    """Dispatch a GetComics item through its canonical host downloader.

    Keep this mapping in one place so every link type emitted by
    ``getcomics.parse_downloadresults`` has a tested downloader path. The
    underscore spelling is accepted for queue rows persisted by older builds,
    while current rows use the canonical hyphenated value.
    """
    link_type = getcomics.canonical_link_type(item['link_type'])

    if link_type == 'GC-RemoteZip':
        return _download_remote_zip_member(item)

    try:
        if link_type in ('GC-Main', 'GC-Mirror'):
            try:
                return getcomics.GC().downloadit(
                    item['id'],
                    item['link'],
                    item['mainlink'],
                    item['resume'],
                    item['issueid'],
                    remote_filesize,
                    link_type=link_type,
                )
            finally:
                # The legacy direct downloader owns this process-wide lock,
                # but setup failures can escape before its internal cleanup.
                # A stuck True value leaves a live worker permanently asleep
                # with persisted work still queued.  This dispatch is
                # synchronous, so releasing the lock on every exit is safe.
                mylar.DDL_LOCK = False
        if link_type == 'GC-Mega':
            return mega.MegaNZ().ddl_download(
                item['link'],
                None,
                item['id'],
                item['issueid'],
                link_type,
            )
        if link_type == 'GC-Media':
            return mediafire.MediaFire().ddl_download(
                item['link'], item['id'], item['issueid']
            )
        if link_type == 'GC-Pixel':
            link = item['link']
            exact_list_item = False
            if item.get('contained_item'):
                try:
                    client = getcomics.GC()
                    client.cookie_receipt()
                    redirect = client.session.get(
                        link,
                        verify=True,
                        headers=client.headers,
                        allow_redirects=False,
                        timeout=(30, 30),
                    )
                    try:
                        list_id = getcomics._pixeldrain_list_id(
                            redirect.headers.get('Location', '')
                        )
                    finally:
                        redirect.close()
                    if list_id:
                        listing = client.session.get(
                            'https://pixeldrain.com/api/list/%s' % list_id,
                            verify=True,
                            headers=client.headers,
                            timeout=(30, 30),
                        )
                        try:
                            listing.raise_for_status()
                            selected = getcomics._select_pixeldrain_list_file(
                                listing.json().get('files'),
                                item['contained_item'],
                                512 * 1024 * 1024,
                            )
                        finally:
                            listing.close()
                        if selected:
                            link = 'https://pixeldrain.com/api/file/%s' % (
                                selected['id'],
                            )
                            exact_list_item = True
                            logger.info(
                                '[DDL-PIXELDRAIN-LIST] Selected one exact '
                                'comic from the bounded provider list: %s.',
                                selected['name'],
                            )
                except Exception as error:
                    logger.warn(
                        '[DDL-PIXELDRAIN-LIST] Exact list resolution failed; '
                        'retaining normal mirror fallback: %s',
                        error,
                    )
            result = pixeldrain.PixelDrain().ddl_download(
                link, item['id'], item['issueid']
            )
            if exact_list_item and result.get('success'):
                result['exact_collection_item'] = True
            return result
        if link_type == 'GC-Terabox':
            return terabox.TeraBox().ddl_download(
                item['link'], item['id'], item['issueid']
            )
    except Exception as error:
        # A host resolver performs network I/O before every downloader reaches
        # its own streaming error handler.  Never let a transient DNS, TLS, or
        # redirect failure terminate a long-lived queue worker; report the
        # current host as failed so normal mirror rotation can take over.
        logger.error(
            '[DDL] %s downloader raised for queue item %s: %s',
            link_type,
            item['id'],
            error,
        )
        return {
            'success': False,
            'filename': None,
            'path': None,
            'link_type_failure': link_type,
        }

    logger.warn(
        '[DDL] Unsupported GetComics link type %s for queue item %s.',
        link_type,
        item['id'],
    )
    return {
        'success': False,
        'filename': None,
        'path': None,
        'link_type_failure': link_type,
    }


def ddl_downloader(queue):
    """Supervise a small pool of direct-download workers."""
    worker_count = ddl_worker_count()
    mylar.DDL_WORKER_COUNT = worker_count
    link_type_failure = {}
    if worker_count == 1:
        return _ddl_worker(queue, link_type_failure)

    logger.info('[DDL-QUEUE] Starting %s concurrent download workers.', worker_count)
    workers = []
    for worker_number in range(1, worker_count + 1):
        worker = threading.Thread(
            target=_ddl_worker,
            args=(queue, link_type_failure),
            name='DDL-QUEUE-%s' % worker_number,
        )
        worker.start()
        workers.append(worker)
    for worker in workers:
        worker.join()


def _ddl_worker(queue, link_type_failure):
    myDB = db.DBConnection()
    while True:
        if mylar.DDL_LOCK is True:
            time.sleep(5)

        elif mylar.DDL_LOCK is False and queue.qsize() >= 1:
            item = queue.get(True)

            if item == 'exit':
                logger.info('Cleaning up workers for shutdown')
                break

            record_lock = _download_record_lock(item['id'])
            record_lock.acquire()
            current = myDB.selectone(
                'SELECT status FROM ddl_info WHERE id=?', [item['id']]
            ).fetchone()
            if current is None or current['status'] not in (
                'Queued',
                'Downloading',
            ):
                if current is not None and current['status'] == 'Completed':
                    logger.info(
                        '[DDL-QUEUE] Skipping duplicate completed queue item: %s',
                        item['id'],
                    )
                else:
                    logger.info(
                        '[DDL-QUEUE] Skipping inactive queue item %s (status: %s)',
                        item['id'],
                        current['status'] if current is not None else 'missing',
                    )
                try:
                    mylar.DDL_QUEUED.remove(item['id'])
                except ValueError:
                    pass
                record_lock.release()
                continue

            if item['id'] not in mylar.DDL_QUEUED:
                mylar.DDL_QUEUED.append(item['id'])

            try:
                prior_failure = item['link_type_failure']
            except Exception:
                pass
            else:
                if not isinstance(prior_failure, dict):
                    prior_failure = getcomics.getcomics_candidate_failure(
                        prior_failure, item.get('link'), item
                    )
                _record_getcomics_failure(
                    link_type_failure, item['id'], prior_failure
                )

            throttle_key = _item_throttle_key(item)
            throttle_remaining = _rate_limit_backoff_remaining(throttle_key)
            if throttle_remaining > 0:
                myDB.upsert(
                    'ddl_info',
                    {
                        'status': 'Queued',
                        'updated_date': datetime.datetime.now().strftime(
                            '%Y-%m-%d %H:%M'
                        ),
                    },
                    {'id': item['id']},
                )
                _schedule_item_retry(
                    queue, item, max(1, int(throttle_remaining) + 1)
                )
                logger.info(
                    '[DDL-RATE-LIMIT] Deferred %s for %.1f seconds while %s '
                    'cools down; this worker remains available to other hosts.',
                    item['series'], throttle_remaining,
                    provider_transport.host_key(throttle_key),
                )
                record_lock.release()
                continue
            _wait_for_rate_limit_backoff(throttle_key)
            logger.info('Now loading request from DDL queue: %s' % item['series'])

            ctrlval = {'id':      item['id']}
            val = {'status':       'Downloading',
                   'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}
            myDB.upsert('ddl_info', val, ctrlval)

            if item['site'] == 'DDL(GetComics)':
                try:
                    remote_filesize = item['remote_filesize']
                except Exception:
                    try:
                        remote_filesize = helpers.human2bytes(re.sub('/s', '', item['size'][:-1]).strip())
                    except Exception:
                        remote_filesize = 0

                ddzstat = _download_getcomics_item(item, remote_filesize)

                if item.get('contained_item') and not ddzstat.get(
                    'exact_collection_item'
                ):
                    try:
                        ddzstat = _isolate_contained_collection_item(
                            item, ddzstat
                        )
                    except Exception as error:
                        logger.error(
                            '[DDL-COLLECTION-SAFETY] Unable to isolate %s '
                            'from queue item %s: %s',
                            item['contained_item'],
                            item['id'],
                            error,
                        )
                        _remove_cache_tree(ddzstat.get('path'))
                        ddzstat = {
                            'success': False,
                            'filename': ddzstat.get('filename'),
                            'path': None,
                            'links_exhausted': True,
                            'link_type_failure': item.get('link_type'),
                        }
                    if ddzstat.get('success'):
                        myDB.upsert(
                            'ddl_info',
                            {'filename': ddzstat.get('filename')},
                            ctrlval,
                        )

            elif item['site'] == 'DDL(External)':
                meganz = mega.MegaNZ()
                ddzstat = meganz.ddl_download(item['link'], item['filename'], item['id'], item['issueid'], item['link_type'])

            if (
                ddzstat.get('transient')
                and item['site'] == 'DDL(GetComics)'
                and not ddzstat.get('shared_cooldown', True)
            ):
                if ddzstat.get('resume') is not None:
                    item['resume'] = int(ddzstat['resume'])
                try:
                    retry_count = int(item.get('host_retry_count') or 0) + 1
                except (TypeError, ValueError):
                    retry_count = 1
                try:
                    retry_limit = max(
                        1, int(ddzstat.get('host_retry_limit') or 1)
                    )
                except (TypeError, ValueError):
                    retry_limit = 1
                item['host_retry_count'] = retry_count
                myDB.upsert(
                    'ddl_info',
                    {'host_retry_count': retry_count},
                    {'id': item['id']},
                )
                if retry_count > retry_limit:
                    ddzstat.pop('transient', None)
                    logger.warn(
                        '[DDL-HOST-LIMIT] Exhausted bounded retry for %s; '
                        'trying another mirror or release.',
                        item['series'],
                    )

            if ddzstat.get('transient'):
                retry_after = ddzstat.get('retry_after', 120)
                if ddzstat.get('throttle_key'):
                    item['_throttle_key'] = ddzstat['throttle_key']
                throttle_key = _item_throttle_key(item)
                _record_quality_path(
                    item,
                    'temporary',
                    reason='download route requested a retry in %s seconds'
                    % retry_after,
                    database=myDB,
                )
                myDB.upsert(
                    'ddl_info',
                    {
                        'status': 'Queued',
                        'updated_date': datetime.datetime.now().strftime(
                            '%Y-%m-%d %H:%M'
                        ),
                    },
                    {'id': item['id']},
                )
                if ddzstat.get('shared_cooldown', True):
                    _extend_rate_limit_backoff(retry_after, throttle_key)
                    _schedule_item_retry(queue, item, retry_after)
                    logger.warn(
                        '[DDL-RATE-LIMIT] Scheduled %s unchanged after a '
                        'shared %s-second cooldown for %s.',
                        item['series'], retry_after,
                        provider_transport.host_key(throttle_key),
                    )
                else:
                    _schedule_item_retry(queue, item, retry_after)
                    logger.warn(
                        '[DDL-HOST-LIMIT] Scheduled %s to retry in %s seconds; '
                        'other DDL hosts remain available.',
                        item['series'],
                        retry_after,
                    )
                record_lock.release()
                continue

            if ddzstat['success'] and ddzstat['filename'] is not None:
                filecondition = helpers.check_file_condition(ddzstat['path'])
                if not filecondition['status']:
                    logger.warn(f"CRC Check: File {ddzstat['path']} failed condition check ({filecondition['quality']}).  Marking as failed.")
                    _remove_failed_download_artifact(ddzstat.get('path'))
                    ddzstat['success'] = False
                    ddzstat['link_type_failure'] = item['link_type']

            if (
                ddzstat['success']
                and ddzstat['filename'] is not None
                and not _single_file_pack_matches_trigger(
                    item, ddzstat['filename']
                )
            ):
                logger.warn(
                    '[DDL-PACK-SAFETY] Downloaded file %s is visibly a '
                    'different issue from requested issue %s. Refusing to '
                    'post-process it as the watched series.',
                    ddzstat['filename'],
                    item['comicinfo'][0].get('IssueNumber'),
                )
                try:
                    os.remove(ddzstat['path'])
                except FileNotFoundError:
                    pass
                except OSError as e:
                    logger.warn(
                        '[DDL-PACK-SAFETY] Unable to remove rejected file %s: %s',
                        ddzstat['path'],
                        e,
                    )
                ddzstat['success'] = False
                ddzstat['links_exhausted'] = True
                ddzstat['link_type_failure'] = item['link_type']

            if ddzstat['success'] is True:
                _record_quality_path(
                    item,
                    'completed',
                    reason='archive downloaded successfully',
                    database=myDB,
                )
                tdnow = datetime.datetime.now()
                nval = {'status':  'Completed',
                        'updated_date': tdnow.strftime('%Y-%m-%d %H:%M')}
                myDB.upsert('ddl_info', nval, ctrlval)

            if all([ddzstat['success'] is True, mylar.CONFIG.POST_PROCESSING is True]):
                try:
                    if ddzstat['filename'] is None:
                        logger.info('%s successfully downloaded - now initiating post-processing for %s.' % (os.path.basename(ddzstat['path']), ddzstat['path']))
                        mylar.PP_QUEUE.put({'nzb_name':     os.path.basename(ddzstat['path']),
                                            'nzb_folder':   ddzstat['path'],
                                            'failed':       False,
                                            'issueid':      item['issueid'],
                                            'comicid':      item['comicid'],
                                            'apicall':      True,
                                            'ddl':          True,
                                            'download_info': {'provider': 'DDL', 'id': item['id']}})
                    else:
                        logger.info('%s successfully downloaded - now initiating post-processing for %s' % (ddzstat['filename'], ddzstat['path']))
                        mylar.PP_QUEUE.put({'nzb_name':     ddzstat['filename'],
                                            'nzb_folder':   ddzstat['path'],
                                            'failed':       False,
                                            'issueid':      item['issueid'],
                                            'comicid':      item['comicid'],
                                            'apicall':      True,
                                            'ddl':          True,
                                            'download_info': {'provider': 'DDL', 'id': item['id']}})
                except Exception as e:
                    logger.error('process error: %s [%s]' %(e, ddzstat))

                mylar.DDL_QUEUED.remove(item['id'])
                try:
                    link_type_failure.pop(item['id'])
                except KeyError:
                    pass

                try:
                    pck_cnt = 0
                    if item['comicinfo'][0]['pack'] is True:
                        logger.fdebug('[PACK DETECTION] Attempting to remove issueids from the pack dont-queue list')
                        for x,y in dict(mylar.PACK_ISSUEIDS_DONT_QUEUE).items():
                            if y == item['id']:
                                pck_cnt +=1
                                del mylar.PACK_ISSUEIDS_DONT_QUEUE[x]
                        logger.fdebug('Successfully removed %s issueids from pack queue list as download is completed.' % pck_cnt)
                except Exception:
                    pass

                ddl_cleanup(item['id'])

            elif all([ddzstat['success'] is True, mylar.CONFIG.POST_PROCESSING is False]):
                path = ddzstat['path']
                if ddzstat['filename'] is not None:
                    path = os.path.join(path, ddzstat['filename'])
                logger.info('File successfully downloaded. Post Processing is not enabled - item retained here: %s' % (path,))
                ddl_cleanup(item['id'])
            else:
                if item['site'] == 'DDL(GetComics)':
                    _record_quality_path(
                        item,
                        'failed',
                        reason=ddzstat.get(
                            'reason',
                            'download attempt failed for this exact route',
                        ),
                        database=myDB,
                    )
                    try:
                        ltf = ddzstat['links_exhausted']
                    except KeyError:
                        logger.info('[Status: %s] Failed to download item from %s : %s ' % (ddzstat['success'], item['link_type'], ddzstat))
                        failed_candidate = getcomics.getcomics_candidate_failure(
                            item['link_type'], item.get('link'), item
                        )
                        _record_getcomics_failure(
                            link_type_failure, item['id'], failed_candidate
                        )
                        logger.fdebug('[%s] link_type_failure: %s' % (item['id'], link_type_failure))
                        throttle_key = _item_throttle_key(item)
                        throttle_remaining = _rate_limit_backoff_remaining(
                            throttle_key
                        )
                        if throttle_remaining > 0:
                            myDB.upsert(
                                'ddl_info', {'status': 'Queued'}, ctrlval
                            )
                            _schedule_item_retry(
                                queue,
                                item,
                                max(1, int(throttle_remaining) + 1),
                            )
                            logger.warn(
                                '[DDL-RATE-LIMIT] A sibling worker entered '
                                'a host cooldown while %s failed. Deferred it '
                                'without parsing or exhausting links.', item['series'],
                            )
                        else:
                            ggc = getcomics.GC(comicid=item['comicid'], issueid=item['issueid'], oneoff=item['oneoff'])
                            retry_result = ggc.parse_downloadresults(
                                item['id'],
                                item['mainlink'],
                                item['comicinfo'],
                                item['packinfo'],
                                link_type_failure[item['id']],
                            )
                            if retry_result and retry_result.get('exact_member'):
                                _finalize_exact_member_handoff(
                                    myDB,
                                    item,
                                    ctrlval,
                                    link_type_failure,
                                )
                            elif retry_result and retry_result.get('transient'):
                                retry_after = retry_result.get(
                                    'retry_after', 120
                                )
                                throttle_key = (
                                    retry_result.get('throttle_key')
                                    or _item_throttle_key(item)
                                )
                                item['_throttle_key'] = throttle_key
                                _extend_rate_limit_backoff(
                                    retry_after, throttle_key
                                )
                                myDB.upsert(
                                    'ddl_info', {'status': 'Queued'}, ctrlval
                                )
                                _schedule_item_retry(
                                    queue, item, retry_after
                                )
                                logger.warn(
                                    '[DDL-RATE-LIMIT] Release-page retry for '
                                    '%s was throttled. Requeued unchanged.',
                                    item['series'],
                                )
                            elif (
                                retry_result
                                and retry_result.get('links_exhausted') is not None
                            ):
                                throttle_key = _item_throttle_key(item)
                                throttle_remaining = (
                                    _rate_limit_backoff_remaining(throttle_key)
                                )
                                if throttle_remaining > 0:
                                    myDB.upsert(
                                        'ddl_info',
                                        {'status': 'Queued'},
                                        ctrlval,
                                    )
                                    _schedule_item_retry(
                                        queue,
                                        item,
                                        max(1, int(throttle_remaining) + 1),
                                    )
                                else:
                                    _finalize_exhausted_getcomics(
                                        myDB,
                                        item,
                                        ctrlval,
                                        link_type_failure,
                                    )
                    else:
                        _finalize_exhausted_getcomics(
                            myDB,
                            item,
                            ctrlval,
                            link_type_failure,
                        )
                else:
                    logger.info('[Status: %s] Failed to download item from %s : %s ' % (ddzstat['success'], item['site'], ddzstat))
                    myDB.action('DELETE FROM ddl_info where id=?', [item['id']])
                    mylar.search.FailedMark(item['issueid'], item['comicid'], item['id'], ddzstat['filename'], item['site'])
            record_lock.release()
        else:
            time.sleep(5)


def _finalize_exact_member_handoff(myDB, item, ctrlval, link_type_failure):
    """Close a full-pack parent after retry routing queues an exact child."""
    myDB.upsert(
        'ddl_info',
        {
            'status': 'Superseded',
            'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
        },
        ctrlval,
    )
    link_type_failure.pop(item['id'], None)
    try:
        mylar.DDL_QUEUED.remove(item['id'])
    except ValueError:
        pass
    ddl_cleanup(item['id'])
    logger.info(
        '[DDL-REMOTE-ZIP] Closed superseded parent %s after handing '
        'IssueID %s to an exact-member child.',
        item['id'],
        item['issueid'],
    )


def _finalize_exhausted_getcomics(myDB, item, ctrlval, link_type_failure):
    """Return an exhausted GetComics item to a searchable state."""
    failures = link_type_failure.get(item['id'], [])
    logger.info(
        '[REDO] Exhausted all available links [%s] for issueid %s and was not '
        'able to download anything',
        failures,
        item['issueid'],
    )
    myDB.upsert(
        'ddl_info',
        {
            'status': 'Failed',
            'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
        },
        ctrlval,
    )
    from mylar import quality
    if quality.download_failed(
        item['issueid'], 'all download mirrors for the candidate failed', myDB
    ):
        link_type_failure.pop(item['id'], None)
        try:
            mylar.DDL_QUEUED.remove(item['id'])
        except ValueError:
            pass
        ddl_cleanup(item['id'])
        logger.info(
            '[QUALITY-UPGRADE] Restored IssueID %s after candidate mirrors failed.',
            item['issueid'],
        )
        return
    helpers.reverse_the_pack_snatch(
        item['id'],
        item['comicid'],
        trigger_issueid=item['issueid'],
    )
    link_type_failure.pop(item['id'], None)
    try:
        mylar.DDL_QUEUED.remove(item['id'])
    except ValueError:
        pass
    ddl_cleanup(item['id'])
    from mylar.queues import search as search_queue

    notifiers.notify_operational(
        'retrying',
        item.get('series'),
        year=item.get('year'),
        issue=(item.get('comicinfo') or [{}])[0].get('IssueNumber'),
        issueid=item.get('issueid'),
        provider='DDL / GetComics',
        detail='All mirrors for this release failed.',
        next_step='A fresh provider search has already been queued.',
    )
    search_queue.queue_next_wanted(
        item['comicid'],
        preferred_issueid=item['issueid'],
        reason='exhausted download mirrors',
    )


def audit_stuck_downloads(max_age_minutes=120):
    """Alert once when queued or snatched work has made no progress."""
    try:
        max_age_minutes = max(15, int(max_age_minutes))
    except (TypeError, ValueError):
        max_age_minutes = 120
    cutoff = (
        datetime.datetime.now() - datetime.timedelta(minutes=max_age_minutes)
    ).strftime('%Y-%m-%d %H:%M:%S')
    myDB = db.DBConnection()
    stale = list(
        myDB.select(
            """
            SELECT d.ID AS alert_id, d.issueid, d.series, d.year,
                   d.status, d.updated_date, i.Issue_Number
              FROM ddl_info d
              LEFT JOIN issues i ON i.IssueID=d.issueid
             WHERE d.status IN ('Queued', 'Downloading')
               AND datetime(d.updated_date) <= datetime(?)
            """,
            [cutoff],
        )
    )
    stale.extend(
        myDB.select(
            """
            SELECT 'orphan-issue-' || s.IssueID AS alert_id,
                   s.IssueID AS issueid,
                   s.ComicName AS series, c.ComicYear AS year,
                   'Snatched without an active download' AS status,
                   s.DateAdded AS updated_date, s.Issue_Number
              FROM snatched s
              JOIN issues i ON i.IssueID=s.IssueID
                           AND i.Status='Snatched'
              LEFT JOIN comics c ON c.ComicID=i.ComicID
             WHERE s.Status='Snatched'
               AND datetime(s.DateAdded) <= datetime(?)
               AND NOT EXISTS (
                   SELECT 1 FROM ddl_info d
                    WHERE d.issueid=s.IssueID
                      AND d.status IN ('Queued', 'Downloading')
               )
            """,
            [cutoff],
        )
    )
    stale.extend(
        myDB.select(
            """
            SELECT 'orphan-annual-' || s.IssueID AS alert_id,
                   s.IssueID AS issueid,
                   s.ComicName AS series, c.ComicYear AS year,
                   'Snatched annual without an active download' AS status,
                   s.DateAdded AS updated_date, s.Issue_Number
              FROM snatched s
              JOIN annuals a ON a.IssueID=s.IssueID
                            AND a.Status='Snatched'
                            AND NOT a.Deleted
              LEFT JOIN comics c ON c.ComicID=a.ComicID
             WHERE s.Status='Snatched'
               AND datetime(s.DateAdded) <= datetime(?)
               AND NOT EXISTS (
                   SELECT 1 FROM ddl_info d
                    WHERE d.issueid=s.IssueID
                      AND d.status IN ('Queued', 'Downloading')
               )
            """,
            [cutoff],
        )
    )

    current = set()
    for item in stale:
        key = str(item['alert_id'])
        current.add(key)
        if key in _STUCK_ALERTED:
            continue
        notifiers.notify_operational(
            'action',
            item['series'],
            year=item['year'],
            issue=item['Issue_Number'],
            issueid=item['issueid'],
            detail='%s has not advanced since %s'
            % (item['status'], item['updated_date']),
            next_step=(
                'No progress was recorded for %s minutes; inspect the live '
                'download and provider route.' % max_age_minutes
            ),
        )
        _STUCK_ALERTED.add(key)
    _STUCK_ALERTED.intersection_update(current)
    return len(stale)


def _remove_failed_download_artifact(path):
    """Remove a provider response that failed archive validation.

    Direct-download hosts can return a small HTML or JSON error body with a
    successful HTTP response.  Keeping that body under the expected comic
    filename wastes cache space and can confuse a later retry that uses a
    different host.
    """
    if not path or not os.path.isfile(path):
        return False
    try:
        os.remove(path)
    except OSError as e:
        logger.warn(
            '[DDL-CACHE] Unable to remove rejected download artifact %s: %s',
            path,
            e,
        )
        return False
    logger.info('[DDL-CACHE] Removed rejected download artifact: %s', path)
    return True


def ddl_cleanup(record_id):
    if getattr(mylar.CONFIG, 'KEEP_HTML_CACHE', False):
        logger.fdebug('[HTML-cleanup] KEEP_HTML_CACHE enabled; skipping removal for %s.', record_id)
        return

    tlnk = 'getcomics-%s.html' % record_id
    cache_path = os.path.join(mylar.CONFIG.CACHE_DIR, 'html_cache', tlnk)
    try:
        os.remove(cache_path)
    except FileNotFoundError:
        logger.fdebug('[HTML-cleanup] %s not found in html_cache. Nothing to remove.', tlnk)
    except Exception as e:
        logger.fdebug('[HTML-cleanup] Unable to remove %s from html_cache: %s. '
                      'Manual removal required or set `cleanup_cache=True` in the config.ini to '
                      'clean cache items on every startup. If this was a Retry - ignore this.',
                      tlnk, e)
