import io
import queue

import pytest
from bs4 import BeautifulSoup
from types import SimpleNamespace
from unittest import mock

import mylar
from mylar import getcomics
from mylar import helpers
from mylar import provider_catalog
from mylar import quality
from mylar import search_filer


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


def test_active_ddl_record_is_reused():
    class Database:
        @staticmethod
        def selectone(query, args=None):
            return SimpleNamespace(fetchone=lambda: {'status': 'Downloading'})

    assert getcomics._ddl_record_is_active(Database(), 'pack-id')


def test_active_ddl_record_does_not_block_its_own_mirror_retry():
    class Database:
        @staticmethod
        def selectone(query, args=None):
            return SimpleNamespace(fetchone=lambda: {'status': 'Downloading'})

    assert not getcomics._ddl_record_is_active(
        Database(), 'release-id', retry_record_id='release-id'
    )
    assert getcomics._ddl_record_is_active(
        Database(), 'different-release', retry_record_id='release-id'
    )


@pytest.mark.unit
def test_quality_pack_can_include_only_requested_downloaded_issue(monkeypatch):
    class Database:
        @staticmethod
        def select(query, args=None):
            return [
                {
                    'IssueID': 'wanted-upgrade', 'Int_IssueNumber': 5000,
                    'Issue_Number': '5', 'IssueDate': '2003-01-01',
                    'ReleaseDate': '2003-01-01', 'Status': 'Downloaded',
                },
                {
                    'IssueID': 'other-downloaded', 'Int_IssueNumber': 6000,
                    'Issue_Number': '6', 'IssueDate': '2003-02-01',
                    'ReleaseDate': '2003-02-01', 'Status': 'Downloaded',
                },
            ]

    monkeypatch.setattr(helpers.db, 'DBConnection', lambda: Database())
    monkeypatch.setattr(
        helpers, 'issue_number_parser',
        lambda value: SimpleNamespace(asInt=int(value) * 1000),
    )

    result = helpers.issue_find_ids(
        'Gotham Central', '10', '#1 - 40', '5', 'pack-id',
        include_downloaded_issueid='wanted-upgrade',
    )

    assert result['valid'] is True
    assert [row['issueid'] for row in result['issues']] == ['wanted-upgrade']


@pytest.mark.unit
def test_getcomics_release_labels_use_canonical_queue_link_types():
    assert {
        label: getcomics.link_type_for_site(label)
        for label in (
            'Main Server',
            'Download Now',
            'Mirror Download',
            'Mega',
            'MediaFire',
            'PixelDrain',
            'TeraBox',
            'Rootz',
            'VikingFile',
            'DataNodes',
            'FileQ',
        )
    } == {
        'Main Server': 'GC-Main',
        'Download Now': 'GC-Main',
        'Mirror Download': 'GC-Mirror',
        'Mega': 'GC-Mega',
        'MediaFire': 'GC-Media',
        'PixelDrain': 'GC-Pixel',
        'TeraBox': 'GC-Terabox',
        'Rootz': 'GC-Rootz',
        'VikingFile': 'GC-Viking',
        'DataNodes': 'GC-Datanodes',
        'FileQ': 'GC-FileQ',
    }
    assert getcomics.canonical_link_type('GC_Mirror') == 'GC-Mirror'
    assert getcomics.link_type_for_site('Unrecognized Host') is None


@pytest.mark.unit
def test_read_online_section_boundary_is_case_insensitive():
    soup = BeautifulSoup(
        '<a title="READ ONLINE">READ ONLINE</a>', 'html.parser'
    )

    assert getcomics._is_read_online_anchor(soup.a) is True


@pytest.mark.unit
def test_jdownloader_only_mirrors_are_not_sent_to_native_ddl():
    assert getcomics.queueable_link_type('PixelDrain') is True
    assert getcomics.queueable_link_type('TeraBox') is False
    assert getcomics.queueable_link_type('TeraBox', jd2_available=True) is True
    assert getcomics.jdownloader_required('TeraBox') is True
    assert getcomics.jdownloader_required('MediaFire') is False
    assert getcomics.jdownloader_required('Unrecognized Host') is False
    assert getcomics.jdownloader_fallback('MediaFire') is False
    assert getcomics.jdownloader_fallback('MediaFire', 'GC-Pixel') is False
    assert getcomics.jdownloader_fallback('Mega', 'GC-Media') is False
    assert getcomics.jdownloader_fallback('PixelDrain', 'GC-Media') is False


def test_authenticated_official_cli_makes_terabox_native(monkeypatch):
    monkeypatch.setattr(getcomics, 'terabox_native_available', lambda: True)

    assert getcomics.queueable_link_type('TeraBox') is True
    assert getcomics.jdownloader_required('TeraBox') is False
    assert getcomics._jd2_priority_key('DataNodes') == 'datanodes'


def test_quality_upgrade_prefers_authorized_native_terabox(monkeypatch):
    monkeypatch.setattr(getcomics, 'terabox_native_available', lambda: True)
    links = [
        {'site': 'pixeldrain', 'links': 'https://gc/pixel'},
        {'site': 'terabox', 'links': 'https://gc/tera'},
    ]

    assert getcomics._native_terabox_quality_candidate(
        links, quality_upgrade=True
    ) == links[1]


def test_quality_selection_merges_probed_native_paths(monkeypatch):
    from mylar import quality

    monkeypatch.setattr(
        quality, 'active_upgrade',
        lambda issueid: {'candidate_url': 'https://getcomics.org/release/'},
    )
    monkeypatch.setattr(
        quality, 'candidate_paths',
        lambda issueid, candidate_url: [
            {
                'host': 'download now', 'link_type': 'GC-Main',
                'wrapper_url': 'https://gc/main', 'native_supported': 1,
                'availability_state': 'advertised',
                'download_state': 'failed', 'variant': 'normal',
                'advertised_size': '210 MB',
            },
            {
                'host': 'terabox', 'link_type': 'GC-Terabox',
                'wrapper_url': 'https://gc/tera', 'native_supported': 1,
                'availability_state': 'available',
                'download_state': 'untried', 'variant': 'normal',
                'advertised_size': '210 MB',
            },
            {
                'host': 'pixeldrain', 'link_type': 'GC-Pixel',
                'wrapper_url': 'https://gc/related', 'native_supported': 1,
                'availability_state': 'advertised',
                'download_state': 'untried', 'variant': 'normal',
                'advertised_size': '1.2 GB',
            },
        ],
    )

    links = getcomics._known_quality_candidate_links(
        '231663', 'https://getcomics.info/?p=343499',
        'Guarding the Globe #1 - 6',
    )

    assert [link['site'] for link in links] == ['terabox']
    assert links[0]['links'] == 'https://gc/tera'
    assert links[0]['quality_probed'] is True


def test_pack_download_year_filter_rejects_explicit_wrong_volume_year():
    links = [
        {'site': 'terabox', 'year': '2013'},
        {'site': 'pixeldrain', 'year': '2011-2012'},
        {'site': 'download now', 'year': None},
    ]

    assert getcomics._matching_download_years(links, {'2012'}) == links[1:]


def test_pack_download_year_filter_accepts_series_start_year():
    links = [
        {'year': '2010', 'site': 'download now'},
        {'year': '2012', 'site': 'download now'},
    ]

    expected_years = {'2011', '2010'}

    assert getcomics._matching_download_years(links, expected_years) == links[:1]


def test_normal_download_does_not_override_host_priority_with_terabox(
    monkeypatch,
):
    monkeypatch.setattr(getcomics, 'terabox_native_available', lambda: True)
    links = [{'site': 'terabox', 'links': 'https://gc/tera'}]

    assert getcomics._native_terabox_quality_candidate(
        links, quality_upgrade=False
    ) is None


@pytest.mark.unit
def test_quality_upgrade_keeps_hd_digital_across_mirror_retries():
    downloads = [
        {'site_type': 'HD-Digital:pixeldrain', 'site': 'pixeldrain'},
        {'site_type': 'HD-Digital:mediafire', 'site': 'mediafire'},
        {'site_type': 'SD-Digital:mediafire', 'site': 'mediafire'},
        {'site_type': 'HD-Upscaled:mega', 'site': 'mega'},
    ]

    selected, variant = getcomics._quality_upgrade_downloads(downloads)

    assert variant == 'HD-Digital'
    assert [item['site'] for item in selected] == ['pixeldrain', 'mediafire']


@pytest.mark.unit
def test_wanted_quality_preference_beats_host_priority():
    downloads = [
        {
            'site_type': 'normal:pixeldrain', 'site': 'pixeldrain',
            'release_group': 'normal',
        },
        {
            'site_type': 'HD-Digital:mediafire', 'site': 'mediafire',
            'release_group': 'HD-Digital',
        },
        {
            'site_type': 'SD-Digital:pixeldrain', 'site': 'pixeldrain',
            'release_group': 'SD-Digital',
        },
    ]

    selected, variant = getcomics._quality_first_wanted_downloads(
        downloads, prefer_quality=True
    )

    assert variant == 'HD-Digital'
    assert selected == downloads[1:2]


@pytest.mark.unit
def test_wanted_quality_preference_uses_native_hd_before_ai_upscale():
    downloads = [
        {
            'site_type': 'HD-Upscaled:pixeldrain', 'site': 'pixeldrain',
            'release_group': 'HD-Upscaled',
        },
        {
            'site_type': 'HD-Digital:mega', 'site': 'mega',
            'release_group': 'HD-Digital',
        },
    ]

    selected, variant = getcomics._quality_first_wanted_downloads(
        downloads, prefer_quality=True
    )

    assert variant == 'HD-Digital'
    assert selected == downloads[1:]


@pytest.mark.unit
def test_wanted_quality_preference_can_preserve_legacy_host_order():
    downloads = [
        {'site_type': 'normal:pixeldrain', 'site': 'pixeldrain'},
        {'site_type': 'HD-Digital:mediafire', 'site': 'mediafire'},
    ]

    assert getcomics._quality_first_wanted_downloads(
        downloads, prefer_quality=False
    ) == (downloads, None)


@pytest.mark.unit
def test_wanted_quality_mirror_uses_host_order_after_quality_ranking():
    downloads = [
        {'site_type': 'HD-Digital:mega', 'site': 'mega'},
        {'site_type': 'HD-Digital:mediafire', 'site': 'mediafire'},
        {'site_type': 'HD-Digital:mirror download',
         'site': 'mirror download'},
    ]

    assert getcomics._preferred_download_host(
        downloads, ['pixeldrain', 'main', 'mediafire', 'mega']
    ) == downloads[2]


@pytest.mark.unit
def test_quality_upgrade_allows_unlabelled_but_refuses_sd_or_upscaled_only():
    normal = [{'site_type': 'normal:pixeldrain', 'site': 'pixeldrain'}]
    lower = [
        {'site_type': 'SD-Digital:mediafire', 'site': 'mediafire'},
        {'site_type': 'HD-Upscaled:mega', 'site': 'mega'},
    ]

    assert getcomics._quality_upgrade_downloads(normal) == (normal, 'normal')
    assert getcomics._quality_upgrade_downloads(lower) == ([], None)


@pytest.mark.unit
def test_quality_upgrade_allows_upscaled_when_explicitly_enabled():
    downloads = [
        {'site_type': 'SD-Digital:mediafire', 'site': 'mediafire'},
        {'site_type': 'HD-Upscaled:mega', 'site': 'mega'},
        {'site_type': 'HD-Upscaled:pixeldrain', 'site': 'pixeldrain'},
    ]

    selected, variant = getcomics._quality_upgrade_downloads(
        downloads, allow_ai_upscaled=True
    )

    assert variant == 'HD-Upscaled'
    assert [item['site'] for item in selected] == ['mega', 'pixeldrain']


@pytest.mark.unit
def test_quality_upgrade_keeps_only_largest_repeated_release_group():
    larger = [
        {
            'site_type': 'normal:datanodes', 'site': 'datanodes',
            'size': '51 MB', 'release_group': 'normal',
        },
        {
            'site_type': 'normal:vikingfile', 'site': 'vikingfile',
            'size': '51 MB', 'release_group': 'normal',
        },
    ]
    smaller = [
        {
            'site_type': 'normal:rootz', 'site': 'rootz',
            'size': '20 MB', 'release_group': 'normal#2',
        },
    ]

    selected, variant = getcomics._quality_upgrade_downloads(larger + smaller)

    assert variant == 'normal'
    assert selected == larger


@pytest.mark.unit
def test_quality_upgrade_does_not_fall_through_to_unrelated_page_section():
    verified_issue = [
        {
            'site_type': 'normal:terabox', 'site': 'terabox',
            'size': '55 MB', 'release_group': 'normal',
            'quality_probed': True,
        },
        {
            'site_type': 'normal:pixeldrain', 'site': 'pixeldrain',
            'size': '55 MB', 'release_group': 'normal',
            'quality_probed': True,
        },
    ]
    unrelated_old_pack = [{
        'site_type': 'normal:pixeldrain', 'site': 'pixeldrain',
        'size': '1.2 GB', 'release_group': 'normal#2',
    }]

    selected, variant = getcomics._quality_upgrade_downloads(
        verified_issue + unrelated_old_pack
    )

    assert variant == 'normal'
    assert selected == verified_issue


@pytest.mark.unit
def test_quality_upgrade_filters_proven_wrong_content_paths(monkeypatch):
    downloads = [
        {'links': 'https://example/extras', 'site': 'pixeldrain'},
        {'links': 'https://example/full', 'site': 'pixeldrain'},
    ]
    monkeypatch.setattr(
        quality, 'candidate_path_rejected',
        lambda candidate_url, wrapper_url: wrapper_url.endswith('/extras'),
    )

    assert getcomics._without_rejected_quality_paths(
        downloads, 'https://getcomics.org/example/'
    ) == [downloads[1]]


@pytest.mark.unit
def test_repeated_release_sections_keep_canonical_variant_and_distinct_options(monkeypatch):
    sections = {}
    first = getcomics._new_release_section(sections, 'normal', 'Example #12')
    second = getcomics._new_release_section(sections, 'normal', 'Example #12')
    sections[first].update({
        'size': '51 MB',
        'links': [{'site': 'datanodes', 'size': '51 MB'}],
    })
    sections[second].update({
        'size': '20 MB',
        'links': [{'site': 'rootz', 'size': '20 MB'}],
    })
    recorded = {}
    monkeypatch.setattr(
        'mylar.quality.record_candidate_options',
        lambda issueid, url, options, paths=None: recorded.update(
            options=options, paths=paths
        ),
    )

    getcomics._record_quality_options('123', 'https://example.test/12', sections)

    assert list(sections) == ['normal', 'normal#2']
    assert recorded['options'] == [
        {'variant': 'normal', 'size': '51 MB', 'hosts': ['datanodes']},
        {'variant': 'normal', 'size': '20 MB', 'hosts': ['rootz']},
    ]
    assert [path['host'] for path in recorded['paths']] == [
        'datanodes', 'rootz'
    ]


@pytest.mark.unit
def test_quality_pack_options_share_one_verified_issue_range(monkeypatch):
    sections = {
        'normal': {
            'links': [{
                'site': 'download now', 'series': 'The Ultimates',
                'issues': '#1 - 13', 'year': '2002-2004',
                'links': 'https://getcomics.org/dls/example',
            }],
        },
    }
    shared = {}
    monkeypatch.setattr(
        'mylar.quality.record_candidate_options', lambda *args, **kwargs: True
    )
    monkeypatch.setattr(
        'mylar.quality.record_pack_candidate_siblings',
        lambda *args, **kwargs: shared.update(args=args),
    )

    getcomics._record_quality_options(
        '120092', 'https://getcomics.info/?p=49819', sections,
        pack=True,
        comicinfo=[{'ComicName': 'The Ultimates', 'IssueNumber': '7'}],
    )

    assert shared['args'] == (
        '120092', 'https://getcomics.info/?p=49819',
        'The Ultimates #1 - 13 (2002-2004)', 1, 13,
    )


@pytest.mark.unit
def test_release_path_inspection_keeps_native_and_live_terabox_distinct():
    release_html = '''
      <p style="text-align: center;">Example HD-Digital |
        Language: English | Year: 2026 | Size: 84 MB</p>
      <p style="text-align: center;"><div class="aio-pulse">
        <a title="PIXELDRAIN" href="https://getcomics.info/pixel">PixelDrain</a>
      </div></p>
      <p style="text-align: center;"><div class="aio-pulse">
        <a title="TERABOX" href="https://getcomics.info/tera">TeraBox</a>
      </div></p>
    '''

    class Response:
        def __init__(self, url, text, status=200):
            self.url = url
            self.text = text
            self.status_code = status
            self.encoding = 'utf-8'

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(self.status_code)

        def iter_content(self, chunk_size=None):
            yield self.text.encode()

        def close(self):
            pass

    class Session:
        def get(self, url, **kwargs):
            if url == 'https://getcomics.org/example/':
                return Response(url, release_html)
            assert url == 'https://getcomics.info/tera'
            return Response(
                'https://www.terabox.com/sharing/link?surl=abc',
                '<title>Example 001 (2026) (Digital).cbz</title>',
            )

    result = getcomics.inspect_release_paths(
        'https://getcomics.org/example/', session=Session()
    )

    assert result['success'] is True
    assert [path['link_type'] for path in result['paths']] == [
        'GC-Pixel', 'GC-Terabox'
    ]
    native, terabox = result['paths']
    assert native['native_supported'] is True
    assert native['availability_state'] == 'advertised'
    assert native['variant'] == 'HD-Digital'
    assert native['size'] == '84 MB'
    assert terabox['native_supported'] is False
    assert terabox['availability_state'] == 'live'
    assert terabox['target_host'] == 'www.terabox.com'


@pytest.mark.unit
def test_release_path_inspection_scopes_split_pack_sizes_per_section():
    release_html = '''
      <p><strong>Example (Part 1)</strong> | <strong>Language:</strong>
        English | <strong>Year:</strong> 2026 | <strong>Size:</strong> 1.5 GB</p>
      <p><div class="aio-pulse"><a title="DOWNLOAD NOW"
        href="https://getcomics.info/part1-main">Download Now</a></div>
      <p><div class="aio-pulse"><a title="MIRROR DOWNLOAD"
        href="https://getcomics.info/part1-mirror">Mirror Download</a></div>
      <p><div class="aio-pulse"><a title="MEGA"
        href="https://getcomics.info/part1-mega">Mega Link</a></div>
      <p><strong>Example (Part 2)</strong> | <strong>Language:</strong>
        English | <strong>Year:</strong> 2026 | <strong>Size:</strong> 1.2 GB</p>
      <p><div class="aio-pulse"><a title="DOWNLOAD NOW"
        href="https://getcomics.info/part2-main">Download Now</a></div>
      <p><div class="aio-pulse"><a title="MIRROR DOWNLOAD"
        href="https://getcomics.info/part2-mirror">Mirror Download</a></div>
      <p><div class="aio-pulse"><a title="MEGA"
        href="https://getcomics.info/part2-mega">Mega Link</a></div>
    '''

    class Response:
        status_code = 200
        encoding = 'utf-8'
        text = release_html

        def iter_content(self, chunk_size=None):
            yield self.text.encode()

        def close(self):
            pass

    class Session:
        def get(self, _url, **_kwargs):
            return Response()

    result = getcomics.inspect_release_paths(
        'https://getcomics.org/example/', session=Session()
    )

    assert [path['size'] for path in result['paths']] == [
        '1.5 GB', '1.5 GB', '1.5 GB', '1.2 GB', '1.2 GB', '1.2 GB',
    ]
    assert result['paths'][0]['release_section']
    assert len({path['release_section'] for path in result['paths'][:3]}) == 1
    assert len({path['release_section'] for path in result['paths'][3:]}) == 1
    assert result['paths'][0]['release_section'] != result['paths'][3]['release_section']


