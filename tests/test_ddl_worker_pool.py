import os
import queue
import zipfile
from types import SimpleNamespace
from unittest import mock

import requests
import pytest

import mylar
from mylar import getcomics, provider_transport, quality
from mylar.queues import ddl


@pytest.fixture(autouse=True)
def _reset_provider_transport():
    provider_transport.reset()
    yield
    provider_transport.reset()


def test_ddl_worker_count_defaults_to_one(monkeypatch):
    monkeypatch.delenv('MYLAR_DDL_WORKERS', raising=False)
    assert ddl.ddl_worker_count() == 1


def test_ddl_worker_count_is_bounded(monkeypatch):
    monkeypatch.setenv('MYLAR_DDL_WORKERS', '0')
    assert ddl.ddl_worker_count() == 1
    monkeypatch.setenv('MYLAR_DDL_WORKERS', '20')
    assert ddl.ddl_worker_count() == 4


def test_ddl_worker_count_rejects_invalid_values(monkeypatch):
    monkeypatch.setenv('MYLAR_DDL_WORKERS', 'many')
    assert ddl.ddl_worker_count() == 1


def test_rate_limit_backoff_only_extends(monkeypatch):
    now = [100.0]
    provider_transport.reset()
    monkeypatch.setattr(provider_transport, '_MONOTONIC', lambda: now[0])

    assert ddl._extend_rate_limit_backoff(60) == 160.0
    now[0] = 120.0
    assert ddl._extend_rate_limit_backoff(10) == 160.0


def _getcomics_dispatch_item(link_type):
    return {
        'id': 'release-comic',
        'link': 'download-link',
        'mainlink': 'release-page',
        'resume': None,
        'issueid': 'issue',
        'link_type': link_type,
    }


def test_getcomics_main_and_mirror_share_direct_downloader(monkeypatch):
    direct = mock.Mock(return_value={'success': True})
    monkeypatch.setattr(
        ddl.getcomics,
        'GC',
        lambda: SimpleNamespace(downloadit=direct),
    )

    for link_type in ('GC-Main', 'GC-Mirror', 'GC_Mirror'):
        result = ddl._download_getcomics_item(
            _getcomics_dispatch_item(link_type), 123
        )
        assert result == {'success': True}

    assert [call.kwargs['link_type'] for call in direct.call_args_list] == [
        'GC-Main',
        'GC-Mirror',
        'GC-Mirror',
    ]
    assert all(call.args[-1] == 123 for call in direct.call_args_list)


def test_getcomics_direct_dispatch_releases_lock_after_setup_exception(
    monkeypatch,
):
    def fail_before_downloader_cleanup(*args, **kwargs):
        ddl.mylar.DDL_LOCK = True
        raise requests.exceptions.ConnectionError('cookie bootstrap failed')

    monkeypatch.setattr(ddl.mylar, 'DDL_LOCK', False)
    monkeypatch.setattr(
        ddl.getcomics,
        'GC',
        lambda: SimpleNamespace(downloadit=fail_before_downloader_cleanup),
    )
    monkeypatch.setattr(ddl.logger, 'error', lambda *args, **kwargs: None)

    result = ddl._download_getcomics_item(
        _getcomics_dispatch_item('GC-Main'), 123
    )

    assert result == {
        'success': False,
        'filename': None,
        'path': None,
        'link_type_failure': 'GC-Main',
    }
    assert ddl.mylar.DDL_LOCK is False


def test_getcomics_alternate_hosts_have_a_dispatch_path(monkeypatch):
    mega_download = mock.Mock(return_value={'success': True, 'host': 'mega'})
    media_download = mock.Mock(return_value={'success': True, 'host': 'media'})
    pixel_download = mock.Mock(return_value={'success': True, 'host': 'pixel'})
    terabox_download = mock.Mock(return_value={'success': True, 'host': 'terabox'})
    monkeypatch.setattr(
        ddl.mega,
        'MegaNZ',
        lambda: SimpleNamespace(ddl_download=mega_download),
    )
    monkeypatch.setattr(
        ddl.mediafire,
        'MediaFire',
        lambda: SimpleNamespace(ddl_download=media_download),
    )
    monkeypatch.setattr(
        ddl.pixeldrain,
        'PixelDrain',
        lambda: SimpleNamespace(ddl_download=pixel_download),
    )
    monkeypatch.setattr(
        ddl.terabox,
        'TeraBox',
        lambda: SimpleNamespace(ddl_download=terabox_download),
    )

    assert ddl._download_getcomics_item(
        _getcomics_dispatch_item('GC-Mega')
    )['host'] == 'mega'
    assert ddl._download_getcomics_item(
        _getcomics_dispatch_item('GC-Media')
    )['host'] == 'media'
    assert ddl._download_getcomics_item(
        _getcomics_dispatch_item('GC-Pixel')
    )['host'] == 'pixel'
    assert ddl._download_getcomics_item(
        _getcomics_dispatch_item('GC-Terabox')
    )['host'] == 'terabox'

    mega_download.assert_called_once_with(
        'download-link', None, 'release-comic', 'issue', 'GC-Mega'
    )
    media_download.assert_called_once_with(
        'download-link', 'release-comic', 'issue'
    )
    pixel_download.assert_called_once_with(
        'download-link', 'release-comic', 'issue'
    )
    terabox_download.assert_called_once_with(
        'download-link', 'release-comic', 'issue'
    )


