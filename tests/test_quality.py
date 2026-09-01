import datetime
import json
import os
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

import mylar
from mylar import quality, schema_migrations, search
from mylar.queues import search as search_queue


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.execute('CREATE TABLE issues(IssueID TEXT,ComicID TEXT,Location TEXT,Status TEXT)')
        self.connection.execute('CREATE TABLE annuals(IssueID TEXT,ComicID TEXT,Location TEXT,Status TEXT,Deleted INTEGER DEFAULT 0)')
        self.connection.execute('CREATE TABLE comics(ComicID TEXT,ComicLocation TEXT,ComicName TEXT,ComicYear TEXT,Type TEXT)')
        self.connection.execute('CREATE TABLE provider_catalog(provider TEXT,source_url TEXT,title TEXT,normalized_title TEXT,published_date TEXT)')

    def action(self, query, args=None):
        cursor = self.connection.execute(query, args or [])
        self.connection.commit()
        return cursor

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])

    def upsert(self, table, values, keys):
        existing = self.selectone(
            'SELECT 1 FROM %s WHERE %s' % (
                table, ' AND '.join('%s=?' % key for key in keys)
            ), list(keys.values()),
        ).fetchone()
        if existing:
            self.action(
                'UPDATE %s SET %s WHERE %s' % (
                    table, ','.join('%s=?' % key for key in values),
                    ' AND '.join('%s=?' % key for key in keys),
                ), list(values.values()) + list(keys.values()),
            )
        else:
            merged = dict(keys)
            merged.update(values)
            self.action(
                'INSERT INTO %s(%s) VALUES(%s)' % (
                    table, ','.join(merged), ','.join('?' for _ in merged)
                ), list(merged.values()),
            )


def test_startup_backfill_separates_catalog_and_resolved_candidate_urls():
    connection = sqlite3.connect(':memory:')
    connection.execute(
        'CREATE TABLE quality_upgrade_attempts('
        'id INTEGER PRIMARY KEY, candidate_url TEXT, candidate_resolved_url TEXT, '
        'baseline_json TEXT)'
    )
    catalog_url = 'https://getcomics.org/example/release/'
    resolved_url = 'https://getcomics.info/?p=123'
    connection.execute(
        'INSERT INTO quality_upgrade_attempts VALUES(1,?,?,?)',
        (resolved_url, None, json.dumps({'candidate_url': catalog_url})),
    )

    assert schema_migrations._backfill_quality_candidate_urls(connection) == 1
    assert connection.execute(
        'SELECT candidate_url,candidate_resolved_url '
        'FROM quality_upgrade_attempts WHERE id=1'
    ).fetchone() == (catalog_url, resolved_url)


def test_startup_dbcheck_upgrades_existing_quality_settings(
    monkeypatch, tmp_path
):
    database_path = tmp_path / 'startup.db'
    connection = sqlite3.connect(database_path)
    connection.execute(
        'CREATE TABLE storyarcs('
        'StoryArcID TEXT, StoryArc TEXT, ReleaseDate TEXT)'
    )
    connection.execute(
        'CREATE TABLE quality_settings('
        'id INTEGER PRIMARY KEY CHECK(id=1), monitor_enabled INTEGER NOT NULL, '
        'auto_upgrade INTEGER NOT NULL, include_compare INTEGER NOT NULL, '
        'scan_interval_hours INTEGER NOT NULL, max_auto_upgrades INTEGER NOT NULL, '
        'backup_retention_days INTEGER NOT NULL)'
    )
    connection.execute(
        'INSERT INTO quality_settings VALUES(1,1,0,1,168,3,30)'
    )
    connection.commit()
    connection.close()
    monkeypatch.setattr(
        mylar, 'sql_db', lambda: sqlite3.connect(database_path)
    )
    monkeypatch.setattr(
        mylar, 'CONFIG',
        SimpleNamespace(DYNAMIC_UPDATE=3, OLDCONFIG_VERSION=None),
    )
    monkeypatch.setattr(mylar.helpers, 'upgrade_dynamic', lambda: None)

    mylar.dbcheck()

    connection = sqlite3.connect(database_path)
    columns = {
        row[1] for row in connection.execute('PRAGMA table_info(quality_settings)')
    }
    assert 'candidate_retry_hours' in columns
    assert 'allow_ai_upscaled' in columns
    assert connection.execute(
        'SELECT candidate_retry_hours FROM quality_settings WHERE id=1'
    ).fetchone()[0] == 24
    assert connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='quality_pack_cache'"
    ).fetchone() == (1,)
    assert connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='quality_pack_sources'"
    ).fetchone() == (1,)
    assert connection.execute(
        "SELECT input_generation,discovered_generation "
        "FROM quality_discovery_state WHERE id=1"
    ).fetchone() == (1, 0)
    attempt_columns = {
        row[1] for row in connection.execute(
            'PRAGMA table_info(quality_upgrade_attempts)'
        )
    }
    assert 'candidate_identity_key' in attempt_columns


def make_cbz(
    path: Path, dimensions=(1000, 1500), pages=5, issueid='123',
    page_names=None,
):
    image_path = path.parent / ('page-%s.jpg' % path.stem)
    Image.new('RGB', dimensions, 'white').save(image_path, quality=85)
    xml = '<ComicInfo><Series>Example</Series><Number>7</Number><Year>2024</Year><Web>https://comicvine.gamespot.com/issue/4000-%s/</Web></ComicInfo>' % issueid
    with zipfile.ZipFile(path, 'w') as archive:
        for index, page_name in enumerate(
            page_names or ('%03d.jpg' % index for index in range(pages))
        ):
            archive.write(image_path, page_name)
        archive.writestr('ComicInfo.xml', xml)
    image_path.unlink()


def test_audit_ignores_macos_resource_forks_with_image_extensions(tmp_path):
    archive_path = tmp_path / 'resource-forks.cbz'
    make_cbz(archive_path, pages=5)
    with zipfile.ZipFile(archive_path, 'a') as archive:
        archive.writestr('__MACOSX/._001.jpg', b'not an image')
        archive.writestr('pages/._002.jpg', b'not an image')

    result = quality.audit_archive(archive_path)

    assert result['scan_status'] == 'ok'
    assert result['page_count'] == 5
    assert result['sample_count'] == 3


def test_cover_only_archive_is_repair_first_even_at_high_resolution(tmp_path):
    archive_path = tmp_path / 'variant-cover.cbz'
    make_cbz(archive_path, dimensions=(2400, 3600), pages=1)

    result = quality.audit_archive(archive_path)

    assert result['quality_tier'] == 'very_high'
    assert result['scan_status'] == 'incomplete'
    assert result['upgrade_action'] == 'repair_first'
    assert 'only 1 comic page' in result['error']
    assert result['content_fingerprint']


def test_audit_missing_snapshot_path_is_reported_without_raising(tmp_path):
    missing = tmp_path / 'removed-after-snapshot.cbz'

    result = quality.audit_archive(missing)

    assert result['exists'] is False
    assert result['archive_bytes'] is None
    assert result['scan_status'] == 'error'
    assert 'FileNotFoundError' in result['error']


