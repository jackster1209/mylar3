from unittest import mock

from mylar.queues import ddl


def test_finalize_exhausted_getcomics_marks_failed_and_clears_runtime_state():
    database = mock.Mock()
    item = {'id': '123', 'issueid': 'issue-1', 'comicid': 'comic-1'}
    failures = {'123': ['GC-Main', 'GC-Mega']}

    with (
        mock.patch.object(ddl.mylar, 'DDL_QUEUED', ['123']),
        mock.patch.object(ddl.helpers, 'reverse_the_pack_snatch') as reverse,
        mock.patch.object(ddl, 'ddl_cleanup') as cleanup,
        mock.patch.object(ddl.logger, 'info'),
    ):
        ddl._finalize_exhausted_getcomics(
            database,
            item,
            {'id': '123'},
            failures,
        )

        assert ddl.mylar.DDL_QUEUED == []

    database.upsert.assert_called_once()
    assert database.upsert.call_args.args[1]['status'] == 'Failed'
    reverse.assert_called_once_with('123', 'comic-1')
    cleanup.assert_called_once_with('123')
    assert failures == {}


def test_finalize_exhausted_getcomics_tolerates_missing_runtime_entry():
    with (
        mock.patch.object(ddl.mylar, 'DDL_QUEUED', []),
        mock.patch.object(ddl.helpers, 'reverse_the_pack_snatch'),
        mock.patch.object(ddl, 'ddl_cleanup'),
        mock.patch.object(ddl.logger, 'info'),
    ):
        ddl._finalize_exhausted_getcomics(
            mock.Mock(),
            {'id': '123', 'issueid': 'issue-1', 'comicid': 'comic-1'},
            {'id': '123'},
            {},
        )