def test_release_path_inspection_bounds_slow_page_reads(monkeypatch):
    class Response:
        status_code = 200
        encoding = 'utf-8'

        def iter_content(self, chunk_size=None):
            assert chunk_size == 64 * 1024
            yield b'x' * chunk_size

        def close(self):
            pass

    class Session:
        def get(self, _url, **kwargs):
            assert kwargs['stream'] is True
            assert kwargs['timeout'] == (20, 20)
            return Response()

    ticks = iter((0.0, 41.0))
    monkeypatch.setattr(getcomics.time, 'monotonic', lambda: next(ticks))

    result = getcomics.inspect_release_paths(
        'https://getcomics.org/example/', session=Session()
    )

    assert result['status'] == 'temporary'
    assert result['paths'] == []
    assert 'bounded read time' in result['reason']


@pytest.mark.unit
def test_quality_candidate_url_is_prioritized_without_hiding_alternatives():
    candidates = [
        {'entry': {'link': 'https://example.test/new'}},
        {'entry': {'link': 'https://example.test/older'}},
    ]

    ordered = getcomics._prefer_release_url(
        candidates, 'https://example.test/older/'
    )

    assert ordered == [candidates[1], candidates[0]]


@pytest.mark.unit
def test_quality_candidate_pack_reuses_exact_page_without_provider_search():
    provider = object.__new__(getcomics.GC)
    provider.query = {
        'comicname': 'Gotham Central', 'issue': '31', 'year': '2005'
    }
    provider.url = 'https://getcomics.org'
    provider.pack_receipts = []
    candidate = {
        'candidate_title': 'gotham central 1 40 free download',
        'candidate_url': (
            'https://getcomics.org/dc/gotham-central-1-40-free-download/'
        ),
        'created_at': '2026-08-20T16:15:35+00:00',
    }

    results = list(provider.quality_candidate_results({}, candidate))

    assert len(results) == 1
    assert results[0]['link'] == candidate['candidate_url']
    assert results[0]['pack'] is True
    assert results[0]['series'] == 'gotham central'
    assert results[0]['issues'] == '#1 - 40'


@pytest.mark.unit
def test_quality_candidate_scopes_disjoint_pack_to_requested_range():
    provider = object.__new__(getcomics.GC)
    provider.query = {
        'comicname': 'Fantastic Four', 'issue': '601', 'year': '2012'
    }
    provider.url = 'https://getcomics.org'
    provider.pack_receipts = []
    candidate = {
        'candidate_title': (
            'fantastic four vol 3 1 70 500 611 annuals #1998 (2012)'
        ),
        'candidate_url': (
            'https://getcomics.org/marvel/'
            'fantastic-four-vol-3-1-70-500-611-annuals-1998-2012/'
        ),
        'created_at': '2026-08-20T16:15:35+00:00',
    }

    results = list(provider.quality_candidate_results({}, candidate))

    assert len(results) == 1
    assert results[0]['link'] == candidate['candidate_url']
    assert results[0]['pack'] is True
    assert results[0]['series'] == 'fantastic four'
    assert results[0]['volume'] == '3'
    assert results[0]['issues'] == '#500 - 611'


@pytest.mark.unit
def test_quality_candidate_refuses_non_getcomics_host():
    provider = object.__new__(getcomics.GC)
    provider.query = {'comicname': 'Example', 'issue': '7', 'year': '2024'}
    provider.url = 'https://getcomics.org'
    provider.pack_receipts = []
    candidate = {
        'candidate_title': 'Example #1-10',
        'candidate_url': 'https://evil.example/example-1-10/',
        'created_at': '2026-08-20T16:15:35+00:00',
    }

    assert list(provider.quality_candidate_results({}, candidate)) == []


@pytest.mark.unit
def test_quality_candidate_accepts_official_alternate_getcomics_host():
    provider = object.__new__(getcomics.GC)
    provider.query = {'comicname': 'Friday', 'issue': '8', 'year': '2023'}
    provider.url = 'https://getcomics.org'
    provider.pack_receipts = []
    candidate = {
        'candidate_title': 'Friday #1 - 9 (2020-2024)',
        'candidate_url': 'https://getcomics.info/?p=278333',
        'created_at': '2026-08-20T16:15:35+00:00',
    }

    results = list(provider.quality_candidate_results({}, candidate))

    assert len(results) == 1
    assert results[0]['link'] == candidate['candidate_url']
    assert results[0]['pack'] is True
    assert results[0]['issues'] == '#1 - 9'


@pytest.mark.unit
def test_quality_candidate_refuses_http_on_official_host():
    provider = object.__new__(getcomics.GC)
    provider.query = {'comicname': 'Example', 'issue': '7', 'year': '2024'}
    provider.url = 'https://getcomics.org'
    provider.pack_receipts = []
    candidate = {
        'candidate_title': 'Example #1-10',
        'candidate_url': 'http://getcomics.info/?p=123',
        'created_at': '2026-08-20T16:15:35+00:00',
    }

    assert list(provider.quality_candidate_results({}, candidate)) == []


@pytest.mark.unit
def test_weekly_pack_source_uses_wednesday_after_comicvine_store_date():
    assert getcomics._weekly_pack_source_urls({
        'StoreDate': '2023-12-05',
        'IssueDate': '2024-02-01',
    }) == [
        'https://getcomics.org/other-comics/2023-12-06-weekly-pack/'
    ]


@pytest.mark.unit
def test_weekly_pack_archive_requires_exact_listed_issue_and_publisher_pack():
    soup = BeautifulSoup(
        '''
        <meta property="og:title" content="2023.12.06 Weekly Pack - GetComics">
        <h3>JPG</h3>
        <ul>
          <li>2023.12.06 DC Week (1.3 GB):
            <a title="PIXELDRAIN" href="https://example.test/dc">PIXELDRAIN</a>
          </li>
          <li>2023.12.06 Marvel Week (800 MB):
            <a title="MEGA" href="https://example.test/marvel">MEGA</a>
          </li>
        </ul>
        <h3>DC COMICS:</h3>
        <ul>
          <li>Titans - Beast World - Waller Rising #1 : Download</li>
          <li>Batman #140 : Download</li>
        </ul>
        ''',
        'html.parser',
    )

    selected = getcomics._select_weekly_pack_archive(
        soup,
        'Titans: Beast World: Waller Rising',
        '1',
        source_date='2023-12-06',
    )

    assert len(selected) == 1
    assert selected[0]['links'] == 'https://example.test/dc'
    assert selected[0]['contained_item'] == (
        'Titans - Beast World - Waller Rising #1'
    )
    assert getcomics._select_weekly_pack_archive(
        soup, 'Titans: Beast World: Waller Rising', '2'
    ) == []


@pytest.mark.unit
def test_weekly_pack_prefers_unique_exact_issue_page():
    soup = BeautifulSoup(
        '''
        <h3>DC COMICS:</h3>
        <ul>
          <li>Absolute Batman #21 :
            <a href="https://getcomics.org/dc/absolute-batman-21-2026/">Download</a>
            | <a href="https://reader.example/absolute-batman">Read Online</a>
          </li>
          <li>Absolute Flash #16 :
            <a href="https://getcomics.org/dc/absolute-flash-16-2026/">Download</a>
          </li>
        </ul>
        ''',
        'html.parser',
    )

    assert getcomics._select_weekly_item_page(
        soup, 'Absolute Batman', '21'
    ) == 'https://getcomics.org/dc/absolute-batman-21-2026/'
    assert getcomics._select_weekly_item_page(
        soup, 'Absolute Batman', '22'
    ) is None


@pytest.mark.unit
def test_weekly_result_returns_issue_page_without_inspecting_pack():
    weekly_url = (
        'https://getcomics.org/other-comics/2026-06-17-weekly-pack/'
    )
    response = mock.Mock(
        status_code=200,
        text='''
        <html><head>
          <meta property="og:url" content="%s">
          <meta property="og:title" content="2026.06.17 Weekly Pack - GetComics">
          <meta property="article:published_time" content="2026-06-17T00:00:00Z">
        </head><body class="postid-12345">
          <h3>JPG</h3><ul><li>2026.06.17 DC Week (188 MB):
            <a href="https://getcomics.org/dls/pack">PIXELDRAIN</a>
          </li></ul>
          <h3>DC COMICS:</h3><ul><li>Absolute Batman #21 :
            <a href="https://getcomics.org/dc/absolute-batman-21-2026/">Download</a>
          </li></ul>
        </body></html>
        ''' % weekly_url,
    )
    client = object.__new__(getcomics.GC)
    client.query = {
        'comicname': 'Absolute Batman',
        'issue': '21',
        'year': '2026',
    }
    client.url = 'https://getcomics.org'
    client.headers = {}
    client.session = mock.Mock()
    client.session.get.return_value = response

    results = list(client.weekly_pack_results({
        'StoreDate': '2026-06-16',
        'IssueDate': '2026-06-17',
    }))

    assert len(results) == 1
    assert results[0]['weekly_item_page'] is True
    assert results[0]['link'].endswith('/absolute-batman-21-2026/')
    assert client.session.get.call_count == 1


@pytest.mark.unit
def test_weekly_annual_without_number_uses_archive_after_page_exhausted():
    weekly_url = (
        'https://getcomics.org/other-comics/2023-12-27-weekly-pack/'
    )
    response = mock.Mock(
        status_code=200,
        text='''
        <html><head>
          <meta property="og:url" content="%s">
          <meta property="og:title" content="2023.12.27 Weekly Pack - GetComics">
        </head><body class="postid-12345">
          <h3>JPG</h3><ul><li>2023.12.27 DC Week (1.8 GB):
            <a href="https://getcomics.org/dls/pack">PIXELDRAIN</a>
          </li><li>2023.12.27 DC Week (WebP) (337 MB):
            <a href="https://getcomics.org/dls/webp-pack">PIXELDRAIN</a>
          </li></ul>
          <h3>DC COMICS:</h3><ul><li>Action Comics 2023 Annual :
            <a href="https://getcomics.org/dc/wrong-page/">Download</a>
          </li></ul>
        </body></html>
        ''' % weekly_url,
    )
    client = object.__new__(getcomics.GC)
    client.query = {
        'comicname': 'Action Comics 2023 Annual',
        'issue': '1',
        'year': '2023',
    }
    client.url = 'https://getcomics.org'
    client.headers = {}
    client.session = mock.Mock()
    client.session.get.return_value = response

    results = list(client.weekly_pack_results(
        {'StoreDate': '2023-12-26'}, prefer_archive=True
    ))

    assert len(results) == 1
    assert results[0]['weekly_pack'] is True
    assert results[0]['filename'] == 'Action Comics 2023 Annual'
    assert results[0]['link'] == weekly_url


@pytest.mark.unit
def test_catalog_result_handles_provider_year_inside_annual_title(monkeypatch):
    monkeypatch.setattr(
        provider_catalog,
        'get_getcomics_candidates',
        lambda year: [
            {
                'source_url': (
                    'https://getcomics.org/dc/'
                    'superman-2026-annual-year-one-thousand-1-2026/'
                ),
                'title': 'Superman 2026 Annual - Year One Thousand #1 (2026)',
                'published_date': '2026-07-31',
                'category': 'dc',
            }
        ],
    )
    client = object.__new__(getcomics.GC)
    client.url = 'https://getcomics.org'
    client.query = {
        'comicname': 'Superman Annual: Year One Thousand',
        'issue': '1',
        'year': '2026',
    }
    client.oneoff = True
    client.title_oneoff = True

    results = list(client.catalog_results({'booktype': 'One-Shot'}))

    assert len(results) == 1
    assert results[0]['catalog'] is True
    assert results[0]['link'].endswith(
        '/superman-2026-annual-year-one-thousand-1-2026/'
    )


@pytest.mark.unit
def test_catalog_annual_skips_newer_ordinary_series_issue(monkeypatch):
    annual_url = (
        'https://getcomics.org/dc/'
        'detective-comics-2026-annual-1-2026/'
    )
    monkeypatch.setattr(
        provider_catalog,
        'get_getcomics_candidates',
        lambda year: [
            {
                'source_url': (
                    'https://getcomics.org/dc/detective-comics-1112-2026/'
                ),
                'title': 'Detective Comics #1112 (2026)',
                'published_date': '2026-08-26',
                'category': 'dc',
            },
            {
                'source_url': annual_url,
                'title': 'Detective Comics 2026 Annual #1 (2026)',
                'published_date': '2026-07-31',
                'category': 'dc',
            },
        ],
    )
    client = object.__new__(getcomics.GC)
    client.url = 'https://getcomics.org'
    client.query = {
        'comicname': 'Detective Comics 2026 Annual',
        'issue': '1',
        'year': '2026',
    }
    client.oneoff = False
    client.title_oneoff = False
    client.pack_receipts = []

    results = list(client.catalog_results({'booktype': 'Print'}))

    assert [result['link'] for result in results] == [annual_url]


@pytest.mark.unit
def test_catalog_result_restores_decimal_punctuation_in_legacy_slug(
    monkeypatch,
):
    monkeypatch.setattr(
        provider_catalog,
        'get_getcomics_candidates',
        lambda year: [{
            'source_url': (
                'https://getcomics.org/marvel/amazing-spider-man-1-5/'
            ),
            'title': 'amazing spider man 1 5',
            'published_date': '2016-05-25',
            'category': 'marvel',
        }],
    )
    client = object.__new__(getcomics.GC)
    client.url = 'https://getcomics.org'
    client.query = {
        'comicname': 'The Amazing Spider-Man',
        'issue': '1.5',
        'year': '2014',
    }
    client.oneoff = False
    client.title_oneoff = False
    client.pack_receipts = []

    results = list(client.catalog_results({'booktype': 'Print'}))

    assert len(results) == 1
    assert results[0]['title'] == 'The Amazing Spider-Man #1.5 (2014)'
    assert results[0]['issues'] == '1.5'
    assert results[0]['year'] == '2014'


@pytest.mark.unit
def test_catalog_collection_inspects_exact_series_bounded_range(monkeypatch):
    source = 'https://getcomics.org/other-comics/blacksad-collection/'
    monkeypatch.setattr(
        provider_catalog,
        'get_getcomics_series_candidates',
        lambda series: [
            {
                'source_url': source,
                'title': 'blacksad collection',
                'published_date': '2025-05-24',
                'category': 'other-comics',
            },
            {
                'source_url': 'https://getcomics.org/other-comics/not-blacksad/',
                'title': 'Blacksad Stories Collection',
                'published_date': '2025-05-24',
                'category': 'other-comics',
            },
        ],
    )
    response = mock.Mock(
        status_code=200,
        text=f'''<html><head>
        <meta property="og:url" content="{source}">
        </head><body class="postid-22472">
          <p><strong>Blacksad Vol. 1 - 5</strong>
            Language: English | Year: 2000-2010 | Size: 180 MB</p>
          <p><a href="https://getcomics.org/dls/blacksad">Download Now</a>
             <a href="https://getcomics.org/dls/blacksad-mirror">MEGA</a></p>
        </body></html>''',
    )
    client = object.__new__(getcomics.GC)
    client.url = 'https://getcomics.org'
    client.query = {'comicname': 'Blacksad', 'issue': '2', 'year': '2000'}
    client.headers = {}
    client.session = mock.Mock()
    client.session.get.return_value = response
    client.jd2 = None

    results = list(client.catalog_collection_results({
        'allow_packs': True,
        'IssueNumber': '2',
    }))

    assert len(results) == 1
    assert results[0]['catalog_collection'] is True
    assert results[0]['series'] == 'Blacksad'
    assert results[0]['issues'] == '#1 - 5'
    assert results[0]['link'] == source
    client.session.get.assert_called_once()


@pytest.mark.unit
def test_catalog_collection_prefers_issue_run_over_overlapping_volumes(
    monkeypatch,
):
    source = (
        'https://getcomics.org/other-comics/'
        'y-the-last-man-1-60-volume-1-10-extras-free-download/'
    )
    monkeypatch.setattr(
        provider_catalog,
        'get_getcomics_series_candidates',
        lambda series: [{
            'source_url': source,
            'title': (
                'y the last man 1 60 volume 1 10 extras free download'
            ),
            'published_date': '2025-05-04',
            'category': 'other-comics',
        }],
    )
    response = mock.Mock(
        status_code=200,
        text=f'''<html><head>
        <meta property="og:url" content="{source}">
        </head><body class="postid-1952">
          <p><strong>Y - The Last Man #1 - 60 (2003-2008)</strong>
            Language: English | Year: 2003-2008 | Size: 582 MB</p>
          <p><a href="https://getcomics.org/dls/issues">Download Now</a></p>
          <p><strong>Y - The Last Man - Volume 1 - 10 (2003-2008)</strong>
            Language: English | Year: 2003-2008 | Size: 1.4 GB</p>
          <p><a href="https://getcomics.org/dls/volumes">Download Now</a></p>
        </body></html>''',
    )
    client = object.__new__(getcomics.GC)
    client.url = 'https://getcomics.org'
    client.query = {
        'comicname': 'Y: The Last Man', 'issue': '4', 'year': '2002',
    }
    client.headers = {}
    client.session = mock.Mock()
    client.session.get.return_value = response
    client.jd2 = None

    results = list(client.catalog_collection_results({
        'allow_packs': True,
        'IssueNumber': '4',
    }))

    assert len(results) == 1
    assert results[0]['issues'] == '#1 - 60'
    assert results[0]['catalog_collection'] is True


