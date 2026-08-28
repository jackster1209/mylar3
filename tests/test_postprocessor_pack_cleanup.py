import queue
import sqlite3
import zipfile

import mylar
from mylar import PostProcessor


def test_pack_cover_detection_recognizes_provider_variant_files():
    assert PostProcessor._cover_only_release({
        'series_name': 'Infinity Gauntlet',
        'comicfilename': (
            'Infinity Gauntlet 001 (2015) (Skottie Young variant).cbz'
        ),
        'sub': None,
    })
    assert PostProcessor._cover_only_release({
        'series_name': 'Teen Titans',
        'comicfilename': 'Teen Titans 030 (VC - Alex Garner).cbz',
        'sub': None,
    })
    assert not PostProcessor._cover_only_release({
        'series_name': 'Infinity Gauntlet',
        'comicfilename': 'Infinity Gauntlet 001 (2015) (digital).cbz',
        'sub': None,
    })


def test_completed_ddl_pack_cleanup_removes_scoped_extraction(tmp_path):
    pack = tmp_path / 'Justice League Dark [__471257__]'
    pack.mkdir()
    (pack / 'duplicate.cbz').write_bytes(b'duplicate')

    assert PostProcessor._cleanup_completed_ddl_pack(str(pack), str(tmp_path))
    assert not pack.exists()


def test_completed_ddl_pack_cleanup_refuses_cache_root(tmp_path):
    assert not PostProcessor._cleanup_completed_ddl_pack(
        str(tmp_path), str(tmp_path)
    )
    assert tmp_path.exists()


def test_completed_ddl_pack_cleanup_refuses_unscoped_or_external_path(tmp_path):
    cache = tmp_path / 'cache'
    cache.mkdir()
    unscoped = cache / 'ordinary-folder'
    unscoped.mkdir()
    external = tmp_path / 'Outside [__issue__]'
    external.mkdir()

    assert not PostProcessor._cleanup_completed_ddl_pack(
        str(unscoped), str(cache)
    )
    assert not PostProcessor._cleanup_completed_ddl_pack(
        str(external), str(cache)
    )
    assert unscoped.exists()
    assert external.exists()


def test_ddl_pack_cleanup_requires_every_archive_member_to_be_accounted_for():
    assert PostProcessor._ddl_pack_is_fully_accounted(750, 750)
    assert not PostProcessor._ddl_pack_is_fully_accounted(653, 750)
    assert not PostProcessor._ddl_pack_is_fully_accounted(0, 0)
    assert not PostProcessor._ddl_pack_is_fully_accounted(None, 750)


def test_quality_upgrade_preserves_multi_file_pack_for_later_issues():
    assert PostProcessor._preserve_quality_pack_cache(True, 42)
    assert not PostProcessor._preserve_quality_pack_cache(True, 1)
    assert not PostProcessor._preserve_quality_pack_cache(False, 42)


def test_explicit_extras_manifest_without_standard_issues_is_suppressible():
    filelist = {
        'comiccount': 4,
        'comiclist': [
            {
                'comicfilename': 'Example - Book One (Digital).cbr',
                'issue_number': 'One', 'issueid': None,
            },
            {
                'comicfilename': 'Example Essentials 001.cbr',
                'issue_number': '1', 'issueid': None,
            },
            {
                'comicfilename': 'Example TPB Extras.cbr',
                'issue_number': None, 'issueid': None,
            },
            {
                'comicfilename': 'Example Movie Script.pdf',
                'issue_number': None, 'issueid': None,
            },
        ],
    }

    assert PostProcessor._quality_manifest_has_no_standard_issues(
        filelist, 'Example - Extras.zip', '/cache/Example - Extras[__1__]'
    )


def test_extras_manifest_with_standard_issue_is_not_suppressed():
    filelist = {
        'comiccount': 2,
        'comiclist': [
            {
                'comicfilename': 'Example Extras Sketchbook.cbr',
                'issue_number': None, 'issueid': None,
            },
            {
                'comicfilename': 'Example #002.cbr',
                'issue_number': '2', 'issueid': None,
            },
        ],
    }

    assert not PostProcessor._quality_manifest_has_no_standard_issues(
        filelist, 'Example - Extras.zip', '/cache/Example - Extras[__1__]'
    )


def test_ddl_pack_scope_ingests_all_confidently_matched_members():
    assert PostProcessor._ddl_pack_issue_in_scope(
        True, True, 10, 'Snatched'
    )
    assert PostProcessor._ddl_pack_issue_in_scope(
        True, True, 10, 'Skipped'
    )
    assert PostProcessor._ddl_pack_issue_in_scope(
        True, True, 10, 'Downloaded', active_quality_upgrade=True
    )
    assert PostProcessor._ddl_pack_issue_in_scope(
        False, False, 10, 'Skipped'
    )


