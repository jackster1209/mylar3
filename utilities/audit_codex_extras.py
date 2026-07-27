#!/usr/bin/env python3
"""CRC and metadata audit for Codex comics outside Mylar's downloaded set."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import zipfile
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree as ET


URL_RE = re.compile(r"(?:^|/)4000-(\d+)(?:/|$)", re.IGNORECASE)
URN_RE = re.compile(r"\burn:comicvine:4000-(\d+)\b", re.IGNORECASE)
NOTE_RE = re.compile(
    r"using info from comic\s*vine.*?\[Issue ID (\d+)\]",
    re.IGNORECASE,
)


def ids_from_xml(root: ET.Element) -> set[str]:
    values = set()
    for field, patterns in (
        ("Web", (URL_RE,)),
        ("Notes", (URN_RE, NOTE_RE)),
    ):
        text = root.findtext(field) or ""
        for pattern in patterns:
            values.update(match.group(1) for match in pattern.finditer(text))
    return values


def inspect_cbz(path: Path) -> tuple[ET.Element, list[str]]:
    with zipfile.ZipFile(path, "r") as archive:
        corrupt = archive.testzip()
        if corrupt:
            raise RuntimeError(f"CRC failure in {corrupt}")
        names = [
            item.filename
            for item in archive.infolist()
            if Path(item.filename).name.casefold() == "comicinfo.xml"
        ]
        if len(names) != 1:
            raise RuntimeError(f"expected one ComicInfo.xml, found {len(names)}")
        return ET.fromstring(archive.read(names[0])), names


def inspect_cbr(path: Path) -> tuple[ET.Element, list[str]]:
    tested = subprocess.run(
        ["unrar", "t", "-idq", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if tested.returncode:
        raise RuntimeError(
            f"RAR integrity failure {tested.returncode}: {tested.stderr.strip()}"
        )
    listing = subprocess.run(
        ["unrar", "lb", str(path)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    names = [
        name for name in listing
        if Path(name).name.casefold() == "comicinfo.xml"
    ]
    if len(names) != 1:
        raise RuntimeError(f"expected one ComicInfo.xml, found {len(names)}")
    metadata = subprocess.run(
        ["unrar", "p", "-inul", str(path), names[0]],
        check=True,
        capture_output=True,
    ).stdout
    return ET.fromstring(metadata), names


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--reconciliation", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--progress-every", type=int, default=50)
    args = parser.parse_args()

    source = json.loads(Path(args.reconciliation).read_text())
    records = source["codex_extras"]
    failures = []
    missing_ids = []
    metadata = []
    for index, record in enumerate(records, start=1):
        path = Path(record["path"])
        try:
            if path.suffix.casefold() == ".cbz":
                root, _ = inspect_cbz(path)
            elif path.suffix.casefold() == ".cbr":
                root, _ = inspect_cbr(path)
            else:
                raise RuntimeError(f"unsupported archive type {path.suffix}")
            ids = sorted(ids_from_xml(root))
            result = {
                **record,
                "embedded_series": (root.findtext("Series") or "").strip(),
                "embedded_issue": (root.findtext("Number") or "").strip(),
                "embedded_comicvine_issue_ids": ids,
            }
            metadata.append(result)
            if not result["embedded_series"]:
                failures.append({**result, "reason": "missing_series"})
            elif len(ids) > 1:
                failures.append({**result, "reason": "conflicting_comicvine_ids"})
            elif not ids:
                missing_ids.append(result)
        except Exception as error:
            failures.append(
                {
                    **record,
                    "reason": "archive_or_metadata_failure",
                    "error": f"{type(error).__name__}: {error}",
                }
            )
        if args.progress_every and index % args.progress_every == 0:
            print(
                f"audited={index} failures={len(failures)} "
                f"without_ids={len(missing_ids)}",
                flush=True,
            )

    output = {
        "total_records": len(records),
        "valid_archive_records": len(records)
        - sum(
            item["reason"] == "archive_or_metadata_failure"
            for item in failures
        ),
        "failure_records": len(failures),
        "reason_counts": dict(Counter(item["reason"] for item in failures)),
        "missing_comicvine_id_records": len(missing_ids),
        "failures": failures,
        "missing_comicvine_ids": missing_ids,
        "metadata": metadata,
    }
    Path(args.output).write_text(json.dumps(output, indent=2) + "\n")
    print(
        json.dumps(
            {
                key: output[key]
                for key in (
                    "total_records",
                    "valid_archive_records",
                    "failure_records",
                    "reason_counts",
                    "missing_comicvine_id_records",
                )
            },
            indent=2,
        )
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
