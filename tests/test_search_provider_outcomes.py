from mylar import search


def test_release_key_normalizes_equivalent_annuals():
    first = search._release_key(
        'Superman Annual: Year One Thousand', '001', '2026', '1', 'DC', 'Print', 'want_ann'
    )
    second = search._release_key(
        'Superman Annual - Year One Thousand', '1', '2026', '1', 'DC', 'Print', 'want_ann'
    )
    assert first == second


def test_manual_search_bypasses_recorded_cooldown(monkeypatch):
    monkeypatch.setattr(
        search.provider_outcomes,
        'eligible',
        lambda *args, **kwargs: False,
    )
    assert not search._provider_is_eligible('issue', 'release', 'DDL', 'api')
    assert search._provider_is_eligible('issue', 'release', 'DDL', 'api', manual=True)


def test_record_provider_search_preserves_reason_and_retry(monkeypatch):
    calls = []
    monkeypatch.setattr(
        search.provider_outcomes,
        'record',
        lambda *args, **kwargs: calls.append((args, kwargs)) or {'ok': True},
    )
    search._record_provider_search('issue', 'release', 'DDL', 'api', 'miss', 'none', 3600)
    assert calls[0][0][0:4] == ('issue', 'release', 'DDL', 'miss')
    assert calls[0][1]['source_key'] == 'api'
    assert calls[0][1]['retry_after'] == 3600