@pytest.mark.unit
def test_catalog_collection_prefers_narrow_subrange_over_whole_run(
    monkeypatch,
):
    source = 'https://getcomics.org/marvel/wolverine-vol-3-1-90-annuals/'
    monkeypatch.setattr(
        provider_catalog,
        'get_getcomics_series_candidates',
        lambda series: [{
            'source_url': source,
            'title': 'wolverine vol 3 1 90 annuals',
            'published_date': '2019-08-09',
            'category': 'marvel',
        }],
    )
    monkeypatch.setattr(
        getcomics,
        '_parse_legacy_issue_pack_links',
        lambda *args, **kwargs: [
            {
                'series': 'Wolverine #31 - 50',
                'site': 'download now',
                'year': '2005-2007',
                'issues': '#31 - 50',
                'size': '505 MB',
                'links': 'https://getcomics.org/dls/wolverine-31-50',
                'pack': True,
            },
            {
                'series': 'Wolverine Vol. 3 #1 - 90 + Annuals',
                'site': 'download now',
                'year': None,
                'issues': '#1 - 90',
                'size': '1.1 GB',
                'links': 'https://getcomics.org/dls/wolverine-1-90',
                'pack': True,
            },
        ],
    )
    response = mock.Mock(
        status_code=200,
        text=f'''<html><head>
        <meta property="og:url" content="{source}">
        </head><body class="postid-7199"></body></html>''',
    )
    client = object.__new__(getcomics.GC)
    client.url = 'https://getcomics.org'
    client.query = {'comicname': 'Wolverine', 'issue': '40', 'year': '2006'}
    client.headers = {}
    client.session = mock.Mock()
    client.session.get.return_value = response
    client.jd2 = None

    results = list(client.catalog_collection_results({
        'allow_packs': True,
        'IssueNumber': '40',
    }))

    assert len(results) == 1
    assert results[0]['issues'] == '#31 - 50'
    assert results[0]['size'] == '505 MB'


@pytest.mark.unit
def test_split_pack_selector_prefers_unique_narrowest_range():
    mirrors = [
        {
            'series': 'Wolverine #31 - 50',
            'issues': '#31 - 50',
            'year': '2005-2007',
            'links': 'https://example.test/wolverine-31-50-main',
        },
        {
            'series': 'Wolverine #31 - 50',
            'issues': '#31 - 50',
            'year': '2005-2007',
            'links': 'https://example.test/wolverine-31-50-mirror',
        },
        {
            'series': 'Wolverine Vol. 3 #1 - 90 + Annuals',
            'issues': '#1 - 90',
            'year': None,
            'links': 'https://example.test/wolverine-1-90',
        },
    ]

    selected = getcomics._select_pack_download(
        mirrors, '40', 'Wolverine'
    )

    assert selected['issues'] == '#31 - 50'


@pytest.mark.unit
def test_catalog_collection_title_requires_exact_series():
    assert getcomics._catalog_collection_title_matches(
        'Blacksad (Collection) (2000-2010)', 'Blacksad'
    ) is True
    assert getcomics._catalog_collection_title_matches(
        'Blacksad the Collected Stories (2020)', 'Blacksad'
    ) is True
    assert getcomics._catalog_collection_title_matches(
        'Blacksad Stories Collection', 'Blacksad'
    ) is False
    assert getcomics._catalog_collection_title_matches(
        'Y The Last Man 1 60 Volume 1 10 Extras Free Download',
        'Y: The Last Man',
    ) is True
    assert getcomics._catalog_collection_title_matches(
        'Wolverine Vol 3 1 90 Annuals', 'Wolverine'
    ) is True
    assert getcomics._catalog_collection_title_matches(
        'Wolverine #25 (2026)', 'Wolverine'
    ) is False
    assert getcomics._catalog_collection_title_matches(
        'Y The Last Man Omnibus Fan Made 2019', 'Y: The Last Man'
    ) is False
    assert getcomics._catalog_collection_title_matches(
        'Y The Last Man Book 1 5 2014 2015', 'Y: The Last Man'
    ) is False
    assert getcomics._catalog_collection_title_matches(
        'Y The Last Man Stories 1 60', 'Y: The Last Man'
    ) is False


def _release_candidate(link, pack=False):
    return {
        'pack': pack,
        'entry': {'id': link.rsplit('/', 1)[-1], 'link': link},
    }


@pytest.mark.unit
def test_exhausted_release_is_ranked_after_fresh_matching_release():
    exhausted = _release_candidate('https://getcomics.test/exhausted')
    alternate = _release_candidate('https://getcomics.test/alternate')

    assert getcomics._prioritize_release_candidates(
        [exhausted, alternate],
        {'https://getcomics.test/exhausted'},
    ) == [alternate, exhausted]


@pytest.mark.unit
def test_exhausted_release_post_id_matches_a_different_canonical_url():
    exhausted = {
        'pack': False,
        'entry': {
            'id': '324976',
            'link': 'https://getcomics.org/dc/example-1-2023/',
        },
    }
    alternate = _release_candidate('https://getcomics.test/alternate')

    assert getcomics._prioritize_release_candidates(
        [exhausted, alternate],
        {'id:324976'},
    ) == [alternate, exhausted]


@pytest.mark.unit
@pytest.mark.parametrize(
    ('url', 'expected'),
    [
        (
            'https://pixeldrain.com/u/2rUoqW6k',
            'https://pixeldrain.com/api/file/2rUoqW6k',
        ),
        ('https://www.pixeldrain.com/u/abc_123',
         'https://pixeldrain.com/api/file/abc_123'),
        ('https://pixeldrain.com/api/file/2rUoqW6k', None),
        ('https://example.com/u/2rUoqW6k', None),
    ],
)
def test_pixeldrain_landing_page_maps_to_file_api(url, expected):
    assert getcomics._pixeldrain_api_url(url) == expected


@pytest.mark.unit
def test_pixeldrain_list_id_accepts_only_list_landing_urls():
    assert getcomics._pixeldrain_list_id(
        'https://pixeldrain.com/l/3wquq5UF'
    ) == '3wquq5UF'
    assert getcomics._pixeldrain_list_id(
        'https://pixeldrain.com/u/3wquq5UF'
    ) is None


@pytest.mark.unit
def test_pixeldrain_list_selects_one_exact_downloadable_comic():
    files = [
        {
            'id': 'exact',
            'name': 'Dawn of DC Knight Terrors FCBD Special Edition 2023.cbr',
            'size': 100,
            'can_download': True,
            'availability': '',
        },
        {
            'id': 'other',
            'name': 'Dawn of DC We Are Legends Special Edition 2023.cbr',
            'size': 100,
            'can_download': True,
            'availability': '',
        },
    ]

    assert getcomics._select_pixeldrain_list_file(
        files, 'Dawn of DC Knight Terrors', 1000
    ) is files[0]


@pytest.mark.unit
def test_direct_collected_slugs_include_original_graphic_novel_marker():
    assert getcomics._direct_collected_slugs(
        'My Heroes Have Always Been Junkies', '2018', 'GN'
    )[0] == 'my-heroes-have-always-been-junkies-ogn-2018'


@pytest.mark.unit
def test_direct_collected_title_requires_exact_series_marker_and_year():
    assert getcomics._direct_collected_title_matches(
        'My Heroes Have Always Been Junkies (OGN) (2018) - GetComics',
        'My Heroes Have Always Been Junkies',
        '2018',
        'GN',
    )
    assert not getcomics._direct_collected_title_matches(
        'My Heroes Have Always Been Junkies (OGN) (2019) - GetComics',
        'My Heroes Have Always Been Junkies',
        '2018',
        'GN',
    )


@pytest.mark.unit
def test_collection_title_tokens_normalize_zero_padded_issue_numbers():
    label = 'Titans - Beast World - Waller Rising #1'
    filename = 'Titans - Beast World Waller Rising 001 (2024).cbz'

    assert getcomics._collection_title_tokens(label).issubset(
        getcomics._collection_title_tokens(filename)
    )


@pytest.mark.unit
def test_remote_zip_label_member_selects_one_zero_padded_exact_issue():
    from types import SimpleNamespace

    members = [
        SimpleNamespace(
            filename='DC Week/Titans - Beast World Waller Rising 001 (2024).cbz',
            file_size=100,
        ),
        SimpleNamespace(
            filename='DC Week/Another Comic 001 (2024).cbz',
            file_size=100,
        ),
    ]

    selected = getcomics._select_remote_zip_label_member(
        members, 'Titans - Beast World - Waller Rising #1', 1000
    )

    assert selected is members[0]


@pytest.mark.unit
def test_remote_zip_label_member_allows_one_non_numeric_provider_omission():
    from types import SimpleNamespace

    wanted = SimpleNamespace(
        filename='DC Week/Titans - Beast World Metropolis 001 (2024).cbz',
        file_size=100,
    )
    other = SimpleNamespace(
        filename='DC Week/Titans - Beast World Waller Rising 001 (2024).cbz',
        file_size=100,
    )

    assert getcomics._select_remote_zip_label_member(
        [wanted, other],
        'Titans - Beast World Tour - Metropolis #1',
        1000,
    ) is wanted


@pytest.mark.unit
def test_getcomics_search_uses_alternate_after_direct_release_exhaustion(
    monkeypatch,
):
    exhausted = _release_candidate('https://getcomics.test/exhausted')
    alternate = _release_candidate('https://getcomics.test/alternate')

    class Database:
        def select(self, sql, args=None):
            assert "status='Failed'" in sql
            assert args == ['comic', 'issue']
            return [{'mainlink': exhausted['entry']['link']}]

    collector = SimpleNamespace(
        check_for_results=lambda entries, *args, **kwargs: list(entries)
    )
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {'comicname': 'Example', 'issue': '1', 'year': '2024'}
    parser.issueid = None
    parser.comicid = None
    parser.search_format = ['%s %s']
    parser.cookie_receipt = lambda: None
    parser.direct_issue_results = lambda is_info: iter([exhausted])
    searches = []

    def perform_search(query, max_pages=None):
        searches.append((query, max_pages))
        return iter([alternate])

    parser.perform_search_queries = perform_search
    monkeypatch.setattr(getcomics.db, 'DBConnection', lambda: Database())
    monkeypatch.setattr(
        getcomics.search_filer, 'search_check', lambda: collector
    )
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(PACK_PRIORITY=False, DDL_QUERY_DELAY=0),
    )

    results = parser.search(
        is_info={
            'chktpb': 0,
            'IssueID': 'issue',
            'ComicID': 'comic',
            'allow_packs': False,
        }
    )

    assert results == [alternate]
    assert searches


@pytest.mark.unit
def test_pack_enabled_search_exhausts_exact_queries_before_collection(
    monkeypatch,
):
    exact = _release_candidate('https://getcomics.test/exact')
    collection = _release_candidate(
        'https://getcomics.test/collection', pack=True
    )
    collector = SimpleNamespace(
        check_for_results=lambda entries, *args, **kwargs: list(entries)
    )
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {'comicname': 'Example', 'issue': '1', 'year': '2024'}
    parser.issueid = None
    parser.comicid = None
    parser.search_format = ['%s #%s']
    parser.cookie_receipt = lambda: None
    parser.direct_issue_results = lambda is_info: iter([])
    searches = []

    def perform_search(query, max_pages=None):
        searches.append(query)
        if query == 'Example 2024':
            return iter([collection])
        return iter([exact])

    parser.perform_search_queries = perform_search
    monkeypatch.setattr(
        getcomics.search_filer, 'search_check', lambda: collector
    )
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(PACK_PRIORITY=False, DDL_QUERY_DELAY=0),
    )

    results = parser.search(
        is_info={
            'chktpb': 0,
            'IssueID': None,
            'ComicID': None,
            'allow_packs': True,
        }
    )

    assert results == [exact]
    assert searches == ['Example #1']


@pytest.mark.unit
def test_pack_enabled_search_prefers_predictable_issue_before_indexed_pack(
    monkeypatch,
):
    exact = _release_candidate('https://getcomics.test/exact')
    collection = _release_candidate(
        'https://getcomics.test/collection', pack=True
    )
    collector = SimpleNamespace(
        check_for_results=lambda entries, *args, **kwargs: list(entries)
    )
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {'comicname': 'Example', 'issue': '1', 'year': '2024'}
    parser.issueid = None
    parser.comicid = None
    parser.search_format = ['%s #%s']
    parser.cookie_receipt = lambda: None
    parser.direct_issue_results = lambda is_info: iter([exact])
    indexed_calls = []

    def indexed_results(is_info):
        indexed_calls.append(True)
        return iter([collection])

    parser.indexed_pack_results = indexed_results
    monkeypatch.setattr(
        getcomics.search_filer, 'search_check', lambda: collector
    )
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(PACK_PRIORITY=False, DDL_QUERY_DELAY=0),
    )

    results = parser.search(
        is_info={
            'chktpb': 0,
            'IssueID': None,
            'ComicID': None,
            'allow_packs': True,
        }
    )

    assert results == [exact]
    assert indexed_calls == []


@pytest.mark.unit
def test_pack_enabled_search_uses_collection_after_exact_queries_fail(
    monkeypatch,
):
    collection = _release_candidate(
        'https://getcomics.test/collection', pack=True
    )
    collector = SimpleNamespace(
        check_for_results=lambda entries, *args, **kwargs: list(entries)
    )
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {'comicname': 'Example', 'issue': '1', 'year': '2024'}
    parser.issueid = None
    parser.comicid = None
    parser.search_format = ['%s #%s']
    parser.cookie_receipt = lambda: None
    parser.direct_issue_results = lambda is_info: iter([])
    searches = []

    def perform_search(query, max_pages=None):
        searches.append(query)
        if query == 'Example 2024':
            return iter([collection])
        return iter([])

    parser.perform_search_queries = perform_search
    monkeypatch.setattr(
        getcomics.search_filer, 'search_check', lambda: collector
    )
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(PACK_PRIORITY=False, DDL_QUERY_DELAY=0),
    )

    results = parser.search(
        is_info={
            'chktpb': 0,
            'IssueID': None,
            'ComicID': None,
            'allow_packs': True,
        }
    )

    assert results == [collection]
    assert searches == ['Example #1', 'Example 2024']


@pytest.mark.unit
def test_pack_enabled_search_retains_issue_query_pack_when_broad_query_misses(
    monkeypatch,
):
    collection = _release_candidate(
        'https://getcomics.test/issue-ranked-collection', pack=True
    )
    collector = SimpleNamespace(
        check_for_results=lambda entries, *args, **kwargs: list(entries)
    )
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {'comicname': 'Example', 'issue': '1', 'year': '2024'}
    parser.issueid = None
    parser.comicid = None
    parser.search_format = ['%s #%s']
    parser.cookie_receipt = lambda: None
    parser.direct_issue_results = lambda is_info: iter([])
    searches = []

    def perform_search(query, max_pages=None):
        searches.append(query)
        if query == 'Example #1':
            return iter([collection])
        return iter([])

    parser.perform_search_queries = perform_search
    monkeypatch.setattr(
        getcomics.search_filer, 'search_check', lambda: collector
    )
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(PACK_PRIORITY=False, DDL_QUERY_DELAY=0),
    )

    results = parser.search(
        is_info={
            'chktpb': 0,
            'IssueID': None,
            'ComicID': None,
            'allow_packs': True,
        }
    )

    assert results == [collection]
    assert searches == ['Example #1', 'Example 2024']


@pytest.mark.unit
def test_fcbd_search_checks_yearly_collection_after_exact_issue(monkeypatch):
    collection = _release_candidate(
        'https://getcomics.test/fcbd-2018-collection'
    )
    collector = SimpleNamespace(
        check_for_results=lambda entries, *args, **kwargs: list(entries)
    )
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {
        'comicname': 'Free Comic Book Day 2018 (Avengers/Captain America)',
        'issue': '1',
        'year': '2018',
    }
    parser.issueid = None
    parser.comicid = None
    parser.search_format = ['%s #%s']
    parser.cookie_receipt = lambda: None
    parser.direct_issue_results = lambda is_info: iter([])
    parser.fcbd_collection_results = lambda is_info: iter([collection])
    searches = []

    def perform_search(query, max_pages=None):
        searches.append(query)
        return iter([])

    parser.perform_search_queries = perform_search
    monkeypatch.setattr(
        getcomics.search_filer, 'search_check', lambda: collector
    )
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(PACK_PRIORITY=False, DDL_QUERY_DELAY=0),
    )

    results = parser.search(
        is_info={
            'chktpb': 0,
            'IssueID': None,
            'ComicID': None,
            'allow_packs': False,
        }
    )

    assert results == [collection]
    assert searches == [
        'Avengers/Captain America #1 FCBD 2018',
        'Avengers/Captain America FCBD 2018',
    ]


@pytest.mark.unit
def test_fcbd_collection_result_is_scoped_to_same_year_and_special():
    query = {
        'comicname': 'Absolute Power 2024 FCBD Special Edition',
        'issue': '1',
        'year': '2024',
    }

    result = getcomics._fcbd_collection_result(
        'FCBD 2024 Collection', query
    )

    assert result['title'] == (
        'Absolute Power 2024 FCBD Special Edition #1 (2024)'
    )
    assert result['pack'] is False
    assert getcomics._fcbd_collection_result(
        'FCBD 2023 Collection', query
    ) is None
    assert getcomics._fcbd_collection_result(
        'Absolute Power Collection (2024)', query
    ) is None


@pytest.mark.unit
def test_fcbd_exact_result_accepts_publisher_title_but_not_event_pack():
    query = {
        'comicname': 'Free Comic Book Day 2015 (Secret Wars)',
        'issue': '0',
        'year': '2015',
    }

    result = getcomics._fcbd_exact_result(
        'Secret Wars #0 (FCBD 2015)', query
    )

    assert result['series'] == query['comicname']
    assert result['pack'] is False
    assert getcomics._fcbd_exact_result(
        'Secret Wars #1 - 10 + FCBD (2015)', query
    ) is None
    assert getcomics._fcbd_exact_result(
        'Avengers #0 (FCBD 2015)', query
    ) is None


@pytest.mark.unit
def test_candidate_collector_keeps_multiple_verified_release_pages(
    monkeypatch,
):
    checker = search_filer.search_check()
    candidates = [
        _release_candidate('https://getcomics.test/single'),
        _release_candidate('https://getcomics.test/pack', pack=True),
        _release_candidate('https://getcomics.test/single'),
    ]
    monkeypatch.setattr(
        checker, '_process_entry', lambda entry, is_info: entry
    )

    assert checker.check_for_results(
        candidates, {}, prefer_pack=True
    ) == [candidates[1], candidates[0]]


@pytest.mark.unit
def test_candidate_collector_scans_past_exhausted_preferred_release(
    monkeypatch,
):
    checker = search_filer.search_check()
    exhausted = _release_candidate('https://getcomics.test/exhausted')
    fresh = _release_candidate('https://getcomics.test/fresh')
    monkeypatch.setattr(
        checker, '_process_entry', lambda entry, is_info: entry
    )

    assert checker.check_for_results(
        [exhausted, fresh],
        {},
        max_results=1,
        deprioritize_keys={'https://getcomics.test/exhausted'},
    ) == [fresh]


@pytest.mark.unit
def test_selected_download_narrows_advertised_pack_range(monkeypatch):
    comicinfo, packinfo = pack_state()
    comicinfo[0]['nzbid'] = 'justice-league-pack'
    monkeypatch.setattr(
        mylar,
        'PACK_ISSUEIDS_DONT_QUEUE',
        {str(issue): 'justice-league-pack' for issue in range(51)},
    )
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
    assert set(mylar.PACK_ISSUEIDS_DONT_QUEUE) == {
        str(issue) for issue in range(37)
    }


