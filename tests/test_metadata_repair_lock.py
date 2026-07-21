import pytest

from mylar import webserve


@pytest.mark.unit
def test_metadata_repair_reservation_deduplicates_one_series():
    webserve._end_metadata_repair('9723')

    assert webserve._begin_metadata_repair('9723')
    assert not webserve._begin_metadata_repair(9723)

    webserve._end_metadata_repair(9723)
    assert webserve._begin_metadata_repair('9723')
    webserve._end_metadata_repair('9723')
