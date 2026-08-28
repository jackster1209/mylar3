#!/usr/bin/env python3
"""Fully test and decode selected Mylar issue archives."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import warnings
import zipfile
from pathlib import Path

import rarfile
from PIL import Image, ImageFile


IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff",
}
ImageFile.LOAD_TRUNCATED_IMAGES = False


def selected_rows(database: str, issue_ids: list[str]):
    database_uri = Path(database).resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True)
    try:
        placeholders = ",".join("?" for _ in issue_ids)
        for table in ("issues", "annuals"):
            query = f"""
                SELECT i.IssueID, c.ComicLocation, i.Location, i.Status
                FROM {table} i JOIN comics c ON c.ComicID=i.ComicID
                WHERE i.IssueID IN ({placeholders})
            """
            yield from connection.execute(query, issue_ids)
    finally:
        connection.close()


def open_archive(path: Path):
    if path.suffix.casefold() == ".cbr":
        return rarfile.RarFile(path)
    return zipfile.ZipFile(path)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", default="/config/mylar/mylar.db")
    parser.add_argument("--issue-id", action="append", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    records = []
    decoded_pages = 0
    rows = list(selected_rows(args.database, args.issue_id))
    found_ids = {str(row[0]) for row in rows}
    for missing in sorted(set(args.issue_id) - found_ids):
        records.append({"issue_id": missing, "failures": ["missing_database_row"]})

    for issue_id, comic_location, location, status in rows:
        path = Path(comic_location) / location
        failures = []
        page_count = 0
        if status != "Downloaded":
            failures.append(f"unexpected_status:{status}")
        if not path.is_file():
            failures.append("missing_file")
        else:
            try:
                with open_archive(path) as archive:
                    bad_member = archive.testzip() if isinstance(archive, zipfile.ZipFile) else None
                    if bad_member:
                        failures.append(f"crc_failure:{bad_member}")
                    members = [
                        info for info in archive.infolist()
                        if not info.is_dir()
                        and Path(info.filename).suffix.casefold() in IMAGE_EXTENSIONS
                    ]
                    page_count = len(members)
                    if not members:
                        failures.append("no_image_pages")
                    for info in members:
                        if info.file_size == 0:
                            failures.append(f"zero_size_page:{info.filename}")
                            continue
                        try:
                            with archive.open(info) as source:
                                with warnings.catch_warnings():
                                    warnings.simplefilter("ignore")
                                    with Image.open(source) as image:
                                        image.load()
                                        decoded_pages += 1
                        except Exception as error:
                            failures.append(
                                f"decode_failure:{info.filename}:"
                                f"{type(error).__name__}:{error}"
                            )
            except Exception as error:
                failures.append(f"archive_failure:{type(error).__name__}:{error}")
        records.append(
            {
                "issue_id": str(issue_id),
                "path": os.fspath(path),
                "page_count": page_count,
                "failures": failures,
            }
        )

    output = {
        "requested_issues": len(args.issue_id),
        "found_issues": len(rows),
        "decoded_pages": decoded_pages,
        "failure_archives": sum(bool(record["failures"]) for record in records),
        "records": records,
    }
    Path(args.output).write_text(json.dumps(output, indent=2) + "\n")
    print(json.dumps({key: value for key, value in output.items() if key != "records"}, indent=2))
    return 1 if output["failure_archives"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
