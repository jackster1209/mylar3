from mylar import cmtagmylar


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
            'notes': '[Issue ID 123]',
        },
        'volume=',
        'storyArcNumber=',
        'ageRating=',
    )

    assert 'series=Example^, Inc.' in line
    assert 'publisher=A^=B Comics' in line
    assert 'title=One^, Two' in line
    assert 'day=' not in line
    assert line.count('volume=') == 1
