"""Durable, leased background jobs for web and scheduler initiated work.

Registered job types are persisted before execution and dispatched by a small
SQLite-backed worker pool.  The legacy ``run_background`` signature remains so
callers can be migrated incrementally; unregistered jobs still use the former
best-effort daemon-thread behavior.
"""

import datetime
import importlib
import json
import os
import socket
import threading
import uuid

from mylar import db, logger


ACTIVE_STATES = ("queued", "dispatched", "running")
TERMINAL_STATES = ("completed", "failed", "cancelled")

DEFAULT_HANDLERS = {
    "daily_maintenance": "mylar.workflow_jobs:daily_maintenance",
    "issue_search_batch": "mylar.workflow_jobs:issue_search_batch",
    "pull_future_check": "mylar.workflow_jobs:pull_future_check",
    "pull_refresh": "mylar.workflow_jobs:pull_refresh",
    "pull_scheduled": "mylar.workflow_jobs:pull_scheduled",
    "quality_drain": "mylar.workflow_jobs:quality_drain",
    "quality_monitor": "mylar.workflow_jobs:quality_monitor",
    "search_prefetch": "mylar.workflow_jobs:search_page",
    "search_refresh": "mylar.workflow_jobs:search_page",
    "series_rescan": "mylar.workflow_jobs:series_rescan",
}

_HANDLERS = dict(DEFAULT_HANDLERS)
_WORKERS = []
_WORKER_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_WAKE_EVENT = threading.Event()


class RetryJob(Exception):
    """Ask the durable worker to retry a job after a bounded delay."""

    def __init__(self, message, retry_after=30):
        super().__init__(message)
        try:
            retry_after = int(retry_after)
        except (TypeError, ValueError):
            retry_after = 30
        self.retry_after = max(1, retry_after)


class JobContext:
    """Owner-scoped progress and heartbeat operations exposed to handlers."""

    def __init__(self, job_key, owner):
        self.job_key = job_key
        self.owner = owner

    def heartbeat(self, progress=None, result=None):
        return update(
            self.job_key,
            self.owner,
            progress=progress,
            result=result,
        )


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _timestamp(value=None):
    return (value or _now()).isoformat()


def _owner():
    return "%s:%s:%s:%s" % (
        socket.gethostname(),
        os.getpid(),
        threading.current_thread().name,
        uuid.uuid4().hex[:8],
    )


def _json(value):
    return json.dumps(value or {}, sort_keys=True, default=str)


def _record_event(database, job_key, job_type, from_state, to_state, owner=None, detail=None):
    """Append a transition when the upgraded schema is available."""
    try:
        database.action(
            "INSERT INTO job_events(job_key, job_type, from_state, to_state, "
            "occurred_at, owner, detail) VALUES(?,?,?,?,?,?,?)",
            [
                job_key,
                job_type,
                from_state,
                to_state,
                _timestamp(),
                owner,
                _json(detail) if detail is not None else None,
            ],
        )
    except Exception:
        # Older/minimal schemas are still used by maintenance tools and tests.
        pass


def register(job_type, handler):
    """Register an import path or callable for one durable job type."""
    _HANDLERS[str(job_type)] = handler


def registered(job_type):
    return str(job_type) in _HANDLERS


def _resolve_handler(job_type):
    handler = _HANDLERS[job_type]
    if callable(handler):
        return handler
    module_name, function_name = str(handler).split(":", 1)
    return getattr(importlib.import_module(module_name), function_name)


