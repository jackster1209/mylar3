from mylar import PostProcessor, updater


class _Result:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _PackDB:
    def __init__(self):
        self.pack = {
            'ID': 'pack-42',
            'pack': 1,
            'comicid': 'comic-1',
            'issueid': 'issue-1',
            'status': 'Completed',
            'issues': '#1 - 3',
        }
        self.issues = [
            {
                'IssueID': 'issue-%s' % number,
                'IssueName': 'Story %s' % number,
                'Issue_Number': str(number),
                'Int_IssueNumber': number * 1000,
                'Status': 'Snatched',
            }
            for number in range(1, 4)
        ]
        self.comic_updates = []
        self.actions = []
        self.active_issueids = {}

    def selectone(self, sql, args):
        if 'FROM ddl_info' in sql and 'ID<>?' in sql:
            active_id = self.active_issueids.get(str(args[0]))
            return _Result({'ID': active_id} if active_id else None)
        if 'FROM ddl_info' in sql:
            return _Result(self.pack if args == ['pack-42'] else None)
        if 'FROM issues' in sql and 'Int_IssueNumber=?' in sql:
            issue = next(
                (
                    item
                    for item in self.issues
                    if item['Int_IssueNumber'] == args[1]
                ),
                None,
            )
            return _Result(issue)
        if 'COUNT(*) AS count' in sql:
            count = sum(issue['Status'] == 'Downloaded' for issue in self.issues)
            return _Result({'count': count})
        raise AssertionError(sql)

    def select(self, sql, args):
        assert 'FROM issues' in sql
        assert args == ['comic-1']
        return self.issues

    def upsert(self, table, values, controls):
        if table == 'issues':
            issue = next(
                item for item in self.issues if item['IssueID'] == controls['IssueID']
            )
            issue.update(values)
        elif table == 'comics':
            self.comic_updates.append((values, controls))
        elif table == 'ddl_info':
            assert controls == {'ID': 'pack-42'}
            self.pack.update(values)
        else:
            raise AssertionError(table)

    def action(self, sql, args):
        self.actions.append((sql, args))


def test_ddl_pack_issue_bounds_handles_common_range_formats():
    assert PostProcessor._ddl_pack_issue_bounds('#1 - 6') == (1000, 6000)
    assert PostProcessor._ddl_pack_issue_bounds('3–1') == (1000, 3000)
    assert PostProcessor._ddl_pack_issue_bounds('#1.5 to #2') == (1500, 2000)
    assert PostProcessor._ddl_pack_issue_bounds('Volume 1') is None


def test_completed_pack_recovers_issue_number_from_matching_volume_member():
    database = _PackDB()

    assert PostProcessor._ddl_pack_member_volume_issue(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
        'Blacksad vol 2 - Arctic Nation.cbz',
        '2',
    ) == '2'


def test_pack_volume_member_recovery_is_strictly_bounded():
    database = _PackDB()
    database.issues[1]['Status'] = 'Downloaded'

    assert PostProcessor._ddl_pack_member_volume_issue(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
        'Blacksad vol 2 - Arctic Nation.cbz',
        '2',
    ) is None
    assert PostProcessor._ddl_pack_member_volume_issue(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
        'Blacksad vol 4 - Amarillo.cbz',
        '4',
    ) is None
    assert PostProcessor._ddl_pack_member_volume_issue(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'other-comic',
        'Blacksad vol 1 - Shadows.cbz',
        '1',
    ) is None
    assert PostProcessor._ddl_pack_member_volume_issue(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
        'Blacksad 1 - Shadows.cbz',
        '1',
    ) is None


def test_recovered_pack_uses_inner_comic_filename():
    assert PostProcessor._ddl_processed_source_name(
        'Example 001-006[__issue-1__]',
        {'ComicLocation': '/cache/job/Example 001-006.cbz'},
    ) == 'Example 001-006.cbz'


def test_direct_download_source_name_still_uses_download_name():
    assert PostProcessor._ddl_processed_source_name(
        'Example 001[__issue-1__].cbz', None
    ) == 'Example 001[__issue-1__].cbz'


def test_single_file_ddl_pack_credits_all_covered_issues(tmp_path):
    library_file = tmp_path / 'Collected 1.cbz'
    library_file.write_bytes(b'comic-data')
    database = _PackDB()

    issueids = PostProcessor._mark_single_file_ddl_pack(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
        'issue-1',
        str(library_file),
        source_name='Collected (2024).cbz',
    )

    assert issueids == ['issue-1', 'issue-2', 'issue-3']
    assert all(issue['Status'] == 'Downloaded' for issue in database.issues)
    assert all(issue['Location'] == library_file.name for issue in database.issues)
    assert all(issue['ComicSize'] == 10 for issue in database.issues)
    assert database.comic_updates[-1][0]['Have'] == 3
    assert len(database.actions) == 3


