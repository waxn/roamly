"""End-to-end encryption of backup-server traffic (tracker/ha/crypto.py)."""
import io

import pytest

from tracker.ha import crypto

SECRET = 'a' * 64


def _enc(data, context='ctx', chunk=crypto.CHUNK):
    return b''.join(crypto.encrypt_iter(SECRET, context, io.BytesIO(data), chunk=chunk))


@pytest.mark.parametrize('size', [0, 1, 100, crypto.CHUNK - 1, crypto.CHUNK, crypto.CHUNK + 1,
                                  3 * crypto.CHUNK + 7])
def test_round_trip(size):
    data = bytes(range(256)) * (size // 256) + bytes(size % 256)
    assert crypto.decrypt_bytes(SECRET, 'ctx', _enc(data)) == data


def test_ciphertext_hides_the_plaintext_and_differs_each_time():
    data = b'secret location data ' * 50
    a, b = _enc(data), _enc(data)
    assert a != b
    assert b'secret location' not in a


def test_wrong_secret_or_context_is_refused():
    blob = _enc(b'hello')
    with pytest.raises(crypto.DecryptError):
        crypto.decrypt_bytes('b' * 64, 'ctx', blob)
    with pytest.raises(crypto.DecryptError):
        crypto.decrypt_bytes(SECRET, 'another request', blob)


def test_any_flipped_byte_is_refused():
    blob = bytearray(_enc(b'x' * 300, chunk=64))
    for i in range(0, len(blob), 7):
        bad = bytearray(blob)
        bad[i] ^= 0x01
        with pytest.raises(crypto.DecryptError):
            crypto.decrypt_bytes(SECRET, 'ctx', bytes(bad))


def test_a_stream_cut_off_at_a_chunk_boundary_is_refused():
    blob = _enc(b'y' * 1000, chunk=100)
    # Header (20) + first chunk (4 + 100 + 16): a whole, valid first chunk.
    cut = crypto.HEADER_LEN + 4 + 100 + 16
    with pytest.raises(crypto.DecryptError):
        crypto.decrypt_bytes(SECRET, 'ctx', blob[:cut])


def test_reordered_chunks_are_refused():
    blob = _enc(b'a' * 100 + b'b' * 100 + b'c' * 100, chunk=100)
    h = crypto.HEADER_LEN
    size = 4 + 100 + 16
    c0, c1 = blob[h:h + size], blob[h + size:h + 2 * size]
    swapped = blob[:h] + c1 + c0 + blob[h + 2 * size:]
    with pytest.raises(crypto.DecryptError):
        crypto.decrypt_bytes(SECRET, 'ctx', swapped)


def test_reader_works_as_a_file_for_gzip():
    import gzip
    data = gzip.compress(b'row\n' * 50000)
    reader = crypto.DecryptingReader(SECRET, 'ctx', io.BytesIO(_enc(data)))
    with gzip.GzipFile(fileobj=reader) as gz:
        assert gz.read() == b'row\n' * 50000


def test_pairing_bundle_opens_only_with_its_code():
    blob = crypto.seal_bundle('CODE-ONE', b'{"env": {}}')
    assert crypto.open_bundle('CODE-ONE', blob) == b'{"env": {}}'
    with pytest.raises(crypto.DecryptError):
        crypto.open_bundle('CODE-TWO', blob)
    lookup, _ = crypto.pairing_keys('CODE-ONE')
    assert 'CODE-ONE' not in lookup and len(lookup) == 64
