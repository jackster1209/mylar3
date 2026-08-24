import datetime
import queue
import sqlite3

from mylar import queue_recovery


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            CREATE TABLE background_jobs(
                job_key TEXT PRIMARY KEY, job_type TEXT, state TEXT,
                requested_at TEXT, started_at TEXT, heartbeat_at TEXT,
                finished_at TEXT, owner TEXT, payload TEXT, progress INTEGER,
                result TEXT, error TEXT, available_at TEXT, attempts INTEGER,
                max_attempts INTEGER, priority INTEGER, lease_seconds INTEGER
            );
            CREATE TABLE job_events(
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_key TEXT,
                job_type TEXT, from_state TEXT, to_state TEXT,
                occurred_at TEXT, owner TEXT, detail TEXT
            );
            CREATE TABLE ddl_info(
                ID TEXT, issueid TEXT, comicid TEXT, status TEXT
            );
            CREATE TABLE snatched(
                IssueID TEXT, ComicName TEXT, Issue_Number TEXT, Size TEXT,
                DateAdded TEXT, Status TEXT, FolderName TEXT, ComicID TEXT,
                Provider TEXT, Hash TEXT, crc TEXT
            );
            CREATE TABLE issues(
                IssueID TEXT PRIMARY KEY, ComicName TEXT, Issue_Number TEXT,
                DateAdded TEXT, Status TEXT, Type TEXT, ComicID TEXT,
                ReleaseDate TEXT, IssueDate TEXT, DigitalDate TEXT,
                Int_IssueNumber INTEGER, Location TEXT
            );
            CREATE TABLE annuals(
                IssueID TEXT PRIMARY KEY, Issue_Number TEXT, Status TEXT,
                ComicID TEXT, ComicName TEXT, DateAdded TEXT, Deleted INTEGER
            );
            CREATE TABLE comics(
                ComicID TEXT PRIMARY KEY, ComicName TEXT, ComicYear TEXT,
                Type TEXT, Corrected_Type TEXT
            );
            CREATE TABLE provider_outcomes(
                IssueID TEXT, release_key TEXT, provider TEXT,
                source_key TEXT, outcome TEXT, reason TEXT,
                attempted_at TEXT, next_eligible_at TEXT
            );
            CREATE TABLE acquisition_decisions(
                id INTEGER PRIMARY KEY AUTOINCREMENT, IssueID TEXT,
                release_key TEXT, provider TEXT, stage TEXT, decision TEXT,
                reason TEXT, candidate TEXT, created_at TEXT
            );
            """
        )

    def action(self, query, args=None):
        cursor = self.connection.execute(query, args or [])
        self.connection.commit()
        return cursor

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])


def _comic(database, comicid='c1', name='Series'):
    database.action(
        'INSERT INTO comics VALUES(?,?,?,?,?)',
        [comicid, name, '2024', 'Print', None],
    )


def _issue(database, issueid='i1', comicid='c1', status='Wanted', number='1'):
    database.action(
        'INSERT INTO issues VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
        [
            issueid, 'Series', number, '2026-08-01', status, 'Print',
            comicid, '2026-08-01', '2026-08-01', None, int(number), None,
        ],
    )


def test_self_heal_restores_and_dispatches_only_unowned_ddl_snatch():
    database = Database()
    work = queue.Queue()
    now = datetime.datetime(2026, 8, 21, 12, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(hours=2)).isoformat()
    _comic(database)
    _issue(database, status='Snatched')
    database.action(
        'INSERT INTO snatched VALUES(?,?,?,?,?,?,?,?,?,?,?)',
        ['i1', 'Series', '1', '10 MB', old, 'Snatched', None, 'c1',
         'DDL(GetComics)', None, None],
    )

    result = queue_recovery.reconcile(
        database=database, now=now, work_queue=work
    )

    assert result['healed_snatched'] == [{
        'IssueID': 'i1', 'ComicID': 'c1', 'ComicName': 'Series',
        'Issue_Number': '1', 'queued': True,
    }]
    assert result['dispatched_searches'] == 0
    assert database.selectone(
        "SELECT Status FROM issues WHERE IssueID='i1'"
    ).fetchone()['Status'] == 'Wanted'
    assert database.selectone(
        "SELECT Status FROM snatched WHERE IssueID='i1'"
    ).fetchone()['Status'] == 'Failed'
    assert database.selectone(
        "SELECT state FROM background_jobs WHERE job_key='acquire:i1'"
    ).fetchone()['state'] == 'dispatched'
    assert database.selectone(
        "SELECT decision FROM acquisition_decisions WHERE IssueID='i1'"
    ).fetchone()['decision'] == 'requeued'
    assert work.get_nowait()['issueid'] == 'i1'


def test_self_heal_never_touches_an_issue_with_active_ddl():
    database = Database()
    now = datetime.datetime(2026, 8, 21, 12, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(hours=2)).isoformat()
    _comic(database)
    _issue(database, status='Snatched')
    database.action(
        'INSERT INTO snatched VALUES(?,?,?,?,?,?,?,?,?,?,?)',
        ['i1', 'Series', '1', '10 MB', old, 'Snatched', None, 'c1',
         'DDL(GetComics)', None, None],
    )
    database.action("INSERT INTO ddl_info VALUES('d1','i1','c1','Downloading')")

    result = queue_recovery.reconcile(database=database, now=now)

    assert result['stranded_snatched'] == []
    assert result['healed_snatched'] == []
    assert database.selectone(
        "SELECT Status FROM issues WHERE IssueID='i1'"
    ).fetchone()['Status'] == 'Snatched'


def test_self_heal_uses_local_boundary_for_legacy_snatched_timestamp(
    monkeypatch,
):
    database = Database()
    pacific = datetime.timezone(datetime.timedelta(hours=-7))
    now = datetime.datetime(2026, 8, 22, 5, 45, tzinfo=pacific)
    monkeypatch.setattr(queue_recovery, '_local_datetime', lambda value: value)
    _comic(database)
    _issue(database, status='Snatched')
    database.action(
        'INSERT INTO snatched VALUES(?,?,?,?,?,?,?,?,?,?,?)',
        [
            'i1', 'Series', '1', '10 MB', '2026-08-22 05:30:00',
            'Snatched', None, 'c1', 'DDL(GetComics)', None, None,
        ],
    )

    result = queue_recovery.reconcile(database=database, now=now)

    assert result['stranded_snatched'] == []
    assert database.selectone(
        "SELECT Status FROM issues WHERE IssueID='i1'"
    ).fetchone()['Status'] == 'Snatched'


def test_self_heal_treats_active_pack_range_as_durable_owner():
    database = Database()
    now = datetime.datetime(2026, 8, 22, 12, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(hours=2)).isoformat()
    database.action('ALTER TABLE ddl_info ADD COLUMN pack INTEGER')
    database.action('ALTER TABLE ddl_info ADD COLUMN issues TEXT')
    _comic(database)
    _issue(database, status='Snatched', number='22')
    database.action(
        'INSERT INTO snatched VALUES(?,?,?,?,?,?,?,?,?,?,?)',
        [
            'i1', 'Series', '22', '10 MB', old, 'Snatched', None, 'c1',
            'DDL(GetComics)', None, None,
        ],
    )
    database.action(
        "INSERT INTO ddl_info(ID,issueid,comicid,status,pack,issues) "
        "VALUES('pack','trigger','c1','Queued',1,'#1 - 33')"
    )

    result = queue_recovery.reconcile(database=database, now=now)

    assert result['stranded_snatched'] == []
    assert database.selectone(
        "SELECT Status FROM issues WHERE IssueID='i1'"
    ).fetchone()['Status'] == 'Snatched'


def test_completed_download_waiting_for_postprocessing_is_not_researched():
    database = Database()
    now = datetime.datetime(2026, 8, 21, 12, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(hours=2)).isoformat()
    _comic(database)
    _issue(database, status='Snatched')
    database.action(
        'INSERT INTO snatched VALUES(?,?,?,?,?,?,?,?,?,?,?)',
        ['i1', 'Series', '1', '10 MB', old, 'Snatched', None, 'c1',
         'DDL(GetComics)', None, None],
    )
    database.action("INSERT INTO ddl_info VALUES('d1','i1','c1','Completed')")

    result = queue_recovery.reconcile(database=database, now=now)

    assert result['stranded_snatched'] == []
    assert result['healed_snatched'] == []
    assert database.selectone(
        "SELECT Status FROM issues WHERE IssueID='i1'"
    ).fetchone()['Status'] == 'Snatched'


def test_elapsed_provider_miss_reawakens_one_issue_per_series():
    database = Database()
    work = queue.Queue()
    now = datetime.datetime(2026, 8, 21, 12, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(hours=2)).isoformat()
    future = (now + datetime.timedelta(hours=2)).isoformat()
    _comic(database, 'c1', 'Series')
    _comic(database, 'c2', 'Other Series')
    _issue(database, 'i1', 'c1', number='1')
    _issue(database, 'i2', 'c1', number='2')
    _issue(database, 'i3', 'c2', number='1')
    for issueid, eligible in (('i1', old), ('i2', old), ('i3', future)):
        database.action(
            'INSERT INTO provider_outcomes VALUES(?,?,?,?,?,?,?,?)',
            [issueid, 'release', 'DDL(GetComics)', '', 'miss',
             'provider miss', old, eligible],
        )

    result = queue_recovery.reconcile(
        database=database,
        now=now,
        heal_snatched=False,
        work_queue=work,
    )

    assert [row['IssueID'] for row in result['queued_due_wanted']] == ['i1']
    assert work.get_nowait()['issueid'] == 'i1'
    assert work.empty()


def test_delayed_queued_job_keeps_its_wakeup_boundary():
    database = Database()
    work = queue.Queue()
    now = datetime.datetime(2026, 8, 21, 12, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(hours=2)).isoformat()
    future = (now + datetime.timedelta(hours=2)).isoformat()
    database.action(
        'INSERT INTO background_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        [
            'acquire:i1', 'acquisition_search', 'queued', old, None, old,
            None, None, '{"issueid":"i1"}', 0, None, None, future,
            0, 3, 0, 3600,
        ],
    )

    result = queue_recovery.reconcile(
        database=database,
        now=now,
        heal_snatched=False,
        queue_due_wanted=False,
        work_queue=work,
    )

    assert result['stale_jobs'] == []
    assert result['dispatched_searches'] == 0
    row = database.selectone(
        "SELECT state,available_at FROM background_jobs WHERE job_key='acquire:i1'"
    ).fetchone()
    assert row['state'] == 'queued'
    assert row['available_at'] == future
    assert work.empty()


def test_stale_running_acquisition_job_is_requeued_and_dispatched():
    database = Database()
    work = queue.Queue()
    now = datetime.datetime(2026, 8, 21, 12, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(hours=2)).isoformat()
    database.action(
        'INSERT INTO background_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        [
            'acquire:i1', 'acquisition_search', 'running', old, old, old,
            None, 'dead-owner', '{"issueid":"i1","comicid":"c1"}',
            0, None, None, old, 1, 3, 0, 3600,
        ],
    )

    result = queue_recovery.reconcile(
        database=database,
        now=now,
        heal_snatched=False,
        queue_due_wanted=False,
        work_queue=work,
    )

    assert result['requeued_jobs'] == 1
    assert result['dispatched_searches'] == 1
    assert database.selectone(
        "SELECT state FROM background_jobs WHERE job_key='acquire:i1'"
    ).fetchone()['state'] == 'dispatched'
    assert work.get_nowait()['issueid'] == 'i1'
