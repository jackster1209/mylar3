"""Bounded decision trace for explaining acquisition outcomes."""

import datetime

from mylar import db


def record(
    issueid,
    release_key,
    stage,
    decision,
    reason=None,
    provider=None,
    candidate=None,
    database=None,
):
    database = database or db.DBConnection()
    cursor = database.action(
        """
        INSERT INTO acquisition_decisions
            (IssueID, release_key, provider, stage, decision, reason, candidate, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            str(issueid or ''),
            str(release_key or ''),
            str(provider or ''),
            str(stage),
            str(decision),
            str(reason or ''),
            str(candidate or ''),
            datetime.datetime.now(datetime.timezone.utc).isoformat(),
        ],
    )
    return cursor.lastrowid


def issue_summary(issueid, limit=50, database=None):
    database = database or db.DBConnection()
    return [
        dict(row)
        for row in database.select(
            "SELECT * FROM acquisition_decisions WHERE IssueID=? "
            "ORDER BY id DESC LIMIT ?",
            [str(issueid), max(1, min(200, int(limit)))],
        )
    ]
