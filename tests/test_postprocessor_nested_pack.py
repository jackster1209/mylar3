from mylar import PostProcessor


def test_explicit_issueid_is_only_applied_to_single_file_download():
    assert PostProcessor._explicit_issueid_for_file(None, 'trigger-1', 1) == 'trigger-1'
    assert PostProcessor._explicit_issueid_for_file(None, 'trigger-1', 12) is None
    assert PostProcessor._explicit_issueid_for_file('parsed-2', 'trigger-1', 12) == 'parsed-2'


def test_complete_series_allows_only_requested_active_quality_issue(monkeypatch):
    monkeypatch.setattr(
        PostProcessor.quality, 'active_upgrade',
        lambda issueid, database: {'id': 7} if issueid == 'requested' else None,
    )

    assert PostProcessor._quality_upgrade_allows_downloaded_issue(
        object(), {'IssueID': 'requested', 'Status': 'Downloaded'}, 'requested'
    )
    assert not PostProcessor._quality_upgrade_allows_downloaded_issue(
        object(), {'IssueID': 'other', 'Status': 'Downloaded'}, 'requested'
    )
    assert not PostProcessor._quality_upgrade_allows_downloaded_issue(
        object(), {'IssueID': 'requested', 'Status': 'Downloaded'}, 'other'
    )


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


def test_cover_only_release_checks_filename_and_subdirectory():
    assert PostProcessor._cover_only_release({
        'series_name': 'New Avengers',
        'comicfilename': (
            'New Avengers 001 (Blank Cover Variant) (Cover ONLY).cbz'
        ),
        'sub': 'Variant Covers',
    })
    assert PostProcessor._cover_only_release({
        'series_name': 'Example Covers Only',
        'comicfilename': 'Example 001.cbz',
        'sub': None,
    })
    assert not PostProcessor._cover_only_release({
        'series_name': 'New Avengers',
        'comicfilename': 'New Avengers 001 (Digital).cbr',
        'sub': None,
    })


def test_quality_pack_extra_release_skips_variant_cover_directories():
    assert PostProcessor._quality_pack_extra_release({
        'series_name': 'New Avengers',
        'comicfilename': 'New Avengers 001 (6 covers).cbr',
        'sub': 'Variant Covers',
    })
    assert not PostProcessor._quality_pack_extra_release({
        'series_name': 'New Avengers',
        'comicfilename': 'New Avengers 001 (Digital).cbr',
        'sub': None,
    })
