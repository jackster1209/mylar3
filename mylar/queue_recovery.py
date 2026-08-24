"""Conservative self-healing for durable acquisition state."""

import datetime
import re

from mylar import acquisition_trace, db, job_manager


ACTIVE_DDL = ('Queued', 'Downloading', 'Processing', 'Post-Processing')
BLOCKING_DDL = ACTIVE_DDL + ('Completed',)
ACTIVE_JOBS = ('queued', 'dispatched', 'running')


def _timestamp(value=None):
    return (value or datetime.datetime.now(datetime.timezone.utc)).isoformat()


def _local_datetime(value):
    """Return an aware instant in the process-local wall-clock timezone."""
    return value.astimezone()


def _columns(database, table):
    try:
        return {row[1] for row in database.select('PRAGMA table_info(%s)' % table)}
    except Exception:
        return set()


def _marks(values):
    return ','.join('?' for _ in values)


def _pack_issue_bounds(value):
    numbers = re.findall(r'(?<!\d)(\d+(?:\.\d+)?)(?!\d)', str(value or ''))
    if len(numbers) < 2:
        return None
    try:
        return tuple(int(round(float(number) * 1000)) for number in numbers[:2])
    except (TypeError, ValueError):
        return None


def _primary_issue_number(value):
    match = re.match(r'^\s*#?(\d+(?:\.\d+)?)', str(value or ''))
    if match is None:
        return None
    try:
        return int(round(float(match.group(1)) * 1000))
    except (TypeError, ValueError):
        return None


def _active_pack_ranges(database):
    columns = _columns(database, 'ddl_info')
    if not {'comicid', 'pack', 'issues', 'status'}.issubset(columns):
        return {}
    active = database.select(
        "SELECT comicid,issues FROM ddl_info WHERE pack=1 "
        "AND status IN (%s)" % _marks(BLOCKING_DDL),
        list(BLOCKING_DDL),
    )
    ranges = {}
    for row in active:
        bounds = _pack_issue_bounds(row['issues'])
        if bounds is not None:
            ranges.setdefault(str(row['comicid']), []).append(bounds)
    return ranges


def _stranded_snatched(database, boundary, local_boundary=None):
    """Return aged DDL snatches with no current owner or active transfer."""
    snatched_columns = _columns(database, 'snatched')
    provider_guard = (
        " AND COALESCE(s.Provider,'') LIKE 'DDL%'"
        if 'Provider' in snatched_columns else ''
    )
    if 'DateAdded' in snatched_columns:
        age_guard = (
            " AND ((instr(s.DateAdded,'T')>0 AND "
            "datetime(s.DateAdded)<datetime(?)) OR "
            "(instr(s.DateAdded,'T')=0 AND "
            "datetime(s.DateAdded)<datetime(?)))"
        )
        args = [boundary, local_boundary or boundary]
    else:
        age_guard = ''
        args = []
    rows = database.select(
        """
        SELECT s.IssueID, MAX(s.ComicID) AS ComicID,
               MAX(s.ComicName) AS ComicName,
               MAX(s.Issue_Number) AS Issue_Number,
               MAX(s.DateAdded) AS DateAdded
          FROM snatched s
         WHERE s.Status='Snatched'
           %s
           %s
           AND (
               EXISTS (SELECT 1 FROM issues i WHERE i.IssueID=s.IssueID AND i.Status='Snatched')
               OR EXISTS (SELECT 1 FROM annuals a WHERE a.IssueID=s.IssueID AND a.Status='Snatched' AND NOT a.Deleted)
           )
           AND NOT EXISTS (
               SELECT 1 FROM ddl_info d
                WHERE d.issueid=s.IssueID AND d.status IN (%s)
           )
           AND NOT EXISTS (
               SELECT 1 FROM background_jobs j
                WHERE j.state IN (%s) AND j.job_key='acquire:' || s.IssueID
           )
         GROUP BY s.IssueID
        """ % (
            provider_guard,
            age_guard,
            _marks(BLOCKING_DDL),
            _marks(ACTIVE_JOBS),
        ),
        args + list(BLOCKING_DDL) + list(ACTIVE_JOBS),
    )
    pack_ranges = _active_pack_ranges(database)
    if not pack_ranges:
        return rows
    protected = []
    for row in rows:
        comic_ranges = pack_ranges.get(str(row['ComicID']), [])
        if not comic_ranges:
            protected.append(row)
            continue
        primary = database.selectone(
            'SELECT Issue_Number FROM issues WHERE IssueID=?',
            [row['IssueID']],
        ).fetchone()
        if primary is None:
            protected.append(row)
            continue
        issue_number = _primary_issue_number(primary['Issue_Number'])
        if issue_number is None:
            protected.append(row)
            continue
        if not any(low <= issue_number <= high for low, high in comic_ranges):
            protected.append(row)
    return protected


