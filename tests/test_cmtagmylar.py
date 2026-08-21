from mylar import cmtagmylar
from types import SimpleNamespace
import zipfile
from PIL import Image
from lib.comictaggerlib.options import Options


def test_comictagger_output_redacts_api_credentials():
    output = (
        'https://comicvine.gamespot.com/api/issue/1/'
        '?api_key=super-secret&format=json'
    )

    sanitized = cmtagmylar._sanitize_comictagger_output(output)

    assert 'super-secret' not in sanitized
    assert 'api_key=REDACTED&format=json' in sanitized


def test_comicvine_420_is_identified_as_rate_limit():
    assert cmtagmylar._comicvine_rate_limited(
        '420 Client Error for https://comicvine.gamespot.com/api/issue/1/'
    )
    assert not cmtagmylar._comicvine_rate_limited(
        '500 Client Error for https://comicvine.gamespot.com/api/issue/1/'
    )


def test_comicvine_backoff_expires(monkeypatch):
    monkeypatch.setattr(cmtagmylar, '_comicvine_backoff_until', 0)

    cmtagmylar._start_comicvine_backoff(now=100, seconds=10)

    assert cmtagmylar._comicvine_backoff_active(now=109)
    assert not cmtagmylar._comicvine_backoff_active(now=110)


def test_cbz_skips_archive_conversion():
    assert cmtagmylar._requires_archive_conversion('Issue 001.cbz') is False
    assert cmtagmylar._requires_archive_conversion('Issue 001.CBZ') is False
    assert cmtagmylar._requires_archive_conversion('Issue 001.cbr') is True


def test_mislabeled_zip_cbr_is_atomically_normalized_to_cbz(tmp_path):
    cbr = tmp_path / 'Issue 001.CBR'
    with zipfile.ZipFile(cbr, 'w') as archive:
        archive.writestr('001.jpg', b'image')

    normalized = cmtagmylar._normalize_mislabeled_zip(cbr)

    assert normalized == str(tmp_path / 'Issue 001.cbz')
    assert not cbr.exists()
    assert zipfile.is_zipfile(normalized)


def test_real_cbr_is_not_renamed(tmp_path):
    cbr = tmp_path / 'Issue 001.cbr'
    cbr.write_bytes(b'Rar!\x1a\x07\x00payload')

    assert cmtagmylar._normalize_mislabeled_zip(cbr) == cbr
    assert cbr.exists()


def test_mislabeled_zip_refuses_to_replace_existing_cbz(tmp_path):
    cbr = tmp_path / 'Issue 001.cbr'
    with zipfile.ZipFile(cbr, 'w') as archive:
        archive.writestr('001.jpg', b'image')
    cbz = tmp_path / 'Issue 001.cbz'
    cbz.write_bytes(b'existing')

    try:
        cmtagmylar._normalize_mislabeled_zip(cbr)
    except FileExistsError:
        pass
    else:
        raise AssertionError('existing CBZ was not protected')

    assert cbr.exists()
    assert cbz.read_bytes() == b'existing'


def test_mislabeled_rar_cbz_is_atomically_normalized_to_cbr(
    monkeypatch, tmp_path
):
    cbz = tmp_path / 'Issue 004.cbz'
    cbz.write_bytes(b'Rar!\x1a\x07\x00payload')
    monkeypatch.setattr(
        cmtagmylar,
        '_safe_rar_image_members',
        lambda path: ['%03d.jpg' % number for number in range(1, 5)],
    )

    normalized = cmtagmylar._normalize_mislabeled_rar(cbz)

    assert normalized == str(tmp_path / 'Issue 004.cbr')
    assert not cbz.exists()
    assert (tmp_path / 'Issue 004.cbr').read_bytes().startswith(b'Rar!')


