import json
import sqlite3
import subprocess
import zipfile
from pathlib import Path
from types import SimpleNamespace

from mylar.downloaders import terabox


class FakeDB:
    def __init__(self):
        self.calls = []

    def upsert(self, table, values, keys):
        self.calls.append((table, values, keys))


class CleanupDB:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row

    def action(self, query, args=None):
        cursor = self.connection.execute(query, args or [])
        self.connection.commit()
        return cursor

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])

    def upsert(self, table, values, keys):
        existing = self.selectone(
            'SELECT 1 FROM %s WHERE %s' % (
                table, ' AND '.join('%s=?' % key for key in keys)
            ), list(keys.values()),
        ).fetchone()
        if existing:
            self.action(
                'UPDATE %s SET %s WHERE %s' % (
                    table, ','.join('%s=?' % key for key in values),
                    ' AND '.join('%s=?' % key for key in keys),
                ), list(values.values()) + list(keys.values()),
            )
        else:
            merged = dict(keys)
            merged.update(values)
            self.action(
                'INSERT INTO %s(%s) VALUES(%s)' % (
                    table, ','.join(merged), ','.join('?' for _ in merged)
                ), list(merged.values()),
            )


class RedirectResponse:
    def __init__(self, status_code=302, location=None):
        self.status_code = status_code
        self.headers = {'Location': location} if location else {}

    def close(self):
        pass


class Session:
    def __init__(self):
        self.proxies = {}

    def get(self, url, *args, **kwargs):
        if 'getcomics.org' in url:
            return RedirectResponse(
                location='https://www.terabox.app/sharing/link?surl=example'
            )
        return RedirectResponse(status_code=200)


def test_configured_rejects_expired_persisted_login(tmp_path, monkeypatch):
    executable = tmp_path / 'terabox'
    executable.write_text('stub')
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({
        'auth': {'access_token': 'secret', 'expires_at': 100},
    }))
    monkeypatch.setattr(terabox, 'cli_path', lambda: str(executable))
    monkeypatch.setattr(terabox, 'config_path', lambda: str(config))
    monkeypatch.setattr(terabox.time, 'time', lambda: 200)

    assert not terabox.configured()

    config.write_text(json.dumps({
        'auth': {'access_token': 'secret', 'expires_at': 400},
    }))
    assert terabox.configured()


def test_configured_accepts_legacy_login_without_expiry(
    tmp_path, monkeypatch
):
    executable = tmp_path / 'terabox'
    executable.write_text('stub')
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'auth': {'access_token': 'secret'}}))
    monkeypatch.setattr(terabox, 'cli_path', lambda: str(executable))
    monkeypatch.setattr(terabox, 'config_path', lambda: str(config))

    assert terabox.configured()


def _archive_bytes(path):
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('001.jpg', b'not-an-image-but-a-valid-zip-member')
    return path.read_bytes()


def test_safe_share_url_is_restricted_to_official_https_hosts():
    assert terabox._safe_share_url(
        'https://www.1024tera.com/sharing/link?surl=abc'
    )
    assert terabox._safe_share_url('http://www.terabox.app/s/abc') is None
    assert terabox._safe_share_url('https://terabox.app.evil.test/s/abc') is None
    assert terabox._safe_share_url('https://user:pass@terabox.app/s/abc') is None


def test_share_resolver_follows_allowlisted_intermediate_to_official_host():
    class ChainedSession:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append(url)
            host = terabox.urllib.parse.urlparse(url).hostname
            if host == 'getcomics.org':
                return RedirectResponse(
                    location='https://teraboxapp.com/s/opaque'
                )
            if host == 'teraboxapp.com':
                return RedirectResponse(
                    location='http://www.1024tera.com/s/final'
                )
            return RedirectResponse(status_code=200)

    session = ChainedSession()
    assert terabox._resolved_share_url(
        'https://getcomics.org/dls/wrapper', session
    ) == 'https://www.1024tera.com/s/final'
    assert session.calls[-1] == 'https://www.1024tera.com/s/final'


def test_share_resolver_accepts_probed_direct_official_share_without_request():
    class NoRequestSession:
        def get(self, url, **kwargs):
            raise AssertionError('direct official shares need no redirect probe')

    assert terabox._resolved_share_url(
        'https://1024terabox.com/s/direct', NoRequestSession()
    ) == 'https://1024terabox.com/s/direct'


