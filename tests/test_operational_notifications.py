import base64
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

    assert 'QUEUED — download pending' in message
    assert 'Example Comic (2026) #4' in message
    assert 'IssueID: 1234' in message
    assert 'Next: Mylar will download, verify, and import it.' in message
    assert 'You: Nothing now' in message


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
    assert 'Next: This item needs a live queue and provider check.' in message


def test_retrying_message_distinguishes_automatic_next_step_from_owner_action():
    message = notifiers.operational_message(
        'retrying',
        'Example Comic',
        issue='4',
        issueid='1234',
        detail='All mirrors for this release failed.',
        next_step='A fresh provider search has already been queued.',
    )

    assert 'RETRYING — automatic recovery active' in message
    assert 'Problem: All mirrors for this release failed.' in message
    assert 'Next: A fresh provider search has already been queued.' in message
    assert 'You: Nothing now' in message


def test_upgraded_message_explains_measured_gain_and_rollback():
    message = notifiers.operational_message(
        'upgraded',
        'Example Comic',
        issue='4',
        issueid='1234',
        provider='GetComics · PixelDrain',
        detail='Identity, archive, page, and resolution checks passed.',
        facts={
            'Quality': 'Low 1000×1500 → High 1600×2400',
            'Pages': '24 → 25',
        },
        next_step='Rollback backup retained for up to 30 days.',
    )

    assert 'UPGRADED — better copy installed' in message
    assert 'Source: GetComics · PixelDrain' in message
    assert 'Quality: Low 1000×1500 → High 1600×2400' in message
    assert 'Pages: 24 → 25' in message
    assert 'Rollback backup retained for up to 30 days.' in message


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
    assert '• ✓ Example Comic #4' in message
    assert '• ✓ Another Comic #7' in message
    assert 'No action needed' in message


def test_ready_batch_identifies_mixed_imports_and_upgrades():
    message = notifiers._ready_batch_message([
        {'state': 'ready', 'series': 'New Comic', 'issue': '1'},
        {
            'state': 'upgraded',
            'series': 'Older Comic',
            'issue': '9',
            'facts': {'Quality': 'Low 900×1350 → High 1600×2400'},
        },
    ])

    assert 'MYLAR — 2 verified library updates' in message
    assert '• ✓ New Comic #1' in message
    assert '• ⬆ Older Comic #9 — Low 900×1350 → High 1600×2400' in message


def test_telegram_delivery_is_bounded_uses_timeout_and_never_logs_token(
    monkeypatch,
):
    response = mock.Mock(status_code=500, text='provider rejected request')
    posted = mock.Mock(return_value=response)
    logged = []
    monkeypatch.setattr(notifiers.requests, 'post', posted)
    monkeypatch.setattr(
        notifiers.logger, 'info', lambda message, *args: logged.append(str(message))
    )
    telegram = notifiers.TELEGRAM(
        test_userid='chat-id', test_token='never-log-this-token'
    )

    assert telegram.notify('x' * 5000) is False

    payload = posted.call_args.kwargs
    assert payload['timeout'] == (5, 20)
    assert len(payload['json']['text']) <= notifiers.TELEGRAM_TEXT_LIMIT
    assert 'never-log-this-token' not in '\n'.join(logged)


def test_telegram_request_exception_redacts_token_from_embedded_url(monkeypatch):
    token = 'never-log-this-token'
    logged = []
    monkeypatch.setattr(
        notifiers.requests,
        'post',
        mock.Mock(
            side_effect=RuntimeError(
                'request failed for https://api.telegram.org/bot%s/sendMessage'
                % token
            )
        ),
    )
    monkeypatch.setattr(
        notifiers.logger, 'info', lambda message, *args: logged.append(str(message))
    )

    telegram = notifiers.TELEGRAM(test_userid='chat-id', test_token=token)
    assert telegram.notify('hello') is False

    assert token not in '\n'.join(logged)
    assert '[redacted]' in '\n'.join(logged)


def test_long_notification_keeps_text_instead_of_truncating_it_as_a_caption(
    monkeypatch,
):
    response = mock.Mock(status_code=200, text='ok')
    posted = mock.Mock(return_value=response)
    monkeypatch.setattr(notifiers.requests, 'post', posted)
    telegram = notifiers.TELEGRAM(test_userid='chat-id', test_token='token')

    assert telegram.notify(
        'x' * (notifiers.TELEGRAM_CAPTION_LIMIT + 1),
        imageFile=base64.b64encode(b'image'),
    ) is True

    assert 'json' in posted.call_args.kwargs
    assert 'files' not in posted.call_args.kwargs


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
