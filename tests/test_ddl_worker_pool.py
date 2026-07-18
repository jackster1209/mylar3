import queue
from types import SimpleNamespace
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


def test_startup_recovers_downloads_and_cached_postprocessing(
    monkeypatch, tmp_path
):
    interrupted = {
        'id': '100-comic',
        'status': 'Downloading',
        'link': 'encrypted-link',
        'mainlink': '100',
        'series': 'Series #1',
        'year': '2024',
        'size': '40 MB',
        'comicid': 'comic',
        'issueid': 'issue',
        'link_type': 'GC-Pixel',
        'filename': 'Series 001.cbr',
        'tmp_filename': 'Series 001[__issue__].cbr',
        'pack': 0,
        'issues': None,
        'site': 'DDL(GetComics)',
        'remote_filesize': 123,
    }
    cached_name = 'Series 002[__cached__].cbz'
    (tmp_path / cached_name).write_bytes(b'cached')
    completed = {
        **interrupted,
        'id': '101-comic',
        'status': 'Completed',
        'issueid': 'cached',
        'tmp_filename': cached_name,
    }

    class Result:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class FakeDB:
        def __init__(self):
            self.upserts = []

        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return [interrupted]
            if "d.status='Completed'" in sql:
                return [completed]
            return []

        def selectone(self, sql, args=None):
            if 'FROM comics' in sql:
                return Result({
                    'ComicName': 'Series',
                    'Corrected_Type': None,
                    'Type': 'Print',
                })
            if 'FROM issues' in sql:
                return Result({
                    'Issue_Number': '1',
                    'IssueDate': '2024-01-01',
                })
            return Result(None)

        def upsert(self, table, values, control):
            self.upserts.append((table, values, control))

    fake_db = FakeDB()
    monkeypatch.setattr(ddl.db, 'DBConnection', lambda: fake_db)
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(
            DDL_AUTORESUME=False,
            DDL_LOCATION=str(tmp_path),
        ),
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    download_queue = queue.Queue()
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        download_queue, postprocess_queue
    )

    assert recovered == {'downloads': 1, 'postprocessing': 1}
    payload = download_queue.get_nowait()
    assert payload['id'] == '100-comic'
    assert payload['comicinfo'][0]['IssueNumber'] == '1'
    assert payload['remote_filesize'] == 123
    pp_payload = postprocess_queue.get_nowait()
    assert pp_payload['nzb_folder'] == str(tmp_path / cached_name)
    assert fake_db.upserts == [
        ('ddl_info', {'status': 'Queued'}, {'id': '100-comic'})
    ]


def test_startup_recovers_postprocessing_after_issue_suffix_was_removed(
    monkeypatch, tmp_path
):
    clean_name = 'Series 002.cbz'
    (tmp_path / clean_name).write_bytes(b'cached')
    completed = {
        'id': '101-comic',
        'status': 'Completed',
        'series': 'Series #2',
        'comicid': 'comic',
        'issueid': 'cached',
        'filename': clean_name,
        'tmp_filename': 'Series 002[__cached__].cbz',
    }

    class FakeDB:
        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return []
            if "d.status='Completed'" in sql:
                return [completed]
            return []

    monkeypatch.setattr(ddl.db, 'DBConnection', FakeDB)
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        queue.Queue(), postprocess_queue
    )

    assert recovered == {'downloads': 0, 'postprocessing': 1}
    payload = postprocess_queue.get_nowait()
    assert payload['nzb_name'] == clean_name
    assert payload['nzb_folder'] == str(tmp_path / clean_name)


def test_startup_recovers_extracted_zip_directory(monkeypatch, tmp_path):
    extracted_name = 'Aquaman 029 [__issue__]'
    extracted = tmp_path / extracted_name
    extracted.mkdir()
    (extracted / 'Aquaman 029.cbr').write_bytes(b'cached')
    completed = {
        'id': '122-comic',
        'status': 'Completed',
        'series': 'Aquaman #29',
        'comicid': 'comic',
        'issueid': 'issue',
        'filename': extracted_name + '.zip',
        'tmp_filename': None,
    }

    class FakeDB:
        def select(self, sql, args=None):
            if "status IN ('Queued', 'Downloading')" in sql:
                return []
            if "d.status='Completed'" in sql:
                return [completed]
            return []

    monkeypatch.setattr(ddl.db, 'DBConnection', FakeDB)
    monkeypatch.setattr(
        ddl.mylar,
        'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path)),
    )
    monkeypatch.setattr(ddl.mylar, 'DDL_QUEUED', [])
    postprocess_queue = queue.Queue()

    recovered = ddl.recover_persisted_downloads(
        queue.Queue(), postprocess_queue
    )

    assert recovered == {'downloads': 0, 'postprocessing': 1}
    payload = postprocess_queue.get_nowait()
    assert payload['nzb_folder'] == str(extracted)
    assert payload['issueid'] == 'issue'
