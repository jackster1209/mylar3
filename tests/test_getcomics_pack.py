import pytest

import mylar
from mylar import getcomics


@pytest.fixture(autouse=True)
def log_level(monkeypatch):
    monkeypatch.setattr(mylar, 'LOG_LEVEL', 1, raising=False)


def pack_state(last_issue=50):
    issues = [
        {
            'issueid': str(issue),
            'int_iss': issue * 1000,
            'issuenumber': str(issue),
        }
        for issue in range(last_issue + 1)
    ]
    pack_issuelist = {
        'valid': True,
        'issue_range': list(range(last_issue + 1)),
        'issues': issues,
    }
    comicinfo = [
        {
            'pack': True,
            'pack_numbers': '#0 - %s' % last_issue,
            'pack_issuelist': pack_issuelist,
        }
    ]
    packinfo = {
        'pack': True,
        'pack_numbers': '#0 - %s' % last_issue,
        'pack_issuelist': pack_issuelist,
    }
    return comicinfo, packinfo


@pytest.mark.unit
def test_selected_download_narrows_advertised_pack_range():
    comicinfo, packinfo = pack_state()
    download = {
        'issues': None,
        'series': 'Justice League 000 – 036 Free Download',
    }

    assert getcomics._reconcile_pack_download(download, comicinfo, packinfo)
    assert packinfo['pack_numbers'] == '#0 - 36'
    assert packinfo['pack_issuelist']['issue_range'] == list(range(37))
    assert [
        issue['int_iss'] for issue in packinfo['pack_issuelist']['issues']
    ] == [issue * 1000 for issue in range(37)]
    assert comicinfo[0]['pack_numbers'] == '#0 - 36'


@pytest.mark.unit
def test_selected_download_rejects_range_outside_candidate():
    comicinfo, packinfo = pack_state(last_issue=36)

    assert not getcomics._reconcile_pack_download(
        {'issues': '37 - 50', 'series': 'Justice League'}, comicinfo, packinfo
    )


@pytest.mark.unit
def test_selected_download_rejects_unverifiable_pack_range():
    comicinfo, packinfo = pack_state()

    assert not getcomics._reconcile_pack_download(
        {'issues': None, 'series': 'Justice League Complete Collection'},
        comicinfo,
        packinfo,
    )


@pytest.mark.unit
def test_year_range_is_not_treated_as_issue_range():
    assert getcomics._issue_range_from_release(
        None, 'Justice League Free Download (2012-2015)'
    ) is None