def test_getcomics_host_exception_becomes_mirror_failure(monkeypatch):
    monkeypatch.setattr(
        ddl.mediafire,
        'MediaFire',
        lambda: SimpleNamespace(
            ddl_download=mock.Mock(
                side_effect=requests.exceptions.ReadTimeout(
                    'TLS handshake timed out'
                )
            )
        ),
    )
    monkeypatch.setattr(ddl.logger, 'error', lambda *args, **kwargs: None)

    assert ddl._download_getcomics_item(
        _getcomics_dispatch_item('GC-Media')
    ) == {
        'success': False,
        'filename': None,
        'path': None,
        'link_type_failure': 'GC-Media',
    }


def test_repeated_exact_failure_promotes_to_host_wide_failover():
    failures = {}
    first = {'link_type': 'GC-Media', 'candidate_key': 'first'}
    second = {'link_type': 'GC-Media', 'candidate_key': 'second'}

    ddl._record_getcomics_failure(failures, 'release', first)
    bucket = ddl._record_getcomics_failure(failures, 'release', second)

    assert bucket == [first, second, 'GC-Media']


def test_unknown_getcomics_link_type_fails_cleanly(monkeypatch):
    warnings = []
    monkeypatch.setattr(
        ddl.logger, 'warn', lambda *args, **kwargs: warnings.append(args)
    )

    assert ddl._download_getcomics_item(
        _getcomics_dispatch_item('GC-NewHost')
    ) == {
        'success': False,
        'filename': None,
        'path': None,
        'link_type_failure': 'GC-NewHost',
    }
    assert warnings


def test_remote_zip_download_fetches_only_verified_member(monkeypatch, tmp_path):
    remote_archive = tmp_path / 'aggregate.zip'
    member = 'root/Ultimatum X-Men Requiem (2009).cbr'
    payload = b'exact comic member'
    with zipfile.ZipFile(remote_archive, 'w', zipfile.ZIP_STORED) as archive:
        archive.writestr(member, payload)
    with zipfile.ZipFile(remote_archive) as archive:
        info = archive.getinfo(member)

    upserts = []
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path / 'cache')),
    )
    monkeypatch.setattr(
        ddl.getcomics,
        'GC',
        lambda: SimpleNamespace(
            session=None,
            headers={},
            cookie_receipt=lambda: None,
        ),
    )
    monkeypatch.setattr(
        ddl,
        'RemoteZip',
        lambda *args, **kwargs: zipfile.ZipFile(remote_archive),
    )
    monkeypatch.setattr(
        ddl.db,
        'DBConnection',
        lambda: SimpleNamespace(
            upsert=lambda table, values, control: upserts.append(
                (table, values, control)
            )
        ),
    )
    monkeypatch.setattr(ddl.logger, 'info', lambda *args, **kwargs: None)

    result = ddl._download_remote_zip_member({
        'id': 'remotezip-comic',
        'issueid': '166268',
        'link': 'https://files.test/aggregate.zip',
        'remote_zip_member': member,
        'remote_zip_crc': str(info.CRC),
        'remote_zip_member_size': info.file_size,
    })

    assert result['success'] is True
    assert result['filename'].endswith('[__166268__].cbr')
    assert open(result['path'], 'rb').read() == payload
    assert not list((tmp_path / 'cache').glob('*.remotezip-part'))
    assert upserts[0][1]['remote_filesize'] == len(payload)


def test_remote_zip_retries_one_missing_range_response(monkeypatch, tmp_path):
    remote_archive = tmp_path / 'aggregate.zip'
    member = 'root/Avenging Spider-Man 001 (2012).cbr'
    payload = b'exact comic member'
    with zipfile.ZipFile(remote_archive, 'w', zipfile.ZIP_STORED) as archive:
        archive.writestr(member, payload)
    with zipfile.ZipFile(remote_archive) as archive:
        info = archive.getinfo(member)

    attempts = []

    def open_remote(*args, **kwargs):
        attempts.append(args[0])
        if len(attempts) == 1:
            raise OSError("The server doesn't support range requests")
        return zipfile.ZipFile(remote_archive)

    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path / 'cache')),
    )
    monkeypatch.setattr(
        ddl.getcomics,
        'GC',
        lambda: SimpleNamespace(
            session=None, headers={}, cookie_receipt=lambda: None
        ),
    )
    monkeypatch.setattr(ddl, 'RemoteZip', open_remote)
    monkeypatch.setattr(
        ddl.db,
        'DBConnection',
        lambda: SimpleNamespace(upsert=lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(ddl.logger, 'info', lambda *args, **kwargs: None)
    monkeypatch.setattr(ddl.logger, 'warn', lambda *args, **kwargs: None)

    result = ddl._download_remote_zip_member({
        'id': 'remotezip-comic',
        'issueid': '301508',
        'link': 'https://files.test/aggregate.zip',
        'remote_zip_member': member,
        'remote_zip_crc': str(info.CRC),
        'remote_zip_member_size': info.file_size,
    })

    assert result['success'] is True
    assert open(result['path'], 'rb').read() == payload
    assert len(attempts) == 2


def test_remote_zip_download_fails_closed_when_member_changes(
    monkeypatch, tmp_path
):
    remote_archive = tmp_path / 'aggregate.zip'
    member = 'root/Ultimatum X-Men Requiem (2009).cbr'
    with zipfile.ZipFile(remote_archive, 'w', zipfile.ZIP_STORED) as archive:
        archive.writestr(member, b'changed comic')
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path / 'cache')),
    )
    monkeypatch.setattr(
        ddl.getcomics,
        'GC',
        lambda: SimpleNamespace(
            session=None,
            headers={},
            cookie_receipt=lambda: None,
        ),
    )
    monkeypatch.setattr(
        ddl,
        'RemoteZip',
        lambda *args, **kwargs: zipfile.ZipFile(remote_archive),
    )
    monkeypatch.setattr(ddl.logger, 'error', lambda *args, **kwargs: None)

    result = ddl._download_remote_zip_member({
        'id': 'remotezip-comic',
        'issueid': '166268',
        'link': 'https://files.test/aggregate.zip',
        'remote_zip_member': member,
        'remote_zip_crc': '1',
        'remote_zip_member_size': 10,
    })

    assert result['success'] is False
    assert result['links_exhausted'] is True
    assert not list((tmp_path / 'cache').iterdir())


