#  This file is part of Mylar.
#
#  Provides a lightweight wrapper around the JDownloader2 remote API so
#  GetComics links can be handed off for downloading.

import json
import os
import datetime
from typing import Any, Dict, List, Optional

import requests

import mylar
from mylar import db, logger


class JDownloader2(object):
    """Simple helper for submitting links to JDownloader2 and polling status."""

    LINKGRABBER_ENDPOINT = 'linkgrabberv2/addLinks'
    LINKGRABBER_QUERY_ENDPOINT = 'linkgrabberv2/queryLinks'
    DOWNLOADS_ENDPOINT = 'downloadsV2/queryLinks'

    def __init__(self, base_url: Optional[str] = None, timeout: int = 30, session: Optional[requests.Session] = None):
        self.base_url = (base_url or mylar.CONFIG.JD2_URL or '').rstrip('/')
        if not self.base_url:
            raise ValueError('JD2 URL is not configured')
        self.timeout = timeout
        self.session = session or requests.Session()

        self.destination_root = mylar.CONFIG.JD2_DEST_DIR
        self.destination_folder = None
        if self.destination_root:
            self.destination_folder = self.destination_root
            try:
                os.makedirs(self.destination_folder, exist_ok=True)
            except Exception as err:
                logger.warn('[JD2] Unable to ensure destination folder exists: %s', err)
                self.destination_folder = None

    def _url(self, endpoint: str) -> str:
        return f"{self.base_url}/{endpoint.lstrip('/')}"

    def submit(self, links: dict, package_name: str, record_id: Optional[str] = None) -> Dict[str, Any]:
        """Submit a link to JD2 and return the assigned job id (if any)."""
        if not links:
            return {'status': False, 'jobid': None, 'error': 'No links supplied'}

        priority_rank = {
            'HIGHEST': 0,
            'HIGH': 1,
            'DEFAULT': 2,
            'LOW': 3,
            'LOWEST': 4,
        }
        ordered_links = sorted(
            links.items(),
            key=lambda item: priority_rank.get(str(item[1]).upper(), 2),
        )
        query = {
            'assignJobID': True,
            'autostart': True,
            'deepDecrypt': True,
            'packageName': package_name,
            # One addLinks call gives all mirrors the same job UUID.  The
            # queue can then monitor the release as a unit while JD2 handles
            # mirror selection internally.
            'links': '\n'.join(url for url, _priority in ordered_links),
            'priority': str(ordered_links[0][1]).upper(),
        }
        if self.destination_folder:
            query['destinationFolder'] = self.destination_folder
        endpoint = self._url(self.LINKGRABBER_ENDPOINT)
        params = {'query': json.dumps(query)}
        try:
            resp = self.session.get(
                endpoint,
                params=params,
                timeout=self.timeout,
            )
            resp.raise_for_status()
        except Exception as err:
            logger.error('[JD2] Failed to submit %s (url=%s): %s', package_name, endpoint, err)
            return {'status': False, 'jobid': None, 'error': str(err)}

        try:
            payload = resp.json() or None
        except Exception as json_err:
            logger.warn('[JD2] Unable to decode submit response JSON: %s', json_err)
            return {'status': False, 'jobid': None, 'error': str(json_err)}

        job_id = None
        if isinstance(payload, dict):
            data = payload.get('data', payload)
            if isinstance(data, dict):
                job_id = data.get('id') or data.get('jobID')

        if job_id is None:
            logger.error('[JD2] No job id returned for %s', package_name)
            return {
                'status': False,
                'jobid': None,
                'error': 'JD2 response did not include a job id',
            }

        if record_id:
            try:
                myDB = db.DBConnection()
                myDB.upsert(
                    'ddl_info',
                    {
                        'jd2_job_id': str(job_id),
                        'status': 'Queued',
                        'updated_date': datetime.datetime.now().strftime('%Y-%m-%d %H:%M'),
                    },
                    {'id': record_id},
                )
            except Exception as err:
                logger.error('[JD2] Unable to update database for job id %s for record %s: %s', job_id, record_id, err)
                return {'status': False, 'jobid': None, 'error': err}
    
        return {'status': True, 'jobid': str(job_id), 'payload': payload}

    def query_links(self, id: str) -> List[Dict[str, Any]]:
        try:
            job_id = int(id)
        except (TypeError, ValueError):
            logger.warn('[JD2] Refusing to query invalid job id: %s', id)
            return []
        query = {
            'availability': True,
            'bytesTotal': True,
            'host': True,
            'jobUUID': True,
            'jobUUIDs': [job_id],
            'maxResults': 1000,
            'startAt': 0,
            'status': True,
            'url': True,
        }
        endpoint = self._url(self.LINKGRABBER_QUERY_ENDPOINT)
        params = {'queryParams': json.dumps(query)}
        try:
            response = self.session.get(
                endpoint,
                params=params,
                timeout=self.timeout,
            )
            response.raise_for_status()
        except Exception as err:
            logger.error(
                '[JD2] Failed to query links (url=%s id=%s): %s',
                endpoint,
                id,
                err,
            )
            return []

        try:
            payload = response.json() or {}
        except Exception as json_err:
            logger.warn('[JD2] Unable to decode links JSON: %s', json_err)
            return []

        data = payload.get('data', payload if isinstance(payload, list) else [])
        return data if isinstance(data, list) else []

    def query(self, job_ids: List[str]) -> List[Dict[str, Any]]:
        if not job_ids:
            return []
        normalized_job_ids = []
        for job_id in job_ids:
            try:
                normalized_job_ids.append(int(job_id))
            except (TypeError, ValueError):
                logger.warn('[JD2] Ignoring invalid job id: %s', job_id)
        if not normalized_job_ids:
            return []

        query = {
            'advancedStatus': True,
            'bytesLoaded': True,
            'bytesTotal': True,
            'finished': True,
            'host': True,
            'jobUUID': True,
            'jobUUIDs': normalized_job_ids,
            'running': True,
            'status': True,
            'maxResults': 1000,
            'startAt': 0,
        }
        endpoint = self._url(self.DOWNLOADS_ENDPOINT)
        params = {'queryParams': json.dumps(query)}
        try:
            resp = self.session.get(
                endpoint,
                params=params,
                timeout=self.timeout,
            )
            resp.raise_for_status()
        except Exception as err:
            logger.error('[JD2] Failed to query job ids %s (url=%s params=%s): %s', job_ids, endpoint, params, err)
            return []

        try:
            payload = resp.json() or {}
        except Exception as json_err:
            logger.warn('[JD2] Unable to decode query response JSON: %s', json_err)
            payload = {}


        data = payload.get('data', payload if isinstance(payload, list) else [])
        return data if isinstance(data, list) else []

    def status(self, job_id: str) -> Dict[str, Any]:
        """Return the JD2 status for the given job id."""
        if job_id is None:
            return {'found': False, 'status': None, 'data': None}
        packages = self.query([job_id])
        if not packages:
            return {'found': False, 'status': None, 'data': None}
        package = packages[0]
        status = package.get('status') if isinstance(package, dict) else None
        if isinstance(package, dict):
            advanced = package.get('advancedStatus') or {}
            final_state = advanced.get('FinalLinkState') or {}
            skip_reason = advanced.get('SkipReason') or {}
            final_id = str(final_state.get('id') or '').upper()
            if package.get('finished') is True and not status:
                status = 'FINISHED'
            elif final_id and not final_id.startswith('FINISHED'):
                status = 'FAILED'
            elif skip_reason.get('id'):
                status = 'FAILED'
            elif str(status or '').strip().casefold() in {
                'file not found',
                'offline',
                'skipped - account is missing',
            }:
                status = 'FAILED'
        return {'found': True, 'status': status, 'data': package}
