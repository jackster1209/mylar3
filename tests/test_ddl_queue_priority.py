import mylar


def _download(record_id, pack=False):
    return {
        'id': record_id,
        'series': record_id,
        'packinfo': {'pack': True} if pack else None,
    }


def test_new_pack_jumps_ahead_of_single_issue_downloads():
    downloads = mylar.DDLDownloadQueue()
    first = _download('first')
    second = _download('second')
    pack = _download('pack', pack=True)

    downloads.put(first)
    downloads.put(second)
    downloads.put(pack)

    assert downloads.get_nowait() is pack
    assert downloads.get_nowait() is first
    assert downloads.get_nowait() is second


def test_pack_retry_does_not_jump_the_queue_again():
    downloads = mylar.DDLDownloadQueue()
    pack = _download('pack', pack=True)
    first = _download('first')
    second = _download('second')

    downloads.put(pack)
    assert downloads.get_nowait() is pack
    downloads.put(first)
    downloads.put(second)
    downloads.put(dict(pack))

    assert downloads.get_nowait() is first
    assert downloads.get_nowait() is second
    assert downloads.get_nowait()['id'] == 'pack'


def test_reconstructed_pack_payload_is_also_prioritized():
    downloads = mylar.DDLDownloadQueue()
    issue = _download('issue')
    recovered_pack = {
        'id': 'recovered-pack',
        'comicinfo': [{'pack': True}],
        'packinfo': None,
    }

    downloads.put(issue)
    downloads.put(recovered_pack)

    assert downloads.get_nowait() is recovered_pack
    assert downloads.get_nowait() is issue