def test_remote_zip_network_failure_requests_bounded_retry(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path / 'cache')),
    )
    monkeypatch.setattr(
        ddl.getcomics,
        'GC',
        lambda: SimpleNamespace(
            session=None, headers={}, cookie_receipt=lambda: None
        ),
    )
    monkeypatch.setattr(
        ddl,
        'RemoteZip',
        mock.Mock(side_effect=OSError('Network is unreachable')),
    )
    monkeypatch.setattr(ddl.logger, 'error', lambda *args, **kwargs: None)
    monkeypatch.setattr(ddl.logger, 'warn', lambda *args, **kwargs: None)

    result = ddl._download_remote_zip_member({
        'id': 'remotezip-comic',
        'issueid': '425940',
        'link': 'https://files.test/aggregate.zip',
        'remote_zip_member': 'root/Superior Spider-Man 018.cbr',
        'remote_zip_crc': '123',
        'remote_zip_member_size': 456,
    })

    assert result['success'] is False
    assert result['transient'] is True
    assert result['retry_after'] == 30
    assert result['host_retry_limit'] == 6
    assert 'links_exhausted' not in result


def test_transient_download_is_requeued_without_link_rotation(monkeypatch):
    item = {
        'id': 'rate-limited-comic',
        'site': 'DDL(GetComics)',
        'link': 'download-link',
        'mainlink': 'release-page',
        'series': 'Series #1',
        'year': '2024',
        'size': '10 MB',
        'comicid': 'comic',
        'issueid': 'issue',
        'oneoff': False,
        'link_type': 'GC-Main',
        'filename': None,
        'comicinfo': [{'pack': False, 'IssueNumber': '1'}],
        'packinfo': None,
        'remote_filesize': 0,
        'resume': None,
    }

    class Result:
        def fetchone(self):
            return {'status': 'Queued'}

    class FakeDB:
        def __init__(self):
            self.upserts = []
            self.completed_query = None

        def selectone(self, sql, args=None):
            return Result()

        def upsert(self, table, values, control):
            self.upserts.append((table, values, control))

    fake_db = FakeDB()
    work_queue = queue.Queue()
    work_queue.put(item)
    work_queue.put('exit')
    monkeypatch.setattr(ddl.db, 'DBConnection', lambda: fake_db)
    monkeypatch.setattr(ddl.mylar, 'DDL_LOCK', False)
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    monkeypatch.setattr(ddl.logger, 'info', lambda *args, **kwargs: None)
    monkeypatch.setattr(ddl.logger, 'warn', lambda *args, **kwargs: None)
    monkeypatch.setattr(ddl, '_wait_for_rate_limit_backoff', lambda *args: None)
    cooldowns = []
    monkeypatch.setattr(
        ddl,
        '_extend_rate_limit_backoff',
        lambda seconds, *args: cooldowns.append(seconds),
    )
    scheduled = []
    monkeypatch.setattr(
        ddl,
        '_schedule_item_retry',
        lambda q, queued, seconds: scheduled.append((queued, seconds)),
    )
    monkeypatch.setattr(
        ddl.getcomics,
        'GC',
        lambda: SimpleNamespace(
            downloadit=lambda *args, **kwargs: {
                'success': False,
                'filename': None,
                'path': None,
                'link_type': 'GC-Main',
                'transient': True,
                'retry_after': 90,
            }
        ),
    )

    ddl._ddl_worker(work_queue, {})

    assert cooldowns == [90]
    assert scheduled == [(item, 90)]
    assert fake_db.upserts[-1][1]['status'] == 'Queued'


def test_host_limited_download_does_not_pause_other_workers(monkeypatch):
    item = {
        'id': 'mega-limited-comic', 'site': 'DDL(GetComics)',
        'link': 'download-link', 'mainlink': 'release-page',
        'series': 'Series #1', 'year': '2024', 'size': '10 MB',
        'comicid': 'comic', 'issueid': 'issue', 'oneoff': False,
        'link_type': 'GC-Mega', 'filename': None,
        'comicinfo': [{'pack': False, 'IssueNumber': '1'}],
        'packinfo': None, 'remote_filesize': 0, 'resume': None,
    }

    class Result:
        def fetchone(self): return {'status': 'Queued'}
    class FakeDB:
        def __init__(self): self.upserts = []
        def selectone(self, sql, args=None): return Result()
        def upsert(self, table, values, control):
            self.upserts.append((table, values, control))

    work_queue = queue.Queue(); work_queue.put(item); work_queue.put('exit')
    scheduled = []
    fake_db = FakeDB()
    monkeypatch.setattr(ddl.db, 'DBConnection', lambda: fake_db)
    monkeypatch.setattr(ddl.mylar, 'DDL_LOCK', False)
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    monkeypatch.setattr(ddl.logger, 'warn', lambda *args, **kwargs: None)
    monkeypatch.setattr(ddl, '_wait_for_rate_limit_backoff', lambda *args: None)
    monkeypatch.setattr(ddl, '_extend_rate_limit_backoff', lambda seconds, *args: (_ for _ in ()).throw(AssertionError('global cooldown')))
    monkeypatch.setattr(ddl, '_schedule_item_retry', lambda q, queued, seconds: scheduled.append((queued, seconds)))
    monkeypatch.setattr(ddl.mega, 'MegaNZ', lambda: SimpleNamespace(ddl_download=lambda *args: {
        'success': False, 'filename': None, 'path': None,
        'transient': True, 'retry_after': 300, 'shared_cooldown': False,
        'host_retry_limit': 3, 'resume': 12345,
    }))

    ddl._ddl_worker(work_queue, {})

    assert scheduled == [(item, 300)]
    assert item['host_retry_count'] == 1
    assert item['resume'] == 12345
    assert any(
        values == {'host_retry_count': 1}
        for _, values, _ in fake_db.upserts
    )


