import queue

import pytest

import mylar
from mylar import importer


@pytest.mark.unit
def test_mass_add_skips_stale_exit_before_new_work(monkeypatch):
    series_queue = queue.Queue()
    issue_queue = queue.Queue()
    added = []
    series_queue.put('exit')
    series_queue.put({
        'comicid': '82099',
        'comicname': 'A-Force',
        'seriesyear': '2015',
        'suppress_addall': True,
    })

    monkeypatch.setattr(mylar, 'ADD_LIST', series_queue)
    monkeypatch.setattr(mylar, 'ISSUE_WATCH_LIST', issue_queue)
    monkeypatch.setattr(importer.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(
        importer,
        'addComictoDB',
        lambda comicid, **kwargs: added.append((comicid, kwargs)),
    )

    importer.addvialist(series_queue, issue_queue)

    assert added == [('82099', {'suppress_addall': True})]
    assert series_queue.empty()


@pytest.mark.unit
def test_empty_mass_add_nudge_does_not_start_worker(monkeypatch):
    monkeypatch.setattr(mylar, 'ADD_LIST', queue.Queue())
    monkeypatch.setattr(mylar, 'ISSUE_WATCH_LIST', queue.Queue())

    def unexpected_thread(*_args, **_kwargs):
        pytest.fail('an empty CBL nudge must not start a MASS-ADD worker')

    monkeypatch.setattr(importer.threading, 'Thread', unexpected_thread)

    assert importer.importer_thread([]) is None
