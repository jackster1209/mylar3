import os
import sqlite3

import pytest

from mylar import schema_migrations


def _legacy_database(path):
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE ddl_info(ID TEXT, updated_date TEXT, status TEXT);
        CREATE TABLE snatched(IssueID TEXT, DateAdded TEXT, Status TEXT);
        CREATE TABLE quality_settings(
          id INTEGER PRIMARY KEY CHECK(id=1), monitor_enabled INTEGER NOT NULL,
          auto_upgrade INTEGER NOT NULL, include_compare INTEGER NOT NULL,
          scan_interval_hours INTEGER NOT NULL, max_auto_upgrades INTEGER NOT NULL,
          backup_retention_days INTEGER NOT NULL);
        INSERT INTO quality_settings VALUES(1,1,0,1,168,3,30);
        """
    )
    connection.commit()
    return connection


def test_migrations_upgrade_once_with_verified_backup(tmp_path):
    database_path = tmp_path / 'mylar.db'
    backup_dir = tmp_path / 'backups'
    connection = _legacy_database(database_path)

    result = schema_migrations.run(
        connection,
        database_path=str(database_path),
        backup_dir=str(backup_dir),
    )

    assert result['applied'] == [1]
    assert result['backup_path'] == str(
        backup_dir / 'mylar.db.pre-schema-v001.backup'
    )
    assert os.path.isfile(result['backup_path'])
    backup = sqlite3.connect(result['backup_path'])
    assert backup.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
    assert backup.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='schema_migrations'"
    ).fetchone() is None
    backup.close()

    columns = {
        row[1] for row in connection.execute(
            'PRAGMA table_info(quality_settings)'
        )
    }
    assert {'candidate_retry_hours', 'allow_ai_upscaled'} <= columns
    recorded = connection.execute(
        'SELECT version,name,checksum FROM schema_migrations'
    ).fetchone()
    assert recorded == (
        1,
        schema_migrations.MIGRATIONS[0].name,
        schema_migrations.MIGRATIONS[0].checksum,
    )

    second = schema_migrations.run(
        connection,
        database_path=str(database_path),
        backup_dir=str(backup_dir),
    )
    assert second == {'applied': [], 'backup_path': None}
    connection.close()


def test_failed_backup_removes_partial_snapshot(monkeypatch, tmp_path):
    database_path = tmp_path / 'mylar.db'
    backup_dir = tmp_path / 'backups'
    connection = _legacy_database(database_path)
    original_quick_check = schema_migrations._quick_check

    def reject_snapshot(database):
        if database is not connection:
            raise RuntimeError('fixture backup verification failed')
        return original_quick_check(database)

    monkeypatch.setattr(schema_migrations, '_quick_check', reject_snapshot)

    with pytest.raises(
        schema_migrations.MigrationError,
        match='backup verification failed',
    ):
        schema_migrations.run(
            connection,
            database_path=str(database_path),
            backup_dir=str(backup_dir),
        )

    assert not list(backup_dir.glob('*.tmp'))
    assert connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='schema_migrations'"
    ).fetchone() is None
    connection.close()


def test_failed_migration_rolls_back_schema_and_ledger():
    connection = sqlite3.connect(':memory:')

    def fail_after_schema_change(database):
        database.execute('CREATE TABLE should_not_survive(value TEXT)')
        raise RuntimeError('fixture migration failed')

    migration = schema_migrations.Migration(
        1, 'failure_fixture', 'fixture-checksum', fail_after_schema_change
    )

    with pytest.raises(
        schema_migrations.MigrationError,
        match='fixture migration failed',
    ) as failure:
        schema_migrations.run(connection, migrations=[migration])

    assert isinstance(failure.value.__cause__, RuntimeError)

    assert connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='should_not_survive'"
    ).fetchone() is None
    assert connection.execute(
        'SELECT COUNT(*) FROM schema_migrations'
    ).fetchone()[0] == 0


def test_recorded_migration_checksum_mismatch_fails_closed():
    connection = sqlite3.connect(':memory:')
    original = schema_migrations.Migration(
        1, 'fixture', 'original', lambda database: None
    )
    schema_migrations.run(connection, migrations=[original])

    changed = schema_migrations.Migration(
        1, 'fixture', 'changed', lambda database: None
    )
    with pytest.raises(schema_migrations.MigrationError, match='checksum'):
        schema_migrations.run(connection, migrations=[changed])


def test_unknown_newer_database_version_fails_closed():
    connection = sqlite3.connect(':memory:')
    connection.execute(
        'CREATE TABLE schema_migrations('
        'version INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, '
        'checksum TEXT NOT NULL, applied_at TEXT NOT NULL)'
    )
    connection.execute(
        "INSERT INTO schema_migrations VALUES(999,'future','hash','now')"
    )
    connection.commit()

    with pytest.raises(schema_migrations.MigrationError, match='unknown'):
        schema_migrations.run(connection)


def test_migrations_reject_an_existing_transaction():
    connection = sqlite3.connect(':memory:')
    connection.execute('CREATE TABLE pending(value TEXT)')
    connection.execute("INSERT INTO pending VALUES('uncommitted')")

    with pytest.raises(schema_migrations.MigrationError, match='transaction'):
        schema_migrations.run(connection)


def test_migration_definitions_must_be_contiguous_and_uniquely_named():
    connection = sqlite3.connect(':memory:')
    gap = schema_migrations.Migration(
        2, 'second', 'second-checksum', lambda database: None
    )
    with pytest.raises(schema_migrations.MigrationError, match='contiguous'):
        schema_migrations.run(connection, migrations=[gap])

    duplicates = [
        schema_migrations.Migration(
            1, 'duplicate', 'first-checksum', lambda database: None
        ),
        schema_migrations.Migration(
            2, 'duplicate', 'second-checksum', lambda database: None
        ),
    ]
    with pytest.raises(schema_migrations.MigrationError, match='names'):
        schema_migrations.run(connection, migrations=duplicates)


def test_migration_ledger_gap_fails_closed():
    connection = sqlite3.connect(':memory:')
    connection.execute(
        'CREATE TABLE schema_migrations('
        'version INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, '
        'checksum TEXT NOT NULL, applied_at TEXT NOT NULL)'
    )
    first = schema_migrations.Migration(
        1, 'first', 'first-checksum', lambda database: None
    )
    second = schema_migrations.Migration(
        2, 'second', 'second-checksum', lambda database: None
    )
    connection.execute(
        'INSERT INTO schema_migrations VALUES(?,?,?,?)',
        [second.version, second.name, second.checksum, 'now'],
    )
    connection.commit()

    with pytest.raises(schema_migrations.MigrationError, match='version gap'):
        schema_migrations.run(connection, migrations=[first, second])
