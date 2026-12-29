#!/usr/bin/python3 -B
"""Two-hour aggregate exchange. The installed job is read-only unless explicitly enabled."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import zlib

if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from exchange import PATH, decode, export, require
from store import DB, HOME, now
from tibometer import DOMAIN, exclusive, install_program, launch

REMOTE = 'https://github.com/Hiroshiprover/tibometer.git'
LABEL = 'local.tibometer.exchange'
PLIST = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
MESSAGE = 'Update aggregates'
GIT = '/usr/bin/git'


class Exchange:
    def __init__(self, directory, remote=REMOTE, side='mac'):
        require(side in ('mac', 'windows'))
        if remote == REMOTE:
            require(side == 'mac')
        else:
            require(Path(remote).is_absolute())  # local integration tests
        self.side = side
        self.peer = 'windows' if side == 'mac' else 'mac'
        self.repo = directory
        self.remote = str(remote)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not (directory / '.git').is_dir():
            self.git('init', '-q', '-b', 'data/' + side)
        require(Path(self.git('rev-parse', '--show-toplevel').decode().strip()) == directory.resolve())

    def git(self, *args, data=None):
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env['GIT_TERMINAL_PROMPT'] = '0'
        for role in ('AUTHOR', 'COMMITTER'):
            env.update({f'GIT_{role}_NAME': 'Collector', f'GIT_{role}_EMAIL': '',
                        f'GIT_{role}_DATE': '946684800 +0000'})
        return subprocess.run([GIT, '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false',
                               '-c', 'push.followTags=false', *args], input=data, env=env, cwd=self.repo,
                              capture_output=True, check=True, timeout=90).stdout

    def fetch(self, side):
        ref = 'refs/heads/data/' + side
        if not self.git('ls-remote', '--heads', self.remote, ref):
            return None, {}
        self.git('fetch', '--quiet', '--no-tags', self.remote, ref)
        commit = self.git('rev-parse', 'FETCH_HEAD').decode().strip()
        files = {}
        for line in self.git('ls-tree', '-rz', commit).split(b'\0'):
            if not line:
                continue
            mode, kind, item = line.split(b' ', 2)
            oid, name = item.decode('ascii').split('\t', 1)
            require(mode == b'100644' and kind == b'blob' and PATH.fullmatch(name))
            files[name] = oid
        return commit, files

    def receive(self, db):
        db.executescript('''
            CREATE TABLE IF NOT EXISTS peer_blocks (
              peer TEXT, block INTEGER, object_id TEXT, PRIMARY KEY(peer,block));
            CREATE TABLE IF NOT EXISTS peer_stats (
              peer TEXT, block INTEGER, sequence INTEGER, bucket INTEGER, kind TEXT,
              payload TEXT, PRIMARY KEY(peer,block,sequence));
        ''')
        head, files = self.fetch(self.peer)
        if not head:
            return 'missing'
        known = dict(db.execute('SELECT block,object_id FROM peer_blocks WHERE peer=?', (self.peer,)))
        changed = 0
        with db:
            for name, oid in files.items():
                block = int(PATH.fullmatch(name)[1])
                if known.pop(block, None) == oid:
                    continue
                rows = decode(name, self.git('cat-file', 'blob', oid))
                db.execute('DELETE FROM peer_stats WHERE peer=? AND block=?', (self.peer, block))
                db.executemany('INSERT INTO peer_stats VALUES (?,?,?,?,?,?)',
                               ((self.peer, block, n, row['bucket'], row['kind'],
                                 json.dumps(row, separators=(',', ':'))) for n, row in enumerate(rows)))
                db.execute('INSERT OR REPLACE INTO peer_blocks VALUES (?,?,?)', (self.peer, block, oid))
                changed += 1
            for block in known:
                db.execute('DELETE FROM peer_stats WHERE peer=? AND block=?', (self.peer, block))
                db.execute('DELETE FROM peer_blocks WHERE peer=? AND block=?', (self.peer, block))
        return changed + len(known)

    def publish(self, db):
        # Rebuild all local aggregates so historical corrections reach old blocks.
        # No checkout, staging of local files, or inheritance from a source branch.
        previous, remote_files = self.fetch(self.side)
        files = export(db)
        require(remote_files.keys() <= files.keys())  # do not erase history on a fresh install
        objects = {}
        for name, data in files.items():
            decode(name, data)
            objects[name] = self.git('hash-object', '-w', '--stdin', data=data).decode().strip()
        if objects == remote_files:
            return 'unchanged'
        entries = ''.join(f'100644 blob {oid}\t{name[3:]}\n' for name, oid in sorted(objects.items()))
        folder = self.git('mktree', data=entries.encode()).strip()
        tree = self.git('mktree', data=b'040000 tree ' + folder + b'\tv1\n').decode().strip()
        parent = ['-p', previous] if previous else []
        commit = self.git('commit-tree', tree, *parent, '-m', MESSAGE).decode().strip()
        ref = 'refs/heads/data/' + self.side
        self.git('push', '--quiet', self.remote, commit + ':' + ref)
        self.git('update-ref', ref, commit)
        return 'published'


def preview(db):
    folder = HOME / 'preview'
    (folder / 'v1').mkdir(parents=True, exist_ok=True)
    files = export(db)
    n = 0
    for name, data in files.items():
        n += len(decode(name, data))
        dest = folder / name
        if not dest.exists() or dest.read_bytes() != data:
            staging = dest.with_suffix('.new')
            staging.write_bytes(data)
            staging.replace(dest)
    skipped = db.execute("""SELECT count(*) FROM quota_snapshots
        WHERE limit_id IS NOT 'codex' OR window_minutes IS NULL OR window_minutes<=0
        OR used_percent IS NULL OR used_percent NOT BETWEEN 0 AND 100""").fetchone()[0]
    print(json.dumps(dict(blocks=len(files), rows=n, bytes=sum(map(len, files.values())),
                          local_only_quota=skipped)))


def schedule(action, publish):
    job = DOMAIN + '/' + LABEL
    if launch('print', job, check=False).returncode == 0:
        launch('bootout', job)
    if action == 'uninstall':
        PLIST.unlink(missing_ok=True)
        return
    PLIST.parent.mkdir(exist_ok=True, parents=True)
    args = ['/usr/bin/python3', '-B', '-I', install_program('sync.py'), 'check']
    if publish:
        args.append('--publish')
    PLIST.write_bytes(plistlib.dumps(dict(Label=LABEL, ProgramArguments=args, StartInterval=7200,
        RunAtLoad=True, ProcessType='Background', Umask=0o077, StandardOutPath='/dev/null',
        StandardErrorPath='/dev/null', EnvironmentVariables={'PATH': '/opt/homebrew/bin:/usr/bin:/bin'})))
    launch('bootstrap', DOMAIN, str(PLIST))


def check(db, publish):
    status = {'checked_ms': now(), 'publish_enabled': publish}
    try:
        worker = Exchange(HOME / 'exchange')
        status['received'] = worker.receive(db)
        if publish:
            status['upload'] = worker.publish(db)
    except (ValueError, OSError, subprocess.SubprocessError, sqlite3.Error, zlib.error):
        status['error'] = 'exchange_failed'
    target = HOME / 'exchange-status.json'
    target.write_text(json.dumps(status))
    print(json.dumps(status))
    if 'error' in status:
        raise SystemExit(1)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('install', 'uninstall', 'check', 'preview', 'status'))
    parser.add_argument('--publish', action='store_true', help='explicitly enable public data uploads')
    args = parser.parse_args()
    if args.action in ('install', 'uninstall'):
        schedule(args.action, args.publish)
    elif args.action == 'status':
        path = HOME / 'exchange-status.json'
        print(path.read_text() if path.exists() else 'No check yet')
    else:
        with exclusive('exchange'), closing(sqlite3.connect(DB.as_uri() + '?mode=rw',
                                                           uri=True, timeout=30)) as db:
            if args.action == 'preview':
                preview(db)
            else:
                check(db, args.publish)


if __name__ == '__main__':
    main()
