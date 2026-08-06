import datetime
import sqlite3

from mylar import search_cache


class Database:
    def __init__(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            CREATE TABLE search_requests(query_id TEXT PRIMARY KEY, query TEXT, normalized_query TEXT,
              search_type TEXT, mode TEXT, created_at TEXT, expires_at TEXT);
            CREATE TABLE search_cache(cache_key TEXT PRIMARY KEY, query TEXT, search_type TEXT, mode TEXT,
              page INTEGER, page_size INTEGER, total INTEGER, created_at TEXT, expires_at TEXT, result_json TEXT);
            CREATE TABLE tmp_searches(query_id TEXT, comicid TEXT);
            """
        )

    def action(self, query, args=None):
        result = self.connection.execute(query, args or [])
        self.connection.commit()
        return result

    def select(self, query, args=None):
        return self.connection.execute(query, args or []).fetchall()

    def selectone(self, query, args=None):
        return self.connection.execute(query, args or [])

    def upsert(self, table, values, controls):
        fields = dict(controls, **values)
        columns = list(fields)
        conflict = 'query_id' if table == 'search_requests' else 'cache_key'
        self.connection.execute(
            'INSERT INTO %s (%s) VALUES (%s) ON CONFLICT(%s) DO UPDATE SET %s'
            % (
                table,
                ','.join(columns),
                ','.join('?' for _ in columns),
                conflict,
                ','.join('%s=excluded.%s' % (column, column) for column in values),
            ),
            [fields[column] for column in columns],
        )
        self.connection.commit()


def test_query_identity_is_normalized_and_reused():
    assert search_cache.request_id(' Absolute   Superman ') == search_cache.request_id('absolute superman')


def test_page_round_trip_and_expiry():
    database = Database()
    query_id = search_cache.register('Absolute Superman', database=database)
    search_cache.store_page(
        query_id,
        'Absolute Superman',
        'comic',
        'series',
        1,
        25,
        [{'comicid': '1', 'name': 'Absolute Superman'}],
        40,
        database=database,
    )
    assert search_cache.get_page(query_id, 1, 25, database=database)['total'] == 40
    assert search_cache.get_page(
        query_id,
        1,
        25,
        database=database,
        now=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=2),
    ) is None


def test_expired_page_can_be_served_during_stale_grace():
    database = Database()
    now = datetime.datetime.now(datetime.timezone.utc)
    query_id = search_cache.register('Superman', database=database)
    search_cache.store_page(
        query_id, 'Superman', 'comic', 'series', 1, 25,
        [{'comicid': '1'}], 1, database=database,
    )
    stale = search_cache.get_page(
        query_id, 1, 25, database=database,
        now=now + datetime.timedelta(hours=2), allow_stale=True,
    )
    assert stale['stale'] is True
    assert stale['results'][0]['comicid'] == '1'