def test_shared_cache_root_is_never_treated_as_disposable(tmp_path):
    cache = tmp_path / 'cache'
    cache.mkdir()

    assert PostProcessor._is_shared_cache_root(str(cache), str(cache))
    assert not PostProcessor._is_shared_cache_root(
        str(cache / 'download'), str(cache)
    )


def test_ddl_pack_cleanup_expects_pending_files_until_pack_finishes(tmp_path):
    assert PostProcessor._is_ddl_pack_cleanup(True, None, '42488')
    assert not PostProcessor._is_ddl_pack_cleanup(True, '290431', '42488')
    assert not PostProcessor._is_ddl_pack_cleanup(False, None, '42488')

    pack = tmp_path / 'Fables 021-040[__96121__]'
    pack.mkdir()
    assert PostProcessor._is_ddl_pack_cleanup(
        True, '96121', '9723', str(pack)
    )


def test_metadata_failure_does_not_mark_post_processing_failed():
    processor = PostProcessor.PostProcessor.__new__(PostProcessor.PostProcessor)
    processor.failed_files = 0
    processor.metadata_failed_files = 0

    processor._record_metadata_failure()

    assert processor.metadata_failed_files == 1
    assert processor.failed_files == 0


def test_manual_metadata_failure_uses_manual_source_without_auto_pp_directory():
    manual = {'ComicLocation': '/cache/Y - The Last Man #019.cbr'}

    assert PostProcessor._metadata_failure_path(manual) == manual['ComicLocation']


def test_metadata_gate_failure_stops_before_library_publication(tmp_path):
    source = tmp_path / 'cache' / 'Issue 001.cbz'
    source.parent.mkdir()
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('001.jpg', b'page')
    library_path = tmp_path / 'library' / source.name

    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    connection.executescript(
        """
        CREATE TABLE acquisition_validation(
          IssueID TEXT PRIMARY KEY, ComicID TEXT, path TEXT, archive_ok INTEGER,
          metadata_ok INTEGER, page_count INTEGER, status TEXT, reason TEXT,
          validated_at TEXT);
        CREATE TABLE issues(IssueID TEXT PRIMARY KEY, Status TEXT);
        CREATE TABLE snatched(IssueID TEXT, Status TEXT);
        CREATE TABLE ddl_info(ID TEXT PRIMARY KEY, status TEXT);
        INSERT INTO issues VALUES('issue-1', 'Snatched');
        INSERT INTO snatched VALUES('issue-1', 'Snatched');
        INSERT INTO ddl_info VALUES('ddl-1', 'Completed');
        """
    )

    class Database:
        def action(self, query, args=None):
            cursor = connection.execute(query, args or [])
            connection.commit()
            return cursor

        def upsert(self, table, values, controls):
            fields = dict(controls, **values)
            columns = list(fields)
            key = next(iter(controls))
            connection.execute(
                'INSERT INTO %s (%s) VALUES (%s) ON CONFLICT(%s) DO UPDATE SET %s'
                % (
                    table,
                    ','.join(columns),
                    ','.join('?' for _ in columns),
                    key,
                    ','.join('%s=excluded.%s' % (column, column) for column in values),
                ),
                [fields[column] for column in columns],
            )
            connection.commit()

    processor = PostProcessor.PostProcessor.__new__(PostProcessor.PostProcessor)
    processor.failed_files = 0
    processor.metadata_failed_files = 0
    processor.download_info = {'provider': 'DDL', 'id': 'ddl-1'}
    processor.valreturn = []
    processor.log = ''
    processor.queue = queue.Queue()

    processor._abort_metadata_failure(
        Database(), str(source), 'issue-1', 'comic-1'
    )

    result = processor.queue.get_nowait()[0]
    assert result['mode'] == 'stop'
    assert source.exists()
    assert not library_path.exists()
    assert connection.execute(
        "SELECT Status FROM issues WHERE IssueID='issue-1'"
    ).fetchone()[0] == 'Failed'
    assert connection.execute(
        "SELECT status FROM ddl_info WHERE ID='ddl-1'"
    ).fetchone()[0] == 'Failed'


def test_ddl_pack_notifications_are_collapsed_to_one_summary():
    processor = PostProcessor.PostProcessor.__new__(PostProcessor.PostProcessor)
    processor.deferred_notifications = [
        {
            'series': 'Fables',
            'issue': '#60',
            'annchk': 'no',
            'module': '[POST-PROCESSING]',
        },
        {
            'series': 'Fables',
            'issue': '#41',
            'annchk': 'no',
            'module': '[POST-PROCESSING]',
        },
        {
            'series': 'Fables',
            'issue': '#42',
            'annchk': 'no',
            'module': '[POST-PROCESSING]',
        },
    ]
    sent = []
    processor.sendnotify = lambda *args, **kwargs: sent.append((args, kwargs))

    processor._flush_deferred_notifications()

    assert len(sent) == 1
    assert sent[0][1]['summary'] == 'Fables #41-60 (3 issues)'
    assert processor.deferred_notifications == []


