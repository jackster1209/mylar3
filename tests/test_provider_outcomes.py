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
