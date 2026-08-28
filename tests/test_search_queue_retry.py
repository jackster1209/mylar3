import queue
from types import SimpleNamespace
from unittest import mock

import pytest

import mylar
from mylar import quality, search
from mylar.queues import search as search_queue_module


class ImmediateTimer:
    def __init__(self, delay, callback):
        self.delay = delay
        self.callback = callback
        self.daemon = False

    def start(self):
        self.callback()


def test_transient_search_retry_is_deferred_without_blocking(monkeypatch):
    work_queue = queue.Queue()
    item = {'comicid': 'comic', 'issueid': 'issue'}
    timers = []

    def timer(delay, callback):
        instance = ImmediateTimer(delay, callback)
        timers.append(instance)
        return instance

    monkeypatch.setattr(search_queue_module.threading, 'Timer', timer)
    search_queue_module._DEFERRED_RETRIES.clear()

    assert search_queue_module._defer_transient_retry(work_queue, item, 45)
    assert timers[0].delay == 45
    assert timers[0].daemon is True
    assert work_queue.get_nowait() == item


def test_transient_search_error_sanitizes_retry_delay():
    assert search.TransientSearchError('invalid').retry_after == 120
    assert search.TransientSearchError(0).retry_after == 1


def test_search_worker_prefers_exact_cached_pack_member(monkeypatch):
    work_queue = queue.Queue()
    work_queue.put({'comicid': 'comic', 'issueid': 'issue'})
    work_queue.put('exit')
    finished = []
    monkeypatch.setattr(mylar, 'SEARCHLOCK', False)
    monkeypatch.setattr(mylar, 'PACK_ISSUEIDS_DONT_QUEUE', {})
    monkeypatch.setattr(
        mylar, 'filers',
        SimpleNamespace(FileHandlers=lambda **kwargs: SimpleNamespace(
            walk_the_walk=lambda: {'status': False}
        )),
    )
    monkeypatch.setattr(
        quality, 'queue_cached_wanted_member',
        lambda *args, **kwargs: {
            'download_id': 'pack-cache-issue',
            'path': '/cache/Example 001.cbz',
        },
    )
    monkeypatch.setattr(
        mylar.search, 'searchforissue',
        lambda *args, **kwargs: pytest.fail('provider search was unnecessary'),
    )
    monkeypatch.setattr(search_queue_module.time, 'sleep', lambda *_: None)
    monkeypatch.setattr(
        search_queue_module, '_finish_search_job',
        lambda item, result=None, error=None: finished.append(result),
    )

    search_queue_module.search_queue(work_queue)

    assert finished == [{
        'status': 'cached-pack-member-queued',
        'download_id': 'pack-cache-issue',
    }]


def test_getcomics_release_throttle_propagates_to_search_worker(monkeypatch):
    parser = SimpleNamespace(
        parse_downloadresults=lambda *args, **kwargs: {
            'success': False,
            'transient': True,
            'retry_after': 75,
        }
    )
    monkeypatch.setattr(search.getcomics, 'GC', lambda **kwargs: parser)
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(
            SAB_PRIORITY=None,
            FAILED_DOWNLOAD_HANDLING=False,
            ENABLE_DDL=True,
        ),
    )
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 0, raising=False)

    comicinfo = [{
        'ComicName': 'Example',
        'IssueNumber': '1',
        'IssueDate': '2024-01-01',
        'comyear': '2024',
        'oneoff': False,
        'nzbid': 'release',
        'pack': False,
        'pack_numbers': None,
        'pack_issuelist': None,
    }]

    with pytest.raises(search.TransientSearchError) as exc:
        search.searcher(
            'DDL(GetComics)',
            'Example.1',
            comicinfo,
            'https://getcomics.example/release',
            'issue',
            'comic',
            'DDL(GetComics)',
            provider_stat={'type': 'DDL'},
        )

    assert exc.value.retry_after == 75


