"""Durable, leased background jobs for web and scheduler initiated work."""

import datetime
import json
import os
import socket
import threading
import uuid

from mylar import db, logger


ACTIVE_STATES = ("queued", "running")
TERMINAL_STATES = ("completed", "failed", "cancelled")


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
    return {"job_key": job_key, "owner": owner, "state": "running"}


def reserve(job_key, job_type, payload=None, lease_seconds=3600, database=None):
    """Reserve queued work so duplicate producers cannot fan it out."""
    database = database or db.DBConnection()
    now = _now()
    stale = _timestamp(now - datetime.timedelta(seconds=max(1, int(lease_seconds))))
    owner = _owner()
    encoded_payload = json.dumps(payload or {}, sort_keys=True)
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
    return {"job_key": job_key, "owner": owner, "state": "queued"}


def start(job_key, owner, database=None):
    database = database or db.DBConnection()
    now = _timestamp()
    cursor = database.action(
        """
        UPDATE background_jobs
           SET state='running', started_at=COALESCE(started_at, ?), heartbeat_at=?
         WHERE job_key=? AND owner=? AND state IN ('queued', 'running')
        """,
        [now, now, job_key, owner],
    )
    return cursor.rowcount == 1


def defer(job_key, owner, result=None, database=None):
    database = database or db.DBConnection()
    cursor = database.action(
        """
        UPDATE background_jobs
           SET state='queued', heartbeat_at=?, result=?
         WHERE job_key=? AND owner=? AND state='running'
        """,
        [
            _timestamp(),
            json.dumps(result, sort_keys=True) if result is not None else None,
            job_key,
            owner,
        ],
    )
    return cursor.rowcount == 1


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
            json.dumps(result, sort_keys=True) if result is not None else None,
            str(error) if error else None,
            job_key,
            owner,
        ],
    )
    return cursor.rowcount == 1


def get(job_key, database=None):
    database = database or db.DBConnection()
    row = database.selectone("SELECT * FROM background_jobs WHERE job_key=?", [job_key]).fetchone()
    return dict(row) if row else None


def run_background(job_key, job_type, target, args=None, kwargs=None, payload=None, lease_seconds=900):
    """Claim and run one daemon job. Return False when a fresh duplicate exists."""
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
