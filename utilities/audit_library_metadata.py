#!/usr/bin/env python3
"""Audit downloaded Mylar files against authoritative database metadata."""

import argparse
import json
import os
import re
import sqlite3
import sys
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree


COMICVINE_URL_RE = re.compile(
    r'(?:^|/)4000-(?P<issue_id>\d+)(?:/|$)',
    flags=re.IGNORECASE,
)
COMICVINE_URN_RE = re.compile(
    r'\burn:comicvine:4000-(?P<issue_id>\d+)\b',
    flags=re.IGNORECASE,
)
COMICVINE_NOTES_RE = re.compile(
    r'using info from comic\s*vine.*?\[Issue ID (?P<issue_id>\d+)\]',
    flags=re.IGNORECASE,
)


def normalize_issue(value):
    """Normalize zero padding and insignificant decimal zeros."""
    value = str(value or '').strip()
    if re.match(r'^\d+$', value):
        return str(int(value))
    if re.match(r'^\d+\.\d+$', value):
        whole, fractional = value.split('.', 1)
        fractional = fractional.rstrip('0')
        normalized = str(int(whole))
        return '%s.%s' % (normalized, fractional) if fractional else normalized
    return value.casefold()


def expected_series_name(series, annual=False):
    """Return the expected ComicInfo series name."""
    series = str(series or '').strip()
    if annual and 'annual' not in series.casefold():
        return '%s Annual' % series
    return series


def comicvine_issue_ids(root):
    """Extract explicit ComicVine issue IDs from ComicInfo fields."""
    issue_ids = set()
    for field, patterns in (
        ('Web', (COMICVINE_URL_RE,)),
        ('Notes', (COMICVINE_URN_RE, COMICVINE_NOTES_RE)),
    ):
        value = root.findtext(field) or ''
        for pattern in patterns:
            issue_ids.update(
                match.group('issue_id') for match in pattern.finditer(value)
            )
    return issue_ids


def downloaded_rows(connection):
    """Yield downloaded issue and annual rows with series context."""
    query = (
        'SELECT c.ComicID, c.ComicName, c.ComicYear, c.ComicLocation, '
        'i.IssueID, i.Issue_Number, i.Status, i.Location, i.ComicSize '
        'FROM comics c JOIN {table} i ON i.ComicID=c.ComicID '
        "WHERE i.Status='Downloaded' AND i.Location IS NOT NULL"
    )
    for table in ('issues', 'annuals'):
        table_query = query.format(table=table)
        if table == 'annuals':
            table_query += ' AND NOT i.Deleted'
        for row in connection.execute(table_query):
            yield table, row


def resolve_path(comic_location, location):
    """Resolve a Mylar Location against its series directory."""
    location_path = Path(str(location))
    if location_path.is_absolute():
        return location_path
    return Path(str(comic_location)) / location_path


def inspect_row(table, row, check_crc=False):
    """Inspect one downloaded record and return a failure record or None."""
    (
        comic_id,
        comic_name,
        comic_year,
        comic_location,
        issue_id,
        issue_number,
        status,
        location,
        comic_size,
    ) = row
    path = resolve_path(comic_location, location)
    expected_series = expected_series_name(
        comic_name,
        annual=table == 'annuals',
    )
    result = {
        'table': table,
        'comic_id': str(comic_id),
        'comic_name': comic_name,
        'comic_year': comic_year,
        'issue_id': str(issue_id),
        'issue_number': str(issue_number),
        'status': status,
        'location': str(location),
        'path': str(path),
        'comic_size': comic_size,
        'expected_series': expected_series,
        'reasons': [],
    }
    reasons = result['reasons']

    if not path.is_file():
        reasons.append('missing_file')
        return result
    result['actual_size'] = path.stat().st_size
    if comic_size not in (None, '', 'None'):
        try:
            if int(comic_size) != result['actual_size']:
                reasons.append('size_mismatch')
        except (TypeError, ValueError):
            reasons.append('invalid_db_size')
    if path.suffix.casefold() != '.cbz':
        reasons.append('non_cbz')
        return result

    try:
        with zipfile.ZipFile(path, 'r') as archive:
            if check_crc:
                corrupt_member = archive.testzip()
                if corrupt_member is not None:
                    result['corrupt_member'] = corrupt_member
                    reasons.append('crc_failure')
                    return result
            comicinfo_names = [
                name
                for name in archive.namelist()
                if name.rsplit('/', 1)[-1].casefold() == 'comicinfo.xml'
            ]
            if not comicinfo_names:
                reasons.append('missing_comicinfo')
                return result
            if len(comicinfo_names) > 1:
                reasons.append('duplicate_comicinfo')
            root = ElementTree.fromstring(archive.read(comicinfo_names[0]))
    except zipfile.BadZipFile:
        reasons.append('bad_zip')
        return result
    except (OSError, ElementTree.ParseError) as error:
        result['error'] = str(error)
        reasons.append('metadata_read_error')
        return result

    actual_series = (root.findtext('Series') or '').strip()
    actual_issue = (root.findtext('Number') or '').strip()
    result['actual_series'] = actual_series
    result['actual_issue'] = actual_issue
    result['comicvine_issue_ids'] = sorted(comicvine_issue_ids(root))
    if actual_series.casefold() != expected_series.casefold():
        reasons.append('series_mismatch')
    if normalize_issue(actual_issue) != normalize_issue(issue_number):
        reasons.append('issue_mismatch')
    if set(result['comicvine_issue_ids']) != {str(issue_id)}:
        reasons.append('comicvine_id_mismatch')
    return result if reasons else None


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--db', default='/config/mylar/mylar.db')
    parser.add_argument('--output', required=True)
    parser.add_argument('--crc', action='store_true')
    parser.add_argument('--progress-every', type=int, default=500)
    return parser.parse_args()


def main():
    """Run the audit and write a bounded failures-only JSON report."""
    args = parse_args()
    connection = sqlite3.connect(
        'file:%s?mode=ro' % args.db,
        uri=True,
        timeout=60,
    )
    connection.execute('PRAGMA busy_timeout = 60000')
    failures = []
    reason_counts = Counter()
    series_counts = defaultdict(int)
    path_counts = Counter()
    total = 0
    for table, row in downloaded_rows(connection):
        total += 1
        path = str(resolve_path(row[3], row[7]))
        path_counts[path] += 1
        failure = inspect_row(table, row, check_crc=args.crc)
        if failure is not None:
            failures.append(failure)
            reason_counts.update(failure['reasons'])
            series_counts[str(row[0])] += 1
        if args.progress_every and total % args.progress_every == 0:
            print(
                'audited=%s failures=%s' % (total, len(failures)),
                file=sys.stderr,
                flush=True,
            )
    connection.close()
    duplicate_paths = sorted(
        path for path, count in path_counts.items() if count > 1
    )
    report = {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'database': args.db,
        'crc_checked': args.crc,
        'total_records': total,
        'valid_records': total - len(failures),
        'failure_records': len(failures),
        'reason_counts': dict(sorted(reason_counts.items())),
        'affected_comic_ids': dict(sorted(series_counts.items())),
        'duplicate_database_paths': duplicate_paths,
        'failures': failures,
    }
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, sort_keys=True))
    print(json.dumps({key: report[key] for key in (
        'total_records',
        'valid_records',
        'failure_records',
        'reason_counts',
        'duplicate_database_paths',
    )}, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
