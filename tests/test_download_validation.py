import sqlite3
import zipfile

import pytest

from mylar import download_validation, workflow_jobs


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

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()


def _archive(path, issueid='1183005', pages=True):
    comicinfo = (
        '<ComicInfo><Series>Superman Annual: Year One Thousand</Series>'
        '<Number>1</Number><Web>https://comicvine.gamespot.com/issue/4000-%s/</Web>'
        '</ComicInfo>' % issueid
    )
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('ComicInfo.xml', comicinfo)
        if pages:
            for page in range(1, 5):
                archive.writestr('%03d.jpg' % page, ('page-%d' % page).encode())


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
    assert row['page_count'] == 4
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
    assert result['reason'] == 'archive contains only 0 comic page(s); minimum is 4'


def test_cover_only_archive_is_rejected(tmp_path):
    path = tmp_path / 'cover-only.cbz'
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('001 Variant Cover.jpg', b'cover')

    result = download_validation.validate(str(path), '1183005')

    assert not result['status']
    assert result['page_count'] == 1
    assert 'minimum is 4' in result['reason']


def test_different_issue_with_identical_pages_is_rejected(tmp_path):
    existing = tmp_path / 'existing.cbz'
    candidate = tmp_path / 'candidate.cbz'
    _archive(existing, issueid='111')
    _archive(candidate, issueid='222')
    database = Database()
    database.connection.execute(
        'CREATE TABLE library_quality('
        'IssueID TEXT, path TEXT, content_fingerprint TEXT, present INTEGER)'
    )
    with zipfile.ZipFile(existing) as archive:
        fingerprint = download_validation.quality.archive_content_fingerprint(
            archive.infolist()
        )
    database.connection.execute(
        'INSERT INTO library_quality VALUES(?,?,?,1)',
        ('111', str(existing), fingerprint),
    )
    database.connection.commit()

    result = download_validation.validate(
        str(candidate),
        '222',
        database=database,
    )

    assert not result['status']
    assert 'different IssueID(s): 111' in result['reason']


def test_short_collected_edition_is_rejected(tmp_path):
    path = tmp_path / 'trade.cbz'
    _archive(path)

    result = download_validation.validate(
        str(path),
        '1183005',
        expected_title='Vol. 3: The Complete Story',
    )

    assert not result['status']
    assert result['reason'] == 'collected edition has only 4 comic pages'


def test_full_collected_edition_is_rejected_for_standard_issue(tmp_path):
    path = tmp_path / 'trade.cbz'
    with zipfile.ZipFile(path, 'w') as archive:
        for page in range(60):
            archive.writestr('%03d.jpg' % page, ('page-%d' % page).encode())

    result = download_validation.validate(
        str(path),
        '986586',
        expected_title='Wonder Woman Vol. 3 - The Villainy of Our Fears (TPB)',
        expected_booktype='Print',
    )

    assert not result['status']
    assert result['reason'] == (
        'provider release is a collected edition, not a standard issue'
    )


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


def test_rejected_ddl_is_persisted_and_requeued_for_another_candidate(
    monkeypatch,
):
    actions = []
    reversed_pack = []
    queued = []

    class RetryDatabase:
        def action(self, query, args=None):
            actions.append((query, args))

    monkeypatch.setattr(
        download_validation.helpers,
        'reverse_the_pack_snatch',
        lambda *args, **kwargs: reversed_pack.append((args, kwargs)),
    )
    monkeypatch.setattr(
        workflow_jobs,
        'enqueue_issue_search_batch',
        lambda issueids, source: queued.append((issueids, source)) or True,
    )

    result = download_validation.retry_rejected_ddl(
        RetryDatabase(), '1183005', '175267', 'release-1'
    )

    assert result is True
    assert "ddl_info SET status='Failed'" in actions[0][0]
    assert "issues SET Status='Wanted'" in actions[1][0]
    assert reversed_pack == [(
        ('release-1', '175267'), {'trigger_issueid': '1183005'}
    )]
    assert queued == [(['1183005'], 'content-validation-failure')]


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