def test_scan_persists_tracked_quality_and_compare_candidate(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    archive = tmp_path / 'Example 007.cbz'
    make_cbz(archive, dimensions=(1200, 1800))
    database.action("INSERT INTO comics VALUES('10',?,'Example','2024','Print')", [str(tmp_path)])
    database.action("INSERT INTO issues VALUES('123','10',?,'Downloaded')", [archive.name])
    database.action("INSERT INTO provider_catalog VALUES('GetComics','https://example/upgrade','Example #007 (2024) (Digital)','example 007 2024 digital','2024-03-01')")

    result = quality.scan_library(root=tmp_path, workers=1, database=database)
    discovery = quality.discover_candidates(database)
    row = database.selectone('SELECT * FROM library_quality').fetchone()

    assert result == {'run_id': 1, 'archives': 1, 'candidates': 1}
    assert row['IssueID'] == '123'
    assert row['quality_tier'] == 'standard'
    assert row['upgrade_action'] == 'compare_release'
    assert discovery['available'] == 1
    assert database.selectone('SELECT available_count FROM library_quality').fetchone()[0] == 1


def test_scan_includes_cbr_archives_in_quality_inventory(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    archive = tmp_path / 'Example 007.cbr'
    # The reader intentionally detects the payload, not merely the extension;
    # this ZIP-backed CBR fixture exercises the same unified archive adapter.
    make_cbz(archive, dimensions=(1200, 1800))
    database.action(
        "INSERT INTO comics VALUES('10',?,'Example','2024','Print')",
        [str(tmp_path)],
    )
    database.action(
        "INSERT INTO issues VALUES('123','10',?,'Downloaded')",
        [archive.name],
    )

    result = quality.scan_library(root=tmp_path, workers=1, database=database)
    row = database.selectone(
        'SELECT path,scan_status,IssueID FROM library_quality'
    ).fetchone()

    assert result['archives'] == 1
    assert tuple(row) == (str(archive), 'ok', '123')


def test_scan_maps_archived_and_classifies_exact_local_copy(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    canonical = tmp_path / 'Example 007.cbz'
    alternate = tmp_path / 'Example 007 duplicate.cbz'
    make_cbz(canonical)
    make_cbz(alternate)
    database.action(
        "INSERT INTO comics VALUES('10',?,'Example','2024','Print')",
        [str(tmp_path)],
    )
    database.action(
        "INSERT INTO issues VALUES('123','10',?,'Archived')",
        [canonical.name],
    )

    quality.scan_library(root=tmp_path, workers=1, database=database)

    primary = database.selectone(
        'SELECT ownership_status,local_comparison,upgrade_action FROM '
        'library_quality WHERE path=?',
        [str(canonical)],
    ).fetchone()
    copy = database.selectone(
        'SELECT ownership_status,local_comparison,upgrade_action,canonical_path '
        'FROM library_quality WHERE path=?',
        [str(alternate)],
    ).fetchone()
    assert tuple(primary) == ('tracked_archived', 'canonical', 'upgrade_likely')
    assert tuple(copy) == (
        'alternate_copy', 'exact_duplicate', 'review_copy', str(canonical),
    )


def test_scan_infers_unlocated_archived_file_from_comicvine_identity(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    archive = tmp_path / 'Example 007.cbz'
    make_cbz(archive)
    database.action(
        "INSERT INTO comics VALUES('10',?,'Example','2024','Print')",
        [str(tmp_path)],
    )
    database.action(
        "INSERT INTO issues VALUES('123','10',NULL,'Archived')"
    )

    quality.scan_library(root=tmp_path, workers=1, database=database)

    row = database.selectone(
        'SELECT ownership_status,local_comparison,upgrade_action,error '
        'FROM library_quality WHERE path=?',
        [str(archive)],
    ).fetchone()
    assert tuple(row) == ('tracked_archived', 'canonical', 'upgrade_likely', '')


def test_cleanup_local_copies_backs_up_and_removes_only_verified_alternate(
    monkeypatch, tmp_path,
):
    database = Database()
    quality.ensure_schema(database)
    library = tmp_path / 'comics'
    library.mkdir()
    canonical = library / 'Example 007.cbz'
    alternate = library / 'Example 007 duplicate.cbz'
    make_cbz(canonical)
    make_cbz(alternate)
    database.action(
        "INSERT INTO comics VALUES('10',?,'Example','2024','Print')",
        [str(library)],
    )
    database.action(
        "INSERT INTO issues VALUES('123','10',?,'Downloaded')",
        [canonical.name],
    )
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(DESTINATION_DIR=str(library)),
    )
    monkeypatch.setattr(quality.mylar, 'DATA_DIR', str(tmp_path / 'config'))
    quality.scan_library(root=library, workers=1, database=database)

    preview = quality.cleanup_local_copies(database=database)
    result = quality.cleanup_local_copies(confirm=True, database=database)

    assert preview['eligible'] == 1
    assert result['removed'] == 1
    assert canonical.is_file()
    assert not alternate.exists()
    assert Path(result['backup_root'], 'Example 007 duplicate.cbz').is_file()
    assert tuple(database.selectone(
        'SELECT present,automation_status FROM library_quality WHERE path=?',
        [str(alternate)],
    ).fetchone()) == (0, 'cleaned')


def test_cleanup_never_selects_storyarc_copy(monkeypatch, tmp_path):
    database = Database()
    quality.ensure_schema(database)
    library = tmp_path / 'comics'
    storyarc_dir = library / 'StoryArcs' / 'Event'
    storyarc_dir.mkdir(parents=True)
    canonical = library / 'Example 007.cbz'
    storyarc = storyarc_dir / '001 Example 007.cbz'
    make_cbz(canonical)
    make_cbz(storyarc)
    database.action(
        "INSERT INTO comics VALUES('10',?,'Example','2024','Print')",
        [str(library)],
    )
    database.action(
        "INSERT INTO issues VALUES('123','10',?,'Downloaded')",
        [canonical.name],
    )
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(DESTINATION_DIR=str(library)),
    )
    quality.scan_library(root=library, workers=1, database=database)

    assert quality.local_copy_cleanup_candidates(database) == []
    assert storyarc.is_file()
    row = database.selectone(
        'SELECT ownership_status,local_comparison,automation_status '
        'FROM library_quality WHERE path=?',
        [str(storyarc)],
    ).fetchone()
    assert tuple(row) == (
        'story_arc_copy', 'exact_duplicate', 'story_arc_duplicate',
    )


def test_promote_local_upgrade_switches_tracked_location(monkeypatch, tmp_path):
    database = Database()
    quality.ensure_schema(database)
    canonical = tmp_path / 'Example 007 low.cbz'
    alternate = tmp_path / 'Example 007 high.cbz'
    make_cbz(canonical, dimensions=(1000, 1500))
    make_cbz(alternate, dimensions=(2000, 3000))
    database.action(
        "INSERT INTO comics VALUES('10',?,'Example','2024','Print')",
        [str(tmp_path)],
    )
    database.action(
        "INSERT INTO issues VALUES('123','10',?,'Downloaded')",
        [canonical.name],
    )
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(DESTINATION_DIR=str(tmp_path)),
    )
    quality.scan_library(root=tmp_path, workers=1, database=database)

    result = quality.promote_local_upgrade(str(alternate), database)

    assert result['promoted'] is True
    assert database.selectone(
        "SELECT Location FROM issues WHERE IssueID='123'"
    ).fetchone()[0] == alternate.name
    rows = database.select(
        'SELECT path,ownership_status,local_comparison FROM library_quality '
        'ORDER BY path'
    )
    assert [tuple(row) for row in rows] == [
        (str(alternate), 'tracked_primary', 'canonical'),
        (str(canonical), 'alternate_copy', 'local_inferior'),
    ]


def test_local_upgrade_with_material_page_deficit_is_risky(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    canonical = tmp_path / 'Example 007 complete.cbz'
    alternate = tmp_path / 'Example 007 short.cbz'
    make_cbz(canonical, dimensions=(1000, 1500), pages=10)
    make_cbz(alternate, dimensions=(2000, 3000), pages=5)
    database.action(
        "INSERT INTO comics VALUES('10',?,'Example','2024','Print')",
        [str(tmp_path)],
    )
    database.action(
        "INSERT INTO issues VALUES('123','10',?,'Downloaded')",
        [canonical.name],
    )

    quality.scan_library(root=tmp_path, workers=1, database=database)

    row = database.selectone(
        'SELECT local_comparison FROM library_quality WHERE path=?',
        [str(alternate)],
    ).fetchone()
    assert row[0] == 'local_upgrade_risky'


def test_healthy_untracked_collection_is_review_not_repair(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    collection = tmp_path / 'Example collection.cbz'
    make_cbz(collection, pages=60, issueid='999')

    quality.scan_library(root=tmp_path, workers=1, database=database)

    row = database.selectone(
        'SELECT ownership_status,upgrade_action,automation_status '
        'FROM library_quality'
    ).fetchone()
    assert tuple(row) == (
        'untracked_collection', 'review_identity', 'untracked_collection',
    )


def test_candidate_retry_interval_is_independent_from_full_scan_interval():
    database = Database()
    settings = quality.update_settings({
        'scan_interval_hours': 168,
        'candidate_retry_hours': 24,
    }, database)

    assert settings['scan_interval_hours'] == 168
    assert settings['candidate_retry_hours'] == 24


def test_personal_fork_defaults_to_forty_eight_upgrade_slots():
    database = Database()

    assert quality.settings(database)['max_auto_upgrades'] == 48


def test_pack_discovery_allows_volume_one_when_metadata_version_is_missing():
    row = {
        'series': 'Batman and Robin', 'issue_number': '3', 'year': '2009',
    }

    assert quality._pack_release_matches(
        row,
        'batman and robin vol 1 1 26 #2009 (2011)',
        'https://getcomics.org/dc/'
        'batman-and-robin-vol-1-1-26-2009-2011/',
        comic_version=None,
        match_years={'2009'},
    ) is True
    assert quality._pack_release_matches(
        row,
        'batman and robin vol 1 1 26 #2009 (2011)',
        'https://getcomics.org/dc/'
        'batman-and-robin-vol-1-1-26-2009-2011/',
        comic_version='2',
        match_years={'2009'},
    ) is False


def test_replacement_requires_matching_identity_and_real_gain(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    baseline_path = tmp_path / 'old.cbz'
    candidate_path = tmp_path / 'new.cbz'
    make_cbz(baseline_path, dimensions=(1000, 1500), issueid='123')
    make_cbz(candidate_path, dimensions=(1600, 2400), issueid='123')
    baseline = quality.audit_archive(baseline_path)
    database.action("INSERT INTO quality_upgrade_attempts(IssueID,state,baseline_path,baseline_json,created_at) VALUES('123','snatched',?,?,?)", [str(baseline_path), json.dumps(baseline), quality._now()])

    accepted = quality.validate_replacement('123', candidate_path, database)

    assert accepted['upgrade'] is True
    assert accepted['accepted'] is True
    assert database.selectone('SELECT state FROM quality_upgrade_attempts').fetchone()[0] == 'validating'


def test_completed_replacement_removes_renamed_baseline_with_verified_backup(
    tmp_path,
):
    database = Database()
    quality.ensure_schema(database)
    baseline_path = tmp_path / 'Example 007.cbz'
    backup_path = tmp_path / 'backup.cbz'
    candidate_path = tmp_path / 'Example 7.cbz'
    make_cbz(baseline_path, dimensions=(1000, 1500), issueid='123')
    make_cbz(candidate_path, dimensions=(1600, 2400), issueid='123')
    import shutil
    shutil.copy2(baseline_path, backup_path)
    baseline = quality.audit_archive(baseline_path)
    database.action(
        "INSERT INTO quality_upgrade_attempts("
        "IssueID,state,candidate_provider,candidate_variant,baseline_path,"
        "backup_path,baseline_json,created_at) "
        "VALUES('123','snatched','DDL(GetComics)','HD-Digital',?,?,?,?)",
        [str(baseline_path), str(backup_path), json.dumps(baseline), quality._now()],
    )
    assert quality.validate_replacement(
        '123', candidate_path, database
    )['accepted'] is True

    assert quality.complete_replacement('123', candidate_path, database) is True

    assert not baseline_path.exists()
    assert backup_path.exists()
    attempt = database.selectone(
        'SELECT state,reason FROM quality_upgrade_attempts'
    ).fetchone()
    assert attempt['state'] == 'completed'
    assert 'superseded baseline removed' in attempt['reason']
    notification = quality.completed_upgrade_notification('123', database)
    assert notification['state'] == 'upgraded'
    assert notification['provider'] == 'DDL(GetComics)'
    assert notification['facts']['Quality'] == (
        'Low 1000×1500 → High 1600×2400'
    )
    assert notification['facts']['Pages'] == '5 → 5'
    assert notification['facts']['Release'].startswith('HD-Digital · ')
    assert notification['next_step'] == (
        'Rollback backup retained for up to 30 days.'
    )


def test_completed_replacement_retains_baseline_without_verified_backup(
    tmp_path,
):
    database = Database()
    quality.ensure_schema(database)
    baseline_path = tmp_path / 'Example 007.cbz'
    candidate_path = tmp_path / 'Example 7.cbz'
    make_cbz(baseline_path, dimensions=(1000, 1500), issueid='123')
    make_cbz(candidate_path, dimensions=(1600, 2400), issueid='123')
    baseline = quality.audit_archive(baseline_path)
    database.action(
        "INSERT INTO quality_upgrade_attempts("
        "IssueID,state,baseline_path,baseline_json,created_at) "
        "VALUES('123','snatched',?,?,?)",
        [str(baseline_path), json.dumps(baseline), quality._now()],
    )
    assert quality.validate_replacement(
        '123', candidate_path, database
    )['accepted'] is True

    assert quality.complete_replacement('123', candidate_path, database) is True

    assert baseline_path.exists()
    attempt = database.selectone(
        'SELECT state,reason FROM quality_upgrade_attempts'
    ).fetchone()
    assert attempt['state'] == 'completed'
    assert 'retained for safety' in attempt['reason']


def test_replacement_discounts_explicit_cover_variants_and_credits(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    baseline_path = tmp_path / 'old-with-extras.cbz'
    candidate_path = tmp_path / 'digital.cbz'
    baseline_names = [
        '%03d.jpg' % index for index in range(31)
    ] + [
        '00b Blank Cover Variant.jpg',
        '00c Skottie Young Variant.jpg',
        '00d Steve Epting Variant.jpg',
        '00e J Scott Campbell Variant.jpg',
        '00f J Scott Campbell Sketch Variant.jpg',
        'zz scanner credit.jpg',
    ]
    candidate_names = [
        '%03d.jpg' % index for index in range(25)
    ] + ['zz.jpg']
    make_cbz(
        baseline_path, dimensions=(1440, 2218), issueid='123',
        page_names=baseline_names,
    )
    make_cbz(
        candidate_path, dimensions=(1920, 2951), issueid='123',
        page_names=candidate_names,
    )
    baseline = quality.audit_archive(baseline_path)
    database.action(
        "INSERT INTO quality_upgrade_attempts("
        "IssueID,state,baseline_path,baseline_json,created_at) "
        "VALUES('123','snatched',?,?,?)",
        [str(baseline_path), json.dumps(baseline), quality._now()],
    )

    accepted = quality.validate_replacement(
        '123', candidate_path, database
    )

    assert accepted['accepted'] is True
    assert accepted['candidate']['page_count'] == 26
    assert quality._archive_obvious_extra_pages(baseline_path) == 6
    assert quality._archive_obvious_extra_pages(candidate_path) == 1


def test_replacement_rejects_explicit_ai_upscale_filename(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    baseline_path = tmp_path / 'Example 1.cbz'
    candidate_path = tmp_path / 'Example 001 (AI-4320p upscaled).cbz'
    make_cbz(baseline_path, dimensions=(1000, 1500), issueid='123')
    make_cbz(candidate_path, dimensions=(2880, 4320), issueid='123')
    baseline = quality.audit_archive(baseline_path)
    database.action(
        "INSERT INTO quality_upgrade_attempts("
        "IssueID,state,baseline_path,baseline_json,created_at) "
        "VALUES('123','snatched',?,?,?)",
        [str(baseline_path), json.dumps(baseline), quality._now()],
    )

    accepted = quality.validate_replacement(
        '123', candidate_path, database
    )

    assert accepted['accepted'] is False
    assert accepted['reason'] == 'candidate is explicitly AI-upscaled'


def test_replacement_allows_explicit_ai_upscale_when_enabled(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    baseline_path = tmp_path / 'Example 1.cbz'
    candidate_path = tmp_path / 'Example 001 (AI-4320p upscaled).cbz'
    make_cbz(baseline_path, dimensions=(1000, 1500), issueid='123')
    make_cbz(candidate_path, dimensions=(2880, 4320), issueid='123')
    baseline = quality.audit_archive(baseline_path)
    database.action(
        "INSERT INTO quality_upgrade_attempts("
        "IssueID,state,baseline_path,baseline_json,allow_ai_upscaled,created_at) "
        "VALUES('123','snatched',?,?,1,?)",
        [str(baseline_path), json.dumps(baseline), quality._now()],
    )

    accepted = quality.validate_replacement(
        '123', candidate_path, database
    )

    assert accepted['accepted'] is True
    assert accepted['reason'] == ''


def test_replacement_rejects_implausible_page_expansion(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    baseline_path = tmp_path / 'old.cbz'
    candidate_path = tmp_path / 'collected-edition.cbz'
    make_cbz(baseline_path, dimensions=(1000, 1500), pages=25, issueid='123')
    make_cbz(candidate_path, dimensions=(1600, 2400), pages=131, issueid='123')
    baseline = quality.audit_archive(baseline_path)
    database.action("INSERT INTO quality_upgrade_attempts(IssueID,state,baseline_path,baseline_json,created_at) VALUES('123','snatched',?,?,?)", [str(baseline_path), json.dumps(baseline), quality._now()])

    rejected = quality.validate_replacement('123', candidate_path, database)

    assert rejected['accepted'] is False
    assert 'implausibly more pages' in rejected['reason']
    assert database.selectone('SELECT state FROM quality_upgrade_attempts').fetchone()[0] == 'rejected'


def test_replacement_allows_full_book_to_replace_cover_only_baseline(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    baseline_path = tmp_path / 'cover-only.cbz'
    candidate_path = tmp_path / 'full-book.cbz'
    make_cbz(baseline_path, dimensions=(1000, 1500), pages=1, issueid='123')
    make_cbz(candidate_path, dimensions=(1600, 2400), pages=131, issueid='123')
    baseline = quality.audit_archive(baseline_path)
    database.action(
        "INSERT INTO quality_upgrade_attempts("
        "IssueID,state,baseline_path,baseline_json,created_at) "
        "VALUES('123','snatched',?,?,?)",
        [str(baseline_path), json.dumps(baseline), quality._now()],
    )

    accepted = quality.validate_replacement('123', candidate_path, database)

    assert accepted['accepted'] is True


def test_replacement_rejects_wrong_identity(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    baseline_path = tmp_path / 'old.cbz'
    candidate_path = tmp_path / 'wrong.cbz'
    make_cbz(baseline_path, dimensions=(1000, 1500), issueid='123')
    make_cbz(candidate_path, dimensions=(2000, 3000), issueid='999')
    baseline = quality.audit_archive(baseline_path)
    database.action("INSERT INTO quality_upgrade_attempts(IssueID,state,baseline_path,baseline_json,created_at) VALUES('123','snatched',?,?,?)", [str(baseline_path), json.dumps(baseline), quality._now()])

    rejected = quality.validate_replacement('123', candidate_path, database)

    assert rejected['accepted'] is False
    assert 'IssueID does not match' in rejected['reason']
    assert database.selectone('SELECT state FROM quality_upgrade_attempts').fetchone()[0] == 'rejected'


def test_catalog_match_requires_exact_series_and_issue_boundary():
    row = {'series': 'Batman and Robin', 'issue_number': '4', 'year': '2024'}
    assert quality._release_matches(row, 'Batman and Robin #4 (2024)')
    assert not quality._release_matches(
        row, 'Batman and Robin and Howard 1-4 (2024)'
    )
    assert not quality._release_matches(
        {'series': 'Fantastic Four', 'issue_number': '611', 'year': '2012'},
        'Fantastic Four Vol. 3 1-70, 500-611, Annuals (1998-2012)',
    )
    assert not quality._release_matches(
        {'series': 'Scene of the Crime', 'issue_number': '1', 'year': '1999'},
        'Scene of the Crime 1-4 (1999)',
    )
    assert not quality._release_matches(
        {'series': 'Scene of the Crime', 'issue_number': '1', 'year': '1999'},
        'scene of the crime 1 #4 (1999)',
    )
    assert not quality._release_matches(
        {'series': 'Ultimate Vision', 'issue_number': '0', 'year': '2007'},
        'ultimate vision 0 5 #2007 (2008)',
    )
    assert quality._release_matches(
        {'series': 'The Amazing Spider-Man', 'issue_number': '31', 'year': '2026'},
        'Amazing Spider-Man #31 (2026)',
    )


def test_quality_pack_match_requires_exact_bounded_issue_run():
    row = {
        'series': 'Ultimate Fantastic Four', 'issue_number': '42',
        'year': '2006',
    }
    assert quality._pack_release_matches(
        row,
        'ultimate fantastic four 1 60 extras',
        'https://getcomics.org/marvel/ultimate-fantastic-four-1-60-extras/',
    )
    assert not quality._pack_release_matches(
        row,
        'Ultimate Fantastic Four Epic Collection Vol. 2',
        'https://getcomics.org/marvel/ultimate-fantastic-four-epic-collection-vol-2/',
    )
    assert not quality._pack_release_matches(
        dict(row, issue_number='61'),
        'ultimate fantastic four 1 60 extras',
        'https://getcomics.org/marvel/ultimate-fantastic-four-1-60-extras/',
    )
    assert not quality._pack_release_matches(
        {'series': 'Loki', 'issue_number': '4', 'year': '2023'},
        'Loki #1-4 (2010-2011)',
        'https://getcomics.org/marvel/loki-1-4-2010-2011/',
    )
    assert not quality._pack_release_matches(
        {'series': 'Criminal', 'issue_number': '5', 'year': '2007'},
        'Criminal 1-10 TPBs (2006-2017)',
        'https://getcomics.org/marvel/criminal-1-10-tpbs-2006-2017/',
    )
    assert quality._pack_release_matches(
        {'series': 'Fantastic Four', 'issue_number': '611', 'year': '2012'},
        'Fantastic Four Vol. 3 1-70, 500-611 + Extras (1998-2012)',
        'https://getcomics.org/marvel/fantastic-four-vol-3-1-70-500-611-extras/',
        'v3',
    )


def test_exact_release_accepts_authoritative_release_year():
    row = {
        'series': 'Batman and Robin', 'issue_number': '3', 'year': '2024'
    }

    assert quality._release_matches(
        row, 'Batman and Robin #3 (2023)', {'2023', '2024'}
    )
    assert not quality._release_matches(
        row, 'Batman and Robin #3 (2009)', {'2023', '2024'}
    )


def test_discovery_uses_release_year_when_cover_year_rolls_over():
    database = Database()
    quality.ensure_schema(database)
    database.action('ALTER TABLE issues ADD COLUMN IssueDate TEXT')
    database.action('ALTER TABLE issues ADD COLUMN ReleaseDate TEXT')
    database.action(
        "INSERT INTO issues(IssueID,ComicID,Location,Status,IssueDate,ReleaseDate) "
        "VALUES('123','10','example.cbz','Downloaded','2024-01-01','2023-11-14')"
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'ComicID': '10',
            'series': 'Batman and Robin', 'issue_number': '3',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'compare_release',
        },
        {'path': '/comics/batman-and-robin-3.cbz'},
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics',"
        "'https://example/batman-and-robin-3-2023/',"
        "'Batman and Robin #3 (2023)',"
        "'batman and robin 3 2023','2023-12-18')"
    )

    result = quality.discover_candidates(database)
    row = database.selectone(
        'SELECT candidate_url,automation_status FROM library_quality'
    ).fetchone()

    assert result['available'] == 1
    assert row['candidate_url'].endswith('batman-and-robin-3-2023/')
    assert row['automation_status'] == 'available'


def test_pack_match_accepts_any_authoritative_issue_year():
    row = {
        'series': 'Example', 'issue_number': '3', 'year': '2024'
    }

    assert quality._pack_release_matches(
        row, 'Example #1-6 (2023)',
        'https://getcomics.org/example/example-1-6-2023/',
        match_years={'2023', '2024'},
    )
    assert quality._pack_release_matches(
        {'series': 'Ultimate X', 'issue_number': '4', 'year': '2011'},
        'Ultimate X Vol. 1 #1-5 (2010)',
        'https://getcomics.org/marvel/ultimate-x-vol-1-1-5-2010/',
        match_years={'2011'}, series_year='2010',
    )
    assert not quality._pack_release_matches(
        {'series': 'Ultimate X', 'issue_number': '4', 'year': '2011'},
        'Ultimate X Vol. 1 #1-5 (2005)',
        'https://getcomics.org/marvel/ultimate-x-vol-1-1-5-2005/',
        match_years={'2011'}, series_year='2010',
    )
    assert not quality._pack_release_matches(
        {'series': 'Fantastic Four', 'issue_number': '611', 'year': '2012'},
        'Fantastic Four Vol. 3 1-70, 500-611 + Extras (1998-2012)',
        'https://getcomics.org/marvel/fantastic-four-vol-3-1-70-500-611-extras/',
        'v2',
    )
    assert quality._pack_release_matches(
        {'series': 'Fantastic Four', 'issue_number': '611', 'year': '2012'},
        'fantastic four vol 3 1 70 500 611 annuals #1998 (2012)',
        'https://getcomics.org/marvel/'
        'fantastic-four-vol-3-1-70-500-611-annuals-1998-2012/',
        'v3',
    )


def test_discovery_uses_series_start_year_for_later_pack_issue():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO comics VALUES('10','/comics/ultimate-x',"
        "'Ultimate X','2010','Print')"
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'ComicID': '10', 'series': 'Ultimate X',
            'issue_number': '4', 'year': '2011', 'present': 1,
            'scan_status': 'ok', 'upgrade_action': 'upgrade_likely',
        },
        {'path': '/comics/ultimate-x-4.cbz'},
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics',"
        "'https://getcomics.org/marvel/ultimate-x-vol-1-1-5-2010/',"
        "'Ultimate X Vol. 1 #1-5 (2010)',"
        "'ultimate x vol 1 1 5 2010','2018-02-23')"
    )

    result = quality.discover_candidates(database)
    row = database.selectone(
        'SELECT candidate_url,automation_status FROM library_quality'
    ).fetchone()

    assert result['available'] == 1
    assert row['candidate_url'].endswith('ultimate-x-vol-1-1-5-2010/')
    assert row['automation_status'] == 'available'


def test_pack_slug_preserves_volume_before_restoring_issue_ranges():
    labels = quality._pack_title_labels(
        'fantastic four vol 3 1 70 500 611 annuals #1998 (2012)',
        'https://getcomics.org/marvel/'
        'fantastic-four-vol-3-1-70-500-611-annuals-1998-2012/',
    )

    assert labels[1] == (
        'fantastic four vol 3 #1–70 #500–611 annuals 1998–2012'
    )


def test_discovery_uses_bounded_pack_when_exact_issue_is_absent():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'ComicID': '10',
            'series': 'Ultimate Fantastic Four', 'issue_number': '42',
            'year': '2006', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_likely',
        },
        {'path': '/comics/uff-42.cbz'},
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics',"
        "'https://getcomics.org/marvel/ultimate-fantastic-four-1-60-extras/',"
        "'ultimate fantastic four 1 60 extras',"
        "'ultimate fantastic four 1 60 extras','2023-03-02')"
    )

    result = quality.discover_candidates(database)
    row = database.selectone(
        'SELECT candidate_url,automation_status FROM library_quality'
    ).fetchone()

    assert result['available'] == 1
    assert row['candidate_url'].endswith('ultimate-fantastic-four-1-60-extras/')
    assert row['automation_status'] == 'available'


def test_discovery_rejects_pack_proven_to_belong_to_another_volume():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info(mainlink TEXT,status TEXT,comicid TEXT,'
        'issueid TEXT,link_type TEXT)'
    )
    database.action(
        "INSERT INTO comics VALUES('old','/comics/wolverine-1988',"
        "'Wolverine','1988','Print')"
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': 'old-1', 'ComicID': 'old', 'series': 'Wolverine',
            'issue_number': '1', 'year': '1988', 'present': 1,
            'scan_status': 'ok', 'upgrade_action': 'upgrade_first',
        },
        {'path': '/comics/wolverine-1988-1.cbz'},
    )
    source_url = (
        'https://getcomics.org/marvel/wolverine-vol-3-1-90-annuals/'
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics',?,"
        "'wolverine vol 3 1 90 annuals',"
        "'wolverine vol 3 1 90 annuals','2019-08-09')",
        [source_url],
    )
    for issueid in ('new-1', 'new-2'):
        database.action(
            "INSERT INTO ddl_info VALUES(?,'Completed','new',?,"
            "'GC-RemoteZip')",
            [source_url, issueid],
        )

    result = quality.discover_candidates(database)
    row = database.selectone(
        'SELECT candidate_url,automation_status FROM library_quality'
    ).fetchone()

    assert quality._trusted_release_page_owners(database) == {
        source_url.rstrip('/'): 'new'
    }
    assert not quality._release_page_spans_multiple_volumes(
        'wolverine vol 3 1 90 annuals', source_url
    )
    assert quality._release_page_spans_multiple_volumes(
        'Example v1 1-10 + v2 1-5',
        'https://getcomics.org/example-v1-1-10-v2-1-5/',
    )
    assert result['available'] == 0
    assert row['candidate_url'] is None
    assert row['automation_status'] == 'not_available'
    database.action(
        "INSERT INTO ddl_info VALUES(?,'Completed','crossover','cross-1',"
        "'GC-RemoteZip')",
        [source_url],
    )
    assert quality._trusted_release_page_owners(database) == {}


def test_queue_upgrade_enables_only_a_matched_quality_pack(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    archive = tmp_path / 'uff-42.cbz'
    archive.write_bytes(b'current archive')
    database.action(
        "INSERT INTO comics VALUES('10',?,'Ultimate Fantastic Four','2004','Print')",
        [str(tmp_path)],
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'ComicID': '10',
            'series': 'Ultimate Fantastic Four', 'issue_number': '42',
            'year': '2006', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_likely',
            'candidate_provider': 'DDL(GetComics)',
            'candidate_title': 'ultimate fantastic four 1 60 extras',
            'candidate_url': (
                'https://getcomics.org/marvel/'
                'ultimate-fantastic-four-1-60-extras/'
            ),
        },
        {'path': str(archive)},
    )
    queued = []
    monkeypatch.setattr(quality.mylar, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(quality, '_rearm_exhausted_getcomics', lambda *a: 0)
    monkeypatch.setattr(
        search_queue, 'enqueue_search', lambda item: queued.append(item) or True
    )

    result = quality.queue_upgrade('123', database)

    assert result['queued'] is True
    assert queued[0]['allow_packs'] is True


def test_queue_upgrade_deep_search_enables_packs_without_catalog_candidate(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    archive = tmp_path / 'extinction-1.cbz'
    archive.write_bytes(b'current archive')
    database.action(
        "INSERT INTO comics VALUES('10',?,'Ultimate Extinction','2006','Print')",
        [str(tmp_path)],
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'ComicID': '10', 'series': 'Ultimate Extinction',
            'issue_number': '1', 'year': '2006', 'present': 1,
            'scan_status': 'ok', 'upgrade_action': 'upgrade_likely',
            'automation_status': 'not_available', 'available_count': 0,
        },
        {'path': str(archive)},
    )
    queued = []
    monkeypatch.setattr(quality.mylar, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(
        search_queue, 'enqueue_search', lambda item: queued.append(item) or True
    )

    result = quality.queue_upgrade('123', database)

    assert result['queued'] is True
    assert queued[0]['allow_packs'] is True
    attempt = database.selectone(
        'SELECT candidate_url,state FROM quality_upgrade_attempts'
    ).fetchone()
    assert tuple(attempt) == (None, 'searching')


def test_queue_upgrade_reuses_safe_completed_pack_extraction(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info(ID TEXT UNIQUE,filename TEXT,mainlink TEXT,'
        'pack INTEGER,status TEXT,updated_date TEXT,issues TEXT,issueid TEXT,'
        'comicid TEXT,series TEXT,year TEXT,site TEXT,link_type TEXT)'
    )
    archive = tmp_path / 'uff-43.cbz'
    archive.write_bytes(b'current archive')
    extraction = tmp_path / 'cache' / 'UFF 1-60 [__old__]'
    extraction.mkdir(parents=True)
    (extraction / 'Ultimate Fantastic Four 043.cbz').write_bytes(b'candidate')
    database.action(
        "INSERT INTO comics VALUES('10',?,'Ultimate Fantastic Four','2004','Print')",
        [str(tmp_path)],
    )
    candidate_url = (
        'https://getcomics.org/marvel/ultimate-fantastic-four-1-60-extras/'
    )
    resolved_url = 'https://getcomics.info/?p=777'
    database.upsert(
        'library_quality',
        {
            'IssueID': '124', 'ComicID': '10',
            'series': 'Ultimate Fantastic Four', 'issue_number': '43',
            'year': '2006', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_likely',
            'candidate_provider': 'DDL(GetComics)',
            'candidate_title': 'ultimate fantastic four 1 60 extras',
            'candidate_url': candidate_url,
        },
        {'path': str(archive)},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        'candidate_resolved_url,candidate_variant,candidate_bytes,'
        'candidate_options_json,baseline_path,created_at,finished_at) '
        "VALUES('old','rejected',?,?,'normal',1234,?,'/comics/old.cbz',?,?)",
        [
            candidate_url, resolved_url,
            '[{"variant":"normal","bytes":1234}]',
            quality._now(), quality._now(),
        ],
    )
    database.action(
        "INSERT INTO ddl_info(ID,filename,mainlink,pack,status,updated_date,issues) "
        "VALUES('ddl-1',?,?,1,'Completed',?,?)",
        [
            extraction.name + '.zip', resolved_url, quality._now(), '#1 - 60'
        ],
    )
    queued = []
    monkeypatch.setattr(quality.mylar, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(tmp_path / 'cache'))
    )
    monkeypatch.setattr(
        quality.mylar, 'PP_QUEUE', SimpleNamespace(put=queued.append)
    )
    monkeypatch.setattr(quality, '_rearm_exhausted_getcomics', lambda *a: 0)
    monkeypatch.setattr(
        search_queue, 'enqueue_search',
        lambda item: pytest.fail('provider search should not run'),
    )

    result = quality.queue_upgrade('124', database)

    assert result['reused_pack'] is True
    assert queued[0]['nzb_folder'] == str(extraction)
    assert queued[0]['nzb_name'] == 'Ultimate Fantastic Four 043.cbz'
    assert queued[0]['issueid'] == '124'
    assert queued[0]['download_info']['provider'] == 'DDL'
    assert queued[0]['download_info']['id'].startswith('quality-cache-')
    assert queued[0]['download_info']['contained_item'] == (
        'Ultimate Fantastic Four 043.cbz'
    )
    attempt = database.selectone(
        "SELECT candidate_variant,candidate_bytes,candidate_options_json "
        "FROM quality_upgrade_attempts WHERE IssueID='124'"
    ).fetchone()
    assert attempt['candidate_variant'] == 'normal'
    assert attempt['candidate_bytes'] == 1234
    assert json.loads(attempt['candidate_options_json'])[0]['variant'] == 'normal'
    cached_row = database.selectone(
        "SELECT * FROM ddl_info WHERE ID LIKE 'quality-cache-%'"
    ).fetchone()
    assert cached_row['issueid'] == '124'
    assert cached_row['comicid'] == '10'
    assert cached_row['filename'] == extraction.name
    assert cached_row['mainlink'] == resolved_url
    assert cached_row['link_type'] == 'GC-CachedPack'


def test_cached_pack_lookup_uses_tmp_filename_and_prefers_issue_manifest(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info(ID TEXT UNIQUE,filename TEXT,tmp_filename TEXT,'
        'mainlink TEXT,link TEXT,pack INTEGER,status TEXT,updated_date TEXT,'
        'issues TEXT,issueid TEXT,comicid TEXT,series TEXT,year TEXT,site TEXT,'
        'link_type TEXT)'
    )
    cache_root = tmp_path / 'cache'
    full = cache_root / 'Example 01-03[__1__]'
    extras = cache_root / 'Example Extras[__2__]'
    full.mkdir(parents=True)
    extras.mkdir(parents=True)
    for issue in (1, 2, 3):
        (full / ('Example #%03d.cbz' % issue)).write_bytes(b'issue')
    for name in ('Example Sketchbook.cbz', 'Example Covers.cbz'):
        (extras / name).write_bytes(b'extra')
    candidate_url = 'https://getcomics.org/example-1-3-extras/'
    resolved_url = candidate_url.rstrip('/')
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_resolved_url,baseline_path,created_at) VALUES("
        "'old','rejected',?,?,'/comics/old.cbz',?)",
        [candidate_url, resolved_url, quality._now()],
    )
    database.action(
        'INSERT INTO ddl_info(ID,filename,tmp_filename,mainlink,link,pack,'
        'status,updated_date,issues) VALUES(?,?,?,?,?,1,?,?,?)',
        [
            'full', 'Example 01-03.zip', full.name + '.zip', resolved_url,
            'https://example/full', 'Completed', '2026-01-01', '#1 - 3',
        ],
    )
    database.action(
        'INSERT INTO ddl_info(ID,filename,tmp_filename,mainlink,link,pack,'
        'status,updated_date,issues) VALUES(?,?,?,?,?,1,?,?,?)',
        [
            'extras', extras.name + '.zip', extras.name + '.zip', resolved_url,
            'https://example/extras', 'Completed', '2026-02-01', '#1 - 3',
        ],
    )
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(cache_root))
    )

    cached = quality._cached_pack_extraction(database, candidate_url, '2')

    assert cached['path'] == str(full)
    assert cached['ddl_id'] == 'full'
    assert cached['archive_count'] == 3
    assert cached['link'] == 'https://example/full'


def test_pack_content_identity_changes_when_same_named_payload_changes(
    tmp_path,
):
    database = Database()
    quality.ensure_schema(database)
    extraction = tmp_path / 'cache' / 'Example 01-02[__1__]'
    extraction.mkdir(parents=True)
    archive = extraction / 'Example 001.cbz'
    archive.write_bytes(b'AAAA')

    first = quality._pack_manifest(extraction, database)
    first_key = quality._pack_cache_key(
        'https://example/release', 'https://example/resolved',
        extraction.name, first['content_key'],
    )
    archive.write_bytes(b'BBBB')
    os.utime(archive, ns=(archive.stat().st_atime_ns, archive.stat().st_mtime_ns + 1))
    second = quality._pack_manifest(extraction, database)
    second_key = quality._pack_cache_key(
        'https://example/release', 'https://example/resolved',
        extraction.name, second['content_key'],
    )

    assert first['content_key'] != second['content_key']
    assert first_key != second_key


def test_pack_filename_identity_normalizes_negative_and_fractional_extras():
    assert quality._pack_filename_identity(
        'Wolverine v2 0-1.cbr'
    ) == {
        'series': 'Wolverine', 'issue_number': '-1', 'year': '',
    }
    assert quality._pack_filename_identity(
        'Wolverine v2 0½.cbr'
    ) == {
        'series': 'Wolverine', 'issue_number': '0.5', 'year': '',
    }


def test_pack_member_negative_fallback_overrides_legacy_zero_parse(
    tmp_path, monkeypatch
):
    root = tmp_path / 'Wolverine Complete[__1__]'
    root.mkdir()
    member = root / 'Wolverine v2 0-1.cbr'
    image = tmp_path / 'negative-page.jpg'
    Image.new('RGB', (1000, 1500), 'white').save(image)
    with zipfile.ZipFile(member, 'w') as archive:
        for index in range(5):
            archive.write(image, '%03d.jpg' % index)
    image.unlink()

    class LegacyParser:
        def listFiles(self):
            return {
                'series_name': 'Wolverine', 'issue_number': '0',
                'issue_year': '', 'issueid': None,
            }

    monkeypatch.setattr(
        mylar.filechecker, 'FileChecker', lambda *args, **kwargs: LegacyParser()
    )

    record = quality._pack_member_record(root, member)

    assert record['series'] == 'Wolverine'
    assert record['issue_number'] == '-1'


def test_wanted_issue_reuses_filesystem_safe_negative_pack_member(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    database.action('ALTER TABLE issues ADD COLUMN Issue_Number TEXT')
    database.action('ALTER TABLE issues ADD COLUMN IssueDate TEXT')
    database.action(
        'CREATE TABLE ddl_info(ID TEXT UNIQUE,series TEXT,year TEXT,'
        'filename TEXT,tmp_filename TEXT,size TEXT,issueid TEXT,comicid TEXT,'
        'link TEXT,status TEXT,remote_filesize TEXT,updated_date TEXT,'
        'mainlink TEXT,issues TEXT,site TEXT,submit_date TEXT,pack INTEGER,'
        'link_type TEXT,contained_item TEXT)'
    )
    database.action(
        'CREATE TABLE snatched(IssueID TEXT,ComicName TEXT,ComicID TEXT,'
        'Issue_Number TEXT,DateAdded TEXT,Status TEXT,Provider TEXT)'
    )
    cache = tmp_path / 'cache'
    pack = cache / 'Wolverine Vol. 2 (001 - 189 + extras)[__51228__]'
    member_dir = pack / 'Wolverine Vol. 2 (001 - 189 + extras)'
    member_dir.mkdir(parents=True)
    member = member_dir / 'Wolverine v2 0-1.cbr'
    image = tmp_path / 'page.jpg'
    Image.new('RGB', (1000, 1500), 'white').save(image)
    with zipfile.ZipFile(member, 'w') as archive:
        for index in range(5):
            archive.write(image, '%03d.jpg' % index)
    image.unlink()
    database.action(
        "INSERT INTO comics VALUES('4250',?,'Wolverine','1988','Print')",
        [str(tmp_path / 'library')],
    )
    database.action(
        'INSERT INTO issues(IssueID,ComicID,Location,Status,Issue_Number,'
        "IssueDate) VALUES('51183','4250',NULL,'Wanted','-1','1997-07-31')"
    )
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(cache))
    )
    queued = []

    claimed = quality.queue_cached_wanted_member(
        '51183', '4250', database, SimpleNamespace(put=queued.append)
    )

    assert claimed['path'] == str(member)
    assert database.selectone(
        "SELECT Status FROM issues WHERE IssueID='51183'"
    ).fetchone()['Status'] == 'Snatched'
    ddl = database.selectone(
        'SELECT status,link_type,contained_item FROM ddl_info'
    ).fetchone()
    assert ddl['status'] == 'Completed'
    assert ddl['link_type'] == 'GC-CachedPack'
    assert ddl['contained_item'].endswith('Wolverine v2 0-1.cbr')
    assert queued[0]['nzb_name'] == member.name
    assert queued[0]['download_info']['id'] == claimed['download_id']


def test_pack_salvage_skips_content_already_in_scanned_library(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    library = tmp_path / 'library'
    library.mkdir()
    canonical = library / 'Example 001.cbz'
    make_cbz(canonical)
    audit = quality.audit_archive(canonical)
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'ComicID': '10', 'present': 1,
            'content_fingerprint': audit['content_fingerprint'],
        },
        {'path': str(canonical)},
    )
    extraction = tmp_path / 'cache' / 'Example Extras[__1__]'
    extraction.mkdir(parents=True)
    duplicate = extraction / 'Example 001 duplicate.cbz'
    duplicate.write_bytes(canonical.read_bytes())
    (extraction / 'notes.txt').write_text('unique notes')
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(
            DDL_LOCATION=str(extraction.parent),
            DESTINATION_DIR=str(library),
        ),
    )
    manifest = quality._pack_manifest(extraction, database)

    salvaged = quality._salvage_pack_leftovers(
        extraction, manifest, database
    )

    target = library / 'Pack Extras' / 'Example Extras'
    assert salvaged['represented'] == 1
    assert not (target / duplicate.name).exists()
    assert (target / 'notes.txt').read_text() == 'unique notes'


def test_startup_pack_recovery_resolves_one_exact_issue_member(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO comics VALUES('10',?,'Example','2024','Print')",
        [str(tmp_path)],
    )
    baseline = tmp_path / 'Example 007.cbz'
    baseline.write_bytes(b'baseline')
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'ComicID': '10', 'series': 'Example',
            'issue_number': '7', 'year': '2024', 'present': 1,
            'scan_status': 'ok', 'upgrade_action': 'upgrade_first',
        },
        {'path': str(baseline)},
    )
    candidate_url = 'https://getcomics.org/example-1-12/'
    cursor = database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        'candidate_resolved_url,baseline_path,created_at) VALUES('
        "'123','snatched',?,?,?,?)",
        [candidate_url, candidate_url.rstrip('/'), str(baseline), quality._now()],
    )
    extraction = tmp_path / 'cache' / 'Example 01-12[__123__]'
    extraction.mkdir(parents=True)
    make_cbz(extraction / 'Example 007 alternate.cbz', issueid='999')
    make_cbz(extraction / 'Example 007 target.cbz', issueid='123')

    recovered = quality.recovered_pack_member(
        extraction, '123', database
    )

    assert recovered['matched'] is True
    assert recovered['archive_count'] == 2
    assert recovered['contained_item'] == 'Example 007 target.cbz'
    assert recovered['nzb_name'] == 'Example 007 target.cbz'
    assert recovered['nzb_folder'] == str(extraction)
    attempt = database.selectone(
        'SELECT candidate_release_key FROM quality_upgrade_attempts WHERE id=?',
        [cursor.lastrowid],
    ).fetchone()
    assert attempt['candidate_release_key'] == recovered['cache_key']


