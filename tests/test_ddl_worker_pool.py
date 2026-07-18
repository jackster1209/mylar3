import queue
from unittest import mock

from mylar.queues import ddl


def test_ddl_worker_count_defaults_to_one(monkeypatch):
    monkeypatch.delenv('MYLAR_DDL_WORKERS', raising=False)
    assert ddl.ddl_worker_count() == 1


def test_ddl_worker_count_is_bounded(monkeypatch):
    monkeypatch.setenv('MYLAR_DDL_WORKERS', '0')
    assert ddl.ddl_worker_count() == 1
    monkeypatch.setenv('MYLAR_DDL_WORKERS', '20')
    assert ddl.ddl_worker_count() == 4


def test_ddl_worker_count_rejects_invalid_values(monkeypatch):
    monkeypatch.setenv('MYLAR_DDL_WORKERS', 'many')
    assert ddl.ddl_worker_count() == 1


def test_single_file_pack_rejects_a_different_issue():
    item = {
        'comicinfo': [
            {'pack': True, 'IssueNumber': '1', 'ComicName': 'Action Comics'}
        ]
    }

    assert not ddl._single_file_pack_matches_trigger(
        item,
        'Action Comics 658 (1990)[__291123__].cbz',
    )
    assert ddl._single_file_pack_matches_trigger(
        item,
        'Action Comics 001 (2011)[__291123__].cbz',
    )
    assert ddl._single_file_pack_matches_trigger(
        item,
        'Action Comics 001-011 (2011-2012).zip',
    )
    assert not ddl._single_file_pack_matches_trigger(
        item,
        'Action Comics 658 (1990-1991)[__291123__].cbz',
    )


def test_parallel_downloader_starts_configured_workers(monkeypatch):
    work_queue = queue.Queue()
    calls = []

    def fake_worker(worker_queue, failure_state):
        calls.append((worker_queue, failure_state))

    monkeypatch.setenv('MYLAR_DDL_WORKERS', '3')
    with (
        mock.patch.object(ddl, '_ddl_worker', side_effect=fake_worker),
        mock.patch.object(ddl.logger, 'info'),
    ):
        ddl.ddl_downloader(work_queue)

    assert len(calls) == 3
    assert ddl.mylar.DDL_WORKER_COUNT == 3
    assert all(call[0] is work_queue for call in calls)
    assert len({id(call[1]) for call in calls}) == 1
