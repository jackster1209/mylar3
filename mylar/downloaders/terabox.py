"""Authenticated downloads from public TeraBox shares via the official CLI."""

import datetime
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

import requests

import mylar
from mylar import db, helpers, logger


CLI_NAME = 'terabox'
CONFIG_HOME_ENV = 'MYLAR_TERABOX_CONFIG_HOME'
DEFAULT_CONFIG_HOME_NAME = 'terabox-cli-home'
MAX_COMIC_BYTES = 512 * 1024 * 1024
CLEANUP_RETRY_LIMIT = 100
COMIC_EXTENSIONS = {'.cbz', '.cbr', '.cb7', '.pdf'}
ALLOWED_HOSTS = {
    'terabox.app', 'www.terabox.app',
    'terabox.com', 'www.terabox.com',
    '1024tera.com', 'www.1024tera.com',
    '1024terabox.com', 'www.1024terabox.com',
    'teraboxshare.com', 'www.teraboxshare.com',
    'teraboxlink.com', 'www.teraboxlink.com',
    'terasharefile.com', 'www.terasharefile.com',
    'terafileshare.com', 'www.terafileshare.com',
    'terasharelink.com', 'www.terasharelink.com',
}
GETCOMICS_WRAPPER_HOSTS = {
    'getcomics.org', 'www.getcomics.org',
    'getcomics.info', 'www.getcomics.info',
}
REDIRECT_INTERMEDIATE_HOSTS = {
    'teraboxapp.com', 'www.teraboxapp.com',
}


def config_home():
    return os.environ.get(CONFIG_HOME_ENV) or os.path.join(
        mylar.DATA_DIR, DEFAULT_CONFIG_HOME_NAME
    )


def config_path():
    # CLI 1.1.0 advertises --config but still loads and refreshes credentials
    # through its XDG config directory. Keep the vendor layout isolated below
    # Mylar's data directory and set both HOME and XDG_CONFIG_HOME per process.
    return os.path.join(config_home(), 'terabox', 'config.json')


def cli_path():
    return shutil.which(CLI_NAME)


def configured():
    """Return whether the official CLI has a non-expired persisted login."""
    if not cli_path() or not os.path.isfile(config_path()):
        return False
    try:
        with open(config_path(), 'r', encoding='utf-8') as handle:
            expires_at = json.load(handle).get('auth', {}).get('expires_at')
        if expires_at is not None and float(expires_at) <= time.time() + 60:
            return False
    except (OSError, TypeError, ValueError, AttributeError):
        # Preserve compatibility with legacy CLI config layouts. The command
        # boundary still fails closed if their authorization is unusable.
        pass
    return True


def _safe_share_url(url):
    try:
        parsed = urllib.parse.urlparse(str(url))
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme != 'https'
        or parsed.hostname not in ALLOWED_HOSTS
        or parsed.username
        or parsed.password
    ):
        return None
    return parsed.geturl()


def _safe_redirect_url(url, allowed_hosts):
    try:
        parsed = urllib.parse.urlparse(str(url))
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme != 'https'
        or parsed.hostname not in allowed_hosts
        or parsed.username
        or parsed.password
    ):
        return None
    return parsed.geturl()


def _parse_json_output(output):
    text = (output or '').strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        pass

    # CLI 1.1.0 writes provider debug records to stdout even with --json and
    # then appends a pretty-printed JSON result. Decode the final complete JSON
    # value without trusting or logging the preceding signed-link diagnostics.
    decoder = json.JSONDecoder()
    for index, character in enumerate(text):
        if character not in '{[':
            continue
        try:
            value, end = decoder.raw_decode(text[index:])
        except (TypeError, ValueError):
            continue
        if not text[index + end:].strip():
            return value
    return None


