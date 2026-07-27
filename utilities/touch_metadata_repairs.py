#!/usr/bin/env python3
"""Update mtimes for exact repaired paths so Codex reimports metadata."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("reports", nargs="+")
    args = parser.parse_args()

    paths = set()
    for report_path in args.reports:
        report = json.loads(Path(report_path).read_text())
        for result in report.get("results", []):
            path = result.get("new_path") or result.get("path")
            if path:
                paths.add(path)
    missing = []
    for raw_path in sorted(paths):
        path = Path(raw_path)
        if not path.is_file():
            missing.append(str(path))
            continue
        os.utime(path, None)
    print(
        json.dumps(
            {
                "touched_count": len(paths) - len(missing),
                "missing_count": len(missing),
                "missing": missing,
            },
            indent=2,
        )
    )
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
