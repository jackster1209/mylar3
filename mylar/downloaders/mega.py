
#  This file is part of Mylar.
#
#  Mylar is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  Mylar is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU General Public License for more details.
#
#  You should have received a copy of the GNU General Public License
#  along with Mylar.  If not, see <http://www.gnu.org/licenses/>.

import requests
import sys
import os
import datetime
import time
import json
import urllib.parse
from pathlib import Path
from mega import Mega
import mylar
from mylar import db, helpers, logger


_WUT_AGENT_URL = 'https://wut.jimmyl.ai/api/agent/media'
_WUT_TOKEN_FILE = '/run/secrets/wut-agent-token'
_COMIC_EXTENSIONS = ('.cbz', '.cbr', '.cb7', '.pdf')
_WUT_CHUNK_SIZE = 2 * 1024 * 1024


def _resolve_getcomics_mega_link(source_url, session=None):
    """Resolve a GetComics wrapper without exhausting it on throttling."""
    parsed = urllib.parse.urlparse(source_url)
    if parsed.hostname not in ('getcomics.org', 'www.getcomics.org'):
        return {'link': source_url}

    client = session or requests.Session()
    try:
        response = client.head(
            source_url,
            headers={'User-Agent': 'mylar3-mega/1.0'},
            allow_redirects=False,
            timeout=(30, 30),
        )
    except requests.RequestException as error:
        logger.warn('[MEGA] GetComics redirect lookup is transient: %s', error)
        return {'transient': True, 'retry_after': 120}
    try:
        if response.status_code == 429:
            try:
                retry_after = max(1, int(response.headers.get('Retry-After', 120)))
            except (TypeError, ValueError):
                retry_after = 120
            return {'transient': True, 'retry_after': retry_after}
        if response.status_code not in (301, 302, 303, 307, 308):
            logger.warn(
                '[MEGA] GetComics wrapper returned HTTP %s without a redirect.',
                response.status_code,
            )
            return {'transient': True, 'retry_after': 120}
        location = urllib.parse.urljoin(
            source_url, response.headers.get('Location', '')
        )
        target = urllib.parse.urlparse(location)
        if target.scheme != 'https' or target.hostname not in (
            'mega.nz',
            'www.mega.nz',
        ):
            logger.warn('[MEGA] GetComics returned an unexpected redirect target.')
            return {'transient': True, 'retry_after': 120}
        return {'link': location}
    finally:
        response.close()


def _wut_agent_token():
    """Load the agent credential without putting it in image or logs."""
    token = os.environ.get('MYLAR_WUT_AGENT_TOKEN', '').strip()
    if token:
        return token
    token_file = os.environ.get(
        'MYLAR_WUT_AGENT_TOKEN_FILE', _WUT_TOKEN_FILE
    )
    try:
        with open(token_file, encoding='utf-8') as stream:
            return stream.read().strip()
    except OSError:
        return None


def _premiumize_max_size():
    raw_size = os.environ.get(
        'MYLAR_PREMIUMIZE_MAX_SIZE', str(512 * 1024 * 1024)
    )
    try:
        return max(1, int(raw_size))
    except (TypeError, ValueError):
        return 512 * 1024 * 1024


