import datetime
import os
import sqlite3
import zipfile
from types import SimpleNamespace

import pytest

from mylar import quality, quality_attempts, quality_discovery
from mylar.acquisition_models import AcquisitionCandidate, DownloadRoute


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            'CREATE TABLE issues(IssueID TEXT,ComicID TEXT,Location TEXT,Status TEXT);'
            'CREATE TABLE annuals(IssueID TEXT,ComicID TEXT,Location TEXT,'
            'Status TEXT,Deleted INTEGER DEFAULT 0);'
            'CREATE TABLE comics(ComicID TEXT,ComicLocation TEXT,ComicName TEXT,'
            'ComicYear TEXT,Type TEXT);'
            'CREATE TABLE provider_catalog(provider TEXT,source_url TEXT,title TEXT,'
            'normalized_title TEXT,published_date TEXT);'
        )

    def action(self, query, args=None):
        cursor = self.connection.execute(query, args or [])
        self.connection.commit()
        return cursor

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])

    def upsert(self, table, values, keys):
        fields = dict(keys)
        fields.update(values)
        columns = list(fields)
        self.action(
            'INSERT INTO %s(%s) VALUES(%s) ON CONFLICT(%s) DO UPDATE SET %s'
            % (
                table, ','.join(columns), ','.join('?' for _ in columns),
                ','.join(keys),
                ','.join('%s=excluded.%s' % (column, column) for column in values),
            ),
            [fields[column] for column in columns],
        )


def test_quality_schema_setup_is_cached_on_hot_path():
    database = Database()
    actions = []
    original_action = database.action

    def counted_action(query, args=None):
        actions.append(query)
        return original_action(query, args)

    database.action = counted_action
    quality.ensure_schema(database)
    first_count = len(actions)
    quality.ensure_schema(database)
    quality_discovery.snapshot(database)

    assert first_count > 10
    assert len(actions) == first_count


def test_discovery_generation_preserves_mid_run_invalidation():
    database = Database()
    quality.ensure_schema(database)
    generation = quality_discovery.current_generation(database)

    quality_discovery.invalidate(database, 'catalog changed during discovery')
    quality_discovery.mark_completed(
        database,
        generation,
        next_discovery_at=(
            datetime.datetime.now(datetime.timezone.utc)
            + datetime.timedelta(days=1)
        ),
    )

    state = quality_discovery.snapshot(database)
    assert state['input_generation'] > state['discovered_generation']
    assert quality_discovery.due(database)


def test_empty_drain_discovers_once_until_inputs_change(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'UPDATE quality_settings SET auto_upgrade=1 WHERE id=1'
    )
    calls = []
    prunes = []
    candidate_scans = []

    def discover(current_database):
        calls.append('discover')
        generation = quality_discovery.current_generation(current_database)
        quality_discovery.mark_completed(
            current_database,
            generation,
            next_discovery_at=(
                datetime.datetime.now(datetime.timezone.utc)
                + datetime.timedelta(days=1)
            ),
        )
        return {'checked': 0, 'available': 0, 'include_compare': True}

    monkeypatch.setattr(quality, 'discover_candidates', discover)
    monkeypatch.setattr(
        quality, 'automatic_candidates',
        lambda *_a, **_k: candidate_scans.append('scan') or [],
    )
    monkeypatch.setattr(
        quality, 'prune_cached_pack_extractions',
        lambda *_a, **_k: prunes.append('prune') or 0,
    )

    first = quality.drain(database)
    second = quality.drain(database)
    quality_discovery.invalidate(database, 'provider catalog changed')
    third = quality.drain(database)

    assert calls == ['discover', 'discover']
    assert prunes == ['prune', 'prune']
    assert candidate_scans == ['scan', 'scan']
    assert 'rediscovered' in first
    assert second['rediscovery'] == {'status': 'fresh'}
    assert second['candidate_scan'] == {'status': 'exhausted'}
    assert 'rediscovered' in third

    quality.drain(database, maintenance=True)
    assert prunes == ['prune', 'prune', 'prune']
    assert candidate_scans == ['scan', 'scan', 'scan']