def test_failed_download_tracks_exact_candidate_for_mirror_rotation(
    monkeypatch,
):
    item = {
        'id': 'format-specific-failure',
        'site': 'DDL(GetComics)',
        'link': 'https://getcomics.example/hd-mediafire',
        'mainlink': 'https://getcomics.example/release',
        'series': 'Series #6 (HD-Digital)',
        'year': '2024',
        'size': '87 MB',
        'comicid': 'comic',
        'issueid': 'issue',
        'oneoff': False,
        'link_type': 'GC-Media',
        'filename': None,
        'comicinfo': [{'pack': False, 'IssueNumber': '6'}],
        'packinfo': None,
        'remote_filesize': 0,
        'resume': None,
    }

    class Result:
        def fetchone(self):
            return {'status': 'Queued'}

    class FakeDB:
        def selectone(self, sql, args=None):
            return Result()

        def upsert(self, table, values, control):
            pass

    work_queue = queue.Queue()
    work_queue.put(item)
    work_queue.put('exit')
    failures = {}
    monkeypatch.setattr(ddl.db, 'DBConnection', FakeDB)
    monkeypatch.setattr(
        ddl.mylar, 'CONFIG', SimpleNamespace(POST_PROCESSING=False)
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_LOCK', False)
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    monkeypatch.setattr(ddl.logger, 'info', lambda *args, **kwargs: None)
    monkeypatch.setattr(ddl.logger, 'fdebug', lambda *args, **kwargs: None)
    monkeypatch.setattr(ddl, '_wait_for_rate_limit_backoff', lambda *args: None)
    monkeypatch.setattr(ddl, '_rate_limit_backoff_remaining', lambda *args: 0)
    monkeypatch.setattr(
        ddl,
        '_download_getcomics_item',
        lambda *args, **kwargs: {
            'success': False,
            'filename': None,
            'path': None,
            'link_type_failure': 'GC-Media',
        },
    )
    monkeypatch.setattr(
        ddl.getcomics,
        'GC',
        lambda **kwargs: SimpleNamespace(
            parse_downloadresults=lambda *args, **kwargs: {'success': True}
        ),
    )

    ddl._ddl_worker(work_queue, failures)

    failure = failures[item['id']][0]
    assert failure['link_type'] == 'GC-Media'
    assert failure['candidate_key']
    assert item['link'] not in str(failure)


def test_getcomics_http_429_is_reported_as_transient(monkeypatch, tmp_path):
    class Response:
        status_code = 429
        url = 'https://files.example/Series%20001.cbz'
        headers = {'Retry-After': '45'}

        def raise_for_status(self):
            raise requests.exceptions.HTTPError(
                '429 Too Many Requests', response=self
            )

        def close(self):
            pass

    class Session:
        proxies = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, *args, **kwargs):
            return Response()

    gc = getcomics.GC.__new__(getcomics.GC)
    gc.headers = {}
    gc.session = Session()
    gc.cookie_receipt = lambda: None
    monkeypatch.setattr(mylar, 'DDL_LOCK', False)
    monkeypatch.setattr(mylar, 'DDL_WORKER_COUNT', 3, raising=False)
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(
        getcomics.db,
        'DBConnection',
        lambda: SimpleNamespace(upsert=lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(getcomics.logger, 'warn', lambda *args, **kwargs: None)
    monkeypatch.setattr(getcomics.requests, 'Session', Session)

    result = gc.downloadit(
        'release-comic',
        'https://download.example/link',
        'release-page',
        issueid='issue',
        link_type='GC-Main',
    )

    assert result['transient'] is True
    assert result['retry_after'] == 45
    assert result['success'] is False


def test_getcomics_http_429_retries_with_fresh_download_session(
    monkeypatch, tmp_path
):
    class Response:
        def __init__(self, status_code, body=b'', headers=None):
            self.status_code = status_code
            self.url = 'https://files.example/Series%20001.cbz'
            self.headers = headers or {}
            self.body = body

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.exceptions.HTTPError(
                    '%s response' % self.status_code, response=self
                )

        def close(self):
            pass

        def iter_content(self, chunk_size):
            yield self.body

    class ContextSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    class FreshSession:
        def __init__(self):
            self.proxies = {}
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            return Response(
                200,
                b'archive',
                {'Content-Length': '7', 'Accept-Ranges': 'bytes'},
            )

    initial = SimpleNamespace(
        proxies={'https': 'https://proxy.example'},
        get=lambda *args, **kwargs: Response(
            429, headers={'Retry-After': '45'}
        ),
        close=mock.Mock(),
    )
    sessions = iter((ContextSession(), FreshSession()))
    gc = getcomics.GC.__new__(getcomics.GC)
    gc.headers = {}
    gc.session = initial
    gc.cookie_receipt = lambda: None
    monkeypatch.setattr(mylar, 'DDL_LOCK', False)
    monkeypatch.setattr(mylar, 'DDL_WORKER_COUNT', 3, raising=False)
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(
        getcomics.db,
        'DBConnection',
        lambda: SimpleNamespace(upsert=lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(getcomics.requests, 'Session', lambda: next(sessions))
    monkeypatch.setattr(getcomics.logger, 'info', lambda *args, **kwargs: None)

    result = gc.downloadit(
        'release-comic',
        'https://download.example/link',
        'release-page',
        issueid='issue',
        link_type='GC-Main',
    )

    assert result['success'] is True
    assert result['filename'] == 'Series 001[__issue__].cbz'
    assert (tmp_path / result['filename']).read_bytes() == b'archive'
    assert gc.session.proxies == {'https': 'https://proxy.example'}
    assert gc.session.calls == 1
    initial.close.assert_called_once_with()


def test_resume_keeps_exact_persisted_shared_pack_filename(tmp_path):
    filename = 'Series Pack[__older-issue__].zip'
    partial = tmp_path / filename
    partial.write_bytes(b'partial archive')

    class Cursor:
        def fetchone(self):
            return {'filename': filename}

    database = SimpleNamespace(selectone=lambda *args, **kwargs: Cursor())

    assert getcomics._validated_resume_filename(
        database, 'shared-pack', str(tmp_path), partial.stat().st_size
    ) == filename
    assert getcomics._validated_resume_filename(
        database, 'shared-pack', str(tmp_path), partial.stat().st_size + 1
    ) is None


def test_release_page_429_preserves_cached_html(monkeypatch, tmp_path):
    class Response:
        status_code = 429
        headers = {'Retry-After': '75'}

        def close(self):
            pass

    gc = getcomics.GC.__new__(getcomics.GC)
    gc.headers = {}
    gc.session = SimpleNamespace(get=lambda *args, **kwargs: Response())
    gc.cookie_receipt = lambda: None
    monkeypatch.setattr(
        getcomics.requests,
        'Session',
        lambda: SimpleNamespace(
            proxies={}, get=lambda *args, **kwargs: Response()
        ),
    )
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(CACHE_DIR=str(tmp_path)),
    )
    monkeypatch.setattr(getcomics.logger, 'warn', lambda *args, **kwargs: None)
    html_cache = tmp_path / 'html_cache'
    html_cache.mkdir()
    cached = html_cache / 'getcomics-release.html'
    cached.write_text('valid prior release page')

    result = gc.loadsite('release', 'https://getcomics.example/release')

    assert result['success'] is False
    assert result['transient'] is True
    assert result['retry_after'] == 75
    assert result['shared_cooldown'] is False
    assert result['throttle_key'] == 'getcomics.example'
    assert cached.read_text() == 'valid prior release page'


def test_release_page_429_retries_once_with_fresh_session(monkeypatch, tmp_path):
    class Response:
        def __init__(self, status_code, body=b'', headers=None):
            self.status_code = status_code
            self.body = body
            self.headers = headers or {}

        def close(self):
            pass

        def iter_content(self, chunk_size):
            yield self.body

    initial = SimpleNamespace(
        proxies={'https': 'https://proxy.example'},
        get=lambda *args, **kwargs: Response(
            429, headers={'Retry-After': '75'}
        ),
        close=mock.Mock(),
    )
    fresh = SimpleNamespace(
        proxies={},
        get=mock.Mock(return_value=Response(200, b'fresh release page')),
    )
    gc = getcomics.GC.__new__(getcomics.GC)
    gc.headers = {}
    gc.session = initial
    gc.cookie_receipt = lambda: None
    monkeypatch.setattr(getcomics.requests, 'Session', lambda: fresh)
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(CACHE_DIR=str(tmp_path)),
    )
    monkeypatch.setattr(getcomics.logger, 'info', lambda *args, **kwargs: None)
    html_cache = tmp_path / 'html_cache'
    html_cache.mkdir()

    result = gc.loadsite('release', 'https://getcomics.example/release')

    assert result == {'success': True}
    assert (html_cache / 'getcomics-release.html').read_bytes() == (
        b'fresh release page'
    )
    assert fresh.proxies == {'https': 'https://proxy.example'}
    initial.close.assert_called_once_with()
    fresh.get.assert_called_once()


def test_single_file_pack_rejects_a_different_issue():
    item = {
        'comicinfo': [
            {'pack': True, 'IssueNumber': '1', 'ComicName': 'Action Comics'}
        ]
    }

    assert not ddl._single_file_pack_matches_trigger(
        item,
        'Action Comics 658 (1990)[__291123__].cbz',
    )
    assert ddl._single_file_pack_matches_trigger(
        item,
        'Action Comics 001 (2011)[__291123__].cbz',
    )
    assert ddl._single_file_pack_matches_trigger(
        item,
        'Action Comics 001-011 (2011-2012).zip',
    )
    assert not ddl._single_file_pack_matches_trigger(
        item,
        'Action Comics 658 (1990-1991)[__291123__].cbz',
    )


def test_single_file_pack_accepts_provider_release_date_suffix():
    item = {
        'comicinfo': [
            {'pack': True, 'IssueNumber': '3', 'ComicName': 'Criminal'}
        ]
    }

    assert ddl._single_file_pack_matches_trigger(
        item,
        'Criminal 03 (2007) (Team-DCP) 12 20 2006[__110680__].cbr',
    )
    item['comicinfo'][0]['IssueNumber'] = '20'
    assert not ddl._single_file_pack_matches_trigger(
        item,
        'Criminal 03 (2007) (Team-DCP) 12 20 2006[__110680__].cbr',
    )


def test_failed_download_artifact_is_removed(monkeypatch, tmp_path):
    artifact = tmp_path / 'Series 001.cbz'
    artifact.write_text('{"success": false, "value": "rate_limited"}')
    monkeypatch.setattr(ddl.logger, 'info', lambda *args, **kwargs: None)

    assert ddl._remove_failed_download_artifact(str(artifact)) is True
    assert not artifact.exists()
    assert ddl._remove_failed_download_artifact(str(artifact)) is False


def _write_valid_cbz(path):
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('001.jpg', b'image')


def test_bounded_collection_keeps_only_unique_matching_comic(
    monkeypatch, tmp_path
):
    extracted = tmp_path / 'FCBD 2024 Part 1'
    extracted.mkdir()
    _write_valid_cbz(extracted / 'Absolute Power FCBD 2024.cbz')
    _write_valid_cbz(extracted / 'Barda FCBD 2024.cbz')
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(ddl.logger, 'info', lambda *args, **kwargs: None)

    result = ddl._isolate_contained_collection_item(
        {
            'contained_item': 'Absolute Power',
            'issueid': '1054262',
            'link_type': 'GC-Media',
        },
        {'success': True, 'filename': None, 'path': str(extracted)},
    )

    assert result['success'] is True
    assert result['filename'] == 'Absolute Power FCBD 2024[__1054262__].cbz'
    assert os.path.isfile(result['path'])
    assert not extracted.exists()
    assert not any('Barda' in path.name for path in tmp_path.iterdir())


def test_bounded_collection_refuses_ambiguous_matching_files(
    monkeypatch, tmp_path
):
    extracted = tmp_path / 'FCBD 2024 Part 1'
    extracted.mkdir()
    _write_valid_cbz(extracted / 'Absolute Power A.cbz')
    _write_valid_cbz(extracted / 'Absolute Power B.cbz')
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(ddl.logger, 'warn', lambda *args, **kwargs: None)

    result = ddl._isolate_contained_collection_item(
        {
            'contained_item': 'Absolute Power',
            'issueid': '1054262',
            'link_type': 'GC-Media',
        },
        {'success': True, 'filename': None, 'path': str(extracted)},
    )

    assert result['success'] is False
    assert result['links_exhausted'] is True
    assert not extracted.exists()


def test_parallel_downloader_starts_configured_workers(monkeypatch):
    work_queue = queue.Queue()
    calls = []

    def fake_worker(worker_queue, failure_state):
        calls.append((worker_queue, failure_state))

    monkeypatch.setenv('MYLAR_DDL_WORKERS', '3')
    with (
        mock.patch.object(ddl, '_ddl_worker', side_effect=fake_worker),
        mock.patch.object(ddl.logger, 'info'),
    ):
        ddl.ddl_downloader(work_queue)

    assert len(calls) == 3
    assert ddl.mylar.DDL_WORKER_COUNT == 3
    assert all(call[0] is work_queue for call in calls)
    assert len({id(call[1]) for call in calls}) == 1


def test_startup_recovers_downloads_and_cached_postprocessing(
    monkeypatch, tmp_path
):
    interrupted = {
        'id': '100-comic',
        'status': 'Downloading',
        'link': 'encrypted-link',
        'mainlink': '100',
        'series': 'Series #1',
        'year': '2024',
        'size': '40 MB',
        'comicid': 'comic',
        'issueid': 'issue',
        'link_type': 'GC-Pixel',
        'filename': 'Series 001.cbr',
        'tmp_filename': 'Series 001[__issue__].cbr',
        'pack': 0,
        'issues': None,
        'contained_item': 'Absolute Power',
        'remote_zip_member': 'root/Series 001.cbr',
        'remote_zip_crc': '12345',
        'remote_zip_member_size': 123,
        'site': 'DDL(GetComics)',
        'remote_filesize': 123,
    }
    cached_name = 'Series 002[__cached__].cbz'
    (tmp_path / cached_name).write_bytes(b'cached')
    completed = {
        **interrupted,
        'id': '101-comic',
        'status': 'Completed',
        'issueid': 'cached',
        'tmp_filename': cached_name,
    }

    class Result:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class FakeDB:
        def __init__(self):
            self.upserts = []

        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return [interrupted]
            if "d.status='Completed'" in sql:
                self.completed_query = sql
                return [completed]
            return []

        def selectone(self, sql, args=None):
            if 'FROM comics' in sql:
                return Result({
                    'ComicName': 'Series',
                    'Corrected_Type': None,
                    'Type': 'Print',
                })
            if 'FROM issues' in sql:
                return Result({
                    'Issue_Number': '1',
                    'IssueDate': '2024-01-01',
                })
            return Result(None)

        def upsert(self, table, values, control):
            self.upserts.append((table, values, control))

    fake_db = FakeDB()
    monkeypatch.setattr(ddl.db, 'DBConnection', lambda: fake_db)
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(
            DDL_AUTORESUME=False,
            DDL_LOCATION=str(tmp_path),
        ),
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    download_queue = queue.Queue()
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        download_queue, postprocess_queue
    )

    assert recovered == {'downloads': 1, 'postprocessing': 1}
    assert 'i.ComicID=d.comicid' in fake_db.completed_query
    assert 'a.ComicID=d.comicid' in fake_db.completed_query
    assert 'quality_upgrade_attempts' in fake_db.completed_query
    assert "q.state IN ('searching','snatched','validating')" in (
        fake_db.completed_query
    )
    assert "RTRIM(COALESCE(d.mainlink,''),'/')=" in (
        fake_db.completed_query
    )
    assert "RTRIM(COALESCE(q.candidate_url,''),'/')" in (
        fake_db.completed_query
    )
    assert "RTRIM(COALESCE(q.candidate_resolved_url,''),'/')" in (
        fake_db.completed_query
    )
    assert fake_db.completed_query.count(
        "active.status IN ('Queued','Downloading')"
    ) == 3
    payload = download_queue.get_nowait()
    assert payload['id'] == '100-comic'
    assert payload['comicinfo'][0]['IssueNumber'] == '1'
    assert payload['remote_filesize'] == 123
    assert payload['contained_item'] == 'Absolute Power'
    assert payload['remote_zip_member'] == 'root/Series 001.cbr'
    assert payload['remote_zip_crc'] == '12345'
    assert payload['remote_zip_member_size'] == 123
    pp_payload = postprocess_queue.get_nowait()
    assert pp_payload['nzb_folder'] == str(tmp_path / cached_name)
    assert fake_db.upserts == [
        ('ddl_info', {'status': 'Queued'}, {'id': '100-comic'})
    ]


def test_startup_recovers_postprocessing_after_issue_suffix_was_removed(
    monkeypatch, tmp_path
):
    clean_name = 'Series 002.cbz'
    (tmp_path / clean_name).write_bytes(b'cached')
    completed = {
        'id': '101-comic',
        'status': 'Completed',
        'series': 'Series #2',
        'comicid': 'comic',
        'issueid': 'cached',
        'filename': clean_name,
        'tmp_filename': 'Series 002[__cached__].cbz',
    }

    class FakeDB:
        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return []
            if "d.status='Completed'" in sql:
                return [completed]
            return []

    monkeypatch.setattr(ddl.db, 'DBConnection', FakeDB)
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        queue.Queue(), postprocess_queue
    )

    assert recovered == {'downloads': 0, 'postprocessing': 1}
    payload = postprocess_queue.get_nowait()
    assert payload['nzb_name'] == clean_name
    assert payload['nzb_folder'] == str(tmp_path / clean_name)


