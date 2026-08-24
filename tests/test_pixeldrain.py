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


def test_pixeldrain_reuses_a_complete_validated_file(monkeypatch, tmp_path):
    class FakeDB:
        def upsert(self, *args, **kwargs):
            return None

    target = tmp_path / 'Series 001[__issue-id__].cbz'
    target.write_bytes(b'valid')
    downloader = pixeldrain.PixelDrain.__new__(pixeldrain.PixelDrain)
    downloader.dl_location = str(tmp_path)
    downloader.id = 'release-comic'
    downloader.session = SimpleNamespace(
        get=lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError('complete files must not be downloaded again')
        )
    )
    monkeypatch.setattr(pixeldrain.db, 'DBConnection', lambda: FakeDB())
    monkeypatch.setattr(
        pixeldrain.helpers,
        'check_file_condition',
        lambda path: {'status': True},
    )
    monkeypatch.setattr(pixeldrain.logger, 'info', lambda *args, **kwargs: None)

    result = downloader.pixel_ddl(
        'pixel-id',
        {'filename': 'Series 001.cbz', 'filesize': len(b'valid')},
        'issue-id',
    )

    assert result == {
        'success': True,
        'filename': target.name,
        'path': str(target),
    }


def test_pixeldrain_parallel_ranges_resume_existing_prefix(
    monkeypatch, tmp_path
):
    payload = b'abcdefghijklmnopqrstuvwxyz'

    class Response:
        def __init__(self, start, end):
            self.status_code = 206
            self.headers = {
                'Content-Range': 'bytes %s-%s/%s'
                % (start, end, len(payload))
            }
            self.body = payload[start:end + 1]

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield self.body

        def close(self):
            return None

    class Session:
        def get(self, url, headers=None, **kwargs):
            start, end = headers['Range'].replace('bytes=', '').split('-')
            return Response(int(start), int(end))

    class FakeDB:
        def upsert(self, *args, **kwargs):
            return None

    target = tmp_path / 'Series 001[__issue-id__].cbz'
    target.write_bytes(payload[:5])
    downloader = pixeldrain.PixelDrain.__new__(pixeldrain.PixelDrain)
    downloader.dl_location = str(tmp_path)
    downloader.headers = {}
    downloader.session = Session()
    downloader.id = 'release-comic'
    monkeypatch.setattr(pixeldrain.db, 'DBConnection', lambda: FakeDB())
    monkeypatch.setattr(pixeldrain, '_pixeldrain_segment_count', lambda: 4)
    monkeypatch.setattr(pixeldrain.logger, 'info', lambda *args, **kwargs: None)
    monkeypatch.setattr(pixeldrain.logger, 'fdebug', lambda *args, **kwargs: None)

    result = downloader.pixel_ddl(
        'pixel-id',
        {'filename': 'Series 001.cbz', 'filesize': len(payload)},
        'issue-id',
    )

    assert result == {
        'success': True,
        'filename': target.name,
        'path': str(target),
    }
    assert target.read_bytes() == payload
    assert list(tmp_path.glob('*.range.*')) == []


def test_pixeldrain_range_resumes_partial_file(monkeypatch, tmp_path):
    payload = b'abcdefghij'
    requested = []

    class Response:
        status_code = 206

        def __init__(self, start, end):
            self.headers = {
                'Content-Range': 'bytes %s-%s/%s'
                % (start, end, len(payload))
            }
            self.body = payload[start:end + 1]

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield self.body

        def close(self):
            return None

    class Session:
        def get(self, url, headers=None, **kwargs):
            requested.append(headers['Range'])
            start, end = headers['Range'].replace('bytes=', '').split('-')
            return Response(int(start), int(end))

    part = tmp_path / 'pack.range.0'
    part.write_bytes(payload[:6])
    downloader = pixeldrain.PixelDrain.__new__(pixeldrain.PixelDrain)
    downloader.headers = {}
    downloader.session = Session()

    downloader._download_range(
        'https://pixeldrain.example/file', str(part), 0, 9, len(payload)
    )

    assert requested == ['bytes=6-9']
    assert part.read_bytes() == payload


def test_pixeldrain_failed_parallel_assembly_retains_only_verified_prefix(
    monkeypatch, tmp_path
):
    class Response:
        status_code = 206

        def __init__(self, start, end):
            self.headers = {
                'Content-Range': 'bytes %s-%s/20' % (start, end)
            }

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield b'x'

        def close(self):
            return None

    class Session:
        def get(self, url, headers=None, **kwargs):
            start, end = headers['Range'].replace('bytes=', '').split('-')
            return Response(int(start), int(end))

    target = tmp_path / 'partial.zip'
    target.write_bytes(b'prefix')
    downloader = pixeldrain.PixelDrain.__new__(pixeldrain.PixelDrain)
    downloader.headers = {}
    downloader.session = Session()
    monkeypatch.setattr(pixeldrain, '_pixeldrain_segment_count', lambda: 2)
    monkeypatch.setattr(pixeldrain.logger, 'warn', lambda *args, **kwargs: None)

    complete = downloader._parallel_download(
        'https://pixeldrain.example/file', str(target), 20, resume=6
    )

    assert complete is False
    assert target.read_bytes() == b'prefix'
    assert list(tmp_path.glob('*.range.*')) == []
