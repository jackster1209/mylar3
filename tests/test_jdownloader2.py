import json
from types import SimpleNamespace
from unittest import mock

import pytest

import mylar
from mylar.downloaders.jdownloader2 import JDownloader2


class Response:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


@pytest.fixture
def jd2(monkeypatch):
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(JD2_URL=None, JD2_DEST_DIR=None),
    )
    return JDownloader2(base_url='http://jdownloader:3128')


@pytest.mark.unit
def test_submit_sends_mirrors_in_one_job(jd2):
    jd2.session.get = mock.Mock(return_value=Response({'data': {'id': 12345}}))

    result = jd2.submit(
        {
            'https://example.test/slow': 'LOWEST',
            'https://example.test/fast': 'HIGHEST',
        },
        'Example package',
    )

    assert result['status'] is True
    assert result['jobid'] == '12345'
    assert jd2.session.get.call_count == 1
    params = jd2.session.get.call_args.kwargs['params']
    query = json.loads(params['query'])
    assert query['assignJobID'] is True
    assert query['autostart'] is True
    assert query['deepDecrypt'] is True
    assert query['priority'] == 'HIGHEST'
    assert query['links'].splitlines() == [
        'https://example.test/fast',
        'https://example.test/slow',
    ]


@pytest.mark.unit
def test_query_links_uses_numeric_job_uuid_and_query_params(jd2):
    jd2.session.get = mock.Mock(
        return_value=Response({'data': [{'jobUUID': 12345, 'status': 'Online'}]})
    )

    result = jd2.query_links('12345')

    assert result == [{'jobUUID': 12345, 'status': 'Online'}]
    params = jd2.session.get.call_args.kwargs['params']
    query = json.loads(params['queryParams'])
    assert query['jobUUIDs'] == [12345]
    assert query['jobUUID'] is True


@pytest.mark.unit
def test_query_uses_numeric_job_uuids_and_reports_finished(jd2):
    jd2.session.get = mock.Mock(
        return_value=Response(
            {'data': [{'jobUUID': 12345, 'finished': True, 'status': None}]}
        )
    )

    result = jd2.status('12345')

    assert result['found'] is True
    assert result['status'] == 'FINISHED'
    params = jd2.session.get.call_args.kwargs['params']
    query = json.loads(params['queryParams'])
    assert query['jobUUIDs'] == [12345]
    assert query['finished'] is True


@pytest.mark.unit
@pytest.mark.parametrize(
    'payload',
    [
        {
            'jobUUID': 12345,
            'status': 'File not found',
            'advancedStatus': {
                'FinalLinkState': {'id': 'OFFLINE'},
            },
        },
        {
            'jobUUID': 12345,
            'status': 'Skipped - Account is missing',
            'advancedStatus': {
                'SkipReason': {'id': 'NO_ACCOUNT'},
            },
        },
    ],
)
def test_status_normalizes_terminal_jdownloader_failures(jd2, payload):
    jd2.session.get = mock.Mock(return_value=Response({'data': [payload]}))

    result = jd2.status('12345')

    assert result['found'] is True
    assert result['status'] == 'FAILED'


@pytest.mark.unit
def test_invalid_job_ids_do_not_call_jdownloader(jd2):
    jd2.session.get = mock.Mock()

    assert jd2.query_links('not-a-job') == []
    assert jd2.query(['not-a-job']) == []
    jd2.session.get.assert_not_called()
