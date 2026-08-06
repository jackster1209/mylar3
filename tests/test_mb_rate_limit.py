from types import SimpleNamespace

from mylar import mb


def test_search_window_preserves_provider_total_for_pagination():
    assert mb._search_window('247', page=3, page_size=25) == {
        'reported_total': 247,
        'start': 50,
        'stop': 75,
        'page_size': 25,
    }


def test_search_window_caps_legacy_unpaged_fetch():
    assert mb._search_window('1200')['stop'] == 1000


def test_comicvine_request_uses_shared_rate_limit_and_timeouts(monkeypatch):
    clock = [10.0]
    sleeps = []
    calls = []
    monkeypatch.setattr(mb.mylar, 'CONFIG', SimpleNamespace(CVAPI_RATE=2, CV_VERIFY=True))
    monkeypatch.setattr(mb.mylar, 'CV_HEADERS', {'User-Agent': 'test'})
    monkeypatch.setattr(mb.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(mb.time, 'sleep', lambda seconds: (sleeps.append(seconds), clock.__setitem__(0, clock[0] + seconds)))
    monkeypatch.setattr(mb.requests, 'get', lambda *args, **kwargs: calls.append((args, kwargs)) or object())
    monkeypatch.setattr(mb, '_CV_LAST_REQUEST', 9.0)

    mb._comicvine_get('https://example.test')
    assert sleeps == [1.0]
    assert calls[0][1]['timeout'] == (5, 30)


def test_comicvine_request_retries_transient_status(monkeypatch):
    clock = [100.0]
    sleeps = []

    class Response:
        def __init__(self, status_code, headers=None):
            self.status_code = status_code
            self.headers = headers or {}

        def raise_for_status(self):
            raise mb.requests.HTTPError('failed')

    responses = [Response(429, {'Retry-After': '3'}), Response(200)]
    monkeypatch.setattr(mb.mylar, 'CONFIG', SimpleNamespace(CVAPI_RATE=1, CV_VERIFY=True))
    monkeypatch.setattr(mb.mylar, 'CV_HEADERS', {})
    monkeypatch.setattr(mb.time, 'monotonic', lambda: clock[0])

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(mb.time, 'sleep', sleep)
    monkeypatch.setattr(mb.requests, 'get', lambda *args, **kwargs: responses.pop(0))
    monkeypatch.setattr(mb, '_CV_LAST_REQUEST', 99.0)

    assert mb._comicvine_get('https://example.test').status_code == 200
    assert sleeps == [3]