class WUTPremiumizeFallback(object):
    """Resolve an exact blocked Mega file through the private WUT API."""

    def __init__(self, session=None):
        self.session = session or requests.Session()
        self.dl_location = os.path.join(mylar.CONFIG.DDL_LOCATION)

    def _agent_headers(self, token):
        return {
            'Authorization': 'Bearer %s' % token,
            'Content-Type': 'application/json',
            'User-Agent': 'mylar3-premiumize-fallback/1.0',
        }

    def _download_chunked(
        self, source_url, original_name, expected_size, temporary, token
    ):
        offset = 0
        with open(temporary, 'wb') as stream:
            while offset < expected_size:
                length = min(_WUT_CHUNK_SIZE, expected_size - offset)
                response = self.session.post(
                    os.environ.get('MYLAR_WUT_AGENT_URL', _WUT_AGENT_URL),
                    headers=self._agent_headers(token),
                    data=json.dumps({
                        'action': 'premiumize-comic-chunk',
                        'sourceUrl': source_url,
                        'offset': offset,
                        'length': length,
                    }),
                    timeout=(30, 40),
                )
                try:
                    response.raise_for_status()
                    end = offset + length - 1
                    expected_range = 'bytes %s-%s/%s' % (
                        offset, end, expected_size
                    )
                    if response.status_code != 206:
                        raise IOError('ranged bridge did not return HTTP 206')
                    if response.headers.get('Content-Range') != expected_range:
                        raise IOError('ranged bridge returned a mismatched range')
                    if response.headers.get('X-Comic-Size') != str(
                        expected_size
                    ):
                        raise IOError('ranged bridge returned a mismatched size')
                    bridged_name = urllib.parse.unquote(
                        response.headers.get('X-Comic-Name', '')
                    )
                    if bridged_name != original_name:
                        raise IOError('ranged bridge returned a different comic')
                    chunk = response.content
                    if len(chunk) != length:
                        raise IOError('ranged bridge returned a short chunk')
                    stream.write(chunk)
                    offset += length
                finally:
                    response.close()

    def ddl_download(self, source_url, record_id, issueid):
        token = _wut_agent_token()
        if not token:
            return None

        temporary = None
        try:
            parsed_source = urllib.parse.urlparse(source_url)
            if parsed_source.hostname in ('getcomics.org', 'www.getcomics.org'):
                redirect = self.session.get(
                    source_url,
                    headers={'User-Agent': 'mylar3-premiumize-fallback/1.0'},
                    allow_redirects=False,
                    timeout=(30, 30),
                )
                try:
                    source_url = urllib.parse.urljoin(
                        source_url, redirect.headers.get('Location', '')
                    )
                finally:
                    redirect.close()
            parsed_source = urllib.parse.urlparse(source_url)
            if (
                parsed_source.scheme != 'https'
                or parsed_source.hostname not in ('mega.nz', 'www.mega.nz')
            ):
                raise ValueError('GetComics did not resolve to a Mega link')

            response = self.session.post(
                os.environ.get('MYLAR_WUT_AGENT_URL', _WUT_AGENT_URL),
                headers=self._agent_headers(token),
                data=json.dumps({
                    'action': 'premiumize-direct-link',
                    'sourceUrl': source_url,
                }),
                timeout=(30, 60),
            )
            response.raise_for_status()
            result = response.json()
            content = result.get('content') if result.get('ok') else None
            if not isinstance(content, list) or len(content) != 1:
                raise ValueError('resolver did not return one exact file')

            entry = content[0]
            original_name = os.path.basename(str(entry.get('path') or ''))
            stem, extension = os.path.splitext(original_name)
            if not stem or extension.lower() not in _COMIC_EXTENSIONS:
                raise ValueError('resolver returned a non-comic filename')
            try:
                expected_size = int(entry.get('size'))
            except (TypeError, ValueError):
                raise ValueError('resolver did not return a verified file size')
            if not 0 < expected_size <= _premiumize_max_size():
                raise ValueError('resolver file size is outside the safe bound')

            signed_url = str(entry.get('link') or '')
            parsed_url = urllib.parse.urlparse(signed_url)
            if (
                parsed_url.scheme != 'https'
                or not parsed_url.hostname
                or parsed_url.username
                or parsed_url.password
            ):
                raise ValueError('resolver returned an unsafe download URL')

            filename = '%s[__%s__]%s' % (stem, issueid, extension)
            target = os.path.join(self.dl_location, filename)
            temporary = '%s.part' % target
            try:
                download = self.session.get(
                    signed_url,
                    headers={
                        'User-Agent': 'mylar3-premiumize-fallback/1.0'
                    },
                    stream=True,
                    timeout=(30, 60),
                )
                try:
                    download.raise_for_status()
                    with open(temporary, 'wb') as stream:
                        for chunk in download.iter_content(
                            chunk_size=1024 * 1024
                        ):
                            if chunk:
                                stream.write(chunk)
                finally:
                    download.close()
            except Exception as direct_error:
                try:
                    os.remove(temporary)
                except OSError:
                    pass
                logger.info(
                    '[WUT-PREMIUMIZE] Direct CDN download failed (%s); '
                    'trying the authenticated ranged bridge.',
                    direct_error,
                )
                self._download_chunked(
                    source_url,
                    original_name,
                    expected_size,
                    temporary,
                    token,
                )

            received_size = os.path.getsize(temporary)
            if received_size != expected_size:
                raise IOError(
                    'resolver download size changed (%s != %s)'
                    % (received_size, expected_size)
                )
            os.replace(temporary, target)
            temporary = None

            db.DBConnection().upsert(
                'ddl_info',
                {
                    'filename': filename,
                    'tmp_filename': filename,
                    'remote_filesize': str(expected_size),
                    'size': helpers.human_size(expected_size),
                },
                {'id': record_id},
            )
            logger.info(
                '[WUT-PREMIUMIZE] Downloaded one verified exact Mega file '
                'after the direct host rejected this server.'
            )
            return {
                'success': True,
                'filename': filename,
                'path': target,
            }
        except Exception as error:
            logger.info(
                '[WUT-PREMIUMIZE] Exact Mega fallback unavailable: %s',
                error,
            )
            if temporary:
                try:
                    os.remove(temporary)
                except OSError:
                    pass
            return None