def enqueue(
    job_key,
    job_type,
    payload=None,
    lease_seconds=900,
    max_attempts=3,
    priority=0,
    available_at=None,
    database=None,
):
    """Persist registered work and reject an already-active duplicate."""
    if not registered(job_type):
        raise ValueError("No durable handler registered for %s" % job_type)
    database = database or db.DBConnection()
    now = _now()
    stale = _timestamp(now - datetime.timedelta(seconds=max(1, int(lease_seconds))))
    available = _timestamp(available_at or now)
    cursor = database.action(
        """
        INSERT INTO background_jobs
            (job_key, job_type, state, requested_at, heartbeat_at, payload,
             progress, available_at, attempts, max_attempts, priority,
             lease_seconds)
        VALUES (?, ?, 'queued', ?, ?, ?, 0, ?, 0, ?, ?, ?)
        ON CONFLICT(job_key) DO UPDATE SET
            job_type=excluded.job_type, state='queued',
            requested_at=excluded.requested_at, started_at=NULL,
            heartbeat_at=excluded.heartbeat_at, finished_at=NULL, owner=NULL,
            payload=excluded.payload, progress=0, result=NULL, error=NULL,
            available_at=excluded.available_at, attempts=0,
            max_attempts=excluded.max_attempts, priority=excluded.priority,
            lease_seconds=excluded.lease_seconds
        WHERE background_jobs.state IN ('completed', 'failed', 'cancelled')
           OR background_jobs.heartbeat_at IS NULL
           OR background_jobs.heartbeat_at < ?
        """,
        [
            job_key,
            job_type,
            _timestamp(now),
            _timestamp(now),
            _json(payload),
            available,
            max(1, int(max_attempts)),
            int(priority),
            max(1, int(lease_seconds)),
            stale,
        ],
    )
    if cursor.rowcount == 0:
        return False
    _record_event(database, job_key, job_type, None, "queued", detail=payload)
    _WAKE_EVENT.set()
    return True


def claim(job_key, job_type, payload=None, lease_seconds=900, database=None):
    """Claim a unique job unless another worker owns a fresh active lease."""
    database = database or db.DBConnection()
    now = _now()
    stale = _timestamp(now - datetime.timedelta(seconds=max(1, int(lease_seconds))))
    owner = _owner()
    args = [
        job_key,
        job_type,
        "running",
        _timestamp(now),
        _timestamp(now),
        _timestamp(now),
        owner,
        json.dumps(payload or {}, sort_keys=True),
        0,
        job_type,
        _timestamp(now),
        _timestamp(now),
        _timestamp(now),
        owner,
        json.dumps(payload or {}, sort_keys=True),
        stale,
    ]
    cursor = database.action(
        """
        INSERT INTO background_jobs
            (job_key, job_type, state, requested_at, started_at, heartbeat_at,
             owner, payload, progress)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(job_key) DO UPDATE SET
            job_type=?, state='running', requested_at=?, started_at=?,
            heartbeat_at=?, finished_at=NULL, owner=?, payload=?, progress=0,
            result=NULL, error=NULL
        WHERE background_jobs.state IN ('completed', 'failed', 'cancelled')
           OR background_jobs.heartbeat_at IS NULL
           OR background_jobs.heartbeat_at < ?
        """,
        args,
    )
    if cursor.rowcount == 0:
        return None
    _record_event(database, job_key, job_type, None, "running", owner, payload)
    return {"job_key": job_key, "owner": owner, "state": "running"}


def reserve(job_key, job_type, payload=None, lease_seconds=3600, database=None):
    """Reserve queued work so duplicate producers cannot fan it out."""
    database = database or db.DBConnection()
    now = _now()
    stale = _timestamp(now - datetime.timedelta(seconds=max(1, int(lease_seconds))))
    owner = _owner()
    encoded_payload = _json(payload)
    cursor = database.action(
        """
        INSERT INTO background_jobs
            (job_key, job_type, state, requested_at, heartbeat_at, owner, payload, progress)
        VALUES (?, ?, 'queued', ?, ?, ?, ?, 0)
        ON CONFLICT(job_key) DO UPDATE SET
            job_type=?, state='queued', requested_at=?, started_at=NULL,
            heartbeat_at=?, finished_at=NULL, owner=?, payload=?, progress=0,
            result=NULL, error=NULL
        WHERE background_jobs.state IN ('completed', 'failed', 'cancelled')
           OR background_jobs.heartbeat_at IS NULL
           OR background_jobs.heartbeat_at < ?
        """,
        [
            job_key, job_type, _timestamp(now), _timestamp(now), owner, encoded_payload,
            job_type, _timestamp(now), _timestamp(now), owner, encoded_payload, stale,
        ],
    )
    if cursor.rowcount == 0:
        return None
    _record_event(database, job_key, job_type, None, "queued", owner, payload)
    return {"job_key": job_key, "owner": owner, "state": "queued"}