def test_startup_pack_recovery_fails_closed_without_exact_member(tmp_path):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO comics VALUES('10',?,'Example','2024','Print')",
        [str(tmp_path)],
    )
    baseline = tmp_path / 'Example 009.cbz'
    baseline.write_bytes(b'baseline')
    database.upsert(
        'library_quality',
        {
            'IssueID': '456', 'ComicID': '10', 'series': 'Example',
            'issue_number': '9', 'year': '2024', 'present': 1,
            'scan_status': 'ok', 'upgrade_action': 'upgrade_first',
        },
        {'path': str(baseline)},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        'candidate_resolved_url,baseline_path,created_at) VALUES('
        "'456','snatched','https://getcomics.org/example/',"
        "'https://getcomics.org/example',?,?)",
        [str(baseline), quality._now()],
    )
    extraction = tmp_path / 'cache' / 'Example 01-02[__456__]'
    extraction.mkdir(parents=True)
    make_cbz(extraction / 'Example 001.cbz', issueid='1')
    make_cbz(extraction / 'Example 002.cbz', issueid='2')

    recovered = quality.recovered_pack_member(
        extraction, '456', database
    )

    assert recovered['matched'] is False
    assert recovered['archive_count'] == 2
    assert recovered['cache_key']


def test_pruner_deduplicates_regular_packs_without_losing_unique_manifest(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    cache = tmp_path / 'cache'
    library = tmp_path / 'library'
    cache.mkdir()
    library.mkdir()
    first = cache / 'Example 01-02[__1__]'
    second = cache / 'Example 01-02[__2__]'
    first.mkdir()
    second.mkdir()
    for extraction in (first, second):
        (extraction / 'Example 001.cbz').write_bytes(b'same issue')
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(
            DDL_LOCATION=str(cache), DESTINATION_DIR=str(library),
        ),
    )

    assert quality.prune_cached_pack_extractions(database) == 1
    assert sum(path.is_dir() for path in (first, second)) == 1
    assert not (library / 'Pack Extras').exists()


