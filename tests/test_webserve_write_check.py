from mylar import webserve


def test_destination_write_check_leaves_no_startup_directory(tmp_path):
    assert webserve._destination_write_check(str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_destination_write_check_fails_cleanly_for_missing_parent(tmp_path):
    missing = tmp_path / 'missing'

    assert not webserve._destination_write_check(str(missing))
    assert not missing.exists()
