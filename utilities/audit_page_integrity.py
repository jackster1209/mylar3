#!/usr/bin/env python3
"""Audit CBZ page structure and fully decode representative pages."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import warnings
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image, ImageFile


IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff",
}
IGNORED_NAMES = {".ds_store", "thumbs.db"}
FINAL_NUMBER_RE = re.compile(r"(\d{1,4})(?!.*\d)")
ImageFile.LOAD_TRUNCATED_IMAGES = False


def sample_indexes(count: int) -> list[int]:
    return sorted({0, count // 2, count - 1}) if count else []


def read_paths(db_path: str) -> list[str]:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    return [
        str(row[0])
        for row in connection.execute(
            "SELECT path FROM codex_comic ORDER BY path"
        )
    ]


def sequence_warning(image_infos: list[zipfile.ZipInfo]) -> dict | None:
    values = []
    for info in image_infos:
        match = FINAL_NUMBER_RE.search(Path(info.filename).stem)
        if match:
            values.append(int(match.group(1)))
    if len(values) < 5 or len(values) / len(image_infos) < 0.8:
        return None
    unique = sorted(set(values))
    if len(unique) < 5:
        return None
    expected = set(range(unique[0], unique[-1] + 1))
    missing = sorted(expected - set(unique))
    if not missing:
        return None
    return {
        "parsed_page_numbers": len(values),
        "range": [unique[0], unique[-1]],
        "missing_numbers": missing[:25],
        "missing_number_count": len(missing),
    }


def audit_archive(path: Path) -> tuple[list[dict], list[dict], dict]:
    failures = []
    findings = []
    summary = {"path": str(path)}
    try:
        with zipfile.ZipFile(path, "r") as archive:
            infos = [
                info
                for info in archive.infolist()
                if not info.is_dir()
                and Path(info.filename).name.casefold() not in IGNORED_NAMES
            ]
            image_infos = [
                info
                for info in infos
                if Path(info.filename).suffix.casefold() in IMAGE_EXTENSIONS
            ]
            summary["member_count"] = len(infos)
            summary["image_count"] = len(image_infos)
            if not image_infos:
                failures.append({"reason": "no_image_pages"})
                return failures, findings, summary

            zero_pages = [
                info.filename for info in image_infos if info.file_size == 0
            ]
            if zero_pages:
                failures.append(
                    {"reason": "zero_size_pages", "members": zero_pages}
                )

            folded_names = Counter(
                info.filename.casefold() for info in image_infos
            )
            duplicate_names = sorted(
                name for name, count in folded_names.items() if count > 1
            )
            if duplicate_names:
                failures.append(
                    {
                        "reason": "duplicate_page_names",
                        "members": duplicate_names,
                    }
                )

            crc_groups = defaultdict(list)
            for info in image_infos:
                crc_groups[(info.CRC, info.file_size)].append(info.filename)
            duplicate_contents = [
                names for names in crc_groups.values() if len(names) > 1
            ]
            if duplicate_contents:
                findings.append(
                    {
                        "reason": "duplicate_page_content",
                        "groups": duplicate_contents[:10],
                        "group_count": len(duplicate_contents),
                    }
                )

            comicinfo = [
                info
                for info in infos
                if Path(info.filename).name.casefold() == "comicinfo.xml"
            ]
            if len(comicinfo) != 1:
                failures.append(
                    {
                        "reason": "comicinfo_count",
                        "count": len(comicinfo),
                        "members": [info.filename for info in comicinfo],
                    }
                )
            else:
                try:
                    root = ET.fromstring(archive.read(comicinfo[0]))
                    declared_text = (root.findtext("PageCount") or "").strip()
                    declared = int(declared_text) if declared_text.isdigit() else None
                    page_nodes = len(root.findall("./Pages/Page"))
                    summary["declared_page_count"] = declared
                    summary["comicinfo_page_nodes"] = page_nodes
                    if declared is not None and declared != len(image_infos):
                        findings.append(
                            {
                                "reason": "declared_page_count_mismatch",
                                "declared": declared,
                                "actual": len(image_infos),
                            }
                        )
                    if page_nodes and page_nodes != len(image_infos):
                        findings.append(
                            {
                                "reason": "comicinfo_page_nodes_mismatch",
                                "declared": page_nodes,
                                "actual": len(image_infos),
                            }
                        )
                except (ET.ParseError, UnicodeError, ValueError) as error:
                    failures.append(
                        {
                            "reason": "malformed_comicinfo",
                            "error": f"{type(error).__name__}: {error}",
                        }
                    )

            sequence = sequence_warning(image_infos)
            if sequence:
                findings.append({"reason": "page_number_gaps", **sequence})

            decoded = []
            for index in sample_indexes(len(image_infos)):
                info = image_infos[index]
                try:
                    with archive.open(info) as source:
                        with warnings.catch_warnings():
                            warnings.simplefilter("error")
                            with Image.open(source) as image:
                                image.load()
                                width, height = image.size
                                decoded.append(
                                    {
                                        "member": info.filename,
                                        "width": width,
                                        "height": height,
                                        "format": image.format,
                                    }
                                )
                                if width < 300 or height < 300:
                                    findings.append(
                                        {
                                            "reason": "small_sampled_page",
                                            "member": info.filename,
                                            "width": width,
                                            "height": height,
                                        }
                                    )
                except Exception as error:
                    failures.append(
                        {
                            "reason": "sample_page_decode_failure",
                            "member": info.filename,
                            "error": f"{type(error).__name__}: {error}",
                        }
                    )
            summary["decoded_samples"] = decoded
    except Exception as error:
        failures.append(
            {
                "reason": "archive_open_failure",
                "error": f"{type(error).__name__}: {error}",
            }
        )
    return failures, findings, summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--progress-every", type=int, default=100)
    args = parser.parse_args()

    paths = read_paths(args.db)
    failures = []
    findings = []
    total_images = 0
    decoded_samples = 0
    for index, raw_path in enumerate(paths, start=1):
        path = Path(raw_path)
        archive_failures, archive_findings, summary = audit_archive(path)
        total_images += summary.get("image_count", 0)
        decoded_samples += len(summary.get("decoded_samples", []))
        if archive_failures:
            failures.append(
                {
                    "path": str(path),
                    "failures": archive_failures,
                    "summary": summary,
                }
            )
        if archive_findings:
            findings.append(
                {
                    "path": str(path),
                    "findings": archive_findings,
                    "summary": summary,
                }
            )
        if args.progress_every and index % args.progress_every == 0:
            print(
                f"audited={index} failures={len(failures)} "
                f"findings={len(findings)} samples={decoded_samples}",
                file=sys.stderr,
                flush=True,
            )

    output = {
        "total_archives": len(paths),
        "total_image_pages": total_images,
        "decoded_sample_pages": decoded_samples,
        "failure_archives": len(failures),
        "finding_archives": len(findings),
        "failure_reason_counts": dict(
            Counter(
                failure["reason"]
                for record in failures
                for failure in record["failures"]
            )
        ),
        "finding_reason_counts": dict(
            Counter(
                finding["reason"]
                for record in findings
                for finding in record["findings"]
            )
        ),
        "failures": failures,
        "findings": findings,
    }
    Path(args.output).write_text(json.dumps(output, indent=2) + "\n")
    print(
        json.dumps(
            {
                key: output[key]
                for key in (
                    "total_archives",
                    "total_image_pages",
                    "decoded_sample_pages",
                    "failure_archives",
                    "finding_archives",
                    "failure_reason_counts",
                    "finding_reason_counts",
                )
            },
            indent=2,
        )
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
