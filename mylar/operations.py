"""Read-optimized, user-facing health and acquisition operations snapshots."""

import datetime
import json
import os

import mylar
from mylar import (
    db,
    performance,
    provider_outcomes,
    provider_transport,
    queue_recovery,
)


ACTIVE_JOB_STATES = ("queued", "dispatched", "running")
ACTIVE_DDL_STATES = ("Queued", "Downloading", "Processing")
ACTIVE_QUALITY_STATES = ("prepared", "searching", "snatched", "validating")
HEALTH_LEVELS = {"green": 0, "yellow": 1, "red": 2}
GIB = 1024 ** 3
STORAGE_WARNING_FREE_BYTES = 100 * GIB
STORAGE_CRITICAL_FREE_BYTES = 20 * GIB
STORAGE_WARNING_USED_PERCENT = 95.0
STORAGE_CRITICAL_USED_PERCENT = 99.0


def _now(value=None):
    return value or datetime.datetime.now(datetime.timezone.utc)


def _parse_datetime(value):
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        try:
            return datetime.datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return None


def _age_hours(value, now=None):
    parsed = _parse_datetime(value)
    if parsed is None:
        return None
    current = _now(now)
    if parsed.tzinfo is None:
        if current.tzinfo is not None:
            current = current.astimezone().replace(tzinfo=None)
    elif current.tzinfo is None:
        current = current.replace(tzinfo=datetime.timezone.utc)
    return max(0, (current - parsed).total_seconds() / 3600.0)


def _utc_iso(value):
    parsed = _parse_datetime(value)
    if parsed is None:
        return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.isoformat()


def _safe_select(database, query, args=None):
    try:
        return [dict(row) for row in database.select(query, args or [])]
    except Exception:
        return []


def _safe_one(database, query, args=None):
    try:
        row = database.selectone(query, args or []).fetchone()
    except Exception:
        return None
    return dict(row) if row else None


def _state_counts(database, table, column):
    rows = _safe_select(
        database,
        "SELECT %s AS state, COUNT(*) AS count FROM %s GROUP BY %s"
        % (column, table, column),
    )
    return {str(row["state"] or "unknown"): int(row["count"]) for row in rows}


def _issue_counts(database, table):
    deleted = " AND NOT Deleted" if table == "annuals" else ""
    rows = _safe_select(
        database,
        "SELECT Status AS state, COUNT(*) AS count FROM %s "
        "WHERE Status IN ('Wanted','Snatched','Failed')%s GROUP BY Status"
        % (table, deleted),
    )
    values = {"Wanted": 0, "Snatched": 0, "Failed": 0}
    values.update({str(row["state"]): int(row["count"]) for row in rows})
    return values


def _storage_status():
    config = getattr(mylar, "CONFIG", None)
    path = getattr(config, "DESTINATION_DIR", None) if config is not None else None
    if not path:
        return {
            "path": None,
            "exists": None,
            "readable": None,
            "writable": None,
            "free_bytes": None,
            "total_bytes": None,
            "used_percent": None,
        }
    exists = os.path.isdir(path)
    values = {
        "path": path,
        "exists": exists,
        "readable": exists and os.access(path, os.R_OK | os.X_OK),
        "writable": exists and os.access(path, os.W_OK | os.X_OK),
        "free_bytes": None,
        "total_bytes": None,
        "used_percent": None,
    }
    if exists:
        try:
            stats = os.statvfs(path)
            values["free_bytes"] = stats.f_bavail * stats.f_frsize
            values["total_bytes"] = stats.f_blocks * stats.f_frsize
            if values["total_bytes"]:
                values["used_percent"] = round(
                    100.0 * (values["total_bytes"] - values["free_bytes"])
                    / values["total_bytes"],
                    1,
                )
        except OSError:
            pass
    return values


def _watchdog_status():
    scheduler = getattr(mylar, "SCHED", None)
    job = None
    if scheduler is not None:
        try:
            job = scheduler.get_job("ddl_watchdog")
        except Exception:
            pass
    next_run = getattr(job, "next_run_time", None) if job is not None else None
    return {
        "status": "running" if next_run is not None else "missing",
        "next_run": next_run.isoformat() if next_run is not None else None,
        "interval_minutes": 15,
        "stuck_after_minutes": 120,
    }


