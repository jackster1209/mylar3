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


def make_issue_eligible(issueid, database=None):
    """Reopen provider retries for an explicit issue without erasing history."""
    database = database or db.DBConnection()
    database.action(
        "UPDATE provider_outcomes SET next_eligible_at=NULL WHERE IssueID=?",
        [str(issueid or "")],
    )


def issue_summary(issueid, database=None):
    database = database or db.DBConnection()
    return [
        dict(row)
        for row in database.select(
            "SELECT * FROM provider_outcomes WHERE IssueID=? ORDER BY attempted_at DESC",
            [str(issueid)],
        )
    ]


def rankings(database=None, minimum_attempts=1):
    """Rank providers by recent accepted results while retaining sample size."""
    database = database or db.DBConnection()
    rows = database.select(
        """
        SELECT provider,
               COUNT(*) AS attempts,
               SUM(CASE WHEN outcome='found' THEN 1 ELSE 0 END) AS successes,
               SUM(CASE WHEN outcome='transient' THEN 1 ELSE 0 END) AS transient_failures,
               MAX(attempted_at) AS last_attempt
          FROM provider_outcomes
         WHERE attempted_at >= datetime('now','-90 days')
         GROUP BY provider
        HAVING COUNT(*) >= ?
        """,
        [max(1, int(minimum_attempts))],
    )
    ranked = []
    for row in rows:
        attempts = int(row['attempts'] or 0)
        successes = int(row['successes'] or 0)
        # Wilson-style prior prevents one lucky hit from dominating.
        score = (successes + 1.0) / (attempts + 2.0)
        values = dict(row)
        values.update(success_rate=round(successes / attempts, 3), score=round(score, 3))
        ranked.append(values)
    return sorted(ranked, key=lambda row: (row['score'], row['successes']), reverse=True)


def order(providers, database=None):
    """Adapt configured order only when outcome evidence exists."""
    scores = {row['provider'].casefold(): row['score'] for row in rankings(database=database)}
    indexed = list(enumerate(providers))
    return [provider for _, provider in sorted(
        indexed,
        key=lambda item: (-scores.get(str(item[1]).casefold(), -1.0), item[0]),
    )]