def test_share_resolver_rejects_untrusted_redirect_before_requesting_it():
    class EvilSession:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append(url)
            return RedirectResponse(location='https://example.test/private')

    session = EvilSession()
    assert terabox._resolved_share_url(
        'https://getcomics.org/dls/wrapper', session
    ) is None
    assert session.calls == ['https://getcomics.org/dls/wrapper']


def test_select_file_requires_one_exact_bounded_comic():
    one = [{
        'fsid': '1', 'name': 'Example.cbz', 'size': 1024, 'isdir': 0,
    }]
    assert terabox._select_file(one)['fsid'] == '1'
    assert terabox._select_file(one + [dict(one[0], fsid='2')]) is None
    assert terabox._select_file([
        {'fsid': '1', 'name': 'video.mkv', 'size': 1024, 'isdir': 0},
    ]) is None
    assert terabox._select_file([
        {'fsid': '1', 'name': '../escape.cbz', 'size': 1024, 'isdir': 0},
    ]) is None


def test_parse_json_output_uses_final_pretty_json_after_cli_debug():
    output = (
        '[DEBUG] response: {"errno":0}\n'
        '{\n  "files": [{"fs_id": 1, "name": "Example.cbz", '
        '"size": 10}]\n}\n'
    )
    assert terabox._parse_json_output(output)['files'][0]['fs_id'] == 1
    assert terabox._select_file([
        {
            'fsid': '1', 'name': 'huge.cbz',
            'size': terabox.MAX_COMIC_BYTES + 1, 'isdir': 0,
        },
    ]) is None


def test_official_cli_download_is_size_and_archive_validated(
    tmp_path, monkeypatch
):
    source = tmp_path / 'source.cbz'
    content = _archive_bytes(source)
    source.unlink()
    database = FakeDB()
    config = tmp_path / 'terabox.json'
    config.write_text('{}')
    config_home = tmp_path / 'terabox-home'
    executable = tmp_path / 'terabox'
    executable.write_text('stub')

    monkeypatch.setattr(terabox, 'cli_path', lambda: str(executable))
    monkeypatch.setattr(terabox, 'config_path', lambda: str(config))
    monkeypatch.setattr(terabox, 'config_home', lambda: str(config_home))
    monkeypatch.setattr(terabox.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        terabox.mylar, 'CONFIG', SimpleNamespace(
            DDL_LOCATION=str(tmp_path / 'downloads'),
            ENABLE_PROXY=False,
            HTTP_PROXY=None,
            HTTPS_PROXY=None,
        )
    )
    monkeypatch.setattr(
        terabox.helpers,
        'check_file_condition',
        lambda path: {
            'status': zipfile.is_zipfile(path), 'quality': 'valid zip',
        },
    )

    cloud_saved = {'value': False}

    def runner(command, **kwargs):
        assert kwargs['env']['HOME'] == str(config_home)
        assert kwargs['env']['XDG_CONFIG_HOME'] == str(config_home)
        assert '--config' not in command
        if 'whoami' in command:
            return subprocess.CompletedProcess(command, 0, '{"logged_in":true}', '')
        if 'share-list' in command:
            payload = {'list': [{
                'fs_id': '231318338575439',
                'server_filename': 'Moon Knight 027.cbz',
                'size': len(content),
                'isdir': '0',
            }]}
            stdout = '[DEBUG] provider: {"errno":0}\n' + json.dumps(
                payload, indent=2
            )
            return subprocess.CompletedProcess(command, 0, stdout, '')
        if 'ls' in command:
            files = []
            if cloud_saved['value']:
                files.append({
                    'fs_id': 'saved-1', 'name': 'Moon Knight 027.cbz',
                    'size': len(content), 'is_dir': False,
                })
            return subprocess.CompletedProcess(
                command, 0, json.dumps({'files': files}, indent=2), ''
            )
        if 'share-save' in command:
            cloud_saved['value'] = True
            return subprocess.CompletedProcess(
                command, 0, '{"success":true}', ''
            )
        if 'download' in command:
            destination = Path(command[command.index('download') + 2])
            destination.write_bytes(content)
            return subprocess.CompletedProcess(command, 0, '{"success":true}', '')
        raise AssertionError(command)

    result = terabox.TeraBox(runner=runner, session=Session()).ddl_download(
        'https://getcomics.org/dls/wrapper', 'record-1', '1011782'
    )

    assert result['success'] is True
    assert result['filename'] == 'Moon Knight 027[__1011782__].cbz'
    assert Path(result['path']).read_bytes() == content
    assert database.calls[-1][0] == 'ddl_info'
    assert database.calls[-1][1]['remote_filesize'] == len(content)
    assert not list((tmp_path / 'downloads').glob('terabox-record-1-*'))
    assert cloud_saved['value'] is True