def test_pruner_preserves_explicit_extras_in_library_before_deleting_cache(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    cache = tmp_path / 'cache'
    library = tmp_path / 'library'
    cache.mkdir()
    library.mkdir()
    extractions = [
        cache / 'Example - Extras[__1__]',
        cache / 'Example - Extras[__2__]',
    ]
    for extraction in extractions:
        extraction.mkdir()
        (extraction / 'Example Sketchbook.cbz').write_bytes(b'unique extra')
        old = datetime.datetime.now().timestamp() - 7 * 60 * 60
        os.utime(extraction, (old, old))
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(
            DDL_LOCATION=str(cache), DESTINATION_DIR=str(library),
        ),
    )

    assert quality.prune_cached_pack_extractions(database) == 2
    assert not any(path.exists() for path in extractions)
    preserved = (
        library / 'Pack Extras' / 'Example - Extras'
        / 'Example Sketchbook.cbz'
    )
    assert preserved.read_bytes() == b'unique extra'


def test_pruner_salvages_aged_pack_orphaned_by_mutable_issue_suffix(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info(ID TEXT,filename TEXT,tmp_filename TEXT,'
        'status TEXT,pack INTEGER)'
    )
    database.action(
        "INSERT INTO ddl_info VALUES('old','Example 01-02[__1__]',NULL,"
        "'Completed',1)"
    )
    cache = tmp_path / 'cache'
    library = tmp_path / 'library'
    cache.mkdir()
    library.mkdir()
    extraction = cache / 'Example 01-02[__2__]'
    extraction.mkdir()
    member = extraction / 'Example 002.cbz'
    member.write_bytes(b'unique alternate')
    old = datetime.datetime.now().timestamp() - 7 * 60 * 60
    os.utime(extraction, (old, old))
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(
            DDL_LOCATION=str(cache), DESTINATION_DIR=str(library),
        ),
    )

    assert quality.prune_cached_pack_extractions(database) == 1
    assert not extraction.exists()
    preserved = (
        library / 'Pack Extras' / 'Example 01-02' / member.name
    )
    assert preserved.read_bytes() == b'unique alternate'
    cached = database.selectone(
        'SELECT state,canonical_path FROM quality_pack_cache'
    ).fetchone()
    assert cached['state'] == 'salvaged'
    assert cached['canonical_path'] == str(preserved.parent)


def test_pruner_keeps_recent_or_referenced_pack_orphans(tmp_path, monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info(ID TEXT,filename TEXT,tmp_filename TEXT,'
        'status TEXT,pack INTEGER)'
    )
    cache = tmp_path / 'cache'
    library = tmp_path / 'library'
    cache.mkdir()
    library.mkdir()
    recent = cache / 'Recent 01-02[__2__]'
    referenced = cache / 'Referenced 01-02[__3__]'
    for extraction in (recent, referenced):
        extraction.mkdir()
        (extraction / 'issue.cbz').write_bytes(extraction.name.encode())
    old = datetime.datetime.now().timestamp() - 7 * 60 * 60
    os.utime(referenced, (old, old))
    database.action(
        "INSERT INTO ddl_info VALUES('current',?,NULL,'Completed',1)",
        [referenced.name],
    )
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(
            DDL_LOCATION=str(cache), DESTINATION_DIR=str(library),
        ),
    )

    assert quality.prune_cached_pack_extractions(database) == 0
    assert recent.exists()
    assert referenced.exists()
    assert not (library / 'Pack Extras').exists()


def test_pruner_removes_only_aged_empty_orphan_directory(tmp_path, monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    cache = tmp_path / 'cache'
    library = tmp_path / 'library'
    cache.mkdir()
    library.mkdir()
    old_empty = cache / 'Old Recovery[__1__]'
    recent_empty = cache / 'Recent Recovery[__2__]'
    old_empty.mkdir()
    recent_empty.mkdir()
    old = datetime.datetime.now().timestamp() - 7 * 60 * 60
    os.utime(old_empty, (old, old))
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(
            DDL_LOCATION=str(cache), DESTINATION_DIR=str(library),
        ),
    )

    assert quality.prune_cached_pack_extractions(database) == 1
    assert not old_empty.exists()
    assert recent_empty.exists()


def test_cached_pack_fans_out_without_requeueing_rejected_sibling(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info(ID TEXT UNIQUE,series TEXT,year TEXT,'
        'filename TEXT,tmp_filename TEXT,issueid TEXT,comicid TEXT,link TEXT,'
        'status TEXT,updated_date TEXT,mainlink TEXT,issues TEXT,site TEXT,'
        'pack INTEGER,link_type TEXT)'
    )
    database.action(
        "INSERT INTO comics VALUES('10',?,'Example','2024','Print')",
        [str(tmp_path)],
    )
    candidate_url = 'https://getcomics.org/example-1-4/'
    cache_root = tmp_path / 'cache'
    extraction = cache_root / 'Example 01-04[__old__]'
    extraction.mkdir(parents=True)
    for issue in (1, 2, 3, 4):
        (extraction / ('Example #%03d.cbz' % issue)).write_bytes(b'candidate')
        baseline = tmp_path / ('example-%s.cbz' % issue)
        baseline.write_bytes(('baseline-%s' % issue).encode())
        database.upsert(
            'library_quality',
            {
                'IssueID': str(issue), 'ComicID': '10', 'series': 'Example',
                'issue_number': str(issue), 'year': '2024', 'present': 1,
                'scan_status': 'ok', 'upgrade_action': 'upgrade_first',
                'available_count': 1, 'automation_status': 'available',
                'candidate_provider': 'DDL(GetComics)',
                'candidate_title': 'Example #1 - 4 (2024)',
                'candidate_url': candidate_url,
            },
            {'path': str(baseline)},
        )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        'candidate_resolved_url,candidate_variant,baseline_path,created_at,'
        "finished_at) VALUES('old','rejected',?,?,'normal',"
        "'/comics/old.cbz',?,?)",
        [candidate_url, candidate_url.rstrip('/'), quality._now(), quality._now()],
    )
    database.action(
        'INSERT INTO ddl_info(ID,series,year,filename,tmp_filename,issueid,'
        'comicid,link,status,updated_date,mainlink,issues,site,pack,link_type) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)',
        [
            'source', 'Example #1 - 4', '2024', 'Example 01-04.zip',
            extraction.name + '.zip', '1', '10', 'https://example/full',
            'Completed', quality._now(), candidate_url.rstrip('/'), '#1 - 4',
            'DDL(GetComics)', 'GC-Pixel',
        ],
    )
    manifest = quality._pack_manifest(extraction, database)
    cache_key = quality._pack_cache_key(
        candidate_url, candidate_url.rstrip('/'), extraction.name,
        manifest['content_key'],
    )
    rejected_member = quality._cached_pack_member(
        {'members': manifest['members']},
        {
            'IssueID': '2', 'series': 'Example', 'issue_number': '2',
            'year': '2024',
        },
    )
    rejected_release_key = quality._cached_pack_release_key(
        candidate_url, rejected_member, cache_key
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_release_key,baseline_path,reason,created_at,finished_at) "
        "VALUES('2','rejected',?,?,'/comics/example-2.cbz',"
        "'candidate is not measurably higher resolution',?,?)",
        [
            candidate_url, rejected_release_key,
            quality._now(), quality._now(),
        ],
    )
    queued = []
    monkeypatch.setattr(quality.mylar, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(cache_root))
    )
    monkeypatch.setattr(
        quality.mylar, 'PP_QUEUE', SimpleNamespace(put=queued.append)
    )
    monkeypatch.setattr(quality, '_rearm_exhausted_getcomics', lambda *a: 0)
    monkeypatch.setattr(quality, '_pack_release_matches', lambda *a, **k: True)

    result = quality.queue_upgrade('1', database, batch_limit=4)

    assert result['queued_count'] == 3
    assert len(result['attempt_ids']) == 3
    assert [item['issueid'] for item in queued] == ['1', '3', '4']
    assert len(database.select(
        "SELECT 1 FROM ddl_info WHERE ID LIKE 'quality-cache-%'"
    )) == 3
    assert database.selectone(
        "SELECT issues FROM ddl_info WHERE ID LIKE 'quality-cache-%' LIMIT 1"
    ).fetchone()['issues'] == '#1 - 4'
    database.action(
        "UPDATE quality_upgrade_attempts SET state='completed',finished_at=? "
        'WHERE id=?',
        [quality._now(), result['attempt_id']],
    )
    assert quality._recover_shared_pack_attempts(database) == 0
    assert [row['state'] for row in database.select(
        'SELECT state FROM quality_upgrade_attempts WHERE id IN (?,?) '
        'ORDER BY id', result['attempt_ids'][1:]
    )] == ['snatched', 'snatched']


def test_cached_pack_reuse_rejects_wrong_disjoint_subrange(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info(ID TEXT,filename TEXT,mainlink TEXT,pack INTEGER,'
        'status TEXT,updated_date TEXT,issues TEXT)'
    )
    extraction = tmp_path / 'cache' / 'Fantastic Four 600-611 [__old__]'
    extraction.mkdir(parents=True)
    (extraction / 'Fantastic Four 601.cbz').write_bytes(b'candidate')
    candidate_url = 'https://getcomics.org/marvel/fantastic-four-full-run/'
    resolved_url = 'https://getcomics.info/?p=777'
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_resolved_url,baseline_path,created_at) VALUES("
        "'old','rejected',?,?,'/comics/old.cbz',?)",
        [candidate_url, resolved_url, quality._now()],
    )
    database.action(
        "INSERT INTO ddl_info VALUES('ddl-1',?,?,1,'Completed',?,?)",
        [
            extraction.name + '.zip', resolved_url, quality._now(),
            '#600 - 611',
        ],
    )
    monkeypatch.setattr(
        quality.mylar, 'CONFIG',
        SimpleNamespace(DDL_LOCATION=str(tmp_path / 'cache')),
    )

    assert quality._cached_pack_extraction(
        database, candidate_url, '57'
    ) is None
    assert quality._cached_pack_extraction(
        database, candidate_url, '601'
    )['path'] == str(extraction)


def test_search_matrix_propagates_upgrade_flag(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        search, 'NZB_SEARCH',
        lambda *args, **kwargs: captured.update(kwargs) or {'status': False},
    )
    values = {
        'ComicName': 'Example', 'tmp_IssueNumber': '7', 'ComicYear': '2024',
        'SeriesYear': '2024', 'Publisher': 'Test', 'IssueDate': '2024-01-01',
        'StoreDate': '2024-01-01', 'current_prov': {}, 'send_prov_count': 0,
        'IssDateFix': 'no', 'IssueID': '123', 'UseFuzzy': None,
        'newznab_host': None, 'ComicVersion': None, 'SARC': None,
        'IssueArcID': None, 'RSS': 'yes', 'ComicID': '10', 'issuetitle': None,
        'unaltered_ComicName': None, 'oneoff': False, 'cmloopit': 0,
        'manual': True, 'torznab_host': None, 'digitaldate': '2024-01-01',
        'booktype': 'Print', 'chktpb': 0, 'ignore_booktype': False,
        'allow_packs': True, 'smode': 'want', 'requested_issue_number': '7',
        'upgrade': True,
    }

    search.search_the_matrix(values)

    assert captured['upgrade'] is True
    assert captured['allow_packs'] is True


