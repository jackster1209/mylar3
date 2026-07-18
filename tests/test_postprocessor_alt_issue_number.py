from types import SimpleNamespace

import pytest

import mylar
from mylar import PostProcessor


@pytest.fixture(autouse=True)
def issue_number_config(monkeypatch):
    monkeypatch.setattr(
        mylar,
        'CONFIG',
        SimpleNamespace(ZERO_LEVEL_N='0x', ZERO_LEVEL='0'),
    )


class IssueDatabase:
    def __init__(self, issues):
        self.issues = issues

    def select(self, query, args):
        comicid = args[0]
        rows = [issue for issue in self.issues if issue['ComicID'] == comicid]
        if 'Int_IssueNumber=?' in query:
            return [
                issue for issue in rows if issue['Int_IssueNumber'] == args[1]
            ]
        return [
            issue
            for issue in rows
            if issue.get('AltIssueNumber') not in (None, '', 'None')
        ]


def test_issue_number_matches_canonical_or_alternate_number():
    issue = {
        'Issue_Number': '1',
        'AltIssueNumber': '101',
    }

    assert PostProcessor._issue_number_matches(issue, '1')
    assert PostProcessor._issue_number_matches(issue, '101')
    assert not PostProcessor._issue_number_matches(issue, '102')


def test_issues_for_number_finds_publisher_facing_alternate_number():
    issue = {
        'IssueID': '985377',
        'ComicID': '149712',
        'Issue_Number': '1',
        'Int_IssueNumber': 1000,
        'AltIssueNumber': '101',
    }
    database = IssueDatabase([issue])

    assert PostProcessor._issues_for_number(database, '149712', '101') == [issue]


def test_issues_for_number_deduplicates_canonical_and_alternate_match():
    issue = {
        'IssueID': 'same-number',
        'ComicID': 'comic',
        'Issue_Number': '7',
        'Int_IssueNumber': 7000,
        'AltIssueNumber': '7',
    }
    database = IssueDatabase([issue])

    assert PostProcessor._issues_for_number(database, 'comic', '7') == [issue]


def test_anchored_ddl_can_ignore_bad_year_for_one_exact_issue():
    assert PostProcessor._trust_anchored_ddl_issue_year(
        True,
        True,
        '43022',
        '43022',
        [{'IssueID': '483297', 'Issue_Number': '40'}],
    )


@pytest.mark.parametrize(
    'ddl,apicall,target,candidate,issues',
    [
        (False, True, '43022', '43022', [{}]),
        (True, False, '43022', '43022', [{}]),
        (True, True, '43022', 'other', [{}]),
        (True, True, '43022', '43022', [{}, {}]),
        (True, True, '43022', '43022', []),
    ],
)
def test_anchored_ddl_year_override_requires_unambiguous_scope(
    ddl, apicall, target, candidate, issues
):
    assert not PostProcessor._trust_anchored_ddl_issue_year(
        ddl, apicall, target, candidate, issues
    )