@pytest.mark.unit
def test_selected_download_keeps_decimal_issues_inside_range():
    comicinfo, packinfo = pack_state(last_issue=20)
    packinfo['pack_issuelist']['issues'].extend(
        [
            {'issueid': 'decimal-1.3', 'int_iss': 1300, 'issuenumber': '1.3'},
            {'issueid': 'decimal-18.1', 'int_iss': 18100, 'issuenumber': '18.1'},
        ]
    )

    download = {'issues': None, 'series': 'Example #1 - 20'}
    assert getcomics._reconcile_pack_download(download, comicinfo, packinfo)
    assert download['issues'] == '#1 - 20'
    assert {'decimal-1.3', 'decimal-18.1'}.issubset(
        {issue['issueid'] for issue in packinfo['pack_issuelist']['issues']}
    )


@pytest.mark.unit
def test_selected_download_rejects_range_outside_candidate():
    comicinfo, packinfo = pack_state(last_issue=36)

    assert not getcomics._reconcile_pack_download(
        {'issues': '37 - 50', 'series': 'Justice League'}, comicinfo, packinfo
    )


@pytest.mark.unit
def test_selected_download_rejects_subrange_missing_requested_issue():
    comicinfo, packinfo = pack_state(last_issue=48)
    comicinfo[0]['IssueNumber'] = '37'

    assert not getcomics._reconcile_pack_download(
        {'issues': '#1 - 12', 'series': 'Outcast #1 - 12'},
        comicinfo,
        packinfo,
    )


@pytest.mark.unit
def test_selected_download_rejects_wrong_volume_with_absurd_range(monkeypatch):
    comicinfo, packinfo = pack_state(last_issue=52)
    comicinfo[0]['ComicID'] = '42563'
    database = mock.Mock()
    database.select.return_value = [
        {'Int_IssueNumber': issue * 1000} for issue in range(53)
    ]
    monkeypatch.setattr(getcomics.db, 'DBConnection', lambda: database)

    assert not getcomics._reconcile_pack_download(
        {
            'issues': '#0 - 904',
            'series': 'Action Comics #0 - 904 (1938-2011)',
        },
        comicinfo,
        packinfo,
    )


@pytest.mark.unit
def test_selected_download_fails_closed_when_watch_bounds_cannot_be_read(
    monkeypatch,
):
    comicinfo, packinfo = pack_state(last_issue=52)
    comicinfo[0]['ComicID'] = '42563'
    database = mock.Mock()
    database.select.side_effect = RuntimeError('database unavailable')
    monkeypatch.setattr(getcomics.db, 'DBConnection', lambda: database)

    assert not getcomics._reconcile_pack_download(
        {
            'issues': '#0 - 904',
            'series': 'Action Comics #0 - 904 (1938-2011)',
        },
        comicinfo,
        packinfo,
    )


@pytest.mark.unit
def test_selected_download_allows_pack_slightly_larger_than_watchlist(monkeypatch):
    comicinfo, packinfo = pack_state(last_issue=52)
    comicinfo[0]['ComicID'] = 'example'
    database = mock.Mock()
    database.select.return_value = [
        {'Int_IssueNumber': issue * 1000} for issue in range(53)
    ]
    monkeypatch.setattr(getcomics.db, 'DBConnection', lambda: database)
    packinfo['pack_issuelist']['issue_range'] = list(range(58))

    assert getcomics._reconcile_pack_download(
        {'issues': '#0 - 57', 'series': 'Example #0 - 57'},
        comicinfo,
        packinfo,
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
def test_persisted_verified_pack_restores_bounded_range_without_issue_map():
    packinfo = {
        'pack': True,
        'pack_numbers': None,
        'pack_issuelist': None,
        'persisted_verified': True,
    }

    assert getcomics._reconcile_pack_download(
        {'issues': None, 'series': "Jupiter's Legacy Vol. 2 #1 - 5"},
        None,
        packinfo,
    )
    assert packinfo['pack_numbers'] == '#1 - 5'


@pytest.mark.unit
def test_year_range_is_not_treated_as_issue_range():
    assert getcomics._issue_range_from_release(
        None, 'Justice League Free Download (2012-2015)'
    ) is None


@pytest.mark.unit
def test_pack_parser_extracts_volume_before_reboot_qualifier():
    parsed = getcomics._parse_issue_pack_title(
        'Action Comics Vol. 2 (New 52) #0 - 52 + Annuals (2012-2016)'
    )

    assert parsed['series'] == 'Action Comics'
    assert parsed['volume'] == '2'
    assert parsed['issues'] == '#0 - 52'


@pytest.mark.unit
def test_direct_download_ranges_are_bounded_and_contiguous():
    assert list(getcomics._iter_byte_ranges(5, 30, 10)) == [
        (5, 14),
        (15, 24),
        (25, 29),
    ]


def test_parallel_range_batches_append_only_complete_ordered_data(
    tmp_path, monkeypatch,
):
    payload = bytes(range(100))

    class Response:
        status_code = 206

        def __init__(self, start, end):
            self.headers = {
                'Content-Range': 'bytes %s-%s/%s'
                % (start, end, len(payload)),
            }
            self.start = start
            self.end = end

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def iter_content(self, chunk_size=None):
            yield payload[self.start:self.end + 1]

    class Session:
        cookies = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, _link, headers=None, **_kwargs):
            start, end = map(
                int, headers['Range'].removeprefix('bytes=').split('-')
            )
            return Response(start, end)

    monkeypatch.setattr(getcomics.requests, 'Session', Session)
    destination = tmp_path / 'archive.zip'
    destination.write_bytes(payload[:20])

    written = getcomics._write_parallel_range_batches(
        Session(), 'https://one.comicfiles.ru/archive.zip', {},
        str(destination), 20, len(payload), workers=4, segment_size=10,
    )

    assert written == 80
    assert destination.read_bytes() == payload
    assert not list(tmp_path.glob('*.range-*.part'))


def test_direct_download_parallel_workers_are_bounded(monkeypatch):
    monkeypatch.delenv('MYLAR_CDN_SEGMENTS', raising=False)
    assert getcomics._direct_download_parallel_workers() == 2

    monkeypatch.setenv('MYLAR_CDN_SEGMENTS', '100')
    assert getcomics._direct_download_parallel_workers() == 2

    monkeypatch.setenv('MYLAR_CDN_SEGMENTS', '2')
    assert getcomics._direct_download_parallel_workers() == 2

    monkeypatch.setenv('MYLAR_CDN_SEGMENTS', 'invalid')
    assert getcomics._direct_download_parallel_workers() == 2


def test_parallel_range_batch_failure_preserves_contiguous_partial(
    tmp_path, monkeypatch,
):
    payload = bytes(range(100))

    class Response:
        status_code = 206

        def __init__(self, start, end):
            self.headers = {
                'Content-Range': 'bytes %s-%s/%s'
                % (start, end, len(payload)),
            }
            self.start = start
            self.end = end

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def iter_content(self, chunk_size=None):
            if self.start == 30:
                raise getcomics.requests.exceptions.ReadTimeout('test')
            yield payload[self.start:self.end + 1]

    class Session:
        cookies = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, _link, headers=None, **_kwargs):
            start, end = map(
                int, headers['Range'].removeprefix('bytes=').split('-')
            )
            return Response(start, end)

    monkeypatch.setattr(getcomics.requests, 'Session', Session)
    destination = tmp_path / 'archive.zip'
    destination.write_bytes(payload[:20])

    with pytest.raises(getcomics.BoundedRangeRetry):
        getcomics._write_parallel_range_batches(
            Session(), 'https://one.comicfiles.ru/archive.zip', {},
            str(destination), 20, 60, workers=4, segment_size=10,
            )

    assert destination.read_bytes() == payload[:30]
    assert not list(tmp_path.glob('*.range-*.part'))


def test_parallel_limit_falls_back_from_latest_contiguous_offset(
    tmp_path, monkeypatch,
):
    destination = tmp_path / 'archive.zip'
    destination.write_bytes(b'12345')

    def parallel(*_args, **_kwargs):
        with open(destination, 'ab') as stream:
            stream.write(b'678')
        raise getcomics.BoundedRangeRetry('host limited parallel requests')

    starts = []

    def bounded(_session, _url, _headers, stream, start, end):
        starts.append((start, end))
        stream.write(b'90')

    monkeypatch.setattr(getcomics, '_write_parallel_range_batches', parallel)
    monkeypatch.setattr(
        getcomics, '_iter_byte_ranges', lambda start, total: [(start, total - 1)]
    )
    monkeypatch.setattr(getcomics, '_write_bounded_range', bounded)

    written = getcomics._write_adaptive_parallel_ranges(
        object(), 'https://one.comicfiles.ru/archive.zip', {},
        str(destination), 5, 10,
    )

    assert written == 5
    assert starts == [(8, 9)]
    assert destination.read_bytes() == b'1234567890'


def test_parallel_limit_falls_back_when_destination_does_not_exist(
    tmp_path, monkeypatch,
):
    destination = tmp_path / 'archive.zip'

    def parallel(*_args, **_kwargs):
        raise getcomics.BoundedRangeRetry('first batch was host limited')

    starts = []

    def bounded(_session, _url, _headers, stream, start, end):
        starts.append((start, end))
        stream.write(b'payload')

    monkeypatch.setattr(getcomics, '_write_parallel_range_batches', parallel)
    monkeypatch.setattr(
        getcomics, '_iter_byte_ranges', lambda start, total: [(start, total - 1)]
    )
    monkeypatch.setattr(getcomics, '_write_bounded_range', bounded)

    written = getcomics._write_adaptive_parallel_ranges(
        object(), 'https://one.comicfiles.ru/archive.zip', {},
        str(destination), 0, 7,
    )

    assert written == 7
    assert starts == [(0, 6)]
    assert destination.read_bytes() == b'payload'


@pytest.mark.unit
def test_collection_queue_ids_are_scoped_to_watched_series():
    assert getcomics._ddl_queue_id('7609', '70918', True) == '7609-70918'
    assert getcomics._ddl_queue_id('7609', '4613', True) == '7609-4613'
    assert getcomics._ddl_queue_id('7609', '70918', False) == '7609-70918'
    assert getcomics._ddl_queue_id('198527', 'fcbd-avengers', False) != (
        getcomics._ddl_queue_id('198527', 'fcbd-spiderman', False)
    )
    assert getcomics._ddl_queue_id('page', 'comic', False, 2) == 'page-comic-2'
    assert getcomics._ddl_queue_id('page-comic', 'comic', False) == 'page-comic'
    assert getcomics._ddl_queue_id('page-comic-2', 'comic', False, 2) == (
        'page-comic-2'
    )
    assert getcomics._ddl_queue_id('page', '2', False, 2) == 'page-2-2'
    assert getcomics._ddl_queue_id(
        '13045', '71032', True, issue_range='#17 - 30'
    ) == '13045-71032-17-30'
    assert getcomics._ddl_queue_id(
        '13045', '71032', True, issue_range='#31 - 37'
    ) == '13045-71032-31-37'
    assert getcomics._ddl_queue_id(
        '13045-71032-17-30', '71032', True, issue_range='#17 - 30'
    ) == '13045-71032-17-30'
    assert getcomics._ddl_exact_member_queue_id(
        '83452', '27642', '239443'
    ) == '83452-27642-239443'
    assert getcomics._ddl_exact_member_queue_id(
        '83452', '27642', '345548'
    ) == '83452-27642-345548'


def test_retry_queue_ids_reuse_the_existing_record():
    assert getcomics._ddl_retry_queue_id('24781', 1) == '24781'
    assert getcomics._ddl_retry_queue_id('24781-85318', 1) == '24781-85318'
    assert getcomics._ddl_retry_queue_id('24781-85318', 2) == (
        '24781-85318-retry-2'
    )


def test_predictable_issue_slug_and_fuzzy_year_candidates():
    assert getcomics._getcomics_slug('DC K.O.: The Joker vs. Red Hood') == (
        'dc-k-o-the-joker-vs-red-hood'
    )
    assert getcomics._direct_issue_years('2025') == [2025]
    assert getcomics._direct_issue_years('2023', '1') == [
        2023,
        2022,
        2024,
        2021,
        2025,
    ]
    assert getcomics._direct_issue_slugs(
        'DC Universe: Rebirth', '1', '2016'
    ) == [
        'dc-universe-rebirth-1-2016',
        'dc-universe-rebirth-1',
    ]
    assert getcomics._direct_issue_slugs(
        'Avengers Standoff: Assault On Pleasant Hill Omega', '1', '2016'
    ) == [
        'avengers-standoff-assault-on-pleasant-hill-omega-1-2016',
        'avengers-standoff-assault-on-pleasant-hill-omega-1',
        'avengers-standoff-assault-pleasant-hill-omega-1-2016',
        'avengers-standoff-assault-pleasant-hill-omega-1',
    ]
    assert getcomics._direct_issue_slugs(
        'Giant-Size Incredible Hulk', '1', '2024', oneoff=True
    ) == [
        'giant-size-incredible-hulk-1-2024',
        'giant-size-incredible-hulk-1',
        'giant-size-incredible-hulk-2024',
        'giant-size-incredible-hulk',
        'giant-size-hulk-1-2024',
        'giant-size-hulk-1',
        'giant-size-hulk-2024',
        'giant-size-hulk',
    ]


def test_direct_issue_probe_builds_a_search_candidate():
    url = 'https://getcomics.org/marvel/ultimate-black-panther-19-2025/'
    response = mock.Mock(
        status_code=200,
        text=f'''<html><head>
        <meta property="og:url" content="{url}">
        <meta property="og:title" content="Ultimate Black Panther #19 (2025) – GetComics">
        <meta property="article:published_time" content="2025-08-20T05:48:06+00:00">
        </head><body class="postid-376439">Size : 44 MB</body></html>''',
    )
    database = mock.Mock()
    database.selectone.return_value.fetchone.return_value = {
        'ComicPublisher': 'Marvel'
    }
    gc = getcomics.GC.__new__(getcomics.GC)
    gc.query = {
        'comicname': 'Ultimate Black Panther',
        'issue': '19',
        'year': '2025',
    }
    gc.url = 'https://getcomics.org'
    gc.headers = {}
    gc.session = mock.Mock()
    gc.session.get.return_value = response
    gc.pack_receipts = []

    with mock.patch.object(getcomics.db, 'DBConnection', return_value=database):
        results = list(
            gc.direct_issue_results(
                {'chktpb': 0, 'ComicID': '156647', 'UseFuzzy': None}
            )
        )

    assert len(results) == 1
    assert results[0]['id'] == '376439'
    assert results[0]['link'] == url
    assert results[0]['size'] == '44M'


def test_oneoff_direct_probe_uses_db_issue_and_legacy_no_year_url():
    legacy_url = 'https://getcomics.org/dc/dc-universe-rebirth-1/'

    def response_for(url, **kwargs):
        if url != legacy_url:
            return mock.Mock(status_code=404)
        return mock.Mock(
            status_code=200,
            text=f'''<html><head>
            <meta property="og:url" content="{legacy_url}">
            <meta property="og:title" content="DC Universe - Rebirth #1 - GetComics">
            <meta property="article:published_time" content="2016-05-25T00:00:00+00:00">
            </head><body class="postid-12345">Year : 2016 | Size : 132 MB</body></html>''',
        )

    database = mock.Mock()
    database.selectone.return_value.fetchone.return_value = {
        'ComicPublisher': 'DC'
    }
    gc = getcomics.GC.__new__(getcomics.GC)
    gc.query = {
        'comicname': 'DC Universe: Rebirth',
        'issue': None,
        'year': '2016',
    }
    gc.url = 'https://getcomics.org'
    gc.headers = {}
    gc.session = mock.Mock()
    gc.session.get.side_effect = response_for
    gc.pack_receipts = []

    with mock.patch.object(getcomics.db, 'DBConnection', return_value=database):
        results = list(gc.direct_issue_results({
            'chktpb': 0,
            'ComicID': '90597',
            'IssueNumber': '1',
            'UseFuzzy': None,
        }))

    assert len(results) == 1
    assert results[0]['link'] == legacy_url
    assert results[0]['year'] == '2016'
    assert results[0]['title'].endswith('(2016)')


def test_oneoff_direct_probe_uses_separate_canonical_issue_context():
    legacy_url = 'https://getcomics.org/dc/dc-universe-rebirth-1/'

    def response_for(url, **kwargs):
        if url != legacy_url:
            return mock.Mock(status_code=404)
        return mock.Mock(
            status_code=200,
            text=f'''<html><head>
            <meta property="og:url" content="{legacy_url}">
            <meta property="og:title" content="DC Universe - Rebirth #1 - GetComics">
            </head><body class="postid-12345">Year : 2016 | Size : 132 MB</body></html>''',
        )

    database = mock.Mock()
    database.selectone.return_value.fetchone.return_value = {
        'ComicPublisher': 'DC'
    }
    gc = getcomics.GC.__new__(getcomics.GC)
    gc.query = {
        'comicname': 'DC Universe: Rebirth',
        'issue': None,
        'year': '2016',
    }
    gc.url = 'https://getcomics.org'
    gc.headers = {}
    gc.session = mock.Mock()
    gc.session.get.side_effect = response_for
    gc.pack_receipts = []

    with mock.patch.object(getcomics.db, 'DBConnection', return_value=database):
        results = list(gc.direct_issue_results({
            'chktpb': 0,
            'ComicID': '90597',
            'IssueNumber': None,
            'requested_issue_number': '1',
            'UseFuzzy': None,
        }))

    assert len(results) == 1
    assert results[0]['link'] == legacy_url


def test_oneoff_direct_probe_allows_boundary_cover_year():
    exact_url = (
        'https://getcomics.org/marvel/logan-shadow-society-1-1997/'
    )

    def response_for(url, **kwargs):
        if url != exact_url:
            return mock.Mock(status_code=404)
        return mock.Mock(
            status_code=200,
            text=f'''<html><head>
            <meta property="og:url" content="{exact_url}">
            <meta property="og:title" content="Logan Shadow Society #1 (1997) - GetComics">
            </head><body class="postid-12346">Year : 1997 | Size : 70 MB</body></html>''',
        )

    database = mock.Mock()
    database.selectone.return_value.fetchone.return_value = {
        'ComicPublisher': 'Marvel'
    }
    gc = getcomics.GC.__new__(getcomics.GC)
    gc.query = {
        'comicname': 'Logan: Shadow Society',
        'issue': '1',
        'year': '1996',
    }
    gc.url = 'https://getcomics.org'
    gc.headers = {}
    gc.session = mock.Mock()
    gc.session.get.side_effect = response_for
    gc.pack_receipts = []
    gc.oneoff = False

    with mock.patch.object(getcomics.db, 'DBConnection', return_value=database):
        results = list(gc.direct_issue_results({
            'chktpb': 0,
            'ComicID': '28565',
            'IssueNumber': '1',
            'UseFuzzy': None,
            'booktype': 'One-Shot',
            'IssueDate': '1996-12-31',
        }))

    assert len(results) == 1
    assert results[0]['link'] == exact_url
    assert results[0]['year'] == '1997'


