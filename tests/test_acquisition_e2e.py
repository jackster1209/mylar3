"""Deterministic queue -> provider -> download -> library acceptance test."""

from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import queue
import threading
import zipfile

from PIL import Image

import mylar
from mylar import (
    PostProcessor,
    config,
    db,
    getcomics,
    process,
    provider_outcomes,
    quality,
    updater,
)
from mylar.queues import ddl as ddl_queue
from mylar.queues import postprocess as postprocess_queue
from mylar.queues import search as search_queue
from mylar.release_identity import ReleaseIdentity


COMIC_ID = 'fixture-comic'
ISSUE_ID = '9900001'
SECOND_ISSUE_ID = '9900002'
SERIES = 'Pipeline Fixture'
ISSUE_NUMBER = '1'
SERIES_YEAR = '2026'
CANDIDATE_URL = 'https://fixture.invalid/pipeline-fixture-1-2026'
PACK_CANDIDATE_URL = 'https://fixture.invalid/pipeline-fixture-1-2-2026'


def _comic_archive(
    issueid=ISSUE_ID,
    issue_number=ISSUE_NUMBER,
    dimensions=(1200, 1800),
    series=SERIES,
):
    page = BytesIO()
    Image.new('RGB', dimensions, 'white').save(page, format='JPEG')
    page_bytes = page.getvalue()
    result = BytesIO()
    with zipfile.ZipFile(result, 'w') as archive:
        archive.writestr(
            'ComicInfo.xml',
            '<ComicInfo><Series>%s</Series><Number>%s</Number><Year>%s</Year>'
            '<Web>https://comicvine.gamespot.com/issue/4000-%s/</Web>'
            '</ComicInfo>' % (series, issue_number, SERIES_YEAR, issueid),
        )
        for page_number in range(1, 6):
            archive.writestr('%03d.jpg' % page_number, page_bytes)
    return result.getvalue()


def _provider_pack(path, archive_bytes=None, member=None):
    member = member or '%s 001 (%s).cbz' % (SERIES, SERIES_YEAR)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr(member, archive_bytes or _comic_archive())
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo(member)
    return member, info.CRC, info.file_size


class _RangeHandler(BaseHTTPRequestHandler):
    payload = b''

    def _headers(self, status, start=0, end=None):
        end = len(self.payload) - 1 if end is None else end
        self.send_response(status)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Type', 'application/zip')
        self.send_header('Content-Length', str(max(0, end - start + 1)))
        if status == 206:
            self.send_header(
                'Content-Range',
                'bytes %s-%s/%s' % (start, end, len(self.payload)),
            )
        self.end_headers()

    def do_HEAD(self):
        self._headers(200)

    def do_GET(self):
        requested = self.headers.get('Range')
        if not requested:
            self._headers(200)
            self.wfile.write(self.payload)
            return
        units, value = requested.split('=', 1)
        assert units == 'bytes'
        start_text, end_text = value.split('-', 1)
        if start_text:
            start = int(start_text)
            end = int(end_text) if end_text else len(self.payload) - 1
        else:
            length = int(end_text)
            start = max(0, len(self.payload) - length)
            end = len(self.payload) - 1
        end = min(end, len(self.payload) - 1)
        if start > end:
            self.send_response(416)
            self.send_header('Content-Range', 'bytes */%s' % len(self.payload))
            self.end_headers()
            return
        self._headers(206, start, end)
        self.wfile.write(self.payload[start:end + 1])

    def log_message(self, _format, *_args):
        return


