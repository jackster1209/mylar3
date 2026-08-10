from types import SimpleNamespace

from lib.qbittorrent import client


def test_qbittorrent_52_http_204_login_is_authenticated(monkeypatch):
    response = SimpleNamespace(status_code=204, text='')
    session = SimpleNamespace(post=lambda *args, **kwargs: response)
    monkeypatch.setattr(client.requests, 'Session', lambda: session)
    qbit = client.Client.__new__(client.Client)
    qbit.url = 'http://qbit/'
    qbit._is_authenticated = False

    assert qbit.login('user', 'password') is None
    assert qbit._is_authenticated is True
