import sqlite3

from mylar import acquisition_trace


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.execute(
            'CREATE TABLE acquisition_decisions(id INTEGER PRIMARY KEY AUTOINCREMENT, IssueID TEXT, '
            'release_key TEXT, provider TEXT, stage TEXT, decision TEXT, reason TEXT, candidate TEXT, created_at TEXT)'
        )

    def action(self, query, args=None):
        result = self.connection.execute(query, args or [])
        self.connection.commit()
        return result

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()


def test_trace_preserves_latest_provider_decision():
    database = Database()
    acquisition_trace.record(
        '1183005', 'release', 'provider', 'miss', reason='no exact candidate',
        provider='DDL(GetComics)', candidate='release-url', database=database,
    )
    rows = acquisition_trace.issue_summary('1183005', database=database)
    assert rows[0]['decision'] == 'miss'
    assert rows[0]['reason'] == 'no exact candidate'
