import json
import sqlite3

from mylar import webserve


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])


def test_queue_page_handles_null_size_and_limits_in_sql(monkeypatch):
    database = Database()
    database.connection.executescript('''
        CREATE TABLE ddl_info(id TEXT, issueid TEXT, comicid TEXT, series TEXT, size TEXT,
            status TEXT, updated_date TEXT, link_type TEXT);
        CREATE TABLE issues(IssueID TEXT, ComicID TEXT);
        CREATE TABLE comics(ComicID TEXT, ComicName TEXT);
        INSERT INTO comics VALUES('c1','Series');
        INSERT INTO issues VALUES('i1','c1');
        INSERT INTO ddl_info VALUES('q1','i1','c1',NULL,NULL,'Completed','2026-08-06','remote');
    ''')
    monkeypatch.setattr(webserve.db, 'DBConnection', lambda: database)
    result = json.loads(webserve.WebInterface().queueManageIt(iDisplayLength=25))
    assert result['iTotalRecords'] == 1
    assert result['aaData'][0][1] == ''
    assert result['aaData'][0][2] == '100%'


def test_history_filters_and_pages_in_sql(monkeypatch):
    database = Database()
    database.connection.executescript('''
        CREATE TABLE snatched(IssueID TEXT, ComicID TEXT, ComicName TEXT, Issue_Number TEXT,
            Status TEXT, DateAdded TEXT, Provider TEXT);
        CREATE TABLE storyarcs(IssueID TEXT, StoryArc TEXT, IssueArcID TEXT, StoryArcID TEXT);
        CREATE TABLE oneoffhistory(IssueID TEXT, weeknumber TEXT, year TEXT);
        CREATE TABLE comics(ComicID TEXT);
        INSERT INTO snatched VALUES('i1','c1','Absolute Superman','1','Downloaded','2026-08-06','DDL');
        INSERT INTO snatched VALUES('i2','c2','Batman','2','Snatched','2026-08-05','DDL');
        INSERT INTO comics VALUES('c1');
    ''')
    monkeypatch.setattr(webserve.db, 'DBConnection', lambda: database)
    result = json.loads(webserve.WebInterface().loadhistory(iDisplayLength=1, sSearch='Superman'))
    assert result['iTotalRecords'] == 2
    assert result['iTotalDisplayRecords'] == 1
    assert result['aaData'][0][1] == 'Absolute Superman'