def test_rar_fallback_accepts_complete_warning_extract(monkeypatch, tmp_path):
    cbr = tmp_path / 'Issue 019.cbr'
    cbr.write_bytes(b'Rar! warning archive')
    members = ['Issue 019/%03d.jpg' % number for number in range(1, 5)]
    monkeypatch.setattr(
        cmtagmylar, '_safe_rar_image_members', lambda path: members
    )

    def extract(command, **kwargs):
        destination = command[-1]
        for member in members:
            page = tmp_path / 'page.jpg'
            Image.new('RGB', (4, 4), color='white').save(page)
            target = cmtagmylar.os.path.join(destination, member)
            cmtagmylar.os.makedirs(cmtagmylar.os.path.dirname(target), exist_ok=True)
            cmtagmylar.shutil.copy(page, target)
        return SimpleNamespace(returncode=3, stdout='Total errors: 8')

    monkeypatch.setattr(cmtagmylar.subprocess, 'run', extract)

    converted = cmtagmylar._fallback_rar_to_cbz(cbr, unrar_cmd='unrar')

    assert converted == str(tmp_path / 'Issue 019.cbz')
    with zipfile.ZipFile(converted) as archive:
        assert archive.testzip() is None
        assert len(archive.namelist()) == 4


def test_rar_fallback_rejects_crc_warning(monkeypatch, tmp_path):
    cbr = tmp_path / 'Issue 019.cbr'
    cbr.write_bytes(b'Rar! corrupt archive')
    monkeypatch.setattr(
        cmtagmylar,
        '_safe_rar_image_members',
        lambda path: ['001.jpg', '002.jpg', '003.jpg', '004.jpg'],
    )
    monkeypatch.setattr(
        cmtagmylar.subprocess,
        'run',
        lambda *args, **kwargs: SimpleNamespace(
            returncode=3, stdout='CRC failed in 003.jpg'
        ),
    )

    assert cmtagmylar._fallback_rar_to_cbz(cbr, unrar_cmd='unrar') is None
    assert not (tmp_path / 'Issue 019.cbz').exists()


def test_rar_fallback_uses_cached_error_type_when_module_alias_is_missing(
    monkeypatch, tmp_path
):
    cbr = tmp_path / 'Issue 019.cbr'
    cbr.write_bytes(b'Rar! unreadable archive')

    def unreadable(*args, **kwargs):
        raise cmtagmylar._RARFILE_ERROR('unreadable')

    monkeypatch.setattr(
        cmtagmylar.rarfile,
        'RarFile',
        unreadable,
    )
    monkeypatch.delattr(cmtagmylar.rarfile, 'Error')

    assert cmtagmylar._fallback_rar_to_cbz(cbr, unrar_cmd='unrar') is None


def test_comictagger_version_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(cmtagmylar, '_comictagger_versions', {})

    def check_output(command, stderr):
        calls.append((command, stderr))
        return b'ComicTagger 1.3.5 [test]'

    monkeypatch.setattr(cmtagmylar.subprocess, 'check_output', check_output)

    first = cmtagmylar._comictagger_version('/app/comictagger.py')
    second = cmtagmylar._comictagger_version('/app/comictagger.py')

    assert first == (b'ComicTagger 1.3.5 [test]', '135')
    assert second == first
    assert len(calls) == 1


def test_local_metadata_line_escapes_values_and_avoids_empty_dates():
    line = cmtagmylar._local_metadata_line(
        {
            'series': 'Example, Inc.',
            'issue': '4',
            'year': '2026',
            'month': '05',
            'day': '00',
            'publisher': 'A=B Comics',
            'title': 'One, Two',
            'volume': '2026',
            'web': 'https://comicvine.gamespot.com/issue/4000-123/',
            'notes': '[Issue ID 123]',
        },
        'volume=',
        'storyArcNumber=',
        'ageRating=',
    )

    assert 'series=Example^, Inc.' in line
    assert 'publisher=A^=B Comics' in line
    assert 'title=One^, Two' in line
    assert 'webLink=https://comicvine.gamespot.com/issue/4000-123/' in line
    assert 'day=' not in line
    assert line.count('volume=') == 1

    parsed = Options().parseMetadataFromString(line)
    assert parsed.webLink == 'https://comicvine.gamespot.com/issue/4000-123/'
    assert parsed.notes == '[Issue ID 123]'


def test_local_metadata_notes_include_explicit_comicvine_identifier():
    notes = cmtagmylar._local_metadata_notes('731981')

    assert '[Issue ID 731981]' in notes
    assert 'urn:comicvine:4000-731981' in notes


