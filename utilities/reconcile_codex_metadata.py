#!/usr/bin/env python3
"""Reconcile Mylar downloaded files with Codex ComicVine identifiers."""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path


def mylar_records(connection: sqlite3.Connection) -> dict[str, dict]:
    query = (
        "SELECT c.ComicID, c.ComicName, c.ComicLocation, "
        "i.IssueID, i.Issue_Number, i.Location "
        "FROM comics c JOIN {table} i ON i.ComicID=c.ComicID "
        "WHERE i.Status='Downloaded' AND i.Location IS NOT NULL"
    )
    records = {}
    for table in ("issues", "annuals"):
        sql = query.format(table=table)
        if table == "annuals":
            sql += " AND NOT i.Deleted"
        for comic_id, name, root, issue_id, number, location in connection.execute(sql):
            path = Path(str(location))
            if not path.is_absolute():
                path = Path(str(root)) / path
            records[str(path)] = {
                "comic_id": str(comic_id),
                "series": str(name),
                "issue_id": str(issue_id),
                "issue_number": str(number),
                "path": str(path),
                "table": table,
            }
    return records


def codex_records(connection: sqlite3.Connection) -> dict[str, dict]:
    identifiers = defaultdict(set)
    sql = (
        "SELECT ci.comic_id, i.key "
        "FROM codex_comic_identifiers ci "
        "JOIN codex_identifier i ON i.id=ci.identifier_id "
        "JOIN codex_identifiersource s ON s.id=i.source_id "
        "WHERE s.name='comicvine' AND i.id_type='comic'"
    )
    for comic_id, key in connection.execute(sql):
        identifiers[int(comic_id)].add(str(key))

    records = {}
    for comic_id, path, series, number, file_type in connection.execute(
        "SELECT c.id, c.path, s.name, c.issue_number, c.file_type "
        "FROM codex_comic c LEFT JOIN codex_series s ON s.id=c.series_id"
    ):
        records[str(path)] = {
            "comic_id": int(comic_id),
            "path": str(path),
            "series": series,
            "issue_number": number,
            "file_type": file_type,
            "comicvine_issue_ids": sorted(identifiers[int(comic_id)]),
        }
    return records


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mylar-db", required=True)
    parser.add_argument("--codex-db", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    mylar_db = sqlite3.connect(f"file:{args.mylar_db}?mode=ro", uri=True)
    codex_db = sqlite3.connect(f"file:{args.codex_db}?mode=ro", uri=True)
    expected = mylar_records(mylar_db)
    indexed = codex_records(codex_db)

    missing_paths = []
    identifier_mismatches = []
    matched = 0
    for path, record in sorted(expected.items()):
        codex = indexed.get(path)
        if codex is None:
            missing_paths.append(record)
            continue
        if record["issue_id"] not in codex["comicvine_issue_ids"]:
            identifier_mismatches.append(
                {
                    **record,
                    "codex_comic_id": codex["comic_id"],
                    "codex_comicvine_issue_ids": codex["comicvine_issue_ids"],
                }
            )
            continue
        matched += 1

    extra_paths = [
        record for path, record in sorted(indexed.items()) if path not in expected
    ]
    duplicate_counts = Counter(record["path"] for record in indexed.values())
    output = {
        "mylar_downloaded_count": len(expected),
        "codex_comic_count": len(indexed),
        "matched_count": matched,
        "missing_path_count": len(missing_paths),
        "identifier_mismatch_count": len(identifier_mismatches),
        "codex_extra_count": len(extra_paths),
        "codex_extra_without_comicvine_count": sum(
            not record["comicvine_issue_ids"] for record in extra_paths
        ),
        "duplicate_codex_paths": sorted(
            path for path, count in duplicate_counts.items() if count > 1
        ),
        "missing_paths": missing_paths,
        "identifier_mismatches": identifier_mismatches,
        "codex_extras": extra_paths,
    }
    Path(args.output).write_text(json.dumps(output, indent=2) + "\n")
    print(
        json.dumps(
            {
                key: value
                for key, value in output.items()
                if key.endswith("_count") or key == "duplicate_codex_paths"
            },
            indent=2,
        )
    )
    return 1 if missing_paths or identifier_mismatches else 0


if __name__ == "__main__":
    raise SystemExit(main())
