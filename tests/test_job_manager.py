import sqlite3

from mylar import job_manager


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.execute(
            "CREATE TABLE background_jobs(job_key TEXT PRIMARY KEY, job_type TEXT, state TEXT, "
            "requested_at TEXT, started_at TEXT, heartbeat_at TEXT, finished_at TEXT, owner TEXT, "
            "payload TEXT, progress INTEGER, result TEXT, error TEXT, available_at TEXT, "
            "attempts INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 1, priority INTEGER DEFAULT 0, "
            "lease_seconds INTEGER DEFAULT 900)"
        )
        self.connection.execute(
            "CREATE TABLE job_events(id INTEGER PRIMARY KEY AUTOINCREMENT, job_key TEXT, "
            "job_type TEXT, from_state TEXT, to_state TEXT, occurred_at TEXT, owner TEXT, detail TEXT)"
        )

    def action(self, query, args=None):
        result = self.connection.execute(query, args or [])
        self.connection.commit()
        return result

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()


def test_claim_deduplicates_fresh_job_and_allows_terminal_reclaim():
    database = Database()
    first = job_manager.claim("pull:2026:32", "pull_refresh", database=database)
    assert first
    assert job_manager.claim("pull:2026:32", "pull_refresh", database=database) is None
    assert job_manager.finish("pull:2026:32", first["owner"], {"rows": 100}, database=database)
    second = job_manager.claim("pull:2026:32", "pull_refresh", database=database)
    assert second and second["owner"] != first["owner"]


def test_only_owner_can_update_or_finish_job():
    database = Database()
    claimed = job_manager.claim("search:a", "search", database=database)
    assert not job_manager.update("search:a", "wrong", progress=50, database=database)
    assert job_manager.update("search:a", claimed["owner"], progress=50, database=database)
    assert not job_manager.finish("search:a", "wrong", database=database)
    assert job_manager.finish("search:a", claimed["owner"], database=database)


def test_reserved_job_transitions_through_defer_and_finish():
    database = Database()
    reserved = job_manager.reserve('acquire:1', 'acquisition_search', database=database)
    assert reserved
    assert job_manager.reserve('acquire:1', 'acquisition_search', database=database) is None
    assert job_manager.start('acquire:1', reserved['owner'], database=database)
    assert job_manager.defer('acquire:1', reserved['owner'], {'retry_after': 30}, database=database)
    assert job_manager.start('acquire:1', reserved['owner'], database=database)
    assert job_manager.finish('acquire:1', reserved['owner'], {'status': 'found'}, database=database)


def test_registered_job_is_persisted_and_executed():
    database = Database()
    seen = []
    job_manager.register(
        'test_persisted',
        lambda payload, context: seen.append(payload['value']) or {'ok': True},
    )

    assert job_manager.enqueue(
        'test:1', 'test_persisted', {'value': 42}, database=database
    )
    assert not job_manager.enqueue(
        'test:1', 'test_persisted', {'value': 43}, database=database
    )
    assert job_manager.run_once(database=database)
    row = job_manager.get('test:1', database=database)
    assert seen == [42]
    assert row['state'] == 'completed'
    assert row['attempts'] == 1
    assert [event['to_state'] for event in job_manager.events('test:1', database)] == [
        'completed', 'running', 'queued'
    ]


def test_registered_job_retries_then_completes():
    database = Database()
    attempts = []

    def flaky(payload, context):
        attempts.append(payload['value'])
        if len(attempts) == 1:
            raise job_manager.RetryJob('temporary', retry_after=1)
        return {'ok': True}

    job_manager.register('test_retry', flaky)
    assert job_manager.enqueue(
        'test:retry', 'test_retry', {'value': 'x'}, max_attempts=2,
        database=database,
    )
    assert job_manager.run_once(database=database)
    assert job_manager.get('test:retry', database)['state'] == 'queued'
    database.action(
        "UPDATE background_jobs SET available_at='2000-01-01T00:00:00+00:00' "
        "WHERE job_key='test:retry'"
    )
    assert job_manager.run_once(database=database)
    assert job_manager.get('test:retry', database)['state'] == 'completed'
    assert attempts == ['x', 'x']


def test_recover_registered_requeues_interrupted_work():
    database = Database()
    job_manager.register('test_recover', lambda payload, context: None)
    assert job_manager.enqueue(
        'test:recover', 'test_recover', database=database
    )
    database.action(
        "UPDATE background_jobs SET state='running', owner='dead' "
        "WHERE job_key='test:recover'"
    )
    assert job_manager.recover_registered(database=database) == 1
    row = job_manager.get('test:recover', database)
    assert row['state'] == 'queued'
    assert row['owner'] is None
