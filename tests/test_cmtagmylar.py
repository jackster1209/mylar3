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