def test_ddl_pack_notification_summarizes_shared_issue_metadata():
    processor = PostProcessor.PostProcessor.__new__(PostProcessor.PostProcessor)
    processor.deferred_notifications = [
        {
            'series': 'Fables',
            'issue': '#41',
            'issueid': '41',
            'annchk': 'no',
            'module': '[POST-PROCESSING]',
            'issue_notification': {
                'published_date': '2005-11-01',
                'facts': {
                    'Issue title': 'The Dark Ages',
                    'Publisher': 'DC Comics · Vertigo',
                    'Volume': '2002 series',
                    'Published': 'Nov 1, 2005',
                    'Format': 'Print',
                },
            },
        },
        {
            'series': 'Fables',
            'issue': '#42',
            'issueid': '42',
            'annchk': 'no',
            'module': '[POST-PROCESSING]',
            'issue_notification': {
                'published_date': '2005-12-01',
                'facts': {
                    'Issue title': 'Arabian Nights',
                    'Publisher': 'DC Comics · Vertigo',
                    'Volume': '2002 series',
                    'Published': 'Dec 1, 2005',
                    'Format': 'Print',
                },
            },
        },
    ]
    sent = []
    processor.sendnotify = lambda *args, **kwargs: sent.append((args, kwargs))

    processor._flush_deferred_notifications()

    facts = sent[0][1]['notification_context']['facts']
    assert facts == {
        'Publisher': 'DC Comics · Vertigo',
        'Volume': '2002 series',
        'Format': 'Print',
        'Published': 'Nov 1, 2005 → Dec 1, 2005',
    }


def test_quality_notification_enrichment_cannot_fail_a_completed_import(
    monkeypatch,
):
    processor = PostProcessor.PostProcessor.__new__(PostProcessor.PostProcessor)
    monkeypatch.setattr(
        PostProcessor.quality,
        'completed_upgrade_notification',
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('summary')),
    )
    monkeypatch.setattr(PostProcessor.logger, 'warn', lambda *args, **kwargs: None)

    assert processor._remember_quality_notification('123', object()) is False
    assert not hasattr(processor, 'quality_notifications')


def test_notification_source_names_the_actual_getcomics_route(monkeypatch):
    class Result:
        @staticmethod
        def fetchone():
            return {'site': 'DDL(GetComics)', 'link_type': 'GC-Pixel'}

    class Database:
        @staticmethod
        def selectone(*args, **kwargs):
            return Result()

    processor = PostProcessor.PostProcessor.__new__(PostProcessor.PostProcessor)
    processor.download_info = {'provider': 'DDL', 'id': 'download-1'}
    monkeypatch.setattr(PostProcessor.db, 'DBConnection', lambda: Database())

    assert processor._notification_source() == 'GetComics · PixelDrain'


def test_notification_source_names_cached_pack_route(monkeypatch):
    class Result:
        @staticmethod
        def fetchone():
            return {'site': 'DDL(GetComics)', 'link_type': 'GC-CachedPack'}

    class Database:
        @staticmethod
        def selectone(*args, **kwargs):
            return Result()

    processor = PostProcessor.PostProcessor.__new__(PostProcessor.PostProcessor)
    processor.download_info = {'provider': 'DDL', 'id': 'quality-cache-1'}
    monkeypatch.setattr(PostProcessor.db, 'DBConnection', lambda: Database())

    assert processor._notification_source() == 'GetComics · cached pack'


def test_normal_quality_rejection_is_not_counted_as_postprocess_failure():
    class Database:
        actions = []

        @classmethod
        def action(cls, query, args=None):
            cls.actions.append((query, args))

    processor = PostProcessor.PostProcessor.__new__(PostProcessor.PostProcessor)
    processor.module = '[TEST]'
    processor.log = ''
    processor.failed_files = 0
    processor.apicall = True
    mylar.APILOCK = True
    processor.valreturn = []
    processor.queue = queue.Queue()
    tidied = []
    processor.tidyup = lambda *args, **kwargs: tidied.append((args, kwargs))

    processor._reject_quality_upgrade(
        Database(), '123', '10', '/cache/member',
        'candidate is not measurably higher resolution',
    )

    result = processor.queue.get_nowait()[0]
    assert processor.failed_files == 0
    assert mylar.APILOCK is False
    assert result['quality_rejected'] is True
    assert result['issueid'] == '123'
    assert tidied[0][0] == ('/cache/member', True)


def test_empty_api_postprocess_releases_global_lock(monkeypatch):
    monkeypatch.setattr(mylar, 'APILOCK', False)
    processor = PostProcessor.PostProcessor.__new__(PostProcessor.PostProcessor)
    processor.apicall = True
    mylar.APILOCK = True

    processor._release_api_lock()

    assert mylar.APILOCK is False
