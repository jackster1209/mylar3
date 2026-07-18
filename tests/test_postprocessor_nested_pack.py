from mylar import PostProcessor


def test_explicit_issueid_is_only_applied_to_single_file_download():
    assert PostProcessor._explicit_issueid_for_file(None, 'trigger-1', 1) == 'trigger-1'
    assert PostProcessor._explicit_issueid_for_file(None, 'trigger-1', 12) is None
    assert PostProcessor._explicit_issueid_for_file('parsed-2', 'trigger-1', 12) == 'parsed-2'


def test_nested_comic_file_preserves_extracted_subdirectory(tmp_path):
    pack = tmp_path / 'Pack [__trigger-1__]'
    nested = pack / 'Pack Name'
    nested.mkdir(parents=True)
    comic = nested / 'Example 002 (2024).cbz'
    comic.write_bytes(b'comic-data')
    parsed = {
        'comiclocation': str(pack),
        'sub': nested.name,
        'comicfilename': comic.name,
    }

    assert PostProcessor._nested_comic_file(parsed) == str(comic)


def test_nested_comic_file_rejects_missing_file(tmp_path):
    parsed = {
        'comiclocation': str(tmp_path),
        'sub': 'missing',
        'comicfilename': 'Example 002 (2024).cbz',
    }

    assert PostProcessor._nested_comic_file(parsed) is None