def test_single_issue_file_does_not_credit_the_whole_pack(tmp_path):
    library_file = tmp_path / 'Example 1.cbz'
    library_file.write_bytes(b'comic-data')
    database = _PackDB()
    database.issues[0]['Status'] = 'Downloaded'

    issueids = PostProcessor._mark_single_file_ddl_pack(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
        'issue-1',
        str(library_file),
        source_name='Example 001 (2024)[__issue-1__].cbz',
    )

    assert issueids == ['issue-1']
    assert database.issues[0]['Status'] == 'Downloaded'
    assert [issue['Status'] for issue in database.issues[1:]] == [
        'Wanted',
        'Wanted',
    ]


def test_single_issue_file_keeps_sibling_with_active_download_snatched(tmp_path):
    library_file = tmp_path / 'Example 1.cbz'
    library_file.write_bytes(b'comic-data')
    database = _PackDB()
    database.issues[0]['Status'] = 'Downloaded'
    database.active_issueids['issue-2'] = 'direct-issue-2'

    issueids = PostProcessor._mark_single_file_ddl_pack(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
        'issue-1',
        str(library_file),
        source_name='Example 001 (2024)[__issue-1__].cbz',
    )

    assert issueids == ['issue-1']
    assert [issue['Status'] for issue in database.issues] == [
        'Downloaded',
        'Snatched',
        'Wanted',
    ]
    assert database.pack['status'] == 'Failed'


def test_volume_labeled_member_does_not_credit_the_whole_pack(tmp_path):
    library_file = tmp_path / 'Example 1.cbz'
    library_file.write_bytes(b'comic-data')
    database = _PackDB()
    database.issues[0]['Status'] = 'Downloaded'

    issueids = PostProcessor._mark_single_file_ddl_pack(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
        'issue-1',
        str(library_file),
        source_name='Example vol 1 - First Story.cbz',
    )

    assert issueids == ['issue-1']
    assert [issue['Status'] for issue in database.issues] == [
        'Downloaded',
        'Wanted',
        'Wanted',
    ]
    assert database.pack['status'] == 'Failed'


def test_named_pack_member_without_number_does_not_credit_the_whole_pack(tmp_path):
    library_file = tmp_path / 'Richard Starks Parker 1.cbz'
    library_file.write_bytes(b'comic-data')
    database = _PackDB()
    database.issues[0]['Status'] = 'Downloaded'
    database.issues[0]['IssueName'] = 'The Hunter'

    issueids = PostProcessor._mark_single_file_ddl_pack(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
        'issue-1',
        str(library_file),
        source_name=(
            "Richard Stark's Parker - The Hunter (2009) "
            '(digital)[__issue-1__].cbr'
        ),
    )

    assert issueids == ['issue-1']
    assert [issue['Status'] for issue in database.issues] == [
        'Downloaded',
        'Wanted',
        'Wanted',
    ]
    assert database.pack['status'] == 'Failed'
    assert len(database.actions) == 2


def test_single_file_ddl_pack_requires_matching_completed_trigger(tmp_path):
    library_file = tmp_path / 'Collected 1.cbz'
    library_file.write_bytes(b'comic-data')
    database = _PackDB()
    database.pack['status'] = 'Downloading'

    assert PostProcessor._mark_single_file_ddl_pack(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
        'issue-1',
        str(library_file),
    ) == []
    assert all(issue['Status'] == 'Snatched' for issue in database.issues)


def test_completed_multifile_pack_resets_omitted_members_and_exhausts_release():
    database = _PackDB()
    database.issues[0]['Status'] = 'Downloaded'
    database.issues[2]['Status'] = 'Downloaded'

    issueids = PostProcessor._reconcile_completed_ddl_pack(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
    )

    assert issueids == ['issue-2']
    assert [issue['Status'] for issue in database.issues] == [
        'Downloaded',
        'Wanted',
        'Downloaded',
    ]
    assert database.pack['status'] == 'Failed'
    assert database.actions == [
        (
            "UPDATE snatched SET Status='Failed' "
            "WHERE IssueID=? AND ComicID=? AND Status='Snatched' "
            "AND Provider LIKE 'DDL%'",
            ['issue-2', 'comic-1'],
        )
    ]


def test_completed_multifile_pack_leaves_fully_delivered_release_completed():
    database = _PackDB()
    for issue in database.issues:
        issue['Status'] = 'Downloaded'

    assert PostProcessor._reconcile_completed_ddl_pack(
        database,
        {'provider': 'DDL', 'id': 'pack-42'},
        'comic-1',
    ) == []
    assert database.pack['status'] == 'Completed'


def test_rescan_recognizes_a_persisted_shared_location():
    scan = {
        'comiclist': [
            {'ComicFilename': 'Collected 1.cbz'},
            {'ComicFilename': 'Different 2.cbz'},
        ]
    }

    assert updater._location_exists_in_scan(scan, 'Collected 1.cbz') is True
    assert updater._location_exists_in_scan(scan, 'Missing 3.cbz') is False
    assert updater._location_exists_in_scan(scan, None) is False
