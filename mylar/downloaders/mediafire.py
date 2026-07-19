# -*- coding: utf-8 -*-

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

import os
import os.path as osp
import concurrent.futures
import urllib
import re
import shutil
import sys
import requests
import mylar
from mylar import db, helpers, logger, search, search_filer


def _range_segments(total, count):
    """Split a known file size into a bounded set of inclusive ranges."""
    if total <= 0:
        return []
    count = max(1, min(int(count), total))
    segment_size = (total + count - 1) // count
    return [
        (start, min(total - 1, start + segment_size - 1))
        for start in range(0, total, segment_size)
    ]


def _mediafire_segment_count():
    raw_count = os.environ.get('MYLAR_MEDIAFIRE_SEGMENTS', '4')
    try:
        return max(1, min(int(raw_count), 8))
    except (TypeError, ValueError):
        return 4


class MediaFire(object):

    def __init__(self):
        self.dl_location = os.path.join(mylar.CONFIG.DDL_LOCATION)
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.5481.178 Safari/537.36"
        }
        self.session = requests.Session()

    def extractDownloadLink(self, contents):
        for line in contents.splitlines():
            m = re.search(r'href="((http|https)://download[^"]+)', line)
            if m:
                return m.groups()[0]

    def ddl_download(self, url, id, issueid):
        url_origin = url

        while True:
            t = self.session.get(
                    url,
                    verify=True,
                    headers=self.headers,
                    stream=True,
                    timeout=(30,30)
                )

            if 'Content-Disposition' in t.headers:
                # This is the file
                break

            # Need to redirect with confiramtion
            url = self.extractDownloadLink(t.text)

            if url is None:
                #link no longer valid
                t.close()
                return {"success": False, "filename": None, "path": None, "link_type_failure": 'GC-Media'}

        m = re.search(
            'filename="(.*)"', t.headers['Content-Disposition']
        )
        filename = m.groups()[0]
        filename = filename.encode('iso8859').decode('utf-8')

        file, ext = os.path.splitext(filename)
        filename = '%s[__%s__]%s' % (file, issueid, ext)

        try:
            filesize = int(t.headers['Content-Length'])
        except Exception:
            filesize = 0

        fileinfo = {'filename': filename,
                    'filesize': filesize}
        supports_ranges = t.headers.get('Accept-Ranges', '').lower() == 'bytes'

        logger.fdebug('Downloading...')
        logger.fdebug('%s [%s bytes]' % (filename, filesize))
        logger.fdebug('From: %s' % url_origin)
        logger.fdebug('To: %s' % os.path.join(self.dl_location, filename))

        myDB = db.DBConnection()
        ## write the filename to the db for tracking purposes...
        logger.fdebug('[Writing to db: %s' % (filename))
        myDB.upsert(
            'ddl_info',
            {'filename': str(filename), 'remote_filesize': str(filesize), 'size': helpers.human_size(filesize)},
            {'id': id},
        )
        t.close()
        return self.mediafire_dl(
            url,
            id,
            fileinfo,
            issueid,
            supports_ranges=supports_ranges,
        )

    def _download_range(self, url, file_descriptor, start, end, total):
        headers = dict(self.headers)
        headers['Range'] = 'bytes=%s-%s' % (start, end)
        response = requests.get(
            url,
            verify=True,
            headers=headers,
            stream=True,
            timeout=(30, 30),
        )
        try:
            response.raise_for_status()
            content_range = response.headers.get('Content-Range', '')
            expected_range = 'bytes %s-%s/%s' % (start, end, total)
            if response.status_code != 206 or content_range != expected_range:
                raise IOError(
                    'MediaFire ignored bounded range %s-%s (HTTP %s, %s)'
                    % (start, end, response.status_code, content_range)
                )

            offset = start
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    os.pwrite(file_descriptor, chunk, offset)
                    offset += len(chunk)
            expected_size = end - start + 1
            if offset - start != expected_size:
                raise IOError(
                    'Incomplete MediaFire range %s-%s: received %s bytes'
                    % (start, end, offset - start)
                )
        finally:
            response.close()

    def _parallel_download(self, url, filepath, filesize):
        segment_count = _mediafire_segment_count()
        if segment_count <= 1 or not hasattr(os, 'pwrite'):
            return False

        segments = _range_segments(filesize, segment_count)
        file_descriptor = os.open(
            filepath,
            os.O_CREAT | os.O_TRUNC | os.O_WRONLY,
            0o666,
        )
        try:
            os.ftruncate(file_descriptor, filesize)
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=len(segments),
                thread_name_prefix='MEDIAFIRE-RANGE',
            ) as executor:
                futures = [
                    executor.submit(
                        self._download_range,
                        url,
                        file_descriptor,
                        start,
                        end,
                        filesize,
                    )
                    for start, end in segments
                ]
                for future in futures:
                    future.result()
        except Exception as error:
            logger.warn(
                '[MediaFire] Parallel ranged download failed; retrying with a '
                'single stream: %s',
                error,
            )
            try:
                os.remove(filepath)
            except OSError:
                pass
            return False
        finally:
            os.close(file_descriptor)

        return True

    def mediafire_dl(
        self,
        url,
        id,
        fileinfo,
        issueid,
        supports_ranges=False,
    ):
        filepath = os.path.join(self.dl_location, fileinfo['filename'])

        myDB = db.DBConnection()
        myDB.upsert(
            'ddl_info',
            {'tmp_filename': fileinfo['filename']},  # tmp_filename should be all that's needed to be updated at this point...
            {'id': id},
        )

        parallel_complete = False
        if supports_ranges and fileinfo['filesize']:
            logger.info(
                '[MediaFire] Downloading %s in %s verified ranges.',
                fileinfo['filename'],
                _mediafire_segment_count(),
            )
            parallel_complete = self._parallel_download(
                url,
                filepath,
                fileinfo['filesize'],
            )

        response = None
        try:
            if not parallel_complete:
                response = self.session.get(
                    url,
                    verify=True,
                    headers=self.headers,
                    stream=True,
                    timeout=(30,30)
                )
                response.raise_for_status()

                logger.fdebug('[MediaFire] now writing....')
                with open(filepath, 'wb') as f:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)

        except Exception as e:
            logger.fdebug('[MediaFire][ERROR] %s' % e)
            if 'EBLOCKED' in str(e):
                logger.fdebug('[MediaFire] Content has been removed - we should move on to the next one at this point.')
            return {"success": False, "filename": None, "path": None, "link_type_failure": 'GC-Media'}
        finally:
            if response is not None:
                response.close()

        try:
            filesize = os.stat(filepath).st_size
        except FileNotFoundError:
            return {"success": False, "filename": None, "path": None}
        else:
            logger.fdebug('[MediaFire] download completed - downloaded %s / %s' % (filesize, fileinfo['filesize']))

        if fileinfo['filesize'] and filesize != fileinfo['filesize']:
            logger.warn(
                '[MediaFire] Downloaded response size did not match the '
                'advertised comic size (%s / %s). Rejecting it.',
                filesize,
                fileinfo['filesize'],
            )
            try:
                os.remove(filepath)
            except OSError:
                pass
            return {
                "success": False,
                "filename": fileinfo['filename'],
                "path": None,
                "link_type_failure": 'GC-Media',
            }

        logger.fdebug('[MediaFire] ddl_linked - filename: %s' % fileinfo['filename'])

        file, ext = os.path.splitext(fileinfo['filename'])
        if ext == '.zip':
            ggc = mylar.getcomics.GC()
            return ggc.zip_zip(id, str(filepath), fileinfo['filename'])
        else:
            return {"success": True, "filename": fileinfo['filename'], "path": str(filepath)}
