#!/usr/bin/python3 -B
"""macOS user collector and launchd control."""
import argparse
from contextlib import contextmanager, closing
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import plistlib
import signal
import sqlite3
import subprocess
import sys
import threading
import time

if sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from scan import CODEX, scan, scan_changes
from store import DB, HOME, database, now

LABEL = 'local.tibometer.collector'
PLIST = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
DOMAIN = 'gui/' + str(os.getuid())
JOB = DOMAIN + '/' + LABEL
RUNTIME = HOME / 'runtime'


def install_program(script):
    """A source branch switch must not remove either launchd entry point."""
    RUNTIME.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ('store.py', 'schema.sql', 'scan.py', 'rollout.py', 'quota.py',
                 'tibometer.py', 'exchange.py', 'sync.py', 'mac_events.py', 'polling.py'):
        target = RUNTIME / name
        content = Path(__file__).with_name(name).read_bytes()
        staging = target.with_suffix('.new')
        staging.write_bytes(content)
        staging.replace(target)
    return str(RUNTIME / script)


@contextmanager
def exclusive(name, wait=False):
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (HOME / (name + '.lock')).open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            if name == 'scan':
                raise
            raise SystemExit('Tibometer is already running this operation.')
        yield


def scan_error(result):
    if result['errors']:
        return 'scan_unavailable'
    if result['invalid_lines']:
        return 'invalid_lines'
    return None


def set_error(db, device, *errors):
    with db:
        db.execute('UPDATE collector_status SET last_error=? WHERE device_id=?',
                   (','.join(e for e in errors if e) or None, device))


def backfill(replay):
    with exclusive('scan', wait=True):
        db, device = database()
        with closing(db):
            result = scan(db, device, replay=replay)
            old = db.execute('SELECT last_error FROM collector_status').fetchone()[0] or ''
            set_error(db, device, scan_error(result), 'quota_unavailable' if 'quota_' in old else None)
            print(json.dumps(result))
            if scan_error(result):
                raise SystemExit(1)


def serve():
    from quota import Client
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with exclusive('service'), Client() as client:
        with exclusive('scan', wait=True):
            db, device = database()
        with closing(db):
            collect(db, device, client, stop)


def collect(db, device, client, stop):
    from mac_events import Events, clocks, continuous_ms, lid_reader, sleep_between
    from polling import BATCH, PERIOD, Cadence, poll, record

    schedule = Cadence(db)
    read_lid = lid_reader()
    previous = clocks()
    paths = []
    log_error = quota_error = None
    with Events() as events:
        while not stop.is_set():
            clock = clocks()
            tick = clock[0]
            slept = sleep_between(previous, clock)
            previous = clock
            usage, latest = 0, None
            outcome = 'limited'
            if paths and tick >= schedule.eligible and tick < schedule.poll:
                schedule.check = tick + BATCH
                try:
                    with exclusive('scan'):
                        usage, latest = scan_changes(db, device, paths)
                    outcome = 'no_usage'
                except BlockingIOError:
                    outcome = 'busy'
            reason, extra = schedule.decide(tick, slept, usage)
            if reason or slept or paths:
                lid = read_lid()
                start = now()
                begin = continuous_ms()
                observed = windows = None
                if reason:
                    outcome, observed, windows = poll(db, device, client,
                        short=bool(lid or extra or slept))
                    schedule.finish(begin, extra, outcome == 'ok')
                    quota_error = None if outcome == 'ok' else 'quota_unavailable'
                record(db, start, reason or ('resume' if slept else 'log'), outcome,
                       extra, slept, lid, len(paths), usage, latest, continuous_ms() - begin,
                       observed, windows, events)
            scanned = tick >= schedule.scan and not stop.is_set()
            if scanned:
                schedule.scan = tick + PERIOD
                recent = []
                with exclusive('scan', wait=True):
                    log_error = scan_error(scan(db, device, recent=recent))
                events.refresh(CODEX, recent)
            if reason or scanned:
                set_error(db, device, log_error, quota_error)
            if stop.is_set():
                break
            delay, watch = schedule.wait(continuous_ms())
            try:
                paths = events.wait(delay, watch)
            except OSError:
                # Keep ordinary collection if the OS rejects the timer filter.
                events.failed += 1
                stop.wait(max(0, min(schedule.poll, schedule.scan) - continuous_ms()) / 1000)
                paths = []