def test_startup_recovers_when_only_database_filename_keeps_issue_suffix(
    monkeypatch, tmp_path
):
    clean_name = 'Series 003.cbz'
    (tmp_path / clean_name).write_bytes(b'cached')
    completed = {
        'id': '102-comic',
        'status': 'Completed',
        'series': 'Series #3',
        'comicid': 'comic',
        'issueid': 'cached',
        'filename': 'Series 003[__cached__].cbz',
        'tmp_filename': None,
    }

    class FakeDB:
        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return []
            if "d.status='Completed'" in sql:
                return [completed]
            return []

    monkeypatch.setattr(ddl.db, 'DBConnection', FakeDB)
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        queue.Queue(), postprocess_queue
    )

    assert recovered == {'downloads': 0, 'postprocessing': 1}
    payload = postprocess_queue.get_nowait()
    assert payload['nzb_name'] == clean_name
    assert payload['nzb_folder'] == str(tmp_path / clean_name)


def test_startup_recovers_extracted_zip_directory(monkeypatch, tmp_path):
    extracted_name = 'Aquaman 029 [__issue__]'
    extracted = tmp_path / extracted_name
    extracted.mkdir()
    (extracted / 'Aquaman 029.cbr').write_bytes(b'cached')
    completed = {
        'id': '122-comic',
        'status': 'Completed',
        'series': 'Aquaman #29',
        'comicid': 'comic',
        'issueid': 'issue',
        'filename': extracted_name + '.zip',
        'tmp_filename': None,
    }

    class FakeDB:
        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return []
            if "d.status='Completed'" in sql:
                return [completed]
            return []

    monkeypatch.setattr(ddl.db, 'DBConnection', FakeDB)
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        queue.Queue(), postprocess_queue
    )

    assert recovered == {'downloads': 0, 'postprocessing': 1}
    payload = postprocess_queue.get_nowait()
    assert payload['nzb_folder'] == str(extracted)
    assert payload['issueid'] == 'issue'


