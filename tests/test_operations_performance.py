import datetime
import json
import sqlite3
from types import SimpleNamespace

import mylar
from mylar import operations, performance, provider_outcomes, queue_recovery


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row

    def action(self, query, args=None):
        cursor = self.connection.execute(query, args or [])
        self.connection.commit()
        return cursor

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])


def test_recovery_fails_only_stale_jobs_and_reports_stranded_issue():
    database = Database()
    database.connection.executescript('''
        CREATE TABLE background_jobs(job_key TEXT, job_type TEXT, state TEXT, heartbeat_at TEXT,
            finished_at TEXT, error TEXT, payload TEXT);
        CREATE TABLE snatched(IssueID TEXT, ComicID TEXT, ComicName TEXT, Issue_Number TEXT,
            DateAdded TEXT, Status TEXT);
        CREATE TABLE ddl_info(issueid TEXT, status TEXT);
        CREATE TABLE issues(IssueID TEXT, Status TEXT);
        CREATE TABLE annuals(IssueID TEXT, Status TEXT, Deleted INTEGER);
    ''')
    now = datetime.datetime(2026, 8, 6, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(hours=2)).isoformat()
    fresh = (now - datetime.timedelta(minutes=2)).isoformat()
    database.connection.executemany(
        'INSERT INTO background_jobs VALUES(?,?,?,?,?,?,?)',
        [('old', 'search', 'running', old, None, None, '{}'),
         ('fresh', 'search', 'running', fresh, None, None, '{}')],
    )
    database.connection.execute(
        "INSERT INTO snatched VALUES('i1','c1','Series','1',?,'Snatched')", [old]
    )
    database.connection.execute("INSERT INTO issues VALUES('i1','Snatched')")
    database.connection.commit()
    result = queue_recovery.reconcile(database=database, now=now, apply=True)
    assert result['repaired_jobs'] == 1
    assert result['stranded_snatched'][0]['IssueID'] == 'i1'
    assert database.selectone("SELECT state FROM background_jobs WHERE job_key='fresh'").fetchone()[0] == 'running'


def test_recovery_does_not_hide_issue_on_payload_substring_collision():
    database = Database()
    database.connection.executescript('''
        CREATE TABLE background_jobs(job_key TEXT, job_type TEXT, state TEXT, heartbeat_at TEXT,
            finished_at TEXT, error TEXT, payload TEXT);
        CREATE TABLE snatched(IssueID TEXT, ComicID TEXT, ComicName TEXT, Issue_Number TEXT,
            DateAdded TEXT, Status TEXT);
        CREATE TABLE ddl_info(issueid TEXT, status TEXT);
        CREATE TABLE issues(IssueID TEXT, Status TEXT);
        CREATE TABLE annuals(IssueID TEXT, Status TEXT, Deleted INTEGER);
        INSERT INTO background_jobs VALUES(
            'acquire:912345', 'acquisition_search', 'running',
            '2026-08-10T00:00:00+00:00', NULL, NULL,
            '{"issueid":"912345"}');
        INSERT INTO snatched VALUES(
            '12345', 'c1', 'Series', '1',
            '2026-08-10T00:00:00+00:00', 'Snatched');
        INSERT INTO issues VALUES('12345', 'Snatched');
    ''')

    result = queue_recovery.reconcile(
        database=database,
        now=datetime.datetime(2026, 8, 10, 1, tzinfo=datetime.timezone.utc),
        apply=False,
    )

    assert [row['IssueID'] for row in result['stranded_snatched']] == ['12345']


def test_performance_aggregates_routes_and_redacts_numeric_literals():
    performance.snapshot(reset=True)
    performance.record_route('pullist', 25)
    performance.record_route('pullist', 75)
    performance.record_sql('SELECT * FROM issues WHERE IssueID=1183005', 12)
    summary = performance.summary()
    assert summary['routes'][0]['count'] == 2
    assert summary['routes'][0]['avg_ms'] == 50
    assert summary['routes'][0]['p50_ms'] == 50
    assert summary['routes'][0]['p95_ms'] == 72.5
    assert summary['routes'][0]['p99_ms'] == 74.5
    assert '1183005' not in summary['sql'][0]['query_sample']


