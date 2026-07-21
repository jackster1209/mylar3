from mylar import PostProcessor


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
