"""Stable, expiring cache for paginated interactive ComicVine searches."""

import datetime
import hashlib
import json
import re

from mylar import db


DEFAULT_TTL_SECONDS = 3600
STALE_GRACE_SECONDS = 86400
CACHE_VERSION = "v2"


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _timestamp(value):
    return value.isoformat()


def normalize_query(query):
    return " ".join(re.findall(r"\w+", str(query or "").casefold()))


def request_id(query, search_type="comic", mode="series"):
    identity = "%s\0%s\0%s" % (normalize_query(query), search_type, mode)
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def register(query, search_type="comic", mode="series", ttl_seconds=DEFAULT_TTL_SECONDS, database=None):
    database = database or db.DBConnection()
    now = _now()
    expires = now + datetime.timedelta(seconds=max(60, int(ttl_seconds)))
    query_id = request_id(query, search_type, mode)
    database.upsert(
        "search_requests",
        {
            "query": str(query).strip(),
            "normalized_query": normalize_query(query),
            "search_type": search_type,
            "mode": mode,
            "created_at": _timestamp(now),
            "expires_at": _timestamp(expires),
        },
        {"query_id": query_id},
    )
    return query_id


def get_request(query_id, database=None):
    database = database or db.DBConnection()
    row = database.selectone(
        "SELECT * FROM search_requests WHERE query_id=?", [str(query_id)]
    ).fetchone()
    return dict(row) if row else None


def page_key(query_id, page, page_size):
    return "%s:%s:%s:%s" % (
        CACHE_VERSION,
        query_id,
        int(page),
        int(page_size),
    )


def get_page(query_id, page, page_size, database=None, now=None, allow_stale=False,
             stale_grace_seconds=STALE_GRACE_SECONDS):
    database = database or db.DBConnection()
    row = database.selectone(
        "SELECT * FROM search_cache WHERE cache_key=?",
        [page_key(query_id, page, page_size)],
    ).fetchone()
    if not row:
        return None
    current = now or _now()
    try:
        expires = datetime.datetime.fromisoformat(row["expires_at"])
    except (TypeError, ValueError):
        return None
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=datetime.timezone.utc)
    stale = current >= expires
    if stale and (not allow_stale or current >= expires + datetime.timedelta(seconds=stale_grace_seconds)):
        return None
    return {
        "results": json.loads(row["result_json"]),
        "total": int(row["total"] or 0),
        "stale": stale,
    }


def store_page(
    query_id,
    query,
    search_type,
    mode,
    page,
    page_size,
    results,
    total,
    ttl_seconds=DEFAULT_TTL_SECONDS,
    database=None,
):
    database = database or db.DBConnection()
    now = _now()
    expires = now + datetime.timedelta(seconds=max(60, int(ttl_seconds)))
    database.upsert(
        "search_cache",
        {
            "query": query,
            "search_type": search_type,
            "mode": mode,
            "page": int(page),
            "page_size": int(page_size),
            "total": int(total),
            "created_at": _timestamp(now),
            "expires_at": _timestamp(expires),
            "result_json": json.dumps(results, sort_keys=True),
        },
        {"cache_key": page_key(query_id, page, page_size)},
    )


def purge(database=None, now=None, stale_grace_seconds=STALE_GRACE_SECONDS):
    database = database or db.DBConnection()
    boundary = _timestamp(
        (now or _now()) - datetime.timedelta(seconds=max(0, int(stale_grace_seconds)))
    )
    expired = database.select(
        "SELECT query_id FROM search_requests WHERE expires_at < ?", [boundary]
    )
    query_ids = [str(row["query_id"]) for row in expired]
    database.action("DELETE FROM search_cache WHERE expires_at < ?", [boundary])
    database.action("DELETE FROM search_requests WHERE expires_at < ?", [boundary])
    if query_ids:
        placeholders = ",".join("?" for _ in query_ids)
        database.action(
            "DELETE FROM tmp_searches WHERE query_id IN (%s)" % placeholders,
            query_ids,
        )
    return len(query_ids)
