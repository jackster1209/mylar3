import importlib.util
from pathlib import Path


MODULE_PATH = Path(__file__).parents[1] / 'utilities' / 'mylar_state.py'
SPEC = importlib.util.spec_from_file_location('mylar_state', MODULE_PATH)
mylar_state = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(mylar_state)


def test_summary_keeps_primary_quality_and_history_separate():
    health = {
        'generated_at': '2026-08-24T00:00:00+00:00',
        'current_issues': {
            'issues': {'Wanted': 1, 'Snatched': 0, 'Failed': 9},
            'annuals': {'Wanted': 0, 'Snatched': 0, 'Failed': 0},
        },
        'active_jobs': [{'job_key': 'maintenance:daily', 'state': 'running'}],
        'active_ddl': [],
        'verdict': {'level': 'yellow', 'signals': []},
    }
    quality = {
        'attempt_state_counts': {'completed': 200, 'searching': 1},
        'active_attempts': [{'id': 3, 'IssueID': '42', 'state': 'searching'}],
        'action_counts': {'upgrade_first': 20},
        'automation_counts': {'cooldown': 18, 'searching': 1},
        'latest_scan': {'status': 'completed'},
    }

    result = mylar_state.summarize('http://mylar/', health, quality)

    assert result['queues']['primary']['wanted'] == 1
    assert result['queues']['primary']['empty'] is False
    assert result['queues']['primary']['by_table']['issues']['Failed'] == 9
    assert result['queues']['quality']['active_count'] == 1
    assert result['queues']['quality']['candidate_backlog']['upgrade_first'] == 20
    assert result['queues']['background']['active_count'] == 1
    assert result['queues']['all_downloads_idle'] is False


def test_summary_falls_back_to_recent_attempts_for_older_deployments():
    health = {
        'current_issues': {
            'issues': {'Wanted': 0, 'Snatched': 0},
            'annuals': {'Wanted': 0, 'Snatched': 0},
        },
        'active_jobs': [],
        'active_ddl': [],
    }
    quality = {
        'attempts': [
            {'id': 2, 'state': 'completed'},
            {'id': 1, 'state': 'paths_advertised'},
        ],
    }

    result = mylar_state.summarize('http://mylar/', health, quality)

    assert result['queues']['primary']['empty'] is True
    assert result['queues']['quality']['active_count'] == 0
    assert result['queues']['all_downloads_idle'] is True


def test_download_capable_background_job_prevents_idle_verdict():
    health = {
        'current_issues': {
            'issues': {'Wanted': 0, 'Snatched': 0},
            'annuals': {'Wanted': 0, 'Snatched': 0},
        },
        'active_jobs': [{
            'job_key': 'quality-drain:scheduled',
            'job_type': 'quality_drain',
            'state': 'running',
        }],
        'active_ddl': [],
    }
    quality = {'attempt_state_counts': {'completed': 4}, 'active_attempts': []}

    result = mylar_state.summarize('http://mylar/', health, quality)

    background = result['queues']['background']
    assert background['download_capable_count'] == 1
    assert background['download_capable_jobs'][0]['job_type'] == 'quality_drain'
    assert result['queues']['primary']['empty'] is True
    assert result['queues']['all_downloads_idle'] is False
