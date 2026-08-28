"""Ordered, transactional schema migrations for fork-owned Mylar features.

The upstream database bootstrap predates a migration ledger and remains in
``mylar.dbcheck`` for compatibility.  New schema owned by this fork belongs
here: every migration is immutable, runs once, and is recorded only after its
transaction and SQLite integrity check succeed.
"""

from dataclasses import dataclass
import datetime
import hashlib
import inspect
import json
import os
import shutil
import sqlite3


MIGRATION_TABLE = 'schema_migrations'


class MigrationError(RuntimeError):
    """Raised when the migration ledger or a migration is unsafe to apply."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    checksum: str
    apply: object


def _checksum(function):
    source = inspect.getsource(function).replace('\r\n', '\n').encode('utf-8')
    return hashlib.sha256(source).hexdigest()


def _table_exists(connection, table):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", [table]
    ).fetchone() is not None


def _columns(connection, table):
    return {
        row[1] for row in connection.execute('PRAGMA table_info(%s)' % table)
    }


def _ensure_columns(connection, table, definitions):
    existing = _columns(connection, table)
    for column, definition in definitions:
        if column not in existing:
            connection.execute(
                'ALTER TABLE %s ADD COLUMN %s %s'
                % (table, column, definition)
            )
            existing.add(column)


def _backfill_quality_candidate_urls(connection):
    """Separate old redirect URLs from their stable catalog identities."""
    updated = 0
    for (
        attempt_id,
        candidate_url,
        candidate_resolved_url,
        baseline_json,
    ) in connection.execute(
        'SELECT id,candidate_url,candidate_resolved_url,baseline_json '
        'FROM quality_upgrade_attempts WHERE baseline_json IS NOT NULL'
    ).fetchall():
        try:
            original_candidate_url = json.loads(baseline_json).get(
                'candidate_url'
            )
        except (AttributeError, TypeError, ValueError):
            continue
        if (
            original_candidate_url
            and candidate_url
            and str(original_candidate_url).rstrip('/')
            != str(candidate_url).rstrip('/')
            and not candidate_resolved_url
        ):
            result = connection.execute(
                'UPDATE quality_upgrade_attempts '
                'SET candidate_url=?,candidate_resolved_url=? WHERE id=?',
                (original_candidate_url, candidate_url, attempt_id),
            )
            updated += result.rowcount
    return updated


def _migration_001_fork_runtime_schema(connection):
    """Adopt and normalize the durable acquisition runtime schema."""
    connection.execute(
        'CREATE TABLE IF NOT EXISTS background_jobs('
        'job_key TEXT PRIMARY KEY, job_type TEXT NOT NULL, state TEXT NOT NULL, '
        'requested_at TEXT NOT NULL, started_at TEXT, heartbeat_at TEXT, '
        'finished_at TEXT, owner TEXT, payload TEXT, progress INTEGER DEFAULT 0, '
        'result TEXT, error TEXT)'
    )
    _ensure_columns(connection, 'background_jobs', (
        ('available_at', 'TEXT'),
        ('attempts', 'INTEGER DEFAULT 0'),
        ('max_attempts', 'INTEGER DEFAULT 1'),
        ('priority', 'INTEGER DEFAULT 0'),
        ('lease_seconds', 'INTEGER DEFAULT 900'),
    ))
    connection.execute(
        'CREATE TABLE IF NOT EXISTS job_events('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, job_key TEXT NOT NULL, '
        'job_type TEXT, from_state TEXT, to_state TEXT NOT NULL, '
        'occurred_at TEXT NOT NULL, owner TEXT, detail TEXT)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS provider_outcomes('
        'IssueID TEXT NOT NULL, release_key TEXT NOT NULL, provider TEXT NOT NULL, '
        'source_key TEXT NOT NULL DEFAULT "", outcome TEXT NOT NULL, reason TEXT, '
        'attempted_at TEXT NOT NULL, next_eligible_at TEXT, '
        'PRIMARY KEY (IssueID, release_key, provider, source_key))'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS provider_catalog('
        'provider TEXT NOT NULL, source_url TEXT NOT NULL, title TEXT NOT NULL, '
        'normalized_title TEXT NOT NULL, published_date TEXT, category TEXT, '
        'refreshed_at TEXT NOT NULL, source_sitemap TEXT, '
        "title_source TEXT NOT NULL DEFAULT 'html', "
        'PRIMARY KEY (provider, source_url))'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS provider_catalog_state('
        'provider TEXT PRIMARY KEY, last_attempt TEXT, last_success TEXT, '
        'last_full_success TEXT, entry_count INTEGER DEFAULT 0, '
        'source_count INTEGER DEFAULT 0, completed_sources INTEGER DEFAULT 0, '
        'status TEXT NOT NULL, error TEXT)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS provider_catalog_sources('
        'provider TEXT NOT NULL, source_url TEXT NOT NULL, last_modified TEXT, '
        'refreshed_at TEXT, entry_count INTEGER DEFAULT 0, status TEXT NOT NULL, '
        'error TEXT, PRIMARY KEY (provider, source_url))'
    )
    _ensure_columns(connection, 'provider_catalog', (
        ('source_sitemap', 'TEXT'),
        ('title_source', "TEXT NOT NULL DEFAULT 'html'"),
    ))
    _ensure_columns(connection, 'provider_catalog_state', (
        ('last_full_success', 'TEXT'),
        ('source_count', 'INTEGER DEFAULT 0'),
        ('completed_sources', 'INTEGER DEFAULT 0'),
    ))
    connection.execute(
        'CREATE TABLE IF NOT EXISTS search_cache('
        'cache_key TEXT PRIMARY KEY, query TEXT NOT NULL, search_type TEXT NOT NULL, '
        'mode TEXT NOT NULL, page INTEGER NOT NULL, page_size INTEGER NOT NULL, '
        'total INTEGER, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, '
        'result_json TEXT NOT NULL)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS search_requests('
        'query_id TEXT PRIMARY KEY, query TEXT NOT NULL, '
        'normalized_query TEXT NOT NULL, search_type TEXT NOT NULL, '
        'mode TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS acquisition_validation('
        'IssueID TEXT PRIMARY KEY, ComicID TEXT, path TEXT, '
        'archive_ok INTEGER NOT NULL, metadata_ok INTEGER, page_count INTEGER, '
        'status TEXT NOT NULL, reason TEXT, validated_at TEXT NOT NULL)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS acquisition_decisions('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, IssueID TEXT NOT NULL, '
        'release_key TEXT, provider TEXT, stage TEXT NOT NULL, '
        'decision TEXT NOT NULL, reason TEXT, candidate TEXT, '
        'created_at TEXT NOT NULL)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS library_quality('
        'path TEXT PRIMARY KEY, IssueID TEXT, ComicID TEXT, series TEXT, '
        'issue_number TEXT, year TEXT, publisher TEXT, archive_bytes INTEGER, '
        'page_count INTEGER, sample_count INTEGER, median_short_edge INTEGER, '
        'median_long_edge INTEGER, minimum_short_edge INTEGER, '
        'minimum_long_edge INTEGER, median_megapixels REAL, density REAL, '
        'dominant_format TEXT, comicinfo_status TEXT, content_fingerprint TEXT, '
        'scan_status TEXT, error TEXT, quality_tier TEXT, upgrade_action TEXT, '
        'present INTEGER DEFAULT 1, scanned_at TEXT, last_checked_at TEXT, '
        'available_count INTEGER DEFAULT 0, candidate_title TEXT, '
        'candidate_url TEXT, candidate_provider TEXT, candidate_variant TEXT, '
        'candidate_bytes INTEGER, candidate_options_json TEXT, '
        'automation_status TEXT, last_attempt_at TEXT, last_upgraded_at TEXT, '
        'ownership_status TEXT, canonical_path TEXT, local_comparison TEXT)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS quality_scan_runs('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, '
        'finished_at TEXT, status TEXT NOT NULL, archive_count INTEGER DEFAULT 0, '
        'candidate_count INTEGER DEFAULT 0, error TEXT)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS quality_upgrade_attempts('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, IssueID TEXT NOT NULL, '
        'state TEXT NOT NULL, candidate_provider TEXT, candidate_url TEXT, '
        'candidate_title TEXT, candidate_resolved_url TEXT, '
        'candidate_variant TEXT, candidate_bytes INTEGER, '
        'candidate_identity_key TEXT, candidate_release_key TEXT, '
        'candidate_options_json TEXT, baseline_path TEXT NOT NULL, '
        'backup_path TEXT, baseline_json TEXT, candidate_json TEXT, reason TEXT, '
        'allow_ai_upscaled INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, '
        'finished_at TEXT)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS quality_candidate_paths('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, IssueID TEXT NOT NULL, '
        'attempt_id INTEGER, candidate_url TEXT NOT NULL, wrapper_key TEXT NOT NULL, '
        'variant TEXT, advertised_size TEXT, candidate_bytes INTEGER, '
        'release_section TEXT, host TEXT, link_type TEXT, wrapper_url TEXT, '
        'target_url TEXT, target_host TEXT, native_supported INTEGER NOT NULL DEFAULT 0, '
        "availability_state TEXT NOT NULL DEFAULT 'advertised', "
        "download_state TEXT NOT NULL DEFAULT 'untried', reason TEXT, "
        'discovered_at TEXT NOT NULL, checked_at TEXT, attempted_at TEXT)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS quality_settings('
        'id INTEGER PRIMARY KEY CHECK(id=1), monitor_enabled INTEGER NOT NULL DEFAULT 1, '
        'auto_upgrade INTEGER NOT NULL DEFAULT 0, include_compare INTEGER NOT NULL DEFAULT 1, '
        'allow_ai_upscaled INTEGER NOT NULL DEFAULT 0, '
        'scan_interval_hours INTEGER NOT NULL DEFAULT 168, '
        'candidate_retry_hours INTEGER NOT NULL DEFAULT 24, '
        'max_auto_upgrades INTEGER NOT NULL DEFAULT 48, '
        'backup_retention_days INTEGER NOT NULL DEFAULT 30)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS quality_pack_cache('
        'path TEXT PRIMARY KEY, cache_key TEXT NOT NULL, '
        'source_signature TEXT NOT NULL, manifest_json TEXT NOT NULL, '
        'archive_count INTEGER NOT NULL DEFAULT 0, total_bytes INTEGER NOT NULL DEFAULT 0, '
        'state TEXT NOT NULL, canonical_path TEXT, indexed_at TEXT NOT NULL, '
        'last_used_at TEXT)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS quality_pack_sources('
        'content_key TEXT NOT NULL, candidate_url TEXT NOT NULL, '
        "resolved_url TEXT NOT NULL DEFAULT '', release_key TEXT, bound_at TEXT NOT NULL, "
        'PRIMARY KEY(content_key,candidate_url,resolved_url))'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS quality_discovery_state('
        'id INTEGER PRIMARY KEY CHECK(id=1), input_generation INTEGER NOT NULL DEFAULT 1, '
        'discovered_generation INTEGER NOT NULL DEFAULT 0, '
        'drained_generation INTEGER NOT NULL DEFAULT 0, dirty_reason TEXT, '
        'invalidated_at TEXT, last_discovered_at TEXT, next_discovery_at TEXT, '
        'last_drained_at TEXT)'
    )
    _ensure_columns(connection, 'library_quality', (
        ('candidate_variant', 'TEXT'),
        ('candidate_bytes', 'INTEGER'),
        ('candidate_options_json', 'TEXT'),
        ('content_fingerprint', 'TEXT'),
        ('ownership_status', 'TEXT'),
        ('canonical_path', 'TEXT'),
        ('local_comparison', 'TEXT'),
    ))
    _ensure_columns(connection, 'quality_upgrade_attempts', (
        ('candidate_resolved_url', 'TEXT'),
        ('candidate_variant', 'TEXT'),
        ('candidate_bytes', 'INTEGER'),
        ('candidate_identity_key', 'TEXT'),
        ('candidate_release_key', 'TEXT'),
        ('candidate_options_json', 'TEXT'),
        ('allow_ai_upscaled', 'INTEGER NOT NULL DEFAULT 0'),
    ))
    _ensure_columns(connection, 'quality_candidate_paths', (
        ('release_section', 'TEXT'),
    ))
    _ensure_columns(connection, 'quality_settings', (
        ('candidate_retry_hours', 'INTEGER NOT NULL DEFAULT 24'),
        ('allow_ai_upscaled', 'INTEGER NOT NULL DEFAULT 0'),
    ))
    _ensure_columns(connection, 'quality_discovery_state', (
        ('drained_generation', 'INTEGER NOT NULL DEFAULT 0'),
        ('last_drained_at', 'TEXT'),
    ))
    connection.execute(
        'INSERT OR IGNORE INTO quality_settings('
        'id,monitor_enabled,auto_upgrade,include_compare,allow_ai_upscaled,'
        'scan_interval_hours,candidate_retry_hours,max_auto_upgrades,'
        'backup_retention_days) VALUES(1,1,0,1,0,168,24,48,30)'
    )
    connection.execute(
        'INSERT OR IGNORE INTO quality_discovery_state('
        'id,input_generation,discovered_generation,dirty_reason,invalidated_at) '
        "VALUES(1,1,0,'initial discovery',"
        "strftime('%Y-%m-%dT%H:%M:%f+00:00','now'))"
    )
    _backfill_quality_candidate_urls(connection)
    connection.execute(
        'CREATE TABLE IF NOT EXISTS route_performance('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, route TEXT NOT NULL, '
        'recorded_at TEXT NOT NULL, count INTEGER NOT NULL, avg_ms REAL NOT NULL, '
        'max_ms REAL NOT NULL, p50_ms REAL, p95_ms REAL, p99_ms REAL, '
        'errors INTEGER DEFAULT 0)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS sql_performance('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, query_key TEXT NOT NULL, '
        'query_sample TEXT, recorded_at TEXT NOT NULL, count INTEGER NOT NULL, '
        'avg_ms REAL NOT NULL, max_ms REAL NOT NULL, p50_ms REAL, p95_ms REAL, '
        'p99_ms REAL)'
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS maintenance_runs('
        'id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, '
        'finished_at TEXT, status TEXT NOT NULL, result TEXT, error TEXT)'
    )
    for table in ('route_performance', 'sql_performance'):
        _ensure_columns(connection, table, (
            ('p50_ms', 'REAL'),
            ('p95_ms', 'REAL'),
            ('p99_ms', 'REAL'),
        ))

    indexes = (
        'CREATE INDEX IF NOT EXISTS provider_outcomes_retry '
        'ON provider_outcomes(provider, next_eligible_at)',
        'CREATE INDEX IF NOT EXISTS provider_catalog_title '
        'ON provider_catalog(provider, normalized_title)',
        'CREATE INDEX IF NOT EXISTS provider_catalog_date '
        'ON provider_catalog(provider, published_date DESC)',
        'CREATE INDEX IF NOT EXISTS provider_catalog_source '
        'ON provider_catalog(provider, source_sitemap)',
        'CREATE INDEX IF NOT EXISTS provider_catalog_sources_status '
        'ON provider_catalog_sources(provider, status, last_modified)',
        'CREATE INDEX IF NOT EXISTS background_jobs_state_heartbeat '
        'ON background_jobs(state, heartbeat_at)',
        'CREATE INDEX IF NOT EXISTS background_jobs_due '
        'ON background_jobs(state, available_at, priority DESC, requested_at)',
        'CREATE INDEX IF NOT EXISTS job_events_job_date '
        'ON job_events(job_key, occurred_at DESC)',
        'CREATE INDEX IF NOT EXISTS search_cache_expiry ON search_cache(expires_at)',
        'CREATE INDEX IF NOT EXISTS search_requests_expiry ON search_requests(expires_at)',
        'CREATE INDEX IF NOT EXISTS acquisition_validation_status '
        'ON acquisition_validation(status, validated_at)',
        'CREATE INDEX IF NOT EXISTS acquisition_decisions_issue_date '
        'ON acquisition_decisions(IssueID, created_at DESC)',
        'CREATE INDEX IF NOT EXISTS library_quality_action '
        'ON library_quality(present, upgrade_action, available_count)',
        'CREATE INDEX IF NOT EXISTS library_quality_issue ON library_quality(IssueID)',
        'CREATE INDEX IF NOT EXISTS library_quality_fingerprint '
        'ON library_quality(content_fingerprint, present)',
        'CREATE INDEX IF NOT EXISTS quality_attempt_issue_state '
        'ON quality_upgrade_attempts(IssueID, state)',
        'CREATE UNIQUE INDEX IF NOT EXISTS quality_candidate_path_identity '
        'ON quality_candidate_paths(IssueID, candidate_url, wrapper_key)',
        'CREATE INDEX IF NOT EXISTS quality_candidate_path_state '
        'ON quality_candidate_paths(IssueID, availability_state, download_state)',
        'CREATE INDEX IF NOT EXISTS quality_pack_cache_identity '
        'ON quality_pack_cache(cache_key, state)',
        'CREATE INDEX IF NOT EXISTS quality_pack_source_candidate '
        'ON quality_pack_sources(candidate_url, content_key)',
        'CREATE INDEX IF NOT EXISTS route_performance_date '
        'ON route_performance(recorded_at DESC)',
        'CREATE INDEX IF NOT EXISTS sql_performance_date '
        'ON sql_performance(recorded_at DESC)',
        'CREATE INDEX IF NOT EXISTS ddl_info_updated_status '
        'ON ddl_info(updated_date DESC, status)',
        'CREATE INDEX IF NOT EXISTS snatched_date_status '
        'ON snatched(DateAdded DESC, Status)',
    )
    for statement in indexes:
        connection.execute(statement)


MIGRATIONS = (
    Migration(
        1,
        'fork_runtime_schema',
        _checksum(_migration_001_fork_runtime_schema),
        _migration_001_fork_runtime_schema,
    ),
)


def _validate_migrations(migrations):
    versions = [migration.version for migration in migrations]
    if versions != sorted(versions) or len(versions) != len(set(versions)):
        raise MigrationError('migrations must have unique ascending versions')
    if any(version < 1 for version in versions):
        raise MigrationError('migration versions must be positive integers')
    if versions != list(range(1, len(versions) + 1)):
        raise MigrationError('migration versions must be contiguous from 1')
    names = [migration.name for migration in migrations]
    if len(names) != len(set(names)):
        raise MigrationError('migration names must be unique')


def _load_applied(connection):
    if not _table_exists(connection, MIGRATION_TABLE):
        return {}
    return {
        int(row[0]): {'name': row[1], 'checksum': row[2]}
        for row in connection.execute(
            'SELECT version,name,checksum FROM schema_migrations ORDER BY version'
        )
    }


def _quick_check(connection):
    result = connection.execute('PRAGMA quick_check').fetchone()
    if result is None or result[0] != 'ok':
        raise MigrationError(
            'database quick_check failed: %s'
            % (result[0] if result else 'no result')
        )


def _backup(connection, database_path, backup_dir, target_version):
    if not database_path or database_path == ':memory:' or not backup_dir:
        return None
    database_path = os.path.realpath(database_path)
    if not os.path.isfile(database_path):
        return None
    os.makedirs(backup_dir, exist_ok=True)
    destination = os.path.join(
        os.path.realpath(backup_dir),
        '%s.pre-schema-v%03d.backup'
        % (os.path.basename(database_path), target_version),
    )
    temporary = destination + '.tmp'
    if os.path.exists(temporary):
        os.unlink(temporary)
    snapshot = None
    try:
        snapshot = sqlite3.connect(temporary)
        connection.backup(snapshot)
        _quick_check(snapshot)
        snapshot.commit()
    except Exception:
        if snapshot is not None:
            snapshot.close()
            snapshot = None
        try:
            if os.path.exists(temporary):
                os.unlink(temporary)
        except OSError:
            pass
        raise
    finally:
        if snapshot is not None:
            snapshot.close()
    os.replace(temporary, destination)
    shutil.copystat(database_path, destination)
    return destination


def _run(connection, database_path=None, backup_dir=None, migrations=None):
    """Apply every pending migration and return its versions and backup path.

    Callers must provide a raw ``sqlite3.Connection`` with no active
    transaction.  Each migration is atomic and is inserted in the ledger in
    the same transaction as its schema changes.
    """
    migrations = tuple(MIGRATIONS if migrations is None else migrations)
    _validate_migrations(migrations)
    if connection.in_transaction:
        raise MigrationError('cannot migrate inside an existing transaction')

    applied = _load_applied(connection)
    known = {migration.version: migration for migration in migrations}
    unknown = sorted(set(applied) - set(known))
    if unknown:
        raise MigrationError(
            'database contains newer or unknown migration version(s): %s'
            % ', '.join(str(version) for version in unknown)
        )
    if applied and sorted(applied) != list(range(1, max(applied) + 1)):
        raise MigrationError('database migration ledger contains a version gap')
    for version, recorded in applied.items():
        expected = known[version]
        if (
            recorded['name'] != expected.name
            or recorded['checksum'] != expected.checksum
        ):
            raise MigrationError(
                'migration %s does not match its recorded name/checksum'
                % version
            )

    pending = [
        migration for migration in migrations if migration.version not in applied
    ]
    if not pending:
        return {'applied': [], 'backup_path': None}

    _quick_check(connection)
    backup_path = _backup(
        connection,
        database_path,
        backup_dir,
        pending[-1].version,
    )
    connection.execute(
        'CREATE TABLE IF NOT EXISTS schema_migrations('
        'version INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, '
        'checksum TEXT NOT NULL, applied_at TEXT NOT NULL)'
    )
    connection.commit()

    completed = []
    for migration in pending:
        try:
            connection.execute('BEGIN IMMEDIATE')
            migration.apply(connection)
            _quick_check(connection)
            connection.execute(
                'INSERT INTO schema_migrations(version,name,checksum,applied_at) '
                'VALUES(?,?,?,?)',
                [
                    migration.version,
                    migration.name,
                    migration.checksum,
                    datetime.datetime.now(datetime.timezone.utc).isoformat(),
                ],
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        completed.append(migration.version)
    return {'applied': completed, 'backup_path': backup_path}


def run(connection, database_path=None, backup_dir=None, migrations=None):
    """Run pending migrations and normalize every unsafe failure.

    Mylar's legacy startup path historically logged arbitrary database errors
    and continued.  Converting all runner failures to ``MigrationError`` keeps
    schema failures on the explicit fail-closed path while preserving the
    original exception as ``__cause__`` for diagnostics.
    """
    try:
        return _run(
            connection,
            database_path=database_path,
            backup_dir=backup_dir,
            migrations=migrations,
        )
    except MigrationError:
        raise
    except Exception as error:
        raise MigrationError('schema migration failed: %s' % error) from error
