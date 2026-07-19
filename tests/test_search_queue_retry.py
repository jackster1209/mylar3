import queue
from types import SimpleNamespace

import pytest

import mylar
from mylar import search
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
