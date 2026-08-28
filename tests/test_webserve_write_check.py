from mylar import webserve


def test_destination_write_check_leaves_no_startup_directory(tmp_path):
    assert webserve._destination_write_check(str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_destination_write_check_fails_cleanly_for_missing_parent(tmp_path):
    missing = tmp_path / 'missing'

    assert not webserve._destination_write_check(str(missing))
    assert not missing.exists()


def test_destination_write_check_tests_permissions_before_cleanup(
    tmp_path, monkeypatch
):
    checked = []
    monkeypatch.setattr(
        webserve.filechecker, 'setperms',
        lambda path, is_dir: checked.append((path, is_dir)) or True,
    )

    assert webserve._destination_write_check(
        str(tmp_path), enforce_permissions=True
    )
    assert checked[0][1] is True
    assert list(tmp_path.iterdir()) == []