@pytest.mark.unit
def test_oneoff_alias_accepts_only_safe_brand_adjective_difference():
    query = {
        'comicname': 'Giant-Size Incredible Hulk',
        'issue': '1',
        'year': '2024',
    }

    result = getcomics._oneoff_alias_result(
        'Giant-Size Hulk #1 (2024)', query, oneoff=True
    )

    assert result['series'] == 'Giant-Size Incredible Hulk'
    assert getcomics._oneoff_alias_queries(
        query['comicname'], '1', '2024', oneoff=True
    ) == ['Giant-Size Hulk #1 (2024)']
    assert getcomics._oneoff_alias_result(
        'Giant-Size Thor #1 (2024)', query, oneoff=True
    ) is None
    assert getcomics._oneoff_alias_result(
        'Giant-Size Hulk Deluxe Edition #1 (2024)', query, oneoff=True
    ) is None


@pytest.mark.unit
def test_numberless_exact_oneoff_is_issue_one_only():
    query = {
        'comicname': 'Logan: Path of the Warlord',
        'issue': '1',
        'year': '1996',
    }

    result = getcomics._oneoff_alias_result(
        'Logan Path of the Warlord (1996)', query, oneoff=True
    )
    assert result['series'] == query['comicname']
    assert result['year'] == '1996'
    assert getcomics._oneoff_alias_result(
        'Logan Path of the Warlord (1996)',
        dict(query, issue='2'),
        oneoff=True,
    ) is None
    assert getcomics._oneoff_alias_result(
        'Logan Path of the Warlord Omnibus (1996)', query, oneoff=True
    ) is None


@pytest.mark.unit
def test_numberless_exact_oneoff_can_defer_year_to_page_metadata():
    result = getcomics._oneoff_alias_result(
        'X-Men Original Sin',
        {'comicname': 'X-Men: Original Sin', 'issue': '1', 'year': '2008'},
        oneoff=True,
    )

    assert result['year'] is None


@pytest.mark.unit
def test_numberless_oneoff_adds_bounded_direct_slugs():
    slugs = getcomics._direct_issue_slugs(
        'Logan: Path of the Warlord', '1', '1996', oneoff=True
    )

    assert 'logan-path-of-the-warlord-1996' in slugs
    assert 'logan-path-of-the-warlord' in slugs
    assert 'logan-path-of-the-warlord' not in getcomics._direct_issue_slugs(
        'Logan: Path of the Warlord', '1', '1996', oneoff=False
    )


@pytest.mark.unit
def test_oneoff_aliases_cover_provider_possessive_and_special_differences():
    harley = {
        'comicname': "Harley Quinn's Villain of the Year",
        'issue': '1',
        'year': '2019',
    }
    dc_special = {
        'comicname': "DC's Year of the Villain Special",
        'issue': '1',
        'year': '2019',
    }

    assert "Harley Quinn Villain of the Year" in (
        getcomics._oneoff_alias_comicnames(
            harley['comicname'], oneoff=True
        )
    )
    assert "DC's Year of the Villain" in (
        getcomics._oneoff_alias_comicnames(
            dc_special['comicname'], oneoff=True
        )
    )
    assert getcomics._oneoff_alias_result(
        'Harley Quinn - Villain Of The Year #1 (2019)',
        harley,
        oneoff=False,
    )['series'] == harley['comicname']
    assert getcomics._oneoff_alias_result(
        "DC's Year Of The Villain #1 (2019)",
        dc_special,
        oneoff=False,
    )['series'] == dc_special['comicname']
    assert getcomics._oneoff_alias_result(
        'Harley Quinn - Villain Of The Year #2 (2019)',
        harley,
        oneoff=True,
    ) is None


@pytest.mark.unit
def test_annual_alias_accepts_only_adjacent_matching_release_year():
    query = {
        'comicname': 'Superman Annual: Year One Thousand',
        'issue': '1',
        'year': '2026',
    }
    provider_title = 'Superman 2026 Annual - Year One Thousand #1 (2026)'

    aliases = getcomics._oneoff_alias_comicnames(
        query['comicname'], oneoff=False, year=query['year']
    )
    assert 'Superman 2026 Annual: Year One Thousand' in aliases
    assert getcomics._oneoff_alias_result(
        provider_title, query, oneoff=False
    )['series'] == query['comicname']
    assert getcomics._oneoff_alias_result(
        provider_title.replace('#1', '#2'), query, oneoff=False
    ) is None
    assert getcomics._oneoff_alias_result(
        provider_title.replace('(2026)', '(2025)'), query, oneoff=False
    ) is None
    assert getcomics._oneoff_alias_result(
        'Batman 2026 Annual - Year One Thousand #1 (2026)',
        query,
        oneoff=False,
    ) is None


@pytest.mark.unit
def test_annual_year_alias_adds_predictable_issue_slug():
    slugs = getcomics._direct_issue_slugs(
        'Superman Annual: Year One Thousand', '1', '2026'
    )

    assert (
        'superman-2026-annual-year-one-thousand-1-2026' in slugs
    )


@pytest.mark.unit
def test_direct_issue_probe_includes_the_issue_release_year():
    exact_url = 'https://getcomics.org/dc/supergirl-annual-2-2019/'
    requested_urls = []

    def response_for(url, **kwargs):
        requested_urls.append(url)
        if url != exact_url:
            return mock.Mock(status_code=404)
        return mock.Mock(
            status_code=200,
            text=f'''<html><head>
            <meta property="og:url" content="{exact_url}">
            <meta property="og:title" content="Supergirl Annual #2 (2019) – GetComics">
            <meta property="article:published_time" content="2019-11-27T00:00:00+00:00">
            </head><body class="postid-146864">Year : 2019 | Size : 44 MB</body></html>''',
        )

    database = mock.Mock()
    database.selectone.return_value.fetchone.return_value = {
        'ComicPublisher': 'DC'
    }
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {
        'comicname': 'Supergirl Annual',
        'issue': '2',
        'year': '2016',
    }
    parser.url = 'https://getcomics.org'
    parser.headers = {}
    parser.session = mock.Mock()
    parser.session.get.side_effect = response_for
    parser.pack_receipts = []
    parser.oneoff = False

    with mock.patch.object(getcomics.db, 'DBConnection', return_value=database):
        results = list(parser.direct_issue_results({
            'chktpb': 0,
            'ComicID': '103836',
            'IssueNumber': '2',
            'UseFuzzy': None,
            'StoreDate': '2019-11-27',
            'IssueDate': '2020-01-01',
        }))

    assert len(results) == 1
    assert results[0]['link'] == exact_url
    assert exact_url in requested_urls


def test_oneoff_direct_probe_uses_safe_brand_adjective_slug():
    exact_url = 'https://getcomics.org/marvel/giant-size-hulk-1-2024/'

    def response_for(url, **kwargs):
        if url != exact_url:
            return mock.Mock(status_code=404)
        return mock.Mock(
            status_code=200,
            text=f'''<html><head>
            <meta property="og:url" content="{exact_url}">
            <meta property="og:title" content="Giant-Size Hulk #1 (2024) – GetComics">
            <meta property="article:published_time" content="2024-05-29T00:00:00+00:00">
            </head><body class="postid-338427">Year : 2024 | Size : 96 MB</body></html>''',
        )

    database = mock.Mock()
    database.selectone.return_value.fetchone.return_value = {
        'ComicPublisher': 'Marvel'
    }
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {
        'comicname': 'Giant-Size Incredible Hulk',
        'issue': '1',
        'year': '2024',
    }
    parser.url = 'https://getcomics.org'
    parser.headers = {}
    parser.session = mock.Mock()
    parser.session.get.side_effect = response_for
    parser.pack_receipts = []
    # Normal watched issues use oneoff=False even when the ComicVine series
    # itself is explicitly typed as a One-Shot.
    parser.oneoff = False

    with mock.patch.object(getcomics.db, 'DBConnection', return_value=database):
        results = list(parser.direct_issue_results({
            'chktpb': 0,
            'ComicID': '159206',
            'IssueNumber': '1',
            'UseFuzzy': None,
            'booktype': 'One-Shot',
        }))

    assert len(results) == 1
    assert results[0]['link'] == exact_url
    assert results[0]['series'] == 'Giant-Size Incredible Hulk'
    assert results[0]['title'] == (
        'Giant-Size Incredible Hulk #1 (2024)'
    )


def test_only_numbered_title_only_fallback_has_page_limit():
    query = {'comicname': 'Nightwing', 'issue': '1', 'year': '2024'}

    assert getcomics._search_page_limit(
        'Nightwing', query, {'chktpb': 0}
    ) == 5
    assert getcomics._search_page_limit(
        'Nightwing #1', query, {'chktpb': 0}
    ) is None
    assert getcomics._search_page_limit(
        'Nightwing', query, {'chktpb': 1}
    ) is None


@pytest.mark.parametrize(
    'title,series,issues,year,volume,annuals',
    [
        (
            'Justice League Dark #0 – 37 + Annual (2012-2015)',
            'Justice League Dark',
            '#0 - 37',
            '2012-2015',
            None,
            True,
        ),
        (
            'Justice League Dark (000-040+)(2011-2015) (digital)',
            'Justice League Dark',
            '#0 - 40',
            '2011-2015',
            None,
            False,
        ),
        (
            'Miracleman Vol. 1 #1 – 16 (Marvel) (2014-2015)',
            'Miracleman',
            '#1 - 16',
            '2014-2015',
            '1',
            False,
        ),
        (
            'Miracleman – Apocrypha #1 – 3 (1991-1992)',
            'Miracleman - Apocrypha',
            '#1 - 3',
            '1991-1992',
            None,
            False,
        ),
        (
            'X-Factor #1 – 10 (2020-2021)',
            'X-Factor',
            '#1 - 10',
            '2020-2021',
            None,
            False,
        ),
        (
            'Black Hammer #1 – 13 + TPB + Extras (2016-2018)',
            'Black Hammer',
            '#1 - 13',
            '2016-2018',
            None,
            False,
        ),
    ],
)
def test_real_getcomics_pack_formats(
    title, series, issues, year, volume, annuals
):
    parsed = getcomics._parse_issue_pack_title(title)

    assert parsed['series'] == series
    assert parsed['issues'] == issues
    assert parsed['year'] == year
    assert parsed['volume'] == volume
    assert parsed['annuals'] is annuals


@pytest.mark.unit
def test_pack_parser_ignores_titles_without_issue_ranges():
    assert getcomics._parse_issue_pack_title(
        'No Numeric Year Here (Collection)'
    ) is None


@pytest.mark.unit
def test_collection_mixed_issue_pack_is_not_misclassified_as_tpb():
    parsed = getcomics._parse_issue_pack_title(
        'Black Hammer #1 – 13 + TPB + Extras (2016-2018)'
    )

    assert parsed['gc_booktype'] == 'issue'


@pytest.mark.unit
def test_fractional_prelude_pack_exposes_safe_integer_range():
    parsed = getcomics._parse_issue_pack_title(
        'Daredevil Vol. 2 #½ - 119 + 500 - 512 + Extras (1998-2009)'
    )

    assert parsed['series'] == 'Daredevil'
    assert parsed['volume'] == '2'
    assert parsed['issues'] == '#1 - 119'
    assert parsed['year'] == '1998-2009'


@pytest.mark.unit
@pytest.mark.parametrize(
    ('title', 'series', 'last'),
    [
        (
            'Hal Jordan and the Green Lantern Corps - Rebirth #1 + #1 - 50 (2016-2018)',
            'Hal Jordan and the Green Lantern Corps',
            50,
        ),
        (
            'Green Lanterns - Rebirth #1 + #1 - 57 + Extras (2016-2018)',
            'Green Lanterns',
            57,
        ),
    ],
)
def test_rebirth_special_prefix_is_not_part_of_pack_series(title, series, last):
    parsed = getcomics._parse_issue_pack_title(title)

    assert parsed['series'] == series
    assert parsed['issues'] == '#1 - %s' % last


@pytest.mark.unit
def test_pack_series_key_treats_ampersand_as_and():
    assert getcomics._pack_series_key(
        'Hal Jordan & The Green Lantern Corps'
    ) == getcomics._pack_series_key(
        'Hal Jordan and the Green Lantern Corps'
    )


@pytest.mark.unit
def test_native_provider_index_yields_verified_pack_shape():
    class Response:
        status_code = 200

        @staticmethod
        def json():
            return [{
                'id': 6082,
                'title': 'Daredevil Vol. 2 #½ &#8211; 119 + 500 &#8211; 512 + Extras (1998-2009)',
                'url': 'https://getcomics.org/marvel/daredevil-vol-2-range/',
            }]

    parser = getcomics.GC.__new__(getcomics.GC)
    parser.url = 'https://getcomics.org'
    parser.headers = {}
    parser.query = {'comicname': 'Daredevil', 'year': '1998'}
    parser.session = SimpleNamespace(get=lambda *args, **kwargs: Response())

    results = list(parser.indexed_pack_results({
        'allow_packs': True,
        'SeriesYear': '1998',
    }))

    assert len(results) == 2
    assert results[0]['id'] == '6082'
    assert results[0]['series'] == 'Daredevil'
    assert results[0]['volume'] == '2'
    assert results[0]['issues'] == '#1 - 119'
    assert results[1]['issues'] == '#500 - 512'


@pytest.mark.unit
def test_native_provider_index_emits_each_disjoint_issue_range():
    class Response:
        status_code = 200

        @staticmethod
        def json():
            return [{
                'id': 94754,
                'title': 'Fantastic Four Vol. 3 #1 - 70 + 500 - 611 + TPBs (1998-2012)',
                'url': 'https://getcomics.org/marvel/fantastic-four-vol-3/',
            }]

    parser = getcomics.GC.__new__(getcomics.GC)
    parser.url = 'https://getcomics.org'
    parser.headers = {}
    parser.query = {'comicname': 'Fantastic Four', 'year': '1998'}
    parser.session = SimpleNamespace(get=lambda *args, **kwargs: Response())

    results = list(parser.indexed_pack_results({
        'allow_packs': True,
        'SeriesYear': '1998',
    }))

    assert [result['issues'] for result in results] == [
        '#1 - 70',
        '#500 - 611',
    ]


@pytest.mark.unit
def test_remote_pack_member_requires_unique_exact_series_issue_and_year(
    monkeypatch,
):
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(
            IGNORE_SEARCH_WORDS=[],
            CUSTOM_ISSUE_EXCEPTIONS=[],
            ZERO_LEVEL_N='0',
        ),
    )
    members = [
        SimpleNamespace(
            filename=(
                'Daredevil 010 (2000) (digital) (F) '
                '(Son of Ultron-Empire).cbr'
            ),
            file_size=61042209,
            CRC=1139059168,
            is_dir=lambda: False,
        ),
        SimpleNamespace(
            filename='Daredevil 011 (2000) (digital).cbr',
            file_size=58000000,
            CRC=42,
            is_dir=lambda: False,
        ),
        SimpleNamespace(
            filename='Daredevil Panini Deluxe 010 (2000).cbz',
            file_size=60000000,
            CRC=43,
            is_dir=lambda: False,
        ),
    ]

    selected = getcomics._select_remote_zip_issue_member(
        members, 'Daredevil', '10', {'1999', '2000'}, 128 * 1024 * 1024
    )

    assert selected is members[0]


@pytest.mark.unit
def test_remote_pack_member_prefers_regular_issue_over_infinite_companion(
    monkeypatch,
):
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(
            IGNORE_SEARCH_WORDS=[],
            CUSTOM_ISSUE_EXCEPTIONS=[],
            ZERO_LEVEL_N='0',
        ),
    )
    companion = SimpleNamespace(
        filename='Avengers vs. X-Men 006 Infinite (2012) (Digital).cbr',
        file_size=35_250_493,
        CRC=1_276_899_904,
        is_dir=lambda: False,
    )
    regular = SimpleNamespace(
        filename=(
            'Avengers vs. X-Men 06 (of 12) (2012) (6 Covers) '
            '(2048px).cbr'
        ),
        file_size=80_558_555,
        CRC=2_267_546_840,
        is_dir=lambda: False,
    )

    selected = getcomics._select_remote_zip_issue_member(
        [companion, regular],
        'Avengers Vs. X-Men',
        '6',
        {'2012'},
        128 * 1024 * 1024,
    )

    assert selected is regular


@pytest.mark.unit
def test_remote_pack_member_rejects_variant_cover_payload(monkeypatch):
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(
            IGNORE_SEARCH_WORDS=[],
            CUSTOM_ISSUE_EXCEPTIONS=[],
            ZERO_LEVEL_N='0',
        ),
    )
    cover_only = SimpleNamespace(
        filename=(
            'Infinity Gauntlet 001 (2015) (digital) '
            '(Skottie Young variant).cbz'
        ),
        file_size=1_782_817,
        CRC=123,
        is_dir=lambda: False,
    )
    regular = SimpleNamespace(
        filename='Infinity Gauntlet 001 (2015) (digital).cbz',
        file_size=42_000_000,
        CRC=456,
        is_dir=lambda: False,
    )

    selected = getcomics._select_remote_zip_issue_member(
        [cover_only, regular],
        'Infinity Gauntlet',
        '1',
        {'2015'},
        128 * 1024 * 1024,
    )

    assert selected is regular
    assert getcomics._select_remote_zip_issue_member(
        [cover_only],
        'Infinity Gauntlet',
        '1',
        {'2015'},
        128 * 1024 * 1024,
    ) is None


@pytest.mark.unit
def test_remote_pack_member_decodes_provider_fraction_escape(monkeypatch):
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(
            IGNORE_SEARCH_WORDS=[],
            CUSTOM_ISSUE_EXCEPTIONS=[],
            ZERO_LEVEL_N='0',
        ),
    )
    wanted = SimpleNamespace(
        filename=(
            'Fantastic Four 001-015 (1998-1999) (Digital)/'
            'Fantastic Four _C2_BD (Wizard) (1998).cbr'
        ),
        file_size=10514075,
        CRC=1462382364,
        is_dir=lambda: False,
    )

    selected = getcomics._select_remote_zip_issue_member(
        [wanted],
        'Fantastic Four',
        '½',
        {'1998'},
        128 * 1024 * 1024,
    )

    assert selected is wanted


@pytest.mark.unit
def test_remote_pack_member_accepts_explicit_adjacent_release_year(monkeypatch):
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(
            IGNORE_SEARCH_WORDS=[],
            CUSTOM_ISSUE_EXCEPTIONS=[],
            ZERO_LEVEL_N='0',
        ),
    )
    wanted = SimpleNamespace(
        filename=(
            'Criminal 01-10 (2006-2007)/'
            'Criminal 03 (2007) (Team-DCP) 12 20 2006.cbr'
        ),
        file_size=15038233,
        CRC=4228258510,
        is_dir=lambda: False,
    )

    selected = getcomics._select_remote_zip_issue_member(
        [wanted], 'Criminal', '3', {'2006'}, 128 * 1024 * 1024
    )

    assert selected is wanted


