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
import concurrent.futures
import sys
import os
import time
from operator import itemgetter
from pathlib import Path
import urllib

import mylar
from mylar import db, helpers, logger, search, search_filer


def _range_segments(start, total, count):
    """Split the remaining bytes into a bounded set of inclusive ranges."""
    remaining = max(0, int(total) - int(start))
    if not remaining:
        return []
    count = max(1, min(int(count), remaining))
    segment_size = (remaining + count - 1) // count
    return [
        (offset, min(int(total) - 1, offset + segment_size - 1))
        for offset in range(int(start), int(total), segment_size)
    ]


def _pixeldrain_segment_count():
    raw_count = os.environ.get('MYLAR_PIXELDRAIN_SEGMENTS', '4')
    try:
        return max(1, min(int(raw_count), 8))
    except (TypeError, ValueError):
        return 4

class PixelDrain(object):

    def __init__(self):
        self.dl_location = mylar.CONFIG.DDL_LOCATION
        self.headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 6.1; WOW64; rv:40.0) Gecko/20100101 Firefox/40.1',
            'Referer': 'https://pixeldrain.com',
        }
        self.session = requests.Session()

        if mylar.CONFIG.ENABLE_PROXY:
            self.session.proxies.update({
                'http':  mylar.CONFIG.HTTP_PROXY,
                'https': mylar.CONFIG.HTTPS_PROXY
            })

    def ddl_download(self, link, id, issueid):
        self.id = id
        self.url = link
        if self.dl_location is not None and not os.path.isdir(
            self.dl_location
        ):
            checkdirectory = mylar.filechecker.validateAndCreateDirectory(
                self.dl_location, True
            )
            if not checkdirectory:
                logger.warn(
                    '[PixelDrain][ABORTING] Error trying to validate/create DDL download'
                    ' directory: %s.' % self.dl_location
                )
                return {"success": False, "filename": None, "path": None, "link_type_failure": 'GC-Pixel'}


        t = self.session.get(
                self.url,
                verify=True,
                headers=self.headers,
                stream=True,
                timeout=(30,30)
            )
        try:
            t.raise_for_status()
            resolved_url = t.url
            file_id = os.path.basename(
                urllib.parse.unquote(resolved_url)
            )  # .decode('utf-8'))
        except requests.RequestException as e:
            logger.warn('[PIXELDRAIN] Unable to resolve remote link: %s' % e)
            return {"success": False, "filename": None, "path": None, "link_type_failure": 'GC-Pixel'}
        finally:
            t.close()
        logger.fdebug(resolved_url)
        logger.fdebug('[PixelDrain] file_id: %s' % file_id)

        logger.fdebug('[PixelDrain] retrieving info for file_id: %s' % file_id)
        f_info = self.session.get(f"https://pixeldrain.com/api/file/{file_id}/info", verify=True, headers=self.headers,stream=True)
        if f_info.status_code == 200:
            info = f_info.json()
            logger.fdebug('[PixelDrain] pixeldrain_info_response: %s' % info)
            if any(
                    [
                        info.get('availability') == 'file_rate_limited_captcha_required',
                        info.get('availability') == 'virus_detected_captcha_required',
                        info.get('can_download') is False,
                    ]
            ):
                file_info = None
                file_error = info.get('availability', 'download unavailable')
            else:
                file_info = {'filename': info['name'],
                             'filesize': info['size'],
                             'avail': info['availability'],
                             'can_dl': info['can_download']}
        else:
            # should return null here - unobtainable link.
            file_info = None
            file_error = 'not found'
        f_info.close()

        if not file_info:
            logger.warn('[PIXELDRAIN] Unable to retrieve remote link - %s' % file_error)
            return {"success": False, "filename": None, "path": None, "link_type_failure": 'GC-Pixel'}

        myDB = db.DBConnection()
        # write the filename to the db for tracking purposes...
        logger.info('[PixelDrain] Writing to db: %s [%s]' % (file_info['filename'], file_info['filesize']))
        myDB.upsert(
            'ddl_info',
            {'filename': str(file_info['filename']), 'remote_filesize': str(file_info['filesize']), 'size': helpers.human_size(file_info['filesize'])},
            {'id': self.id},
        )
        logger.fdebug(file_info)

        logger.fdebug('[PixelDrain] now threading the send')
        return self.pixel_ddl(file_id, file_info, issueid)

    def pixel_ddl(self, file_id, fileinfo, issueid):
        filename = fileinfo['filename']
        file, ext = os.path.splitext(os.path.basename( filename ) )
        filename = '%s[__%s__]%s' % (file, issueid, ext)

        filesize = fileinfo['filesize']
        filepath = os.path.join(self.dl_location, filename)

        myDB = db.DBConnection()
        myDB.upsert(
            'ddl_info',
            {'tmp_filename': filename},  # tmp_filename should be all that's needed to be updated at this point...
            {'id': self.id},
        )

        if os.path.isfile(filepath) and os.path.getsize(filepath) == int(
            filesize
        ):
            condition = helpers.check_file_condition(filepath)
            if condition['status']:
                logger.info(
                    '[PixelDrain] Reusing an already complete validated file: %s',
                    filename,
                )
                return {
                    'success': True,
                    'filename': filename,
                    'path': str(filepath),
                }

        current_size = os.path.getsize(filepath) if os.path.isfile(filepath) else 0
        if current_size > int(filesize):
            os.remove(filepath)
            current_size = 0

        direct_url = 'https://pixeldrain.com/api/file/' + file_id
        parallel_complete = False
        if filesize and current_size < int(filesize):
            logger.info(
                '[PixelDrain] Downloading %s remaining bytes in %s verified '
                'ranges.',
                int(filesize) - current_size,
                _pixeldrain_segment_count(),
            )
            stable_id = ''.join(
                character if character.isalnum() or character in '.-_' else '_'
                for character in str(self.id)
            )[:120]
            part_prefix = os.path.join(
                self.dl_location,
                '.pixeldrain-%s-%s' % (stable_id, int(filesize)),
            )
            parallel_complete = self._parallel_download(
                direct_url,
                filepath,
                int(filesize),
                current_size,
                part_prefix=part_prefix,
            )

        response = None
        try:
            if not parallel_complete:
                request_headers = dict(self.headers)
                mode = 'wb'
                if current_size:
                    request_headers['Range'] = 'bytes=%s-' % current_size
                response = self.session.get(
                        direct_url,
                        verify=True,
                        headers=request_headers,
                        stream=True,
                        timeout=(30,30)
                    )
                response.raise_for_status()
                if current_size and response.status_code == 206:
                    content_range = response.headers.get('Content-Range', '')
                    if not content_range.startswith('bytes %s-' % current_size):
                        raise IOError(
                            'PixelDrain returned unexpected resume range %s'
                            % content_range
                        )
                    mode = 'ab'

                logger.fdebug('[PixelDrain] now writing....')
                with open(filepath, mode) as f:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)

        except Exception as e:
            logger.warn('[PixelDrain][ERROR] %s' % e)
            if 'EBLOCKED' in str(e):
                logger.warn('[PixelDrain] Content has been removed - we should move on to the next one at this point.')
            return {"success": False, "filename": filename, "path": None, "link_type_failure": 'GC-Pixel'}
        finally:
            if response is not None:
                response.close()

        logger.fdebug('[PixelDrain] download completed - donwloaded %s / %s' % (os.stat(filepath).st_size, filesize))

        actual_size = os.stat(filepath).st_size
        if filesize and actual_size != int(filesize):
            logger.warn(
                '[PixelDrain] Downloaded response size did not match the '
                'advertised comic size (%s / %s). Rejecting it.',
                actual_size,
                filesize,
            )
            try:
                os.remove(filepath)
            except OSError as e:
                logger.warn(
                    '[PixelDrain] Unable to remove rejected response %s: %s',
                    filepath,
                    e,
                )
            return {
                "success": False,
                "filename": filename,
                "path": filepath,
                "link_type_failure": 'GC-Pixel',
            }

        logger.info('[PixelDrain] ddl_linked - filename: %s' % filename)

        if ext == '.zip':
            ggc = mylar.getcomics.GC()
            return ggc.zip_zip(self.id, str(filepath), filename)
        else:
            return {"success": True, "filename": filename, "path": str(filepath)}

    def _download_range(self, url, destination, start, end, total):
        expected_size = end - start + 1
        existing_size = (
            os.path.getsize(destination)
            if os.path.isfile(destination)
            else 0
        )
        if existing_size > expected_size:
            os.remove(destination)
            existing_size = 0
        if existing_size == expected_size:
            return

        request_start = start + existing_size
        headers = dict(self.headers)
        headers['Range'] = 'bytes=%s-%s' % (request_start, end)
        response = self.session.get(
            url,
            verify=True,
            headers=headers,
            stream=True,
            timeout=(30, 30),
        )
        try:
            response.raise_for_status()
            expected_range = 'bytes %s-%s/%s' % (
                request_start, end, total
            )
            content_range = response.headers.get('Content-Range', '')
            if response.status_code != 206 or content_range != expected_range:
                raise IOError(
                    'PixelDrain ignored bounded range %s-%s (HTTP %s, %s)'
                    % (start, end, response.status_code, content_range)
                )
            written = existing_size
            with open(destination, 'ab') as target:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        target.write(chunk)
                        written += len(chunk)
            if written != expected_size:
                raise IOError(
                    'Incomplete PixelDrain range %s-%s: received %s bytes'
                    % (start, end, written)
                )
        finally:
            response.close()

    def _parallel_download(
        self, url, filepath, filesize, resume=0, part_prefix=None
    ):
        segment_count = _pixeldrain_segment_count()
        segments = _range_segments(resume, filesize, segment_count)
        if segment_count <= 1 or len(segments) <= 1:
            return False

        parts = [
            '%s.range.%s' % (part_prefix or filepath, index)
            for index in range(len(segments))
        ]
        complete = False
        try:
            for attempt in range(2):
                try:
                    with concurrent.futures.ThreadPoolExecutor(
                        max_workers=len(segments),
                        thread_name_prefix='PIXELDRAIN-RANGE',
                    ) as executor:
                        futures = [
                            executor.submit(
                                self._download_range,
                                url,
                                part,
                                start,
                                end,
                                filesize,
                            )
                            for part, (start, end) in zip(parts, segments)
                        ]
                        for future in futures:
                            future.result()
                    break
                except Exception:
                    if attempt:
                        raise
                    logger.warn(
                        '[PixelDrain] Retrying incomplete verified ranges.'
                    )

            mode = 'ab' if resume else 'wb'
            with open(filepath, mode) as destination:
                for part in parts:
                    with open(part, 'rb') as source:
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            destination.write(chunk)
            complete = os.path.getsize(filepath) == int(filesize)
        except Exception as error:
            logger.warn(
                '[PixelDrain] Parallel ranged download failed; resuming with '
                'a single stream: %s',
                error,
            )
        finally:
            for part in parts:
                try:
                    os.remove(part)
                except OSError:
                    pass
            if not complete:
                try:
                    if resume:
                        with open(filepath, 'r+b') as destination:
                            destination.truncate(resume)
                    else:
                        os.remove(filepath)
                except OSError:
                    pass

        return complete

if __name__ == '__main__':
    test = PixelDrain()
    test.ddl_down()
