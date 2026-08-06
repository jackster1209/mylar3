import sqlite3

from mylar import job_manager


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.execute(
            "CREATE TABLE background_jobs(job_key TEXT PRIMARY KEY, job_type TEXT, state TEXT, "
            "requested_at TEXT, started_at TEXT, heartbeat_at TEXT, finished_at TEXT, owner TEXT, "
            "payload TEXT, progress INTEGER, result TEXT, error TEXT)"
        )

    def action(self, query, args=None):
        result = self.connection.execute(query, args or [])
        self.connection.commit()
        return result

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])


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
