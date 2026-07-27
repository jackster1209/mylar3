#!/usr/bin/env python3
"""Back up every file named by a metadata-audit report."""

import argparse
import hashlib
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path


def sha256(path):
    """Return a streaming SHA-256 digest."""
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def parse_args():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--report', required=True)
    parser.add_argument('--source-root', default='/comics')
    parser.add_argument('--backup-root', required=True)
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--progress-every', type=int, default=25)
    return parser.parse_args()


def main():
    """Copy unique targets safely and verify every backup by hash."""
    args = parse_args()
    report = json.loads(Path(args.report).read_text())
    source_root = Path(args.source_root).resolve()
    backup_root = Path(args.backup_root)
    paths = sorted({failure['path'] for failure in report['failures']})
    entries = []

    for index, raw_path in enumerate(paths, 1):
        source = Path(raw_path).resolve()
        try:
            relative = source.relative_to(source_root)
        except ValueError as error:
            raise SystemExit(
                'Refusing path outside source root: %s' % source
            ) from error
        if not source.is_file():
            raise SystemExit('Source file disappeared: %s' % source)
        destination = backup_root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + '.partial')
        if destination.exists():
            raise SystemExit('Backup destination already exists: %s' % destination)
        shutil.copy2(source, temporary)
        os.replace(temporary, destination)
        source_hash = sha256(source)
        backup_hash = sha256(destination)
        if source_hash != backup_hash:
            raise SystemExit('Backup hash mismatch: %s' % source)
        entries.append({
            'source': str(source),
            'backup': str(destination),
            'size': source.stat().st_size,
            'sha256': source_hash,
        })
        if args.progress_every and index % args.progress_every == 0:
            print(
                'backed_up=%s/%s' % (index, len(paths)),
                file=sys.stderr,
                flush=True,
            )

    manifest = {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'audit_report': args.report,
        'source_root': str(source_root),
        'backup_root': str(backup_root),
        'file_count': len(entries),
        'total_bytes': sum(entry['size'] for entry in entries),
        'entries': entries,
    }
    Path(args.manifest).write_text(
        json.dumps(manifest, indent=2, sort_keys=True)
    )
    print(json.dumps({
        'file_count': manifest['file_count'],
        'total_bytes': manifest['total_bytes'],
        'backup_root': manifest['backup_root'],
        'manifest': args.manifest,
    }, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
