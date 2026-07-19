import os
from types import SimpleNamespace

import mylar
from mylar.downloaders import mediafire


def test_range_segments_cover_file_once():
    assert mediafire._range_segments(10, 4) == [
        (0, 2),
        (3, 5),
        (6, 8),
        (9, 9),
    ]
    assert mediafire._range_segments(0, 4) == []


def test_mediafire_segment_count_is_bounded(monkeypatch):
    monkeypatch.setenv('MYLAR_MEDIAFIRE_SEGMENTS', '100')
    assert mediafire._mediafire_segment_count() == 8
    monkeypatch.setenv('MYLAR_MEDIAFIRE_SEGMENTS', 'invalid')
    assert mediafire._mediafire_segment_count() == 4


def test_parallel_download_writes_verified_ranges(monkeypatch, tmp_path):
    payload = b'abcdefghij'

    class Response:
        status_code = 206

        def __init__(self, start, end):
            self.start = start
            self.end = end
            self.headers = {
                'Content-Range': 'bytes %s-%s/%s'
                % (start, end, len(payload))
            }

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            yield payload[self.start:self.end + 1]

        def close(self):
            pass

    def get(url, headers, **kwargs):
        start, end = map(int, headers['Range'][6:].split('-'))
        return Response(start, end)

    monkeypatch.setenv('MYLAR_MEDIAFIRE_SEGMENTS', '4')
    monkeypatch.setattr(mediafire.requests, 'get', get)
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    downloader = mediafire.MediaFire()
    target = tmp_path / 'comic.cbr'

    assert downloader._parallel_download('https://example.test/file', str(target), 10)
    assert target.read_bytes() == payload


def test_parallel_download_rejects_wrong_content_range(monkeypatch, tmp_path):
    class Response:
        status_code = 200
        headers = {}

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            yield b'wrong'

        def close(self):
            pass

    monkeypatch.setenv('MYLAR_MEDIAFIRE_SEGMENTS', '2')
    monkeypatch.setattr(
        mediafire.requests,
        'get',
        lambda *args, **kwargs: Response(),
    )
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 0, raising=False)
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    downloader = mediafire.MediaFire()
    target = tmp_path / 'comic.cbr'

    assert not downloader._parallel_download(
        'https://example.test/file', str(target), 10
    )