def test_exact_remote_member_never_marks_pack_siblings_snatched(monkeypatch):
    found = []
    monkeypatch.setattr(search, 'nzbname_create', lambda *args, **kwargs: 'Pack')
    monkeypatch.setattr(
        search,
        'searcher',
        mock.Mock(
            side_effect=[
                'ddl-fail',
                {
                    'nzbid': 'pack-release',
                    'nzbname': 'Pack',
                    'sent_to': 'DDL(GetComics)',
                    'SARC': None,
                    'alt_nzbname': None,
                    't_hash': None,
                    'exact_member': False,
                },
            ]
        ),
    )
    monkeypatch.setattr(search.updater, 'nzblog', lambda *args, **kwargs: None)
    monkeypatch.setattr(
        search.updater,
        'foundsearch',
        lambda comicid, issueid, **kwargs: found.append(issueid),
    )
    monkeypatch.setattr(search, 'notify_snatch', lambda *args, **kwargs: None)
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 0, raising=False)

    def match(release_id):
        return {
            'downloadit': True,
            'chkit': None,
            'ComicTitle': 'Example #2',
            'entry': {
                'id': release_id,
                'link': 'https://getcomics.example/%s' % release_id,
            },
            'nzbprov': 'DDL(GetComics)',
            'IssueID': 'requested',
            'ComicID': 'comic',
            'tmpprov': 'DDL(GetComics)',
            'newznab': None,
            'torznab': None,
            'provider_stat': {'type': 'DDL'},
            'pack': True,
            'pack_numbers': '#1 - 5',
            'pack_issuelist': {
                'exact_member_required': True,
                'issues': [
                    {'issueid': 'requested'},
                    {'issueid': 'sibling'},
                ],
            },
            'nzbid': release_id,
            'comyear': '2024',
        }

    is_info = {
        'nzbprov': 'DDL(GetComics)',
        'RSS': False,
        'foundc': {'status': False, 'info': None},
        'SARC': None,
        'IssueArcID': None,
        'ComicName': 'Example',
        'ComicYear': '2024',
        'ComicID': 'comic',
        'IssueID': 'requested',
        'IssueNumber': '2',
        'oneoff': False,
        'smode': 'series',
    }

    search.verification([match('failed'), match('exact')], is_info)

    assert found == ['requested']


def test_queue_next_wanted_advances_oldest_viable_issue(monkeypatch):
    database = mock.Mock()
    comic = {
        'ComicName': 'Example',
        'ComicYear': '2020',
        'Type': 'Comic',
        'Corrected_Type': None,
        'AllowPacks': 1,
    }
    database.selectone.side_effect = [
        mock.Mock(fetchone=mock.Mock(return_value=comic)),
        mock.Mock(fetchone=mock.Mock(return_value=None)),
    ]
    database.select.return_value = [
        {
            'IssueID': 'newer',
            'Issue_Number': '2',
            'AltIssueNumber': None,
            'Int_IssueNumber': 2000,
            'ReleaseDate': '2020-02-01',
            'IssueDate': '2020-02-01',
            'DigitalDate': '0000-00-00',
        },
        {
            'IssueID': 'older',
            'Issue_Number': '1',
            'AltIssueNumber': None,
            'Int_IssueNumber': 1000,
            'ReleaseDate': '2020-01-01',
            'IssueDate': '2020-01-01',
            'DigitalDate': '0000-00-00',
        },
    ]
    search_work = queue.Queue()
    postprocess_work = queue.Queue()
    monkeypatch.setattr(search_queue_module.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(ALLOW_PACKS=False))
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 0, raising=False)
    monkeypatch.setattr(mylar, 'SEARCH_QUEUE', search_work)
    monkeypatch.setattr(mylar, 'PP_QUEUE', postprocess_work)
    monkeypatch.setattr(
        mylar.search,
        '_issue_search_number',
        lambda issue: issue['Issue_Number'],
    )
    search_queue_module._BACKFILL_FAILURES.clear()
    search_queue_module._ACTIVE_SERIES.clear()

    assert search_queue_module.queue_next_wanted('comic') == 'older'
    queued = search_work.get_nowait()
    assert queued['issueid'] == 'older'
    assert queued['auto_backfill'] is True
    assert queued['allow_packs'] is True


def test_queue_next_wanted_skips_failed_issue_in_same_pass(monkeypatch):
    database = mock.Mock()
    comic = {
        'ComicName': 'Example',
        'ComicYear': '2020',
        'Type': 'Comic',
        'Corrected_Type': None,
        'AllowPacks': 1,
    }
    database.selectone.side_effect = [
        mock.Mock(fetchone=mock.Mock(return_value=comic)),
        mock.Mock(fetchone=mock.Mock(return_value=None)),
    ]
    database.select.return_value = [
        {
            'IssueID': 'failed',
            'Issue_Number': '1',
            'Int_IssueNumber': 1000,
            'ReleaseDate': '2020-01-01',
            'IssueDate': '2020-01-01',
            'DigitalDate': '0000-00-00',
        },
        {
            'IssueID': 'next',
            'Issue_Number': '2',
            'Int_IssueNumber': 2000,
            'ReleaseDate': '2020-02-01',
            'IssueDate': '2020-02-01',
            'DigitalDate': '0000-00-00',
        },
    ]
    search_work = queue.Queue()
    monkeypatch.setattr(search_queue_module.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(ALLOW_PACKS=False))
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 0, raising=False)
    monkeypatch.setattr(mylar, 'SEARCH_QUEUE', search_work)
    monkeypatch.setattr(mylar, 'PP_QUEUE', queue.Queue())
    monkeypatch.setattr(
        mylar.search,
        '_issue_search_number',
        lambda issue: issue['Issue_Number'],
    )
    search_queue_module._BACKFILL_FAILURES.clear()
    search_queue_module._ACTIVE_SERIES.clear()

    assert search_queue_module.queue_next_wanted(
        'comic', exclude_issueids=['failed'], reason='provider miss'
    ) == 'next'
    assert search_work.get_nowait()['issueid'] == 'next'