def _issue_context(database, issueid):
    issue = database.selectone(
        'SELECT * FROM issues WHERE IssueID=?', [issueid]
    ).fetchone()
    table = 'issues'
    if issue is None:
        issue = database.selectone(
            'SELECT * FROM annuals WHERE IssueID=? AND NOT Deleted', [issueid]
        ).fetchone()
        table = 'annuals'
    if issue is None:
        return None
    try:
        comicid = issue['ComicID']
    except (KeyError, IndexError, TypeError):
        return None
    try:
        comic = database.selectone(
            "SELECT * FROM comics WHERE ComicID=? AND ComicName != 'None'",
            [comicid],
        ).fetchone()
    except Exception:
        return None
    if comic is None:
        return None
    booktype = comic['Type']
    try:
        if comic['Corrected_Type'] not in (None, '', comic['Type']):
            booktype = comic['Corrected_Type']
    except (KeyError, IndexError, TypeError):
        pass
    return {
        'table': table,
        'payload': {
            'comicname': comic['ComicName'],
            'seriesyear': comic['ComicYear'],
            'issuenumber': issue['Issue_Number'],
            'issueid': str(issue['IssueID']),
            'comicid': str(comicid),
            'booktype': booktype,
            'self_healed': True,
        },
    }


def _still_unowned_sql(table):
    deleted = ' AND NOT Deleted' if table == 'annuals' else ''
    return (
        "UPDATE %s SET Status='Wanted' WHERE IssueID=? AND Status='Snatched'%s "
        "AND NOT EXISTS (SELECT 1 FROM ddl_info d WHERE d.issueid=? "
        "AND d.status IN (%s)) "
        "AND NOT EXISTS (SELECT 1 FROM background_jobs j WHERE "
        "j.job_key=? AND j.state IN (%s))"
    ) % (table, deleted, _marks(BLOCKING_DDL), _marks(ACTIVE_JOBS))


def _heal_stranded(database, rows, work_queue=None):
    """Restore only provably unowned DDL snatches and queue a fresh search."""
    from mylar.queues import search as search_queue

    healed = []
    snatched_columns = _columns(database, 'snatched')
    for row in rows:
        issueid = str(row['IssueID'])
        context = _issue_context(database, issueid)
        if context is None:
            continue
        job_key = 'acquire:%s' % issueid
        cursor = database.action(
            _still_unowned_sql(context['table']),
            [issueid, issueid] + list(BLOCKING_DDL)
            + [job_key] + list(ACTIVE_JOBS),
        )
        if cursor.rowcount != 1:
            continue
        snatched_guard = (
            " AND COALESCE(Provider,'') LIKE 'DDL%'"
            if 'Provider' in snatched_columns else ''
        )
        database.action(
            "UPDATE snatched SET Status='Failed' "
            "WHERE IssueID=? AND Status='Snatched'" + snatched_guard,
            [issueid],
        )
        try:
            acquisition_trace.record(
                issueid,
                '',
                'recovery',
                'requeued',
                reason=(
                    'aged DDL snatch had no active download or durable owner'
                ),
                provider='DDL / self-heal',
                database=database,
            )
        except Exception:
            pass
        did_queue = search_queue.enqueue_search(
            context['payload'], work_queue=work_queue, database=database
        )
        healed.append({
            'IssueID': issueid,
            'ComicID': context['payload']['comicid'],
            'ComicName': context['payload']['comicname'],
            'Issue_Number': context['payload']['issuenumber'],
            'queued': bool(did_queue),
        })
    return healed


