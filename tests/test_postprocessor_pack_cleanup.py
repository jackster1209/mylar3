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