def test_performance_flush_persists_percentiles_and_reports_24h_change():
    database = Database()
    database.connection.executescript('''
        CREATE TABLE route_performance(route TEXT, recorded_at TEXT, count INTEGER,
            avg_ms REAL, max_ms REAL, p50_ms REAL, p95_ms REAL, p99_ms REAL, errors INTEGER);
        CREATE TABLE sql_performance(query_key TEXT, query_sample TEXT, recorded_at TEXT,
            count INTEGER, avg_ms REAL, max_ms REAL, p50_ms REAL, p95_ms REAL, p99_ms REAL);
    ''')
    now = datetime.datetime(2026, 8, 6, 12, tzinfo=datetime.timezone.utc)
    database.connection.execute(
        'INSERT INTO route_performance VALUES(?,?,?,?,?,?,?,?,?)',
        ('pullist', (now - datetime.timedelta(hours=30)).isoformat(), 4, 100, 150, 90, 140, 148, 0),
    )
    database.connection.execute(
        'INSERT INTO route_performance VALUES(?,?,?,?,?,?,?,?,?)',
        ('pullist', (now - datetime.timedelta(hours=2)).isoformat(), 4, 50, 80, 45, 70, 78, 0),
    )
    database.connection.commit()

    report = performance.report(database, now=now)
    route = report['current_24h']['routes'][0]
    assert route['p95_ms'] == 70
    assert route['errors'] == 0
    assert route['avg_change_pct'] == -50


def test_provider_ranking_uses_smoothed_success_rate():
    database = Database()
    database.connection.execute('''CREATE TABLE provider_outcomes(
        IssueID TEXT, release_key TEXT, provider TEXT, source_key TEXT, outcome TEXT,
        reason TEXT, attempted_at TEXT, next_eligible_at TEXT)''')
    recent = datetime.datetime.now(datetime.timezone.utc).isoformat()
    database.connection.executemany(
        'INSERT INTO provider_outcomes VALUES(?,?,?,?,?,?,?,?)',
        [('1','r','Good','','found','',recent,recent),
         ('2','r','Good','','found','',recent,recent),
         ('3','r','Slow','','miss','',recent,recent)],
    )
    database.connection.commit()
    assert provider_outcomes.order(['Slow', 'Good'], database=database) == ['Good', 'Slow']


