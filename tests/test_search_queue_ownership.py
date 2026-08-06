import queue

from mylar.queues import search as search_queue


def test_enqueue_search_attaches_lease_and_rejects_duplicate(monkeypatch):
    work = queue.Queue()
    reservations = [
        {'job_key': 'acquire:1', 'owner': 'worker'},
        None,
    ]
    monkeypatch.setattr(
        search_queue.job_manager,
        'reserve',
        lambda *args, **kwargs: reservations.pop(0),
    )
    monkeypatch.setattr(search_queue.mylar, 'LOG_LEVEL', 0, raising=False)
    item = {'issueid': '1', 'comicid': '2', 'comicname': 'Example', 'issuenumber': '3'}
    assert search_queue.enqueue_search(item, work)
    queued = work.get_nowait()
    assert queued['_job_key'] == 'acquire:1'
    assert queued['_job_owner'] == 'worker'
    assert not search_queue.enqueue_search(item, work)
    assert work.empty()
