import csv
import importlib.util
import zipfile
from pathlib import Path

from PIL import Image


MODULE_PATH = Path(__file__).parents[1] / "utilities" / "audit_collection_quality.py"
SPEC = importlib.util.spec_from_file_location("audit_collection_quality", MODULE_PATH)
quality = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(quality)


def make_cbz(path: Path, dimensions=(1000, 1500), pages=5) -> None:
    temp = path.parent / "page.jpg"
    Image.new("RGB", dimensions, "white").save(temp, quality=85)
    comicinfo = """<ComicInfo><Series>Example</Series><Number>7</Number>
    <Volume>2024</Volume><Year>2024</Year><Publisher>Test</Publisher>
    <ScanInformation>Digital</ScanInformation><Web>https://example.test/7</Web>
    </ComicInfo>"""
    with zipfile.ZipFile(path, "w") as archive:
        for index in range(pages):
            archive.write(temp, f"{index:03}.jpg")
        archive.writestr("ComicInfo.xml", comicinfo)
    temp.unlink()


def test_interior_sample_indexes_excludes_cover_and_back() -> None:
    assert quality.interior_sample_indexes(0) == []
    assert quality.interior_sample_indexes(3) == [0, 1, 2]
    assert quality.interior_sample_indexes(20) == [1, 9, 18]


def test_quality_thresholds_and_actions() -> None:
    assert quality.quality_tier(800, 1200) == "very_low"
    assert quality.quality_tier(1000, 1500) == "low"
    assert quality.quality_tier(1200, 1800) == "standard"
    assert quality.quality_tier(1600, 2400) == "high"
    assert quality.quality_tier(2000, 3000) == "very_high"
    assert quality.upgrade_action("low", "ok") == "upgrade_likely"
    assert quality.upgrade_action("high", "error") == "repair_first"


def test_audit_archive_reads_metadata_and_page_metrics(tmp_path: Path) -> None:
    archive = tmp_path / "Example 007.cbz"
    make_cbz(archive)

    result = quality.audit_archive(archive, tmp_path)

    assert result["scan_status"] == "ok"
    assert result["comicinfo_status"] == "ok"
    assert result["series"] == "Example"
    assert result["number"] == "7"
    assert result["page_count"] == 5
    assert result["sample_count"] == 3
    assert result["median_short_edge"] == 1000
    assert result["median_long_edge"] == 1500
    assert result["quality_tier"] == "low"
    assert result["upgrade_action"] == "upgrade_likely"
    assert result["dominant_format"] == "JPEG"


def test_scan_and_csv_are_deterministic(tmp_path: Path) -> None:
    root = tmp_path / "comics"
    root.mkdir()
    make_cbz(root / "B.cbz", dimensions=(1600, 2400))
    make_cbz(root / "A.cbz", dimensions=(800, 1200))

    rows = quality.scan_collection(root, workers=2, progress_every=0)
    rows.sort(key=quality.candidate_sort_key)
    output = tmp_path / "inventory.csv"
    quality.write_csv(output, rows)

    with output.open(newline="", encoding="utf-8") as handle:
        written = list(csv.DictReader(handle))
    assert [row["relative_path"] for row in written] == ["A.cbz", "B.cbz"]
    assert written[0]["upgrade_action"] == "upgrade_first"