class _LocalProvider:
    """Fake only discovery; use Mylar's real accepted-candidate handoff."""

    def __init__(self, member, crc, size):
        self.archive_url = None
        self.member = member
        self.crc = crc
        self.size = size

    def search(self, issueid, **_kwargs):
        assert issueid == ISSUE_ID
        identity = ReleaseIdentity(
            SERIES, ISSUE_NUMBER, year=SERIES_YEAR, volume='1'
        )
        provider_outcomes.record(
            ISSUE_ID,
            identity.key,
            'DDL(GetComics)',
            'found',
            'local deterministic provider fixture',
            source_key='local-range-archive',
        )
        entry = {
            'remote_zip_url': self.archive_url,
            'remote_zip_member': self.member,
            'remote_zip_crc': self.crc,
            'remote_zip_member_size': self.size,
            'filename': self.member,
            'series': SERIES,
            'year': SERIES_YEAR,
            'size': str(self.size),
        }
        comicinfo = [{
            'ComicID': COMIC_ID,
            'IssueID': ISSUE_ID,
            'ComicName': SERIES,
            'ComicYear': SERIES_YEAR,
            'IssueNumber': ISSUE_NUMBER,
            'booktype': 'Print',
            'pack': False,
            'pack_numbers': None,
            'pack_issuelist': None,
            'oneoff': False,
            'entry': entry,
        }]
        result = getcomics.GC(
            comicid=COMIC_ID, issueid=ISSUE_ID, oneoff=False
        ).queue_remote_zip_download(
            'fixture-release',
            'https://fixture.invalid/release',
            comicinfo,
            None,
            entry,
        )
        assert result['success'] is True
        updater.nzblog(
            ISSUE_ID,
            self.member,
            SERIES,
            id='fixture-release',
            prov='DDL(GetComics)',
        )
        assert updater.foundsearch(
            COMIC_ID,
            ISSUE_ID,
            provider='DDL(GetComics)',
            module='[E2E-PROVIDER]',
            quality_upgrade=bool(_kwargs.get('upgrade')),
        ) is not False
        return {'status': True, 'info': result}


class _ImmediateThread:
    """Run PostProcessor work inline while retaining its public queue route."""

    def __init__(self, target=None, args=(), kwargs=None, **_ignored):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

    def start(self):
        if self.target:
            self.target(*self.args, **self.kwargs)

    def join(self):
        return None


class _SettledClock:
    """Make freshly downloaded fixtures appear safely quiescent."""

    @staticmethod
    def time():
        return __import__('time').time() + 20

    @staticmethod
    def sleep(_seconds):
        return None