def launch(*args, check=True):
    return subprocess.run(['/bin/launchctl', *args], text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=check)


def job_status():
    info = launch('print', JOB, check=False)
    if info.returncode:
        return {'state': 'unloaded'}
    fields = {}
    for line in info.stdout.splitlines():
        k, _, v = line.strip().partition(' = ')
        if k in ('state', 'pid', 'runs', 'last exit code'):
            fields.setdefault(k, v)
    return fields


def status():
    result = {'launchd': job_status()}
    if DB.exists():
        with closing(sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            result['collector'] = dict(db.execute('SELECT * FROM collector_status').fetchone())
            for key in ('last_scan_ms', 'last_success_ms', 'last_quota_success_ms'):
                v = result['collector'].get(key)
                if v is not None:
                    result['collector'][key[:-3]] = datetime.fromtimestamp(v / 1000).astimezone().isoformat()
            for name in ('usage_events', 'quota_snapshots', 'local_files'):
                result[name] = db.execute('SELECT count(*) FROM ' + name).fetchone()[0]
            result['latest_quota'] = [dict(r) for r in db.execute('''SELECT timestamp_ms,source,
               limit_id,window_minutes,used_percent,resets_at_ms,plan_type,credits_balance
               FROM quota_snapshots WHERE timestamp_ms=(SELECT max(timestamp_ms) FROM quota_snapshots
               WHERE source='codex_app_server')''')]
    print(json.dumps(result, indent=2))


def stop_service():
    if job_status().get('state') != 'unloaded':
        launch('bootout', JOB)
        for _ in range(150):
            if job_status().get('state') == 'unloaded':
                return
            time.sleep(0.1)
        raise SystemExit('launchd stop timed out')


def manage(action):
    if action in ('stop', 'uninstall', 'install'):
        stop_service()
    if action == 'uninstall':
        PLIST.unlink(missing_ok=True)
    if action == 'install':
        PLIST.parent.mkdir(exist_ok=True, parents=True)
        config = dict(Label=LABEL, ProgramArguments=['/usr/bin/python3', '-B', '-I',
                      install_program('tibometer.py'), 'serve'], RunAtLoad=True,
                      KeepAlive=True, ProcessType='Background', ThrottleInterval=15,
                      StandardOutPath='/dev/null', StandardErrorPath='/dev/null', Umask=0o077)
        staging = PLIST.with_suffix('.plist.new')
        staging.write_bytes(plistlib.dumps(config))
        os.replace(staging, PLIST)
    if action in ('install', 'start'):
        if not PLIST.is_file():
            raise SystemExit('Run install first.')
        if job_status().get('state') == 'unloaded':
            launch('bootstrap', DOMAIN, str(PLIST))
        elif job_status().get('state') != 'running':
            launch('kickstart', JOB)
    print(json.dumps(job_status()))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['install', 'start', 'stop', 'uninstall', 'status',
                                          'backfill', 'serve', 'observations'])
    parser.add_argument('--replay', action='store_true', help='reprocess all logs for backfill')
    parser.add_argument('--darkwake', action='store_true', help='match observations to local pmset intervals')
    args = parser.parse_args()
    if args.action == 'backfill':
        backfill(args.replay)
    elif args.action == 'serve':
        serve()
    elif args.action == 'status':
        status()
    elif args.action == 'observations':
        from polling import observations
        with closing(sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True)) as db:
            observations(db, args.darkwake)
    else:
        manage(args.action)


if __name__ == '__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit('launchctl failed: ' + str(error.returncode))
