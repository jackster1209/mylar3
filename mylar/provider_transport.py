"""Shared, host-scoped coordination for provider HTTP traffic.

The acquisition pipeline reaches one provider through release pages, redirect
wrappers, and archive hosts.  Keeping rate-limit state in an individual worker
lets sibling workers repeat the same 429 and makes a stale cookie/session look
like a provider outage.  This module provides one process-wide coordinator for
request pacing, bounded circuit-breaker cooldowns, and one clean-session retry.
"""

import threading
import time
import urllib.parse

import requests


_LOCK = threading.RLock()
_HOSTS = {}
_BASE_INTERVAL = 0.10
_MAX_INTERVAL = 2.0
_MONOTONIC = time.monotonic
_SLEEP = time.sleep


class HostCooldown(requests.RequestException):
    """Signal that a host is cooling down without occupying a worker."""

    def __init__(self, host, retry_after):
        self.host = host_key(host)
        self.retry_after = max(1, int(retry_after))
        super().__init__(
            '%s is cooling down for %s seconds'
            % (self.host, self.retry_after)
        )


def host_key(value):
    """Return a stable key for a URL or an already-normalized provider key."""
    text = str(value or '').strip()
    try:
        parsed = urllib.parse.urlparse(text)
    except (TypeError, ValueError):
        parsed = None
    if parsed and parsed.hostname:
        return parsed.hostname.casefold()
    return text.casefold() or 'provider:unknown'


def _state(value):
    key = host_key(value)
    with _LOCK:
        return key, _HOSTS.setdefault(
            key,
            {
                'cooldown_until': 0.0,
                'next_start': 0.0,
                'interval': _BASE_INTERVAL,
                'throttles': 0,
                'successes': 0,
            },
        )


def retry_after(response, default=120, minimum=30, maximum=900):
    """Return a sanitized Retry-After value from an HTTP response."""
    try:
        value = int(response.headers.get('Retry-After', default))
    except (AttributeError, TypeError, ValueError):
        value = default
    return max(int(minimum), min(int(value), int(maximum)))


def defer(value, seconds, now=None):
    """Extend one host's circuit-breaker cooldown and return its deadline."""
    try:
        seconds = max(1, int(seconds))
    except (TypeError, ValueError):
        seconds = 120
    current = _MONOTONIC() if now is None else float(now)
    key, state = _state(value)
    with _LOCK:
        state['cooldown_until'] = max(
            state['cooldown_until'], current + seconds
        )
        state['throttles'] += 1
        state['successes'] = 0
        state['interval'] = min(
            _MAX_INTERVAL,
            max(_BASE_INTERVAL, state['interval'] * 2),
        )
        return state['cooldown_until']


def remaining(value, now=None):
    current = _MONOTONIC() if now is None else float(now)
    _, state = _state(value)
    with _LOCK:
        return max(0.0, state['cooldown_until'] - current)


def wait(value, sleep=None, monotonic=None, ignore_cooldown=False):
    """Wait for a host's cooldown and reserve a paced request start."""
    sleeper = sleep or _SLEEP
    clock = monotonic or _MONOTONIC
    while True:
        current = clock()
        _, state = _state(value)
        with _LOCK:
            cooldown = 0.0 if ignore_cooldown else state['cooldown_until']
            ready_at = max(cooldown, state['next_start'])
            delay = ready_at - current
            if delay <= 0:
                state['next_start'] = current + state['interval']
                return 0.0
        sleeper(min(delay, 5.0))


def succeeded(value):
    """Relax adaptive pacing after a bounded run of successful responses."""
    _, state = _state(value)
    with _LOCK:
        state['successes'] += 1
        if state['successes'] >= 4:
            state['interval'] = max(
                _BASE_INTERVAL, state['interval'] / 2.0
            )
            state['successes'] = 0


def coordinated_get(
    session,
    url,
    session_factory=None,
    fresh_retry=True,
    block=True,
    close_stale=True,
    **kwargs
):
    """GET with shared pacing and one stateless retry after HTTP 429.

    The returned mapping always includes ``response`` and the effective
    ``session``.  Callers that keep a persistent session must retain the latter
    so a poisoned cookie/connection is not reused after a successful recovery.
    A repeated 429 opens the host circuit breaker using the first response's
    Retry-After boundary.
    """
    cooling = remaining(url)
    if cooling > 0 and not block:
        raise HostCooldown(url, int(cooling) + 1)
    wait(url)
    response = session.get(url, **kwargs)
    if getattr(response, 'status_code', None) != 429:
        if 200 <= int(getattr(response, 'status_code', 0) or 0) < 400:
            succeeded(getattr(response, 'url', None) or url)
        return {
            'response': response,
            'session': session,
            'fresh': False,
            'retry_after': None,
            'throttle_key': host_key(getattr(response, 'url', None) or url),
        }

    delay = retry_after(response)
    throttle_target = getattr(response, 'url', None) or url
    if not fresh_retry:
        defer(throttle_target, delay)
        return {
            'response': response,
            'session': session,
            'fresh': False,
            'retry_after': delay,
            'throttle_key': host_key(throttle_target),
        }

    proxies = dict(getattr(session, 'proxies', {}) or {})
    response.close()
    close_session = getattr(session, 'close', None)
    if close_stale and callable(close_session):
        close_session()
    factory = session_factory or requests.Session
    fresh = factory()
    if proxies and hasattr(fresh, 'proxies'):
        fresh.proxies.update(proxies)

    # The first failure can be scoped to a stale cookie or persistent
    # connection.  Permit exactly one clean retry before opening the shared
    # host circuit breaker.
    wait(url, ignore_cooldown=True)
    retry = fresh.get(url, **kwargs)
    retry_target = getattr(retry, 'url', None) or throttle_target
    if getattr(retry, 'status_code', None) == 429:
        defer(retry_target, delay)
    elif 200 <= int(getattr(retry, 'status_code', 0) or 0) < 400:
        succeeded(retry_target)
    return {
        'response': retry,
        'session': fresh,
        'fresh': True,
        'retry_after': delay,
        'throttle_key': host_key(retry_target),
    }


def snapshot(now=None):
    """Return bounded process-local throttle state for health diagnostics."""
    current = _MONOTONIC() if now is None else float(now)
    with _LOCK:
        return {
            key: {
                'cooldown_seconds': round(
                    max(0.0, state['cooldown_until'] - current), 3
                ),
                'interval_seconds': round(state['interval'], 3),
                'throttles': state['throttles'],
            }
            for key, state in _HOSTS.items()
            if state['cooldown_until'] > current or state['throttles']
        }


def reset():
    """Clear process-local coordination state (used by tests and shutdown)."""
    with _LOCK:
        _HOSTS.clear()
