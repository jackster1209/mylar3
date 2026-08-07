import queue
import sqlite3

from mylar.queues import search as search_queue


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript('''
            CREATE TABLE background_jobs(
                job_key TEXT PRIMARY KEY, job_type TEXT, state TEXT,
                requested_at TEXT, started_at TEXT, heartbeat_at TEXT,
                finished_at TEXT, owner TEXT, payload TEXT, progress INTEGER,
                result TEXT, error TEXT, available_at TEXT, attempts INTEGER,
                max_attempts INTEGER, priority INTEGER, lease_seconds INTEGER
            );
            CREATE TABLE job_events(
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_key TEXT, job_type TEXT,
                from_state TEXT, to_state TEXT, occurred_at TEXT, owner TEXT,
                detail TEXT
            );
        ''')

    def action(self, query, args=None):
        cursor = self.connection.execute(query, args or [])
        self.connection.commit()
        return cursor

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])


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


def test_resume_search_jobs_rehydrates_persisted_payload():
    database = Database()
    work = queue.Queue()
    database.action(
        "INSERT INTO background_jobs(job_key,job_type,state,requested_at,payload,"
        "available_at,attempts,max_attempts,priority,lease_seconds) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        [
            'acquire:1', 'acquisition_search', 'queued',
            '2026-08-07T10:00:00+00:00',
            '{"issueid":"1","comicid":"2","comicname":"Example"}',
            '2026-08-07T10:00:00+00:00', 0, 1, 0, 3600,
        ],
    )

    assert search_queue.resume_search_jobs(
        work_queue=work,
        database=database,
    ) == 1
    restored = work.get_nowait()
    assert restored['issueid'] == '1'
    assert restored['_job_key'] == 'acquire:1'
    assert restored['_job_owner']
    assert database.selectone(
        "SELECT state FROM background_jobs WHERE job_key='acquire:1'"
    ).fetchone()['state'] == 'dispatched'
