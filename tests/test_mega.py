import json
import urllib.parse
from types import SimpleNamespace

import mylar
from mylar.downloaders import mega


class Response:
    def __init__(self, payload=None, body=b'', status_code=200, headers=None):
        self.payload = payload
        self.body = body
        self.status_code = status_code
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError('HTTP %s' % self.status_code)

    def json(self):
        return self.payload

    def iter_content(self, chunk_size):
        yield self.body

    @property
    def content(self):
        return self.body

    def close(self):
        pass


def test_getcomics_mega_redirect_preserves_legacy_url_key():
    class Session:
        def head(self, url, **kwargs):
            assert kwargs['allow_redirects'] is False
            assert kwargs['headers']['User-Agent'] == 'mylar3-mega/1.0'
            return Response(
                status_code=302,
                headers={
                    'Location': 'https://mega.nz/#!C6ZkyQJB!valid-key'
                },
            )

    assert mega._resolve_getcomics_mega_link(
        'https://getcomics.org/dls/wrapped', Session()
    ) == {'link': 'https://mega.nz/#!C6ZkyQJB!valid-key'}


def test_getcomics_mega_redirect_rate_limit_is_retryable():
    class Session:
        def head(self, url, **kwargs):
            return Response(status_code=429, headers={'Retry-After': '45'})

    assert mega._resolve_getcomics_mega_link(
        'https://getcomics.org/dls/wrapped', Session()
    ) == {'transient': True, 'retry_after': 45}


def test_wut_premiumize_fallback_downloads_one_sized_comic(
    monkeypatch, tmp_path
):
    payload = b'Rar!\x1a\x07\x00comic-data'
    upserts = []

    class Session:
        def post(self, url, **kwargs):
            assert kwargs['headers']['Authorization'] == 'Bearer test-token'
            assert 'mega.nz/file/' in kwargs['data']
            return Response({
                'ok': True,
                'content': [{
                    'path': 'Series 003 (2024).cbr',
                    'size': len(payload),
                    'link': 'https://energy.test/signed-file',
                }],
            })

        def get(self, url, **kwargs):
            if 'getcomics.org/dls/' in url:
                response = Response()
                response.headers = {
                    'Location': 'https://mega.nz/file/example#key'
                }
                return response
            assert url == 'https://energy.test/signed-file'
            return Response(body=payload)

    class Database:
        def upsert(self, table, values, control):
            upserts.append((table, values, control))

    monkeypatch.setenv('MYLAR_WUT_AGENT_TOKEN', 'test-token')
    monkeypatch.setattr(
        mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(tmp_path))
    )
    monkeypatch.setattr(mega.db, 'DBConnection', Database)

    result = mega.WUTPremiumizeFallback(Session()).ddl_download(
        'https://getcomics.org/dls/example', 'record-1', 'issue-3'
    )

    assert result['success'] is True
    assert result['filename'] == 'Series 003 (2024)[__issue-3__].cbr'
    assert (tmp_path / result['filename']).read_bytes() == payload
    assert upserts[0][1]['remote_filesize'] == str(len(payload))


def test_wut_premiumize_fallback_fails_closed_on_size_change(
    monkeypatch, tmp_path
):
    class Session:
        def post(self, url, **kwargs):
            return Response({
                'ok': True,
                'content': [{
                    'path': 'Series 003 (2024).cbr',
                    'size': 100,
                    'link': 'https://energy.test/signed-file',
                }],
            })

        def get(self, url, **kwargs):
            return Response(body=b'not-100-bytes')

    monkeypatch.setenv('MYLAR_WUT_AGENT_TOKEN', 'test-token')
    monkeypatch.setattr(
        mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(tmp_path))
    )

    result = mega.WUTPremiumizeFallback(Session()).ddl_download(
        'https://mega.nz/file/example#key', 'record-1', 'issue-3'
    )

    assert result is None
    assert list(tmp_path.iterdir()) == []


def test_wut_premiumize_fallback_uses_verified_ranged_bridge(
    monkeypatch, tmp_path
):
    payload = b'Rar!\x1a\x07\x00comic-data'
    original_name = 'Series 003 (2024).cbr'
    actions = []

    class Session:
        def post(self, url, **kwargs):
            request = json.loads(kwargs['data'])
            actions.append(request['action'])
            if request['action'] == 'premiumize-direct-link':
                return Response({
                    'ok': True,
                    'content': [{
                        'path': original_name,
                        'size': len(payload),
                        'link': 'https://energy.test/signed-file',
                    }],
                })
            assert request == {
                'action': 'premiumize-comic-chunk',
                'sourceUrl': 'https://mega.nz/file/example#key',
                'offset': 0,
                'length': len(payload),
            }
            return Response(
                body=payload,
                status_code=206,
                headers={
                    'Content-Range': 'bytes 0-%s/%s'
                    % (len(payload) - 1, len(payload)),
                    'X-Comic-Name': urllib.parse.quote(original_name),
                    'X-Comic-Size': str(len(payload)),
                },
            )

        def get(self, url, **kwargs):
            raise RuntimeError('direct CDN timed out')

    class Database:
        def upsert(self, table, values, control):
            pass

    monkeypatch.setenv('MYLAR_WUT_AGENT_TOKEN', 'test-token')
    monkeypatch.setattr(
        mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(tmp_path))
    )
    monkeypatch.setattr(mega.db, 'DBConnection', Database)

    result = mega.WUTPremiumizeFallback(Session()).ddl_download(
        'https://mega.nz/file/example#key', 'record-1', 'issue-3'
    )

    assert result['success'] is True
    assert (tmp_path / result['filename']).read_bytes() == payload
    assert actions == [
        'premiumize-direct-link',
        'premiumize-comic-chunk',
    ]


def test_wut_premiumize_fallback_is_optional(monkeypatch, tmp_path):
    monkeypatch.delenv('MYLAR_WUT_AGENT_TOKEN', raising=False)
    monkeypatch.setenv(
        'MYLAR_WUT_AGENT_TOKEN_FILE', str(tmp_path / 'missing-token')
    )
    monkeypatch.setattr(
        mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(tmp_path))
    )

    assert mega.WUTPremiumizeFallback().ddl_download(
        'https://mega.nz/file/example#key', 'record-1', 'issue-3'
    ) is None


def test_mega_shared_ip_limit_is_retryable(monkeypatch, tmp_path):
    (tmp_path / 'mega').mkdir()

    class Client:
        def login(self):
            return self

        def get_public_url_info(self, link):
            raise RuntimeError(
                'ETOOMANY, Too many concurrent IP addresses are accessing '
                'this upload target URL'
            )

    class Database:
        def upsert(self, table, values, control):
            pass

    monkeypatch.setattr(mega, 'Mega', Client)
    monkeypatch.setattr(mega.db, 'DBConnection', Database)
    monkeypatch.setattr(
        mega.WUTPremiumizeFallback,
        'ddl_download',
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )

    result = mega.MegaNZ().ddl_download(
        'https://mega.nz/file/example#key',
        None,
        'record-1',
        'issue-3',
        'GC-Mega',
    )

    assert result == {
        'success': False,
        'filename': None,
        'path': None,
        'transient': True,
        'retry_after': 300,
        'shared_cooldown': False,
    }
