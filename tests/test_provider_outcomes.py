import datetime
import sqlite3

from mylar import provider_outcomes


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self.connection.execute(
            "CREATE TABLE provider_outcomes(IssueID TEXT, release_key TEXT, provider TEXT, "
            "source_key TEXT, outcome TEXT, reason TEXT, attempted_at TEXT, next_eligible_at TEXT, "
            "PRIMARY KEY(IssueID, release_key, provider, source_key))"
        )

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()

    def action(self, query, args=None):
        result = self.connection.execute(query, args or [])
        self.connection.commit()
        return result

    def upsert(self, table, values, controls):
        fields = dict(controls, **values)
        columns = list(fields)
        updates = [column for column in values]
        self.connection.execute(
            "INSERT INTO %s (%s) VALUES (%s) ON CONFLICT(IssueID, release_key, provider, source_key) "
            "DO UPDATE SET %s"
            % (
                table,
                ",".join(columns),
                ",".join("?" for _ in columns),
                ",".join("%s=excluded.%s" % (column, column) for column in updates),
            ),
            [fields[column] for column in columns],
        )
        self.connection.commit()


def test_records_cooldown_and_becomes_eligible_after_boundary():
    database = Database()
    result = provider_outcomes.record(
        "1183005", "release", "DDL(GetComics)", "transient", "rate limited", retry_after=120, database=database
    )
    now = datetime.datetime.fromisoformat(result["attempted_at"])
    assert not provider_outcomes.eligible("1183005", "release", "DDL(GetComics)", database=database, now=now)
    assert provider_outcomes.eligible(
        "1183005", "release", "DDL(GetComics)", database=database, now=now + datetime.timedelta(seconds=121)
    )


def test_explicit_issue_retry_reopens_all_sources_without_erasing_history():
    database = Database()
    for source in ('rss', 'api'):
        provider_outcomes.record(
            '466322', 'release', 'DDL(GetComics)', 'miss', source_key=source,
            retry_after=21600, database=database,
        )

    provider_outcomes.make_issue_eligible('466322', database=database)

    rows = database.select(
        'SELECT outcome, next_eligible_at FROM provider_outcomes WHERE IssueID=?',
        ['466322'],
    )
    assert len(rows) == 2
    assert {row['outcome'] for row in rows} == {'miss'}
    assert all(row['next_eligible_at'] is None for row in rows)
    assert provider_outcomes.eligible(
        '466322', 'release', 'DDL(GetComics)', source_key='rss', database=database,
    )
    assert provider_outcomes.eligible(
        '466322', 'release', 'DDL(GetComics)', source_key='api', database=database,
    )
