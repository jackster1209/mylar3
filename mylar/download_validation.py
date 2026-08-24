"""Final archive and identity gate before an acquisition becomes Downloaded."""

import datetime
import os
import re
import zipfile

from mylar import cmtagmylar, db, helpers, quality


IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif')
MINIMUM_COMIC_PAGES = 4


def _timestamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def validate(
    path,
    issueid,
    expected_series=None,
    expected_issue=None,
    expected_title=None,
    expected_booktype=None,
    annual=False,
    require_metadata=False,
    database=None,
):
    condition = helpers.check_file_condition(path)
    result = {
        'status': bool(condition['status']),
        'archive_ok': bool(condition['status']),
        'metadata_ok': None,
        'page_count': None,
        'content_fingerprint': None,
        'reason': condition['quality'],
    }
    if not result['status']:
        return result

    if str(path).casefold().endswith(('.cbz', '.zip')):
        try:
            with zipfile.ZipFile(path, 'r') as archive:
                page_infos = [
                    info for info in archive.infolist()
                    if not info.is_dir() and quality._archive_page_image(info)
                ]
                result['page_count'] = len(page_infos)
                result['content_fingerprint'] = (
                    quality.archive_content_fingerprint(page_infos)
                )
        except (OSError, zipfile.BadZipFile) as error:
            result.update(status=False, archive_ok=False, reason=str(error))
            return result
        if result['page_count'] < MINIMUM_COMIC_PAGES:
            result.update(
                status=False,
                reason='archive contains only %d comic page(s); minimum is %d'
                % (result['page_count'], MINIMUM_COMIC_PAGES),
            )
            return result

        normalized_title = ' '.join(
            str(expected_title or '').casefold().replace(':', ' ').split()
        )
        if (
            expected_booktype is not None
            and expected_booktype not in ('TPB', 'HC', 'GN')
            and re.search(
                r'(?:\((?:tpb|hc|gn)\)|\btrade paperback\b|\bhardcover\b|'
                r'\bgraphic novel\b|\bomnibus\b|\bcomplete collection\b)',
                normalized_title,
            )
        ):
            result.update(
                status=False,
                reason='provider release is a collected edition, not a standard issue',
            )
            return result
        if (
            result['page_count'] < 60
            and re.match(r'^vol(?:ume)?\.?\s*\d', normalized_title)
        ):
            result.update(
                status=False,
                reason='collected edition has only %d comic pages'
                % result['page_count'],
            )
            return result

        duplicates = _different_issue_duplicates(
            database,
            issueid,
            result['content_fingerprint'],
        )
        if duplicates:
            result.update(
                status=False,
                reason='page content exactly matches different IssueID(s): %s'
                % ', '.join(sorted({str(row['IssueID']) for row in duplicates})),
            )
            return result

        valid_metadata, reason = cmtagmylar.validate_tagged_archive(
            path,
            expected_series=cmtagmylar.local_metadata_series(
                expected_series, annual=annual
            ),
            expected_issue=expected_issue,
            expected_issue_id=issueid,
        )
        result['metadata_ok'] = bool(valid_metadata)
        if require_metadata and not valid_metadata:
            result.update(status=False, reason=reason)
            return result
        if valid_metadata:
            result['reason'] = 'archive and ComicVine identity verified'
        elif not require_metadata:
            result['reason'] = 'archive verified; metadata identity unavailable'
    elif require_metadata:
        result.update(
            status=False,
            metadata_ok=False,
            reason='ComicInfo identity cannot be verified for this archive format',
        )
    return result


def _different_issue_duplicates(database, issueid, fingerprint):
    """Return scanned library books with the same pages and another identity."""
    if database is None or not fingerprint:
        return []
    try:
        return database.select(
            'SELECT IssueID,path FROM library_quality '
            'WHERE present=1 AND content_fingerprint=? '
            'AND IssueID IS NOT NULL AND IssueID<>?',
            [fingerprint, str(issueid)],
        ) or []
    except Exception:
        # Startup migrations and small integration-test databases may not have
        # the quality inventory yet. The normal archive and metadata checks
        # still apply until the first inventory scan populates fingerprints.
        return []


def mark_failed_state(database, issueid, annual=False):
    """Close the active acquisition state after final validation rejects it."""
    table = 'annuals' if annual else 'issues'
    database.action(
        "UPDATE %s SET Status='Failed' WHERE IssueID=? AND Status='Snatched'" % table,
        [str(issueid)],
    )
    database.action(
        "UPDATE snatched SET Status='Failed' "
        "WHERE IssueID=? AND Status='Snatched'",
        [str(issueid)],
    )


def retry_rejected_ddl(database, issueid, comicid, ddl_id, annual=False):
    """Persist and requeue a DDL candidate rejected by the final content gate."""
    if not ddl_id:
        return False
    database.action(
        "UPDATE ddl_info SET status='Failed',updated_date=? WHERE ID=?",
        [
            datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
            str(ddl_id),
        ],
    )
    try:
        helpers.reverse_the_pack_snatch(
            str(ddl_id),
            str(comicid),
            trigger_issueid=str(issueid),
        )
    except Exception:
        # The failed release remains persisted even when it was not a pack.
        pass
    table = 'annuals' if annual else 'issues'
    database.action(
        "UPDATE %s SET Status='Wanted' WHERE IssueID=?" % table,
        [str(issueid)],
    )
    from mylar import workflow_jobs
    return bool(workflow_jobs.enqueue_issue_search_batch(
        [str(issueid)], 'content-validation-failure'
    ))


def record_failure(path, issueid, comicid=None, reason=None, database=None):
    """Persist a fail-closed acquisition result before library publication."""
    database = database or db.DBConnection()
    try:
        condition = helpers.check_file_condition(path)
    except Exception as error:
        condition = {'status': False, 'quality': str(error)}
    result = {
        'status': False,
        'archive_ok': bool(condition['status']),
        'metadata_ok': False,
        'page_count': None,
        'reason': reason or condition['quality'],
    }
    database.upsert(
        'acquisition_validation',
        {
            'ComicID': str(comicid or ''),
            'path': os.path.basename(path),
            'archive_ok': int(result['archive_ok']),
            'metadata_ok': 0,
            'page_count': None,
            'status': 'failed',
            'reason': result['reason'],
            'validated_at': _timestamp(),
        },
        {'IssueID': str(issueid)},
    )
    return result


def validate_and_record(
    path,
    issueid,
    comicid=None,
    expected_series=None,
    expected_issue=None,
    expected_title=None,
    expected_booktype=None,
    annual=False,
    require_metadata=False,
    database=None,
):
    database = database or db.DBConnection()
    result = validate(
        path,
        issueid,
        expected_series=expected_series,
        expected_issue=expected_issue,
        expected_title=expected_title,
        expected_booktype=expected_booktype,
        annual=annual,
        require_metadata=require_metadata,
        database=database,
    )
    database.upsert(
        'acquisition_validation',
        {
            'ComicID': str(comicid or ''),
            'path': os.path.basename(path),
            'archive_ok': int(bool(result['archive_ok'])),
            'metadata_ok': (
                None if result['metadata_ok'] is None else int(result['metadata_ok'])
            ),
            'page_count': result['page_count'],
            'status': 'verified' if result['status'] else 'failed',
            'reason': result['reason'],
            'validated_at': _timestamp(),
        },
        {'IssueID': str(issueid)},
    )
    return result
