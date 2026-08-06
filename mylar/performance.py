"""Low-overhead route and SQL performance telemetry.

Hot paths only append to bounded in-memory buffers.  The scheduled maintenance
job persists aggregates, keeping instrumentation from recursively timing its
own database writes.
"""

import collections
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
        bucket = grouped.setdefault(item[key], {"count": 0, "total_ms": 0.0, "max_ms": 0.0})
        value = float(item["duration_ms"])
        bucket["count"] += 1
        bucket["total_ms"] += value
        bucket["max_ms"] = max(bucket["max_ms"], value)
        bucket.update({k: v for k, v in item.items() if k not in ("duration_ms", "slow")})
    rows = []
    for identity, bucket in grouped.items():
        bucket[key] = identity
        bucket["avg_ms"] = round(bucket.pop("total_ms") / bucket["count"], 2)
        bucket["max_ms"] = round(bucket["max_ms"], 2)
        rows.append(bucket)
    return sorted(rows, key=lambda row: row["max_ms"], reverse=True)


def summary():
    data = snapshot()
    return {
        "routes": _aggregate(data["routes"], "route"),
        "sql": _aggregate(data["sql"], "query_key"),
    }


def flush(database):
    data = snapshot(reset=True)
    now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()
    for row in _aggregate(data["routes"], "route"):
        database.action(
            "INSERT INTO route_performance(route, recorded_at, count, avg_ms, max_ms, errors) VALUES(?,?,?,?,?,?)",
            [row["route"], now, row["count"], row["avg_ms"], row["max_ms"], 1 if row.get("status", 200) >= 500 else 0],
        )
    for row in _aggregate(data["sql"], "query_key"):
        database.action(
            "INSERT INTO sql_performance(query_key, query_sample, recorded_at, count, avg_ms, max_ms) VALUES(?,?,?,?,?,?)",
            [row["query_key"], row.get("query_sample"), now, row["count"], row["avg_ms"], row["max_ms"]],
        )
    return {"routes": len(data["routes"]), "sql": len(data["sql"])}