def test_queue_next_wanted_prefers_trigger_after_release_exhaustion(
    monkeypatch,
):
    database = mock.Mock()
    comic = {
        'ComicName': 'Example',
        'ComicYear': '2020',
        'Type': 'Comic',
        'Corrected_Type': None,
        'AllowPacks': 1,
    }
    database.selectone.side_effect = [
        mock.Mock(fetchone=mock.Mock(return_value=comic)),
        mock.Mock(fetchone=mock.Mock(return_value=None)),
    ]
    database.select.return_value = [
        {
            'IssueID': 'older',
            'Issue_Number': '1',
            'Int_IssueNumber': 1000,
            'ReleaseDate': '2020-01-01',
            'IssueDate': '2020-01-01',
            'DigitalDate': '0000-00-00',
        },
        {
            'IssueID': 'trigger',
            'Issue_Number': '4',
            'Int_IssueNumber': 4000,
            'ReleaseDate': '2020-04-01',
            'IssueDate': '2020-04-01',
            'DigitalDate': '0000-00-00',
        },
    ]
    search_work = queue.Queue()
    monkeypatch.setattr(search_queue_module.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(ALLOW_PACKS=False))
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 0, raising=False)
    monkeypatch.setattr(mylar, 'SEARCH_QUEUE', search_work)
    monkeypatch.setattr(mylar, 'PP_QUEUE', queue.Queue())
    monkeypatch.setattr(
        mylar.search,
        '_issue_search_number',
        lambda issue: issue['Issue_Number'],
    )
    search_queue_module._BACKFILL_FAILURES.clear()
    search_queue_module._ACTIVE_SERIES.clear()

    assert search_queue_module.queue_next_wanted(
        'comic',
        preferred_issueid='trigger',
        reason='exhausted download mirrors',
    ) == 'trigger'
    assert search_work.get_nowait()['issueid'] == 'trigger'


def test_exact_member_result_is_detected_only_for_successful_search():
    assert search_queue_module._result_exact_member({
        'status': True,
        'info': {'exact_member': True},
    })
    assert not search_queue_module._result_exact_member({
        'status': False,
        'info': {'exact_member': True},
    })
    assert not search_queue_module._result_exact_member({
        'status': True,
        'info': {'exact_member': False},
    })


def test_queue_next_wanted_can_pipeline_behind_exact_members(monkeypatch):
    database = mock.Mock()
    comic = {
        'ComicName': 'Example',
        'ComicYear': '2020',
        'Type': 'Comic',
        'Corrected_Type': None,
        'AllowPacks': 1,
    }
    database.selectone.side_effect = [
        mock.Mock(fetchone=mock.Mock(return_value=comic)),
        mock.Mock(fetchone=mock.Mock(return_value=None)),
    ]
    database.select.return_value = [{
        'IssueID': 'next',
        'Issue_Number': '2',
        'AltIssueNumber': None,
        'Int_IssueNumber': 2000,
        'ReleaseDate': '2020-02-01',
        'IssueDate': '2020-02-01',
        'DigitalDate': '0000-00-00',
    }]
    search_work = queue.Queue()
    monkeypatch.setattr(search_queue_module.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(ALLOW_PACKS=False))
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 0, raising=False)
    monkeypatch.setattr(mylar, 'SEARCH_QUEUE', search_work)
    monkeypatch.setattr(mylar, 'PP_QUEUE', queue.Queue())
    monkeypatch.setattr(
        mylar.search,
        '_issue_search_number',
        lambda issue: issue['Issue_Number'],
    )
    search_queue_module._BACKFILL_FAILURES.clear()
    search_queue_module._ACTIVE_SERIES.clear()

    assert search_queue_module.queue_next_wanted(
        'comic', allow_active_exact_members=True
    ) == 'next'
    active_query = database.selectone.call_args_list[1].args[0]
    assert "COALESCE(link_type, '') != 'GC-RemoteZip'" in active_query
    assert search_work.get_nowait()['issueid'] == 'next'


def test_resume_exact_member_backfills_seeds_each_active_series(monkeypatch):
    database = mock.Mock()
    database.select.return_value = [
        {'comicid': 'preacher'},
        {'comicid': 'bullets'},
    ]
    advance = mock.Mock(side_effect=['next-preacher', None])
    monkeypatch.setattr(search_queue_module, 'queue_next_wanted', advance)

    assert search_queue_module.resume_exact_member_backfills(database) == 1
    assert advance.call_args_list == [
        mock.call(
            'preacher',
            reason='startup exact-member pipeline',
            allow_active_exact_members=True,
        ),
        mock.call(
            'bullets',
            reason='startup exact-member pipeline',
            allow_active_exact_members=True,
        ),
    ]
