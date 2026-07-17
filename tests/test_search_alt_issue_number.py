from mylar import search


def test_issue_search_number_prefers_alternate_number():
    issue = {'Issue_Number': 'Omega', 'AltIssueNumber': '1'}

    assert search._issue_search_number(issue) == '1'


def test_issue_search_number_preserves_canonical_number_without_alternate():
    issue = {'Issue_Number': '4', 'AltIssueNumber': None}

    assert search._issue_search_number(issue) == '4'