def test_local_metadata_web_uses_canonical_comicvine_issue_url():
    assert cmtagmylar._local_metadata_web('731981') == (
        'https://comicvine.gamespot.com/issue/4000-731981/'
    )


def test_local_metadata_series_distinguishes_annuals():
    assert cmtagmylar.local_metadata_series('Thor') == 'Thor'
    assert cmtagmylar.local_metadata_series('Thor', annual=True) == 'Thor Annual'
    assert (
        cmtagmylar.local_metadata_series('Thor Annual', annual=True)
        == 'Thor Annual'
    )


def test_validate_tagged_archive_checks_crc_and_matching_comicinfo(tmp_path):
    archive_path = tmp_path / 'Fables 101.cbz'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('001.jpg', b'image')
        archive.writestr(
            'ComicInfo.xml',
            '<ComicInfo><Series>Fables</Series><Number>101</Number></ComicInfo>',
        )

    assert cmtagmylar.validate_tagged_archive(
        archive_path, expected_series='Fables', expected_issue='0101'
    ) == (True, 'valid')
    valid, reason = cmtagmylar.validate_tagged_archive(
        archive_path, expected_series='Fables', expected_issue='102'
    )
    assert valid is False
    assert 'issue mismatch' in reason


def test_validate_tagged_archive_accepts_comictagger_volume_year_suffix(
    tmp_path,
):
    archive_path = tmp_path / 'Immortal She-Hulk 001.cbz'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('001.jpg', b'image')
        archive.writestr(
            'ComicInfo.xml',
            (
                '<ComicInfo><Series>Immortal She-Hulk (2020)</Series>'
                '<Number>1</Number>'
                '<Notes>urn:comicvine:4000-803644</Notes></ComicInfo>'
            ),
        )

    assert cmtagmylar.validate_tagged_archive(
        archive_path,
        expected_series='Immortal She-Hulk',
        expected_issue='1',
        expected_issue_id='803644',
    ) == (True, 'valid')


def test_validate_tagged_archive_prefers_root_comicinfo_over_nested_source(
    tmp_path,
):
    archive_path = tmp_path / 'Immortal She-Hulk 001.cbz'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('001.jpg', b'image')
        archive.writestr(
            'Immortal She-Hulk 001/ComicInfo.xml',
            (
                '<ComicInfo><Series>Immortal She-Hulk (2020)</Series>'
                '<Number>1</Number>'
                '<Web>https://www.comixology.com/issue/872537</Web>'
                '</ComicInfo>'
            ),
        )
        archive.writestr(
            'ComicInfo.xml',
            (
                '<ComicInfo><Series>Immortal She-Hulk</Series>'
                '<Number>1</Number>'
                '<Web>https://comicvine.gamespot.com/issue/4000-803644/</Web>'
                '</ComicInfo>'
            ),
        )

    assert cmtagmylar.validate_tagged_archive(
        archive_path,
        expected_series='Immortal She-Hulk',
        expected_issue='1',
        expected_issue_id='803644',
    ) == (True, 'valid')


def test_validate_tagged_archive_does_not_strip_non_year_parenthetical(
    tmp_path,
):
    archive_path = tmp_path / 'Immortal She-Hulk wrong series.cbz'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('001.jpg', b'image')
        archive.writestr(
            'ComicInfo.xml',
            (
                '<ComicInfo><Series>Immortal She-Hulk (Annual)</Series>'
                '<Number>1</Number>'
                '<Notes>urn:comicvine:4000-803644</Notes></ComicInfo>'
            ),
        )

    valid, reason = cmtagmylar.validate_tagged_archive(
        archive_path,
        expected_series='Immortal She-Hulk',
        expected_issue='1',
        expected_issue_id='803644',
    )

    assert valid is False
    assert reason == 'ComicInfo series mismatch: Immortal She-Hulk (Annual)'


def test_validate_tagged_archive_requires_matching_comicvine_issue_id(tmp_path):
    archive_path = tmp_path / 'Thor 001.cbz'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('001.jpg', b'image')
        archive.writestr(
            'ComicInfo.xml',
            (
                '<ComicInfo><Series>Thor</Series><Number>1</Number>'
                '<Web>https://www.comixology.com/Thor-1/digital-comic/1</Web>'
                '</ComicInfo>'
            ),
        )

    valid, reason = cmtagmylar.validate_tagged_archive(
        archive_path,
        expected_series='Thor',
        expected_issue='1',
        expected_issue_id='731981',
    )

    assert valid is False
    assert reason == 'ComicInfo ComicVine issue ID is missing'


