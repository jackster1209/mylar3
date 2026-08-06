"""Bounded operational SQLite maintenance helpers."""

import datetime
import os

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
    return {
        'expired_requests': removed_requests,
        'expired_result_rows': max(0, cursor.rowcount),
        'expired_decisions': max(0, decisions.rowcount),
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
