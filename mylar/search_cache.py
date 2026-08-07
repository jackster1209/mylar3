"""Stable, expiring cache for paginated interactive ComicVine searches."""

import datetime
import difflib
import hashlib
import json
import math
import re

from mylar import db


DEFAULT_TTL_SECONDS = 3600
STALE_GRACE_SECONDS = 86400
CACHE_VERSION = "v4"

_LOCAL_EDITION_MARKERS = (
    "spanish publication",
    "spanish translation",
    "french publication",
    "french translation",
    "german publication",
    "german translation",
    "italian publication",
    "italian translation",
    "panini españa",
    "panini france",
    "panini verlag",
    "planeta deagostini",
    "éditions de l'occident",
    "juniorpress",
    "hjemmet",
    "tm-semic",
)


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _timestamp(value):
    return value.isoformat()


def normalize_query(query):
    return " ".join(re.findall(r"\w+", str(query or "").casefold()))


def _compact_identity(value):
    return "".join(re.findall(r"\w+", str(value or "").casefold()))


def _publisher_identity(value):
    normalized = normalize_query(value)
    return re.sub(r"\s+comics$", "", normalized).strip()


def _library_publisher_counts(database):
    counts = {}
    try:
        rows = database.select(
            "SELECT ComicPublisher AS publisher, COUNT(*) AS series_count "
            "FROM comics GROUP BY ComicPublisher"
        )
    except Exception:
        return counts
    for row in rows or []:
        try:
            publisher = row["publisher"]
            count = int(row["series_count"] or 0)
        except (KeyError, TypeError, ValueError):
            continue
        identity = _publisher_identity(publisher)
        if identity:
            counts[identity] = counts.get(identity, 0) + count
    return counts


def _issue_count(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def rank_results(results, query, mode="series", database=None):
    """Rank one bounded provider page using query intent and library affinity."""
    database = database or db.DBConnection()
    publisher_counts = _library_publisher_counts(database)
    query_identity = _compact_identity(query)
    query_tokens = set(normalize_query(query).split())
    requested_years = set(re.findall(r"(?:19|20)\d{2}", str(query or "")))
    ranked = []

    for position, source in enumerate(results or []):
        result = dict(source)
        title = result.get("name") or ""
        title_identity = _compact_identity(title)
        title_tokens = set(normalize_query(title).split())
        publisher = result.get("publisher") or "Unknown"
        affinity = publisher_counts.get(_publisher_identity(publisher), 0)
        exact = bool(query_identity and title_identity == query_identity)
        score = 0
        reasons = []

        if exact:
            score += 1000
            reasons.append("Exact title")
        elif title_identity.startswith(query_identity):
            score += 550
            reasons.append("Title starts with query")
        elif query_tokens and query_tokens.issubset(title_tokens):
            score += 350
            reasons.append("All title terms match")

        if query_identity and title_identity:
            score += int(
                difflib.SequenceMatcher(None, query_identity, title_identity).ratio()
                * 200
            )

        if affinity:
            score += min(300, int(50 * math.log1p(affinity)))
            reasons.append("%s: %s library series" % (publisher, affinity))

        result_year = str(result.get("comicyear") or "")
        if requested_years:
            if result_year in requested_years:
                score += 350
                reasons.append("Requested year")
            else:
                score -= 125

        issues = _issue_count(result.get("issues"))
        if mode == "series":
            if issues > 1:
                score += 25
                reasons.append("Multi-issue series")
            else:
                score -= 20

        edition_text = " ".join(
            str(result.get(field) or "")
            for field in ("publisher", "description", "deck")
        ).casefold()
        local_edition = any(marker in edition_text for marker in _LOCAL_EDITION_MARKERS)
        if local_edition and not affinity:
            score -= 100
            reasons.append("Likely translated/local edition")

        if not result.get("publisher"):
            score -= 30
        if not result_year or result_year == "0000":
            score -= 20

        result["_search_score"] = score
        result["_search_reasons"] = reasons[:3]
        result["_publisher_affinity"] = affinity
        result["_title_exact"] = exact
        result["_local_edition"] = local_edition
        result["_provider_position"] = position
        ranked.append(result)

    ranked.sort(
        key=lambda item: (
            -int(item.get("_search_score") or 0),
            int(item.get("_provider_position") or 0),
        )
    )
    has_preferred_exact = any(
        item.get("_title_exact") and item.get("_publisher_affinity")
        for item in ranked
    )
    for item in ranked:
        item["_other_edition"] = bool(
            has_preferred_exact and not item.get("_publisher_affinity")
        )
    return ranked


def visible_results(results, show_other_editions=False):
    rows = list(results or [])
    hidden = sum(1 for row in rows if row.get("_other_edition"))
    if show_other_editions or not hidden:
        return rows, hidden
    return [row for row in rows if not row.get("_other_edition")], hidden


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
