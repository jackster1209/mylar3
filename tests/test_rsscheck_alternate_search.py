from mylar import rsscheck


def test_ddl_series_patterns_include_canonical_and_alternate_names():
    assert rsscheck._ddl_series_patterns(
        'Outcast by Kirkman & Azaceta',
        'Outcast##Outcast Complete',
    ) == [
        '%outcast%by%kirkman%%%azaceta%',
        '%outcast%',
        '%outcast%complete%',
    ]


def test_ddl_series_patterns_ignore_empty_and_duplicate_alternates():
    assert rsscheck._ddl_series_patterns('Dark Crisis', '##Dark Crisis##') == [
        '%dark%crisis%',
    ]