def _configure_runtime(monkeypatch, tmp_path):
    data_dir = tmp_path / 'config'
    download_dir = tmp_path / 'downloads'
    library_dir = tmp_path / 'library' / SERIES
    secure_dir = data_dir / '.secure'
    for path in (data_dir, download_dir, library_dir, secure_dir):
        path.mkdir(parents=True, exist_ok=True)

    runtime = config.Config(str(data_dir / 'config.ini'))
    runtime.config_vals()
    settings = {
        'ALT_PULL': 0,
        'ANNUALS_ON': True,
        'BACKUP_LOCATION': None,
        'CACHE_DIR': str(data_dir / 'cache'),
        'CBR2CBZ_ONLY': False,
        'COPY2ARCDIR': False,
        'DDL_AUTORESUME': False,
        'DDL_LOCATION': str(download_dir),
        'DESTINATION_DIR': str(library_dir.parent),
        'DYNAMIC_UPDATE': 3,
        'ENABLE_EXTRA_SCRIPTS': False,
        'ENABLE_META': False,
        'ENABLE_PRE_SCRIPTS': False,
        'ENFORCE_PERMS': False,
        'FILE_FORMAT': '$Series $Issue ($Year)',
        'FILE_OPTS': 'move',
        'IGNORE_COVERS': True,
        'IGNORE_SEARCH_WORDS': [],
        'LOWERCASE_FILENAMES': False,
        'OLDCONFIG_VERSION': None,
        'POST_PROCESSING': True,
        'RENAME_FILES': False,
        'REPLACE_SPACES': False,
        'SECURE_DIR': str(secure_dir),
        'SEND2READ': False,
        'SNATCHEDTORRENT_NOTIFY': False,
        'WEEKFOLDER': False,
    }
    for name, value in settings.items():
        setattr(runtime, name, value)

    monkeypatch.setattr(mylar, 'CONFIG', runtime)
    monkeypatch.setattr(mylar, 'DATA_DIR', str(data_dir))
    monkeypatch.setattr(mylar, 'DB_FILE', str(data_dir / 'mylar.db'))
    monkeypatch.setattr(mylar, 'CACHE_DIR', str(download_dir), raising=False)
    monkeypatch.setattr(mylar, 'PROG_DIR', str(Path(__file__).parents[1]))
    monkeypatch.setattr(mylar, 'SYS_ENCODING', 'UTF-8')
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 0)
    monkeypatch.setattr(mylar, 'SEARCHLOCK', False, raising=False)
    monkeypatch.setattr(mylar, 'DDL_LOCK', False, raising=False)
    monkeypatch.setattr(mylar, 'APILOCK', False, raising=False)
    monkeypatch.setattr(mylar, 'USE_SABNZBD', False)
    monkeypatch.setattr(mylar, 'USE_NZBGET', False)
    monkeypatch.setattr(mylar, 'SEARCH_QUEUE', queue.Queue(), raising=False)
    monkeypatch.setattr(mylar, 'DDL_QUEUE', queue.Queue(), raising=False)
    monkeypatch.setattr(mylar, 'PP_QUEUE', queue.Queue(), raising=False)
    monkeypatch.setattr(mylar, 'DDL_QUEUED', [], raising=False)
    monkeypatch.setattr(mylar, 'PACK_ISSUEIDS_DONT_QUEUE', {}, raising=False)
    monkeypatch.setattr(mylar.helpers, 'upgrade_dynamic', lambda: None)
    monkeypatch.setenv('MYLAR_DDL_WORKERS', '1')

    mylar.dbcheck()
    database = db.DBConnection()
    database.action(
        'INSERT INTO comics('
        'ComicID,ComicName,ComicSortName,ComicYear,Status,Have,Total,'
        'ComicPublisher,ComicLocation,ComicPublished,LatestIssue,'
        'intLatestIssue,LatestDate,AlternateSearch,ComicVersion,'
        'AlternateFileName,Type,DynamicComicName,AllowPacks,AgeRating) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        [
            COMIC_ID, SERIES, SERIES, SERIES_YEAR, 'Active', 0, 1,
            'Fixture Press', str(library_dir), 'Continuing', ISSUE_NUMBER,
            1000, '%s-08-01' % SERIES_YEAR, None, None, None, 'Print',
            SERIES, '0', 'Unknown',
        ],
    )
    database.action(
        'INSERT INTO issues('
        'IssueID,ComicName,IssueName,Issue_Number,DateAdded,Status,Type,'
        'ComicID,ReleaseDate,IssueDate,DigitalDate,Int_IssueNumber) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
        [
            ISSUE_ID, SERIES, 'The Pipeline', ISSUE_NUMBER, '%s-08-01' % SERIES_YEAR,
            'Wanted', 'Print', COMIC_ID, '%s-08-01' % SERIES_YEAR,
            '%s-08-01' % SERIES_YEAR, '%s-08-01' % SERIES_YEAR, 1000,
        ],
    )
    return database, download_dir, library_dir


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _seed_downloaded_issue(
    database,
    library_dir,
    issueid=ISSUE_ID,
    issue_number=ISSUE_NUMBER,
    candidate_url=CANDIDATE_URL,
    candidate_title=None,
):
    filename = '%s %03d (%s).cbz' % (
        SERIES,
        int(issue_number),
        SERIES_YEAR,
    )
    path = library_dir / filename
    path.write_bytes(_comic_archive(
        issueid=issueid,
        issue_number=issue_number,
        dimensions=(600, 900),
    ))
    database.action(
        "UPDATE issues SET Status='Downloaded',Location=? WHERE IssueID=?",
        [filename, str(issueid)],
    )
    quality.record_archive_quality(
        str(path),
        issueid,
        comicid=COMIC_ID,
        database=database,
        extra={
            'ownership_status': 'tracked_primary',
            'canonical_path': str(path),
            'local_comparison': 'canonical',
        },
    )
    database.action(
        'UPDATE library_quality SET upgrade_action=?,available_count=1,'
        'candidate_title=?,candidate_url=?,candidate_provider=?,automation_status=? '
        'WHERE path=?',
        [
            'upgrade_first',
            candidate_title or '%s #%s (%s)' % (
                SERIES, issue_number, SERIES_YEAR
            ),
            candidate_url,
            'DDL(GetComics)',
            'available',
            str(path),
        ],
    )
    return path, _sha256(path)


