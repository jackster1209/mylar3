from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest
import requests

from mylar import provider_transport


@pytest.fixture(autouse=True)
def _reset_transport():
    provider_transport.reset()
    yield
    provider_transport.reset()


@pytest.fixture
def fault_server():
    requests_seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests_seen[self.path] = requests_seen.get(self.path, 0) + 1
            if self.path == '/session' and requests_seen[self.path] == 1:
                self.send_response(429)
                self.send_header('Retry-After', '30')
                self.end_headers()
                return
            if self.path == '/blocked':
                self.send_response(429)
                self.send_header('Retry-After', '30')
                self.end_headers()
                return
            body = b'provider-ok'
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.daemon = True
    thread.start()
    try:
        yield server, requests_seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_stale_session_429_recovers_once_through_fresh_session(fault_server):
    server, requests_seen = fault_server
    url = 'http://127.0.0.1:%s/session' % server.server_port
    original = requests.Session()

    result = provider_transport.coordinated_get(
        original,
        url,
        session_factory=requests.Session,
        timeout=(2, 2),
    )

    try:
        assert result['response'].status_code == 200
        assert result['response'].content == b'provider-ok'
        assert result['fresh'] is True
        assert result['session'] is not original
        assert requests_seen['/session'] == 2
        assert provider_transport.remaining(url) == 0
    finally:
        result['response'].close()
        result['session'].close()


def test_repeated_429_opens_only_that_host_circuit_breaker(fault_server):
    server, requests_seen = fault_server
    url = 'http://127.0.0.1:%s/blocked' % server.server_port
    session = requests.Session()

    result = provider_transport.coordinated_get(
        session,
        url,
        session_factory=requests.Session,
        timeout=(2, 2),
    )

    try:
        assert result['response'].status_code == 429
        assert result['retry_after'] == 30
        assert requests_seen['/blocked'] == 2
        assert provider_transport.remaining(url) > 29
        assert provider_transport.remaining(
            'http://localhost:%s/healthy' % server.server_port
        ) == 0
    finally:
        result['response'].close()
        result['session'].close()


def test_wait_honors_cooldown_without_blocking_other_host():
    current = [100.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        current[0] += seconds

    provider_transport.defer('https://files.example/archive', 30, now=current[0])
    provider_transport.wait(
        'https://files.example/other',
        sleep=sleep,
        monotonic=lambda: current[0],
    )

    assert sum(sleeps) == 30
    assert provider_transport.wait(
        'https://other.example/archive',
        sleep=sleep,
        monotonic=lambda: current[0],
    ) == 0


def test_nonblocking_request_returns_cooldown_to_worker():
    provider_transport.defer('https://getcomics.example/release', 45)

    with pytest.raises(provider_transport.HostCooldown) as raised:
        provider_transport.coordinated_get(
            requests.Session(),
            'https://getcomics.example/another-release',
            block=False,
        )

    assert raised.value.host == 'getcomics.example'
    assert raised.value.retry_after >= 45
