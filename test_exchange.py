import gzip
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from exchange import STEP, decode, encode, export
from store import database
from sync import Exchange, GIT


def usage(db, key, ts=STEP, model='gpt-6.3-astra', tier='default', effort='high',
          review=0, cached=6, marker='synthetic'):
    with db:
        db.execute('INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (key, marker, ts, marker, marker, marker, marker, 'main', model, tier, effort,
                    12, cached, None, 5, 2, 17, review, 'exact'))


def quota(db, key, ts, used, reset, window=300, limit='codex'):
    with db:
        db.execute('INSERT INTO quota_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   (key, 'sample', ts, 'codex_rollout', limit, window, used, reset,
                    'private-plan', 987654, 'exact'))


def sample(db):
    files = export(db)
    return [r for name, data in files.items() for r in decode(name, data)]


class PublicFormat(unittest.TestCase):
    def setUp(self):
        self.db, _ = database(':memory:')
        self.addCleanup(self.db.close)

    def test_privacy_and_determinism(self):
        email = 'fixture' + '@' + 'example.invalid'
        path = '/fictional/home/secret-folder'
        credential = 'Bearer ' + 'synthetic-secret'
        raw = 'unrecognized-raw-label'
        for key in (email, path, credential, raw):
            usage(self.db, key, model=key, tier=key, effort=key, marker=key)
        quota(self.db, 'q', STEP + 1, 13, 288 * STEP)
        data = export(self.db)
        self.assertEqual(data, export(self.db))
        self.assertEqual(list(data), ['v1/0.jsonl.gz'])
        blob = next(iter(data.values()))
        self.assertEqual(blob[:10], bytes.fromhex('1f8b08000000000002ff'))
        public = gzip.decompress(blob).decode()
        for private in [email, path, credential, raw, 'private-plan', '987654',
                        'device_id', 'turn_id', 'session_id', 'timestamp_ms']:
            self.assertNotIn(private, public)
        rows = sample(self.db)
        self.assertEqual(rows[0], dict(v=1, kind='usage', bucket=1, model='unknown',
                         tier='unknown', effort='unknown', review=False, requests=4,
                         input=48, cached=24, cache_write=None, output=20, reasoning=8))
        self.assertEqual(rows[1], dict(v=1, kind='quota', bucket=1, window_minutes=300,
                         used_percent=13, reset_bucket=288))

    def test_utc_midnight_null_and_groups(self):
        midnight = STEP * 288
        usage(self.db, 'a', midnight-1)
        usage(self.db, 'b', midnight, cached=None)
        usage(self.db, 'c', midnight+1)
        usage(self.db, 'd', midnight+2, review=1)
        usage(self.db, 'e', midnight+3, tier='priority')
        usage(self.db, 'f', midnight+4, effort='low')
        rows = sample(self.db)
        self.assertEqual([r['bucket'] for r in rows], [287, 288, 288, 288, 288])
        self.assertEqual(rows[1]['requests'], 2)
        self.assertIsNone(rows[1]['cached'])
        self.assertTrue(rows[2]['review'])
        self.assertEqual(list(export(self.db)), ['v1/0.jsonl.gz', 'v1/1.jsonl.gz'])

    def test_reset_and_separate_windows(self):
        for i, used, reset in [(1, 90, 3), (2, 99, 3), (3, 0, STEP), (4, 2, STEP)]:
            quota(self.db, str(i), i, used, reset)
        quota(self.db, 'x', 5, 34, STEP*4, 10080)
        quota(self.db, 'y', 6, 78, STEP*5, 10080, 'unmapped')
        quota(self.db, 'z', 7, None, None, 10080)
        self.assertEqual([(r['used_percent'], r['reset_bucket']) for r in sample(self.db)],
                         [(99, 0), (2, 1), (34, 4)])

    def test_reject_malformed(self):
        usage(self.db, 'x')
        row = sample(self.db)[0]
        name = 'v1/0.jsonl.gz'
        for field, value in [('v', True), ('review', 0), ('input', 2.3), ('cached', -1),
                             ('email', 'extra'), ('tier', 'private'), ('model', 'private'),
                             ('effort', 'private'), ('bucket', 288), ('requests', '1')]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                decode(name, gzip.compress((json.dumps({**row, field: value})+'\n').encode(), mtime=0))
        blob = encode(0, [row])
        for path, value in [('../'+name, blob), ('v1/00.jsonl.gz', blob), (name, blob+blob),
                            (name, blob[:3]+b'\x08'+blob[4:]), (name, blob[:4]+b'\x01'+blob[5:])]:
            with self.assertRaises(ValueError):
                decode(path, value)


class LocalGit(unittest.TestCase):
    def test_bidirectional(self):
        temp = tempfile.TemporaryDirectory(prefix='codex-tibometer-')
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        remote = root / 'fake.git'
        subprocess.run([GIT, 'init', '-q', '--bare', remote], check=True)
        mac = Exchange(root / 'mac', remote)
        win = Exchange(root / 'windows', remote, 'windows')
        a, _ = database(':memory:')
        b, _ = database(':memory:')
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        self.assertEqual(mac.receive(a), 'missing')
        usage(a, 'mac')
        usage(b, 'win', review=1)
        quota(a, 'mac-q', STEP, 20, STEP*2)
        quota(b, 'win-q', STEP, 21, STEP*2)
        local = export(a)
        self.assertEqual(mac.publish(a), 'published')
        first, files = win.fetch('mac')
        self.assertEqual(list(files), ['v1/0.jsonl.gz'])
        info = mac.git('cat-file', 'commit', first).decode()
        self.assertEqual(info.splitlines()[1:], ['author Collector <> 946684800 +0000',
                         'committer Collector <> 946684800 +0000', '', 'Update aggregates'])
        self.assertEqual(win.receive(b), 1)
        self.assertEqual(win.receive(b), 0)
        self.assertEqual(win.publish(b), 'published')
        self.assertEqual(mac.receive(a), 1)
        self.assertEqual(export(a), local)
        self.assertEqual(mac.publish(a), 'unchanged')
        self.assertEqual(mac.fetch('mac')[0], first)
        self.assertEqual(a.execute('select count(*) from usage_events').fetchone()[0], 1)
        self.assertEqual(b.execute('select count(*) from peer_stats').fetchone()[0], 2)
        self.assertEqual(sample(a)[1]['used_percent'], 20)
        usage(a, 'later', STEP*289)
        usage(a, 'late-arrival', STEP+30)
        offline = remote.rename(root / 'offline')
        with self.assertRaises(subprocess.CalledProcessError):
            mac.publish(a)
        offline.rename(remote)
        self.assertEqual(mac.publish(a), 'published')
        self.assertEqual(win.receive(b), 2)
        self.assertEqual(win.receive(b), 0)
        self.assertEqual(b.execute('select count(*) from peer_stats').fetchone()[0], 3)
        self.assertEqual(b.execute("""select json_extract(payload,'$.requests')
                         from peer_stats where block=0 and kind='usage'""").fetchone()[0], 2)
        self.assertEqual(win.publish(b), 'unchanged')
        self.assertEqual(mac.git('rev-list', '--count', 'refs/heads/data/mac').strip(), b'2')