def test_official_cli_reuses_validated_local_target_after_restart(
    tmp_path, monkeypatch
):
    source = tmp_path / 'source.cbz'
    content = _archive_bytes(source)
    source.unlink()
    database = FakeDB()
    config = tmp_path / 'terabox.json'
    config.write_text('{}')
    executable = tmp_path / 'terabox'
    executable.write_text('stub')
    download_root = tmp_path / 'downloads'
    download_root.mkdir()
    target = download_root / 'Moon Knight 027[__1011782__].cbz'
    target.write_bytes(content)
    stale = download_root / 'terabox-record-1-interrupted'
    stale.mkdir()
    (stale / 'Moon Knight 027.cbz').write_bytes(content[:10])

    monkeypatch.setattr(terabox, 'cli_path', lambda: str(executable))
    monkeypatch.setattr(terabox, 'config_path', lambda: str(config))
    monkeypatch.setattr(
        terabox, 'config_home', lambda: str(tmp_path / 'terabox-home')
    )
    monkeypatch.setattr(terabox.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        terabox.mylar, 'CONFIG', SimpleNamespace(
            DDL_LOCATION=str(download_root), ENABLE_PROXY=False,
            HTTP_PROXY=None, HTTPS_PROXY=None,
        )
    )
    monkeypatch.setattr(
        terabox.helpers, 'check_file_condition',
        lambda path: {'status': zipfile.is_zipfile(path), 'quality': 'valid zip'},
    )

    commands = []

    def runner(command, **kwargs):
        commands.append(command)
        if 'whoami' in command:
            return subprocess.CompletedProcess(command, 0, '{}', '')
        if 'share-list' in command:
            payload = {'list': [{
                'fs_id': 'share-1', 'server_filename': 'Moon Knight 027.cbz',
                'size': len(content), 'isdir': 0,
            }]}
            return subprocess.CompletedProcess(
                command, 0, json.dumps(payload), ''
            )
        if 'ls' in command:
            payload = {'files': [{
                'fs_id': 'saved-1', 'name': 'Moon Knight 027.cbz',
                'path': '/private/Moon Knight 027.cbz',
                'size': len(content), 'is_dir': False,
            }]}
            return subprocess.CompletedProcess(
                command, 0, json.dumps(payload), ''
            )
        raise AssertionError(command)

    box = terabox.TeraBox(runner=runner, session=Session())
    monkeypatch.setattr(box, '_record_cleanup', lambda *args: False)
    result = box.ddl_download(
        'https://getcomics.org/dls/wrapper', 'record-1', '1011782'
    )

    assert result['success'] is True
    assert Path(result['path']).read_bytes() == content
    assert not any('download' in command for command in commands)
    assert not stale.exists()
    assert database.calls[-1][1]['filename'] == target.name


def test_official_cli_refuses_ambiguous_share(tmp_path, monkeypatch):
    config = tmp_path / 'terabox.json'
    config.write_text('{}')
    config_home = tmp_path / 'terabox-home'
    executable = tmp_path / 'terabox'
    executable.write_text('stub')
    monkeypatch.setattr(terabox, 'cli_path', lambda: str(executable))
    monkeypatch.setattr(terabox, 'config_path', lambda: str(config))
    monkeypatch.setattr(terabox, 'config_home', lambda: str(config_home))
    monkeypatch.setattr(
        terabox.mylar, 'CONFIG', SimpleNamespace(
            ENABLE_PROXY=False, HTTP_PROXY=None, HTTPS_PROXY=None,
        )
    )

    def runner(command, **kwargs):
        if 'whoami' in command:
            return subprocess.CompletedProcess(command, 0, '{}', '')
        payload = {'list': [
            {'fs_id': '1', 'server_filename': 'One.cbz', 'size': 10},
            {'fs_id': '2', 'server_filename': 'Two.cbz', 'size': 10},
        ]}
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), '')

    result = terabox.TeraBox(runner=runner, session=Session()).ddl_download(
        'https://getcomics.org/dls/wrapper', 'record-1', '123'
    )

    assert result['success'] is False
    assert 'one exact bounded comic archive' in result['reason']