def _self_heal_status():
    scheduler = getattr(mylar, 'SCHED', None)
    job = None
    if scheduler is not None:
        try:
            job = scheduler.get_job('acquisition_self_heal')
        except Exception:
            pass
    next_run = getattr(job, 'next_run_time', None) if job is not None else None
    return {
        'status': 'running' if next_run is not None else 'missing',
        'next_run': next_run.isoformat() if next_run is not None else None,
        'interval_minutes': 5,
        'stranded_after_minutes': 30,
    }


def _pull_status(database, now=None):
    current = _now(now)
    local_now = datetime.datetime.now()
    week = str(getattr(mylar, "CURRENT_WEEKNUMBER", None) or local_now.strftime("%U"))
    year = str(getattr(mylar, "CURRENT_YEAR", None) or local_now.strftime("%Y"))
    snapshot = _safe_one(
        database,
        "SELECT MAX(CV_Last_Update) AS last_update, COUNT(*) AS row_count "
        "FROM weekly WHERE CAST(weeknumber AS TEXT)=? AND CAST(year AS TEXT)=?",
        [week, year],
    ) or {"last_update": None, "row_count": 0}
    scheduler = _safe_one(
        database,
        "SELECT status, next_run_datetime FROM jobhistory "
        "WHERE JobName='Weekly Pullist' ORDER BY rowid DESC LIMIT 1",
    ) or {}
    latest = _safe_one(
        database,
        "SELECT job_key, job_type, state, requested_at, finished_at, error "
        "FROM background_jobs WHERE job_type IN ('pull_refresh','pull_scheduled') "
        "ORDER BY requested_at DESC LIMIT 1",
    ) or {}
    config = getattr(mylar, "CONFIG", None)
    interval_hours = 4 if getattr(config, "ALT_PULL", None) == 2 else 24
    age_hours = _age_hours(snapshot.get("last_update"), current)
    stale = age_hours is None or age_hours > interval_hours * 2
    backend = getattr(mylar, "BACKENDSTATUS_WS", "unknown")
    warnings = []
    if str(scheduler.get("status") or "").lower() == "paused":
        warnings.append("Automatic Pull List updates are paused.")
    if stale:
        warnings.append(
            "No fresh provider snapshot is available for the current week."
            if age_hours is None else
            "The current provider snapshot is %d hours old." % int(age_hours)
        )
    if backend not in ("up", "unknown", None):
        warnings.append("The Pull List provider backend is offline.")
    if latest.get("state") == "failed":
        warnings.append(latest.get("error") or "The latest Pull List refresh failed.")
    return {
        "week": week,
        "year": year,
        "last_update": snapshot.get("last_update"),
        "row_count": int(snapshot.get("row_count") or 0),
        "age_hours": round(age_hours, 1) if age_hours is not None else None,
        "stale": stale,
        "scheduler_status": scheduler.get("status") or "Unknown",
        # Legacy scheduler rows store UTC without an offset. Include it so the
        # browser renders the operator's actual local time.
        "next_run": _utc_iso(scheduler.get("next_run_datetime")),
        "backend_status": backend,
        "latest_job": latest or None,
        "warnings": warnings,
    }


def _maintenance_status(database, now=None):
    row = _safe_one(
        database,
        "SELECT started_at, finished_at, status, result, error "
        "FROM maintenance_runs ORDER BY id DESC LIMIT 1",
    )
    if row is None:
        return None
    try:
        details = json.loads(row.get("result") or "{}")
    except (TypeError, ValueError):
        details = {}
    row["details"] = details
    row["age_hours"] = _age_hours(row.get("finished_at") or row.get("started_at"), now)
    if row["age_hours"] is not None:
        row["age_hours"] = round(row["age_hours"], 1)
    return row