def dispatch(job_key, owner=None, database=None):
    """Mark reserved queue work as handed to its process-local consumer."""
    database = database or db.DBConnection()
    owner = owner or _owner()
    now = _timestamp()
    cursor = database.action(
        "UPDATE background_jobs SET state='dispatched', owner=?, heartbeat_at=? "
        "WHERE job_key=? AND state='queued' "
        "AND (available_at IS NULL OR available_at<=?)",
        [owner, now, job_key, now],
    )
    if cursor.rowcount != 1:
        return None
    row = get(job_key, database=database)
    _record_event(
        database,
        job_key,
        row.get("job_type") if row else None,
        "queued",
        "dispatched",
        owner,
    )
    return {"job_key": job_key, "owner": owner, "state": "dispatched"}


def start(job_key, owner, database=None):
    database = database or db.DBConnection()
    now = _timestamp()
    cursor = database.action(
        """
        UPDATE background_jobs
           SET state='running', started_at=COALESCE(started_at, ?), heartbeat_at=?
         WHERE job_key=? AND owner=? AND state IN ('queued', 'dispatched', 'running')
        """,
        [now, now, job_key, owner],
    )
    if cursor.rowcount == 1:
        row = get(job_key, database=database)
        _record_event(
            database,
            job_key,
            row.get("job_type") if row else None,
            "dispatched",
            "running",
            owner,
        )
        return True
    return False


def defer(job_key, owner, result=None, delay_seconds=0, database=None):
    database = database or db.DBConnection()
    cursor = database.action(
        """
        UPDATE background_jobs
           SET state='queued', heartbeat_at=?, available_at=?, result=?
         WHERE job_key=? AND owner=? AND state='running'
        """,
        [
            _timestamp(),
            _timestamp(
                _now()
                + datetime.timedelta(seconds=max(0, int(delay_seconds or 0)))
            ),
            _json(result) if result is not None else None,
            job_key,
            owner,
        ],
    )
    if cursor.rowcount == 1:
        row = get(job_key, database=database)
        _record_event(
            database,
            job_key,
            row.get("job_type") if row else None,
            "running",
            "queued",
            owner,
            result,
        )
        _WAKE_EVENT.set()
        return True
    return False


def update(job_key, owner, progress=None, result=None, database=None):
    database = database or db.DBConnection()
    fields = ["heartbeat_at=?"]
    values = [_timestamp()]
    if progress is not None:
        fields.append("progress=?")
        values.append(max(0, min(100, int(progress))))
    if result is not None:
        fields.append("result=?")
        values.append(json.dumps(result, sort_keys=True))
    values.extend([job_key, owner])
    cursor = database.action(
        "UPDATE background_jobs SET %s WHERE job_key=? AND owner=? AND state='running'"
        % ", ".join(fields),
        values,
    )
    return cursor.rowcount == 1


def finish(job_key, owner, result=None, error=None, database=None):
    database = database or db.DBConnection()
    state = "failed" if error else "completed"
    cursor = database.action(
        """
        UPDATE background_jobs
           SET state=?, heartbeat_at=?, finished_at=?, progress=?, result=?, error=?
         WHERE job_key=? AND owner=? AND state='running'
        """,
        [
            state,
            _timestamp(),
            _timestamp(),
            100 if not error else 0,
            _json(result) if result is not None else None,
            str(error) if error else None,
            job_key,
            owner,
        ],
    )
    if cursor.rowcount == 1:
        row = get(job_key, database=database)
        _record_event(
            database,
            job_key,
            row.get("job_type") if row else None,
            "running",
            state,
            owner,
            result if not error else {"error": str(error)},
        )
        return True
    return False