@pytest.mark.unit
def test_pixeldrain_pack_member_returns_range_download_metadata(monkeypatch):
    selected = SimpleNamespace(
        filename='Daredevil 010 (2000).cbr',
        file_size=61042209,
        CRC=1139059168,
    )

    class Response:
        headers = {'Location': 'https://pixeldrain.com/u/example'}

        @staticmethod
        def close():
            return None

    class Archive:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        @staticmethod
        def infolist():
            return [selected]

    session = SimpleNamespace(get=lambda *args, **kwargs: Response())
    monkeypatch.setattr(getcomics, 'RemoteZip', Archive)
    monkeypatch.setattr(
        getcomics,
        '_select_remote_zip_issue_member',
        lambda *args, **kwargs: selected,
    )

    result = getcomics._pixeldrain_pack_issue_member(
        session,
        {},
        'https://getcomics.test/redirect',
        'Daredevil',
        '10',
        {'2000'},
    )

    assert result == {
        'remote_zip_url': 'https://pixeldrain.com/api/file/example',
        'remote_zip_member': 'Daredevil 010 (2000).cbr',
        'remote_zip_crc': '1139059168',
        'remote_zip_member_size': 61042209,
        'filename': 'Daredevil 010 (2000).cbr',
        'size': '58.2 MB',
    }


@pytest.mark.unit
def test_main_server_pack_member_returns_range_download_metadata(monkeypatch):
    selected = SimpleNamespace(
        filename='Fantastic Four _C2_BD (Wizard) (1998).cbr',
        file_size=10514075,
        CRC=1462382364,
    )

    class Response:
        status_code = 200
        url = 'https://weekly.test/Fantastic-Four-001-015.zip'
        headers = {
            'Accept-Ranges': 'bytes',
            'Content-Length': '874237799',
            'Content-Type': 'application/zip',
        }

        @staticmethod
        def close():
            return None

    class Archive:
        def __init__(self, *args, **kwargs):
            assert args[0] == Response.url

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        @staticmethod
        def infolist():
            return [selected]

    session = SimpleNamespace(get=lambda *args, **kwargs: Response())
    monkeypatch.setattr(getcomics, 'RemoteZip', Archive)
    monkeypatch.setattr(
        getcomics,
        '_select_remote_zip_issue_member',
        lambda *args, **kwargs: selected,
    )

    result = getcomics._pixeldrain_pack_issue_member(
        session,
        {},
        'https://getcomics.test/redirect',
        'Fantastic Four',
        '½',
        {'1998'},
    )

    assert result['remote_zip_url'] == Response.url
    assert result['remote_zip_member'] == selected.filename
    assert result['remote_zip_crc'] == str(selected.CRC)
    assert result['remote_zip_member_size'] == selected.file_size


@pytest.mark.unit
def test_persisted_remote_zip_results_reuses_proven_sibling(monkeypatch):
    archive_url = (
        'https://one.comicfiles.ru/DC/U-Z/Watchmen/Watchmen.zip'
    )

    class Database:
        @staticmethod
        def select(query, args=None):
            assert args == ['3622', 'Completed', 'GC-RemoteZip']
            return [{
                'ID': 'prior',
                'link': archive_url,
                'mainlink': 'https://getcomics.org/dc/watchmen-1-12/',
            }]

    monkeypatch.setattr(getcomics.db, 'DBConnection', lambda: Database())
    monkeypatch.setattr(
        getcomics,
        '_pixeldrain_pack_issue_member',
        lambda *args, **kwargs: {
            'remote_zip_url': archive_url,
            'remote_zip_member': 'Watchmen 09 (of 12) (1987).cbr',
            'remote_zip_crc': '1570908911',
            'remote_zip_member_size': 47446863,
            'filename': 'Watchmen 09 (of 12) (1987).cbr',
            'size': '45.2 MB',
        },
    )
    provider = getcomics.GC.__new__(getcomics.GC)
    provider.query = {
        'comicname': 'Watchmen', 'issue': '9', 'year': '1987'
    }
    provider.comicid = '3622'
    provider.session = object()
    provider.headers = {}

    results = list(provider.persisted_remote_zip_results({
        'ComicID': '3622', 'IssueDate': '1987-01-01'
    }))

    assert len(results) == 1
    assert results[0]['pack'] is False
    assert results[0]['remote_zip_url'] == archive_url
    assert results[0]['remote_zip_member'].startswith('Watchmen 09 ')
    assert results[0]['link'] == (
        'https://getcomics.org/dc/watchmen-1-12/'
    )


@pytest.mark.unit
@pytest.mark.parametrize('url', [
    'http://one.comicfiles.ru/Watchmen.zip',
    'https://comicfiles.ru.evil.example/Watchmen.zip',
    'https://user@one.comicfiles.ru/Watchmen.zip',
    'https://one.comicfiles.ru:8443/Watchmen.zip',
    'https://one.comicfiles.ru',
])
def test_persisted_remote_zip_url_rejects_untrusted_values(url):
    assert getcomics._trusted_persisted_remote_zip_url(url) is None


@pytest.mark.unit
def test_check_for_pack_does_not_crash_on_plus_suffix():
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.pack_receipts = []
    parser.query = {'issue': '1', 'year': '2011'}

    result = parser.check_for_pack(
        'Justice League Dark (000-040+)(2011-2015) (digital)'
    )

    assert result['pack'] is True
    assert result['series'] == 'Justice League Dark'
    assert result['issues'] == '#0 - 40'


@pytest.mark.unit
def test_check_for_pack_treats_parenthesized_provider_text_as_literal():
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.pack_receipts = []
    parser.query = {'issue': '1', 'year': '2009'}

    result = parser.check_for_pack(
        'Ultimatum (+ Extensive Prequels) (2008-2009)',
        issue_in_pack='1',
    )

    assert result is not None
    assert result['filename'] == (
        'Ultimatum (+ Extensive Prequels) (2008-2009)'
    )


@pytest.mark.unit
@pytest.mark.parametrize('title', ['Ye (2019)', 'A- (2019)', 'A - (2019)'])
def test_check_for_pack_handles_short_unnumbered_catalog_title(title):
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.pack_receipts = []
    parser.query = {'issue': '1', 'year': '2019'}

    result = parser.check_for_pack(title)

    assert result['pack'] is False
    assert result['title'] == title
    assert result['series'] == title


@pytest.mark.unit
def test_search_page_skips_one_malformed_result_without_aborting():
    def article(post_id, title):
        return f'''
        <article id="post-{post_id}">
          <a href="https://getcomics.test/{post_id}">release</a>
          <h1 class="post-title">{title}</h1>
          <p style="text-align: center;">
            <strong>Year :</strong> 2009 |
            <strong>Size :</strong> 10 MB
          </p>
          <time datetime="2009-01-01">date</time>
        </article>
        '''

    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {
        'comicname': 'Ultimatum',
        'issue': '1',
        'year': '2009',
    }
    parser.oneoff = False
    valid = {
        'title': 'Ultimatum #1 (2009)',
        'filename': 'Ultimatum #1 (2009)',
        'series': 'Ultimatum',
        'year': '2009',
        'pack': False,
        'volume': None,
        'gc_booktype': 'issue',
        'issues': None,
    }
    parser.check_for_pack = mock.Mock(
        side_effect=[ValueError('bad provider label'), valid]
    )

    results, _ = parser.parse_search_result(
        article('1', 'Malformed Result') + article('2', 'Ultimatum #1 (2009)'),
        200,
    )

    assert len(results) == 1
    assert results[0]['id'] == '2'
    assert results[0]['series'] == 'Ultimatum'


@pytest.mark.parametrize(
    'downloads,issue_number,expected_series',
    [
        (
            [
                {'issues': None, 'series': 'Justice League 000 - 036 Free Download'},
                {'issues': '#37 - 50', 'series': 'Justice League #37 - 50'},
            ],
            '0',
            'Justice League 000 - 036 Free Download',
        ),
        (
            [
                {'issues': None, 'series': 'Justice League 000 - 036 Free Download'},
                {'issues': '#37 - 50', 'series': 'Justice League #37 - 50'},
            ],
            '37',
            'Justice League #37 - 50',
        ),
        (
            [
                {'issues': '#1 - 8', 'series': 'Black Hammer #1 - 8'},
                {'issues': '#9 - 13', 'series': 'Black Hammer #9 - 13'},
            ],
            '3',
            'Black Hammer #1 - 8',
        ),
        (
            [
                {'issues': '#1 - 8', 'series': 'Black Hammer #1 - 8'},
                {'issues': '#9 - 13', 'series': 'Black Hammer #9 - 13'},
            ],
            '9',
            'Black Hammer #9 - 13',
        ),
    ],
)
def test_collection_missing_issue_selects_unique_pack_subrange(
    downloads, issue_number, expected_series
):
    selected = getcomics._select_pack_download(downloads, issue_number)

    assert selected['series'] == expected_series


@pytest.mark.unit
def test_standard_issue_rejects_exact_annual_section_but_keeps_regular_pack():
    downloads = [
        {
            'issues': '#1 - 1',
            'series': 'Injustice - Gods Among Us - Year Four Annual #1',
            'site': 'download now',
        },
        {
            'issues': '#1 - 21',
            'series': 'Injustice - Gods Among Us - Year Four #1 - 21',
            'site': 'download now',
        },
    ]

    selected = getcomics._select_pack_download(
        downloads,
        '1',
        'Injustice: Gods Among Us Year Four',
        requested_is_annual=False,
    )

    assert selected == downloads[1]
    assert getcomics._select_pack_download(
        downloads,
        '1',
        'Injustice: Gods Among Us Year Four',
        requested_is_annual=True,
    ) == downloads[0]


@pytest.mark.unit
def test_standard_issue_keeps_mixed_run_pack_but_rejects_exact_special():
    mixed_pack = {
        'issues': '#1 - 22',
        'series': 'Avenging Spider-Man #1 - 22 + Annual',
    }
    exact_special = {
        'issues': '#1 - 1',
        'series': 'Avenging Spider-Man Special #1',
    }

    assert getcomics._matching_pack_downloads(
        [mixed_pack], '1', 'Avenging Spider-Man', requested_is_annual=False
    ) == [mixed_pack]
    assert getcomics._matching_pack_downloads(
        [exact_special], '1', 'Avenging Spider-Man',
        requested_is_annual=False,
    ) == []


@pytest.mark.unit
def test_pack_mirror_filter_keeps_only_subrange_containing_requested_issue():
    downloads = [
        {
            'issues': '#1 - 12',
            'series': 'Outcast #1 - 12',
            'site_type': 'normal:download now',
        },
        {
            'issues': '#13 - 36',
            'series': 'Outcast #13 - 36',
            'site_type': 'normal:download now',
        },
        {
            'issues': '#37 - 48',
            'series': 'Outcast #37 - 48',
            'site_type': 'normal:download now',
        },
        {
            'issues': '#37 - 48',
            'series': 'Outcast #37 - 48',
            'site_type': 'normal:mega',
        },
    ]

    assert getcomics._matching_pack_downloads(
        downloads, '37', 'Outcast by Kirkman & Azaceta'
    ) == downloads[2:]


@pytest.mark.unit
def test_generic_single_page_pack_mirrors_inherit_verified_page_range():
    downloads = [
        {
            'issues': None,
            'series': 'Wolverine Origin',
            'site_type': 'normal:download now',
        },
        {
            'issues': None,
            'series': 'Wolverine Origin',
            'site_type': 'normal:mirror download',
        },
    ]

    inherited = getcomics._inherit_single_page_pack_range(
        downloads, '#1 - 6', 'Wolverine: The Origin'
    )

    assert [download['issues'] for download in inherited] == [
        '#1 - 6', '#1 - 6'
    ]
    assert getcomics._matching_pack_downloads(
        inherited, '5', 'Wolverine: The Origin'
    ) == inherited
    assert downloads[0]['issues'] is None


@pytest.mark.unit
def test_page_label_range_ignores_article_difference_after_range_parse():
    downloads = [
        {
            'issues': None,
            'series': 'Wolverine Origin #1 - 6',
            'site_type': 'normal:download now',
        },
        {
            'issues': None,
            'series': 'Wolverine Origin #1 - 6',
            'site_type': 'normal:mirror download',
        },
    ]

    assert getcomics._matching_pack_downloads(
        downloads, '4', 'Wolverine: The Origin'
    ) == downloads


@pytest.mark.unit
def test_page_pack_range_does_not_override_explicit_or_unrelated_sections():
    explicit = [
        {'issues': '#1 - 3', 'series': 'Wolverine Origin'},
        {'issues': None, 'series': 'Wolverine Origin'},
    ]
    unrelated = [
        {'issues': None, 'series': 'Wolverine Origin'},
        {'issues': None, 'series': 'Wolverine Origins'},
    ]

    assert getcomics._inherit_single_page_pack_range(
        explicit, '#1 - 6', 'Wolverine: The Origin'
    ) == explicit
    assert getcomics._inherit_single_page_pack_range(
        unrelated, '#1 - 6', 'Wolverine: The Origin'
    ) == unrelated


@pytest.mark.unit
def test_remote_zip_timeout_opens_shared_archive_host_cooldown(monkeypatch):
    archive_url = 'https://three.comicfiles.test/slow-pack.zip'

    class TimeoutRemoteZip:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            raise getcomics.requests.exceptions.ReadTimeout('slow archive')

        def __exit__(self, *args):
            return False

    getcomics.provider_transport.reset()
    monkeypatch.setattr(
        getcomics, '_pixeldrain_api_url', lambda link: archive_url
    )
    monkeypatch.setattr(getcomics, 'RemoteZip', TimeoutRemoteZip)

    with pytest.raises(getcomics.requests.exceptions.ReadTimeout):
        getcomics._pixeldrain_pack_issue_member(
            mock.Mock(), {}, 'https://wrapper.test/pack',
            'Prowler', '4', {'2017'},
        )
    assert getcomics.provider_transport.remaining(archive_url) > 0

    with pytest.raises(getcomics.provider_transport.HostCooldown):
        getcomics._pixeldrain_pack_issue_member(
            mock.Mock(), {}, 'https://wrapper.test/pack',
            'Prowler', '5', {'2017'},
        )
    getcomics.provider_transport.reset()


@pytest.mark.unit
def test_fractional_prelude_download_contains_integer_run():
    downloads = [
        {
            'issues': None,
            'series': 'Daredevil Vol. 2 #½ - 119 + 500 - 512 + Extras',
            'site_type': 'normal:pixeldrain',
        }
    ]

    assert getcomics._matching_pack_downloads(
        downloads, '1', 'Daredevil'
    ) == downloads
    assert getcomics._matching_pack_downloads(
        downloads, '119', 'Daredevil'
    ) == downloads
    assert getcomics._matching_pack_downloads(
        downloads, '500', 'Daredevil'
    ) == []


@pytest.mark.unit
def test_shared_issue_page_keeps_only_requested_issue_mirrors():
    downloads = [
        {'issues': None, 'series': 'Robins #2', 'site': 'download now'},
        {'issues': None, 'series': 'Robins #2', 'site': 'pixeldrain'},
        {'issues': None, 'series': 'Robins #3', 'site': 'download now'},
    ]

    assert getcomics._matching_single_issue_downloads(
        downloads, '2', 'Robins'
    ) == downloads[:2]


@pytest.mark.unit
def test_shared_issue_page_refuses_only_explicit_wrong_issue():
    downloads = [
        {'issues': None, 'series': 'Action Comics #1061', 'site': 'download now'},
    ]

    assert getcomics._matching_single_issue_downloads(
        downloads, '1', 'Action Comics 2023 Annual'
    ) == []


@pytest.mark.unit
def test_failed_catalog_queue_id_keeps_its_release_hash():
    assert getcomics._failed_release_record_key(
        'catalog-fafa77b4148cf7ae-149984'
    ) == 'catalog-fafa77b4148cf7ae'
    assert getcomics._failed_release_record_key(
        'quality-817c742e4152c5f6-139644'
    ) == 'quality-817c742e4152c5f6'
    assert getcomics._failed_release_record_key('326895-91078') == '326895'


@pytest.mark.unit
def test_failed_numeric_post_matches_search_article_prefix():
    candidate = {
        'entry': {
            'id': 'post-326895',
            'link': 'https://getcomics.org/dc/action-annual/',
        }
    }

    assert getcomics._release_candidate_is_failed(
        candidate, {'id:326895'}
    )


@pytest.mark.unit
def test_collection_decimal_issue_does_not_select_integer_pack():
    downloads = [
        {'issues': '#0 - 36', 'series': 'Justice League #0 - 36'},
        {'issues': '#37 - 50', 'series': 'Justice League #37 - 50'},
    ]

    assert getcomics._select_pack_download(downloads, '23.1') is None


@pytest.mark.unit
def test_collection_ambiguous_pack_subrange_is_rejected():
    downloads = [
        {'issues': '#0 - 36', 'series': 'Justice League #0 - 36'},
        {'issues': '#20 - 40', 'series': 'Justice League #20 - 40'},
    ]

    assert getcomics._select_pack_download(downloads, '23') is None


@pytest.mark.unit
def test_legacy_pack_prefers_exact_issue_download_on_same_page():
    soup = BeautifulSoup(
        '''
        <p><strong>Aquaman 000 - 033 Plus Annual</strong></p>
        <p><a title="Download Now" href="pack-url">Download Now</a></p>
        <p><strong>Aquaman #29</strong><br/>
        Language : English | Year : 2014 | Size : 42 MB</p>
        <p><a title="Download Now" href="issue-url">Download Now</a></p>
        ''',
        'html.parser',
    )

    selected = getcomics._select_split_legacy_pack_download(
        soup, '29', 'Aquaman'
    )

    assert selected['links'] == 'issue-url'
    assert selected['issues'] == '#29 - 29'
    assert selected['pack'] is False


@pytest.mark.unit
def test_collection_per_series_pack_setting_enables_pack_discovery(monkeypatch):
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(PACK_PRIORITY=False))

    assert getcomics._prefer_pack_search({'allow_packs': True}) is True
    assert getcomics._prefer_pack_search({'allow_packs': False}) is False


@pytest.mark.unit
def test_getcomics_pack_volume_matches_numeric_series_suffix():
    entry = {
        'series': "Jupiter's Legacy",
        'title': "Jupiter's Legacy (2016-2017)",
        'volume': '2',
    }

    assert search_filer.search_check._ddl_pack_volume(entry) == 'v2'
    assert search_filer.search_check._ddl_pack_series(
        entry, "Jupiter's Legacy 2"
    ) == "Jupiter's Legacy 2"


@pytest.mark.unit
def test_getcomics_pack_volume_does_not_relax_unrelated_series_matching():
    entry = {'series': 'Jupiter', 'volume': '2'}

    assert search_filer.search_check._ddl_pack_series(
        entry, "Jupiter's Legacy 2"
    ) == 'Jupiter'


