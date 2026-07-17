from mylar import search


def test_enrich_getcomics_rss_packs_adds_matcher_metadata_without_duplicates():
    entries = [
        {
            'title': 'X-Factor #1 - 10 (2020-2021)',
            'link': '123',
            'pubdate': 'now',
            'site': 'DDL(GetComics)',
            'length': '1000',
        },
        {
            'title': 'X-Factor #11 (2021)',
            'link': '124',
            'pubdate': 'now',
            'site': 'DDL(GetComics)',
            'length': '100',
        },
    ]

    result = search._enrich_getcomics_rss_packs(entries)

    assert len(result) == 2
    assert result[0]['title'] == 'X-Factor (2020-2021)'
    assert result[0]['id'] == '123'
    assert result[0]['filename'] == entries[0]['title']
    assert result[0]['series'] == 'X-Factor'
    assert result[0]['issues'] == '#1 - 10'
    assert result[0]['gc_booktype'] == 'issue'
    assert result[0]['pack'] is True
    assert result[1] == entries[1]


def test_enrich_getcomics_rss_packs_preserves_volume_and_collection_type():
    result = search._enrich_getcomics_rss_packs(
        [
            {
                'title': 'Example Vol. 2 #1 - 6 (2022) (TPB)',
                'link': '200',
            }
        ]
    )[0]

    assert result['series'] == 'Example'
    assert result['id'] == '200'
    assert result['volume'] == '2'
    assert result['gc_booktype'] == 'TPB'
