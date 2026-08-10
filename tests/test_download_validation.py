import sqlite3
import zipfile

import pytest

from mylar import download_validation


@pytest.fixture(autouse=True)
def _log_level(monkeypatch):
    monkeypatch.setattr(download_validation.helpers.mylar, 'LOG_LEVEL', 0, raising=False)


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.execute(
            'CREATE TABLE acquisition_validation(IssueID TEXT PRIMARY KEY, ComicID TEXT, path TEXT, '
            'archive_ok INTEGER, metadata_ok INTEGER, page_count INTEGER, status TEXT, reason TEXT, validated_at TEXT)'
        )

    def upsert(self, table, values, controls):
        fields = dict(controls, **values)
        columns = list(fields)
        self.connection.execute(
            'INSERT INTO acquisition_validation (%s) VALUES (%s) '
            'ON CONFLICT(IssueID) DO UPDATE SET %s'
            % (
                ','.join(columns),
                ','.join('?' for _ in columns),
                ','.join('%s=excluded.%s' % (column, column) for column in values),
            ),
            [fields[column] for column in columns],
        )
        self.connection.commit()


def _archive(path, issueid='1183005', pages=True):
    comicinfo = (
        '<ComicInfo><Series>Superman Annual: Year One Thousand</Series>'
        '<Number>1</Number><Web>https://comicvine.gamespot.com/issue/4000-%s/</Web>'
        '</ComicInfo>' % issueid
    )
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('ComicInfo.xml', comicinfo)
        if pages:
            archive.writestr('001.jpg', b'page')


def test_verified_archive_records_page_and_identity(tmp_path):
    path = tmp_path / 'issue.cbz'
    _archive(path)
    database = Database()
    result = download_validation.validate_and_record(
        str(path),
        '1183005',
        comicid='175267',
        expected_series='Superman Annual: Year One Thousand',
        expected_issue='1',
        require_metadata=True,
        database=database,
    )
    assert result['status']
    row = database.connection.execute('SELECT * FROM acquisition_validation').fetchone()
    assert row['status'] == 'verified'
    assert row['page_count'] == 1
    assert row['metadata_ok'] == 1


def test_wrong_identity_fails_closed(tmp_path):
    path = tmp_path / 'wrong.cbz'
    _archive(path, issueid='999')
    result = download_validation.validate(
        str(path),
        '1183005',
        expected_series='Superman Annual: Year One Thousand',
        expected_issue='1',
        require_metadata=True,
    )
    assert not result['status']
    assert 'ComicVine issue mismatch' in result['reason']


def test_archive_without_pages_is_rejected(tmp_path):
    path = tmp_path / 'empty.cbz'
    _archive(path, pages=False)
    result = download_validation.validate(str(path), '1183005')
    assert not result['status']
    assert result['reason'] == 'archive contains no comic pages'


def test_series_punctuation_is_canonicalized(tmp_path):
    path = tmp_path / 'punctuation.cbz'
    _archive(path)
    result = download_validation.validate(
        str(path),
        '1183005',
        expected_series='Superman Annual - Year One Thousand',
        expected_issue='1.0',
        require_metadata=True,
    )
    assert result['status']


def test_metadata_required_rejects_non_zip_format(tmp_path, monkeypatch):
    path = tmp_path / 'issue.cbr'
    path.write_bytes(b'rar')
    monkeypatch.setattr(
        download_validation.helpers,
        'check_file_condition',
        lambda _path: {'status': True, 'quality': 'valid'},
    )
    result = download_validation.validate(
        str(path), '1183005', require_metadata=True
    )
    assert not result['status']
    assert result['metadata_ok'] is False


def test_validation_failure_closes_snatched_state():
    connection = sqlite3.connect(':memory:')
    connection.execute('CREATE TABLE issues(IssueID TEXT PRIMARY KEY, Status TEXT)')
    connection.execute(
        'CREATE TABLE snatched(IssueID TEXT, Status TEXT)'
    )
    connection.execute("INSERT INTO issues VALUES ('1183005', 'Snatched')")
    connection.execute("INSERT INTO snatched VALUES ('1183005', 'Snatched')")

    class StateDatabase:
        def action(self, query, args=None):
            cursor = connection.execute(query, args or [])
            connection.commit()
            return cursor

    download_validation.mark_failed_state(StateDatabase(), '1183005')
    assert connection.execute('SELECT Status FROM issues').fetchone()[0] == 'Failed'
    assert connection.execute('SELECT Status FROM snatched').fetchone()[0] == 'Failed'


def test_prepublication_failure_is_recorded_even_for_readable_archive(tmp_path):
    path = tmp_path / 'untagged.cbz'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('001.jpg', b'page')
    database = Database()

    result = download_validation.record_failure(
        str(path),
        '1183005',
        comicid='175267',
        reason='requested metadata transformation failed before publication',
        database=database,
    )

    row = database.connection.execute(
        'SELECT * FROM acquisition_validation'
    ).fetchone()
    assert result['status'] is False
    assert result['archive_ok'] is True
    assert row['status'] == 'failed'
    assert row['metadata_ok'] == 0
    assert row['reason'] == result['reason']
