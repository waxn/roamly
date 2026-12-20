"""Media mirroring to the backup server (tracker/ha/media.py)."""
import io
import os

import pytest

from tracker.ha import media

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize('rel,ok', [
    ('journals/a.jpg', True),
    ('profiles/x/y.png', True),
    ('../etc/passwd', False),
    ('/etc/passwd', False),
    ('a/../../b', False),
    ('.ha-tmp/abc', False),
    ('a//b', True),          # normalised to a/b
    ('', False),
    ('a\x00b', False),
    ('a\\b', False),
])
def test_safe_rel(rel, ok):
    assert (media.safe_rel(rel) is not None) is ok


def _write(root, rel, data=b'x', mtime_ns=1_700_000_000_000_000_000):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.utime(p, ns=(mtime_ns, mtime_ns))
    return p


def test_scan_skips_symlinks_and_the_temp_folder(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)
    _write(tmp_path, 'journals/a.jpg', b'abc')
    _write(tmp_path, '.ha-tmp/partial', b'zz')
    (tmp_path / 'journals' / 'link.jpg').symlink_to('/etc/hostname')
    got = media.scan()
    assert list(got) == ['journals/a.jpg'] and got['journals/a.jpg'][0] == 3


def test_open_for_peer_refuses_escapes(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path / 'media')
    (tmp_path / 'media').mkdir()
    (tmp_path / 'secret').write_text('no')
    (tmp_path / 'media' / 'evil').symlink_to(tmp_path)
    for rel in ('../secret', 'evil/secret', '.ha-tmp/x'):
        with pytest.raises(media.MediaError):
            media.open_for_peer(rel)


class _FakePeer:
    """Stands in for peer_request against a 'main server' folder."""

    def __init__(self, root):
        self.root = root

    def __call__(self, method, path, **kw):
        from urllib.parse import parse_qs, urlsplit
        url = urlsplit(path)
        if url.path == '/api/ha/media/manifest/':
            files = {}
            for dirpath, _d, names in os.walk(self.root):
                for n in names:
                    full = os.path.join(dirpath, n)
                    st = os.stat(full)
                    files[os.path.relpath(full, self.root)] = [st.st_size, st.st_mtime_ns]
            return _Resp(json_data={'files': files})
        rel = parse_qs(url.query)['p'][0]
        with open(os.path.join(self.root, rel), 'rb') as f:
            return _Resp(raw=f.read())


class _Resp:
    def __init__(self, json_data=None, raw=b''):
        self._json = json_data
        self.raw = io.BytesIO(raw)

    def json(self):
        return self._json

    def close(self):
        pass


@pytest.fixture
def nodes(settings, tmp_path, monkeypatch):
    main = tmp_path / 'main'
    backup = tmp_path / 'backup'
    main.mkdir()
    backup.mkdir()
    settings.MEDIA_ROOT = str(backup)
    from tracker.ha import sync
    monkeypatch.setattr(sync, 'peer_request', _FakePeer(str(main)))
    monkeypatch.setattr('tracker.ha.alerts._send', lambda *a, **k: True)
    return main, backup


def test_mirror_copies_changes_and_deletes(nodes):
    main, backup = nodes
    _write(main, 'journals/a.jpg', b'one')
    _write(main, 'profiles/p.png', b'two')
    _write(backup, 'journals/old.jpg', b'gone')
    _write(backup, 'profiles/p.png', b'stale!', mtime_ns=1)
    stats = media.sync_media()
    assert stats['copied'] == 2 and stats['deleted'] == 1 and stats['complete']
    assert (backup / 'journals' / 'a.jpg').read_bytes() == b'one'
    assert (backup / 'profiles' / 'p.png').read_bytes() == b'two'
    assert not (backup / 'journals' / 'old.jpg').exists()
    # Unchanged on the next run.
    assert media.sync_media()['copied'] == 0


def test_a_mass_delete_is_held_back(nodes):
    main, backup = nodes
    for i in range(60):
        _write(backup, f'journals/{i}.jpg')
    stats = media.sync_media()
    assert stats['held_deletes'] == 60 and stats['deleted'] == 0
    assert len(os.listdir(backup / 'journals')) == 60
    assert media.sync_media(accept_deletes=True)['deleted'] == 60
