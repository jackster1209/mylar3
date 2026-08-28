#!/usr/bin/env python3
"""Fully decode every page in archives flagged by the sampled audit."""

from __future__ import annotations

import argparse
import json
import sys
import warnings
import zipfile
from collections import Counter
from pathlib import Path

from PIL import Image, ImageFile


IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff",
}
ImageFile.LOAD_TRUNCATED_IMAGES = False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--progress-every", type=int, default=10)
    args = parser.parse_args()

    initial = json.loads(Path(args.input).read_text())
    paths = [record["path"] for record in initial["failures"]]
    failures = []
    decoded_pages = 0
    for index, raw_path in enumerate(paths, start=1):
        path = Path(raw_path)
        archive_failures = []
        page_count = 0
        try:
            with zipfile.ZipFile(path, "r") as archive:
                images = [
                    info
                    for info in archive.infolist()
                    if not info.is_dir()
                    and Path(info.filename).suffix.casefold()
                    in IMAGE_EXTENSIONS
                ]
                page_count = len(images)
                if not images:
                    archive_failures.append({"reason": "no_image_pages"})
                for info in images:
                    if info.file_size == 0:
                        archive_failures.append(
                            {
                                "reason": "zero_size_page",
                                "member": info.filename,
                            }
                        )
                        continue
                    try:
                        with archive.open(info) as source:
                            with warnings.catch_warnings():
                                warnings.simplefilter("ignore")
                                with Image.open(source) as image:
                                    image.load()
                                    decoded_pages += 1
                    except Exception as error:
                        archive_failures.append(
                            {
                                "reason": "page_decode_failure",
                                "member": info.filename,
                                "error": f"{type(error).__name__}: {error}",
                            }
                        )
        except Exception as error:
            archive_failures.append(
                {
                    "reason": "archive_open_failure",
                    "error": f"{type(error).__name__}: {error}",
                }
            )
        if archive_failures:
            failures.append(
                {
                    "path": str(path),
                    "page_count": page_count,
                    "failures": archive_failures,
                }
            )
        if args.progress_every and index % args.progress_every == 0:
            print(
                f"decoded_archives={index}/{len(paths)} "
                f"failures={len(failures)} pages={decoded_pages}",
                file=sys.stderr,
                flush=True,
            )

    output = {
        "input_archives": len(paths),
        "decoded_pages": decoded_pages,
        "failure_archives": len(failures),
        "failure_pages": sum(
            len(record["failures"]) for record in failures
        ),
        "failure_reason_counts": dict(
            Counter(
                failure["reason"]
                for record in failures
                for failure in record["failures"]
            )
        ),
        "failures": failures,
    }
    Path(args.output).write_text(json.dumps(output, indent=2) + "\n")
    print(
        json.dumps(
            {
                key: output[key]
                for key in (
                    "input_archives",
                    "decoded_pages",
                    "failure_archives",
                    "failure_pages",
                    "failure_reason_counts",
                )
            },
            indent=2,
        )
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
