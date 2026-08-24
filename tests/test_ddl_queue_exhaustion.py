import queue
from unittest import mock

from mylar import helpers
from mylar.queues import ddl


def test_download_record_lock_is_scoped_to_queue_id():
    assert ddl._download_record_lock('same') is ddl._download_record_lock('same')
    assert ddl._download_record_lock('same') is not ddl._download_record_lock('other')


def test_worker_skips_a_duplicate_row_already_completed():
    work = queue.Queue()
    work.put({'id': 'done'})
    work.put('exit')
    database = mock.Mock()
    database.selectone.return_value.fetchone.return_value = {
        'status': 'Completed'
    }

    with (
        mock.patch.object(ddl.db, 'DBConnection', return_value=database),
        mock.patch.object(ddl.mylar, 'DDL_LOCK', False),
        mock.patch.object(ddl.mylar, 'DDL_QUEUED', []),
        mock.patch.object(ddl.logger, 'info') as log,
    ):
        ddl._ddl_worker(work, {})

    database.upsert.assert_not_called()
    assert any(
        'Skipping duplicate completed queue item' in str(call)
        for call in log.call_args_list
    )


def test_finalize_exhausted_getcomics_marks_failed_and_clears_runtime_state():
    database = mock.Mock()
    item = {'id': '123', 'issueid': 'issue-1', 'comicid': 'comic-1'}
    failures = {'123': ['GC-Main', 'GC-Mega']}

    with (
        mock.patch.object(ddl.mylar, 'DDL_QUEUED', ['123']),
        mock.patch.object(ddl.helpers, 'reverse_the_pack_snatch') as reverse,
        mock.patch.object(ddl, 'ddl_cleanup') as cleanup,
        mock.patch.object(ddl.notifiers, 'notify_operational') as notify,
        mock.patch('mylar.quality.download_failed', return_value=False),
        mock.patch('mylar.queues.search.queue_next_wanted') as advance,
        mock.patch.object(ddl.logger, 'info'),
    ):
        reverse.return_value = {'issue-1', 'issue-2'}
        ddl._finalize_exhausted_getcomics(
            database,
            item,
            {'id': '123'},
            failures,
        )

        assert ddl.mylar.DDL_QUEUED == []

    database.upsert.assert_called_once()
    assert database.upsert.call_args.args[1]['status'] == 'Failed'
    reverse.assert_called_once_with(
        '123',
        'comic-1',
        trigger_issueid='issue-1',
    )
    cleanup.assert_called_once_with('123')
    notify.assert_called_once()
    assert notify.call_args.args[0] == 'retrying'
    advance.assert_called_once_with(
        'comic-1',
        preferred_issueid='issue-1',
        reason='exhausted download mirrors',
    )
    assert failures == {}


def test_finalize_exhausted_getcomics_tolerates_missing_runtime_entry():
    with (
        mock.patch.object(ddl.mylar, 'DDL_QUEUED', []),
        mock.patch.object(ddl.helpers, 'reverse_the_pack_snatch'),
        mock.patch.object(ddl, 'ddl_cleanup'),
        mock.patch.object(ddl.notifiers, 'notify_operational'),
        mock.patch('mylar.quality.download_failed', return_value=False),
        mock.patch('mylar.queues.search.queue_next_wanted'),
        mock.patch.object(ddl.logger, 'info'),
    ):
        ddl._finalize_exhausted_getcomics(
            mock.Mock(),
            {'id': '123', 'issueid': 'issue-1', 'comicid': 'comic-1'},
            {'id': '123'},
            {},
        )


def test_exact_member_handoff_closes_superseded_parent():
    database = mock.Mock()
    failures = {'pack-1': ['GC-Media']}

    with (
        mock.patch.object(ddl.mylar, 'DDL_QUEUED', ['pack-1']),
        mock.patch.object(ddl, 'ddl_cleanup') as cleanup,
        mock.patch.object(ddl.logger, 'info'),
    ):
        ddl._finalize_exact_member_handoff(
            database,
            {'id': 'pack-1', 'issueid': 'issue-10'},
            {'id': 'pack-1'},
            failures,
        )

        assert ddl.mylar.DDL_QUEUED == []

    database.upsert.assert_called_once()
    assert database.upsert.call_args.args[1]['status'] == 'Superseded'
    cleanup.assert_called_once_with('pack-1')
    assert failures == {}


def test_finalize_exhausted_upgrade_restores_without_wanted_requeue():
    database = mock.Mock()
    failures = {'123': ['GC-Main']}
    with (
        mock.patch.object(ddl.mylar, 'DDL_QUEUED', ['123']),
        mock.patch.object(ddl.helpers, 'reverse_the_pack_snatch') as reverse,
        mock.patch.object(ddl, 'ddl_cleanup') as cleanup,
        mock.patch.object(ddl.notifiers, 'notify_operational') as notify,
        mock.patch('mylar.quality.download_failed', return_value=True),
        mock.patch('mylar.queues.search.queue_next_wanted') as advance,
        mock.patch.object(ddl.logger, 'info'),
    ):
        ddl._finalize_exhausted_getcomics(
            database,
            {'id': '123', 'issueid': 'issue-1', 'comicid': 'comic-1'},
            {'id': '123'},
            failures,
        )

        assert ddl.mylar.DDL_QUEUED == []
    cleanup.assert_called_once_with('123')
    reverse.assert_not_called()
    notify.assert_not_called()
    advance.assert_not_called()
    assert failures == {}


def test_reverse_exhausted_pack_restores_same_snatch_batch_to_wanted():
    database = mock.Mock()
    database.selectone.return_value.fetchone.return_value = {
        'DateAdded': '2026-07-17 13:23:39',
    }
    database.select.return_value = [
        {'IssueID': 'issue-1'},
        {'IssueID': 'issue-2'},
        {'IssueID': 'issue-3'},
    ]

    with (
        mock.patch.object(helpers.db, 'DBConnection', return_value=database),
        mock.patch.object(
            helpers.mylar,
            'PACK_ISSUEIDS_DONT_QUEUE',
            {'issue-1': 'pack-1', 'issue-2': 'pack-1'},
        ),
        mock.patch.object(helpers.logger, 'info'),
    ):
        restored = helpers.reverse_the_pack_snatch(
            'pack-1',
            'comic-1',
            trigger_issueid='issue-1',
        )

        assert helpers.mylar.PACK_ISSUEIDS_DONT_QUEUE == {}
        assert restored == {'issue-1', 'issue-2', 'issue-3'}

    restored = {
        call.args[2]['IssueID']
        for call in database.upsert.call_args_list
        if call.args[0] == 'issues' and call.args[1] == {'Status': 'Wanted'}
    }
    assert restored == {'issue-1', 'issue-2', 'issue-3'}
