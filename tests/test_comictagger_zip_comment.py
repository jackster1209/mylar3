import zipfile

from lib.comictaggerlib.comicapi.comicarchive import ZipArchiver


def test_write_zip_comment_accepts_text(tmp_path):
    archive_path = tmp_path / "issue.cbz"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("page.jpg", b"page")

    comment = "source: café"
    assert ZipArchiver(archive_path).writeZipComment(archive_path, comment)

    with zipfile.ZipFile(archive_path) as archive:
        assert archive.comment == comment.encode("utf-8")
