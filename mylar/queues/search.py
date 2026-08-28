"""Search queue worker."""

import datetime
import json
import threading
import time
from pathlib import Path

import mylar
from .. import db, job_manager, logger, helpers, notifiers


_DEFERRED_RETRIES = set()
_DEFERRED_RETRIES_LOCK = threading.Lock()
_BACKFILL_FAILURES = {}
_BACKFILL_LOCK = threading.Lock()
_ACTIVE_SERIES = set()
_ACTION_ALERTS = set()


def _search_job_key(item):
    issueid = item.get('issueid')
    if issueid not in (None, '', 'None'):
        return 'acquire:%s' % issueid
    return 'acquire:oneoff:%s:%s' % (
        item.get('comicid') or item.get('comicname') or 'unknown',
        item.get('issuenumber') or 'unknown',
    )


def enqueue_search(item, work_queue=None, database=None):
    """Reserve and enqueue one acquisition search, rejecting active duplicates."""
    supplied_queue = work_queue is not None
    work_queue = work_queue or mylar.SEARCH_QUEUE
    queued = dict(item)
    job_key = _search_job_key(queued)
    try:
        reservation = job_manager.reserve(
            job_key,
            'acquisition_search',
            payload=queued,
            lease_seconds=3600,
            database=database,
        )
    except Exception as error:
        # Startup migrations guarantee the table in production. Keeping this
        # fallback lets maintenance/test harnesses with minimal schemas work.
        logger.warn('[SEARCH-QUEUE] Durable reservation unavailable: %s', error)
        reservation = {'job_key': job_key, 'owner': None}
    if reservation is None:
        logger.info('[SEARCH-QUEUE] Active duplicate rejected for %s.', job_key)
        return False
    if reservation.get('owner') and (not supplied_queue or database is not None):
        dispatched = job_manager.dispatch(
            reservation['job_key'], reservation['owner'], database=database
        )
        if dispatched is None:
            logger.warn(
                '[SEARCH-QUEUE] Durable dispatch unavailable for %s; using '
                'the compatible in-memory handoff.',
                job_key,
            )
        else:
            reservation = dispatched
    queued['_job_key'] = reservation['job_key']
    queued['_job_owner'] = reservation['owner']
    work_queue.put(queued)
    return True


def _dispatch_persisted(job_key, work_queue=None, database=None):
    """Restore one due persisted acquisition job into the legacy worker."""
    work_queue = work_queue or mylar.SEARCH_QUEUE
    row = job_manager.get(job_key, database=database)
    if not row or row.get('state') != 'queued':
        return False
    try:
        payload = json.loads(row.get('payload') or '{}')
    except (TypeError, ValueError):
        payload = {}
    dispatched = job_manager.dispatch(job_key, database=database)
    if not dispatched:
        return False
    payload['_job_key'] = job_key
    payload['_job_owner'] = dispatched['owner']
    work_queue.put(payload)
    return True


def resume_search_jobs(work_queue=None, database=None, now=None):
    """Rehydrate queued acquisition searches, including delayed retries."""
    work_queue = work_queue or mylar.SEARCH_QUEUE
    database = database or db.DBConnection()
    current = now or datetime.datetime.now(datetime.timezone.utc)
    rows = database.select(
        "SELECT job_key, available_at FROM background_jobs "
        "WHERE job_type='acquisition_search' AND state='queued' "
        "ORDER BY requested_at ASC"
    )
    resumed = 0
    for row in rows:
        delay = 0
        if row['available_at']:
            try:
                available = datetime.datetime.fromisoformat(
                    str(row['available_at']).replace('Z', '+00:00')
                )
                if available.tzinfo is None:
                    available = available.replace(tzinfo=datetime.timezone.utc)
                delay = max(0, (available - current).total_seconds())
            except (TypeError, ValueError):
                delay = 0
        if delay <= 0:
            resumed += int(
                _dispatch_persisted(row['job_key'], work_queue, database)
            )
            continue
        timer = threading.Timer(
            delay,
            lambda key=row['job_key']: _dispatch_persisted(
                key, work_queue, database
            ),
        )
        timer.daemon = True
        timer.start()
        resumed += 1
    return resumed