@pytest.mark.unit
def test_legacy_regular_issues_list_yields_bounded_pack_links():
    soup = BeautifulSoup(
        '''
        <h3>Regular Issues</h3>
        <ul>
          <li>Black Hammer #1 - 8 (2016-2017) (436 MB):
            <a href="https://getcomics.org/dls/first">Main Server</a>
            <a href="https://example.test/mega">Mega</a>
          </li>
          <li>Black Hammer #9 - 13 (2017) (428 MB):
            <a href="https://getcomics.org/dls/second">Main Server</a>
          </li>
          <li>Black Hammer Giant-Sized Annual (2017) (97 MB):
            <a href="https://getcomics.org/dls/annual">Main Server</a>
          </li>
        </ul>
        ''',
        'html.parser',
    )

    links = getcomics._parse_legacy_issue_pack_links(soup)

    assert [link['issues'] for link in links] == ['#1 - 8', '#9 - 13']
    assert links[0]['links'].endswith('/first')
    assert links[0]['site'] == 'download now'


@pytest.mark.unit
def test_legacy_split_pack_selection_overrides_primary_subrange():
    soup = BeautifulSoup(
        '''
        <h3>Regular Issues</h3>
        <ul>
          <li>Black Hammer #1 - 8 (2016-2017) (436 MB):
            <a href="https://getcomics.org/dls/first">Main Server</a>
          </li>
          <li>Black Hammer #9 - 13 (2017) (428 MB):
            <a href="https://getcomics.org/dls/second">Main Server</a>
          </li>
        </ul>
        ''',
        'html.parser',
    )

    selected = getcomics._select_split_legacy_pack_download(soup, '9')

    assert selected['issues'] == '#9 - 13'
    assert selected['links'].endswith('/second')


@pytest.mark.unit
def test_legacy_regular_issues_parses_all_range_lists_before_next_section():
    soup = BeautifulSoup(
        '''
        <h3>Regular Issues</h3>
        <h4>#1 - 100</h4>
        <ul>
          <li>Fables #81 - 100 (2009-2011) (940 MB):
            <a href="https://getcomics.org/dls/first">Mega</a>
            <a href="https://getcomics.org/dls/first-media">Mediafire</a>
          </li>
        </ul>
        <h4>#101 - 149</h4>
        <ul>
          <li>Fables #101 - 120 (2011-2012) (774 MB):
            <a href="https://getcomics.org/dls/second">Mega</a>
            <a href="https://getcomics.org/dls/second-media">Mediafire</a>
          </li>
          <li>Fables #121 - 140 (2012-2014) (698 MB):
            <a href="https://getcomics.org/dls/third">Mega</a>
          </li>
        </ul>
        <h3>TPBs</h3>
        <ul>
          <li>Fables Vol. 1 #1 - 5 (2012):
            <a href="https://getcomics.org/dls/tpb">Link 1</a>
          </li>
        </ul>
        ''',
        'html.parser',
    )

    links = getcomics._parse_legacy_issue_pack_links(soup)
    selected = getcomics._select_split_legacy_pack_download(
        soup, '101', 'Fables'
    )

    assert [link['issues'] for link in links] == [
        '#81 - 100',
        '#101 - 120',
        '#121 - 140',
    ]
    assert selected['issues'] == '#101 - 120'
    assert selected['links'].endswith('/second')
    assert all('tpb' not in link['links'] for link in links)


@pytest.mark.unit
def test_legacy_split_pack_uses_supported_mirrors_when_main_is_absent():
    soup = BeautifulSoup(
        '''
        <h3>Outcast Regular Issues</h3>
        <ul>
          <li>Outcast #1 - 12 (2014-2015) (463 MB):
            <a href="https://getcomics.org/dls/first">Main Server</a>
          </li>
          <li>Outcast #34 - 48 (2018-2021) (628 MB):
            <a href="https://getcomics.org/dls/wetransfer">WETRANSFER</a>
            <a href="https://getcomics.org/dls/terabox">TERABOX</a>
            <a href="https://getcomics.org/dls/mega">Mega</a>
            <a href="https://getcomics.org/dls/mediafire">Mediafire</a>
          </li>
        </ul>
        <h3>Outcast TPBs</h3>
        <ul>
          <li>Outcast Vol. 1 - A Darkness Surrounds Him (2015):
            <a href="https://getcomics.org/dls/tpb">Link 1</a>
          </li>
        </ul>
        ''',
        'html.parser',
    )

    selected = getcomics._select_split_legacy_pack_download(
        soup, '37', 'Outcast by Kirkman & Azaceta'
    )
    mirrors = getcomics._matching_pack_downloads(
        getcomics._parse_legacy_issue_pack_links(soup, include_mirrors=True),
        '37',
        'Outcast by Kirkman & Azaceta',
    )
    jd2_mirrors = getcomics._matching_pack_downloads(
        getcomics._parse_legacy_issue_pack_links(
            soup, include_mirrors=True, include_jd2=True
        ),
        '37',
        'Outcast by Kirkman & Azaceta',
    )

    assert selected['issues'] == '#34 - 48'
    assert [link['site'] for link in mirrors] == ['mega', 'mediafire']
    assert [link['site'] for link in jd2_mirrors] == [
        'terabox', 'mega', 'mediafire'
    ]
    assert all('tpb' not in link['links'] for link in mirrors)
    assert getcomics._without_failed_getcomics_links(
        mirrors, ['GC-Mega']
    ) == [mirrors[1]]
    assert getcomics._without_failed_getcomics_links(
        mirrors, ['GC-Mega', 'GC-Media']
    ) == []


@pytest.mark.unit
def test_single_range_legacy_pack_retains_native_terabox_mirror(monkeypatch):
    monkeypatch.setattr(
        getcomics, 'terabox_native_available', lambda: True
    )
    soup = BeautifulSoup(
        '''
        <h3>Guarding the Globe Regular Issues</h3>
        <ul>
          <li>Guarding the Globe #1 - 6 (2010-2011) (210 MB):
            <a href="https://getcomics.org/dls/main">Download Now</a>
            <a href="https://getcomics.org/dls/tera">TERABOX</a>
            <a href="https://getcomics.org/dls/mega">Mega</a>
          </li>
        </ul>
        ''',
        'html.parser',
    )

    mirrors = getcomics._matching_pack_downloads(
        getcomics._parse_legacy_issue_pack_links(
            soup, include_mirrors=True
        ),
        '2',
        'Guarding the Globe',
    )

    assert [link['site'] for link in mirrors] == [
        'download now', 'terabox', 'mega'
    ]
    assert getcomics._native_terabox_quality_candidate(
        mirrors, quality_upgrade=True
    ) == mirrors[1]


@pytest.mark.unit
def test_failed_format_keeps_distinct_same_host_candidate_eligible():
    mirrors = [
        {
            'site': 'mediafire',
            'series': 'Example #6 (HD-Digital)',
            'links': 'https://getcomics.example/hd-mediafire',
        },
        {
            'site': 'mediafire',
            'series': 'Example #6 (SD-Digital)',
            'links': 'https://getcomics.example/sd-mediafire',
        },
        {
            'site': 'mega',
            'series': 'Example #6 (SD-Digital)',
            'links': 'https://getcomics.example/sd-mega',
        },
    ]
    failure = getcomics.getcomics_candidate_failure(
        'GC-Media', mirrors[0]['links']
    )

    assert 'hd-mediafire' not in str(failure)
    assert getcomics._without_failed_getcomics_links(
        mirrors, [failure]
    ) == mirrors[1:]


@pytest.mark.unit
def test_failed_candidate_matches_after_encrypted_redirect_rotates():
    attempted = {
        'site': 'mediafire', 'series': 'Example #6 (HD-Digital)',
        'year': '2026', 'issues': None, 'size': ' 48 MB',
        'links': 'https://getcomics.example/first-token',
    }
    refreshed = dict(
        attempted, links='https://getcomics.example/different-token'
    )
    alternate = dict(
        refreshed, series='Example #6 (SD-Digital)', size='31 MB'
    )
    failure = getcomics.getcomics_candidate_failure(
        'GC-Media', attempted['links'], attempted
    )

    assert getcomics._without_failed_getcomics_links(
        [refreshed, alternate], [failure]
    ) == [alternate]


@pytest.mark.unit
def test_legacy_host_failure_still_excludes_every_same_host_candidate():
    mirrors = [
        {'site': 'mediafire', 'links': 'https://example.test/hd'},
        {'site': 'mediafire', 'links': 'https://example.test/sd'},
        {'site': 'mega', 'links': 'https://example.test/mega'},
    ]

    assert getcomics._without_failed_getcomics_links(
        mirrors, ['GC-Media']
    ) == [mirrors[2]]


@pytest.mark.unit
def test_unlabelled_legacy_list_accepts_link_one_and_disambiguates_series():
    soup = BeautifulSoup(
        '''
        <ul>
          <li>American Vampire - Lord of Nightmares #1 - 5 (2012) (124 MB):
            <a href="https://getcomics.org/dls/lord">Link 1</a>
          </li>
          <li>American Vampire - Survival of the Fittest #1 - 5 (2011) (112 MB):
            <a href="https://getcomics.org/dls/survival">Link 1</a>
          </li>
        </ul>
        ''',
        'html.parser',
    )

    selected = getcomics._select_split_legacy_pack_download(
        soup,
        '3',
        'American Vampire: Lord of Nightmares',
    )

    assert selected['issues'] == '#1 - 5'
    assert selected['links'].endswith('/lord')


@pytest.mark.unit
def test_unlabelled_strong_list_deduplicates_section_parser_matches():
    soup = BeautifulSoup(
        '''
        <ul>
          <li><strong>American Vampire - Lord of Nightmares #1 - 5
              (2012) (124 MB)</strong>:
            <a href="https://getcomics.org/dls/lord">Link 1</a>
            <a href="https://getcomics.org/dls/lord-mirror">Link 2</a>
          </li>
          <li><strong>American Vampire - Survival of the Fittest #1 - 5
              (2011) (112 MB)</strong>:
            <a href="https://getcomics.org/dls/survival">Link 1</a>
          </li>
        </ul>
        ''',
        'html.parser',
    )

    selected = getcomics._select_split_legacy_pack_download(
        soup,
        '3',
        'American Vampire: Lord of Nightmares',
    )

    assert selected['issues'] == '#1 - 5'
    assert selected['links'].endswith('/lord')


@pytest.mark.unit
def test_legacy_pack_heading_selects_following_download_button():
    soup = BeautifulSoup(
        '''
        <p><strong>Miracleman Vol. 1 #1 - 16 (Marvel) (2014-2015)</strong>
           <br><strong>Size:</strong> 1.4 GB</p>
        <p><a title="Download Now" href="https://getcomics.org/dls/marvel">Download Now</a></p>
        <hr>
        <p><strong>Miracleman Collection Part 2</strong></p>
        <p><a title="Download Now" href="https://getcomics.org/dls/part2">Download Now</a></p>
        ''',
        'html.parser',
    )

    selected = getcomics._select_split_legacy_pack_download(
        soup,
        '1',
        'Miracleman',
    )

    assert selected['issues'] == '#1 - 16'
    assert selected['size'] == '1.4 GB'
    assert selected['links'].endswith('/marvel')


@pytest.mark.unit
def test_legacy_pack_heading_retains_supported_adjacent_mirrors():
    soup = BeautifulSoup(
        '''
        <p><strong>Watchmen #1 - 12 (1986-1987)</strong>
           <br><strong>Size:</strong> 605 MB</p>
        <p>
          <a title="Download Now" href="https://getcomics.org/dls/main">Download Now</a>
          <a title="Mirror Download" href="https://getcomics.org/dls/mirror">Mirror Download</a>
          <a title="MEGA" href="https://getcomics.org/dls/mega">MEGA</a>
        </p>
        <hr>
        <p><a title="Download Now" href="https://getcomics.org/dls/unrelated">Download Now</a></p>
        ''',
        'html.parser',
    )

    links = getcomics._parse_legacy_section_pack_links(soup)

    assert [link['site'] for link in links] == [
        'download now',
        'mirror download',
        'mega',
    ]
    assert [link['links'].rsplit('/', 1)[-1] for link in links] == [
        'main',
        'mirror',
        'mega',
    ]
    assert all(link['issues'] == '#1 - 12' for link in links)


@pytest.mark.unit
def test_collection_contents_select_the_containing_archive():
    soup = BeautifulSoup(
        '''
        <p><strong>Miracleman (Collection)</strong><br>
           <strong>Year:</strong> 1984-1993 | <strong>Size:</strong> 895 MB</p>
        <p><a title="Download Now" href="https://getcomics.org/dls/collection">Download Now</a>
           <a title="Mirror Download" href="https://getcomics.org/dls/mirror">Mirror Download</a>
           <a title="Mega Link" href="https://example.test/mega">Mega Link</a></p>
        <ul>
          <li>Miracleman Vol. 1 #1 - 25 (1985-1993)(Eclipse)</li>
          <li>Miracleman - Apocrypha #1 - 3 (1991-1992)</li>
          <li>Miracleman Family #1 - 2 (1988)</li>
        </ul>
        <hr>
        <p><strong>Miracleman Vol. 1 #1 - 16 (Marvel) (2014-2015)</strong></p>
        ''',
        'html.parser',
    )

    selected = getcomics._select_split_legacy_pack_download(
        soup,
        '1',
        'Miracleman: Apocrypha',
    )

    assert selected['issues'] == '#1 - 3'
    assert selected['size'] == '895 MB'
    assert selected['links'].endswith('/collection')


@pytest.mark.unit
@pytest.mark.parametrize(
    ('series_name', 'expected_link', 'expected_size'),
    [
        ('Free Comic Book Day 2021: Avengers/Hulk', '/avengers', '53 MB'),
        ('Free Comic Book Day 2021: Spider-Man/Venom', '/spider', '55 MB'),
    ],
)
def test_legacy_collection_selects_individually_linked_item(
    series_name, expected_link, expected_size
):
    soup = BeautifulSoup(
        '''
        <p><strong>FCBD 2021</strong> | <strong>Size:</strong> 6.1 GB</p>
        <p><a title="MEDIAFIRE" href="https://example.test/full">MEDIAFIRE</a></p>
        <h3>OLD LINKS</h3>
        <ul>
          <li>Spider-Man - Venom (55 MB):<br>
            <a href="https://getcomics.org/dls/spider">Main Server</a>
            <a href="https://example.test/spider-mega">Mega</a>
          </li>
          <li>Avengers - Hulk (53 MB):<br>
            <a href="https://getcomics.org/dls/avengers">Main Server</a>
            <a href="https://example.test/avengers-mediafire">Mediafire</a>
          </li>
        </ul>
        ''',
        'html.parser',
    )

    links = getcomics._select_legacy_collection_item(soup, series_name, '2021')

    assert links[0]['links'].endswith(expected_link)
    assert links[0]['size'] == expected_size
    assert all(link['size'] != '6.1 GB' for link in links)


@pytest.mark.unit
def test_legacy_collection_refuses_ambiguous_item_match():
    soup = BeautifulSoup(
        '''
        <ul>
          <li>Batman Special Edition (30 MB):
            <a href="https://getcomics.org/dls/first">Main Server</a>
          </li>
          <li>FCBD Batman (25 MB):
            <a href="https://getcomics.org/dls/second">Main Server</a>
          </li>
        </ul>
        ''',
        'html.parser',
    )

    assert getcomics._select_legacy_collection_item(soup, 'Batman') == []


@pytest.mark.unit
def test_legacy_collection_accepts_link_one_marker():
    soup = BeautifulSoup(
        '''
        <ul><li>Ultimate Six (000-007) (2003-2004) (215 MB):
          <a href="https://getcomics.org/dls/ultimate-six">Link 1</a>
          <a href="https://unsupported.test/mirror">Link 2</a>
        </li></ul>
        ''',
        'html.parser',
    )

    links = getcomics._select_legacy_collection_item(
        soup, 'Ultimate Six', '2003'
    )

    assert len(links) == 1
    assert links[0]['site'] == 'download now'
    assert links[0]['links'].endswith('/ultimate-six')


@pytest.mark.unit
def test_indexed_collection_source_is_narrowly_scoped():
    source = (
        'https://getcomics.org/marvel/'
        'ultimate-marvel-universe-collection-2000-2015/'
    )

    assert getcomics._indexed_collection_source_urls(
        'Ultimate Six', '2003'
    ) == [source]
    assert getcomics._indexed_collection_source_urls(
        'Ultimatum: Spider-Man - Requiem', '2009'
    ) == [source]
    assert getcomics._indexed_collection_source_urls(
        'Ultimate Invasion', '2023'
    ) == []
    assert getcomics._indexed_collection_source_urls(
        'Criminal: The Deluxe Edition', '2009'
    ) == []


@pytest.mark.unit
def test_remote_zip_collection_source_is_narrowly_scoped():
    sources = getcomics._remote_zip_collection_sources(
        'Ultimatum: Fantastic Four Requiem', '2009'
    )

    assert len(sources) == 1
    assert sources[0]['archive_url'].endswith('Part%201.zip')
    assert getcomics._remote_zip_collection_sources(
        'Ultimate Invasion', '2023'
    ) == []
    assert getcomics._remote_zip_collection_sources(
        'Criminal: The Deluxe Edition', '2009'
    ) == []

    fcbd_sources = getcomics._remote_zip_collection_sources(
        'Free Comic Book Day 2017 (Secret Empire)', '2017'
    )
    assert len(fcbd_sources) == 1
    assert 'Secret%20Empire' in fcbd_sources[0]['archive_url']


@pytest.mark.unit
def test_remote_zip_member_requires_one_exact_series_year_and_issue():
    members = [
        SimpleNamespace(
            filename=(
                "root/One-Shot's/"
                'Ultimatum Fantastic Four Requiem (2009).cbr'
            ),
            file_size=24_041_708,
            CRC=3_761_444_504,
            is_dir=lambda: False,
        ),
        SimpleNamespace(
            filename=(
                "root/One-Shot's/Ultimatum X-Men Requiem (2009).cbr"
            ),
            file_size=10_773_142,
            CRC=2_006_585_083,
            is_dir=lambda: False,
        ),
    ]

    selected = getcomics._select_remote_zip_member(
        members,
        'Ultimatum: Fantastic Four Requiem',
        '1',
        '2009',
        256 * 1024 * 1024,
    )

    assert selected['member'].endswith(
        'Ultimatum Fantastic Four Requiem (2009).cbr'
    )
    assert selected['crc'] == 3_761_444_504
    assert getcomics._select_remote_zip_member(
        members, 'Ultimatum', '1', '2009', 256 * 1024 * 1024
    ) is None
    assert getcomics._select_remote_zip_member(
        members,
        'Ultimatum: Fantastic Four Requiem',
        '2',
        '2009',
        256 * 1024 * 1024,
    ) is None


