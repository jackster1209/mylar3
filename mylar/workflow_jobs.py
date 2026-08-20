"""Registered handlers for Mylar's persistent background workflow queue.

Imports stay inside handlers so the registry can be loaded during Mylar startup
without creating circular imports with the legacy web and scheduler modules.
"""

import hashlib


def enqueue_issue_search_batch(issueids, source="manual"):
    """Persist a bounded batch producer before it fans out issue searches."""
    from mylar import job_manager

    normalized = [str(issueid) for issueid in issueids if issueid not in (None, "")]
    if not normalized:
        return False
    digest = hashlib.sha256(
        "\n".join(sorted(set(normalized))).encode("utf-8")
    ).hexdigest()[:20]
    return job_manager.enqueue(
        "search-batch:%s" % digest,
        "issue_search_batch",
        payload={"issueids": normalized, "source": str(source)},
        lease_seconds=3600,
        max_attempts=2,
    )


def issue_search_batch(payload, context):
    from mylar import search

    issueids = payload.get("issueids") or []
    context.heartbeat(progress=5, result={"issues": len(issueids)})
    search.searchIssueIDList(issueids)
    return {"queued_issues": len(issueids), "source": payload.get("source")}


def pull_refresh(payload, context):
    from mylar import webserve

    context.heartbeat(progress=5)
    result = webserve._pull_refresh_job(
        payload.get("weeknumber"), payload.get("year")
    )
    context.heartbeat(progress=95)
    return result


def pull_future_check(payload, context):
    from mylar import webserve

    context.heartbeat(progress=10)
    return webserve._future_check_job()


def pull_scheduled(payload, context):
    from mylar import weeklypullit

    context.heartbeat(progress=5)
    return weeklypullit._scheduled_pull()


def daily_maintenance(payload, context):
    from mylar import db_maintenance

    context.heartbeat(progress=5)
    return db_maintenance.run_daily()


def quality_monitor(payload, context):
    from mylar import quality

    context.heartbeat(progress=2)
    return quality.monitor(
        force_scan=payload.get('force_scan', False),
        discover=payload.get('discover', True),
        auto=payload.get('auto'),
        context=context,
    )


def quality_drain(payload, context):
    from mylar import quality

    context.heartbeat(progress=10)
    return quality.drain()


def series_rescan(payload, context):
    from mylar import updater

    context.heartbeat(progress=5)
    return updater.forceRescan(payload.get("comicid"))


def search_page(payload, context):
    from mylar import webserve

    context.heartbeat(progress=5)
    result = webserve._fetch_search_page(
        payload.get("query_id"),
        int(payload.get("page") or 0),
        int(payload.get("length") or 25),
    )
    context.heartbeat(progress=95)
    return result
