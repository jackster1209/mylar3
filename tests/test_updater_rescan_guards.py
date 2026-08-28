from mylar import updater


class _Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _Database:
    def __init__(self, row):
        self.row = row

    def selectone(self, _query, _args=None):
        return _Result(self.row)


def test_force_rescan_skips_series_deleted_before_job_runs(monkeypatch):
    monkeypatch.setattr(
        updater.db, 'DBConnection', lambda: _Database(None)
    )

    assert updater.forceRescan('gone') == {
        'status': 'skipped',
        'reason': 'series no longer exists',
        'comicid': 'gone',
    }


def test_force_rescan_skips_series_without_library_location(monkeypatch):
    monkeypatch.setattr(
        updater.db, 'DBConnection',
        lambda: _Database({'ComicLocation': None}),
    )

    assert updater.forceRescan('175545') == {
        'status': 'skipped',
        'reason': 'series location is not configured',
        'comicid': '175545',
    }