def resume_due_search_jobs(work_queue=None, database=None, now=None, limit=100):
    """Dispatch only acquisition jobs whose durable retry boundary is due.

    The periodic queue reconciler uses this path instead of creating a new
    timer for every future retry on each pass.  ``dispatch`` remains the final
    ownership gate, so concurrent scheduler runs cannot hand off one job twice.
    """
    work_queue = work_queue or mylar.SEARCH_QUEUE
    database = database or db.DBConnection()
    current = now or datetime.datetime.now(datetime.timezone.utc)
    stamp = current.isoformat()
    rows = database.select(
        "SELECT job_key FROM background_jobs "
        "WHERE job_type='acquisition_search' AND state='queued' "
        "AND (available_at IS NULL OR available_at<=?) "
        "ORDER BY priority DESC, requested_at ASC LIMIT ?",
        [stamp, max(1, min(1000, int(limit)))],
    )
    return sum(
        int(_dispatch_persisted(row['job_key'], work_queue, database))
        for row in rows
    )


def _start_search_job(item):
    if not item.get('_job_owner'):
        return True
    return job_manager.start(item['_job_key'], item['_job_owner'])


def _finish_search_job(item, result=None, error=None):
    if not item.get('_job_owner'):
        return True
    return job_manager.finish(
        item['_job_key'], item['_job_owner'], result=result, error=error
    )


def _result_found(result):
    """Normalize legacy manual-list and ordinary search result shapes."""
    return bool(isinstance(result, dict) and result.get('status'))


def _result_exact_member(result):
    """Return whether a successful search queued one proven remote member."""
    if not _result_found(result):
        return False
    info = result.get('info')
    return bool(isinstance(info, dict) and info.get('exact_member'))


def _notify_action_needed(item, detail):
    """Send one action alert per issue during the current process run."""
    issueid = str(item.get('issueid'))
    if issueid in _ACTION_ALERTS:
        return False
    _ACTION_ALERTS.add(issueid)
    return notifiers.notify_operational(
        'action',
        item.get('comicname'),
        year=item.get('seriesyear'),
        issue=item.get('issuenumber'),
        issueid=issueid,
        detail=detail,
        next_step=(
            'The issue remains Wanted while Mylar continues with other work; '
            'inspect its current provider routes.'
        ),
    )


def _queue_contains_series(work_queue, comicid):
    """Return whether a queue already contains work for one watched series."""
    mutex = getattr(work_queue, 'mutex', None)
    queued = getattr(work_queue, 'queue', None)
    if mutex is None or queued is None:
        return False
    with mutex:
        return any(
            isinstance(item, dict) and str(item.get('comicid')) == str(comicid)
            for item in queued
        )


def _valid_issue_date(issue):
    """Return the oldest usable publication date for backfill ordering."""
    for field in ('ReleaseDate', 'IssueDate', 'DigitalDate'):
        try:
            value = issue[field]
        except (KeyError, IndexError, TypeError):
            continue
        if value not in (None, '', '0000-00-00'):
            return str(value)
    return None


