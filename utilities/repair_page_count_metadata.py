#!/usr/bin/env python3
"""Repair ComicInfo page counts found by the page-integrity audit."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_xml(existing: bytes, actual: int) -> bytes:
    root = ET.fromstring(existing)
    page_count = root.find("PageCount")
    if page_count is None:
        page_count = ET.SubElement(root, "PageCount")
    page_count.text = str(actual)

    pages = root.find("Pages")
    if pages is not None and pages.findall("Page"):
        nodes_by_index = {}
        for node in list(pages.findall("Page")):
            raw_index = node.get("Image")
            if raw_index is None or not raw_index.isdigit():
                continue
            index = int(raw_index)
            if index >= actual or index in nodes_by_index:
                pages.remove(node)
            else:
                nodes_by_index[index] = node
        for index in range(actual):
            if index not in nodes_by_index:
                ET.SubElement(pages, "Page", {"Image": str(index)})
        pages[:] = sorted(
            pages,
            key=lambda node: int(node.get("Image", actual)),
        )

    if hasattr(ET, "indent"):
        ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def rewrite(path: Path, actual: int) -> None:
    temporary = None
    source = zipfile.ZipFile(path, "r")
    try:
        metadata = [
            info for info in source.infolist()
            if Path(info.filename).name.casefold() == "comicinfo.xml"
        ]
        if len(metadata) != 1:
            raise RuntimeError(f"expected one ComicInfo.xml, found {len(metadata)}")
        replacement = canonical_xml(source.read(metadata[0]), actual)
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{path.stem}.pagecount.",
            suffix=".cbz",
            dir=path.parent,
        )
        os.close(fd)
        temporary = Path(temporary_name)
        with zipfile.ZipFile(temporary, "w") as target:
            for info in source.infolist():
                if info is metadata[0]:
                    continue
                target.writestr(info, source.read(info.filename))
            target.writestr(
                "ComicInfo.xml",
                replacement,
                compress_type=zipfile.ZIP_DEFLATED,
            )
        with zipfile.ZipFile(temporary, "r") as check:
            if check.testzip() is not None:
                raise RuntimeError("rewritten archive failed CRC validation")
        shutil.copymode(path, temporary)
    except Exception:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise
    finally:
        try:
            source.close()
        except OSError as error:
            if error.errno != 5:
                raise
    try:
        if temporary is None:
            raise RuntimeError("temporary archive was not created")
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", required=True)
    parser.add_argument("--backup-root", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    report = json.loads(Path(args.report).read_text())
    targets = {}
    for record in report.get("findings", []):
        for finding in record.get("findings", []):
            if finding["reason"] in {
                "declared_page_count_mismatch",
                "comicinfo_page_nodes_mismatch",
            }:
                targets[record["path"]] = int(finding["actual"])

    backup_root = Path(args.backup_root)
    results = []
    failures = []
    for raw_path, actual in sorted(targets.items()):
        path = Path(raw_path).resolve()
        try:
            relative = path.relative_to(Path("/comics"))
            backup = backup_root / relative
            backup.parent.mkdir(parents=True, exist_ok=True)
            if backup.exists():
                raise RuntimeError(f"backup already exists: {backup}")
            shutil.copy2(path, backup)
            if sha256(path) != sha256(backup):
                raise RuntimeError("backup hash mismatch")
            rewrite(path, actual)
            results.append(
                {
                    "path": str(path),
                    "backup": str(backup),
                    "actual_page_count": actual,
                    "size": path.stat().st_size,
                }
            )
            print(f"repaired={len(results)}/{len(targets)} {path}", flush=True)
        except Exception as error:
            failures.append(
                {
                    "path": str(path),
                    "error": f"{type(error).__name__}: {error}",
                }
            )

    output = {
        "target_count": len(targets),
        "repaired_count": len(results),
        "failure_count": len(failures),
        "results": results,
        "failures": failures,
    }
    Path(args.output).write_text(json.dumps(output, indent=2) + "\n")
    print(json.dumps({key: output[key] for key in output if key.endswith("_count")}, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