@pytest.mark.unit
def test_remote_zip_member_refuses_ambiguous_exact_files():
    def member(path, crc):
        return SimpleNamespace(
            filename=path,
            file_size=1024,
            CRC=crc,
            is_dir=lambda: False,
        )

    members = [
        member('a/Ultimatum X-Men Requiem (2009).cbr', 1),
        member('b/Ultimatum X-Men Requiem (2009).cbr', 2),
    ]

    assert getcomics._select_remote_zip_member(
        members,
        'Ultimatum: X-Men Requiem',
        '1',
        '2009',
        256 * 1024 * 1024,
    ) is None


@pytest.mark.unit
def test_remote_zip_member_supports_one_scoped_provider_filename_pattern():
    members = [
        SimpleNamespace(
            filename=(
                'root/Free Comic Book Day 2017 - Secret Empire 001 '
                '(FCBD 2017) (digital) (Minutemen-Bookworm).cbz'
            ),
            file_size=39_585_313,
            CRC=3_908_735_254,
            is_dir=lambda: False,
        ),
        SimpleNamespace(
            filename='root/Secret Empire 01 (of 09) (2017).cbr',
            file_size=89_756_492,
            CRC=888_934_751,
            is_dir=lambda: False,
        ),
    ]
    pattern = (
        r'^Free Comic Book Day 2017\s*-\s*Secret Empire\s+0*1\s+'
        r'\(FCBD 2017\).*\.cbz$'
    )

    selected = getcomics._select_remote_zip_member(
        members,
        'Free Comic Book Day 2017 (Secret Empire)',
        '1',
        '2017',
        128 * 1024 * 1024,
        pattern,
    )

    assert selected['size'] == 39_585_313
    assert 'Free Comic Book Day 2017' in selected['member']
    assert getcomics._select_remote_zip_member(
        members,
        'Free Comic Book Day 2017 (Secret Empire)',
        '2',
        '2017',
        128 * 1024 * 1024,
        pattern,
    ) is None


@pytest.mark.unit
def test_remote_zip_queue_persists_integrity_metadata(monkeypatch):
    upserts = []
    actions = []
    downloads = queue.Queue()

    def record_action(query, args):
        actions.append((query, args))
        return SimpleNamespace(rowcount=1)

    monkeypatch.setattr(
        getcomics.db,
        'DBConnection',
        lambda: SimpleNamespace(
            upsert=lambda table, values, control: upserts.append(
                (table, values, control)
            ),
            action=record_action,
        ),
    )
    monkeypatch.setattr(getcomics.mylar, 'DDL_QUEUE', downloads)
    monkeypatch.setattr(getcomics.logger, 'info', lambda *args, **kwargs: None)
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.comicid = 'comic'
    parser.issueid = 'issue'
    parser.oneoff = False
    entry = {
        'series': 'Ultimatum: X-Men Requiem',
        'year': '2009',
        'size': '10.3 MB',
        'filename': 'Ultimatum X-Men Requiem (2009).cbr',
        'remote_zip_url': 'https://files.test/archive.zip',
        'remote_zip_member': 'root/Ultimatum X-Men Requiem (2009).cbr',
        'remote_zip_crc': '2006585083',
        'remote_zip_member_size': 10773142,
    }
    comicinfo = [{
        'ComicID': 'comic',
        'IssueID': 'issue',
        'ComicName': entry['series'],
        'comyear': '2009',
        'oneoff': False,
        'pack': True,
        'pack_numbers': '#1 - 5',
        'pack_issuelist': {
            'issues': [
                {'issueid': 'issue'},
                {'issueid': 'sibling-issue'},
            ],
        },
    }]

    result = parser.queue_remote_zip_download(
        'remotezip-1234',
        'https://getcomics.test/collection',
        comicinfo,
        {'pack': False},
        entry,
    )

    assert result == {
        'success': True,
        'site': 'GC-RemoteZip',
        'exact_member': True,
    }
    assert upserts[0][1]['remote_zip_member'] == entry['remote_zip_member']
    assert upserts[0][1]['remote_zip_crc'] == '2006585083'
    assert upserts[0][2] == {'id': 'remotezip-1234-comic-issue'}
    payload = downloads.get_nowait()
    assert payload['id'] == 'remotezip-1234-comic-issue'
    assert payload['link_type'] == 'GC-RemoteZip'
    assert payload['remote_zip_member_size'] == 10773142
    assert comicinfo[0]['pack'] is False
    assert comicinfo[0]['pack_numbers'] is None
    assert comicinfo[0]['pack_issuelist'] is None
    assert payload['comicinfo'][0]['pack'] is False
    assert actions == [(
        'UPDATE issues SET Status=? WHERE IssueID=? AND Status=? '
        'AND NOT EXISTS (SELECT 1 FROM ddl_info '
        'WHERE issueid=? AND link_type=? '
        'AND status IN (?, ?, ?))',
        [
            'Wanted',
            'sibling-issue',
            'Snatched',
            'sibling-issue',
            'GC-RemoteZip',
            'Queued',
            'Downloading',
            'Completed',
        ],
    )]


@pytest.mark.unit
def test_indexed_collection_yields_only_exact_bounded_subpack():
    source = (
        'https://getcomics.org/marvel/'
        'ultimate-marvel-universe-collection-2000-2015/'
    )
    response = mock.Mock(
        status_code=200,
        text=f'''<html><head>
        <meta property="og:url" content="{source}">
        </head><body class="postid-17799"><ul>
          <li>Ultimate Six (000-007) (2003-2004) (215 MB):
            <a href="https://getcomics.org/dls/ultimate-six">Link 1</a>
          </li>
          <li>Ultimatum (001-005) (2009-2010) (238 MB):
            <a href="https://getcomics.org/dls/ultimatum">Link 1</a>
          </li>
        </ul></body></html>''',
    )
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {
        'comicname': 'Ultimate Six',
        'issue': '1',
        'year': '2003',
    }
    parser.session = mock.Mock()
    parser.session.get.return_value = response
    parser.headers = {}

    results = list(parser.indexed_collection_results({
        'IssueNumber': '1',
        'requested_issue_number': '1',
    }))

    assert len(results) == 1
    assert results[0]['pack'] is True
    assert results[0]['series'] == 'Ultimate Six'
    assert results[0]['issues'] == '#0 - 7'
    assert results[0]['link'] == source
    assert results[0]['id'] == '17799'

    parser.query['comicname'] = 'Ultimatum: Fantastic Four Requiem'
    parser.query['issue'] = '1'
    parser.query['year'] = '2009'
    assert list(parser.indexed_collection_results({
        'IssueNumber': '1',
        'requested_issue_number': '1',
    })) == []


@pytest.mark.unit
def test_fcbd_file_list_selects_only_archive_containing_requested_book():
    soup = BeautifulSoup(
        '''
        <meta property="og:title" content="FCBD 2024 Collection - GetComics">
        <p><strong>FCBD 2024 Part 1</strong> | <strong>Size:</strong> 1.0 GB</p>
        <ul><li>FCBD 2024 Part 1 (1.0 GB):
          <a href="https://example.test/part-1-pixel">PIXELDRAIN</a>
          <a href="https://example.test/part-1-media">MEDIAFIRE</a>
        </li></ul>
        <h3>FILE LIST</h3>
        <ul><li>Absolute Power</li><li>Barda</li></ul>
        <p><strong>FCBD 2024 Part 2</strong> | <strong>Size:</strong> 2.6 GB</p>
        <ul><li>FCBD 2024 Part 2 (2.6 GB):
          <a href="https://example.test/part-2-pixel">PIXELDRAIN</a>
        </li></ul>
        <h3>FILE LIST</h3>
        <ul><li>Energon Universe #1</li><li>Jonny Quest #1</li></ul>
        ''',
        'html.parser',
    )

    links = getcomics._select_legacy_collection_archive(
        soup, 'Absolute Power 2024 FCBD Special Edition', '2024'
    )

    assert {link['links'] for link in links} == {
        'https://example.test/part-1-pixel',
        'https://example.test/part-1-media',
    }
    assert all(link['size'] == '1.0 GB' for link in links)
    assert all(link['contained_item'] == 'Absolute Power' for link in links)
    assert getcomics._fcbd_collection_page_matches(
        soup, 'Absolute Power 2024 FCBD Special Edition', '2024'
    )


@pytest.mark.unit
def test_fcbd_file_list_refuses_ambiguous_archive_sections():
    soup = BeautifulSoup(
        '''
        <ul><li><a href="https://example.test/one">MEDIAFIRE</a></li></ul>
        <h3>FILE LIST</h3><ul><li>Absolute Power</li></ul>
        <ul><li><a href="https://example.test/two">PIXELDRAIN</a></li></ul>
        <h3>FILE LIST</h3><ul><li>Absolute Power</li></ul>
        ''',
        'html.parser',
    )

    assert getcomics._select_legacy_collection_archive(
        soup, 'Absolute Power 2024 FCBD Special Edition', '2024'
    ) == []


@pytest.mark.unit
def test_fcbd_collection_direct_probe_requires_a_proven_archive_section():
    url = 'https://getcomics.org/other-comics/fcbd-2024-collection/'
    html = f'''
        <html><head>
        <meta property="og:url" content="{url}">
        <meta property="og:title" content="FCBD 2024 Collection - GetComics">
        <meta property="article:published_time" content="2024-05-18T12:00:00+00:00">
        </head><body class="postid-333333">
        <p><strong>FCBD 2024 Part 1</strong> | <strong>Size:</strong> 1.0 GB</p>
        <ul><li>FCBD 2024 Part 1 (1.0 GB):
          <a href="https://example.test/part-1-media">MEDIAFIRE</a>
        </li></ul>
        <h3>FILE LIST</h3>
        <ul><li>Absolute Power</li><li>Barda</li></ul>
        </body></html>
    '''
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {
        'comicname': 'Absolute Power 2024 FCBD Special Edition',
        'issue': '1',
        'year': '2024',
    }
    parser.session = mock.Mock()
    parser.session.get.side_effect = lambda candidate, **kwargs: mock.Mock(
        status_code=200 if candidate == url else 404,
        text=html if candidate == url else '',
    )
    parser.headers = {}

    results = list(parser.fcbd_collection_results({'IssueNumber': '1'}))

    assert len(results) == 1
    assert results[0]['id'] == '333333'
    assert results[0]['link'] == url
    assert results[0]['title'] == (
        'Absolute Power 2024 FCBD Special Edition #1 (2024)'
    )
    assert results[0]['filename'] == 'Absolute Power'
    assert results[0]['pubdate'] == 'Sat, 18 May 2024 00:00:00'


@pytest.mark.unit
def test_fcbd_collection_direct_probe_refuses_unlisted_book():
    url = 'https://getcomics.org/other-comics/fcbd-2024-collection/'
    html = f'''
        <html><head>
        <meta property="og:url" content="{url}">
        <meta property="og:title" content="FCBD 2024 Collection - GetComics">
        </head><body class="postid-333333">
        <ul><li><a href="https://example.test/archive">MEDIAFIRE</a></li></ul>
        <h3>FILE LIST</h3><ul><li>Barda</li></ul>
        </body></html>
    '''
    parser = getcomics.GC.__new__(getcomics.GC)
    parser.query = {
        'comicname': 'Absolute Power 2024 FCBD Special Edition',
        'issue': '1',
        'year': '2024',
    }
    parser.session = mock.Mock()
    parser.session.get.side_effect = lambda candidate, **kwargs: mock.Mock(
        status_code=200 if candidate == url else 404,
        text=html if candidate == url else '',
    )
    parser.headers = {}

    assert list(parser.fcbd_collection_results({'IssueNumber': '1'})) == []


@pytest.mark.unit
def test_persisted_collection_retry_recovers_comic_context_from_db():
    class Cursor:
        def fetchone(self):
            return {
                'ComicName': 'Free Comic Book Day 2021: Avengers/Hulk',
                'ComicYear': '2021',
            }

    class Database:
        def selectone(self, query, args):
            assert args == ['138340']
            return Cursor()

    assert getcomics._requested_comic_context(
        None, '138340', Database()
    ) == ('Free Comic Book Day 2021: Avengers/Hulk', '2021')


@pytest.mark.unit
def test_fresh_collection_retry_prefers_in_memory_comic_context():
    assert getcomics._requested_comic_context(
        [{'ComicName': 'Spider-Man/Venom', 'ComicYear': '2021'}],
        'ignored',
        None,
    ) == ('Spider-Man/Venom', '2021')

def test_response_content_length_accepts_known_and_chunked_responses():
    class Response:
        def __init__(self, value):
            self.headers = {'Content-Length': value} if value is not None else {}

    assert getcomics._response_content_length(Response('2097152')) == 2097152
    assert getcomics._response_content_length(Response(None)) == 0
    assert getcomics._response_content_length(Response('chunked')) == 0


def test_response_total_size_prefers_complete_content_range():
    class Response:
        status_code = 206
        headers = {
            'Content-Length': '134217728',
            'Content-Range': 'bytes 0-134217727/1831758391',
        }

    assert getcomics._response_total_size(Response()) == 1831758391


def test_response_total_size_uses_length_for_full_response():
    class Response:
        status_code = 200
        headers = {'Content-Length': '44386383'}

    assert getcomics._response_total_size(Response()) == 44386383


def test_bounded_range_resumes_truncated_response_from_written_offset():
    class Response:
        status_code = 206

        def __init__(self, start, end, payload):
            self.headers = {
                'Content-Range': 'bytes %s-%s/10' % (start, end),
            }
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def iter_content(self, chunk_size=None):
            yield self.payload

    class Session:
        def __init__(self):
            self.ranges = []

        def get(self, _link, **kwargs):
            requested = kwargs['headers']['Range']
            self.ranges.append(requested)
            if len(self.ranges) == 1:
                return Response(0, 9, b'0123')
            return Response(4, 9, b'456789')

    session = Session()
    destination = io.BytesIO()

    assert getcomics._write_bounded_range(
        session, 'https://example/archive', {}, destination, 0, 9
    ) == 10
    assert destination.getvalue() == b'0123456789'
    assert session.ranges == ['bytes=0-9', 'bytes=4-9']


def test_bounded_range_rejects_wrong_resume_offset():
    class Response:
        status_code = 206
        headers = {'Content-Range': 'bytes 0-9/10'}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def iter_content(self, chunk_size=None):
            yield b'0123456789'

    class Session:
        def get(self, _link, **_kwargs):
            return Response()

    with pytest.raises(IOError, match='unexpected Content-Range'):
        getcomics._write_bounded_range(
            Session(), 'https://example/archive', {}, io.BytesIO(), 4, 9
        )


def test_bounded_range_requests_delayed_retry_after_server_errors():
    class Response:
        status_code = 502
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Session:
        def __init__(self):
            self.calls = 0

        def get(self, _link, **_kwargs):
            self.calls += 1
            return Response()

    session = Session()
    with pytest.raises(getcomics.BoundedRangeRetry):
        getcomics._write_bounded_range(
            session, 'https://example/archive', {}, io.BytesIO(), 0, 9,
            max_attempts=3,
        )
    assert session.calls == 3


def test_bounded_range_retries_a_slow_trickle(monkeypatch):
    class Response:
        status_code = 206
        headers = {'Content-Range': 'bytes 0-1048575/1048576'}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def iter_content(self, chunk_size=None):
            assert chunk_size == 64 * 1024
            yield b'x' * chunk_size

    class Session:
        def __init__(self):
            self.calls = 0

        def get(self, _link, **_kwargs):
            self.calls += 1
            return Response()

    ticks = iter((0.0, 31.0))
    monkeypatch.setattr(getcomics.time, 'monotonic', lambda: next(ticks))
    destination = io.BytesIO()
    session = Session()

    with pytest.raises(getcomics.BoundedRangeRetry, match='made only'):
        getcomics._write_bounded_range(
            session, 'https://example/archive', {}, destination,
            0, 1048575, max_attempts=1,
        )

    assert session.calls == 1
    assert len(destination.getvalue()) == 64 * 1024


def test_resume_at_remote_eof_recognizes_complete_local_file(tmp_path):
    path = tmp_path / 'Aquaman 029.zip'
    path.write_bytes(b'x' * 20)

    class Response:
        status_code = 416
        headers = {'Content-Range': 'bytes */20'}

    assert getcomics._response_total_size(Response()) == 20
    assert getcomics._resume_is_already_complete(Response(), 20, path)
    assert not getcomics._resume_is_already_complete(Response(), 19, path)


class _FailedRangeResult:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _FailedRangeDB:
    def __init__(self, failed_issues):
        self.failed_issues = failed_issues

    def selectone(self, sql, args):
        if 'FROM issues' in sql:
            return _FailedRangeResult({'Int_IssueNumber': 42000})
        return _FailedRangeResult(None)

    def select(self, sql, args):
        return [
            {
                'ID': '58263-26611-21-40',
                'mainlink': 'https://getcomics.test/chew-1-60/',
                'updated_date': getcomics.datetime.datetime.now().strftime(
                    '%Y-%m-%d %H:%M'
                ),
                'pack': 1,
                'issues': self.failed_issues,
                'series': 'Chew %s' % self.failed_issues,
            }
        ]


def test_failed_pack_subrange_does_not_suppress_distinct_range_on_same_page():
    assert getcomics._failed_release_keys(
        'issue-42', 'comic-chew', _FailedRangeDB('#21 - 40')
    ) == set()


def test_failed_pack_subrange_still_suppresses_covered_issue():
    keys = getcomics._failed_release_keys(
        'issue-42', 'comic-chew', _FailedRangeDB('#41 - 60')
    )

    assert 'https://getcomics.test/chew-1-60' in keys
    assert 'id:58263' in keys
def test_named_legacy_pack_member_uses_unique_redirect_filename():
    links = [
        {
            'series': "Richard Stark's Parker #1 - 4",
            'site': 'download now',
            'links': 'wrapper-%s' % number,
            'issues': '#1 - 4',
            'pack': True,
        }
        for number in range(1, 5)
    ]
    filenames = {
        'wrapper-1': "Richard Stark's Parker - The Hunter (2009).cbr",
        'wrapper-2': "Richard Stark's Parker - The Outfit (2010).cbr",
        'wrapper-3': "Richard Stark's Parker - The Score (2012).cbr",
        'wrapper-4': "Richard Stark's Parker - Slayground (2013).cbr",
    }

    selected = getcomics._select_named_legacy_pack_member(
        links, 'The Outfit', filenames.get
    )

    assert selected['links'] == 'wrapper-2'
    assert selected['series'].endswith('The Outfit (2010)')
    assert selected['issues'] is None
    assert selected['pack'] is False


def test_named_legacy_pack_member_fails_closed_on_ambiguous_title():
    links = [
        {
            'series': 'Example #1 - 2',
            'site': 'download now',
            'links': 'wrapper-%s' % number,
            'issues': '#1 - 2',
            'pack': True,
        }
        for number in range(1, 3)
    ]

    assert getcomics._select_named_legacy_pack_member(
        links, 'Finale', lambda unused: 'Example - Finale.cbr'
    ) is None
