#!/usr/bin/env python3
"""Build a read-only, sortable quality inventory for a CBZ collection.

The audit measures representative interior pages instead of trusting archive
size or release names.  It never writes to the comic archives.
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
import warnings
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image, ImageFile


IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".gif",
    ".bmp",
    ".tif",
    ".tiff",
}
IGNORED_NAMES = {".ds_store", "thumbs.db"}
METADATA_FIELDS = (
    "Series",
    "Number",
    "Volume",
    "Year",
    "Publisher",
    "ScanInformation",
    "Web",
)
CSV_FIELDS = (
    "upgrade_action",
    "quality_tier",
    "series",
    "number",
    "volume",
    "year",
    "publisher",
    "path",
    "relative_path",
    "archive_mib",
    "page_count",
    "sample_count",
    "median_short_edge",
    "median_long_edge",
    "minimum_short_edge",
    "minimum_long_edge",
    "median_megapixels",
    "median_encoded_kib_per_megapixel",
    "dominant_format",
    "scan_information",
    "web",
    "comicinfo_status",
    "scan_status",
    "error",
)
TIER_ORDER = {
    "very_low": 0,
    "low": 1,
    "standard": 2,
    "high": 3,
    "very_high": 4,
    "unknown": 5,
}
ACTION_ORDER = {
    "repair_first": 0,
    "upgrade_first": 1,
    "upgrade_likely": 2,
    "compare_release": 3,
    "probably_keep": 4,
    "unknown": 5,
}
ImageFile.LOAD_TRUNCATED_IMAGES = False


def interior_sample_indexes(count: int) -> list[int]:
    """Return up to three deterministic interior-page indexes."""
    if count <= 3:
        return list(range(count))
    first = 1
    last = count - 2
    return sorted({first, (first + last) // 2, last})


def quality_tier(short_edge: int | None, long_edge: int | None) -> str:
    """Classify median page dimensions using transparent absolute thresholds."""
    if short_edge is None or long_edge is None:
        return "unknown"
    if short_edge >= 2000 and long_edge >= 3000:
        return "very_high"
    if short_edge >= 1600 and long_edge >= 2400:
        return "high"
    if short_edge >= 1200 and long_edge >= 1800:
        return "standard"
    if short_edge >= 900 and long_edge >= 1350:
        return "low"
    return "very_low"


def upgrade_action(tier: str, scan_status: str) -> str:
    if scan_status != "ok":
        return "repair_first"
    return {
        "very_low": "upgrade_first",
        "low": "upgrade_likely",
        "standard": "compare_release",
        "high": "probably_keep",
        "very_high": "probably_keep",
    }.get(tier, "unknown")


def _metadata(archive: zipfile.ZipFile, infos: list[zipfile.ZipInfo]) -> tuple[dict, str]:
    comicinfo = [
        info for info in infos
        if Path(info.filename).name.casefold() == "comicinfo.xml"
    ]
    if not comicinfo:
        return {}, "missing"
    if len(comicinfo) != 1:
        return {}, "multiple"
    try:
        root = ET.fromstring(archive.read(comicinfo[0]))
    except (ET.ParseError, UnicodeError, ValueError):
        return {}, "malformed"
    return {
        field: (root.findtext(field) or "").strip()
        for field in METADATA_FIELDS
    }, "ok"


def audit_archive(path: Path, root: Path) -> dict:
    result = {
        "path": str(path),
        "relative_path": str(path.relative_to(root)),
        "archive_mib": round(path.stat().st_size / (1024 * 1024), 2),
        "page_count": 0,
        "sample_count": 0,
        "median_short_edge": None,
        "median_long_edge": None,
        "minimum_short_edge": None,
        "minimum_long_edge": None,
        "median_megapixels": None,
        "median_encoded_kib_per_megapixel": None,
        "dominant_format": "",
        "series": "",
        "number": "",
        "volume": "",
        "year": "",
        "publisher": "",
        "scan_information": "",
        "web": "",
        "comicinfo_status": "unknown",
        "scan_status": "ok",
        "error": "",
    }
    try:
        with zipfile.ZipFile(path, "r") as archive:
            infos = [
                info for info in archive.infolist()
                if not info.is_dir()
                and Path(info.filename).name.casefold() not in IGNORED_NAMES
            ]
            image_infos = [
                info for info in infos
                if Path(info.filename).suffix.casefold() in IMAGE_EXTENSIONS
            ]
            result["page_count"] = len(image_infos)
            metadata, metadata_status = _metadata(archive, infos)
            result["comicinfo_status"] = metadata_status
            for field in METADATA_FIELDS:
                key = field.lower().replace("information", "_information")
                result[key] = metadata.get(field, "")
            if not image_infos:
                raise ValueError("archive contains no image pages")

            samples = []
            for index in interior_sample_indexes(len(image_infos)):
                info = image_infos[index]
                with archive.open(info) as source:
                    with warnings.catch_warnings():
                        # Broken EXIF blocks are common and do not invalidate the
                        # image dimensions used by this quality audit.
                        warnings.simplefilter("ignore")
                        with Image.open(source) as image:
                            # Header parsing is sufficient for dimensions and format.
                            # Full pixel decoding belongs to the integrity auditor.
                            width, height = image.size
                            short, long = sorted((width, height))
                            megapixels = width * height / 1_000_000
                            samples.append({
                                "short": short,
                                "long": long,
                                "megapixels": megapixels,
                                "encoded_kib_per_megapixel": (
                                    info.file_size / 1024 / megapixels
                                    if megapixels else 0
                                ),
                                "format": (image.format or "unknown").upper(),
                            })
            result["sample_count"] = len(samples)
            result["median_short_edge"] = round(statistics.median(s["short"] for s in samples))
            result["median_long_edge"] = round(statistics.median(s["long"] for s in samples))
            result["minimum_short_edge"] = min(s["short"] for s in samples)
            result["minimum_long_edge"] = min(s["long"] for s in samples)
            result["median_megapixels"] = round(
                statistics.median(s["megapixels"] for s in samples), 2
            )
            result["median_encoded_kib_per_megapixel"] = round(
                statistics.median(s["encoded_kib_per_megapixel"] for s in samples), 1
            )
            result["dominant_format"] = Counter(
                s["format"] for s in samples
            ).most_common(1)[0][0]
    except Exception as error:
        result["scan_status"] = "error"
        result["error"] = f"{type(error).__name__}: {error}"

    result["quality_tier"] = quality_tier(
        result["median_short_edge"], result["median_long_edge"]
    )
    result["upgrade_action"] = upgrade_action(
        result["quality_tier"], result["scan_status"]
    )
    return result


def candidate_sort_key(row: dict) -> tuple:
    return (
        ACTION_ORDER.get(row["upgrade_action"], 99),
        TIER_ORDER.get(row["quality_tier"], 99),
        row["median_short_edge"] if row["median_short_edge"] is not None else -1,
        row["median_long_edge"] if row["median_long_edge"] is not None else -1,
        row["relative_path"].casefold(),
    )


def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def scan_collection(root: Path, workers: int, progress_every: int,
                    limit: int | None = None) -> list[dict]:
    paths = sorted(
        (path for path in root.rglob("*") if path.suffix.casefold() == ".cbz"),
        key=lambda path: str(path).casefold(),
    )
    if limit is not None:
        paths = paths[:limit]
    rows = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for index, row in enumerate(
            executor.map(lambda path: audit_archive(path, root), paths), start=1
        ):
            rows.append(row)
            if progress_every and index % progress_every == 0:
                print(f"scanned={index}/{len(paths)}", file=sys.stderr, flush=True)
    return rows


def build_summary(rows: list[dict], root: Path) -> dict:
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "collection_root": str(root),
        "archive_count": len(rows),
        "total_size_gib": round(sum(row["archive_mib"] for row in rows) / 1024, 2),
        "quality_tier_counts": dict(Counter(row["quality_tier"] for row in rows)),
        "upgrade_action_counts": dict(Counter(row["upgrade_action"] for row in rows)),
        "scan_status_counts": dict(Counter(row["scan_status"] for row in rows)),
        "comicinfo_status_counts": dict(Counter(row["comicinfo_status"] for row in rows)),
        "thresholds": {
            "very_high": "short edge >= 2000 and long edge >= 3000",
            "high": "short edge >= 1600 and long edge >= 2400",
            "standard": "short edge >= 1200 and long edge >= 1800",
            "low": "short edge >= 900 and long edge >= 1350",
            "very_low": "below the low threshold",
        },
        "method": (
            "Median dimensions from up to three interior-page image headers. Archive "
            "size and compression density are descriptive only and do not set the tier."
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--progress-every", type=int, default=100)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    root = args.root.resolve()
    if not root.is_dir():
        parser.error(f"collection root is not a directory: {root}")
    if args.workers < 1:
        parser.error("--workers must be at least 1")

    rows = scan_collection(root, args.workers, args.progress_every, args.limit)
    rows.sort(key=candidate_sort_key)
    candidates = [
        row for row in rows
        if row["upgrade_action"] in {
            "repair_first", "upgrade_first", "upgrade_likely", "compare_release"
        }
    ]
    args.output_dir.mkdir(parents=True, exist_ok=True)
    write_csv(args.output_dir / "quality_inventory.csv", rows)
    write_csv(args.output_dir / "upgrade_candidates.csv", candidates)
    summary = build_summary(rows, root)
    (args.output_dir / "summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, indent=2))
    return 1 if summary["scan_status_counts"].get("error", 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
