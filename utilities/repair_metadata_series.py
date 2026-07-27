#!/usr/bin/env python3
"""Run Mylar metadata repair sequentially for audited series."""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen


def request_json(base_url, endpoint, params, timeout):
    """Call one local Mylar endpoint and decode its JSON response."""
    url = '%s/%s?%s' % (
        base_url.rstrip('/'),
        endpoint,
        urlencode(params),
    )
    with urlopen(url, timeout=timeout) as response:
        payload = response.read().decode('utf-8')
    return json.loads(payload) if payload else {}


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--report', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--base-url', default='http://127.0.0.1:8090')
    parser.add_argument('--timeout', type=int, default=3600)
    return parser.parse_args()


def main():
    """Repair affected series one at a time and save every response."""
    args = parse_args()
    audit = json.loads(Path(args.report).read_text())
    comic_ids = sorted(
        audit['affected_comic_ids'],
        key=lambda value: int(value),
    )
    results = []
    for index, comic_id in enumerate(comic_ids, 1):
        try:
            result = request_json(
                args.base_url,
                'repair_metadata',
                {'ComicID': comic_id, 'threaded': 'True'},
                args.timeout,
            )
            if result.get('queued') == 0:
                request_json(
                    args.base_url,
                    'forceRescan',
                    {'ComicID': comic_id},
                    args.timeout,
                )
            result['comic_id'] = comic_id
        except Exception as error:
            result = {
                'comic_id': comic_id,
                'status': 'failure',
                'error': repr(error),
            }
        results.append(result)
        print(
            '[%s/%s] ComicID=%s status=%s repaired=%s failed=%s queued=%s'
            % (
                index,
                len(comic_ids),
                comic_id,
                result.get('status'),
                result.get('repaired'),
                len(result.get('failed', [])),
                result.get('queued'),
            ),
            file=sys.stderr,
            flush=True,
        )
    summary = {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'audit_report': args.report,
        'series_count': len(comic_ids),
        'request_failures': sum(
            result.get('status') == 'failure' for result in results
        ),
        'repaired_files': sum(
            int(result.get('repaired') or 0) for result in results
        ),
        'failed_issue_ids': sorted({
            issue_id
            for result in results
            for issue_id in result.get('failed', [])
        }),
        'results': results,
    }
    Path(args.output).write_text(
        json.dumps(summary, indent=2, sort_keys=True)
    )
    print(json.dumps({
        'series_count': summary['series_count'],
        'request_failures': summary['request_failures'],
        'repaired_files': summary['repaired_files'],
        'failed_issue_ids': summary['failed_issue_ids'],
        'output': args.output,
    }, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
