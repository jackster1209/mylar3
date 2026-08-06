import sqlite3
from unittest import mock

from mylar import db_maintenance, maintenance


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])


def test_metrics_reports_reclaimable_space():
    database = Database()
    database.connection.execute('CREATE TABLE sample(value TEXT)')
    database.connection.executemany('INSERT INTO sample VALUES (?)', [('x' * 1000,)] * 100)
    database.connection.commit()
    database.connection.execute('DELETE FROM sample')
    result = db_maintenance.metrics(database)
    assert result['page_count'] > 0
    assert result['reclaimable_bytes'] >= 0
    assert 0 <= result['free_ratio'] <= 1


def test_sqlite_backup_is_consistent(tmp_path):
    source = tmp_path / 'source.db'
    destination = tmp_path / 'backup.db'
    connection = sqlite3.connect(source)
    connection.execute('CREATE TABLE sample(value TEXT)')
    connection.execute('INSERT INTO sample VALUES (?)', ['kept'])
    connection.commit()
    maintenance._backup_database(str(source), str(destination))
    assert sqlite3.connect(destination).execute('SELECT value FROM sample').fetchone()[0] == 'kept'


def test_archive_sample_rotates_to_never_then_least_recently_validated(tmp_path):
    class SampleDatabase(Database):
        def __init__(self):
            super().__init__()
            self.connection.row_factory = sqlite3.Row

        def select(self, query, args=None):
            return self.connection.execute(query, args or []).fetchall()

    database = SampleDatabase()
    database.connection.executescript('''
        CREATE TABLE comics(ComicID TEXT, ComicLocation TEXT);
        CREATE TABLE issues(IssueID TEXT, ComicID TEXT, ComicName TEXT, Issue_Number TEXT,
            Location TEXT, Status TEXT, DateAdded TEXT);
        CREATE TABLE annuals(IssueID TEXT, ComicID TEXT, ComicName TEXT, Issue_Number TEXT,
            Location TEXT, Status TEXT, DateAdded TEXT, Deleted INTEGER);
        CREATE TABLE acquisition_validation(IssueID TEXT, validated_at TEXT);
    ''')
    database.connection.execute("INSERT INTO comics VALUES('c1', ?)", [str(tmp_path)])
    database.connection.executemany(
        'INSERT INTO issues VALUES(?,?,?,?,?,?,?)',
        [('new', 'c1', 'Series', '3', '3.cbz', 'Downloaded', '2026-08-03'),
         ('oldest', 'c1', 'Series', '1', '1.cbz', 'Downloaded', '2026-08-01'),
         ('recent', 'c1', 'Series', '2', '2.cbz', 'Downloaded', '2026-08-02')],
    )
    database.connection.executemany(
        'INSERT INTO acquisition_validation VALUES(?,?)',
        [('oldest', '2026-07-01T00:00:00+00:00'), ('recent', '2026-08-01T00:00:00+00:00')],
    )
    seen = []
    with mock.patch('mylar.download_validation.validate_and_record', side_effect=lambda path, issueid, **kwargs: seen.append(issueid) or {'status': 'valid', 'reason': None}):
        db_maintenance._sample_archives(database, limit=2)
    assert seen == ['new', 'oldest']
