from mylar import PostProcessor


class _Cursor:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _DB:
    def __init__(self, issue=None, annual=None):
        self.issue = issue
        self.annual = annual
        self.queries = []

    def selectone(self, query, args):
        self.queries.append((query, args))
        if 'JOIN issues' in query:
            return _Cursor(self.issue)
        if 'JOIN annuals' in query:
            return _Cursor(self.annual)
        raise AssertionError(query)


def test_manual_issue_lookup_falls_back_to_annuals():
    annual = {
        'IssueID': '589815',
        'Issue_Number': '1',
        'ReleaseComicName': 'Titans Annual',
    }
    database = _DB(annual=annual)

    result, annual_check = PostProcessor._manual_issue_lookup(database, '589815')

    assert result == annual
    assert annual_check == 'yes'
    assert len(database.queries) == 2
    assert 'JOIN annuals' in database.queries[1][0]


def test_manual_issue_lookup_does_not_query_annuals_for_regular_issue():
    issue = {'IssueID': '123', 'Issue_Number': '4'}
    database = _DB(issue=issue)

    result, annual_check = PostProcessor._manual_issue_lookup(database, '123')

    assert result == issue
    assert annual_check == 'no'
    assert len(database.queries) == 1


def test_annual_filename_format_does_not_repeat_release_type():
    file_format, prefix_issue = PostProcessor._annual_filename_format(
        '$Series $Annual $Issue ($Year)', 'Batman 2021 Annual'
    )

    assert file_format == '$Series $Issue ($Year)'
    assert prefix_issue is False


def test_annual_filename_format_keeps_type_for_plain_release_name():
    file_format, prefix_issue = PostProcessor._annual_filename_format(
        '$Series $Annual $Issue ($Year)', 'Batman'
    )

    assert file_format == '$Series $Annual $Issue ($Year)'
    assert prefix_issue is False


def test_annual_filename_format_injects_type_when_template_omits_it():
    file_format, prefix_issue = PostProcessor._annual_filename_format(
        '$Series $Issue ($Year)', 'Batman'
    )

    assert file_format == '$Series $Issue ($Year)'
    assert prefix_issue is True
