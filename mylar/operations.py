"""Read-optimized acquisition operations snapshot."""

from mylar import db, performance, provider_outcomes, queue_recovery


def snapshot(database=None):
    database = database or db.DBConnection()
    counts = {}
    for table, state_column in (
        ("background_jobs", "state"),
        ("ddl_info", "status"),
        ("acquisition_validation", "status"),
    ):
        counts[table] = {
            str(row["state"] or "unknown"): int(row["count"])
            for row in database.select(
                "SELECT %s AS state, COUNT(*) AS count FROM %s GROUP BY %s" % (state_column, table, state_column)
            )
        }
    jobs = [dict(row) for row in database.select(
        "SELECT job_key, job_type, state, requested_at, heartbeat_at, finished_at, progress, error "
        "FROM background_jobs ORDER BY requested_at DESC LIMIT 25"
    )]
    failures = [dict(row) for row in database.select(
        "SELECT IssueID, ComicID, path, status, reason, validated_at FROM acquisition_validation "
        "WHERE status NOT IN ('valid','passed','verified') ORDER BY validated_at DESC LIMIT 25"
    )]
    maintenance = database.selectone(
        "SELECT started_at, finished_at, status, result, error FROM maintenance_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return {
        "counts": counts,
        "jobs": jobs,
        "validation_failures": failures,
        "maintenance": dict(maintenance) if maintenance else None,
        "providers": provider_outcomes.rankings(database=database),
        "recovery": queue_recovery.reconcile(database=database, apply=False),
        "performance": performance.report(database),
    }