def test_cleanup_deletes_only_validated_file_in_private_root(
    tmp_path, monkeypatch
):
    root = '/From：Other Applications/mylar-private-root'
    remote_path = root + '/Example 001.cbz'
    config_home = tmp_path / 'terabox-home'
    config = config_home / 'terabox' / 'config.json'
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({
        'auth': {'access_token': 'secret-token'},
        'endpoints': {'api_domain': 'www.terabox.com'},
        'permission': {'root_dir': root},
    }))
    executable = tmp_path / 'terabox'
    executable.write_text('stub')
    monkeypatch.setattr(terabox, 'cli_path', lambda: str(executable))
    monkeypatch.setattr(terabox, 'config_home', lambda: str(config_home))
    monkeypatch.setattr(terabox, 'config_path', lambda: str(config))
    monkeypatch.setattr(
        terabox.mylar, 'CONFIG', SimpleNamespace(
            ENABLE_PROXY=False, HTTP_PROXY=None, HTTPS_PROXY=None,
        )
    )

    deleted = {'value': False}

    def runner(command, **kwargs):
        if 'whoami' in command:
            return subprocess.CompletedProcess(command, 0, '{}', '')
        if 'ls' in command:
            files = [] if deleted['value'] else [{
                'fs_id': 'saved-1', 'name': 'Example 001.cbz',
                'path': remote_path, 'size': 1024, 'is_dir': False,
            }]
            return subprocess.CompletedProcess(
                command, 0, json.dumps({'files': files}), ''
            )
        raise AssertionError(command)

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {'errno': 0, 'info': [{'errno': 0, 'path': remote_path}]}

        @staticmethod
        def close():
            pass

    class DeleteSession(Session):
        def __init__(self):
            super().__init__()
            self.posts = []

        def post(self, url, **kwargs):
            self.posts.append((url, kwargs))
            assert kwargs['params']['access_tokens'] == 'secret-token'
            assert json.loads(kwargs['data']['filelist']) == [remote_path]
            deleted['value'] = True
            return Response()

    database = CleanupDB()
    session = DeleteSession()
    box = terabox.TeraBox(runner=runner, session=session)
    saved = {
        'fsid': 'saved-1', 'name': 'Example 001.cbz', 'path': remote_path,
        'size': 1024, 'isdir': 0,
    }
    assert box._record_cleanup(
        saved, '/downloads/Example 001.cbz', '123', 'record-1', database
    )
    assert box.cleanup_pending(database) == {
        'checked': 1, 'completed': 1, 'failed': 0,
    }
    row = database.selectone('SELECT * FROM terabox_cleanup').fetchone()
    assert row['state'] == 'completed'
    assert row['attempts'] == 1
    assert len(session.posts) == 1


def test_cleanup_rejects_paths_outside_private_root(tmp_path, monkeypatch):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({
        'permission': {'root_dir': '/private/mylar'},
    }))
    monkeypatch.setattr(terabox, 'config_path', lambda: str(config))
    monkeypatch.setattr(
        terabox.mylar, 'CONFIG', SimpleNamespace(
            ENABLE_PROXY=False, HTTP_PROXY=None, HTTPS_PROXY=None,
        )
    )
    box = terabox.TeraBox(runner=lambda *args, **kwargs: None, session=Session())

    assert box._safe_cloud_path('/private/mylar/Example.cbz')
    assert box._safe_cloud_path('/private/mylar') is None
    assert box._safe_cloud_path('/private/other/Example.cbz') is None
    assert box._safe_cloud_path('/private/mylar/nested/Example.cbz') is None
