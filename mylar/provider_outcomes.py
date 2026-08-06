"""Persistent provider outcome and cooldown memory."""

import datetime

from mylar import acquisition_trace, db


def _timestamp(value=None):
    return (value or datetime.datetime.now(datetime.timezone.utc)).isoformat()


def record(
    issueid,
    release_key,
    provider,
    outcome,
    reason=None,
    source_key="",
    retry_after=0,
    database=None,
):
    database = database or db.DBConnection()
    now = datetime.datetime.now(datetime.timezone.utc)
    next_eligible = now + datetime.timedelta(seconds=max(0, int(retry_after or 0)))
    values = {
        "outcome": outcome,
        "reason": reason,
        "attempted_at": _timestamp(now),
        "next_eligible_at": _timestamp(next_eligible),
    }
    controls = {
        "IssueID": str(issueid or ""),
        "release_key": str(release_key or ""),
        "provider": str(provider or ""),
        "source_key": str(source_key or ""),
    }
    database.upsert("provider_outcomes", values, controls)
    try:
        acquisition_trace.record(
            issueid,
            release_key,
            'provider',
            outcome,
            reason=reason,
            provider=provider,
            candidate=source_key,
            database=database,
        )
    except Exception:
        # Minimal maintenance/test schemas may not include the trace table.
        pass
    return dict(controls, **values)


def eligible(issueid, release_key, provider, source_key="", database=None, now=None):
    database = database or db.DBConnection()
    row = database.selectone(
        """
        SELECT next_eligible_at FROM provider_outcomes
         WHERE IssueID=? AND release_key=? AND provider=? AND source_key=?
        """,
        [str(issueid or ""), str(release_key or ""), str(provider or ""), str(source_key or "")],
    ).fetchone()
    if not row or not row["next_eligible_at"]:
        return True
    current = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        boundary = datetime.datetime.fromisoformat(row["next_eligible_at"])
    except (TypeError, ValueError):
        return True
    if boundary.tzinfo is None:
        boundary = boundary.replace(tzinfo=datetime.timezone.utc)
    return current >= boundary


def issue_summary(issueid, database=None):
    database = database or db.DBConnection()
    return [
        dict(row)
        for row in database.select(
            "SELECT * FROM provider_outcomes WHERE IssueID=? ORDER BY attempted_at DESC",
            [str(issueid)],
        )
    ]