def test_startup_quality_pack_recovery_queues_only_exact_member(
    monkeypatch, tmp_path
):
    extracted_name = 'Wolverine 121-140 [__issue__]'
    extracted = tmp_path / extracted_name
    extracted.mkdir()
    exact = extracted / 'Wolverine 137.cbz'
    exact.write_bytes(b'cached')
    completed = {
        'id': 'quality-pack', 'status': 'Completed',
        'series': 'Wolverine #121-140', 'comicid': 'comic',
        'issueid': 'issue', 'filename': extracted_name + '.zip',
        'tmp_filename': None, 'contained_item': None,
    }

    class FakeDB:
        def __init__(self):
            self.upserts = []

        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return []
            if "d.status='Completed'" in sql:
                return [completed]
            return []

        def upsert(self, table, values, control):
            self.upserts.append((table, values, control))

    fake_db = FakeDB()
    monkeypatch.setattr(ddl.db, 'DBConnection', lambda: fake_db)
    monkeypatch.setattr(
        ddl.mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(tmp_path))
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    monkeypatch.setattr(
        quality, 'recovered_pack_member',
        lambda *args, **kwargs: {
            'matched': True, 'archive_count': 20, 'cache_key': 'content',
            'contained_item': exact.name, 'nzb_name': exact.name,
            'nzb_folder': str(extracted),
        },
    )
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        queue.Queue(), postprocess_queue
    )

    assert recovered == {'downloads': 0, 'postprocessing': 1}
    payload = postprocess_queue.get_nowait()
    assert payload['nzb_name'] == exact.name
    assert payload['nzb_folder'] == str(extracted)
    assert payload['download_info']['contained_item'] == exact.name
    assert fake_db.upserts == [(
        'ddl_info', {'contained_item': exact.name}, {'ID': 'quality-pack'}
    )]


