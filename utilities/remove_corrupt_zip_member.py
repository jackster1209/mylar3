#!/usr/bin/env python3
"""Rebuild a ZIP while excluding one proven-corrupt ancillary member."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--exclude", required=True)
    args = parser.parse_args()

    source_path = Path(args.source)
    destination_path = Path(args.destination)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=f".{destination_path.stem}.crc-repair.",
        suffix=destination_path.suffix,
        dir=destination_path.parent,
    )
    os.close(temp_fd)
    temp_path = Path(temp_name)
    copied = 0
    removed = 0
    try:
        with zipfile.ZipFile(source_path, "r") as source:
            with zipfile.ZipFile(temp_path, "w", allowZip64=True) as target:
                for info in source.infolist():
                    if info.filename == args.exclude:
                        removed += 1
                        continue
                    with source.open(info) as input_file, target.open(info, "w") as output_file:
                        shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
                    copied += 1
        if removed != 1:
            raise RuntimeError(f"expected to remove one member, removed {removed}")
        with zipfile.ZipFile(temp_path, "r") as check:
            corrupt = check.testzip()
            if corrupt is not None:
                raise RuntimeError(f"CRC failure remains in {corrupt}")
            comicinfo = [
                item
                for item in check.infolist()
                if Path(item.filename).name.casefold() == "comicinfo.xml"
            ]
            if len(comicinfo) != 1:
                raise RuntimeError(
                    f"expected one ComicInfo.xml, found {len(comicinfo)}"
                )
        shutil.copymode(source_path, temp_path)
        os.replace(temp_path, destination_path)
        print(
            json.dumps(
                {
                    "source": str(source_path),
                    "destination": str(destination_path),
                    "excluded": args.exclude,
                    "copied_members": copied,
                    "size": destination_path.stat().st_size,
                    "crc_valid": True,
                },
                indent=2,
            )
        )
        return 0
    finally:
        temp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