def _run_search_and_download(monkeypatch, provider_zip, provider):
    """Run the real search and DDL workers against a local range server."""
    _RangeHandler.payload = provider_zip.read_bytes()
    server = HTTPServer(('127.0.0.1', 0), _RangeHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    provider.archive_url = (
        'http://127.0.0.1:%s/provider.zip' % server.server_port
    )

    monkeypatch.setattr(mylar.search, 'searchforissue', provider.search)
    monkeypatch.setattr(search_queue.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(ddl_queue.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(getcomics.GC, 'cookie_receipt', lambda self: None)

    mylar.SEARCH_QUEUE.put('exit')
    search_queue.search_queue(mylar.SEARCH_QUEUE)
    database = db.DBConnection()
    status_after_search = database.selectone(
        'SELECT Status FROM issues WHERE IssueID=?', [ISSUE_ID]
    ).fetchone()['Status']

    mylar.DDL_QUEUE.put('exit')
    try:
        ddl_queue.ddl_downloader(mylar.DDL_QUEUE)
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)
    return status_after_search


def _run_postprocessor(monkeypatch):
    """Drain the public post-processing queue deterministically."""
    monkeypatch.setattr(postprocess_queue.time, 'sleep', lambda _seconds: None)
    monkeypatch.setattr(PostProcessor, 'time', _SettledClock)
    monkeypatch.setattr(process.threading, 'Thread', _ImmediateThread)
    mylar.PP_QUEUE.put('exit')
    postprocess_queue.postprocess_main(mylar.PP_QUEUE)


def test_wanted_issue_runs_through_real_workers_into_library(
    monkeypatch, tmp_path
):
    database, download_dir, library_dir = _configure_runtime(
        monkeypatch, tmp_path
    )
    provider_zip = tmp_path / 'provider.zip'
    member, crc, size = _provider_pack(provider_zip)
    provider = _LocalProvider(member, crc, size)

    assert search_queue.enqueue_search({
        'comicname': SERIES,
        'seriesyear': SERIES_YEAR,
        'issuenumber': ISSUE_NUMBER,
        'issueid': ISSUE_ID,
        'comicid': COMIC_ID,
        'booktype': 'Print',
        'manual': False,
        'allow_packs': False,
    })
    assert _run_search_and_download(
        monkeypatch, provider_zip, provider
    ) == 'Snatched'

    assert mylar.PP_QUEUE.qsize() == 1
    assert database.selectone(
        'SELECT status FROM ddl_info WHERE issueid=?', [ISSUE_ID]
    ).fetchone()['status'] == 'Completed'

    _run_postprocessor(monkeypatch)

    issue = database.selectone(
        'SELECT Status,Location FROM issues WHERE IssueID=?', [ISSUE_ID]
    ).fetchone()
    assert issue['Status'] == 'Downloaded'
    published = library_dir / issue['Location']
    assert published.is_file()
    assert not list(download_dir.glob('*.cbz'))

    validation = database.selectone(
        'SELECT status,archive_ok,page_count,path FROM acquisition_validation '
        'WHERE IssueID=?', [ISSUE_ID]
    ).fetchone()
    assert dict(validation) == {
        'status': 'verified',
        'archive_ok': 1,
        'page_count': 5,
        'path': issue['Location'],
    }
    job = database.selectone(
        "SELECT state,result FROM background_jobs WHERE job_key=?",
        ['acquire:%s' % ISSUE_ID],
    ).fetchone()
    assert job['state'] == 'completed'
    assert json.loads(job['result'])['status'] == 'found'
    assert database.selectone(
        'SELECT outcome FROM provider_outcomes WHERE IssueID=?', [ISSUE_ID]
    ).fetchone()['outcome'] == 'found'
    assert database.selectone(
        'SELECT Status FROM snatched WHERE IssueID=?', [ISSUE_ID]
    ).fetchone()['Status'] == 'Post-Processed'


def test_quality_upgrade_download_is_verified_and_replaces_baseline(
    monkeypatch, tmp_path
):
    database, _download_dir, library_dir = _configure_runtime(
        monkeypatch, tmp_path
    )
    baseline, baseline_hash = _seed_downloaded_issue(database, library_dir)

    queued = quality.queue_upgrade(ISSUE_ID, database)
    assert queued['queued'] is True
    assert Path(queued['backup_path']).is_file()
    assert _sha256(queued['backup_path']) == baseline_hash

    provider_zip = tmp_path / 'provider-upgrade.zip'
    member, crc, size = _provider_pack(
        provider_zip,
        archive_bytes=_comic_archive(dimensions=(1200, 1800)),
    )
    assert _run_search_and_download(
        monkeypatch,
        provider_zip,
        _LocalProvider(member, crc, size),
    ) == 'Downloaded'
    _run_postprocessor(monkeypatch)

    issue = database.selectone(
        'SELECT Status,Location FROM issues WHERE IssueID=?', [ISSUE_ID]
    ).fetchone()
    published = library_dir / issue['Location']
    attempt = database.selectone(
        'SELECT state,backup_path,reason,candidate_json '
        'FROM quality_upgrade_attempts WHERE id=?',
        [queued['attempt_id']],
    ).fetchone()
    candidate = json.loads(attempt['candidate_json'])

    assert issue['Status'] == 'Downloaded'
    assert published == baseline
    assert _sha256(published) != baseline_hash
    assert attempt['state'] == 'completed'
    assert 'replacement installed' in attempt['reason']
    assert Path(attempt['backup_path']).is_file()
    assert _sha256(attempt['backup_path']) == baseline_hash
    assert candidate['IssueID'] == ISSUE_ID
    assert candidate['median_short_edge'] == 1200
    assert database.selectone(
        'SELECT status FROM acquisition_validation WHERE IssueID=?',
        [ISSUE_ID],
    ).fetchone()['status'] == 'verified'


def test_bad_quality_upgrade_is_rejected_without_touching_library_copy(
    monkeypatch, tmp_path
):
    database, _download_dir, library_dir = _configure_runtime(
        monkeypatch, tmp_path
    )
    baseline, baseline_hash = _seed_downloaded_issue(database, library_dir)
    queued = quality.queue_upgrade(ISSUE_ID, database)
    backup_path = Path(queued['backup_path'])
    assert backup_path.is_file()

    provider_zip = tmp_path / 'provider-wrong-identity.zip'
    member, crc, size = _provider_pack(
        provider_zip,
        archive_bytes=_comic_archive(
            issueid='9900999',
            dimensions=(1200, 1800),
        ),
    )
    assert _run_search_and_download(
        monkeypatch,
        provider_zip,
        _LocalProvider(member, crc, size),
    ) == 'Downloaded'
    _run_postprocessor(monkeypatch)

    issue = database.selectone(
        'SELECT Status,Location FROM issues WHERE IssueID=?', [ISSUE_ID]
    ).fetchone()
    attempt = database.selectone(
        'SELECT state,reason,backup_path FROM quality_upgrade_attempts WHERE id=?',
        [queued['attempt_id']],
    ).fetchone()

    assert issue['Status'] == 'Downloaded'
    assert library_dir / issue['Location'] == baseline
    assert _sha256(baseline) == baseline_hash
    assert attempt['state'] == 'rejected'
    assert 'ComicInfo IssueID does not match' in attempt['reason']
    assert attempt['backup_path'] == str(backup_path)
    assert not backup_path.exists()
    assert database.selectone(
        'SELECT automation_status FROM library_quality WHERE path=?',
        [str(baseline)],
    ).fetchone()['automation_status'] == 'rejected'


def test_cached_upgrade_pack_fans_out_and_ingests_every_tracked_member(
    monkeypatch, tmp_path
):
    database, download_dir, library_dir = _configure_runtime(
        monkeypatch, tmp_path
    )
    database.action(
        'INSERT INTO issues('
        'IssueID,ComicName,IssueName,Issue_Number,DateAdded,Status,Type,'
        'ComicID,ReleaseDate,IssueDate,DigitalDate,Int_IssueNumber) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
        [
            SECOND_ISSUE_ID, SERIES, 'The Fanout', '2',
            '%s-08-08' % SERIES_YEAR, 'Wanted', 'Print', COMIC_ID,
            '%s-08-08' % SERIES_YEAR, '%s-08-08' % SERIES_YEAR,
            '%s-08-08' % SERIES_YEAR, 2000,
        ],
    )
    database.action(
        "UPDATE comics SET Total=2,LatestIssue='2',intLatestIssue=2000 "
        'WHERE ComicID=?',
        [COMIC_ID],
    )
    pack_title = '%s #1-2 (%s)' % (SERIES, SERIES_YEAR)
    first_path, first_hash = _seed_downloaded_issue(
        database,
        library_dir,
        candidate_url=PACK_CANDIDATE_URL,
        candidate_title=pack_title,
    )
    second_path, second_hash = _seed_downloaded_issue(
        database,
        library_dir,
        issueid=SECOND_ISSUE_ID,
        issue_number='2',
        candidate_url=PACK_CANDIDATE_URL,
        candidate_title=pack_title,
    )

    pack_dir = download_dir / ('%s 001-002 [__fixture-pack__]' % SERIES)
    pack_dir.mkdir()
    first_member = pack_dir / ('%s 001 (%s).cbz' % (SERIES, SERIES_YEAR))
    second_member = pack_dir / ('%s 002 (%s).cbz' % (SERIES, SERIES_YEAR))
    first_member.write_bytes(_comic_archive(dimensions=(1200, 1800)))
    second_member.write_bytes(_comic_archive(
        issueid=SECOND_ISSUE_ID,
        issue_number='2',
        dimensions=(1300, 1950),
    ))
    first_candidate_hash = _sha256(first_member)
    second_candidate_hash = _sha256(second_member)
    manifest = quality._pack_manifest(pack_dir, database)
    resolved_url = 'https://download.fixture.invalid/pack-1-2'
    assert manifest['archive_count'] == 2
    assert quality._bind_pack_source(
        database,
        manifest['content_key'],
        PACK_CANDIDATE_URL,
        resolved_url,
        'fixture-pack-release',
    )
    database.action(
        'INSERT INTO ddl_info('
        'ID,series,year,filename,tmp_filename,issueid,comicid,link,status,'
        'updated_date,mainlink,issues,site,pack,link_type) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        [
            'fixture-pack-download', SERIES, SERIES_YEAR,
            pack_dir.name + '.zip', pack_dir.name + '.zip', ISSUE_ID,
            COMIC_ID, resolved_url, 'Completed', '2026-08-28 12:00',
            resolved_url, '#1 - 2', 'DDL(GetComics)', 1, 'GC-Pack',
        ],
    )

    queued = quality.queue_upgrade(ISSUE_ID, database, batch_limit=10)

    assert queued['queued'] is True
    assert queued['reused_pack'] is True
    assert queued['queued_count'] == 2
    assert mylar.PP_QUEUE.qsize() == 2
    _run_postprocessor(monkeypatch)

    attempts = database.select(
        'SELECT IssueID,state,backup_path,candidate_release_key '
        'FROM quality_upgrade_attempts ORDER BY IssueID'
    )
    assert [(row['IssueID'], row['state']) for row in attempts] == [
        (ISSUE_ID, 'completed'),
        (SECOND_ISSUE_ID, 'completed'),
    ]
    assert all(Path(row['backup_path']).is_file() for row in attempts)
    assert len({row['candidate_release_key'] for row in attempts}) == 2
    assert _sha256(first_path) == first_candidate_hash
    assert _sha256(second_path) == second_candidate_hash
    assert _sha256(first_path) != first_hash
    assert _sha256(second_path) != second_hash
    assert database.selectone(
        "SELECT COUNT(*) AS count FROM acquisition_validation "
        "WHERE status='verified' AND IssueID IN (?,?)",
        [ISSUE_ID, SECOND_ISSUE_ID],
    ).fetchone()['count'] == 2
    cache = database.selectone(
        'SELECT archive_count,state FROM quality_pack_cache WHERE path=?',
        [os.path.realpath(pack_dir)],
    ).fetchone()
    assert tuple(cache) == (2, 'indexed')
    assert not pack_dir.exists()
