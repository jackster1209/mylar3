#!/usr/bin/env python3
"""Print a compact, read-only snapshot of the live Mylar deployment."""

import argparse
import json
import os
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen


ACTIVE_QUALITY_STATES = {'prepared', 'searching', 'snatched', 'validating'}
DOWNLOAD_CAPABLE_JOB_TYPES = {
    'acquisition_search',
    'issue_search_batch',
    'quality_drain',
    'quality_monitor',
}


def fetch_json(base_url, path, timeout=10):
    url = urljoin(base_url.rstrip('/') + '/', path.lstrip('/'))
    request = Request(url, headers={'Accept': 'application/json'})
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except (HTTPError, URLError, OSError, ValueError) as error:
        raise RuntimeError('unable to read %s: %s' % (url, error)) from error
    if not isinstance(payload, dict):
        raise RuntimeError('%s did not return a JSON object' % url)
    return payload


def _run(command, timeout=15):
    try:
        return subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return error


def container_state(container):
    result = _run(['docker', 'inspect', container])
    if isinstance(result, Exception):
        return {'available': False, 'error': str(result)}
    if result.returncode:
        return {
            'available': False,
            'error': (result.stderr or result.stdout).strip(),
        }
    try:
        inspected = json.loads(result.stdout)[0]
    except (IndexError, TypeError, ValueError) as error:
        return {'available': False, 'error': 'invalid docker inspect: %s' % error}
    config = inspected.get('Config') or {}
    state = inspected.get('State') or {}
    labels = config.get('Labels') or {}
    return {
        'available': True,
        'container': container,
        'status': state.get('Status'),
        'running': bool(state.get('Running')),
        'restart_count': inspected.get('RestartCount'),
        'image_reference': config.get('Image'),
        'image_id': inspected.get('Image'),
        'revision': labels.get('org.opencontainers.image.revision'),
    }


def database_quick_check(container):
    probe = (
        "import json,sqlite3;"
        "db=sqlite3.connect('file:/config/mylar/mylar.db?mode=ro',uri=True);"
        "print(json.dumps([row[0] for row in db.execute('PRAGMA quick_check')]))"
    )
    result = _run(['docker', 'exec', container, 'python3', '-c', probe], timeout=60)
    if isinstance(result, Exception):
        return {'available': False, 'error': str(result)}
    if result.returncode:
        return {
            'available': False,
            'error': (result.stderr or result.stdout).strip(),
        }
    try:
        rows = json.loads(result.stdout)
    except ValueError as error:
        return {'available': False, 'error': 'invalid quick_check: %s' % error}
    return {
        'available': True,
        'result': 'ok' if rows == ['ok'] else rows,
    }


def _state_total(tables, state):
    return sum(int((values or {}).get(state) or 0) for values in tables.values())


def _quality_state_counts(quality):
    exact = quality.get('attempt_state_counts')
    if isinstance(exact, dict):
        return {str(key): int(value or 0) for key, value in exact.items()}
    counts = {}
    for attempt in quality.get('attempts') or []:
        state = str(attempt.get('state') or 'unknown')
        counts[state] = counts.get(state, 0) + 1
    return counts


def summarize(base_url, health, quality, runtime=None, quick_check=None):
    current = health.get('current_issues') or {}
    active_jobs = health.get('active_jobs') or []
    active_ddl = health.get('active_ddl') or []
    quality_states = _quality_state_counts(quality)
    active_attempts = quality.get('active_attempts')
    if not isinstance(active_attempts, list):
        active_attempts = [
            attempt for attempt in quality.get('attempts') or []
            if attempt.get('state') in ACTIVE_QUALITY_STATES
        ]
    wanted = _state_total(current, 'Wanted')
    snatched = _state_total(current, 'Snatched')
    quality_active = sum(
        quality_states.get(state, 0) for state in ACTIVE_QUALITY_STATES
    )
    download_capable_jobs = [
        job for job in active_jobs
        if job.get('job_type') in DOWNLOAD_CAPABLE_JOB_TYPES
        or str(job.get('job_key') or '').startswith('acquire:')
    ]
    primary_empty = wanted == 0 and snatched == 0 and not active_ddl
    return {
        'generated_at': health.get('generated_at'),
        'endpoint': base_url,
        'service': runtime or {'available': None},
        'database': quick_check or {'available': None},
        'health': health.get('verdict') or {},
        'queues': {
            'primary': {
                'empty': primary_empty,
                'wanted': wanted,
                'snatched': snatched,
                'by_table': current,
                'active_ddl_count': len(active_ddl),
                'active_ddl': active_ddl,
            },
            'background': {
                'active_count': len(active_jobs),
                'active_jobs': active_jobs,
                'download_capable_count': len(download_capable_jobs),
                'download_capable_jobs': download_capable_jobs,
            },
            'quality': {
                'active_count': quality_active,
                'active_attempts': active_attempts,
                'attempt_state_counts': quality_states,
                'candidate_backlog': quality.get('action_counts') or {},
                'automation_counts': quality.get('automation_counts') or {},
                'latest_scan': quality.get('latest_scan'),
            },
            'all_downloads_idle': (
                primary_empty
                and quality_active == 0
                and not download_capable_jobs
            ),
        },
    }


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--url',
        default=os.environ.get('MYLAR_URL', 'http://127.0.0.1:8090'),
        help='Mylar base URL (default: %(default)s)',
    )
    parser.add_argument(
        '--container',
        default=os.environ.get('MYLAR_CONTAINER', 'mylar3'),
        help='Docker container used for revision and SQLite checks',
    )
    parser.add_argument('--timeout', type=int, default=10)
    parser.add_argument(
        '--no-docker',
        action='store_true',
        help='Skip local Docker revision and SQLite checks',
    )
    parser.add_argument('--compact', action='store_true')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        health = fetch_json(args.url, 'healthData', args.timeout)
        quality = fetch_json(args.url, 'qualityData?limit=1', args.timeout)
    except RuntimeError as error:
        print(json.dumps({'error': str(error)}), file=sys.stderr)
        return 1
    runtime = {'available': None}
    quick_check = {'available': None}
    if not args.no_docker:
        runtime = container_state(args.container)
        if runtime.get('running'):
            quick_check = database_quick_check(args.container)
    output = summarize(args.url, health, quality, runtime, quick_check)
    print(json.dumps(output, indent=None if args.compact else 2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
