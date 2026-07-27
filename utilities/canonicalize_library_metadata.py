#!/usr/bin/env python3
"""Canonicalize failed library archives using an audit report as authority."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET


COMICINFO = "ComicInfo.xml"


def set_text(root: ET.Element, name: str, value: str) -> None:
    node = root.find(name)
    if node is None:
        node = ET.SubElement(root, name)
    node.text = value


def canonical_xml(existing: bytes | None, record: dict) -> bytes:
    try:
        root = ET.fromstring(existing) if existing else ET.Element("ComicInfo")
    except ET.ParseError:
        root = ET.Element("ComicInfo")
    if root.tag != "ComicInfo":
        root = ET.Element("ComicInfo")

    issue_id = str(record["issue_id"])
    set_text(root, "Series", str(record["expected_series"]))
    set_text(root, "Number", str(record["issue_number"]))
    set_text(
        root,
        "Web",
        f"https://comicvine.gamespot.com/issue/4000-{issue_id}/",
    )
    urn = f"urn:comicvine:4000-{issue_id}"
    notes = root.find("Notes")
    current_notes = (notes.text or "").strip() if notes is not None else ""
    current_notes = re.sub(
        r"Tagged by Mylar using info from comicvine\s*"
        r"\[Issue ID \d+\]\s*",
        "",
        current_notes,
        flags=re.IGNORECASE,
    )
    current_notes = re.sub(
        r"Tagged with[^\n]*using info from Comic\s*Vine[^\n]*"
        r"\[Issue ID \d+\]\s*",
        "",
        current_notes,
        flags=re.IGNORECASE,
    )
    current_notes = re.sub(
        r"\burn:comicvine:4000-\d+\b",
        "",
        current_notes,
        flags=re.IGNORECASE,
    ).strip()
    mylar_note = (
        f"Tagged by Mylar using info from comicvine "
        f"[Issue ID {issue_id}] {urn}"
    )
    set_text(root, "Notes", f"{current_notes}\n{mylar_note}".strip())
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def existing_comicinfo(archive: zipfile.ZipFile) -> bytes | None:
    for info in archive.infolist():
        if Path(info.filename).name.casefold() == COMICINFO.casefold():
            with archive.open(info) as source:
                return source.read()
    return None


def rewrite_cbz(path: Path, record: dict) -> tuple[Path, int]:
    temp_fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.stem}.metadata.",
        suffix=".cbz",
        dir=path.parent,
    )
    os.close(temp_fd)
    temp_path = Path(temp_name)
    removed = 0
    try:
        with zipfile.ZipFile(path, "r") as source:
            metadata = canonical_xml(existing_comicinfo(source), record)
            with zipfile.ZipFile(temp_path, "w", allowZip64=True) as target:
                for info in source.infolist():
                    if Path(info.filename).name.casefold() == COMICINFO.casefold():
                        removed += 1
                        continue
                    with source.open(info) as input_file, target.open(info, "w") as output_file:
                        shutil.copyfileobj(input_file, output_file, length=1024 * 1024)
                target.writestr(COMICINFO, metadata, compress_type=zipfile.ZIP_DEFLATED)
        with zipfile.ZipFile(temp_path, "r") as check:
            if check.testzip() is not None:
                raise RuntimeError("CRC validation failed")
            matches = [
                item
                for item in check.infolist()
                if Path(item.filename).name.casefold() == COMICINFO.casefold()
            ]
            if len(matches) != 1:
                raise RuntimeError(f"expected one ComicInfo.xml, found {len(matches)}")
            canonical_xml(check.read(matches[0]), record)
        shutil.copymode(path, temp_path)
        os.replace(temp_path, path)
        return path, removed
    finally:
        temp_path.unlink(missing_ok=True)


def convert_cbr(path: Path, record: dict) -> tuple[Path, int]:
    with tempfile.TemporaryDirectory(prefix="mylar-cbr-") as extract_dir:
        subprocess.run(
            ["unrar", "x", "-idq", str(path), extract_dir],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        target = path.with_suffix(".cbz")
        temp_fd, temp_name = tempfile.mkstemp(
            prefix=f".{target.stem}.convert.",
            suffix=".cbz",
            dir=target.parent,
        )
        os.close(temp_fd)
        temp_path = Path(temp_name)
        try:
            root = Path(extract_dir)
            entries = sorted(item for item in root.rglob("*") if item.is_file())
            old_metadata = None
            with zipfile.ZipFile(temp_path, "w", allowZip64=True) as archive:
                for item in entries:
                    relative = item.relative_to(root).as_posix()
                    if Path(relative).name.casefold() == COMICINFO.casefold():
                        if old_metadata is None:
                            old_metadata = item.read_bytes()
                        continue
                    archive.write(item, relative, compress_type=zipfile.ZIP_DEFLATED)
                archive.writestr(
                    COMICINFO,
                    canonical_xml(old_metadata, record),
                    compress_type=zipfile.ZIP_DEFLATED,
                )
            with zipfile.ZipFile(temp_path, "r") as check:
                if check.testzip() is not None:
                    raise RuntimeError("converted CBZ failed CRC validation")
            shutil.copymode(path, temp_path)
            os.replace(temp_path, target)
            path.unlink()
            return target, 1 if old_metadata else 0
        finally:
            temp_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    report = json.loads(Path(args.report).read_text())
    results = []
    failures = []
    records = report.get("failures", [])
    for index, record in enumerate(records, start=1):
        path = Path(record["path"])
        try:
            if path.suffix.casefold() == ".cbr":
                new_path, removed = convert_cbr(path, record)
                action = "converted_cbr"
            else:
                new_path, removed = rewrite_cbz(path, record)
                action = "rewrote_cbz"
            results.append(
                {
                    "issue_id": record["issue_id"],
                    "old_path": str(path),
                    "new_path": str(new_path),
                    "action": action,
                    "removed_comicinfo_entries": removed,
                    "size": new_path.stat().st_size,
                }
            )
            print(f"[{index}/{len(records)}] {record['issue_id']} {action}", flush=True)
        except Exception as error:
            failures.append(
                {
                    "issue_id": record["issue_id"],
                    "path": str(path),
                    "error": f"{type(error).__name__}: {error}",
                }
            )
            print(
                f"[{index}/{len(records)}] {record['issue_id']} FAILED: {error}",
                flush=True,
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