def test_search_result_shape_is_fail_closed_for_manual_lists():
    assert search_queue._result_found({'status': True}) is True
    assert search_queue._result_found({'status': False}) is False
    assert search_queue._result_found([{'status': True}]) is False
    assert search_queue._result_found(None) is False


def test_download_failure_restores_issue_and_discards_backup(tmp_path, monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    backup = tmp_path / 'backups' / 'quality-upgrades' / '123' / 'old.cbz'
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b'backup')
    monkeypatch.setattr(quality.mylar, 'DATA_DIR', str(tmp_path))
    database.action("INSERT INTO issues VALUES('123','10','old.cbz','Snatched')")
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,baseline_path,backup_path,created_at) VALUES('123','snatched','/comics/old.cbz',?,?)",
        [str(backup), quality._now()],
    )

    assert quality.download_failed('123', 'mirrors exhausted', database)

    assert database.selectone('SELECT Status FROM issues').fetchone()[0] == 'Downloaded'
    assert database.selectone('SELECT state FROM quality_upgrade_attempts').fetchone()[0] == 'download_failed'
    assert not backup.exists()


def test_new_backup_of_old_archive_survives_retention_prune(tmp_path, monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    source = tmp_path / 'old.cbz'
    source.write_bytes(b'original archive')
    old_timestamp = (
        quality.datetime.datetime.now(quality.datetime.timezone.utc)
        - quality.datetime.timedelta(days=90)
    ).timestamp()
    os.utime(source, (old_timestamp, old_timestamp))
    monkeypatch.setattr(quality.mylar, 'DATA_DIR', str(tmp_path))

    backup = Path(quality._backup(source, '123'))

    assert backup.stat().st_mtime > old_timestamp
    assert quality.prune_backups(database) == 0
    assert backup.exists()


def test_retention_prunes_old_local_copy_cleanup_payload(tmp_path, monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    backup = (
        tmp_path / 'backups' / 'quality-copy-cleanup' / 'old-run'
        / 'Example' / 'duplicate.cbz'
    )
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b'verified duplicate')
    old_timestamp = (
        quality.datetime.datetime.now(quality.datetime.timezone.utc)
        - quality.datetime.timedelta(days=90)
    ).timestamp()
    os.utime(backup, (old_timestamp, old_timestamp))
    monkeypatch.setattr(quality.mylar, 'DATA_DIR', str(tmp_path))

    assert quality.prune_backups(database) == 1
    assert not backup.exists()


def test_automatic_candidates_skip_candidate_on_discovery_cooldown():
    database = Database()
    quality.ensure_schema(database)
    common = {
        'present': 1, 'available_count': 1, 'automation_status': 'available',
        'upgrade_action': 'upgrade_first', 'median_short_edge': 800,
        'candidate_provider': 'GetComics',
    }
    database.upsert(
        'library_quality',
        dict(common, IssueID='1', candidate_url='https://example/old', automation_status='cooldown'),
        {'path': '/comics/old.cbz'},
    )
    database.upsert(
        'library_quality',
        dict(common, IssueID='2', candidate_url='https://example/new'),
        {'path': '/comics/new.cbz'},
    )
    rows = quality.automatic_candidates(database, 3)

    assert [row['IssueID'] for row in rows] == ['2']


def test_automatic_candidates_skip_stale_probably_keep_row():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '1', 'present': 1, 'available_count': 1,
            'automation_status': 'available', 'upgrade_action': 'probably_keep',
            'median_short_edge': 2000,
        },
        {'path': '/comics/keeper.cbz'},
    )

    assert quality.automatic_candidates(database, 3) == []


def test_automatic_candidates_include_unsearched_candidate_less_target():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '1', 'present': 1, 'available_count': 0,
            'automation_status': 'not_available',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
        },
        {'path': '/comics/candidate-less.cbz'},
    )

    rows = quality.automatic_candidates(database, 3)

    assert [row['IssueID'] for row in rows] == ['1']


def test_automatic_candidates_cool_down_unscoped_provider_search():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '1', 'present': 1, 'available_count': 0,
            'automation_status': 'not_available',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
        },
        {'path': '/comics/candidate-less.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "baseline_path,reason,created_at,finished_at) VALUES("
        "'1','not_available',NULL,'/comics/candidate-less.cbz',"
        "'provider search exhausted',?,?)",
        [quality._now(), quality._now()],
    )

    assert quality.automatic_candidates(database, 3) == []

    old = (
        quality.datetime.datetime.now(quality.datetime.timezone.utc)
        - quality.datetime.timedelta(hours=25)
    ).isoformat()
    database.action(
        'UPDATE quality_upgrade_attempts SET created_at=?,finished_at=?',
        [old, old],
    )
    assert [row['IssueID'] for row in quality.automatic_candidates(
        database, 3
    )] == ['1']


def test_automatic_candidates_remember_adopted_search_started_unscoped():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '1', 'present': 1, 'available_count': 0,
            'automation_status': 'not_available',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
        },
        {'path': '/comics/candidate-less.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "baseline_path,baseline_json,reason,created_at,finished_at) VALUES("
        "'1','not_available','https://getcomics.org/aggregate/',"
        "'/comics/candidate-less.cbz',?,'provider search exhausted',?,?)",
        [json.dumps({'candidate_url': None}), quality._now(), quality._now()],
    )

    assert quality.automatic_candidates(database, 3) == []


def test_automatic_candidates_cool_down_unscoped_after_scoped_rejection():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '1', 'present': 1, 'available_count': 0,
            'automation_status': 'not_available',
            'upgrade_action': 'compare_release', 'median_short_edge': 1400,
        },
        {'path': '/comics/candidate-less.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "baseline_path,baseline_json,reason,created_at,finished_at) VALUES("
        "'1','rejected','https://getcomics.info/?p=7609',"
        "'/comics/candidate-less.cbz',?,"
        "'candidate is not measurably higher resolution',?,?)",
        [
            json.dumps({'candidate_url': 'https://getcomics.info/?p=7609'}),
            quality._now(), quality._now(),
        ],
    )

    assert quality.automatic_candidates(database, 3) == []


def test_automatic_candidates_serialize_candidate_less_series():
    database = Database()
    quality.ensure_schema(database)
    for issueid, comicid in (('1', 'series-a'), ('2', 'series-a'), ('3', 'series-b')):
        database.upsert(
            'library_quality',
            {
                'IssueID': issueid, 'ComicID': comicid, 'present': 1,
                'available_count': 0, 'automation_status': 'not_available',
                'upgrade_action': 'upgrade_likely',
                'median_short_edge': 800,
            },
            {'path': '/comics/%s.cbz' % issueid},
        )

    rows = quality.automatic_candidates(database, 3)

    assert [row['IssueID'] for row in rows] == ['1', '3']


def test_verified_pack_is_shared_only_with_covered_series_targets():
    database = Database()
    quality.ensure_schema(database)
    for issueid, number in (('7', '7'), ('8', '8'), ('14', '14')):
        database.upsert(
            'library_quality',
            {
                'IssueID': issueid, 'ComicID': '10', 'issue_number': number,
                'present': 1, 'available_count': 0,
                'automation_status': 'not_available',
                'upgrade_action': 'upgrade_likely',
            },
            {'path': '/comics/%s.cbz' % issueid},
        )

    shared = quality.record_pack_candidate_siblings(
        '7', 'https://getcomics.info/?p=49819',
        'The Ultimates #1 - 13 (2002-2004)', 1, 13, database,
    )

    rows = {
        row['IssueID']: row for row in database.select(
            'SELECT IssueID,candidate_url,candidate_title,available_count,'
            'automation_status FROM library_quality'
        )
    }
    assert shared == 1
    assert rows['7']['candidate_url'] == 'https://getcomics.info/?p=49819'
    assert rows['7']['automation_status'] == 'not_available'
    assert rows['8']['automation_status'] == 'available'
    assert rows['8']['available_count'] == 1
    assert rows['8']['candidate_title'] == 'The Ultimates #1 - 13 (2002-2004)'
    assert rows['14']['candidate_url'] is None


def test_completed_pack_defers_duplicate_active_attempt(tmp_path, monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    monkeypatch.setattr(quality.mylar, 'DATA_DIR', str(tmp_path))
    database.action(
        'CREATE TABLE ddl_info(ID TEXT,mainlink TEXT,pack INTEGER,status TEXT)'
    )
    candidate_url = 'https://getcomics.info/?p=49819'
    database.action(
        "INSERT INTO ddl_info VALUES('pack',?,1,'Completed')",
        [candidate_url],
    )
    backup = (
        tmp_path / 'backups' / 'quality-upgrades' / '8' /
        'sibling-backup.cbz'
    )
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b'baseline')
    database.action(
        "INSERT INTO issues VALUES('8','10','issue-8.cbz','Snatched')"
    )
    database.action(
        "INSERT INTO library_quality(path,IssueID,ComicID,present,"
        "automation_status) VALUES('/comics/8.cbz','8','10',1,'snatched')"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_resolved_url,baseline_path,created_at,finished_at) VALUES("
        "'11','completed',?,?,'/comics/11.cbz',?,?)",
        [
            candidate_url, candidate_url,
            '2026-08-20T00:30:00+00:00',
            '2026-08-20T01:00:00+00:00',
        ],
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "baseline_path,backup_path,created_at) VALUES("
        "'8','snatched',?,'/comics/8.cbz',?,?)",
        [
            candidate_url, str(backup),
            '2026-08-20T00:00:00+00:00',
        ],
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "baseline_path,created_at) VALUES("
        "'9','snatched',?,'/comics/9.cbz',?)",
        [candidate_url, '2026-08-20T02:00:00+00:00'],
    )

    assert quality._recover_shared_pack_attempts(database) == 1

    attempt = database.selectone(
        "SELECT state,reason FROM quality_upgrade_attempts WHERE IssueID='8'"
    ).fetchone()
    assert attempt['state'] == 'deferred'
    assert 'completed shared pack cache' in attempt['reason']
    assert database.selectone(
        "SELECT Status FROM issues WHERE IssueID='8'"
    ).fetchone()['Status'] == 'Downloaded'
    assert database.selectone(
        "SELECT automation_status FROM library_quality WHERE IssueID='8'"
    ).fetchone()['automation_status'] == 'available'
    assert not backup.exists()
    assert database.selectone(
        "SELECT state FROM quality_upgrade_attempts WHERE IssueID='9'"
    ).fetchone()['state'] == 'snatched'


