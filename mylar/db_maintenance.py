"""Bounded operational SQLite maintenance helpers."""

import datetime
import json
import os

import mylar
from mylar import db, search_cache


def metrics(database=None):
    database = database or db.DBConnection()
    page_count = database.selectone('PRAGMA page_count').fetchone()[0]
    free_pages = database.selectone('PRAGMA freelist_count').fetchone()[0]
    page_size = database.selectone('PRAGMA page_size').fetchone()[0]
    return {
        'page_count': page_count,
        'free_pages': free_pages,
        'page_size': page_size,
        'database_bytes': page_count * page_size,
        'reclaimable_bytes': free_pages * page_size,
        'free_ratio': (float(free_pages) / page_count) if page_count else 0.0,
    }


def prune_ephemeral(database=None, now=None):
    database = database or db.DBConnection()
    removed_requests = search_cache.purge(database=database, now=now)
    boundary = (now or datetime.datetime.now(datetime.timezone.utc)).isoformat()
    cursor = database.action(
        'DELETE FROM tmp_searches WHERE expires_at IS NOT NULL AND expires_at < ?',
        [boundary],
    )
    database.action(
        "DELETE FROM background_jobs WHERE state IN ('completed','failed','cancelled') "
        "AND finished_at IS NOT NULL AND finished_at < ?",
        [
            (
                (now or datetime.datetime.now(datetime.timezone.utc))
                - datetime.timedelta(days=30)
            ).isoformat()
        ],
    )
    decisions = database.action(
        'DELETE FROM acquisition_decisions WHERE created_at < ?',
        [
            (
                (now or datetime.datetime.now(datetime.timezone.utc))
                - datetime.timedelta(days=90)
            ).isoformat()
        ],
    )
    route_metrics = database.action(
        'DELETE FROM route_performance WHERE recorded_at < ?',
        [((now or datetime.datetime.now(datetime.timezone.utc)) - datetime.timedelta(days=30)).isoformat()],
    )
    sql_metrics = database.action(
        'DELETE FROM sql_performance WHERE recorded_at < ?',
        [((now or datetime.datetime.now(datetime.timezone.utc)) - datetime.timedelta(days=30)).isoformat()],
    )
    from mylar import thumbnail_cache

    return {
        'expired_requests': removed_requests,
        'expired_result_rows': max(0, cursor.rowcount),
        'expired_decisions': max(0, decisions.rowcount),
        'expired_route_metrics': max(0, route_metrics.rowcount),
        'expired_sql_metrics': max(0, sql_metrics.rowcount),
        'expired_thumbnails': thumbnail_cache.prune(mylar.CONFIG.CACHE_DIR),
    }


def optimize(database=None):
    """Checkpoint and compact the configured DB; caller must choose a quiet window."""
    database = database or db.DBConnection()
    before = metrics(database)
    database.action('PRAGMA wal_checkpoint(TRUNCATE)')
    database.action('VACUUM')
    database.action('ANALYZE')
    after = metrics(database)
    return {'before': before, 'after': after}


def _sample_archives(database, limit=5):
    from mylar import download_validation

    rows = database.select(
        """
        WITH candidates AS (
        SELECT i.IssueID, i.ComicID, i.ComicName, i.Issue_Number, i.Location,
               c.ComicLocation, 0 AS annual, i.DateAdded
          FROM issues i JOIN comics c ON c.ComicID=i.ComicID
         WHERE i.Status='Downloaded' AND i.Location IS NOT NULL
        UNION ALL
        SELECT a.IssueID, a.ComicID, a.ComicName, a.Issue_Number, a.Location,
               c.ComicLocation, 1 AS annual, a.DateAdded
          FROM annuals a JOIN comics c ON c.ComicID=a.ComicID
         WHERE a.Status='Downloaded' AND a.Location IS NOT NULL AND NOT a.Deleted
        )
        SELECT candidates.*
          FROM candidates
          LEFT JOIN acquisition_validation validation
            ON validation.IssueID=candidates.IssueID
         ORDER BY CASE WHEN validation.validated_at IS NULL THEN 0 ELSE 1 END,
                  validation.validated_at ASC,
                  candidates.DateAdded DESC,
                  candidates.IssueID DESC
         LIMIT ?
        """,
        [max(1, int(limit))],
    )
    results = []
    for row in rows:
        path = row['Location']
        if path and not os.path.isabs(path):
            path = os.path.join(row['ComicLocation'], path)
        checked = download_validation.validate_and_record(
            path, row['IssueID'], comicid=row['ComicID'],
            expected_series=row['ComicName'], expected_issue=row['Issue_Number'],
            annual=bool(row['annual']), require_metadata=False, database=database,
        )
        results.append({'IssueID': row['IssueID'], 'status': checked['status'], 'reason': checked['reason']})
    return results


def run_daily(database=None, sample_size=5, backup=True):
    """Run bounded, verifiable maintenance suitable for the scheduler."""
    from mylar import maintenance, performance, queue_recovery

    database = database or db.DBConnection()
    started = datetime.datetime.now(datetime.timezone.utc).isoformat()
    cursor = database.action(
        "INSERT INTO maintenance_runs(started_at,status) VALUES(?,'running')", [started]
    )
    run_id = cursor.lastrowid
    try:
        quick_check = database.selectone('PRAGMA quick_check').fetchone()[0]
        if quick_check != 'ok':
            raise RuntimeError('database quick_check failed: %s' % quick_check)
        result = {
            'quick_check': quick_check,
            'pruned': prune_ephemeral(database=database),
            'recovery': queue_recovery.reconcile(database=database, apply=True),
            'telemetry': performance.flush(database),
            'archive_sample': _sample_archives(database, sample_size),
        }
        database.action('PRAGMA wal_checkpoint(PASSIVE)')
        database.action('ANALYZE')
        result['backup'] = maintenance.Maintenance('backup').backup_files(dbs=True) if backup else []
        database.action(
            "UPDATE maintenance_runs SET finished_at=?, status='completed', result=? WHERE id=?",
            [datetime.datetime.now(datetime.timezone.utc).isoformat(), json.dumps(result, sort_keys=True), run_id],
        )
        return result
    except Exception as error:
        database.action(
            "UPDATE maintenance_runs SET finished_at=?, status='failed', error=? WHERE id=?",
            [datetime.datetime.now(datetime.timezone.utc).isoformat(), str(error), run_id],
        )
        raise
