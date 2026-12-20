"""End-to-end encryption for the backup server's node-to-node traffic.

Every body the two nodes send each other (requests and responses alike) is
encrypted and authenticated with a key derived from ``HA_SYNC_SECRET``, so the
path in between learns nothing and can change nothing: not Cloudflare, which
terminates TLS on a tunnel hostname, not a misconfigured plain-http peer URL,
not anyone who taps the private network.

The format is the STREAM construction (Hoang, Reyhanitabar, Rogaway and Vizár,
"Online Authenticated-Encryption and its Nonce-Reuse Misuse-Resistance"), as
used by age and Tink: AES-256-GCM over 64 KiB chunks, the nonce a chunk counter
plus a last-chunk flag. A chunk can't be reordered, dropped, replayed from
another stream, or cut off at the end without the reader noticing.

    header  = b'RHA1' || salt (16 random bytes)
    key     = HKDF-SHA256(secret, salt, info=b'roamly-ha-stream|' || context)
    chunk_i = len (4 bytes, big endian) || AES-GCM(key, nonce_i, plaintext_i, aad=header)
    nonce_i = i (11 bytes, big endian) || (1 if last else 0)

``context`` binds a stream to the one exchange it belongs to: a response is
keyed to the signature of the request it answers, so a recorded response can't
be fed back as the answer to a later request.

Deliberately free of Django and of relative imports: ``pairclient.py`` runs it
on a fresh server before any Roamly configuration exists.
"""

import hashlib
import hmac
import io
import os
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC = b'RHA1'
SALT_LEN = 16
HEADER_LEN = len(MAGIC) + SALT_LEN
CHUNK = 64 * 1024
TAG_LEN = 16
_MAX_CT = CHUNK + TAG_LEN


class DecryptError(Exception):
    """The stream was altered, truncated, or encrypted under another key."""


def _bytes(v):
    return v if isinstance(v, bytes) else str(v).encode()


def derive_key(secret, salt, info):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt,
                info=_bytes(info)).derive(_bytes(secret))


def _nonce(i, last):
    if i >= 1 << 88:
        raise DecryptError('stream too long')
    return i.to_bytes(11, 'big') + (b'\x01' if last else b'\x00')


def _stream_key(secret, salt, context):
    return AESGCM(derive_key(secret, salt, b'roamly-ha-stream|' + _bytes(context)))


# ── encrypt ───────────────────────────────────────────────────────────────────

def encrypt_iter(secret, context, source, chunk=CHUNK):
    """Yield the encrypted stream of ``source`` (bytes or a binary file object)."""
    if isinstance(source, (bytes, bytearray)):
        source = io.BytesIO(source)
    salt = os.urandom(SALT_LEN)
    header = MAGIC + salt
    aead = _stream_key(secret, salt, context)
    yield header
    i = 0
    cur = source.read(chunk)
    while True:
        nxt = source.read(chunk) if cur else b''
        last = not nxt
        ct = aead.encrypt(_nonce(i, last), bytes(cur), header)
        yield struct.pack('>I', len(ct)) + ct
        if last:
            return
        cur = nxt
        i += 1


def encrypt_bytes(secret, context, data):
    return b''.join(encrypt_iter(secret, context, data))


# ── decrypt ───────────────────────────────────────────────────────────────────

def _read_exact(raw, n):
    buf = bytearray()
    while len(buf) < n:
        part = raw.read(n - len(buf))
        if not part:
            break
        buf += part
    return bytes(buf)


class DecryptingReader(io.RawIOBase):
    """A readable file object over an encrypted stream. Raises DecryptError on
    any tampering, including a stream cut off before its last chunk."""

    def __init__(self, secret, context, raw):
        super().__init__()
        self._raw = raw
        header = _read_exact(raw, HEADER_LEN)
        if len(header) != HEADER_LEN or header[:4] != MAGIC:
            raise DecryptError('not an encrypted Roamly HA stream')
        self._header = header
        self._aead = _stream_key(secret, header[4:], context)
        self._i = 0
        self._buf = b''
        self._done = False
        self._pending = self._read_chunk()   # one chunk of lookahead tells us which is last

    def _read_chunk(self):
        head = _read_exact(self._raw, 4)
        if not head:
            return None
        if len(head) != 4:
            raise DecryptError('truncated stream')
        (n,) = struct.unpack('>I', head)
        if n < TAG_LEN or n > _MAX_CT:
            raise DecryptError('bad chunk length')
        ct = _read_exact(self._raw, n)
        if len(ct) != n:
            raise DecryptError('truncated stream')
        return ct

    def _next_plain(self):
        if self._done:
            return False
        ct = self._pending
        if ct is None:
            raise DecryptError('truncated stream')
        nxt = self._read_chunk()
        last = nxt is None
        try:
            self._buf += self._aead.decrypt(_nonce(self._i, last), ct, self._header)
        except InvalidTag as e:
            raise DecryptError('stream failed authentication (altered, truncated or wrong key)') from e
        self._i += 1
        self._pending = nxt
        if last:
            self._done = True
        return True

    def readable(self):
        return True

    def readinto(self, b):
        while not self._buf and self._next_plain():
            pass
        n = min(len(b), len(self._buf))
        b[:n] = self._buf[:n]
        self._buf = self._buf[n:]
        return n

    def read_all(self):
        out = bytearray()
        while True:
            part = self.read(CHUNK)
            if not part:
                return bytes(out)
            out += part


def decrypt_bytes(secret, context, data):
    return DecryptingReader(secret, context, io.BytesIO(data)).read_all()


# ── one-time pairing codes ────────────────────────────────────────────────────

def pairing_keys(code):
    """(lookup id, encryption key) derived from a pairing code. The primary
    stores only the id and the bundle encrypted under the key, never the code,
    so its database alone can't open the bundle."""
    code = _bytes(code.strip())
    salt = b'roamly-ha-pair-v1'
    lookup = derive_key(code, salt, b'lookup').hex()
    key = derive_key(code, salt, b'bundle')
    return lookup, key


def seal_bundle(code, data):
    _, key = pairing_keys(code)
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, data, b'roamly-ha-pair')


def open_bundle(code, blob):
    _, key = pairing_keys(code)
    try:
        return AESGCM(key).decrypt(blob[:12], blob[12:], b'roamly-ha-pair')
    except (InvalidTag, ValueError) as e:
        raise DecryptError('the pairing bundle could not be opened (wrong code?)') from e


def same(a, b):
    return hmac.compare_digest(_bytes(a), _bytes(b))


def fingerprint(secret):
    """A short, non-reversible tag of a secret, for showing that two nodes hold
    the same one without showing it."""
    return hashlib.sha256(b'roamly-ha-fp|' + _bytes(secret)).hexdigest()[:12]
