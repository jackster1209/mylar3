import mimetypes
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