class MegaNZ(object):

    def __init__(self, query=None, session=None):
        # if query is None, it's downloading not searching.
        self.query = query
        self.dl_location = os.path.join(mylar.CONFIG.DDL_LOCATION, 'mega')
        self.wrote_tmp = False
        self.session = session or requests.Session()

    def ddl_download(self, link, filename, id, issueid=None, site=None):
        self.id = id
        if self.dl_location is not None and not os.path.isdir(
            self.dl_location
        ):
            checkdirectory = mylar.filechecker.validateAndCreateDirectory(
                self.dl_location, True
            )
            if not checkdirectory:
                logger.warn(
                    '[ABORTING] Error trying to validate/create DDL download'
                    ' directory: %s.' % self.dl_location
                )
                return {"success": False, "filename": filename, "path": None}


        logger.info('trying link: %s' % (link,))
        logger.info('dl_location: %s / filename: %s' % (self.dl_location, filename))

        resolved = _resolve_getcomics_mega_link(link, self.session)
        if resolved.get('transient'):
            return {
                'success': False,
                'filename': filename,
                'path': None,
                'transient': True,
                'retry_after': resolved.get('retry_after', 120),
            }
        link = resolved['link']

        mega = Mega()
        try:
            m = mega.login()
            # ddl -mega from gc filename isn't known until AFTER file begins downloading
            # try to get it using the pulic_url_info endpoint
            pui = m.get_public_url_info(link)
            if pui:
                filesize = pui['size']
                filename = pui['name']

                myDB = db.DBConnection()
                # write the filename to the db for tracking purposes...
                logger.info('[get-public-url-info resolved] Writing to db: %s [%s]' % (filename, filesize))
                myDB.upsert(
                    'ddl_info',
                    {'filename': str(filename), 'remote_filesize': str(filesize), 'size': helpers.human_size(str(filesize))},
                    {'id': self.id},
                )

            if filename is None:
                # so null filename now, and it'll be assigned in self.testing
                filename = m.download_url(link, self.dl_location, progress_hook=self.testing)
            else:
                filename = m.download_url(link, self.dl_location, filename, self.testing)
        except Exception as e:
            logger.warn('[MEGA][ERROR] %s' % e)
            if 'EBLOCKED' in str(e):
                logger.warn('Content has been removed - we should move on to the next one at this point.')
            elif 'ETOOMANY' in str(e):
                fallback = WUTPremiumizeFallback().ddl_download(
                    link, id, issueid
                )
                if fallback is not None:
                    return fallback
                # Mega uses ETOOMANY for temporary shared-IP contention.  It
                # says nothing about the file or key being invalid, so do not
                # exhaust this mirror and strand every issue in the pack.
                return {
                    'success': False,
                    'filename': filename,
                    'path': None,
                    'transient': True,
                    'retry_after': 300,
                    'shared_cooldown': False,
                }
            return {"success": False, "filename": filename, "path": None, "link_type_failure": site}
        else:
            og_filepath = os.path.join(self.dl_location, filename) # just default
            if filename is not None:
                og_filepath = filename
                #filepath = filename.parent.absolute()
                file, ext = os.path.splitext(os.path.basename( filename ) )
                filename = '%s[__%s__]%s' % (file, issueid, ext)
                filepath = og_filepath.with_name(filename)
                try:
                    filepath = og_filepath.replace(filepath)
                except Exception as e:
                    logger.warn('unable to rename/replace %s with %s' % (og_filepath, filepath))
                else:
                    logger.info('ddl_linked - filename: %s' % filename)
                if ext == '.zip':
                    ggc = mylar.getcomics.GC()
                    return ggc.zip_zip(id, str(filepath), filename)
                else:
                    return {"success": True, "filename": filename, "path": str(filepath)}
            else:
                logger.warn('filename returned from download has a None value')
                return {"success": False, "filename": filename, "path": None, "link_type_failure": site}

    def testing(self, data):
        mth = ( data['current'] / data['total'] ) * 100

        if data['tmp_filename'] is not None and self.wrote_tmp is False:
            myDB = db.DBConnection()
            # write the filename to the db for tracking purposes...
            logger.info('writing to db: %s [%s][%s]' % (data['name'], data['total'], data['tmp_filename']))
            myDB.upsert(
                'ddl_info',
                {'tmp_filename': str(data['tmp_filename'])},  # tmp_filename should be all that's needed to be updated at this point...
                #{'filename': str(data['name']), 'tmp_filename': str(data['tmp_filename']), 'remote_filesize': str(data['total'])},
                {'id': self.id},
            )
            self.wrote_tmp = True

        #logger.info('%s%s' % (mth, '%'))
        #logger.info('data: %s' % (data,))

        if mth >= 100.0:
            logger.info('status: %s' % (data['status']))
            logger.info('successfully downloaded %s [%s bytes]' % (data['name'], data['total']))

if __name__ == '__main__':
    test = MegaNZ(sys.argv[1])
    test.ddl_search()