def test_startup_recovers_multiple_exact_members_from_one_cached_pack(
    monkeypatch, tmp_path
):
    extracted_name = 'Wolverine Complete [__51228__]'
    extracted = tmp_path / extracted_name
    nested = extracted / 'Wolverine Complete'
    nested.mkdir(parents=True)
    first = nested / 'Wolverine v2 0-1.cbr'
    second = nested / 'Wolverine v2 102.5.cbr'
    first.write_bytes(b'cached-one')
    second.write_bytes(b'cached-two')
    completed = [
        {
            'id': 'cached-minus-one', 'status': 'Completed',
            'series': 'Wolverine #-1', 'comicid': 'comic',
            'issueid': 'minus-one', 'filename': extracted_name,
            'tmp_filename': None,
            'contained_item': str(first.relative_to(extracted)),
        },
        {
            'id': 'cached-special', 'status': 'Completed',
            'series': 'Wolverine #102.5', 'comicid': 'comic',
            'issueid': 'special', 'filename': extracted_name,
            'tmp_filename': None,
            'contained_item': str(second.relative_to(extracted)),
        },
    ]

    class FakeDB:
        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return []
            if "d.status='Completed'" in sql:
                return completed
            return []

        def upsert(self, *args, **kwargs):
            pass

    monkeypatch.setattr(ddl.db, 'DBConnection', FakeDB)
    monkeypatch.setattr(
        ddl.mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(tmp_path))
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    monkeypatch.setattr(
        quality, 'recovered_pack_member', lambda *args, **kwargs: None
    )
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        queue.Queue(), postprocess_queue
    )

    assert recovered == {'downloads': 0, 'postprocessing': 2}
    payloads = [postprocess_queue.get_nowait() for _ in range(2)]
    assert [payload['nzb_name'] for payload in payloads] == [
        first.name, second.name,
    ]
    assert all(payload['nzb_folder'] == str(nested) for payload in payloads)


