import os
from types import SimpleNamespace

import mylar
from mylar.downloaders import mediafire


class _Database:
    def __init__(self):
        self.upserts = []

    def upsert(self, table, values, controls):
        self.upserts.append((table, values, controls))


class _Response:
    def __init__(self, url, headers=None, text=''):
        self.url = url
        self.headers = headers or {}
        self.text = text

    def close(self):
        pass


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


def test_mediafire_folder_is_downloaded_as_postprocess_directory(
    monkeypatch, tmp_path
):
    database = _Database()
    folder_url = 'https://www.mediafire.com/folder/folder-key/Fables+021-040'
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(mediafire.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(mediafire.logger, 'info', lambda *args, **kwargs: None)

    downloader = mediafire.MediaFire()
    downloader.session.get = lambda *args, **kwargs: _Response(folder_url)
    monkeypatch.setattr(
        downloader,
        '_folder_files',
        lambda folder_key: iter([
            ((), {'filename': 'Fables 021.cbr', 'size': '3'}),
            (('extras',), {'filename': 'Fables 022.cbz', 'size': '4'}),
        ]),
    )

    def download_file(file_item, filepath):
        with open(filepath, 'wb') as target:
            target.write(b'x' * int(file_item['size']))

    monkeypatch.setattr(downloader, '_download_folder_file', download_file)

    result = downloader.ddl_download(
        'https://getcomics.test/mediafire', 'queue-id', 'issue-id'
    )

    assert result['success'] is True
    assert result['filename'] is None
    assert os.path.isdir(result['path'])
    assert os.path.isfile(os.path.join(result['path'], 'Fables 021.cbr'))
    assert os.path.isfile(
        os.path.join(result['path'], 'extras', 'Fables 022.cbz')
    )
    assert os.path.basename(result['path']) == 'Fables 021-040[__issue-id__]'
    assert database.upserts == [
        (
            'ddl_info',
            {
                'tmp_filename': 'Fables 021-040[__issue-id__]',
                'remote_filesize': '7',
                'size': '7 bytes',
            },
            {'id': 'queue-id'},
        )
    ]


def test_mediafire_folder_skips_cover_only_supplements(monkeypatch, tmp_path):
    database = _Database()
    folder_url = 'https://www.mediafire.com/folder/folder-key/Comic+001'
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(mediafire.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(mediafire.logger, 'info', lambda *args, **kwargs: None)

    downloader = mediafire.MediaFire()
    downloader.session.get = lambda *args, **kwargs: _Response(folder_url)
    monkeypatch.setattr(
        downloader,
        '_folder_files',
        lambda folder_key: iter([
            ((), {'filename': 'Comic 001.cbz', 'size': '3'}),
            ((), {'filename': 'Comic 001 Variant (Cover ONLY).cbz', 'size': '9'}),
        ]),
    )

    def download_file(file_item, filepath):
        with open(filepath, 'wb') as target:
            target.write(b'x' * int(file_item['size']))

    monkeypatch.setattr(downloader, '_download_folder_file', download_file)

    result = downloader.ddl_download(
        'https://getcomics.test/mediafire', 'queue-id', 'issue-id'
    )

    assert result['success'] is True
    assert os.path.isfile(os.path.join(result['path'], 'Comic 001.cbz'))
    assert not os.path.exists(
        os.path.join(result['path'], 'Comic 001 Variant (Cover ONLY).cbz')
    )
    assert database.upserts[0][1]['remote_filesize'] == '3'


def test_single_file_download_uses_resolved_mediafire_url(
    monkeypatch, tmp_path
):
    database = _Database()
    redirect_url = 'https://getcomics.test/encrypted-mediafire-link'
    landing_url = 'https://www.mediafire.com/file/key/comic.cbr/file'
    direct_url = 'https://download123.mediafire.com/key/comic.cbr'
    landing = _Response(
        landing_url,
        text='<a href="%s">Download</a>' % direct_url,
    )
    resolved = _Response(
        direct_url,
        headers={
            'Content-Disposition': 'attachment; filename="Comic 001.cbr"',
            'Content-Length': '3',
        },
    )

    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(mediafire.db, 'DBConnection', lambda: database)

    downloader = mediafire.MediaFire()
    downloader.session.get = lambda url, **kwargs: landing
    monkeypatch.setattr(
        downloader,
        '_resolve_download_response',
        lambda url: resolved,
    )
    captured = {}

    def mediafire_dl(url, queue_id, fileinfo, issue_id, supports_ranges=False):
        captured.update(
            url=url,
            queue_id=queue_id,
            fileinfo=fileinfo,
            issue_id=issue_id,
            supports_ranges=supports_ranges,
        )
        return {'success': True, 'filename': fileinfo['filename']}

    monkeypatch.setattr(downloader, 'mediafire_dl', mediafire_dl)

    result = downloader.ddl_download(redirect_url, 'queue-id', 'issue-id')

    assert result['success'] is True
    assert captured['url'] == direct_url
    assert captured['fileinfo'] == {
        'filename': 'Comic 001[__issue-id__].cbr',
        'filesize': 3,
    }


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