def test_health_snapshot_separates_current_work_from_history(monkeypatch, tmp_path):
    database = Database()
    database.connection.executescript('''
        CREATE TABLE background_jobs(
            job_key TEXT PRIMARY KEY, job_type TEXT, state TEXT, requested_at TEXT,
            started_at TEXT, heartbeat_at TEXT, finished_at TEXT, owner TEXT,
            payload TEXT, progress INTEGER, result TEXT, error TEXT,
            available_at TEXT, attempts INTEGER, max_attempts INTEGER,
            priority INTEGER, lease_seconds INTEGER);
        CREATE TABLE job_events(id INTEGER PRIMARY KEY, job_key TEXT, job_type TEXT,
            from_state TEXT, to_state TEXT, occurred_at TEXT, owner TEXT, detail TEXT);
        CREATE TABLE ddl_info(ID TEXT, issueid TEXT, comicid TEXT, series TEXT,
            year TEXT, filename TEXT, size TEXT, status TEXT, site TEXT,
            link_type TEXT, updated_date TEXT);
        CREATE TABLE acquisition_validation(IssueID TEXT, ComicID TEXT, path TEXT,
            status TEXT, reason TEXT, validated_at TEXT);
        CREATE TABLE quality_upgrade_attempts(id INTEGER PRIMARY KEY, IssueID TEXT,
            state TEXT, candidate_provider TEXT, candidate_title TEXT,
            candidate_url TEXT, created_at TEXT);
        CREATE TABLE maintenance_runs(id INTEGER PRIMARY KEY, started_at TEXT,
            finished_at TEXT, status TEXT, result TEXT, error TEXT);
        CREATE TABLE provider_outcomes(IssueID TEXT, release_key TEXT, provider TEXT,
            source_key TEXT, outcome TEXT, reason TEXT, attempted_at TEXT,
            next_eligible_at TEXT);
        CREATE TABLE provider_catalog_state(provider TEXT, last_attempt TEXT,
            last_success TEXT, entry_count INTEGER, status TEXT, error TEXT,
            last_full_success TEXT, source_count INTEGER, completed_sources INTEGER);
        CREATE TABLE issues(IssueID TEXT, Status TEXT);
        CREATE TABLE annuals(IssueID TEXT, Status TEXT, Deleted INTEGER);
        CREATE TABLE snatched(IssueID TEXT, ComicID TEXT, ComicName TEXT,
            Issue_Number TEXT, DateAdded TEXT, Status TEXT);
        CREATE TABLE weekly(weeknumber TEXT, year TEXT, CV_Last_Update TEXT);
        CREATE TABLE jobhistory(JobName TEXT, status TEXT, next_run_datetime TEXT);
        CREATE TABLE route_performance(route TEXT, recorded_at TEXT, count INTEGER,
            avg_ms REAL, max_ms REAL, p50_ms REAL, p95_ms REAL, p99_ms REAL,
            errors INTEGER);
        CREATE TABLE sql_performance(query_key TEXT, query_sample TEXT,
            recorded_at TEXT, count INTEGER, avg_ms REAL, max_ms REAL,
            p50_ms REAL, p95_ms REAL, p99_ms REAL);
    ''')
    now = datetime.datetime(2026, 8, 7, 20, tzinfo=datetime.timezone.utc)
    recent = (now - datetime.timedelta(minutes=5)).isoformat()
    resolved_failure = (now - datetime.timedelta(minutes=4)).isoformat()
    resolving_success = (now - datetime.timedelta(minutes=3)).isoformat()
    historical = (now - datetime.timedelta(days=10)).isoformat()
    database.connection.executemany(
        'INSERT INTO background_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        [
            ('active', 'pull_refresh', 'running', recent, recent, recent, None,
             'owner', '{}', 50, None, None, recent, 1, 3, 1, 900),
            ('old-failure', 'series_rescan', 'failed', historical, historical,
             historical, historical, None, '{}', 0, None, 'old error',
             historical, 1, 3, 0, 900),
            ('resolved-quality-failure', 'quality_monitor', 'failed',
             resolved_failure, resolved_failure, resolved_failure,
             resolved_failure, None, '{}', 0, None, 'old scan race',
             resolved_failure, 1, 1, 0, 43200),
            ('resolving-quality-success', 'quality_monitor', 'completed',
             resolving_success, resolving_success, resolving_success,
             resolving_success, None, '{}', 100, '{}', None,
             resolving_success, 1, 1, 0, 43200),
        ],
    )
    database.connection.execute(
        "INSERT INTO ddl_info VALUES('old-ddl','1','1','Series','2020','file.cbz',"
        "'10 MB','Failed','DDL(GetComics)','GC-Media',?)", [historical]
    )
    database.connection.execute(
        "INSERT INTO acquisition_validation VALUES('2','1','ok.cbz','verified','ok',?)",
        [recent],
    )
    database.connection.execute(
        "INSERT INTO quality_upgrade_attempts VALUES(1,'2','validating',"
        "'DDL(GetComics)','Series #2','https://example.invalid/2',?)",
        [recent],
    )
    database.connection.execute(
        "INSERT INTO maintenance_runs VALUES(1,?,?,'completed',?,NULL)",
        [recent, recent, json.dumps({'quick_check': 'ok', 'archive_sample': []})],
    )
    database.connection.execute(
        "INSERT INTO provider_catalog_state VALUES('DDL(GetComics)',?,?,100,'ready',NULL,?,1,1)",
        [recent, recent, recent],
    )
    database.connection.execute(
        "INSERT INTO provider_outcomes VALUES('1','r','DDL(GetComics)','','found','',?,?)",
        [recent, recent],
    )
    database.connection.execute("INSERT INTO issues VALUES('1','Wanted')")
    database.connection.execute(
        "INSERT INTO acquisition_validation VALUES('1','1','old.cbz','failed','old rejection',?)",
        [recent],
    )
    database.connection.execute("INSERT INTO weekly VALUES('31','2026',?)", [recent])
    database.connection.execute("INSERT INTO jobhistory VALUES('Weekly Pullist','Active',?)", [recent])
    database.connection.execute(
        'INSERT INTO route_performance VALUES(?,?,?,?,?,?,?,?,?)',
        ('comicDetails', recent, 8, 400, 5000, 100, 3000, 4700, 0),
    )
    database.connection.commit()

    class Scheduler:
        def get_job(self, job_id):
            return SimpleNamespace(next_run_time=now + datetime.timedelta(minutes=5))

    monkeypatch.setattr(mylar, 'CURRENT_WEEKNUMBER', '31')
    monkeypatch.setattr(mylar, 'CURRENT_YEAR', '2026')
    monkeypatch.setattr(mylar, 'BACKENDSTATUS_WS', 'up')
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(
        ALT_PULL=2, DESTINATION_DIR=str(tmp_path)))
    monkeypatch.setattr(mylar, 'SCHED', Scheduler())
    monkeypatch.setattr(
        operations.os, 'statvfs',
        lambda path: SimpleNamespace(
            f_bavail=200, f_frsize=1024 ** 3, f_blocks=4000,
        ),
    )

    result = operations.snapshot(database=database, now=now)

    assert [job['job_key'] for job in result['active_jobs']] == ['active']
    assert [job['job_key'] for job in result['failed_jobs']] == [
        'resolved-quality-failure', 'old-failure'
    ]
    assert result['failed_ddl'][0]['ID'] == 'old-ddl'
    assert result['current_issues']['issues']['Wanted'] == 1
    assert result['maintenance']['details']['quick_check'] == 'ok'
    assert result['storage']['writable'] is True
    assert result['storage']['used_percent'] == 95.0
    assert result['counts']['quality_upgrade_attempts']['validating'] == 1
    assert result['active_quality'][0]['IssueID'] == '2'
    assert result['watchdog']['status'] == 'running'
    assert result['verdict']['level'] == 'yellow'
    assert any(signal['component'] == 'Performance' for signal in result['verdict']['signals'])
    assert any(signal['component'] == 'Storage' for signal in result['verdict']['signals'])
    assert not any('old error' in signal['detail'] for signal in result['verdict']['signals'])
    assert not any('old scan race' in signal['detail'] for signal in result['verdict']['signals'])
    assert not any('old rejection' in signal['detail'] for signal in result['verdict']['signals'])


