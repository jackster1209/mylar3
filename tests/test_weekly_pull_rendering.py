from mylar import webserve


def test_weekly_sort_key_handles_incomplete_rows():
    rows = [
        {'PUBLISHER': None, 'COMIC': 'Future Issue'},
        {'PUBLISHER': 'Marvel', 'COMIC': 'Avengers'},
        {'PUBLISHER': 'DC', 'COMIC': None},
    ]

    sorted_rows = sorted(rows, key=webserve._weekly_sort_key)

    assert sorted_rows == [rows[2], rows[1], rows[0]]
