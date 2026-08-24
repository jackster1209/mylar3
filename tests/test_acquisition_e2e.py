import json
from pathlib import Path
import sqlite3
import zipfile

import pytest

from mylar import download_validation, job_manager, provider_outcomes, updater
from mylar.release_identity import ReleaseIdentity


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            CREATE TABLE background_jobs(job_key TEXT PRIMARY KEY, job_type TEXT, state TEXT,
              requested_at TEXT, started_at TEXT, heartbeat_at TEXT, finished_at TEXT, owner TEXT,
              payload TEXT, progress INTEGER, result TEXT, error TEXT);
            CREATE TABLE provider_outcomes(IssueID TEXT, release_key TEXT, provider TEXT,
              source_key TEXT, outcome TEXT, reason TEXT, attempted_at TEXT, next_eligible_at TEXT,
              PRIMARY KEY(IssueID, release_key, provider, source_key));
            CREATE TABLE acquisition_decisions(id INTEGER PRIMARY KEY AUTOINCREMENT, IssueID TEXT,
              release_key TEXT, provider TEXT, stage TEXT, decision TEXT, reason TEXT, candidate TEXT,
              created_at TEXT);
            CREATE TABLE acquisition_validation(IssueID TEXT PRIMARY KEY, ComicID TEXT, path TEXT,
              archive_ok INTEGER, metadata_ok INTEGER, page_count INTEGER, status TEXT, reason TEXT,
              validated_at TEXT);
            CREATE TABLE issues(IssueID TEXT PRIMARY KEY, Status TEXT);
            """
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
        fields = dict(controls, **values)
        columns = list(fields)
        conflict = {
            'provider_outcomes': 'IssueID,release_key,provider,source_key',
            'acquisition_validation': 'IssueID',
        }[table]
        self.connection.execute(
            'INSERT INTO %s (%s) VALUES (%s) ON CONFLICT(%s) DO UPDATE SET %s'
            % (
                table,
                ','.join(columns),
                ','.join('?' for _ in columns),
                conflict,
                ','.join('%s=excluded.%s' % (column, column) for column in values),
            ),
            [fields[column] for column in columns],
        )
        self.connection.commit()


@pytest.fixture(autouse=True)
def _log_level(monkeypatch):
    monkeypatch.setattr(updater.mylar, 'LOG_LEVEL', 0, raising=False)


def test_fixture_drives_job_provider_identity_validation_and_terminal_state(tmp_path):
    fixture = json.loads(
        (Path(__file__).parent / 'data/acquisition/numbered_annual.json').read_text()
    )
    wanted = fixture['wanted']
    candidate = fixture['candidate']
    database = Database()
    database.action('INSERT INTO issues VALUES (?, ?)', [wanted['issueid'], 'Wanted'])

    wanted_identity = ReleaseIdentity.from_mapping(wanted)
    candidate_identity = ReleaseIdentity.from_mapping(candidate)
    assert wanted_identity.matches(candidate_identity)

    job = job_manager.reserve(
        'acquire:%s' % wanted['issueid'],
        'acquisition_search',
        payload=wanted,
        database=database,
    )
    assert job_manager.start(job['job_key'], job['owner'], database=database)
    provider_outcomes.record(
        wanted['issueid'],
        wanted_identity.key,
        candidate['provider'],
        'found',
        'fixture candidate accepted',
        source_key=candidate['source'],
        database=database,
    )
    assert updater._transition_to_snatched(database, 'issues', wanted['issueid'])

    archive_path = tmp_path / 'annual.cbz'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr(
            'ComicInfo.xml',
            '<ComicInfo><Series>%s</Series><Number>1</Number>'
            '<Web>https://comicvine.gamespot.com/issue/4000-%s/</Web></ComicInfo>'
            % (wanted['series'], wanted['issueid']),
        )
        for page in range(1, 5):
            archive.writestr('%03d.jpg' % page, ('page-%d' % page).encode())
    validation = download_validation.validate_and_record(
        str(archive_path),
        wanted['issueid'],
        comicid=wanted['comicid'],
        expected_series=wanted['series'],
        expected_issue=wanted['issue'],
        annual=True,
        require_metadata=True,
        database=database,
    )
    assert validation['status']
    database.action(
        "UPDATE issues SET Status='Downloaded' WHERE IssueID=? AND Status='Snatched'",
        [wanted['issueid']],
    )
    assert job_manager.finish(
        job['job_key'], job['owner'], {'status': 'downloaded'}, database=database
    )

    assert database.selectone('SELECT Status FROM issues').fetchone()['Status'] == 'Downloaded'
    assert database.selectone('SELECT state FROM background_jobs').fetchone()['state'] == 'completed'
    assert database.selectone('SELECT outcome FROM provider_outcomes').fetchone()['outcome'] == 'found'
    assert database.selectone('SELECT status FROM acquisition_validation').fetchone()['status'] == 'verified'
    assert database.selectone('SELECT decision FROM acquisition_decisions').fetchone()['decision'] == 'found'
