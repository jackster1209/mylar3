import queue

import pytest

import mylar
from mylar import api


class _RowResult:
    def fetchone(self):
        return {
            'ComicName': 'Powers of X',
            'ComicYear': '2019',
        }


class _RefreshDB:
    def selectone(self, query, args):
        assert 'ComicYear' in query
        assert args == ['120407']
        return _RowResult()


@pytest.mark.unit
def test_refresh_api_supplies_series_year_to_mass_refresh(monkeypatch):
    captured = []
    monkeypatch.setattr(api.db, 'DBConnection', lambda: _RefreshDB())
    monkeypatch.setattr(mylar, 'REFRESH_QUEUE', queue.Queue(), raising=False)
    monkeypatch.setattr(
        api.importer, 'refresh_thread', lambda watch: captured.extend(watch)
    )

    endpoint = api.Api()
    endpoint._successResponse = lambda value: value
    endpoint._refreshComic(id='120407')

    assert captured == [
        {
            'comicid': '120407',
            'comicname': 'Powers of X',
            'seriesyear': '2019',
        }
    ]
