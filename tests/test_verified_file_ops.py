import pytest
from types import SimpleNamespace

import mylar
from mylar import helpers


def test_verified_copy_publishes_exact_bytes(tmp_path):
    source = tmp_path / 'source.cbr'
    destination = tmp_path / 'library' / 'issue.cbr'
    destination.parent.mkdir()
    source.write_bytes((b'comic pages' * 1024) + b'end')

    helpers._verified_copy(str(source), str(destination))

    assert destination.read_bytes() == source.read_bytes()
    assert list(destination.parent.glob('*.partial')) == []


def test_verified_copy_rejects_a_digest_mismatch(tmp_path, monkeypatch):
    source = tmp_path / 'source.cbz'
    destination = tmp_path / 'issue.cbz'
    source.write_bytes(b'valid archive')

    class FakeDigest:
        def __init__(self, result):
            self.result = result

        def update(self, _chunk):
            pass

        def digest(self):
            return self.result

    digests = iter([FakeDigest(b'source'), FakeDigest(b'destination')])
    monkeypatch.setattr(helpers.hashlib, 'sha256', lambda: next(digests))

    with pytest.raises(IOError, match='destination verification failed'):
        helpers._verified_copy(str(source), str(destination))

    assert source.read_bytes() == b'valid archive'
    assert not destination.exists()
    assert list(tmp_path.glob('*.partial')) == []


def test_move_keeps_source_until_verified_destination_exists(
    tmp_path, monkeypatch
):
    source = tmp_path / 'download.cbr'
    destination = tmp_path / 'library.cbr'
    source.write_bytes(b'archive')
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(FILE_OPTS='move'))

    assert helpers.file_ops(str(source), str(destination))

    assert not source.exists()
    assert destination.read_bytes() == b'archive'


def test_failed_move_preserves_source_and_existing_destination(
    tmp_path, monkeypatch
):
    source = tmp_path / 'download.cbz'
    destination = tmp_path / 'library.cbz'
    source.write_bytes(b'new archive')
    destination.write_bytes(b'existing archive')
    monkeypatch.setattr(mylar, 'CONFIG', SimpleNamespace(FILE_OPTS='move'))

    def fail_verification(_source, _destination):
        raise IOError('destination verification failed')

    monkeypatch.setattr(helpers, '_verified_copy', fail_verification)

    assert not helpers.file_ops(str(source), str(destination))
    assert source.read_bytes() == b'new archive'
    assert destination.read_bytes() == b'existing archive'
