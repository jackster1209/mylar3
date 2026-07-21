import sqlite3

import mylar
from mylar import updater


class _DB:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.execute(
            'CREATE TABLE snatched ('
            'IssueID TEXT, ComicName TEXT, Issue_Number TEXT, DateAdded TEXT, '
            'Status TEXT, ComicID TEXT, Provider TEXT, crc TEXT)'
        )

    def action(self, query, args=None):
        result = self.connection.execute(query, args or [])
        self.connection.commit()
        return result

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])

    def upsert(self, table, values, controls):
        setters = ', '.join('%s=?' % key for key in values)
        where = ' AND '.join('%s=?' % key for key in controls)
        args = list(values.values()) + list(controls.values())
        result = self.connection.execute(
            'UPDATE %s SET %s WHERE %s' % (table, setters, where), args
        )
        if result.rowcount == 0:
            fields = list(values) + list(controls)
            self.connection.execute(
                'INSERT INTO %s (%s) VALUES (%s)'
                % (table, ', '.join(fields), ', '.join('?' for _ in fields)),
                list(values.values()) + list(controls.values()),
            )
        self.connection.commit()


def test_providerless_completion_closes_original_provider_row():
    database = _DB()
    database.action(
        'INSERT INTO snatched '
        '(IssueID, Status, Provider, DateAdded) VALUES (?, ?, ?, ?)',
        ['issue-1', 'Snatched', 'DDL(GetComics)', '2026-01-01'],
    )
    values = {
        'ComicName': 'Example',
        'ComicID': 'comic-1',
        'Issue_Number': '1',
        'DateAdded': '2026-01-02',
        'Status': 'Post-Processed',
        'crc': '123',
    }

    updater._record_snatched_completion(database, 'issue-1', None, values)
    updater._record_snatched_completion(database, 'issue-1', None, values)

    rows = database.select('SELECT * FROM snatched')
    assert len(rows) == 1
    assert rows[0]['Provider'] == 'DDL(GetComics)'
    assert rows[0]['Status'] == 'Post-Processed'
    assert rows[0]['DateAdded'] == '2026-01-02'


def test_startup_reconcile_requires_downloaded_file_location():
    connection = sqlite3.connect(':memory:')
    connection.execute(
        'CREATE TABLE snatched ('
        'IssueID TEXT, DateAdded TEXT, Status TEXT, Provider TEXT, crc TEXT)'
    )
    connection.execute(
        'CREATE TABLE issues (IssueID TEXT, Status TEXT, Location TEXT)'
    )
    connection.execute(
        'CREATE TABLE annuals (IssueID TEXT, Status TEXT, Location TEXT)'
    )
    connection.executemany(
        'INSERT INTO issues VALUES (?, ?, ?)',
        [
            ('downloaded', 'Downloaded', 'Example 1.cbz'),
            ('unverified', 'Archived', None),
        ],
    )
    connection.executemany(
        'INSERT INTO snatched VALUES (?, ?, ?, ?, ?)',
        [
            ('downloaded', '2026-01-01', 'Snatched', 'DDL(GetComics)', None),
            ('downloaded', '2026-01-02', 'Post-Processed', None, '123'),
            ('unverified', '2026-01-01', 'Snatched', 'DDL(GetComics)', None),
        ],
    )

    assert mylar._reconcile_completed_snatched_history(
        connection.cursor()
    ) == (1, 1)

    rows = connection.execute(
        'SELECT IssueID, DateAdded, Status, Provider, crc '
        'FROM snatched ORDER BY IssueID'
    ).fetchall()
    assert rows == [
        ('downloaded', '2026-01-02', 'Post-Processed', 'DDL(GetComics)', '123'),
        ('unverified', '2026-01-01', 'Snatched', 'DDL(GetComics)', None),
    ]