def test_cached_pack_bypasses_recent_candidate_failure(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://getcomics.info/?p=49819'
    database.upsert(
        'library_quality',
        {
            'IssueID': '8', 'ComicID': '10', 'issue_number': '8',
            'present': 1, 'available_count': 1,
            'automation_status': 'download_failed',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
            'candidate_url': candidate_url,
        },
        {'path': '/comics/8.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "baseline_path,reason,created_at,finished_at) VALUES("
        "'8','download_failed',?,'/comics/8.cbz','mirrors failed',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    monkeypatch.setattr(
        quality, '_cached_pack_extraction', lambda *args: {'path': '/cache/pack'}
    )

    assert [row['IssueID'] for row in quality.automatic_candidates(
        database, 3
    )] == ['8']


def test_cached_pack_does_not_bypass_measured_rejection(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://getcomics.info/?p=49819'
    database.upsert(
        'library_quality',
        {
            'IssueID': '8', 'ComicID': '10', 'issue_number': '8',
            'present': 1, 'available_count': 1,
            'automation_status': 'rejected',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
            'candidate_url': candidate_url,
        },
        {'path': '/comics/8.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,baseline_path,reason,created_at,finished_at) VALUES("
        "'8','rejected',?,'normal','/comics/8.cbz',"
        "'candidate is not measurably higher resolution',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    monkeypatch.setattr(
        quality, '_cached_pack_extraction', lambda *args: {'path': '/cache/pack'}
    )

    assert quality.automatic_candidates(database, 3) == []


def test_ambiguous_cached_members_do_not_bypass_measured_rejection(
    monkeypatch,
):
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://getcomics.info/?p=49819'
    database.upsert(
        'library_quality',
        {
            'IssueID': '8', 'ComicID': '10', 'series': 'Example',
            'issue_number': '8', 'year': '2024', 'present': 1,
            'available_count': 1, 'automation_status': 'rejected',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
            'candidate_url': candidate_url,
        },
        {'path': '/comics/8.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_options_json,baseline_path,reason,created_at,finished_at) "
        "VALUES('8','rejected',?,'[]','/comics/8.cbz',"
        "'candidate is not measurably higher resolution',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    members = [
        {
            'is_archive': True, 'series': 'Example', 'issue_number': '8',
            'year': '2024', 'content_fingerprint': fingerprint,
            'payload_key': fingerprint,
        }
        for fingerprint in ('standard-cover', 'variant-cover')
    ]
    monkeypatch.setattr(
        quality, '_cached_pack_extraction',
        lambda *args: {
            'path': '/cache/changed-pack', 'cache_key': 'new-full-pack-key',
            'members': members,
        },
    )

    assert quality.automatic_candidates(database, 3) == []


def test_same_cached_manifest_does_not_repeat_pre_variant_rejection(
    monkeypatch,
):
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://getcomics.info/?p=49819'
    database.upsert(
        'library_quality',
        {
            'IssueID': '8', 'ComicID': '10', 'issue_number': '8',
            'present': 1, 'available_count': 1,
            'automation_status': 'rejected',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
            'candidate_url': candidate_url,
        },
        {'path': '/comics/8.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_release_key,baseline_path,reason,created_at,finished_at) "
        "VALUES('8','rejected',?,'full-pack-cache','/comics/8.cbz',"
        "'candidate is not measurably higher resolution',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    monkeypatch.setattr(
        quality, '_cached_pack_extraction',
        lambda *args: {
            'path': '/cache/full-pack', 'cache_key': 'full-pack-cache'
        },
    )

    assert quality.automatic_candidates(database, 3) == []


def test_new_cached_manifest_bypasses_old_measured_rejection(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://getcomics.info/?p=49819'
    database.upsert(
        'library_quality',
        {
            'IssueID': '8', 'ComicID': '10', 'issue_number': '8',
            'present': 1, 'available_count': 1,
            'automation_status': 'rejected',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
            'candidate_url': candidate_url,
        },
        {'path': '/comics/8.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_release_key,baseline_path,reason,created_at,finished_at) "
        "VALUES('8','rejected',?,'old-extras-cache','/comics/8.cbz',"
        "'candidate is not measurably higher resolution',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    monkeypatch.setattr(
        quality, '_cached_pack_extraction',
        lambda *args: {
            'path': '/cache/full-pack', 'cache_key': 'new-full-pack-cache'
        },
    )

    assert [row['IssueID'] for row in quality.automatic_candidates(
        database, 3
    )] == ['8']


def test_mutated_pack_keeps_rejected_member_on_cooldown(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://getcomics.info/?p=49819'
    database.upsert(
        'library_quality',
        {
            'IssueID': '8', 'ComicID': '10', 'series': 'Example',
            'issue_number': '8', 'year': '2024', 'present': 1,
            'available_count': 1, 'automation_status': 'rejected',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
            'candidate_url': candidate_url,
        },
        {'path': '/comics/8.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        'candidate_release_key,candidate_json,baseline_path,reason,created_at,'
        "finished_at) VALUES('8','rejected',?,?,?,'/comics/8.cbz',"
        "'candidate is not measurably higher resolution',?,?)",
        [
            candidate_url, 'old-full-pack-key',
            json.dumps({'content_fingerprint': 'stable-pages'}),
            quality._now(), quality._now(),
        ],
    )
    member = {
        'is_archive': True, 'series': 'Example', 'issue_number': '8',
        'year': '2024', 'content_fingerprint': 'stable-pages',
        'payload_key': 'stable-payload',
    }
    monkeypatch.setattr(
        quality, '_cached_pack_extraction',
        lambda *args: {
            'path': '/cache/changed-pack', 'cache_key': 'new-full-pack-key',
            'members': [member],
        },
    )

    assert quality._cached_pack_release_key(
        candidate_url, member, 'old-full-pack-key'
    ) == quality._cached_pack_release_key(
        candidate_url, member, 'new-full-pack-key'
    )
    assert quality.automatic_candidates(database, 3) == []


def test_cached_pack_does_not_repeat_missing_member_failure(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://getcomics.org/aggregate/'
    database.upsert(
        'library_quality',
        {
            'IssueID': '8', 'ComicID': '10', 'issue_number': '8',
            'present': 1, 'available_count': 1,
            'automation_status': 'download_failed',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
            'candidate_url': candidate_url,
        },
        {'path': '/comics/8.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,candidate_release_key,baseline_path,reason,created_at,"
        "finished_at) VALUES("
        "'8','download_failed',?,'normal','bad-cache','/comics/8.cbz',"
        "'post-processing found no matching issue in the downloaded archive',"
        "?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    monkeypatch.setattr(
        quality, '_cached_pack_extraction',
        lambda *args: {'path': '/cache/pack', 'cache_key': 'bad-cache'},
    )

    assert quality.automatic_candidates(database, 3) == []


def test_downloaded_pack_mismatch_records_content_identity_before_refill(
    tmp_path, monkeypatch
):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info(ID TEXT UNIQUE,filename TEXT,tmp_filename TEXT,'
        'mainlink TEXT,link TEXT,pack INTEGER,status TEXT,updated_date TEXT,'
        'issues TEXT,issueid TEXT,comicid TEXT)'
    )
    candidate_url = 'https://getcomics.org/expected-1-12/'
    baseline = tmp_path / 'expected-8.cbz'
    baseline.write_bytes(b'baseline')
    database.upsert(
        'library_quality',
        {
            'IssueID': '8', 'ComicID': '10', 'series': 'Expected',
            'issue_number': '8', 'present': 1, 'available_count': 1,
            'automation_status': 'available',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
            'candidate_url': candidate_url,
        },
        {'path': str(baseline)},
    )
    cursor = database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        'candidate_resolved_url,baseline_path,created_at) VALUES('
        "'8','snatched',?,?,?,?)",
        [candidate_url, candidate_url.rstrip('/'), str(baseline), quality._now()],
    )
    cache = tmp_path / 'cache'
    extraction = cache / 'Wrong Series 01-12[__8__]'
    extraction.mkdir(parents=True)
    make_cbz(extraction / 'Wrong Series 001.cbz', issueid='1')
    database.action(
        'INSERT INTO ddl_info VALUES(?,?,?,?,?,1,?,?,?,?,?)',
        [
            'download', extraction.name + '.zip', extraction.name + '.zip',
            candidate_url.rstrip('/'), 'https://example/download',
            'Completed', quality._now(), '#1 - 12', '8', '10',
        ],
    )
    monkeypatch.setattr(
        quality.mylar, 'CONFIG', SimpleNamespace(DDL_LOCATION=str(cache))
    )

    assert quality.download_failed(
        '8',
        'post-processing found no matching issue in the downloaded archive',
        database,
        pack_path=str(extraction),
    )

    attempt = database.selectone(
        'SELECT candidate_release_key,state FROM quality_upgrade_attempts '
        'WHERE id=?', [cursor.lastrowid],
    ).fetchone()
    cached = quality._cached_pack_extraction(database, candidate_url, '8')
    assert attempt['candidate_release_key'] == cached['cache_key']
    assert attempt['state'] == 'download_failed'
    assert quality.automatic_candidates(database, 3) == []


def test_cached_pack_does_not_repeat_advertised_missing_member_failure(
    monkeypatch,
):
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://getcomics.org/aggregate/'
    database.upsert(
        'library_quality',
        {
            'IssueID': '8', 'ComicID': '10', 'issue_number': '8',
            'present': 1, 'available_count': 1,
            'automation_status': 'paths_advertised',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
            'candidate_url': candidate_url,
        },
        {'path': '/comics/8.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,candidate_release_key,baseline_path,reason,created_at,"
        "finished_at) VALUES("
        "'8','paths_advertised',?,'normal','bad-cache','/comics/8.cbz',"
        "'post-processing found no matching issue in the downloaded archive; "
        "another GetComics path remains advertised but unverified',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    monkeypatch.setattr(
        quality, '_cached_pack_extraction',
        lambda *args: {'path': '/cache/pack', 'cache_key': 'bad-cache'},
    )

    assert quality.automatic_candidates(database, 3) == []


def test_new_cached_manifest_bypasses_old_missing_member_failure(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://getcomics.org/aggregate/'
    database.upsert(
        'library_quality',
        {
            'IssueID': '8', 'ComicID': '10', 'issue_number': '8',
            'present': 1, 'available_count': 1,
            'automation_status': 'paths_advertised',
            'upgrade_action': 'upgrade_likely', 'median_short_edge': 800,
            'candidate_url': candidate_url,
        },
        {'path': '/comics/8.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_release_key,baseline_path,reason,created_at,finished_at) "
        "VALUES('8','paths_advertised',?,'old-extras','/comics/8.cbz',"
        "'post-processing found no matching issue in the downloaded archive',"
        '?,?)',
        [candidate_url, quality._now(), quality._now()],
    )
    monkeypatch.setattr(
        quality, '_cached_pack_extraction',
        lambda *args: {'path': '/cache/full-pack', 'cache_key': 'new-full-pack'},
    )

    assert [row['IssueID'] for row in quality.automatic_candidates(
        database, 3
    )] == ['8']


def test_non_issue_pack_suppression_applies_to_sibling_release_section():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info(ID TEXT UNIQUE,issueid TEXT,status TEXT,'
        'mainlink TEXT,link TEXT)'
    )
    candidate_url = 'https://getcomics.org/example-extras/'
    extra_a = 'https://example/extras-a'
    extra_b = 'https://example/extras-b'
    legacy_same = 'https://example/legacy-same-size'
    legacy_other = 'https://example/legacy-other-size'
    full = 'https://example/full'
    cursor = database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_resolved_url,baseline_path,created_at) VALUES("
        "'1','snatched',?,?,'/comics/1.cbz',?)",
        [candidate_url, candidate_url.rstrip('/'), quality._now()],
    )
    database.action(
        'INSERT INTO ddl_info VALUES(?,?,?,?,?)',
        [
            'quality-cache-%s' % cursor.lastrowid, '1', 'Completed',
            candidate_url.rstrip('/'), extra_a,
        ],
    )
    for issueid, wrapper in (('1', extra_a), ('2', extra_b)):
        quality.record_candidate_paths(
            issueid, candidate_url,
            [{
                'wrapper_url': wrapper, 'release_section': 'extras',
                'native_supported': True, 'availability_state': 'live',
                'link_type': 'GC-Pixel', 'size': '100 MB',
            }],
            database,
        )
    quality.record_candidate_paths(
        '3', candidate_url,
        [{
            'wrapper_url': legacy_same, 'release_section': None,
            'native_supported': True, 'availability_state': 'live',
            'link_type': 'GC-Mirror', 'size': '100 MB',
        }, {
            'wrapper_url': legacy_other, 'release_section': None,
            'native_supported': True, 'availability_state': 'live',
            'link_type': 'GC-Mirror', 'size': '200 MB',
        }],
        database,
    )
    quality.record_candidate_paths(
        '2', candidate_url,
        [{
            'wrapper_url': full, 'release_section': 'issues',
            'native_supported': True, 'availability_state': 'live',
            'link_type': 'GC-Pixel',
        }],
        database,
    )

    assert quality.download_failed(
        '1', 'post-processing found no matching issue', database,
        reject_pack_content=True,
    )

    states = {
        row['wrapper_url']: row['download_state']
        for row in database.select(
            'SELECT wrapper_url,download_state FROM quality_candidate_paths'
        )
    }
    assert states[extra_a] == 'content_mismatch'
    assert states[extra_b] == 'content_mismatch'
    assert states[legacy_same] == 'content_mismatch'
    assert states[legacy_other] == 'untried'
    assert states[full] == 'untried'
    assert quality.candidate_path_rejected(candidate_url, extra_b, database)
    assert not quality.candidate_path_rejected(candidate_url, full, database)


def test_non_issue_pack_suppression_rotates_legacy_same_size_wrappers():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info(ID TEXT UNIQUE,issueid TEXT,status TEXT,'
        'mainlink TEXT,link TEXT)'
    )
    candidate_url = 'https://getcomics.org/legacy-pack/'
    selected = 'https://example/legacy-selected'
    sibling = 'https://example/legacy-sibling'
    different = 'https://example/legacy-different'
    cursor = database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_resolved_url,baseline_path,created_at) VALUES("
        "'1','snatched',?,?,'/comics/1.cbz',?)",
        [candidate_url, candidate_url.rstrip('/'), quality._now()],
    )
    database.action(
        'INSERT INTO ddl_info VALUES(?,?,?,?,?)',
        [
            'quality-cache-%s' % cursor.lastrowid, '1', 'Completed',
            candidate_url.rstrip('/'), selected,
        ],
    )
    quality.record_candidate_paths(
        '1', candidate_url,
        [
            {
                'wrapper_url': selected, 'size': '396 MB',
                'native_supported': True, 'availability_state': 'live',
            },
            {
                'wrapper_url': sibling, 'size': '396 MB',
                'native_supported': True, 'availability_state': 'live',
            },
            {
                'wrapper_url': different, 'size': '400 MB',
                'native_supported': True, 'availability_state': 'live',
            },
        ],
        database,
    )

    assert quality.download_failed(
        '1', 'post-processing found no matching issue', database,
        reject_pack_content=True,
    )

    states = {
        row['wrapper_url']: row['download_state']
        for row in database.select(
            'SELECT wrapper_url,download_state FROM quality_candidate_paths'
        )
    }
    assert states[selected] == 'content_mismatch'
    assert states[sibling] == 'content_mismatch'
    assert states[different] == 'untried'

    rotated = 'https://example/legacy-rotated-after-rejection'
    distinct_section = 'https://example/modern-distinct-section'
    quality.record_candidate_paths(
        '2', candidate_url,
        [
            {
                'wrapper_url': rotated, 'size': '396 MB',
                'native_supported': True, 'availability_state': 'live',
            },
            {
                'wrapper_url': distinct_section, 'size': '396 MB',
                'release_section': 'verified-issues',
                'native_supported': True, 'availability_state': 'live',
            },
        ],
        database,
    )
    states = {
        row['wrapper_url']: row['download_state']
        for row in database.select(
            'SELECT wrapper_url,download_state FROM quality_candidate_paths'
        )
    }
    assert states[rotated] == 'content_mismatch'
    assert states[distinct_section] == 'untried'
    assert quality.candidate_path_rejected(
        candidate_url, rotated, database
    )
    assert not quality.candidate_path_rejected(
        candidate_url, distinct_section, database
    )


def test_discovery_clears_inactive_and_storyarc_candidate_metadata():
    database = Database()
    quality.ensure_schema(database)
    for path, action in (
        ('/comics/keeper.cbz', 'probably_keep'),
        ('/comics/StoryArcs/Event/001-example.cbz', 'compare_release'),
    ):
        database.upsert(
            'library_quality',
            {
                'IssueID': path, 'present': 1, 'scan_status': 'ok',
                'upgrade_action': action, 'available_count': 1,
                'candidate_url': 'https://getcomics.org/stale/',
                'candidate_provider': 'DDL(GetComics)',
                'automation_status': 'available',
            },
            {'path': path},
        )

    quality.discover_candidates(database)

    keeper = database.selectone(
        "SELECT candidate_url,available_count,automation_status "
        "FROM library_quality WHERE path='/comics/keeper.cbz'"
    ).fetchone()
    storyarc = database.selectone(
        "SELECT candidate_url,available_count,automation_status "
        "FROM library_quality WHERE path LIKE '%/StoryArcs/%'"
    ).fetchone()
    assert tuple(keeper) == (None, 0, 'probably_keep')
    assert tuple(storyarc) == (None, 0, 'story_arc_copy')


def test_automatic_candidates_deduplicate_issue_and_ignore_storyarc_copy():
    database = Database()
    quality.ensure_schema(database)
    common = {
        'IssueID': '123', 'present': 1, 'available_count': 1,
        'automation_status': 'available', 'upgrade_action': 'compare_release',
        'median_short_edge': 1248,
    }
    database.upsert(
        'library_quality', common,
        {'path': '/comics/Example/Example 1.cbz'},
    )
    database.upsert(
        'library_quality', common,
        {'path': '/comics/StoryArcs/Example/001-Example 1.cbz'},
    )

    rows = quality.automatic_candidates(database, 3)

    assert [row['IssueID'] for row in rows] == ['123']


def test_discovery_skips_storyarc_duplicate_of_tracked_issue():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics','https://example/release',"
        "'Example #1 (2024)','example 1 2024','2024-01-01')"
    )
    for path in (
        '/comics/Example/Example 1.cbz',
        '/comics/StoryArcs/Example/001-Example 1.cbz',
    ):
        database.upsert(
            'library_quality',
            {
                'IssueID': '123', 'series': 'Example', 'issue_number': '1',
                'year': '2024', 'present': 1, 'scan_status': 'ok',
                'upgrade_action': 'compare_release',
            },
            {'path': path},
        )

    result = quality.discover_candidates(database)

    assert result['checked'] == 1
    assert result['available'] == 1
    storyarc = database.selectone(
        "SELECT automation_status,available_count FROM library_quality "
        "WHERE path LIKE '%/StoryArcs/%'"
    ).fetchone()
    assert tuple(storyarc) == ('story_arc_copy', 0)


def test_discovery_cools_down_rolled_back_release():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '7',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first',
        },
        {'path': '/comics/example.cbz'},
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics','https://example/release',"
        "'Example #7 (2024)','example 7 2024','2024-03-01')"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,baseline_path,created_at,finished_at) VALUES("
        "'123','rolled_back','https://example/release','normal',"
        "'/comics/example.cbz',?,?)",
        [quality._now(), quality._now()],
    )
    quality.record_candidate_paths(
        '123', 'https://example/release', [{
            'variant': 'HD-Digital', 'host': 'pixeldrain',
            'link_type': 'GC-Pixel', 'wrapper_url': 'https://gc/pixel',
            'native_supported': True, 'availability_state': 'advertised',
        }], database,
    )

    result = quality.discover_candidates(database)

    row = database.selectone(
        'SELECT automation_status FROM library_quality'
    ).fetchone()
    assert result['available'] == 0
    assert row['automation_status'] == 'cooldown'


def test_discovery_uses_metadata_complete_copy_for_duplicate_issueid():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics','https://example/wrong',"
        "'Example #1 (2025)','example 1 2025','2025-01-01')"
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics','https://example/right',"
        "'Example #1 (2024)','example 1 2024','2024-01-01')"
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '1',
            'year': '', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'compare_release', 'scanned_at': quality._now(),
        },
        {'path': '/comics/Example/Example #1.cbz'},
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '1',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'compare_release', 'scanned_at': quality._now(),
        },
        {'path': '/comics/Example/Example 1 (2024).cbz'},
    )

    result = quality.discover_candidates(database)

    assert result['checked'] == 1
    assert result['available'] == 1
    row = database.selectone(
        "SELECT candidate_url FROM library_quality WHERE year='2024'"
    ).fetchone()
    assert row['candidate_url'] == 'https://example/right'
    duplicate = database.selectone(
        "SELECT candidate_url,automation_status FROM library_quality WHERE year=''"
    ).fetchone()
    assert duplicate['candidate_url'] == 'https://example/right'
    assert duplicate['automation_status'] == 'available'


def test_discovery_routes_low_duplicate_to_better_local_copy():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics','https://example/wrong',"
        "'Example #1 (2025)','example 1 2025','2025-01-01')"
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '1',
            'year': '', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'compare_release', 'median_short_edge': 1280,
            'ownership_status': 'alternate_copy',
            'local_comparison': 'local_inferior',
        },
        {'path': '/comics/Example/Example #1.cbz'},
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '1',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'probably_keep', 'median_short_edge': 1920,
            'ownership_status': 'tracked_primary',
            'local_comparison': 'canonical',
        },
        {'path': '/comics/Example/Example 1 (2024).cbz'},
    )

    result = quality.discover_candidates(database)

    assert result['checked'] == 0
    assert result['available'] == 0
    rows = database.select(
        'SELECT automation_status,available_count FROM library_quality'
    )
    assert {(row['automation_status'], row['available_count']) for row in rows} == {
        ('local_inferior', 0), ('probably_keep', 0),
    }


def test_discovery_rotates_to_another_release_during_variant_cooldown():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '7',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first',
        },
        {'path': '/comics/example.cbz'},
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics','https://example/new','Example #7 (2024)','example 7 2024','2024-03-02')"
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics','https://example/older','Example #7 (2024)','example 7 2024','2024-03-01')"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,candidate_variant,baseline_path,created_at,finished_at) VALUES('123','rejected','https://example/new','HD-Digital','/comics/example.cbz',?,?)",
        [quality._now(), quality._now()],
    )

    result = quality.discover_candidates(database)
    row = database.selectone(
        'SELECT candidate_url,available_count,automation_status FROM library_quality'
    ).fetchone()

    assert result['available'] == 1
    assert row['candidate_url'] == 'https://example/older'
    assert row['available_count'] == 2
    assert row['automation_status'] == 'available'


def test_discovery_falls_back_to_pack_after_exact_release_is_exhausted():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'ALTER TABLE comics ADD COLUMN ComicVersion TEXT'
    )
    database.action(
        "INSERT INTO comics VALUES('10','/comics','Example','2024','Print','v1')"
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'ComicID': '10', 'series': 'Example',
            'issue_number': '7', 'year': '2024', 'present': 1,
            'scan_status': 'ok', 'upgrade_action': 'upgrade_first',
        },
        {'path': '/comics/example.cbz'},
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics',"
        "'https://example/exact','Example #7 (2024)',"
        "'example 7 2024','2024-03-02')"
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics',"
        "'https://example/example-1-10/','Example #1-10 (2024)',"
        "'example 1 10 2024','2024-03-01')"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,baseline_path,reason,created_at,finished_at) VALUES("
        "'123','rejected','https://example/exact','HD-Digital',"
        "'/comics/example.cbz','candidate is not measurably higher resolution',"
        "?,?)",
        [quality._now(), quality._now()],
    )

    result = quality.discover_candidates(database)
    row = database.selectone(
        'SELECT candidate_url,available_count,automation_status '
        'FROM library_quality'
    ).fetchone()

    assert result['available'] == 1
    assert row['candidate_url'] == 'https://example/example-1-10/'
    assert row['available_count'] == 2
    assert row['automation_status'] == 'available'


