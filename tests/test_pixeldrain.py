from types import SimpleNamespace

from mylar.downloaders import pixeldrain


def test_pixeldrain_rejects_error_body_with_wrong_size(monkeypatch, tmp_path):
    class Response:
        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield b'{"success": false, "value": "rate_limited"}'

        def close(self):
            return None

    class FakeDB:
        def upsert(self, *args, **kwargs):
            return None

    downloader = pixeldrain.PixelDrain.__new__(pixeldrain.PixelDrain)
    downloader.dl_location = str(tmp_path)
    downloader.headers = {}
    downloader.session = SimpleNamespace(get=lambda *args, **kwargs: Response())
    downloader.id = 'release-comic'
    monkeypatch.setattr(pixeldrain.db, 'DBConnection', lambda: FakeDB())
    monkeypatch.setattr(pixeldrain.logger, 'fdebug', lambda *args, **kwargs: None)
    monkeypatch.setattr(pixeldrain.logger, 'warn', lambda *args, **kwargs: None)

    result = downloader.pixel_ddl(
        'pixel-id',
        {'filename': 'Series 001.cbz', 'filesize': 1024},
        'issue-id',
    )

    assert result['success'] is False
    assert result['link_type_failure'] == 'GC-Pixel'
    assert not (tmp_path / 'Series 001[__issue-id__].cbz').exists()