def _catalog_status(database, now=None):
    rows = _safe_select(
        database,
        "SELECT provider, last_attempt, last_success, last_full_success, entry_count, "
        "source_count, completed_sources, status, error FROM provider_catalog_state "
        "ORDER BY provider",
    )
    for row in rows:
        row["age_hours"] = _age_hours(row.get("last_success"), now)
        if row["age_hours"] is not None:
            row["age_hours"] = round(row["age_hours"], 1)
    return rows


def _compact_performance(database, now=None):
    report = performance.report(database, now=now)
    compact = {}
    for window in ("current_24h", "previous_24h", "live"):
        values = report.get(window) or {}
        compact[window] = {
            "routes": list(values.get("routes") or [])[:12],
            "sql": list(values.get("sql") or [])[:12],
        }
    return compact


def _signal(signals, level, component, title, detail, issueid=None, job_key=None):
    values = {
        "level": level,
        "component": component,
        "title": title,
        "detail": detail,
    }
    if issueid:
        values["issueid"] = str(issueid)
    if job_key:
        values["job_key"] = str(job_key)
    signals.append(values)


def _build_verdict(data, now=None):
    current = _now(now)
    signals = []
    recovery = data["recovery"]
    storage = data["storage"]
    maintenance = data["maintenance"]
    pull = data["pull"]

    for row in recovery.get("stale_jobs", []):
        _signal(
            signals, "red", "Jobs", "A durable job stopped reporting progress",
            "%s has a stale %s lease." % (row.get("job_key"), row.get("state")),
            job_key=row.get("job_key"),
        )
    for row in recovery.get("stranded_snatched", []):
        _signal(
            signals, "red", "Acquisition", "A Snatched issue is stranded",
            "%s #%s has no active download or job."
            % (row.get("ComicName"), row.get("Issue_Number")),
            issueid=row.get("IssueID"),
        )
    for row in data["validation_failures"]:
        _signal(
            signals, "red", "Integrity", "A downloaded archive failed validation",
            row.get("reason") or row.get("path") or "Archive validation failed.",
            issueid=row.get("IssueID"),
        )
    if storage.get("exists") is False or storage.get("readable") is False:
        _signal(
            signals, "red", "Storage", "The comics library is unavailable",
            storage.get("path") or "The destination directory is not configured.",
        )
    elif storage.get("writable") is False:
        _signal(
            signals, "red", "Storage", "The comics library is not writable",
            storage.get("path") or "The destination directory is not configured.",
        )
    elif storage.get("free_bytes") is not None:
        free_bytes = int(storage["free_bytes"])
        used_percent = float(storage.get("used_percent") or 0)
        detail = "%.1f%% used with %.1f GB free." % (
            used_percent, free_bytes / float(GIB),
        )
        if (
            free_bytes <= STORAGE_CRITICAL_FREE_BYTES
            or used_percent >= STORAGE_CRITICAL_USED_PERCENT
        ):
            _signal(
                signals, "red", "Storage", "The comics library is almost full",
                detail,
            )
        elif (
            free_bytes <= STORAGE_WARNING_FREE_BYTES
            or used_percent >= STORAGE_WARNING_USED_PERCENT
        ):
            _signal(
                signals, "yellow", "Storage", "The comics library is getting full",
                detail,
            )
    if maintenance is None:
        _signal(signals, "yellow", "Maintenance", "No maintenance result is recorded", "Run maintenance once to establish database and archive health.")
    else:
        if maintenance.get("status") == "failed":
            _signal(signals, "red", "Maintenance", "The latest maintenance run failed", maintenance.get("error") or "Unknown maintenance error.")
        quick_check = (maintenance.get("details") or {}).get("quick_check")
        if quick_check and quick_check != "ok":
            _signal(signals, "red", "Database", "SQLite integrity check failed", str(quick_check))
        if maintenance.get("age_hours") is not None and maintenance["age_hours"] > 36:
            _signal(signals, "yellow", "Maintenance", "Maintenance is overdue", "The last run finished %.1f hours ago." % maintenance["age_hours"])
    for warning in pull.get("warnings", []):
        _signal(signals, "yellow", "Pull List", "Pull List needs attention", warning)
    if data["watchdog"].get("status") != "running":
        _signal(signals, "yellow", "Watchdog", "The stuck-download watchdog is missing", "Mylar cannot proactively alert on stalled DDL work.")
    if data['self_heal'].get('status') != 'running':
        _signal(
            signals,
            'yellow',
            'Recovery',
            'The acquisition self-healer is missing',
            'Provably orphaned DDL work will require manual recovery.',
        )
    for table in ("issues", "annuals"):
        failed = int(data["current_issues"][table].get("Failed") or 0)
        if failed:
            _signal(signals, "yellow", "Acquisition", "%d current %s failed" % (failed, table), "Open Wanted to review the failed items.")
    for row in data["catalogs"]:
        if row.get("status") not in ("ready", "complete") or row.get("error"):
            _signal(signals, "yellow", "Provider", "%s catalog is degraded" % row.get("provider"), row.get("error") or str(row.get("status")))
        elif row.get("age_hours") is not None and row["age_hours"] > 12:
            _signal(signals, "yellow", "Provider", "%s catalog is stale" % row.get("provider"), "Last refreshed %.1f hours ago." % row["age_hours"])
    latest_pull = pull.get("latest_job") or {}
    latest_completed = {
        row.get("job_type"): _parse_datetime(row.get("finished_at"))
        for row in data.get("latest_completed_jobs", [])
        if row.get("job_type") and row.get("finished_at")
    }
    for row in data["failed_jobs"]:
        age = _age_hours(row.get("finished_at") or row.get("requested_at"), current)
        if age is None or age > 24:
            continue
        failed_time = _parse_datetime(
            row.get("finished_at") or row.get("requested_at")
        )
        if (
            row.get("job_type") == "quality_monitor"
            and latest_completed.get("quality_monitor")
            and failed_time
            and latest_completed["quality_monitor"] > failed_time
        ):
            continue
        if row.get("job_type") in ("pull_refresh", "pull_scheduled"):
            latest_time = _parse_datetime(latest_pull.get("requested_at"))
            failed_time = _parse_datetime(row.get("requested_at"))
            if latest_pull.get("state") == "completed" and latest_time and failed_time and latest_time > failed_time:
                continue
        _signal(
            signals, "yellow", "Jobs", "A background job failed recently",
            row.get("error") or row.get("job_key"), job_key=row.get("job_key"),
        )
    route_rows = (data["performance"].get("current_24h") or {}).get("routes") or []
    if not route_rows:
        route_rows = (data["performance"].get("live") or {}).get("routes") or []
    for row in route_rows:
        p95 = float(row.get("p95_ms") or 0)
        errors = int(row.get("errors") or 0)
        if p95 >= 10000 or errors:
            _signal(signals, "red" if p95 >= 10000 else "yellow", "Performance", "%s is unhealthy" % row.get("route"), "p95 %.0f ms%s." % (p95, " with %d errors" % errors if errors else ""))
        elif p95 >= 2000:
            _signal(signals, "yellow", "Performance", "%s has slow outliers" % row.get("route"), "The current p95 is %.0f ms." % p95)

    level = "green"
    for signal in signals:
        if HEALTH_LEVELS[signal["level"]] > HEALTH_LEVELS[level]:
            level = signal["level"]
    labels = {"green": "Healthy", "yellow": "Needs attention", "red": "Action required"}
    summary = {
        "green": "Mylar is available and no current health problems were detected.",
        "yellow": "%d item%s should be reviewed; acquisition can continue." % (len(signals), "" if len(signals) == 1 else "s"),
        "red": "%d active problem%s may block or corrupt normal work." % (len([s for s in signals if s["level"] == "red"]), "" if len([s for s in signals if s["level"] == "red"]) == 1 else "s"),
    }
    return {"level": level, "label": labels[level], "summary": summary[level], "signals": signals}


