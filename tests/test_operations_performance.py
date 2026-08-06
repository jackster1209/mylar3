import datetime
import sqlite3

from mylar import performance, provider_outcomes, queue_recovery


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
