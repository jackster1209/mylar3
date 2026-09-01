import mimetypes
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

import mylar
from mylar import thumbnail_cache, updater, webserve, webstart


def test_linked_annual_scan_discovers_exact_sibling_folder(tmp_path):
    series_dir = tmp_path / 'Supergirl (2016)'
    annual_dir = tmp_path / 'Supergirl Annual (2016)'
    series_dir.mkdir()
    annual_dir.mkdir()
    series = {'ComicLocation': str(series_dir), 'ComicYear': '2016'}
    annuals = [{'ReleaseComicName': 'Supergirl Annual'}]

    assert updater._annual_scan_directories(series, annuals) == [str(annual_dir)]


def test_comicinfo_issue_id_disambiguates_same_number_annuals(tmp_path):
    archive = tmp_path / 'Detective Comics 2022 Annual 1 (2023).cbz'
    metadata = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<ComicInfo><Web>'
        'https://comicvine.gamespot.com/issue/4000-957908/'
        '</Web><Notes>Tagged by Mylar [Issue ID 957908]</Notes></ComicInfo>'
    )
    with zipfile.ZipFile(archive, 'w') as target:
        target.writestr('ComicInfo.xml', metadata)

    assert updater._comicinfo_issue_id(archive) == '957908'


def test_absolute_annual_location_is_recognized_in_scan(tmp_path):
    annual_dir = tmp_path / 'Supergirl Annual (2016)'
    location = annual_dir / 'Supergirl Annual 1 (2017).cbz'
    catalog = {'comiclist': [{
        'ComicFilename': location.name,
        'ComicLocation': str(annual_dir),
    }]}
    assert updater._location_exists_in_scan(catalog, str(location))


def test_thumbnail_cache_persists_versioned_webp(tmp_path):
    source = tmp_path / 'cover.jpg'
    cache = tmp_path / 'cache'
    Image.new('RGB', (1000, 1500), '#e31b23').save(source)

    relative = thumbnail_cache.ensure(str(source), str(cache))
    generated = cache / relative
    assert generated.suffix == '.webp'
    assert generated.stat().st_size < source.stat().st_size
    with Image.open(generated) as image:
        assert image.width <= 263
        assert image.height <= 400
    assert thumbnail_cache.ensure(str(source), str(cache)) == relative


def test_webp_static_assets_have_an_image_content_type():
    assert webstart
    assert mimetypes.guess_type('cover.webp')[0] == 'image/webp'


def test_home_does_not_run_config_check_inline():
    original = mylar.CONFIG
    mylar.CONFIG = SimpleNamespace(INTERFACE='default', ALPHAINDEX=True)
    try:
        with mock.patch.object(webserve.WebInterface, 'config_check') as config_check, \
             mock.patch.object(webserve, 'serve_template', return_value='ok'):
            assert webserve.WebInterface().home() == 'ok'
            config_check.assert_not_called()
    finally:
        mylar.CONFIG = original


def test_pull_toolbar_has_distinct_refresh_actions_and_valid_row_markup():
    template = Path('data/interfaces/default/weeklypull.html').read_text()

    assert 'Reload Library Status' in template
    assert 'Refresh Pull List' in template
    assert 'refreshPullList(this' in template
    assert template.count('id="menu_link_pull_refresh"') == 1
    assert template.count('id="menu_link_pull_search"') == 1
    assert '$("#menu_link_reload").button' in template
    assert '$("#menu_link_pull_refresh").button' in template
    assert '$("#menu_link_pull_search").button' in template
    assert 'id="pull-list-health"' in template
    assert 'Provider snapshot:' in template
    assert 'Scheduler:' in template
    assert 'Last attempt:' in template
    assert 'Resume it in Manage.' in template
    assert template.count('width: 100%;') >= 2
    assert '<a name="${weekly[' not in template
    assert 'content-visibility:auto' not in template


def test_desktop_header_has_room_for_search_and_every_nav_link():
    stylesheet = Path('data/interfaces/default/css/style.css').read_text()
    base_template = Path('data/interfaces/default/base.html').read_text()

    assert 'max-width: 1180px;' in stylesheet
    assert 'width: calc(100% - 24px);' in stylesheet
    assert 'padding: 7px 10px;' in stylesheet
    assert "os.path.getmtime" in base_template
    assert 'style.css?v=${style_version}' in base_template