def _find_file_entries(value):
    """Find CLI JSON objects that describe downloadable files."""
    entries = []
    if isinstance(value, dict):
        fsid = value.get('fs_id', value.get('fsid'))
        filename = value.get('server_filename', value.get('name'))
        if fsid is not None and filename:
            entries.append({
                'fsid': str(fsid),
                'name': str(filename),
                'size': value.get('size'),
                'isdir': value.get('isdir', value.get('is_dir', 0)),
                'path': value.get('path'),
            })
        for child in value.values():
            entries.extend(_find_file_entries(child))
    elif isinstance(value, list):
        for child in value:
            entries.extend(_find_file_entries(child))
    return entries


def _select_file(entries):
    valid = []
    seen = set()
    for entry in entries:
        if str(entry.get('isdir', 0)).lower() in ('1', 'true'):
            continue
        filename = entry['name']
        extension = Path(filename).suffix.lower()
        try:
            size = int(entry.get('size'))
        except (TypeError, ValueError):
            continue
        key = (entry['fsid'], entry['name'], size)
        if (
            key in seen
            or extension not in COMIC_EXTENSIONS
            or filename != Path(filename).name
            or '/' in filename
            or '\\' in filename
            or size <= 0
            or size > MAX_COMIC_BYTES
        ):
            continue
        seen.add(key)
        valid.append(dict(entry, size=size))
    return valid[0] if len(valid) == 1 else None


def _resolved_share_url(wrapper_url, session=None):
    direct_share = _safe_share_url(wrapper_url)
    if direct_share is not None:
        return direct_share
    request_session = session or requests.Session()
    current = _safe_redirect_url(wrapper_url, GETCOMICS_WRAPPER_HOSTS)
    if current is None:
        return None
    redirect_hosts = (
        ALLOWED_HOSTS | GETCOMICS_WRAPPER_HOSTS | REDIRECT_INTERMEDIATE_HOSTS
    )
    for _ in range(6):
        response = request_session.get(
            current,
            allow_redirects=False,
            headers={'User-Agent': 'mylar3-terabox/1.0'},
            timeout=(30, 30),
        )
        try:
            if response.status_code in (301, 302, 303, 307, 308):
                target = urllib.parse.urljoin(
                    current, response.headers.get('Location') or ''
                )
                parsed_target = urllib.parse.urlparse(target)
                if (
                    parsed_target.scheme == 'http'
                    and parsed_target.hostname in ALLOWED_HOSTS
                    and not parsed_target.username
                    and not parsed_target.password
                ):
                    # Some TeraBox redirectors still emit an HTTP URL for an
                    # official host. Never transmit over that hop; upgrade the
                    # exact allowlisted destination to HTTPS before fetching.
                    target = urllib.parse.urlunparse(
                        parsed_target._replace(scheme='https')
                    )
                current = _safe_redirect_url(target, redirect_hosts)
                if current is None:
                    return None
                continue
            if 200 <= response.status_code < 300:
                return _safe_share_url(current)
            return None
        finally:
            response.close()
    return None


