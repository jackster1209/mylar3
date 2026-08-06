import sqlite3
from types import SimpleNamespace

from mylar import helpers


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            CREATE TABLE weekly(
              rowid INTEGER PRIMARY KEY, IssueID TEXT, ComicID TEXT, Issue TEXT,
              weeknumber TEXT, year TEXT, publisher TEXT
            );
            CREATE TABLE issues(
              IssueID TEXT, ComicID TEXT, Issue_Number TEXT, Status TEXT,
              ComicName TEXT, IssueDate TEXT, ReleaseDate TEXT
            );
            CREATE TABLE annuals(
              IssueID TEXT, ComicID TEXT, ReleaseComicID TEXT, Issue_Number TEXT,
              Status TEXT, ComicName TEXT, IssueDate TEXT, ReleaseDate TEXT,
              Deleted INTEGER DEFAULT 0
            );
            """
        )

    def action(self, query, args=None):
        result = self.connection.execute(query, args or [])
        self.connection.commit()
        return result

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()


def test_listissues_falls_back_to_exact_series_and_number(monkeypatch):
    database = Database()
    database.action(
        'INSERT INTO weekly VALUES (?, ?, ?, ?, ?, ?, ?)',
        [1, None, '160860', '21', '29', '2026', 'DC Comics'],
    )
    database.action(
        'INSERT INTO issues VALUES (?, ?, ?, ?, ?, ?, ?)',
        ['1181743', '160860', '21', 'Downloaded', 'Absolute Superman',
         '2026-07-22', '2026-07-22'],
    )
    # Same issue number in another volume must never be considered.
    database.action(
        'INSERT INTO issues VALUES (?, ?, ?, ?, ?, ?, ?)',
        ['old-21', '999', '21', 'Wanted', 'Absolute Superman',
         '2019-01-01', '2019-01-01'],
    )
    monkeypatch.setattr(helpers.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        helpers.mylar, 'CONFIG', SimpleNamespace(ANNUALS_ON=False, ZERO_LEVEL_N='0x')
    )

    matches = helpers.listIssues('29', '2026')

    assert len(matches) == 1
    assert matches[0]['WeeklyRowID'] == 1
    assert matches[0]['IssueID'] == '1181743'
    assert matches[0]['Status'] == 'Downloaded'


def test_listissues_prefers_provider_issueid_and_matches_annual_release_id(monkeypatch):
    database = Database()
    database.action(
        'INSERT INTO weekly VALUES (?, ?, ?, ?, ?, ?, ?)',
        [1, 'exact-id', 'current-series', '7', '31', '2026', 'Publisher'],
    )
    database.action(
        'INSERT INTO issues VALUES (?, ?, ?, ?, ?, ?, ?)',
        ['number-only', 'current-series', '7', 'Wanted', 'Example',
         '2026-08-05', None],
    )
    database.action(
        'INSERT INTO issues VALUES (?, ?, ?, ?, ?, ?, ?)',
        ['exact-id', 'provider-series', '999', 'Downloaded', 'Example',
         '2026-08-05', None],
    )
    database.action(
        'INSERT INTO weekly VALUES (?, ?, ?, ?, ?, ?, ?)',
        [2, None, 'annual-release', '1', '31', '2026', 'Publisher'],
    )
    database.action(
        'INSERT INTO annuals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        ['annual-id', 'parent-series', 'annual-release', '1', 'Archived',
         'Example Annual', '2026-08-05', None, 0],
    )
    monkeypatch.setattr(helpers.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        helpers.mylar, 'CONFIG', SimpleNamespace(ANNUALS_ON=True, ZERO_LEVEL_N='0x')
    )

    matches = {row['WeeklyRowID']: row for row in helpers.listIssues('31', '2026')}

    assert matches[1]['IssueID'] == 'exact-id'
    assert matches[1]['Status'] == 'Downloaded'
    assert matches[2]['IssueID'] == 'annual-id'
    assert matches[2]['Status'] == 'Archived'
    assert matches[2]['ReleaseComicID'] == 'annual-release'