def test_health_ui_surfaces_current_evidence_and_drilldowns():
    template = Path('data/interfaces/default/acquisition.html').read_text()
    base_template = Path('data/interfaces/default/base.html').read_text()
    stylesheet = Path('data/interfaces/default/css/style.css').read_text()

    assert 'MYLAR HEALTH' in template
    assert 'Needs attention' in template
    assert 'Active work' in template
    assert 'active_quality' in template
    assert 'quality upgrades' in template
    assert 'used_percent' in template
    assert 'Historical failures' in template
    assert 'Maintenance &amp; storage' in template
    assert 'Frontend performance' in template
    assert "$.getJSON('healthData'" in template
    assert "$.getJSON('jobstatus'" in template
    assert "$.getJSON('issueAcquisitionStatus'" in template
    assert 'data-job=' in template
    assert 'data-issue=' in template
    assert '<a href="health">' in base_template
    assert "$.getJSON('healthStatus'" in base_template
    assert '.health-card-grid' in stylesheet
    assert '.health-detail' in stylesheet
    assert 'header { height: 104px; }' in stylesheet
    assert 'justify-content: center;' in stylesheet
    assert 'flex-wrap: wrap;' in stylesheet
    assert '#main { padding-top: 120px; width: calc(100% - 24px); }' in stylesheet


def test_health_route_and_acquisition_compatibility_render_same_page():
    with mock.patch.object(webserve, 'serve_template', return_value='ok') as render:
        interface = webserve.WebInterface()
        assert interface.health() == 'ok'
        assert interface.acquisition() == 'ok'
    assert render.call_args_list == [
        mock.call(templatename='acquisition.html', title='Mylar Health'),
        mock.call(templatename='acquisition.html', title='Mylar Health'),
    ]
    assert webserve.WebInterface.health.exposed is True
    assert webserve.WebInterface.healthData.exposed is True
    assert webserve.WebInterface.healthStatus.exposed is True


def test_optional_datatables_helpers_are_safe_on_plain_health_page():
    plugins = Path('data/js/plugins.js').read_text()
    base = Path('data/interfaces/default/base.html').read_text()
    maintenance_base = Path('data/interfaces/default/maintenance_base.html').read_text()

    assert "typeof window.jQuery !== 'undefined'" in plugins
    assert 'window.jQuery.fn &&' in plugins
    assert 'window.jQuery.fn.dataTableExt &&' in plugins
    assert 'var dataTableSorts = window.jQuery.fn.dataTableExt.oSort;' in plugins
    assert "dataTableSorts['title-string-asc']" in plugins
    assert 'plugins.js?v=${plugins_version}' in base
    assert 'plugins.js?v=${plugins_version}' in maintenance_base


def test_search_ui_exposes_reversible_other_edition_filter():
    template = Path('data/interfaces/default/searchresults.html').read_text()

    assert 'id="toggle_other_editions"' in template
    assert 'var showOtherEditions = false;' in template
    assert '"show_other_editions"' in template
    assert "showOtherEditions = !showOtherEditions;" in template
    assert 'search-match-reasons' in template
    assert '"aaSorting": []' in template


def test_search_editor_submits_current_location_and_book_type():
    template = Path('data/interfaces/default/searchresults.html').read_text()

    assert 'document.getElementById("com_location_" + comicid)' in template
    assert 'document.getElementById("booktype_" + comicid)' in template
    assert 'location_input ? location_input.value : null' in template
    assert 'booktype_input ? booktype_input.value : null' in template
    assert 'addseries(comicid, query_id, dc.comlocation, dc.booktype)' not in template


def test_bulk_metatag_completion_does_not_reference_missing_series():
    interface = webserve.WebInterface()
    comics = [
        {'ComicID': '1', 'ComicName': 'One', 'ComicYear': '2020'},
        {'ComicID': '2', 'ComicName': 'Two', 'ComicYear': '2021'},
    ]
    original = mylar.GLOBAL_MESSAGES
    try:
        with mock.patch.object(interface, 'group_metatag', return_value=None):
            interface.forceRescan(comics, bulk=True, action='metatag')
        assert mylar.GLOBAL_MESSAGES['message'] == (
            'Finished complete series (re)tagging of 2 series'
        )
    finally:
        mylar.GLOBAL_MESSAGES = original
