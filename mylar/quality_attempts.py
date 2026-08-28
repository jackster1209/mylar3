"""Guarded state transitions for quality upgrade attempts."""

import datetime

from mylar import quality_discovery


ACTIVE_STATES = frozenset(('prepared', 'searching', 'snatched', 'validating'))
TERMINAL_STATES = frozenset((
    'available', 'completed', 'deferred', 'download_failed', 'failed',
    'live_unhandled', 'not_available', 'paths_advertised', 'paths_available',
    'rejected', 'rolled_back', 'temporary',
))

ALLOWED_TRANSITIONS = {
    'prepared': frozenset(('searching', 'snatched', 'rejected', 'deferred')),
    'searching': frozenset((
        'snatched', 'validating', 'rejected', 'deferred', 'download_failed',
        'available', 'live_unhandled', 'not_available', 'paths_advertised',
        'paths_available', 'temporary',
    )),
    'snatched': frozenset((
        'validating', 'rejected', 'deferred', 'download_failed', 'available',
        'live_unhandled', 'not_available', 'paths_advertised',
        'paths_available', 'temporary',
    )),
    'validating': frozenset(('completed', 'failed', 'rejected', 'rolled_back')),
}

_MUTABLE_COLUMNS = frozenset((
    'candidate_bytes', 'candidate_identity_key', 'candidate_json',
    'candidate_options_json', 'candidate_release_key',
    'candidate_resolved_url', 'candidate_variant', 'reason',
))


class InvalidAttemptTransition(ValueError):
    pass


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def transition(
    database, attempt_id, to_state, expected=None, reason=None, values=None,
    finished_at=None,
):
    """Atomically move one attempt if its current state is still expected.

    A stale compare-and-set returns ``False``.  A transition that is impossible
    in the declared state machine raises, exposing programming errors without
    turning ordinary worker races into failures.
    """
    row = database.selectone(
        'SELECT state FROM quality_upgrade_attempts WHERE id=?', [attempt_id]
    ).fetchone()
    if not row:
        return False
    current = str(row['state'])
    expected_states = (
        frozenset((expected,)) if isinstance(expected, str)
        else frozenset(expected or (current,))
    )
    if current not in expected_states:
        return False
    if current != to_state and to_state not in ALLOWED_TRANSITIONS.get(current, ()):
        raise InvalidAttemptTransition(
            'quality attempt %s cannot transition from %s to %s'
            % (attempt_id, current, to_state)
        )

    updates = dict(values or {})
    unknown = set(updates) - _MUTABLE_COLUMNS
    if unknown:
        raise ValueError('unsupported quality attempt columns: %s' % sorted(unknown))
    if reason is not None:
        updates['reason'] = str(reason)
    updates['state'] = str(to_state)
    if to_state in TERMINAL_STATES:
        updates['finished_at'] = finished_at or _now()
    elif to_state in ACTIVE_STATES:
        updates['finished_at'] = None

    columns = list(updates)
    result = database.action(
        'UPDATE quality_upgrade_attempts SET %s WHERE id=? AND state=?'
        % ','.join('%s=?' % column for column in columns),
        [updates[column] for column in columns] + [attempt_id, current],
    )
    changed = int(getattr(result, 'rowcount', 0) or 0) == 1
    if changed and current != to_state and to_state in TERMINAL_STATES:
        quality_discovery.invalidate(
            database, 'quality attempt %s became %s' % (attempt_id, to_state)
        )
    return changed