def test_health_snapshot_marks_stranded_work_red(monkeypatch, tmp_path):
    database = Database()
    database.connection.executescript('''
        CREATE TABLE background_jobs(job_key TEXT, job_type TEXT, state TEXT,
            requested_at TEXT, started_at TEXT, heartbeat_at TEXT, finished_at TEXT,
            available_at TEXT, attempts INTEGER, max_attempts INTEGER, progress INTEGER,
            result TEXT, error TEXT, priority INTEGER, payload TEXT);
        CREATE TABLE ddl_info(ID TEXT, issueid TEXT, comicid TEXT, series TEXT,
            year TEXT, filename TEXT, size TEXT, status TEXT, site TEXT,
            link_type TEXT, updated_date TEXT);
        CREATE TABLE acquisition_validation(IssueID TEXT, ComicID TEXT, path TEXT,
            status TEXT, reason TEXT, validated_at TEXT);
        CREATE TABLE maintenance_runs(id INTEGER, started_at TEXT, finished_at TEXT,
            status TEXT, result TEXT, error TEXT);
        CREATE TABLE provider_outcomes(IssueID TEXT, release_key TEXT, provider TEXT,
            source_key TEXT, outcome TEXT, reason TEXT, attempted_at TEXT,
            next_eligible_at TEXT);
        CREATE TABLE provider_catalog_state(provider TEXT, last_attempt TEXT,
            last_success TEXT, entry_count INTEGER, status TEXT, error TEXT,
            last_full_success TEXT, source_count INTEGER, completed_sources INTEGER);
        CREATE TABLE issues(IssueID TEXT, Status TEXT);
        CREATE TABLE annuals(IssueID TEXT, Status TEXT, Deleted INTEGER);
        CREATE TABLE snatched(IssueID TEXT, ComicID TEXT, ComicName TEXT,
            Issue_Number TEXT, DateAdded TEXT, Status TEXT);
        CREATE TABLE weekly(weeknumber TEXT, year TEXT, CV_Last_Update TEXT);
        CREATE TABLE jobhistory(JobName TEXT, status TEXT, next_run_datetime TEXT);
        CREATE TABLE route_performance(route TEXT, recorded_at TEXT, count INTEGER,
            avg_ms REAL, max_ms REAL, p50_ms REAL, p95_ms REAL, p99_ms REAL, errors INTEGER);
        CREATE TABLE sql_performance(query_key TEXT, query_sample TEXT, recorded_at TEXT,
            count INTEGER, avg_ms REAL, max_ms REAL, p50_ms REAL, p95_ms REAL, p99_ms REAL);
    ''')
    now = datetime.datetime(2026, 8, 7, 20, tzinfo=datetime.timezone.utc)
    old = (now - datetime.timedelta(hours=3)).isoformat()
    database.connection.execute("INSERT INTO issues VALUES('i1','Snatched')")
    database.connection.execute(
        "INSERT INTO snatched VALUES('i1','c1','Series','7',?,'Snatched')", [old]
    )
    database.connection.execute(
        "INSERT INTO maintenance_runs VALUES(1,?,?,'completed',?,NULL)",
        [old, old, json.dumps({'quick_check': 'ok'})],
    )
    database.connection.commit()
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(
        ALT_PULL=2, DESTINATION_DIR=str(tmp_path)))

    result = operations.snapshot(database=database, now=now)

    assert result['verdict']['level'] == 'red'
    assert result['recovery']['stranded_snatched'][0]['IssueID'] == 'i1'
    assert any(signal.get('issueid') == 'i1' for signal in result['verdict']['signals'])
