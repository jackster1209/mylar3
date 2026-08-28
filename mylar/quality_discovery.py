"""Persisted invalidation state for quality candidate discovery.

The quality drain runs every minute, while discovery can inspect hundreds of
library rows.  A durable generation lets producers announce that discovery
inputs changed and lets every idle drain after the first one stay constant
time.  Capturing the generation at discovery start prevents an invalidation
that arrives mid-run from being lost.
"""

import datetime


STATE_ID = 1


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _isoformat(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc).isoformat()


def _parse(value):
    if not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def ensure_schema(database):
    if getattr(database, '_quality_discovery_schema_ready', False):
        return database
    database.action(
        'CREATE TABLE IF NOT EXISTS quality_discovery_state('
        'id INTEGER PRIMARY KEY CHECK(id=1), '
        'input_generation INTEGER NOT NULL DEFAULT 1, '
        'discovered_generation INTEGER NOT NULL DEFAULT 0, '
        'drained_generation INTEGER NOT NULL DEFAULT 0, '
        'dirty_reason TEXT, invalidated_at TEXT, '
        'last_discovered_at TEXT, next_discovery_at TEXT, last_drained_at TEXT)'
    )
    existing = {
        row['name'] if hasattr(row, 'keys') else row[1]
        for row in database.select('PRAGMA table_info(quality_discovery_state)')
    }
    for column, column_type in (
        ('drained_generation', 'INTEGER NOT NULL DEFAULT 0'),
        ('last_drained_at', 'TEXT'),
    ):
        if column not in existing:
            database.action(
                'ALTER TABLE quality_discovery_state ADD COLUMN %s %s'
                % (column, column_type)
            )
    database.action(
        'INSERT OR IGNORE INTO quality_discovery_state('
        'id,input_generation,discovered_generation,dirty_reason,invalidated_at) '
        "VALUES(1,1,0,'initial discovery',?)",
        [_isoformat(_utcnow())],
    )
    database._quality_discovery_schema_ready = True
    return database


def snapshot(database):
    ensure_schema(database)
    row = database.selectone(
        'SELECT * FROM quality_discovery_state WHERE id=?', [STATE_ID]
    ).fetchone()
    return dict(row) if row else {}


def current_generation(database):
    return int(snapshot(database).get('input_generation') or 0)


def invalidate(database, reason, not_before=None):
    """Advance the input generation and optionally defer the next scan."""
    ensure_schema(database)
    now = _utcnow()
    result = database.action(
        'UPDATE quality_discovery_state SET '
        'input_generation=input_generation+1,dirty_reason=?,invalidated_at=?, '
        'next_discovery_at=? WHERE id=?',
        [
            str(reason or 'quality inputs changed')[:250],
            _isoformat(now),
            _isoformat(not_before) if not_before is not None else None,
            STATE_ID,
        ],
    )
    return bool(getattr(result, 'rowcount', 0))


def _due(state, now=None):
    if int(state.get('input_generation') or 0) != int(
        state.get('discovered_generation') or 0
    ):
        not_before = _parse(state.get('next_discovery_at'))
        return not_before is None or (now or _utcnow()) >= not_before
    next_discovery = _parse(state.get('next_discovery_at'))
    return next_discovery is not None and (now or _utcnow()) >= next_discovery


def due(database, now=None):
    return _due(snapshot(database), now)


def exhausted(database, now=None):
    state = snapshot(database)
    generation = int(state.get('input_generation') or 0)
    return (
        generation == int(state.get('drained_generation') or 0)
        and not _due(state, now)
    )


def mark_drained(database, generation, now=None):
    ensure_schema(database)
    result = database.action(
        'UPDATE quality_discovery_state SET '
        'drained_generation=MAX(drained_generation,?),last_drained_at=? '
        'WHERE id=?',
        [int(generation), _isoformat(now or _utcnow()), STATE_ID],
    )
    return bool(getattr(result, 'rowcount', 0))


def mark_completed(database, generation, next_discovery_at=None, now=None):
    """Mark only the generation observed at discovery start as processed."""
    ensure_schema(database)
    completed_at = now or _utcnow()
    database.action(
        'UPDATE quality_discovery_state SET '
        'discovered_generation=MAX(discovered_generation,?), '
        'last_discovered_at=?,next_discovery_at=CASE '
        'WHEN input_generation=? THEN ? ELSE next_discovery_at END, '
        'dirty_reason=CASE WHEN input_generation=? THEN NULL ELSE dirty_reason END '
        'WHERE id=?',
        [
            int(generation), _isoformat(completed_at), int(generation),
            _isoformat(next_discovery_at) if next_discovery_at else None,
            int(generation), STATE_ID,
        ],
    )
    return snapshot(database)
