import sqlite3

from mylar import updater


class Database:
    def __init__(self, status):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.execute('CREATE TABLE issues(IssueID TEXT PRIMARY KEY, Status TEXT)')
        self.connection.execute('INSERT INTO issues VALUES (?, ?)', ['issue', status])

    def action(self, query, args=None):
        result = self.connection.execute(query, args or [])
        self.connection.commit()
        return result

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])


def test_wanted_issue_transitions_to_snatched():
    database = Database('Wanted')
    assert updater._transition_to_snatched(database, 'issues', 'issue')
    assert database.selectone('SELECT Status FROM issues').fetchone()['Status'] == 'Snatched'


def test_terminal_issue_cannot_regress_to_snatched(monkeypatch):
    database = Database('Downloaded')
    monkeypatch.setattr(updater.mylar, 'LOG_LEVEL', 0, raising=False)
    assert not updater._transition_to_snatched(database, 'issues', 'issue')
    assert database.selectone('SELECT Status FROM issues').fetchone()['Status'] == 'Downloaded'