def test_startup_quality_pack_mismatch_never_traverses_full_archive(
    monkeypatch, tmp_path
):
    extracted_name = 'Wrong Series 001-012 [__issue__]'
    extracted = tmp_path / extracted_name
    extracted.mkdir()
    (extracted / 'Wrong Series 001.cbz').write_bytes(b'cached')
    completed = {
        'id': 'quality-pack', 'status': 'Completed',
        'series': 'Expected Series #1', 'comicid': 'comic',
        'issueid': 'issue', 'filename': extracted_name + '.zip',
        'tmp_filename': None, 'contained_item': None,
    }

    class FakeDB:
        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return []
            if "d.status='Completed'" in sql:
                return [completed]
            return []

    fake_db = FakeDB()
    monkeypatch.setattr(ddl.db, 'DBConnection', lambda: fake_db)
    monkeypatch.setattr(
        ddl.mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(tmp_path))
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    monkeypatch.setattr(
        quality, 'recovered_pack_member',
        lambda *args, **kwargs: {
            'matched': False, 'archive_count': 12, 'cache_key': 'content',
        },
    )
    failures = []
    monkeypatch.setattr(
        quality, 'download_failed',
        lambda *args, **kwargs: failures.append((args, kwargs)) or True,
    )
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        queue.Queue(), postprocess_queue
    )

    assert recovered == {'downloads': 0, 'postprocessing': 0}
    assert postprocess_queue.empty()
    assert extracted.exists()
    assert failures[0][0][0] == 'issue'
    assert failures[0][1]['reject_pack_content'] is True
    assert failures[0][1]['pack_path'] == str(extracted)


def test_startup_extracts_persisted_zip_before_postprocessing(
    monkeypatch, tmp_path
):
    zip_name = 'Green Arrow 000-052 [__issue__].zip'
    zip_path = tmp_path / zip_name
    with zipfile.ZipFile(zip_path, 'w') as archive:
        archive.writestr('Green Arrow pack/Green Arrow 001.cbr', b'cached')
    completed = {
        'id': '123-comic',
        'status': 'Completed',
        'series': 'Green Arrow #0-52',
        'comicid': 'comic',
        'issueid': 'issue',
        'filename': zip_name,
        'tmp_filename': None,
    }

    class FakeDB:
        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return []
            if "d.status='Completed'" in sql:
                return [completed]
            return []

    monkeypatch.setattr(ddl.db, 'DBConnection', FakeDB)
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        queue.Queue(), postprocess_queue
    )

    extracted = tmp_path / 'Green Arrow 000-052 [__issue__]'
    assert recovered == {'downloads': 0, 'postprocessing': 1}
    assert not zip_path.exists()
    assert (extracted / 'Green Arrow pack' / 'Green Arrow 001.cbr').exists()
    payload = postprocess_queue.get_nowait()
    assert payload['nzb_folder'] == str(extracted)
    assert payload['nzb_name'] == extracted.name
