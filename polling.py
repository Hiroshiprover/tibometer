"""Quota scheduling and local-only evidence. All scheduler intervals are milliseconds."""
from datetime import datetime
import json
import sqlite3
import subprocess

from mac_events import clocks, continuous_ms, sleep_between
from store import live_limits, now

PERIOD = 60_000
QUIET = 25_000
EXTRA_GAP = 300_000
BATCH = 15_000


class Cadence:
    def __init__(self, db):
        tick, wall = continuous_ms(), now()
        last, extra = db.execute("""SELECT max(started_ms),max(CASE WHEN extra THEN started_ms END)
            FROM local_polls WHERE outcome IN ('ok','timeout','unavailable','stale')""").fetchone()
        self.poll = tick + max(0, QUIET - max(0, wall - last)) if last else tick
        self.scan = tick
        self.eligible = max(self.poll, tick + EXTRA_GAP - max(0, wall - extra)) if extra else self.poll
        self.check = self.poll
        self.startup = True

    def wait(self, tick):
        due = min(self.poll, self.scan)
        ready = max(self.eligible, self.check)
        if tick < ready:
            due = min(due, ready)
        return max(0, due - tick), tick >= ready

    def decide(self, tick, slept, usage):
        if tick >= self.poll:
            if self.startup:
                return 'startup', False
            return ('resume' if slept else 'timer'), False
        if tick >= self.eligible and (slept or usage):
            return ('resume' if slept else 'usage'), True
        return None, False

    def finish(self, tick, extra, ok):
        self.startup = False
        self.poll = tick + PERIOD
        if extra:
            self.eligible = tick + EXTRA_GAP
        # After a failed read, only the next regular check may retry.
        self.eligible = max(self.eligible, tick + (QUIET if ok else PERIOD))


def poll(db, device, client, short):
    # A short opportunity should not trigger a new CLI bootstrap.
    if short and client.process is None:
        return 'cold', None, None
    timeout = 4 if short else 15
    start = clocks()
    try:
        result = client.read(timeout=timeout)
        end = clocks()
        if sleep_between(start, end) or end[0] - start[0] > timeout * 1000:
            return 'stale', None, None
        observed = now()
        count = live_limits(db, device, observed, result)
        return 'ok', observed, count
    except TimeoutError:
        # The stdio client filters responses by ID. A late response cannot
        # satisfy the next request and a timeout need not restart the CLI.
        if not short:
            client.close(immediate=True)
        return 'timeout', None, None
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError, OverflowError):
        client.close(immediate=short)
        return 'unavailable', None, None


def record(db, start, trigger, outcome, extra, slept, lid, files, usage, latest,
           duration, observed, windows, watcher):
    with db:
        db.execute('INSERT OR REPLACE INTO local_polls VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                   (start, trigger, outcome, int(extra), slept, lid, files, usage, latest,
                    duration, observed, windows, len(watcher.watches), watcher.failed))
        # Normally about 1,440 rows/day. No full history read on the hot path.
        db.execute('DELETE FROM local_polls WHERE started_ms < ?', (start - 30 * 86400000,))


def darkwake_summary(db, lines):
    """Correlate complete power-log intervals only. Never persist pmset output."""
    since = max(now() - 86400000,
                db.execute('SELECT min(started_ms) FROM local_polls').fetchone()[0] or now())
    start = None
    checked = hits = attempts = 0
    recent = []
    for line in lines:
        fields = line.split(None, 5)
        if len(fields) < 5 or fields[3] not in ('DarkWake', 'Wake', 'Sleep') or fields[4] == 'Requests':
            continue
        try:
            stamp = int(datetime.strptime(' '.join(fields[:3]), '%Y-%m-%d %H:%M:%S %z').timestamp()) * 1000
        except ValueError:
            continue
        if stamp < since:
            continue
        if start is not None and stamp > start:
            n, success = db.execute("""SELECT count(*),count(CASE WHEN observed_ms>=?
                AND observed_ms<? THEN 1 END) FROM local_polls
                WHERE started_ms>=? AND started_ms<? AND outcome IN
                ('ok','stale','timeout','unavailable')""", (start,stamp,start,stamp)).fetchone()
            checked += 1
            attempts += n
            hits += int(success > 0)
            recent.append(dict(started_ms=start, end_ms=stamp, attempts=n, successes=success))
        start = stamp if fields[3] == 'DarkWake' else None
    return dict(intervals=checked, attempts=attempts, intervals_with_read=hits,
                recent=recent[-5:])


def observations(db, darkwake=False):
    """Compact local report. Exact times allow comparison with pmset on demand."""
    db.row_factory = sqlite3.Row
    db.execute('BEGIN')
    since = now() - 86400000
    summary = db.execute('''SELECT trigger,outcome,extra,count(*) AS n,
        sum(lid_closed=1) AS closed,round(avg(duration_ms)) AS avg_ms
        FROM local_polls WHERE started_ms>=? GROUP BY 1,2,3 ORDER BY 1,2,3''', (since,))
    report = {'last_24h': [dict(row) for row in summary]}
    if darkwake:
        with subprocess.Popen(['/usr/bin/pmset', '-g', 'log'], text=True, errors='replace',
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            report['darkwake_24h'] = darkwake_summary(db, proc.stdout)
            if proc.wait():
                report['darkwake_24h'] = 'unavailable'
    for group, where in [('latest', '1'), ('after_sleep', 'sleep_ms>0'), ('extra', 'extra=1')]:
        rows = db.execute('SELECT * FROM local_polls WHERE ' + where +
                          ' ORDER BY started_ms DESC LIMIT 5')
        report[group] = [dict(row, local_time=datetime.fromtimestamp(
            row['started_ms']/1000).astimezone().isoformat(timespec='milliseconds')) for row in rows]
    print(json.dumps(report, indent=2))