def queue_next_wanted(
    comicid,
    exclude_issueids=None,
    reason='completion',
    preferred_issueid=None,
    allow_active_exact_members=False,
):
    """Queue the next viable Wanted issue for a bounded DDL backfill.

    Pack-enabled scheduler scans intentionally seed only one issue per series.
    Continue that series after a successful import or terminal provider failure,
    while avoiding overlapping whole-pack downloads, post-processing, and
    repeated failures within the same process run. Proven remote members may be
    pipelined because each has independent identity and integrity metadata.
    """
    if comicid in (None, '', 'None'):
        return None

    comicid = str(comicid)
    excluded = {str(issueid) for issueid in (exclude_issueids or ()) if issueid}
    with _BACKFILL_LOCK:
        failures = _BACKFILL_FAILURES.setdefault(comicid, set())
        failures.update(excluded)
        attempted = set(failures)
        if comicid in _ACTIVE_SERIES:
            return None

    myDB = db.DBConnection()
    comic = myDB.selectone(
        "SELECT * FROM comics WHERE ComicID=? AND ComicName != 'None'",
        [comicid],
    ).fetchone()
    if comic is None:
        return None

    allow_packs = bool(getattr(mylar.CONFIG, 'ALLOW_PACKS', False))
    try:
        allow_packs = allow_packs or str(comic['AllowPacks']) == '1'
    except (KeyError, IndexError, TypeError):
        pass
    if not allow_packs:
        return None

    active_query = (
        "SELECT ID FROM ddl_info WHERE comicid=? "
        "AND status IN ('Queued', 'Downloading')"
    )
    if allow_active_exact_members:
        active_query += " AND COALESCE(link_type, '') != 'GC-RemoteZip'"
    active_download = myDB.selectone(
        active_query + " LIMIT 1", [comicid]
    ).fetchone()
    if active_download is not None:
        return None
    if _queue_contains_series(mylar.SEARCH_QUEUE, comicid):
        return None
    if _queue_contains_series(mylar.PP_QUEUE, comicid):
        return None

    candidates = []
    for issue in myDB.select(
        "SELECT * FROM issues WHERE ComicID=? AND Status='Wanted'",
        [comicid],
    ):
        issueid = str(issue['IssueID'])
        issue_date = _valid_issue_date(issue)
        if issueid in attempted or issue_date is None:
            continue
        try:
            issue_order = int(issue['Int_IssueNumber'])
        except (KeyError, IndexError, TypeError, ValueError):
            issue_order = 0
        candidates.append((issue_date, issue_order, issue))

    if not candidates:
        wanted = myDB.selectone(
            "SELECT COUNT(*) AS count FROM issues "
            "WHERE ComicID=? AND Status='Wanted'",
            [comicid],
        ).fetchone()
        wanted_count = wanted['count'] if wanted is not None else 0
        if wanted_count:
            logger.info(
                '[DDL-BACKFILL] Completed this provider pass for %s; %s '
                'Wanted issue(s) remain unavailable or have invalid dates.',
                comic['ComicName'],
                wanted_count,
            )
        return None

    preferred = [
        candidate
        for candidate in candidates
        if str(candidate[2]['IssueID']) == str(preferred_issueid)
    ]
    if preferred:
        _, _, issue = preferred[0]
    else:
        _, _, issue = min(candidates, key=lambda candidate: candidate[:2])
    issueid = str(issue['IssueID'])
    with _BACKFILL_LOCK:
        if comicid in _ACTIVE_SERIES:
            return None
        _ACTIVE_SERIES.add(comicid)

    booktype = comic['Type']
    try:
        if comic['Corrected_Type'] not in (None, '', comic['Type']):
            booktype = comic['Corrected_Type']
    except (KeyError, IndexError, TypeError):
        pass
    issue_number = mylar.search._issue_search_number(issue)
    enqueue_search(
        {
            'comicname': comic['ComicName'],
            'seriesyear': comic['ComicYear'],
            'issuenumber': issue_number,
            'issueid': issueid,
            'comicid': comicid,
            'booktype': booktype,
            'auto_backfill': True,
            'allow_packs': True,
        }
    )
    logger.info(
        '[DDL-BACKFILL] Queued next Wanted issue for %s after %s: #%s',
        comic['ComicName'],
        reason,
        issue_number,
    )
    return issueid


