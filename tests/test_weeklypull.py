import pytest

from mylar import weeklypull


@pytest.mark.unit
def test_incomplete_published_metadata_does_not_crash_weekly_pull():
    assert not weeklypull._is_potentially_current(None, None, [], '2026')


@pytest.mark.unit
@pytest.mark.parametrize(
    ('published', 'forced', 'matches'),
    [
        ('January 2026 - Present', None, []),
        ('January 2026 - December 2026', None, []),
        (None, 1, []),
        (None, None, ['42563']),
    ],
)
def test_weekly_pull_keeps_valid_current_series(published, forced, matches):
    assert weeklypull._is_potentially_current(
        published, forced, matches, '2026'
    )
