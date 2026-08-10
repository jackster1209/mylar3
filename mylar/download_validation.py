"""Final archive and identity gate before an acquisition becomes Downloaded."""

import datetime
import os
import zipfile

from mylar import cmtagmylar, db, helpers


IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.avif')


def _timestamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def validate(
    path,
    issueid,
    expected_series=None,
    expected_issue=None,
    annual=False,
    require_metadata=False,
):
    condition = helpers.check_file_condition(path)
    result = {
        'status': bool(condition['status']),
        'archive_ok': bool(condition['status']),
        'metadata_ok': None,
        'page_count': None,
        'reason': condition['quality'],
    }
    if not result['status']:
        return result

    if str(path).casefold().endswith(('.cbz', '.zip')):
        try:
            with zipfile.ZipFile(path, 'r') as archive:
                result['page_count'] = sum(
                    1
                    for name in archive.namelist()
                    if name.casefold().endswith(IMAGE_EXTENSIONS)
                )
        except (OSError, zipfile.BadZipFile) as error:
            result.update(status=False, archive_ok=False, reason=str(error))
            return result
        if result['page_count'] < 1:
            result.update(status=False, reason='archive contains no comic pages')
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
        annual=annual,
        require_metadata=require_metadata,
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