def _due_wanted(database, current, limit=25):
    """Return one due provider-miss retry per series, bounded per pass."""
    if not _columns(database, 'provider_outcomes'):
        return []
    current_stamp = _timestamp(current)
    quiet_boundary = _timestamp(current - datetime.timedelta(minutes=5))
    found = []
    comicids = set()
    for table in ('issues', 'annuals'):
        table_columns = _columns(database, table)
        if not {'IssueID', 'ComicID', 'Status'}.issubset(table_columns):
            continue
        if table == 'annuals' and 'Deleted' not in table_columns:
            continue
        deleted = ' AND NOT item.Deleted' if table == 'annuals' else ''
        rows = database.select(
            """
            SELECT item.IssueID, item.ComicID
              FROM %s item
              JOIN provider_outcomes outcome ON outcome.rowid=(
                   SELECT latest.rowid FROM provider_outcomes latest
                    WHERE latest.IssueID=item.IssueID
                    ORDER BY latest.attempted_at DESC, latest.rowid DESC LIMIT 1
              )
             WHERE item.Status='Wanted' %s
               AND outcome.outcome IN ('miss','transient')
               AND outcome.next_eligible_at IS NOT NULL
               AND datetime(outcome.next_eligible_at)<=datetime(?)
               AND datetime(outcome.attempted_at)<=datetime(?)
               AND NOT EXISTS (
                   SELECT 1 FROM ddl_info d WHERE d.issueid=item.IssueID
                    AND d.status IN (%s)
               )
               AND NOT EXISTS (
                   SELECT 1 FROM background_jobs j
                    WHERE j.job_key='acquire:' || item.IssueID
                      AND j.state IN (%s)
               )
             ORDER BY outcome.next_eligible_at ASC, outcome.attempted_at ASC
             LIMIT ?
            """ % (
                table,
                deleted,
                _marks(BLOCKING_DDL),
                _marks(ACTIVE_JOBS),
            ),
            [current_stamp, quiet_boundary]
            + list(BLOCKING_DDL) + list(ACTIVE_JOBS)
            + [max(1, int(limit) * 4)],
        )
        for row in rows:
            comicid = str(row['ComicID'])
            if comicid in comicids:
                continue
            comicids.add(comicid)
            found.append(dict(row))
            if len(found) >= max(1, int(limit)):
                return found
    return found


def _queue_due_wanted(database, rows, work_queue=None):
    from mylar.queues import search as search_queue

    queued = []
    for row in rows:
        context = _issue_context(database, str(row['IssueID']))
        if context is None:
            continue
        context['payload']['self_heal_reason'] = 'provider retry boundary elapsed'
        if search_queue.enqueue_search(
            context['payload'], work_queue=work_queue, database=database
        ):
            queued.append({
                'IssueID': context['payload']['issueid'],
                'ComicID': context['payload']['comicid'],
                'ComicName': context['payload']['comicname'],
                'Issue_Number': context['payload']['issuenumber'],
            })
            try:
                acquisition_trace.record(
                    context['payload']['issueid'],
                    '',
                    'recovery',
                    'retry_due',
                    reason='provider retry boundary elapsed',
                    provider='DDL / self-heal',
                    database=database,
                )
            except Exception:
                pass
    return queued