def test_validate_tagged_archive_accepts_comicvine_url_or_urn(tmp_path):
    web_archive = tmp_path / 'Thor 001 web.cbz'
    urn_archive = tmp_path / 'Thor 001 urn.cbz'
    comicinfo = (
        '<ComicInfo><Series>Thor</Series><Number>1</Number>%s</ComicInfo>'
    )
    with zipfile.ZipFile(web_archive, 'w') as archive:
        archive.writestr('001.jpg', b'image')
        archive.writestr(
            'ComicInfo.xml',
            comicinfo
            % (
                '<Web>https://comicvine.gamespot.com/thor-1/'
                '4000-731981/</Web>'
            ),
        )
    with zipfile.ZipFile(urn_archive, 'w') as archive:
        archive.writestr('001.jpg', b'image')
        archive.writestr(
            'ComicInfo.xml',
            comicinfo
            % '<Notes>urn:comicvine:4000-731981</Notes>',
        )

    for archive_path in (web_archive, urn_archive):
        assert cmtagmylar.validate_tagged_archive(
            archive_path,
            expected_series='Thor',
            expected_issue='1',
            expected_issue_id='731981',
        ) == (True, 'valid')


def test_validate_tagged_archive_rejects_conflicting_comicvine_ids(tmp_path):
    archive_path = tmp_path / 'Thor 001 conflicting.cbz'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('001.jpg', b'image')
        archive.writestr(
            'ComicInfo.xml',
            (
                '<ComicInfo><Series>Thor</Series><Number>1</Number>'
                '<Web>https://comicvine.gamespot.com/issue/4000-999999/</Web>'
                '<Notes>urn:comicvine:4000-731981</Notes></ComicInfo>'
            ),
        )

    valid, reason = cmtagmylar.validate_tagged_archive(
        archive_path,
        expected_series='Thor',
        expected_issue='1',
        expected_issue_id='731981',
    )

    assert valid is False
    assert 'expected 731981' in reason
    assert '999999' in reason


def test_normalized_issue_number_handles_zero_padded_decimals():
    assert cmtagmylar._normalized_issue_number('0001.500') == '1.5'
    assert cmtagmylar._normalized_issue_number('001.00') == '1'


def test_validate_tagged_archive_rejects_missing_comicinfo(tmp_path):
    archive_path = tmp_path / 'untagged.cbz'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('001.jpg', b'image')

    valid, reason = cmtagmylar.validate_tagged_archive(archive_path)

    assert valid is False
    assert reason == 'ComicInfo.xml is missing'


def test_repair_detection_skips_only_matching_valid_cbz(tmp_path):
    cbr = tmp_path / 'Fables 101.cbr'
    cbr.write_bytes(b'rar')
    cbz = tmp_path / 'Fables 101.cbz'
    with zipfile.ZipFile(cbz, 'w') as archive:
        archive.writestr('001.jpg', b'image')
        archive.writestr(
            'ComicInfo.xml',
            '<ComicInfo><Series>Fables</Series><Number>101</Number></ComicInfo>',
        )

    assert cmtagmylar.needs_local_metadata_repair(
        cbr, 'Fables', '101'
    ) is True
    assert cmtagmylar.needs_local_metadata_repair(
        cbz, 'Fables', '101'
    ) is False
    assert cmtagmylar.needs_local_metadata_repair(
        cbz, 'Fables', '102'
    ) is True


def test_repair_detection_requires_matching_comicvine_issue_id(tmp_path):
    cbz = tmp_path / 'Thor 001.cbz'
    with zipfile.ZipFile(cbz, 'w') as archive:
        archive.writestr('001.jpg', b'image')
        archive.writestr(
            'ComicInfo.xml',
            '<ComicInfo><Series>Thor</Series><Number>1</Number></ComicInfo>',
        )

    assert cmtagmylar.needs_local_metadata_repair(
        cbz, 'Thor', '1', '731981'
    ) is True
