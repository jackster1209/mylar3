#!/usr/bin/env python3
"""Repair the reviewed Codex-only archive targets."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from canonicalize_library_metadata import convert_cbr, rewrite_cbz, set_text


def rewrite_collected_edition(path: Path, record: dict) -> Path:
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.stem}.collection.",
        suffix=".cbz",
        dir=path.parent,
    )
    os.close(temp_fd)
    temp_path = Path(temp_name)
    try:
        with zipfile.ZipFile(path, "r") as source:
            selected = next(
                (
                    item
                    for item in source.infolist()
                    if item.filename == record["metadata_member"]
                ),
                None,
            )
            if selected is None:
                raise RuntimeError("selected ComicInfo.xml member is missing")
            root = ET.fromstring(source.read(selected))
            set_text(root, "Series", record["expected_series"])
            set_text(root, "Number", record.get("issue_number", "None"))
            if record.get("title"):
                set_text(root, "Title", record["title"])
            if record.get("year"):
                set_text(root, "Year", record["year"])
            metadata = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            with zipfile.ZipFile(temp_path, "w", allowZip64=True) as target:
                for info in source.infolist():
                    if Path(info.filename).name.casefold() == "comicinfo.xml":
                        continue
                    with source.open(info) as input_file, target.open(info, "w") as output_file:
                        shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
                target.writestr(
                    "ComicInfo.xml",
                    metadata,
                    compress_type=zipfile.ZIP_DEFLATED,
                )
        with zipfile.ZipFile(temp_path, "r") as check:
            if check.testzip() is not None:
                raise RuntimeError("CRC validation failed")
            metadata_names = [
                item
                for item in check.infolist()
                if Path(item.filename).name.casefold() == "comicinfo.xml"
            ]
            if len(metadata_names) != 1:
                raise RuntimeError("canonical ComicInfo.xml count is not one")
        shutil.copymode(path, temp_path)
        os.replace(temp_path, path)
        return path
    finally:
        temp_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    records = json.loads(Path(args.manifest).read_text())["failures"]
    results = []
    failures = []
    for index, record in enumerate(records, start=1):
        path = Path(record["path"])
        try:
            if record["action"] == "collected_edition":
                new_path = rewrite_collected_edition(path, record)
            elif path.suffix.casefold() == ".cbr":
                new_path, _ = convert_cbr(path, record)
            else:
                new_path, _ = rewrite_cbz(path, record)
            results.append(
                {
                    "old_path": str(path),
                    "new_path": str(new_path),
                    "action": record["action"],
                    "size": new_path.stat().st_size,
                }
            )
            print(f"[{index}/{len(records)}] {new_path}", flush=True)
        except Exception as error:
            failures.append(
                {
                    "path": str(path),
                    "error": f"{type(error).__name__}: {error}",
                }
            )
    output = {
        "input_count": len(records),
        "repaired_count": len(results),
        "failure_count": len(failures),
        "results": results,
        "failures": failures,
    }
    Path(args.output).write_text(json.dumps(output, indent=2) + "\n")
    print(json.dumps({key: output[key] for key in output if key.endswith("count")}, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
