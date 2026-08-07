"""Low-overhead route and SQL performance telemetry.

Hot paths only append to bounded in-memory buffers.  The scheduled maintenance
job persists aggregates, keeping instrumentation from recursively timing its
own database writes.
"""

import collections
import datetime
import functools
import hashlib
import re
import threading
import time


_LOCK = threading.Lock()
_ROUTES = collections.deque(maxlen=2000)
_SQL = collections.deque(maxlen=4000)
SLOW_ROUTE_MS = 250
SLOW_SQL_MS = 100


def _query_key(query):
    normalized = re.sub(r"\s+", " ", str(query or "")).strip()
    normalized = re.sub(r"\b\d+\b", "?", normalized)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16], normalized[:500]


def record_sql(query, duration_ms, row_count=None):
    key, sample = _query_key(query)
    with _LOCK:
        _SQL.append({
            "query_key": key,
            "query_sample": sample,
            "duration_ms": round(float(duration_ms), 2),
            "row_count": row_count,
            "slow": float(duration_ms) >= SLOW_SQL_MS,
        })


def record_route(route, duration_ms, status=200):
    with _LOCK:
        _ROUTES.append({
            "route": str(route),
            "duration_ms": round(float(duration_ms), 2),
            "status": int(status or 200),
            "slow": float(duration_ms) >= SLOW_ROUTE_MS,
        })


def timed_route(name=None):
    """Decorate an exposed endpoint without changing its return value."""
    def decorate(func):
        route = name or func.__name__

        @functools.wraps(func)
        def wrapped(*args, **kwargs):
            started = time.perf_counter()
            status = 200
            try:
                return func(*args, **kwargs)
            except Exception:
                status = 500
                raise
            finally:
                record_route(route, (time.perf_counter() - started) * 1000, status)
        return wrapped
    return decorate


def snapshot(reset=False):
    with _LOCK:
        routes = list(_ROUTES)
        sql = list(_SQL)
        if reset:
            _ROUTES.clear()
            _SQL.clear()
    return {"routes": routes, "sql": sql}


def _aggregate(items, key):
    grouped = {}
    for item in items:
        bucket = grouped.setdefault(item[key], {"count": 0, "total_ms": 0.0, "max_ms": 0.0, "values": [], "errors": 0})
        value = float(item["duration_ms"])
        bucket["count"] += 1
        bucket["total_ms"] += value
        bucket["max_ms"] = max(bucket["max_ms"], value)
        bucket["values"].append(value)
        if int(item.get('status', 200) or 200) >= 500:
            bucket["errors"] += 1
        bucket.update({k: v for k, v in item.items() if k not in ("duration_ms", "slow")})
    rows = []
    for identity, bucket in grouped.items():
        bucket[key] = identity
        bucket["avg_ms"] = round(bucket.pop("total_ms") / bucket["count"], 2)
        bucket["max_ms"] = round(bucket["max_ms"], 2)
        values = sorted(bucket.pop("values"))
        bucket["p50_ms"] = _percentile(values, 50)
        bucket["p95_ms"] = _percentile(values, 95)
        bucket["p99_ms"] = _percentile(values, 99)
        rows.append(bucket)
    return sorted(rows, key=lambda row: row["max_ms"], reverse=True)


def _percentile(values, percentile):
    if not values:
        return 0.0
    position = (len(values) - 1) * (float(percentile) / 100.0)
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    fraction = position - lower
    return round(values[lower] + ((values[upper] - values[lower]) * fraction), 2)


def summary():
    data = snapshot()
    return {
        "routes": _aggregate(data["routes"], "route"),
        "sql": _aggregate(data["sql"], "query_key"),
    }


def _persisted_window(database, table, identity, sample, start, end):
    sample_column = (', MAX(%s) AS sample' % sample) if sample else ''
    error_column = ', SUM(COALESCE(errors, 0)) AS errors' if table == 'route_performance' else ''
    rows = database.select(
        """
        SELECT {identity} AS identity{sample_column}{error_column}, SUM(count) AS count,
               ROUND(SUM(avg_ms * count) / SUM(count), 2) AS avg_ms,
               MAX(max_ms) AS max_ms,
               ROUND(SUM(COALESCE(p50_ms, avg_ms) * count) / SUM(count), 2) AS p50_ms,
               ROUND(SUM(COALESCE(p95_ms, max_ms) * count) / SUM(count), 2) AS p95_ms,
               ROUND(SUM(COALESCE(p99_ms, max_ms) * count) / SUM(count), 2) AS p99_ms
          FROM {table}
         WHERE recorded_at >= ? AND recorded_at < ?
         GROUP BY {identity}
         ORDER BY p95_ms DESC
        """.format(
            identity=identity,
            sample_column=sample_column,
            error_column=error_column,
            table=table,
        ),
        [start.isoformat(), end.isoformat()],
    )
    results = []
    for row in rows:
        item = dict(row)
        item[identity] = item.pop('identity')
        if sample:
            item[sample] = item.pop('sample')
        results.append(item)
    return results


def report(database, now=None):
    """Return persisted 24-hour percentiles, comparison, and live samples."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    current_start = now - datetime.timedelta(hours=24)
    previous_start = current_start - datetime.timedelta(hours=24)

    def window(start, end):
        return {
            'routes': _persisted_window(database, 'route_performance', 'route', None, start, end),
            'sql': _persisted_window(database, 'sql_performance', 'query_key', 'query_sample', start, end),
        }

    current = window(current_start, now)
    previous = window(previous_start, current_start)
    previous_routes = {row['route']: row for row in previous['routes']}
    for row in current['routes']:
        old = previous_routes.get(row['route'])
        row['avg_change_pct'] = None if not old or not old['avg_ms'] else round(
            ((row['avg_ms'] - old['avg_ms']) / old['avg_ms']) * 100, 1
        )
    return {'current_24h': current, 'previous_24h': previous, 'live': summary()}


def flush(database):
    data = snapshot(reset=True)
    now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
    for row in _aggregate(data["routes"], "route"):
        database.action(
            "INSERT INTO route_performance(route, recorded_at, count, avg_ms, max_ms, p50_ms, p95_ms, p99_ms, errors) VALUES(?,?,?,?,?,?,?,?,?)",
            [row["route"], now, row["count"], row["avg_ms"], row["max_ms"], row["p50_ms"], row["p95_ms"], row["p99_ms"], row["errors"]],
        )
    for row in _aggregate(data["sql"], "query_key"):
        database.action(
            "INSERT INTO sql_performance(query_key, query_sample, recorded_at, count, avg_ms, max_ms, p50_ms, p95_ms, p99_ms) VALUES(?,?,?,?,?,?,?,?,?)",
            [row["query_key"], row.get("query_sample"), now, row["count"], row["avg_ms"], row["max_ms"], row["p50_ms"], row["p95_ms"], row["p99_ms"]],
        )
    return {"routes": len(data["routes"]), "sql": len(data["sql"])}