def resume_exact_member_backfills(database=None):
    """Resume pipelined searches behind durable exact-member downloads."""
    database = database or db.DBConnection()
    resumed = 0
    for row in database.select(
        "SELECT DISTINCT comicid FROM ddl_info "
        "WHERE link_type='GC-RemoteZip' "
        "AND status IN ('Queued', 'Downloading')"
    ):
        resumed += int(
            queue_next_wanted(
                row['comicid'],
                reason='startup exact-member pipeline',
                allow_active_exact_members=True,
            )
            is not None
        )
    return resumed


def _defer_transient_retry(queue, item, retry_after):
    """Requeue one transient search later without blocking the search worker."""
    key = (item.get('comicid'), item.get('issueid'))
    with _DEFERRED_RETRIES_LOCK:
        if key in _DEFERRED_RETRIES:
            return False
        _DEFERRED_RETRIES.add(key)

    def retry():
        with _DEFERRED_RETRIES_LOCK:
            _DEFERRED_RETRIES.discard(key)
        if item.get('_job_owner'):
            _dispatch_persisted(item['_job_key'], queue)
        else:
            queue.put(dict(item))

    try:
        delay = max(1, int(retry_after))
    except (TypeError, ValueError):
        delay = 120
    timer = threading.Timer(delay, retry)
    timer.daemon = True
    if item.get('_job_owner'):
        deferred = job_manager.defer(
            item['_job_key'],
            item['_job_owner'],
            {'retry_after': delay, 'reason': 'transient provider failure'},
            delay_seconds=delay,
        )
        if not deferred:
            with _DEFERRED_RETRIES_LOCK:
                _DEFERRED_RETRIES.discard(key)
            return False
    timer.start()
    logger.warn(
        '[SEARCH-QUEUE] Deferring IssueID %s for %s seconds after a transient '
        'provider failure.',
        item.get('issueid'),
        delay,
    )
    return True


def _release_backfill_series(item):
    if not item.get('auto_backfill'):
        return
    with _BACKFILL_LOCK:
        _ACTIVE_SERIES.discard(str(item.get('comicid')))


def _activate_backfill_series(item):
    if not item.get('auto_backfill'):
        return
    with _BACKFILL_LOCK:
        _ACTIVE_SERIES.add(str(item.get('comicid')))


