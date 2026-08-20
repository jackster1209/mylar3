import json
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
