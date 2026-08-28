#!/usr/bin/env python3
"""Move confirmed-bad library archives into a recoverable quarantine."""

import argparse
import json
import os
import shutil
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", required=True)
    parser.add_argument("--library-root", default="/comics")
    parser.add_argument("--quarantine-root", required=True)
    args = parser.parse_args()

    library_root = Path(args.library_root).resolve()
    quarantine_root = Path(args.quarantine_root).resolve()
    try:
        quarantine_root.relative_to(library_root)
    except ValueError:
        pass
    else:
        raise SystemExit("refusing quarantine root inside library root")

    report = json.loads(Path(args.report).read_text())
    paths = sorted({Path(item["path"]).resolve() for item in report["failures"]})
    manifest = quarantine_root / "quarantine_manifest.json"
    if manifest.exists():
        raise SystemExit(f"manifest already exists: {manifest}")

    planned = []
    for source in paths:
        try:
            relative = source.relative_to(library_root)
        except ValueError as exc:
            raise SystemExit(f"refusing path outside library: {source}") from exc
        if not source.is_file():
            raise SystemExit(f"missing source: {source}")

        destination = quarantine_root / relative
        if destination.exists():
            raise SystemExit(f"destination already exists: {destination}")
        planned.append((source, destination))

    moved = []
    for source, destination in planned:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(os.fspath(source), os.fspath(destination))
        moved.append({"source": os.fspath(source), "destination": os.fspath(destination)})

    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"moved": moved}, indent=2) + "\n")
    print(json.dumps({"moved_count": len(moved), "manifest": os.fspath(manifest)}, indent=2))


if __name__ == "__main__":
    main()
