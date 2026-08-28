import sqlite3
from types import SimpleNamespace

from mylar import search, updater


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


def test_quality_upgrade_does_not_attempt_library_status_transition(
    monkeypatch
):
    class NoDatabaseAccess:
        def selectone(self, *args, **kwargs):
            raise AssertionError('quality transition must not read issue state')

    monkeypatch.setattr(
        updater.db, 'DBConnection', lambda: NoDatabaseAccess()
    )

    assert updater.foundsearch(
        'comic', 'issue', provider='DDL(GetComics)', quality_upgrade=True
    )


def test_annual_transition_rejects_regular_issue_id(monkeypatch):
    class MissingAnnualDatabase:
        def selectone(self, query, args=None):
            if 'FROM comics' in query:
                return SimpleNamespace(
                    fetchone=lambda: {
                        'ComicName': 'Series',
                        'ComicYear': '2020',
                    }
                )
            return SimpleNamespace(fetchone=lambda: None)

    monkeypatch.setattr(
        updater.db, 'DBConnection', lambda: MissingAnnualDatabase()
    )
    monkeypatch.setattr(updater.logger, 'warn', lambda *args, **kwargs: None)

    assert updater.foundsearch(
        'comic', 'regular-issue', mode='want_ann'
    ) is False


def test_annual_search_disallows_normal_pack_fallback():
    assert not search._allow_full_pack_fallback('want_ann', True)
    assert search._allow_full_pack_fallback('want_ann', False)
    assert search._allow_full_pack_fallback('want', True)