def reconcile(
    database=None,
    now=None,
    stale_minutes=30,
    apply=True,
    heal_snatched=True,
    queue_due_wanted=True,
    dispatch_searches=True,
    work_queue=None,
):
    """Repair abandoned leases and provably unowned acquisition states.

    Active DDL rows and fresh durable owners are hard safety boundaries.  Aged
    DDL snatches are restored only when both are absent.  Wanted issues are
    reawakened only after their latest persisted miss cooldown has elapsed.
    """
    database = database or db.DBConnection()
    current = now or datetime.datetime.now(datetime.timezone.utc)
    boundary = _timestamp(
        current - datetime.timedelta(minutes=max(5, int(stale_minutes)))
    )
    local_boundary = (
        _local_datetime(current)
        - datetime.timedelta(minutes=max(5, int(stale_minutes)))
    ).strftime('%Y-%m-%d %H:%M:%S')
    stale_jobs = database.select(
        "SELECT job_key, job_type, state, heartbeat_at FROM background_jobs "
        "WHERE state IN ('dispatched','running') "
        "AND (heartbeat_at IS NULL OR heartbeat_at < ?)",
        [boundary],
    )
    stranded = _stranded_snatched(
        database, boundary, local_boundary=local_boundary
    )
    due_wanted = _due_wanted(database, current) if queue_due_wanted else []
    repaired = 0
    requeued = 0
    failed = 0
    healed = []
    queued_due = []
    dispatched = 0
    if apply:
        columns = _columns(database, 'background_jobs')
        recoverable = sorted(job_manager.DEFAULT_HANDLERS) + ['acquisition_search']
        marks = _marks(recoverable)
        if {'owner', 'started_at', 'available_at'}.issubset(columns):
            cursor = database.action(
                "UPDATE background_jobs SET state='queued', owner=NULL, "
                "started_at=NULL, heartbeat_at=?, available_at=?, "
                "error='stale lease requeued by self-heal' "
                "WHERE state IN ('dispatched','running') "
                "AND (heartbeat_at IS NULL OR heartbeat_at < ?) "
                "AND job_type IN (%s)" % marks,
                [_timestamp(current), _timestamp(current), boundary]
                + recoverable,
            )
            requeued = max(0, cursor.rowcount)
        legacy_filter = (
            " AND job_type NOT IN (%s)" % marks
            if {'owner', 'started_at', 'available_at'}.issubset(columns)
            else ''
        )
        legacy_args = (
            [_timestamp(current), _timestamp(current), boundary] + recoverable
            if legacy_filter else
            [_timestamp(current), _timestamp(current), boundary]
        )
        cursor = database.action(
            "UPDATE background_jobs SET state='failed', finished_at=?, "
            "heartbeat_at=?, error='stale lease recovered by self-heal' "
            "WHERE state IN ('dispatched','running') "
            "AND (heartbeat_at IS NULL OR heartbeat_at < ?)" + legacy_filter,
            legacy_args,
        )
        failed = max(0, cursor.rowcount)
        repaired = requeued + failed
        if heal_snatched:
            healed = _heal_stranded(
                database, stranded, work_queue=work_queue
            )
        if queue_due_wanted:
            queued_due = _queue_due_wanted(
                database, due_wanted, work_queue=work_queue
            )
        if dispatch_searches:
            try:
                from mylar.queues.search import resume_due_search_jobs
                dispatched = resume_due_search_jobs(
                    work_queue=work_queue, database=database, now=current
                )
            except Exception:
                # Minimal maintenance/test schemas may omit queue columns.
                dispatched = 0
    return {
        'stale_jobs': [dict(row) for row in stale_jobs],
        'stranded_snatched': [dict(row) for row in stranded],
        'due_wanted': [dict(row) for row in due_wanted],
        'healed_snatched': healed,
        'queued_due_wanted': queued_due,
        'repaired_jobs': repaired,
        'requeued_jobs': requeued,
        'failed_legacy_jobs': failed,
        'dispatched_searches': dispatched,
        'applied': bool(apply),
    }


def run_self_heal():
    """Scheduler entry point for bounded, no-overlap acquisition recovery."""
    return reconcile(apply=True)
