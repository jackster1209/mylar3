import sqlite3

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