def test_measured_non_upgrade_uses_monthly_retry_window():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '7',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first',
        },
        {'path': '/comics/example.cbz'},
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics',"
        "'https://example/release','Example #7 (2024)',"
        "'example 7 2024','2024-03-01')"
    )
    finished = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(days=2)
    ).isoformat()
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,baseline_path,reason,created_at,finished_at) "
        "VALUES('123','rejected','https://example/release','normal',"
        "'/comics/example.cbz','candidate is not measurably higher resolution',"
        "?,?)", [finished, finished],
    )

    result = quality.discover_candidates(database)
    row = database.selectone(
        'SELECT candidate_url,automation_status FROM library_quality'
    ).fetchone()

    assert result['available'] == 0
    assert row['candidate_url'] == 'https://example/release'
    assert row['automation_status'] == 'cooldown'


def test_new_native_terabox_path_bypasses_fresh_download_failure():
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://example/release/'
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '7',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first', 'available_count': 1,
            'candidate_url': candidate_url.rstrip('/'),
        },
        {'path': '/comics/example.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,baseline_path,reason,created_at,finished_at) "
        "VALUES('123','download_failed',?,'HD-Digital',"
        "'/comics/example.cbz','all download mirrors failed',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    quality.record_candidate_paths('123', candidate_url, [{
        'variant': 'HD-Digital', 'host': 'terabox',
        'link_type': 'GC-Terabox', 'wrapper_url': 'https://gc/tera',
        'native_supported': True, 'availability_state': 'live',
    }], database)

    assert [row['IssueID'] for row in quality.automatic_candidates(
        database, 10
    )] == ['123']


def test_stale_untried_terabox_sibling_does_not_loop_failed_release():
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://example/release/'
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '7',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first', 'available_count': 1,
            'candidate_url': candidate_url.rstrip('/'),
        },
        {'path': '/comics/example.cbz'},
    )
    quality.record_candidate_paths('123', candidate_url, [{
        'variant': 'HD-Digital', 'host': 'terabox',
        'link_type': 'GC-Terabox', 'wrapper_url': 'https://gc/old-tera',
        'native_supported': True, 'availability_state': 'live',
    }], database)
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,baseline_path,reason,created_at,finished_at) "
        "VALUES('123','paths_available',?,'HD-Digital',"
        "'/comics/example.cbz','all download mirrors failed',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )

    assert quality.automatic_candidates(database, 10) == []


def test_fresh_path_probe_rearms_legacy_available_outcome(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://example/release/'
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '7',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first', 'available_count': 1,
            'candidate_url': candidate_url.rstrip('/'),
            'automation_status': 'cooldown',
        },
        {'path': '/comics/example.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,baseline_path,reason,created_at,finished_at) "
        "VALUES('123','available',?,'normal','/comics/example.cbz',"
        "'provider search exhausted but a GetComics path remains available',"
        "?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    monkeypatch.setattr(
        quality, '_now',
        lambda: '2099-01-01T00:00:00+00:00',
    )
    quality.record_candidate_paths('123', candidate_url, [{
        'variant': 'normal', 'host': 'terabox',
        'link_type': 'GC-Terabox', 'wrapper_url': 'https://gc/new-tera',
        'native_supported': True, 'availability_state': 'live',
    }], database)

    assert [row['IssueID'] for row in quality.automatic_candidates(
        database, 10
    )] == ['123']


def test_measured_rejection_does_not_bypass_via_untried_terabox():
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://example/release'
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '7',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first', 'available_count': 1,
            'candidate_url': candidate_url, 'automation_status': 'cooldown',
        },
        {'path': '/comics/example.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,baseline_path,reason,created_at,finished_at) "
        "VALUES('123','rejected',?,'normal','/comics/example.cbz',"
        "'candidate is not measurably higher resolution',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    quality.record_candidate_paths('123', candidate_url, [{
        'variant': 'normal', 'host': 'terabox',
        'link_type': 'GC-Terabox', 'wrapper_url': 'https://gc/tera',
        'native_supported': True, 'availability_state': 'live',
    }], database)

    assert quality.automatic_candidates(database, 10) == []


def test_automatic_candidates_excludes_known_upscaled_only_release():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'compare_release', 'available_count': 1,
            'candidate_url': 'https://example/upscaled',
            'candidate_variant': 'HD-Upscaled',
            'candidate_options_json': json.dumps([
                {'variant': 'HD-Upscaled'}, {'variant': 'SD-Digital'},
            ]),
            'automation_status': 'available',
        },
        {'path': '/comics/example.cbz'},
    )

    assert quality.automatic_candidates(database, 10) == []


def test_automatic_candidates_include_upscaled_release_when_enabled():
    database = Database()
    quality.ensure_schema(database)
    quality.update_settings({'allow_ai_upscaled': 1}, database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'compare_release', 'available_count': 1,
            'candidate_url': 'https://example/upscaled',
            'candidate_variant': 'HD-Upscaled',
            'candidate_options_json': json.dumps([
                {'variant': 'HD-Upscaled'}, {'variant': 'SD-Digital'},
            ]),
            'automation_status': 'available',
        },
        {'path': '/comics/example.cbz'},
    )

    assert [
        row['IssueID'] for row in quality.automatic_candidates(database, 10)
    ] == ['123']


def test_automatic_candidates_share_upscaled_only_pack_observation():
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://example/upscaled-pack'
    database.upsert(
        'library_quality',
        {
            'IssueID': 'next-member', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'compare_release', 'available_count': 1,
            'candidate_url': candidate_url,
            'automation_status': 'available',
        },
        {'path': '/comics/next.cbz'},
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_options_json,baseline_path,created_at,finished_at) "
        "VALUES('prior-member','rejected',?,?,'/comics/prior.cbz',?,?)",
        [
            candidate_url,
            json.dumps([
                {'variant': 'HD-Upscaled'}, {'variant': 'SD-Digital'},
            ]),
            quality._now(), quality._now(),
        ],
    )

    assert quality.automatic_candidates(database, 10) == []


def test_automatic_candidates_serialize_shared_pack_url():
    database = Database()
    quality.ensure_schema(database)
    for issueid in ('1', '2'):
        database.upsert(
            'library_quality',
            {
                'IssueID': issueid, 'present': 1, 'scan_status': 'ok',
                'upgrade_action': 'upgrade_likely', 'available_count': 1,
                'candidate_url': 'https://example/series-1-60/',
                'automation_status': 'available',
            },
            {'path': '/comics/%s.cbz' % issueid},
        )

    rows = quality.automatic_candidates(database, 10)

    assert len(rows) == 1


def test_available_search_result_enters_candidate_cooldown():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,baseline_path,created_at,finished_at) VALUES("
        "'123','available','https://example/upscaled','HD-Upscaled',"
        "'/comics/example.cbz',?,?)",
        [quality._now(), quality._now()],
    )

    assert quality._recent_candidate_attempts(database, '123', 24) == {
        'https://example/upscaled'
    }


def test_repeated_exact_route_failures_enter_extended_circuit_breaker():
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://getcomics.org/example-pack/'
    old = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(hours=48)
    ).isoformat()

    for identity_key in ('same-route', 'same-route', 'different-route'):
        database.action(
            "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
            "candidate_variant,candidate_identity_key,baseline_path,reason,"
            "created_at,finished_at) VALUES('123','paths_advertised',?,"
            "'normal',?,'/comics/example.cbz',"
            "'all download mirrors for the candidate failed',?,?)",
            [candidate_url, identity_key, old, old],
        )

    assert candidate_url not in quality._recent_candidate_attempts(
        database, '123', 24
    )

    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,candidate_identity_key,baseline_path,reason,"
        "created_at,finished_at) VALUES('123','paths_advertised',?,"
        "'normal','same-route','/comics/example.cbz',"
        "'all download mirrors for the candidate failed',?,?)",
        [candidate_url, old, old],
    )

    assert quality._recent_candidate_attempts(database, '123', 24) == {
        candidate_url.rstrip('/')
    }


def test_continuous_drain_fills_only_open_concurrency_slots(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'UPDATE quality_settings SET auto_upgrade=1,max_auto_upgrades=4 '
        'WHERE id=1'
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,baseline_path,"
        "created_at) VALUES('active','searching','/comics/active.cbz',?)",
        [quality._now()],
    )
    for issueid in range(1, 7):
        database.upsert(
            'library_quality',
            {
                'IssueID': str(issueid), 'present': 1, 'scan_status': 'ok',
                'upgrade_action': 'upgrade_first', 'available_count': 1,
                'candidate_url': 'https://example/%s' % issueid,
                'automation_status': 'available',
            },
            {'path': '/comics/%s.cbz' % issueid},
        )
    queued = []

    def queue(issueid, database=None, batch_limit=None):
        queued.append(str(issueid))
        assert batch_limit == 3 - len(queued) + 1
        return {'queued': True, 'attempt_id': len(queued)}

    monkeypatch.setattr(quality, 'queue_upgrade', queue)

    result = quality.drain(database)

    assert result['capacity'] == 4
    assert result['active'] == 4
    assert len(result['queued']) == 3
    assert result['remaining'] == 3
    assert queued == ['1', '2', '3']


def test_automatic_drain_yields_to_wanted_and_snatched_acquisitions(
    monkeypatch,
):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'UPDATE quality_settings SET auto_upgrade=1,max_auto_upgrades=4 '
        'WHERE id=1'
    )
    database.action(
        "INSERT INTO issues VALUES('wanted','10',NULL,'Wanted')"
    )
    database.action(
        "INSERT INTO annuals VALUES('snatched','10',NULL,'Snatched',0)"
    )
    database.action(
        "INSERT INTO annuals VALUES('deleted','10',NULL,'Wanted',1)"
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first', 'available_count': 1,
            'candidate_url': 'https://example/upgrade',
            'automation_status': 'available',
        },
        {'path': '/comics/123.cbz'},
    )
    queued = []
    monkeypatch.setattr(
        quality, 'queue_upgrade',
        lambda *args, **kwargs: queued.append((args, kwargs)),
    )

    result = quality.drain(database)

    assert result == {
        'status': 'primary_backlog', 'primary_backlog': 2,
        'active': 0, 'capacity': 4, 'queued': [], 'remaining': 0,
    }
    assert queued == []


def test_empty_drain_rotates_discovery_and_queues_next_release(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'UPDATE quality_settings SET auto_upgrade=1,max_auto_upgrades=4 '
        'WHERE id=1'
    )
    calls = []

    def discover(database=None):
        calls.append('discover')
        database.upsert(
            'library_quality',
            {
                'IssueID': '123', 'present': 1, 'scan_status': 'ok',
                'upgrade_action': 'upgrade_first', 'available_count': 1,
                'candidate_url': 'https://example/next',
                'automation_status': 'available',
            },
            {'path': '/comics/123.cbz'},
        )
        return {'checked': 1, 'available': 1, 'include_compare': True}

    queued = []
    monkeypatch.setattr(quality, 'discover_candidates', discover)
    monkeypatch.setattr(
        quality, 'queue_upgrade',
        lambda issueid, database=None, batch_limit=None: queued.append(
            str(issueid)
        ) or {
            'queued': True, 'attempt_id': 1,
        },
    )

    result = quality.drain(database)

    assert calls == ['discover']
    assert queued == ['123']
    assert result['active'] == 1
    assert result['remaining'] == 0
    assert result['rediscovered']['available'] == 1


def test_drain_marks_untracked_archive_for_repair_without_aborting(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'UPDATE quality_settings SET auto_upgrade=1,max_auto_upgrades=4 '
        'WHERE id=1'
    )
    database.upsert(
        'library_quality',
        {
            'IssueID': 'orphan', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'compare_release', 'available_count': 1,
            'candidate_url': 'https://example/orphan-pack',
            'automation_status': 'available',
        },
        {'path': '/comics/Fan-Made Collection.cbz'},
    )
    monkeypatch.setattr(
        quality, 'queue_upgrade',
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ValueError('IssueID is not a scanned, tracked library issue')
        ),
    )

    result = quality.drain(database)
    row = database.selectone(
        'SELECT upgrade_action,automation_status,available_count '
        'FROM library_quality'
    ).fetchone()

    assert result['active'] == 0
    assert result['remaining'] == 0
    assert result['queued'][0]['queued'] is False
    assert tuple(row) == ('repair_first', 'not_tracked', 0)


def test_terminal_upgrade_requests_immediate_drain_refill(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    quality.update_settings({'auto_upgrade': True}, database)
    calls = []
    monkeypatch.setattr(
        quality.job_manager, 'enqueue',
        lambda *args, **kwargs: calls.append((args, kwargs)) or True,
    )

    assert quality._enqueue_drain_refill(database) is True
    assert calls[0][0] == ('quality-drain:refill', 'quality_drain', {})
    assert calls[0][1]['priority'] == 1
    assert calls[0][1]['database'] is database


def test_scheduled_monitor_coalesces_after_recent_manual_run(monkeypatch):
    database = Database()
    database.action(
        'CREATE TABLE background_jobs(job_type TEXT,state TEXT,'
        'finished_at TEXT)'
    )
    database.action(
        "INSERT INTO background_jobs VALUES('quality_monitor','completed',?)",
        [quality._now()],
    )
    calls = []
    monkeypatch.setattr(quality.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        quality.job_manager, 'enqueue',
        lambda *args, **kwargs: calls.append((args, kwargs)) or True,
    )

    assert quality.enqueue_monitor() is False
    assert calls == []
    assert quality.enqueue_monitor(auto=False) is True
    assert calls[0][0][:2] == (
        'quality-monitor:scheduled', 'quality_monitor'
    )


def test_pre_variant_rejection_receives_one_migration_retry():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '7',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first',
        },
        {'path': '/comics/example.cbz'},
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics','https://example/release','Example #7 (2024)','example 7 2024','2024-03-01')"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,baseline_path,created_at,finished_at) VALUES('123','rejected','https://example/release','/comics/example.cbz',?,?)",
        [quality._now(), quality._now()],
    )

    quality.discover_candidates(database)

    row = database.selectone(
        'SELECT candidate_url,automation_status FROM library_quality'
    ).fetchone()
    assert row['candidate_url'] == 'https://example/release'
    assert row['automation_status'] == 'available'


def test_pre_variant_release_is_suppressed_after_its_migration_retry():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '7',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first',
        },
        {'path': '/comics/example.cbz'},
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics','https://example/release',"
        "'Example #7 (2024)','example 7 2024','2024-03-01')"
    )
    for _ in range(2):
        database.action(
            "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
            "baseline_path,created_at,finished_at) VALUES('123','not_available',"
            "'https://example/release','/comics/example.cbz',?,?)",
            [quality._now(), quality._now()],
        )

    quality.discover_candidates(database)

    row = database.selectone(
        'SELECT automation_status FROM library_quality'
    ).fetchone()
    assert row['automation_status'] == 'cooldown'