def snapshot(database=None, now=None):
    database = database or db.DBConnection()
    current = _now(now)
    counts = {}
    for table, state_column in (
        ("background_jobs", "state"),
        ("ddl_info", "status"),
        ("acquisition_validation", "status"),
        ("quality_upgrade_attempts", "state"),
    ):
        counts[table] = _state_counts(database, table, state_column)
    jobs = _safe_select(
        database,
        "SELECT job_key, job_type, state, requested_at, started_at, heartbeat_at, "
        "finished_at, available_at, attempts, max_attempts, progress, result, error "
        "FROM background_jobs ORDER BY requested_at DESC LIMIT 25",
    )
    active_jobs = _safe_select(
        database,
        "SELECT job_key, job_type, state, requested_at, started_at, heartbeat_at, "
        "available_at, attempts, max_attempts, progress, error FROM background_jobs "
        "WHERE state IN ('queued','dispatched','running') ORDER BY priority DESC, requested_at",
    )
    active_ddl = _safe_select(
        database,
        "SELECT ID, issueid, comicid, series, year, filename, size, status, site, "
        "link_type, updated_date FROM ddl_info WHERE status IN ('Queued','Downloading','Processing') "
        "ORDER BY updated_date LIMIT 50",
    )
    active_quality = _safe_select(
        database,
        "SELECT id, IssueID, state, candidate_provider, candidate_title, "
        "candidate_url, created_at FROM quality_upgrade_attempts WHERE state IN "
        "('prepared','searching','snatched','validating') "
        "ORDER BY created_at LIMIT 50",
    )
    failed_jobs = _safe_select(
        database,
        "SELECT job_key, job_type, requested_at, finished_at, attempts, error FROM background_jobs "
        "WHERE state='failed' ORDER BY requested_at DESC LIMIT 25",
    )
    latest_completed_jobs = _safe_select(
        database,
        "SELECT job_type, MAX(finished_at) AS finished_at FROM background_jobs "
        "WHERE state='completed' AND finished_at IS NOT NULL GROUP BY job_type",
    )
    failed_ddl = _safe_select(
        database,
        "SELECT ID, issueid, comicid, series, year, filename, status, site, updated_date "
        "FROM ddl_info WHERE status='Failed' ORDER BY updated_date DESC LIMIT 25",
    )
    failures = _safe_select(
        database,
        "SELECT IssueID, ComicID, path, status, reason, validated_at FROM acquisition_validation "
        "WHERE status NOT IN ('valid','passed','verified') AND ("
        "EXISTS (SELECT 1 FROM issues WHERE issues.IssueID=acquisition_validation.IssueID "
        "AND issues.Status IN ('Downloaded','Archived')) OR "
        "EXISTS (SELECT 1 FROM annuals WHERE annuals.IssueID=acquisition_validation.IssueID "
        "AND annuals.Status IN ('Downloaded','Archived') AND NOT annuals.Deleted)) "
        "ORDER BY validated_at DESC LIMIT 25",
    )
    recovery = queue_recovery.reconcile(database=database, now=current, apply=False)
    try:
        providers = provider_outcomes.rankings(database=database)
    except Exception:
        providers = []
    data = {
        "generated_at": current.isoformat(),
        "counts": counts,
        "current_issues": {
            "issues": _issue_counts(database, "issues"),
            "annuals": _issue_counts(database, "annuals"),
        },
        "jobs": jobs,
        "active_jobs": active_jobs,
        "active_ddl": active_ddl,
        "active_quality": active_quality,
        "failed_jobs": failed_jobs,
        "latest_completed_jobs": latest_completed_jobs,
        "failed_ddl": failed_ddl,
        "validation_failures": failures,
        "maintenance": _maintenance_status(database, current),
        "providers": providers,
        "catalogs": _catalog_status(database, current),
        "pull": _pull_status(database, current),
        "storage": _storage_status(),
        "watchdog": _watchdog_status(),
        "self_heal": _self_heal_status(),
        "recovery": recovery,
        "provider_throttles": provider_transport.snapshot(),
        "performance": _compact_performance(database, current),
    }
    data["verdict"] = _build_verdict(data, current)
    return data


def status(database=None, now=None):
    """Small navbar response backed by the same verdict as the full page."""
    data = snapshot(database=database, now=now)
    return {
        "generated_at": data["generated_at"],
        "level": data["verdict"]["level"],
        "label": data["verdict"]["label"],
        "summary": data["verdict"]["summary"],
        "signal_count": len(data["verdict"]["signals"]),
    }