def test_retry_deadline_reopens_exhausted_generation():
    database = Database()
    quality.ensure_schema(database)
    generation = quality_discovery.current_generation(database)
    now = datetime.datetime.now(datetime.timezone.utc)
    quality_discovery.mark_completed(
        database, generation, next_discovery_at=now + datetime.timedelta(hours=1)
    )
    quality_discovery.mark_drained(database, generation, now=now)

    assert quality_discovery.exhausted(database, now=now)
    assert not quality_discovery.exhausted(
        database, now=now + datetime.timedelta(hours=2)
    )
    assert quality_discovery.due(
        database, now=now + datetime.timedelta(hours=2)
    )


def test_guarded_attempt_transitions_reject_stale_and_illegal_moves():
    database = Database()
    quality.ensure_schema(database)
    cursor = database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,baseline_path,"
        "created_at) VALUES('123','prepared','/comics/old.cbz',?)",
        [quality._now()],
    )
    attempt_id = cursor.lastrowid
    generation = quality_discovery.current_generation(database)
    quality_discovery.mark_completed(database, generation)

    assert quality_attempts.transition(
        database, attempt_id, 'searching', expected='prepared'
    )
    assert not quality_attempts.transition(
        database, attempt_id, 'snatched', expected='prepared'
    )
    with pytest.raises(quality_attempts.InvalidAttemptTransition):
        quality_attempts.transition(
            database, attempt_id, 'completed', expected='searching'
        )
    assert quality_attempts.transition(
        database, attempt_id, 'snatched', expected='searching'
    )
    assert quality_attempts.transition(
        database, attempt_id, 'validating', expected='snatched'
    )
    assert quality_attempts.transition(
        database, attempt_id, 'completed', expected='validating',
        reason='verified',
    )

    attempt = database.selectone(
        'SELECT state,reason,finished_at FROM quality_upgrade_attempts WHERE id=?',
        [attempt_id],
    ).fetchone()
    assert tuple(attempt) == ('completed', 'verified', attempt['finished_at'])
    assert attempt['finished_at']
    assert quality_discovery.due(database)


def test_typed_candidate_and_route_keep_stable_normalized_identity():
    candidate = AcquisitionCandidate.from_mapping({
        'series': 'Batman & Robin', 'issue_number': '#007.0', 'year': '2024',
        'candidate_url': 'HTTPS://GETCOMICS.ORG/DC/Batman-7/#mirror',
    })
    route = DownloadRoute.from_mapping(candidate.candidate_url, {
        'wrapper_url': 'HTTPS://DOWNLOAD.EXAMPLE/abc/#fragment',
        'variant': 'HD-Digital', 'size': '120 MB',
    })

    assert candidate.release.canonical()['issue'] == '7'
    assert candidate.candidate_url == 'https://getcomics.org/DC/Batman-7'
    assert route.wrapper_url == 'HTTPS://DOWNLOAD.EXAMPLE/abc/#fragment'
    assert route.wrapper_key == DownloadRoute.from_mapping(
        candidate.candidate_url,
        {'wrapper_url': 'HTTPS://DOWNLOAD.EXAMPLE/abc/#fragment'},
    ).wrapper_key


def test_pack_source_binding_survives_extraction_rename(monkeypatch, tmp_path):
    database = Database()
    quality.ensure_schema(database)
    monkeypatch.setattr(
        quality.mylar, 'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path), DESTINATION_DIR=str(tmp_path)),
    )
    source_url = 'https://getcomics.org/dc/example-1-10/'
    resolved_url = 'https://getcomics.info/?p=123'
    original = tmp_path / 'Example Pack [__123__]'
    original.mkdir()
    archive = original / 'Example 007 (2024).cbz'
    with zipfile.ZipFile(archive, 'w') as comic:
        comic.writestr(
            'ComicInfo.xml',
            '<ComicInfo><Series>Example</Series><Number>7</Number>'
            '<Year>2024</Year></ComicInfo>',
        )
        comic.writestr('001.jpg', b'page')
    manifest = quality._pack_manifest(original, database)
    assert quality._bind_pack_source(
        database, manifest['content_key'], source_url, resolved_url, 'release-7'
    )

    renamed = tmp_path / 'Example Pack [__456__]'
    original.rename(renamed)
    quality._pack_manifest(renamed, database)

    cached = quality._cached_pack_extraction(database, source_url, '7')
    assert cached['path'] == os.path.realpath(renamed)
    assert cached['content_key'] == manifest['content_key']