def test_advertised_options_suppress_repeat_without_selected_variant():
    database = Database()
    quality.ensure_schema(database)
    database.upsert(
        'library_quality',
        {
            'IssueID': '123', 'series': 'Example', 'issue_number': '7',
            'year': '2024', 'present': 1, 'scan_status': 'ok',
            'upgrade_action': 'upgrade_first',
        },
        {'path': '/comics/example.cbz'},
    )
    database.action(
        "INSERT INTO provider_catalog VALUES('GetComics',"
        "'https://example/release','Example #7 (2024)',"
        "'example 7 2024','2024-03-01')"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_options_json,baseline_path,reason,created_at,finished_at) "
        "VALUES('123','rejected','https://example/release',?,"
        "'/comics/example.cbz','candidate is not measurably higher resolution',"
        "?,?)",
        ['[{"variant":"normal","bytes":1234}]', quality._now(), quality._now()],
    )

    quality.discover_candidates(database)

    row = database.selectone(
        'SELECT automation_status FROM library_quality'
    ).fetchone()
    assert row['automation_status'] == 'cooldown'


def test_pack_observation_suppresses_pre_variant_member_retry():
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://example/series-1-20'
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_variant,baseline_path,reason,created_at,finished_at) "
        "VALUES('older-member','rejected',?,'normal','/comics/1.cbz',"
        "'candidate is not measurably higher resolution',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "baseline_path,reason,created_at,finished_at) "
        "VALUES('123','rejected',?,'/comics/2.cbz',"
        "'candidate is not measurably higher resolution',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )

    suppressed = quality._recent_candidate_attempts(database, '123', 24)

    assert candidate_url in suppressed


def test_cached_release_key_suppresses_first_pre_variant_retry():
    database = Database()
    quality.ensure_schema(database)
    candidate_url = 'https://example/series-1-20'
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_release_key,baseline_path,reason,created_at,finished_at) "
        "VALUES('123','rejected',?,'full-pack-cache','/comics/2.cbz',"
        "'candidate is not measurably higher resolution',?,?)",
        [candidate_url, quality._now(), quality._now()],
    )

    suppressed = quality._recent_candidate_attempts(database, '123', 24)

    assert candidate_url in suppressed


def test_candidate_variant_observation_is_persisted():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO library_quality(path,IssueID,present) VALUES('/comics/example.cbz','123',1)"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,baseline_path,created_at) VALUES('123','searching','https://example/release','/comics/example.cbz',?)",
        [quality._now()],
    )

    assert quality.record_candidate_options('123', 'https://example/release', [
        {'variant': 'HD-Digital', 'size': '56 MB', 'hosts': ['pixeldrain', 'mediafire']},
        {'variant': 'SD-Digital', 'size': '10 MB', 'hosts': ['mediafire']},
    ], database)
    assert quality.record_candidate_selection(
        '123', 'https://example/release', 'HD-Digital', '56 MB', 'GC-Pixel', database
    )

    attempt = database.selectone(
        'SELECT * FROM quality_upgrade_attempts'
    ).fetchone()
    options = json.loads(attempt['candidate_options_json'])
    assert attempt['candidate_variant'] == 'HD-Digital'
    assert attempt['candidate_bytes'] == 56 * 1024 * 1024
    assert attempt['candidate_release_key']
    assert attempt['candidate_url'] == 'https://example/release'
    assert attempt['candidate_resolved_url'] == 'https://example/release'
    assert [item['variant'] for item in options] == ['HD-Digital', 'SD-Digital']

    assert not quality.record_candidate_selection(
        '123', 'https://example/release', 'SD-Digital', '10 MB', 'GC-Main',
        database, only_if_empty=True,
    )
    attempt = database.selectone(
        'SELECT candidate_variant,candidate_bytes FROM quality_upgrade_attempts'
    ).fetchone()
    assert attempt['candidate_variant'] == 'HD-Digital'
    assert attempt['candidate_bytes'] == 56 * 1024 * 1024


def test_deep_search_adopts_concrete_candidate_and_scopes_paths():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO library_quality(path,IssueID,present,automation_status) "
        "VALUES('/comics/example.cbz','123',1,'searching')"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "baseline_path,created_at) VALUES('123','searching',NULL,"
        "'/comics/example.cbz',?)",
        [quality._now()],
    )
    candidate_url = 'https://getcomics.org/example-1-5/'

    assert quality.record_candidate_options(
        '123', candidate_url,
        [{'variant': 'normal', 'size': '50 MB', 'hosts': ['download now']}],
        database,
        paths=[{
            'variant': 'normal', 'size': '50 MB', 'host': 'download now',
            'link_type': 'GC-Main', 'wrapper_url': 'https://gc/main',
            'native_supported': True, 'availability_state': 'advertised',
        }],
    )

    attempt = database.selectone(
        'SELECT candidate_url,candidate_provider FROM quality_upgrade_attempts'
    ).fetchone()
    library = database.selectone(
        'SELECT candidate_url,candidate_provider FROM library_quality'
    ).fetchone()
    path = database.selectone(
        'SELECT candidate_url,attempt_id FROM quality_candidate_paths'
    ).fetchone()
    assert tuple(attempt) == (candidate_url, 'DDL(GetComics)')
    assert tuple(library) == (candidate_url, 'DDL(GetComics)')
    assert path['candidate_url'] == candidate_url.rstrip('/')
    assert path['attempt_id'] is not None


def test_candidate_paths_remain_independent_after_native_route_failure():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO library_quality(path,IssueID,present) "
        "VALUES('/comics/example.cbz','123',1)"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "baseline_path,created_at) VALUES('123','searching',"
        "'https://getcomics.org/example/','/comics/example.cbz',?)",
        [quality._now()],
    )
    paths = [
        {
            'variant': 'HD-Digital', 'size': '84 MB', 'host': 'pixeldrain',
            'link_type': 'GC-Pixel', 'wrapper_url': 'https://gc/pixel',
            'native_supported': True, 'availability_state': 'advertised',
        },
        {
            'variant': 'HD-Digital', 'size': '84 MB', 'host': 'terabox',
            'link_type': 'GC-Terabox', 'wrapper_url': 'https://gc/tera',
            'native_supported': False, 'availability_state': 'live',
        },
    ]

    quality.record_candidate_options(
        '123', 'https://getcomics.org/example/', [], database, paths=paths
    )
    assert quality.candidate_path_summary(
        '123', 'https://getcomics.org/example/', database
    )['status'] == 'live_unhandled'

    quality.record_candidate_path_outcome(
        '123', 'https://gc/pixel', 'failed', database=database
    )
    summary = quality.candidate_path_summary(
        '123', 'https://getcomics.org/example/', database
    )

    assert summary['status'] == 'live_unhandled'
    assert summary['counts'] == {'failed': 1, 'live_unhandled': 1}


def test_candidate_path_summary_ignores_untried_sibling_release_section():
    database = Database()
    quality.ensure_schema(database)
    now = quality._now()
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "candidate_bytes,baseline_path,created_at) VALUES('123','snatched',"
        "'https://getcomics.org/example/',1610612736,"
        "'/comics/example.cbz',?)", [now],
    )
    quality.record_candidate_options(
        '123', 'https://getcomics.org/example/', [], database, paths=[
            {
                'variant': 'normal', 'size': '1.5 GB',
                'release_section': 'part-1', 'host': 'download now',
                'link_type': 'GC-Main', 'wrapper_url': 'https://gc/part1',
                'native_supported': True, 'availability_state': 'advertised',
            },
            {
                'variant': 'normal', 'size': '1.2 GB',
                'release_section': 'part-2', 'host': 'download now',
                'link_type': 'GC-Main', 'wrapper_url': 'https://gc/part2',
                'native_supported': True, 'availability_state': 'advertised',
            },
        ],
    )
    quality.record_candidate_path_outcome(
        '123', 'https://gc/part1', 'failed', database=database
    )

    summary = quality.candidate_path_summary(
        '123', 'https://getcomics.org/example/', database
    )

    assert summary['status'] == 'cooldown'
    assert summary['counts'] == {'failed': 1}


def test_exhausted_search_preserves_live_unhandled_path_state(tmp_path, monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    backup = tmp_path / 'backups' / 'quality-upgrades' / '123' / 'old.cbz'
    backup.parent.mkdir(parents=True)
    backup.write_bytes(b'backup')
    monkeypatch.setattr(quality.mylar, 'DATA_DIR', str(tmp_path))
    database.action("INSERT INTO issues VALUES('123','10','old.cbz','Wanted')")
    database.action(
        "INSERT INTO library_quality(path,IssueID,present,automation_status) "
        "VALUES('/comics/example.cbz','123',1,'searching')"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,candidate_url,"
        "baseline_path,backup_path,created_at) VALUES('123','searching',"
        "'https://getcomics.org/example/','/comics/example.cbz',?,?)",
        [str(backup), quality._now()],
    )
    quality.record_candidate_paths(
        '123', 'https://getcomics.org/example/', [{
            'variant': 'HD-Digital', 'host': 'terabox',
            'link_type': 'GC-Terabox', 'wrapper_url': 'https://gc/tera',
            'native_supported': False, 'availability_state': 'live',
        }], database,
    )

    quality.search_finished('123', False, database)

    assert database.selectone(
        'SELECT state FROM quality_upgrade_attempts'
    ).fetchone()[0] == 'live_unhandled'
    assert database.selectone(
        'SELECT automation_status FROM library_quality'
    ).fetchone()[0] == 'live_unhandled'
    assert database.selectone('SELECT Status FROM issues').fetchone()[0] == 'Downloaded'
    assert not backup.exists()


def test_live_native_path_rearms_only_matching_issue_getcomics_failures():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info('
        'ID TEXT,issueid TEXT,status TEXT,site TEXT,updated_date TEXT)'
    )
    database.action(
        "INSERT INTO ddl_info VALUES('old-page','123','Failed',"
        "'DDL(GetComics)','2026-08-19 22:01')"
    )
    database.action(
        "INSERT INTO ddl_info VALUES('old-catalog','123','Failed',"
        "'DDL(GetComics)','2026-08-19 22:01')"
    )
    database.action(
        "INSERT INTO ddl_info VALUES('other-issue','999','Failed',"
        "'DDL(GetComics)','2026-08-19 22:01')"
    )
    quality.record_candidate_paths(
        '123', 'https://getcomics.org/example/', [{
            'variant': 'HD-Digital', 'host': 'terabox',
            'link_type': 'GC-Terabox', 'wrapper_url': 'https://gc/tera',
            'native_supported': True, 'availability_state': 'live',
        }], database,
    )

    assert quality._rearm_exhausted_getcomics(
        '123', 'https://getcomics.org/example/', database
    ) == 2
    assert [row['status'] for row in database.select(
        "SELECT status FROM ddl_info WHERE issueid='123' ORDER BY ID"
    )] == ['Rearmed', 'Rearmed']
    assert database.selectone(
        "SELECT status FROM ddl_info WHERE issueid='999'"
    ).fetchone()['status'] == 'Failed'


def test_unhandled_live_path_does_not_rearm_getcomics_failure():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        'CREATE TABLE ddl_info('
        'ID TEXT,issueid TEXT,status TEXT,site TEXT,updated_date TEXT)'
    )
    database.action(
        "INSERT INTO ddl_info VALUES('old-page','123','Failed',"
        "'DDL(GetComics)','2026-08-19 22:01')"
    )
    quality.record_candidate_paths(
        '123', 'https://getcomics.org/example/', [{
            'variant': 'HD-Digital', 'host': 'terabox',
            'link_type': 'GC-Terabox', 'wrapper_url': 'https://gc/tera',
            'native_supported': False, 'availability_state': 'live',
        }], database,
    )

    assert quality._rearm_exhausted_getcomics(
        '123', 'https://getcomics.org/example/', database
    ) == 0
    assert database.selectone(
        "SELECT status FROM ddl_info WHERE issueid='123'"
    ).fetchone()['status'] == 'Failed'


def test_path_refresh_does_not_override_release_cooldown(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO library_quality(path,IssueID,present,upgrade_action,"
        "candidate_url,candidate_provider,automation_status) VALUES("
        "'/comics/example.cbz','123',1,'upgrade_first',"
        "'https://getcomics.org/example/','DDL(GetComics)','cooldown')"
    )
    monkeypatch.setattr(
        'mylar.getcomics.inspect_release_paths',
        lambda url: {
            'success': True,
            'status': 'available',
            'paths': [{
                'variant': 'HD-Digital', 'host': 'pixeldrain',
                'link_type': 'GC-Pixel', 'wrapper_url': 'https://gc/pixel',
                'native_supported': True, 'availability_state': 'advertised',
            }],
        },
    )

    result = quality.refresh_candidate_paths(
        database=database, force=True, limit=1
    )

    assert result['paths_recorded'] == 1
    assert database.selectone(
        'SELECT automation_status FROM library_quality'
    ).fetchone()[0] == 'cooldown'


def test_path_refresh_rechecks_recent_terabox_after_native_login(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO library_quality(path,IssueID,present,upgrade_action,"
        "candidate_url,candidate_provider,automation_status) VALUES("
        "'/comics/example.cbz','123',1,'upgrade_first',"
        "'https://getcomics.org/example/','DDL(GetComics)','live_unhandled')"
    )
    quality.record_candidate_paths(
        '123', 'https://getcomics.org/example/', [{
            'variant': 'HD-Digital', 'host': 'terabox',
            'link_type': 'GC-Terabox', 'wrapper_url': 'https://gc/tera',
            'native_supported': False, 'availability_state': 'live',
            'checked_at': quality._now(),
        }], database,
    )
    monkeypatch.setattr(
        'mylar.getcomics.terabox_native_available', lambda: True
    )
    monkeypatch.setattr(
        'mylar.getcomics.inspect_release_paths',
        lambda url: {
            'success': True, 'status': 'available', 'paths': [{
                'variant': 'HD-Digital', 'host': 'terabox',
                'link_type': 'GC-Terabox', 'wrapper_url': 'https://gc/tera',
                'native_supported': True, 'availability_state': 'live',
            }],
        },
    )

    result = quality.refresh_candidate_paths(database=database, limit=1)

    assert result['checked'] == 1
    path = database.selectone(
        'SELECT native_supported FROM quality_candidate_paths'
    ).fetchone()
    assert path['native_supported'] == 1
    assert database.selectone(
        'SELECT automation_status FROM library_quality'
    ).fetchone()['automation_status'] == 'available'


def test_path_refresh_uses_configured_candidate_retry_interval(monkeypatch):
    database = Database()
    quality.ensure_schema(database)
    quality.update_settings({'candidate_retry_hours': 72}, database)
    database.action(
        "INSERT INTO library_quality(path,IssueID,present,upgrade_action,"
        "candidate_url,candidate_provider,automation_status) VALUES("
        "'/comics/example.cbz','123',1,'upgrade_first',"
        "'https://getcomics.org/example/','DDL(GetComics)','cooldown')"
    )
    quality.record_candidate_paths(
        '123', 'https://getcomics.org/example/', [{
            'variant': 'HD-Digital', 'host': 'pixeldrain',
            'link_type': 'GC-Pixel', 'wrapper_url': 'https://gc/pixel',
            'native_supported': True, 'availability_state': 'advertised',
            'checked_at': (
                datetime.datetime.now(datetime.timezone.utc)
                - datetime.timedelta(hours=48)
            ).isoformat(),
        }], database,
    )
    monkeypatch.setattr(
        'mylar.getcomics.terabox_native_available', lambda: False
    )
    monkeypatch.setattr(
        'mylar.getcomics.inspect_release_paths',
        lambda url: (_ for _ in ()).throw(AssertionError('should not refresh')),
    )

    result = quality.refresh_candidate_paths(database=database, limit=1)

    assert result['checked'] == 0


def test_snapshot_reports_exact_quality_queue_state():
    database = Database()
    quality.ensure_schema(database)
    database.action(
        "INSERT INTO library_quality(path,IssueID,present,upgrade_action,"
        "automation_status) VALUES('/comics/one.cbz','1',1,'upgrade_first',"
        "'searching')"
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,baseline_path,"
        "created_at) VALUES('1','searching','/comics/one.cbz',?)",
        [quality._now()],
    )
    database.action(
        "INSERT INTO quality_upgrade_attempts(IssueID,state,baseline_path,"
        "created_at,finished_at) VALUES('2','completed','/comics/two.cbz',?,?)",
        [quality._now(), quality._now()],
    )

    result = quality.snapshot(database=database, limit=1)

    assert result['automation_counts']['searching'] == 1
    assert result['attempt_state_counts'] == {'completed': 1, 'searching': 1}
    assert [attempt['IssueID'] for attempt in result['active_attempts']] == ['1']