def get(job_key, database=None):
    database = database or db.DBConnection()
    row = database.selectone("SELECT * FROM background_jobs WHERE job_key=?", [job_key]).fetchone()
    return dict(row) if row else None


def events(job_key, database=None, limit=100):
    database = database or db.DBConnection()
    try:
        rows = database.select(
            "SELECT * FROM job_events WHERE job_key=? ORDER BY id DESC LIMIT ?",
            [job_key, max(1, min(500, int(limit)))],
        )
    except Exception:
        return []
    return [dict(row) for row in rows]


def _claim_next(database=None):
    """Claim one due registered job using an owner-checked state change."""
    database = database or db.DBConnection()
    job_types = sorted(_HANDLERS)
    if not job_types:
        return None
    marks = ",".join("?" for _ in job_types)
    now = _timestamp()
    rows = database.select(
        "SELECT * FROM background_jobs WHERE state='queued' "
        "AND job_type IN (%s) AND (available_at IS NULL OR available_at<=?) "
        "ORDER BY priority DESC, requested_at ASC LIMIT 10" % marks,
        job_types + [now],
    )
    for candidate in rows:
        owner = _owner()
        cursor = database.action(
            "UPDATE background_jobs SET state='running', owner=?, "
            "started_at=COALESCE(started_at, ?), heartbeat_at=?, "
            "attempts=COALESCE(attempts,0)+1 "
            "WHERE job_key=? AND state='queued' "
            "AND (available_at IS NULL OR available_at<=?)",
            [owner, now, now, candidate["job_key"], now],
        )
        if cursor.rowcount != 1:
            continue
        claimed = get(candidate["job_key"], database=database)
        _record_event(
            database,
            claimed["job_key"],
            claimed["job_type"],
            "queued",
            "running",
            owner,
            {"attempt": claimed.get("attempts")},
        )
        return claimed
    return None


def _retry(job, owner, error, retry_after=None, database=None):
    database = database or db.DBConnection()
    attempt = int(job.get("attempts") or 1)
    maximum = max(1, int(job.get("max_attempts") or 1))
    if attempt >= maximum:
        return finish(job["job_key"], owner, error=error, database=database)
    delay = retry_after
    if delay is None:
        delay = min(1800, 30 * (2 ** max(0, attempt - 1)))
    available = _timestamp(_now() + datetime.timedelta(seconds=max(1, int(delay))))
    cursor = database.action(
        "UPDATE background_jobs SET state='queued', heartbeat_at=?, "
        "available_at=?, owner=NULL, error=? "
        "WHERE job_key=? AND owner=? AND state='running'",
        [_timestamp(), available, str(error), job["job_key"], owner],
    )
    if cursor.rowcount == 1:
        _record_event(
            database,
            job["job_key"],
            job["job_type"],
            "running",
            "queued",
            owner,
            {"error": str(error), "retry_at": available, "attempt": attempt},
        )
        _WAKE_EVENT.set()
        return True
    return False


def _heartbeat(job_key, owner, stopped, interval):
    while not stopped.wait(interval):
        try:
            if not update(job_key, owner):
                return
        except Exception:
            logger.exception("[JOB] Heartbeat failed for %s", job_key)