class TeraBox(object):
    def __init__(self, runner=None, session=None):
        self.runner = runner or subprocess.run
        self.session = session or requests.Session()
        if mylar.CONFIG.ENABLE_PROXY:
            self.session.proxies.update({
                'http': mylar.CONFIG.HTTP_PROXY,
                'https': mylar.CONFIG.HTTPS_PROXY,
            })

    def _command(self, *args, timeout=60):
        executable = cli_path()
        if not executable:
            raise RuntimeError('official TeraBox CLI is not installed')
        environment = os.environ.copy()
        environment['HOME'] = config_home()
        environment['XDG_CONFIG_HOME'] = config_home()
        return self.runner(
            [executable, '--no-check-update', '--json'] + list(args),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )

    def _failure(self, reason, filename=None):
        logger.warn('[TERABOX] %s', reason)
        return {
            'success': False,
            'filename': filename,
            'path': None,
            'link_type_failure': 'GC-Terabox',
            'reason': reason,
        }

    @staticmethod
    def _now():
        return datetime.datetime.now(datetime.timezone.utc).isoformat()

    @staticmethod
    def _config():
        try:
            with open(config_path(), 'r', encoding='utf-8') as handle:
                value = json.load(handle)
        except (OSError, TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    @classmethod
    def _safe_cloud_path(cls, path):
        """Restrict deletion to a direct child of the CLI's private root."""
        config = cls._config() or {}
        root = str(config.get('permission', {}).get('root_dir') or '')
        candidate = str(path or '')
        if not root or not candidate:
            return None
        root = posixpath.normpath(root)
        candidate = posixpath.normpath(candidate)
        if candidate == root or posixpath.dirname(candidate) != root:
            return None
        return candidate

    @staticmethod
    def _ensure_cleanup_schema(database):
        database.action(
            'CREATE TABLE IF NOT EXISTS terabox_cleanup('
            'id INTEGER PRIMARY KEY AUTOINCREMENT, remote_path TEXT NOT NULL '
            'UNIQUE, remote_fsid TEXT, filename TEXT, size INTEGER, '
            'local_path TEXT, issueid TEXT, record_id TEXT, '
            "state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL "
            'DEFAULT 0, last_error TEXT, created_at TEXT NOT NULL, '
            'updated_at TEXT NOT NULL, completed_at TEXT)'
        )

    def _record_cleanup(self, saved, local_path, issueid, record_id, database):
        remote_path = self._safe_cloud_path(saved.get('path'))
        if remote_path is None:
            logger.warn(
                '[TERABOX] Refusing to queue cleanup outside the private root.'
            )
            return False
        self._ensure_cleanup_schema(database)
        now = self._now()
        database.upsert(
            'terabox_cleanup',
            {
                'created_at': now,
                'remote_fsid': str(saved.get('fsid') or ''),
                'filename': str(saved.get('name') or ''),
                'size': int(saved.get('size') or 0),
                'local_path': str(local_path),
                'issueid': str(issueid),
                'record_id': str(record_id),
                'state': 'pending',
                'attempts': 0,
                'last_error': None,
                'updated_at': now,
                'completed_at': None,
            },
            {'remote_path': remote_path},
        )
        return True

    def _cleanup_failed_staging(self, saved, issueid, record_id):
        """Durably remove a share-save copy when local transfer fails."""
        try:
            success, reason = self._delete_cloud_file(saved)
            if success:
                logger.info(
                    '[TERABOX] Removed failed-transfer staging copy %s.',
                    saved.get('name'),
                )
                return
            database = db.DBConnection()
            if self._record_cleanup(saved, '', issueid, record_id, database):
                logger.warn(
                    '[TERABOX] Deferred failed-transfer staging cleanup for '
                    '%s: %s', saved.get('name'), reason,
                )
        except Exception as error:
            # The durable cleanup table is best-effort here.  Preserve the
            # original transfer error so the queue can try another mirror.
            logger.warn(
                '[TERABOX] Could not queue failed-transfer cleanup for %s: %s',
                saved.get('name'), error,
            )

    def _delete_cloud_file(self, saved):
        """Delete one verified staging file through TeraBox's official API."""
        remote_path = self._safe_cloud_path(saved.get('path'))
        if remote_path is None:
            return False, 'remote path is outside the private TeraBox root'

        # Let the official CLI refresh its token before the API request.
        identity = self._command('whoami', timeout=20)
        if identity.returncode != 0:
            return False, 'TeraBox authorization is missing or expired'
        config = self._config() or {}
        token = config.get('auth', {}).get('access_token')
        api_domain = str(
            config.get('endpoints', {}).get('api_domain') or 'www.terabox.com'
        ).lower()
        if not token or api_domain not in ALLOWED_HOSTS:
            return False, 'TeraBox API authorization is unavailable'

        response = None
        try:
            response = self.session.post(
                'https://%s/openapi/api/filemanager' % api_domain,
                params={
                    'access_tokens': token,
                    'opera': 'delete',
                    'async': 0,
                },
                data={'filelist': json.dumps([remote_path], ensure_ascii=False)},
                headers={'User-Agent': 'mylar3-terabox/1.0'},
                timeout=(30, 30),
            )
            payload = response.json() if response.status_code == 200 else {}
        except (OSError, TypeError, ValueError, requests.RequestException) as error:
            return False, 'TeraBox cleanup request failed: %s' % str(error)[:160]
        finally:
            if response is not None:
                response.close()
        if payload.get('errno') != 0:
            return False, 'TeraBox cleanup returned errno %s' % payload.get(
                'errno', 'unknown'
            )

        remaining, reason = self._cloud_file(saved)
        if reason:
            return False, reason
        if remaining is not None:
            return False, 'TeraBox still lists the staging file after cleanup'
        return True, None

    def cleanup_pending(self, database=None, limit=CLEANUP_RETRY_LIMIT):
        """Retry durable cleanup for locally validated TeraBox downloads."""
        database = database or db.DBConnection()
        self._ensure_cleanup_schema(database)
        rows = database.select(
            "SELECT * FROM terabox_cleanup WHERE state='pending' "
            'ORDER BY id LIMIT ?', [max(1, int(limit))]
        )
        completed = failed = 0
        for row in rows:
            saved = {
                'fsid': row['remote_fsid'],
                'name': row['filename'],
                'size': row['size'],
                'path': row['remote_path'],
                'isdir': 0,
            }
            success, reason = self._delete_cloud_file(saved)
            now = self._now()
            if success:
                database.action(
                    "UPDATE terabox_cleanup SET state='completed',attempts=attempts+1,"
                    'last_error=NULL,updated_at=?,completed_at=? WHERE id=?',
                    [now, now, row['id']],
                )
                completed += 1
                logger.info(
                    '[TERABOX] Removed validated staging copy %s.',
                    row['filename'],
                )
            else:
                database.action(
                    'UPDATE terabox_cleanup SET attempts=attempts+1,last_error=?, '
                    'updated_at=? WHERE id=?', [reason, now, row['id']],
                )
                failed += 1
                logger.warn(
                    '[TERABOX] Deferred staging cleanup for %s: %s',
                    row['filename'], reason,
                )
        return {'checked': len(rows), 'completed': completed, 'failed': failed}

    def _cloud_file(self, selected):
        listing = self._command('ls', '/', timeout=30)
        if listing.returncode != 0:
            return None, (
                'TeraBox could not list its dedicated cloud folder: %s'
                % ((listing.stderr or listing.stdout).strip()[:240]
                   or 'unknown CLI error')
            )
        entries = _find_file_entries(_parse_json_output(listing.stdout))
        matches = [
            entry for entry in entries
            if entry['name'] == selected['name']
            and str(entry.get('isdir', 0)).lower() not in ('1', 'true')
            and str(entry.get('size')) == str(selected['size'])
        ]
        if len(matches) > 1:
            return None, 'TeraBox cloud folder contains ambiguous saved copies'
        return (matches[0], None) if matches else (None, None)

    def ddl_download(self, wrapper_url, record_id, issueid):
        if not configured():
            return self._failure(
                'official TeraBox CLI login is not configured'
            )
        share_url = _resolved_share_url(wrapper_url, self.session)
        if share_url is None:
            return self._failure(
                'GetComics did not resolve to a trusted TeraBox share'
            )

        identity = self._command('whoami', timeout=20)
        if identity.returncode != 0:
            return self._failure(
                'TeraBox authorization is missing or expired'
            )

        listing = self._command('share-list', share_url, timeout=45)
        if listing.returncode != 0:
            reason = (listing.stderr or listing.stdout).strip()
            return self._failure(
                'TeraBox could not list the public share: %s'
                % (reason[:240] or 'unknown CLI error')
            )
        selected = _select_file(_find_file_entries(
            _parse_json_output(listing.stdout)
        ))
        if selected is None:
            return self._failure(
                'TeraBox share did not contain one exact bounded comic archive'
            )

        saved, reason = self._cloud_file(selected)
        if reason:
            return self._failure(reason, selected['name'])
        if saved is None:
            transfer = self._command(
                'share-save', share_url, '--fsid', selected['fsid'],
                '--path', '/', timeout=90,
            )
            if transfer.returncode != 0:
                reason = (transfer.stderr or transfer.stdout).strip()
                return self._failure(
                    'TeraBox could not save the public share into its '
                    'dedicated cloud folder: %s'
                    % (reason[:240] or 'unknown CLI error'),
                    selected['name'],
                )
            saved, reason = self._cloud_file(selected)
            if reason:
                return self._failure(reason, selected['name'])
            if saved is None:
                return self._failure(
                    'TeraBox did not expose the exact saved cloud file',
                    selected['name'],
                )

        download_root = os.path.abspath(mylar.CONFIG.DDL_LOCATION)
        Path(download_root).mkdir(parents=True, exist_ok=True)
        stem, extension = os.path.splitext(selected['name'])
        target_name = '%s[__%s__]%s' % (stem, issueid, extension)
        target = Path(download_root, target_name)
        workdir_prefix = 'terabox-%s-' % re.sub(
            r'[^A-Za-z0-9_-]', '_', str(record_id)
        )
        reused = False
        if target.exists():
            if (
                target.is_file()
                and not target.is_symlink()
                and target.stat().st_size == selected['size']
                and helpers.check_file_condition(str(target))['status']
            ):
                reused = True
                for stale in Path(download_root).glob(workdir_prefix + '*'):
                    if stale.is_dir() and not stale.is_symlink():
                        shutil.rmtree(str(stale), ignore_errors=True)
            else:
                self._cleanup_failed_staging(saved, issueid, record_id)
                return self._failure(
                    'refusing to overwrite a different existing TeraBox file',
                    target_name,
                )

        if not reused:
            workdir = tempfile.mkdtemp(
                prefix=workdir_prefix, dir=download_root,
            )
            try:
                source = Path(workdir, selected['name'])
                download = self._command(
                    'download', '/%s' % selected['name'], str(source),
                    timeout=60 * 60,
                )
                if download.returncode != 0:
                    reason = (download.stderr or download.stdout).strip()
                    self._cleanup_failed_staging(saved, issueid, record_id)
                    return self._failure(
                        'TeraBox download failed: %s'
                        % (reason[:240] or 'unknown CLI error'),
                        selected['name'],
                    )

                if (
                    not source.is_file()
                    or source.is_symlink()
                    or source.stat().st_size != selected['size']
                ):
                    self._cleanup_failed_staging(saved, issueid, record_id)
                    return self._failure(
                        'TeraBox did not produce the exact advertised file and size',
                        selected['name'],
                    )
                condition = helpers.check_file_condition(str(source))
                if not condition['status']:
                    self._cleanup_failed_staging(saved, issueid, record_id)
                    return self._failure(
                        'TeraBox archive failed integrity validation: %s'
                        % condition.get('quality', 'invalid archive'),
                        selected['name'],
                    )
                os.replace(str(source), str(target))
            finally:
                shutil.rmtree(workdir, ignore_errors=True)

        db.DBConnection().upsert(
            'ddl_info',
            {
                'filename': target_name,
                'tmp_filename': target_name,
                'remote_filesize': selected['size'],
                'size': helpers.human_size(selected['size']),
            },
            {'id': record_id},
        )
        try:
            database = db.DBConnection()
            if self._record_cleanup(
                saved, target, issueid, record_id, database
            ):
                self.cleanup_pending(database=database, limit=1)
        except Exception as error:
            # Remote cleanup is retryable housekeeping. The local archive has
            # already passed size and integrity validation, so never turn that
            # safe transfer into a failed download.
            logger.warn(
                '[TERABOX] Could not queue staging cleanup for %s: %s',
                selected['name'], error,
            )
        logger.info(
            '[TERABOX] %s and validated %s (%s bytes).',
            'Reused existing local download' if reused else 'Downloaded',
            target_name, selected['size'],
        )
        return {
            'success': True,
            'filename': target_name,
            'path': str(target),
        }
