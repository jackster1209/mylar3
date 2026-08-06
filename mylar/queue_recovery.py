"""Conservative recovery for stale durable acquisition state."""

import datetime

from mylar import db


TERMINAL_DDL = ("Completed", "Failed", "Removed")


def _timestamp(value=None):
    return (value or datetime.datetime.now(datetime.timezone.utc)).isoformat()


def reconcile(database=None, now=None, stale_minutes=30, apply=True):
    """Fail abandoned jobs and report stranded Snatched issues.

    Valid active DDL rows are never modified and issue states are deliberately
    left alone: recovery makes abandoned leases retryable without risking a
    duplicate download.
    """
    database = database or db.DBConnection()
    current = now or datetime.datetime.now(datetime.timezone.utc)
    boundary = _timestamp(current - datetime.timedelta(minutes=max(5, int(stale_minutes))))
    stale_jobs = database.select(
        "SELECT job_key, job_type, state, heartbeat_at FROM background_jobs "
        "WHERE state IN ('queued','running') AND (heartbeat_at IS NULL OR heartbeat_at < ?)",
        [boundary],
    )
    stranded = database.select(
        """
        SELECT DISTINCT s.IssueID, s.ComicID, s.ComicName, s.Issue_Number, s.DateAdded
          FROM snatched s
         WHERE s.Status='Snatched'
           AND (
               EXISTS (SELECT 1 FROM issues i WHERE i.IssueID=s.IssueID AND i.Status='Snatched')
               OR EXISTS (SELECT 1 FROM annuals a WHERE a.IssueID=s.IssueID AND a.Status='Snatched' AND NOT a.Deleted)
           )
           AND NOT EXISTS (
               SELECT 1 FROM ddl_info d
                WHERE d.issueid=s.IssueID AND COALESCE(d.status,'') NOT IN ('Completed','Failed','Removed')
           )
           AND NOT EXISTS (
               SELECT 1 FROM background_jobs j
                WHERE j.state IN ('queued','running') AND j.payload LIKE '%' || s.IssueID || '%'
           )
        """
    )
    repaired = 0
    if apply:
        cursor = database.action(
            "UPDATE background_jobs SET state='failed', finished_at=?, heartbeat_at=?, "
            "error='stale lease recovered by maintenance' "
            "WHERE state IN ('queued','running') AND (heartbeat_at IS NULL OR heartbeat_at < ?)",
            [_timestamp(current), _timestamp(current), boundary],
        )
        repaired = max(0, cursor.rowcount)
    return {
        "stale_jobs": [dict(row) for row in stale_jobs],
        "stranded_snatched": [dict(row) for row in stranded],
        "repaired_jobs": repaired,
        "applied": bool(apply),
    }