def run_once(database=None):
    """Run at most one due registered job; primarily useful for tests."""
    database = database or db.DBConnection()
    job = _claim_next(database=database)
    if not job:
        return False
    owner = job["owner"]
    stopped = threading.Event()
    interval = max(5, min(60, int(job.get("lease_seconds") or 900) // 3))
    heartbeater = threading.Thread(
        target=_heartbeat,
        args=(job["job_key"], owner, stopped, interval),
        name="job-heartbeat-%s" % job["job_type"],
    )
    heartbeater.daemon = True
    heartbeater.start()
    try:
        try:
            payload = json.loads(job.get("payload") or "{}")
        except (TypeError, ValueError):
            payload = {}
        handler = _resolve_handler(job["job_type"])
        result = handler(payload, JobContext(job["job_key"], owner))
    except RetryJob as error:
        _retry(job, owner, error, retry_after=error.retry_after, database=database)
    except Exception as error:
        logger.exception("[JOB:%s] %s failed: %s", job["job_type"], job["job_key"], error)
        _retry(job, owner, error, database=database)
    else:
        finish(job["job_key"], owner, result=result, database=database)
    finally:
        stopped.set()
    return True


def _worker():
    while not _STOP_EVENT.is_set():
        try:
            worked = run_once()
        except Exception:
            logger.exception("[JOB-WORKER] Durable worker loop failed")
            worked = False
        if not worked:
            _WAKE_EVENT.wait(2)
            _WAKE_EVENT.clear()


def recover_registered(database=None):
    """Requeue interrupted registered handlers while preserving attempts."""
    database = database or db.DBConnection()
    job_types = sorted(_HANDLERS)
    if not job_types:
        return 0
    marks = ",".join("?" for _ in job_types)
    rows = database.select(
        "SELECT job_key, job_type, state FROM background_jobs "
        "WHERE state IN ('running','dispatched') AND job_type IN (%s)" % marks,
        job_types,
    )
    now = _timestamp()
    cursor = database.action(
        "UPDATE background_jobs SET state='queued', owner=NULL, started_at=NULL, "
        "heartbeat_at=?, available_at=COALESCE(available_at, ?), "
        "error='service restarted; durable job requeued' "
        "WHERE state IN ('running','dispatched') AND job_type IN (%s)" % marks,
        [now, now] + job_types,
    )
    for row in rows:
        _record_event(
            database,
            row["job_key"],
            row["job_type"],
            row["state"],
            "queued",
            detail={"reason": "service restart"},
        )
    return max(0, cursor.rowcount)


def start_workers(worker_count=2):
    """Start the process-local executors for the persistent SQLite queue."""
    with _WORKER_LOCK:
        if any(worker.is_alive() for worker in _WORKERS):
            return False
        recover_registered()
        _STOP_EVENT.clear()
        del _WORKERS[:]
        for number in range(1, max(1, int(worker_count)) + 1):
            worker = threading.Thread(target=_worker, name="DURABLE-JOB-%s" % number)
            worker.daemon = True
            worker.start()
            _WORKERS.append(worker)
        _WAKE_EVENT.set()
        return True


def stop_workers(timeout=5):
    with _WORKER_LOCK:
        _STOP_EVENT.set()
        _WAKE_EVENT.set()
        for worker in list(_WORKERS):
            worker.join(timeout)
        _WORKERS[:] = [worker for worker in _WORKERS if worker.is_alive()]


def run_background(job_key, job_type, target, args=None, kwargs=None, payload=None, lease_seconds=900):
    """Persist registered jobs; otherwise run one legacy best-effort thread."""
    if registered(job_type):
        return enqueue(
            job_key,
            job_type,
            payload=payload,
            lease_seconds=lease_seconds,
        )
    claimed = claim(job_key, job_type, payload=payload, lease_seconds=lease_seconds)
    if not claimed:
        return False

    def runner():
        try:
            result = target(*(args or ()), **(kwargs or {}))
        except Exception as exc:
            logger.exception("[JOB:%s] %s failed: %s", job_type, job_key, exc)
            finish(job_key, claimed["owner"], error=exc)
        else:
            finish(job_key, claimed["owner"], result=result)

    thread = threading.Thread(target=runner, name="job-%s" % job_type)
    thread.daemon = True
    thread.start()
    return True
