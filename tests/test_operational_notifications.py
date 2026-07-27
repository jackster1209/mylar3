from unittest import mock

from mylar import notifiers
from mylar import helpers
from mylar.queues import ddl
from mylar.queues import search as search_queue


def test_queued_message_says_download_has_not_finished():
    message = notifiers.operational_message(
        'queued',
        'Example Comic',
        year='2026',
        issue='4',
        issueid='1234',
        provider='DDL / GetComics',
        detail='accepted and queued',
    )

    assert 'QUEUED — not downloaded yet' in message
    assert 'Example Comic (2026) #4' in message
    assert 'IssueID: 1234' in message
    assert 'WAIT' in message


def test_action_message_contains_exact_ping_command():
    message = notifiers.operational_message(
        'action',
        'Example Comic',
        issue='#4',
        issueid='1234',
        detail='issue remains Wanted',
    )

    assert 'PING ME' in message
    assert 'check Mylar IssueID 1234' in message
    assert '##4' not in message


def test_ready_batch_summarizes_multiple_imports():
    message = notifiers._ready_batch_message([
        {
            'series': 'Example Comic',
            'year': '2026',
            'issue': '4',
            'issueid': '1234',
            'provider': None,
            'detail': 'downloaded',
        },
        {
            'series': 'Another Comic',
            'year': '2025',
            'issue': '#7',
            'issueid': '5678',
            'provider': None,
            'detail': 'downloaded',
        },
    ])

    assert 'READY — 2 issues added' in message
    assert '• Example Comic #4' in message
    assert '• Another Comic #7' in message
    assert 'No action needed' in message


def test_action_needed_alert_is_deduplicated(monkeypatch):
    sent = []
    monkeypatch.setattr(
        search_queue.notifiers,
        'notify_operational',
        lambda *args, **kwargs: sent.append((args, kwargs)) or True,
    )
    search_queue._ACTION_ALERTS.clear()
    item = {
        'comicname': 'Example Comic',
        'seriesyear': '2026',
        'issuenumber': '4',
        'issueid': '1234',
    }

    assert search_queue._notify_action_needed(item, 'provider miss') is True
    assert search_queue._notify_action_needed(item, 'provider miss') is False
    assert len(sent) == 1


def test_stuck_watchdog_alerts_once_and_clears_resolved_state(monkeypatch):
    row = {
        'alert_id': 'download-1',
        'issueid': '1234',
        'series': 'Example Comic',
        'year': '2026',
        'status': 'Downloading',
        'updated_date': '2026-07-27 01:00',
        'Issue_Number': '4',
    }
    database = mock.Mock()
    database.select.side_effect = [
        [row], [], [],
        [row], [], [],
        [], [], [],
    ]
    sent = []
    monkeypatch.setattr(ddl.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        ddl.notifiers,
        'notify_operational',
        lambda *args, **kwargs: sent.append((args, kwargs)) or True,
    )
    ddl._STUCK_ALERTED.clear()

    assert ddl.audit_stuck_downloads(120) == 1
    assert ddl.audit_stuck_downloads(120) == 1
    assert len(sent) == 1
    assert ddl.audit_stuck_downloads(120) == 0
    assert ddl._STUCK_ALERTED == set()

    orphan_query = database.select.call_args_list[1].args[0]
    annual_query = database.select.call_args_list[2].args[0]
    assert "JOIN issues i ON i.IssueID=s.IssueID" in orphan_query
    assert "i.Status='Snatched'" in orphan_query
    assert "JOIN annuals a ON a.IssueID=s.IssueID" in annual_query
    assert "a.Status='Snatched'" in annual_query


def test_job_history_ignores_auxiliary_watchdog(monkeypatch):
    class WatchdogJob:
        def __str__(self):
            return (
                'DDL Notification Watchdog (trigger: interval[0:15:00], '
                'next run at: 2026-07-27 17:18:53 UTC)'
            )

    database = mock.Mock()
    monkeypatch.setattr(helpers.db, 'DBConnection', lambda: database)
    monkeypatch.setattr(
        helpers.mylar,
        'SCHED',
        mock.Mock(get_jobs=lambda: [WatchdogJob()]),
    )

    helpers.job_management(write=True)

    database.upsert.assert_not_called()