def search_queue(queue):
    while True:
        if mylar.SEARCHLOCK is True:
            time.sleep(5)

        elif mylar.SEARCHLOCK is False and queue.qsize() >= 1:
            item = queue.get(True)
            if item == 'exit':
                logger.info('[SEARCH-QUEUE] Cleaning up workers for shutdown')
                break

            if not _start_search_job(item):
                logger.info(
                    '[SEARCH-QUEUE] Discarding work without a valid lease: %s',
                    item.get('_job_key'),
                )
                _release_backfill_series(item)
                continue

            _activate_backfill_series(item)

            gumbo_line = True
            if item['issueid'] in mylar.PACK_ISSUEIDS_DONT_QUEUE:
                if mylar.PACK_ISSUEIDS_DONT_QUEUE[item['issueid']] in mylar.DDL_QUEUED:
                    logger.fdebug('[SEARCH-QUEUE-PACK-DETECTION] %s already queued to download via pack...Ignoring' % item['issueid'])
                    gumbo_line = False

            if gumbo_line:
                logger.fdebug('[SEARCH-QUEUE] Now loading item from search queue: %s' % item)
                if mylar.SEARCHLOCK is False:
                    arcid = None
                    comicid = item['comicid']
                    issueid = item['issueid']
                    if issueid is not None and '_' in issueid:
                        arcid = issueid
                        comicid = None
                        issueid = None
                    mofo = mylar.filers.FileHandlers(ComicID=comicid, IssueID=issueid, arcID=arcid)
                    local_check = {'status': False}
                    if not item.get('upgrade_search'):
                        local_check = mofo.walk_the_walk()

                    if local_check['status']:
                        fullpath = Path(local_check['filepath']) / local_check['filename']
                        filecondition = helpers.check_file_condition(fullpath)
                        if not filecondition['status']:
                            logger.warn(f"CRC Check: File {fullpath} failed condition check ({filecondition['quality']}).  Ignoring.")
                            local_check['status'] = False

                    cached_member = None
                    if (
                        local_check['status'] is not True
                        and not item.get('upgrade_search')
                    ):
                        try:
                            from mylar import quality
                            cached_member = quality.queue_cached_wanted_member(
                                item['issueid'], item['comicid']
                            )
                        except Exception:
                            logger.exception(
                                '[PACK-CACHE-INGEST] Cache lookup failed for '
                                'IssueID %s; continuing to provider search.',
                                item['issueid'],
                            )

                    if cached_member is not None:
                        _release_backfill_series(item)
                        _finish_search_job(
                            item,
                            {
                                'status': 'cached-pack-member-queued',
                                'download_id': cached_member['download_id'],
                            },
                        )
                    elif local_check['status'] is True:
                        mylar.PP_QUEUE.put({
                            'nzb_name':     local_check['filename'],
                            'nzb_folder':   local_check['filepath'],
                            'failed':       False,
                            'issueid':      item['issueid'],
                            'comicid':      item['comicid'],
                            'apicall':      True,
                            'ddl':          False,
                            'download_info': None,
                        })
                        _release_backfill_series(item)
                        _finish_search_job(
                            item,
                            {'status': 'local-file-postprocess-queued'},
                        )
                    else:
                        try:
                            manual = False if item.get('upgrade_search') else item['manual']
                        except Exception:
                            manual = False
                        try:
                            result = mylar.search.searchforissue(
                                item['issueid'], manual=manual,
                                upgrade=bool(item.get('upgrade_search')),
                                allow_packs=item.get('allow_packs'),
                            )
                        except mylar.search.TransientSearchError as error:
                            _defer_transient_retry(
                                queue,
                                item,
                                error.retry_after,
                            )
                        except Exception:
                            if item.get('upgrade_search'):
                                from mylar import quality
                                quality.search_finished(item['issueid'], False)
                            _release_backfill_series(item)
                            logger.exception(
                                '[SEARCH-QUEUE] Search failed for IssueID %s; '
                                'continuing with the remaining queue.',
                                item['issueid'],
                            )
                            if item.get('auto_backfill'):
                                _notify_action_needed(
                                    item,
                                    'provider search crashed; issue remains Wanted',
                                )
                                queue_next_wanted(
                                    item['comicid'],
                                    exclude_issueids=[item['issueid']],
                                    reason='search error',
                                    allow_active_exact_members=True,
                                )
                            _finish_search_job(item, error='provider search crashed')
                        else:
                            if item.get('upgrade_search'):
                                from mylar import quality
                                quality.search_finished(
                                    item['issueid'],
                                    _result_found(result),
                                )
                            _release_backfill_series(item)
                            if item.get('auto_backfill'):
                                if _result_exact_member(result):
                                    queue_next_wanted(
                                        item['comicid'],
                                        reason='exact-member discovery',
                                        allow_active_exact_members=True,
                                    )
                                elif not _result_found(result):
                                    _notify_action_needed(
                                        item,
                                        'all current provider results were exhausted; issue remains Wanted',
                                    )
                                    queue_next_wanted(
                                        item['comicid'],
                                        exclude_issueids=[item['issueid']],
                                        reason='provider miss',
                                        allow_active_exact_members=True,
                                    )
                            _finish_search_job(
                                item,
                                {
                                    'status': 'found'
                                    if _result_found(result)
                                    else 'provider-exhausted'
                                },
                            )
                    time.sleep(5)
            else:
                _release_backfill_series(item)
                _finish_search_job(item, {'status': 'superseded-by-pack'})

            if mylar.SEARCHLOCK is True:
                logger.fdebug('[SEARCH-QUEUE] Another item is currently being searched....')
                time.sleep(15)
        else:
            time.sleep(5)
