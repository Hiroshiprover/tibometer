"""Tibometer v1. Only normalized measurements and opaque identifiers cross this boundary."""
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
import uuid

VERSION = '1.1.0'
HOME = Path.home() / 'Library/Application Support/Tibometer'
DB = HOME / 'tibometer.sqlite3'
TOKENS = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens',
          'output_tokens', 'reasoning_output_tokens', 'total_tokens')


def now():
    return time.time_ns() // 1_000_000


def digest(value):
    if isinstance(value, str) and value:
        return hashlib.sha256(value.encode('utf-8')).hexdigest()
    return None


def identity(*fields):
    return digest(json.dumps(fields, ensure_ascii=False, separators=(',', ':'), allow_nan=False))


def label(value):
    if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}', value):
        return value
    return None


def integer(value):
    if type(value) is int and 0 <= value < 2**63:
        return value
    return None


def number(value):
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        try:
            result = float(value)
            if math.isfinite(result):
                return result
        except (ValueError, OverflowError):
            pass
    return None


def database(path=DB):
    db = sqlite3.connect(path, timeout=30)
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version not in (0, 1):
        raise ValueError('unsupported schema')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=FULL')
    db.executescript(Path(__file__).with_name('schema.sql').read_text())
    row = db.execute('SELECT device_id FROM collector_status').fetchone()
    device = row[0] if row else str(uuid.uuid4())
    with db:
        db.execute('''INSERT INTO collector_status(device_id,platform,collector_version)
                   VALUES (?, 'macos', ?) ON CONFLICT(device_id) DO UPDATE SET
                   collector_version=excluded.collector_version
                   WHERE collector_version <> excluded.collector_version''', (device, VERSION))
    return db, device


def snapshots(db, device, timestamp, source, bucket, key=None):
    """Flatten both snake_case rollouts and camelCase app-server buckets."""
    if not isinstance(bucket, dict):
        return 0
    limit = label(bucket.get('limit_id') or bucket.get('limitId') or key)
    plan = label(bucket.get('plan_type') or bucket.get('planType'))
    balance = number((bucket.get('credits') or {}).get('balance'))
    windows = [bucket[k] for k in ('primary', 'secondary') if isinstance(bucket.get(k), dict)]
    if not windows and balance is not None:
        windows = [{}]
    count = 0
    for window in windows:
        minutes = integer(window.get('window_minutes', window.get('windowDurationMins')))
        percent = number(window.get('used_percent', window.get('usedPercent')))
        resets = integer(window.get('resets_at', window.get('resetsAt')))
        if resets is not None:
            resets = integer(resets * 1000)
        if percent is None and balance is None and resets is None:
            continue
        values = (timestamp, source, limit, minutes, percent, resets, plan, balance)
        quality = 'partial' if None in (limit, minutes, percent, resets) else 'exact'
        db.execute('''INSERT INTO quota_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?)
                      ON CONFLICT(snapshot_id) DO NOTHING''',
                   (identity('quota-v1', *values), device, *values, quality))
        count += 1
    return count


def live_limits(db, device, timestamp, result):
    buckets = result.get('rateLimitsByLimitId') or {}
    default = result.get('rateLimits') or {}
    if default and default.get('limitId') not in buckets and default not in buckets.values():
        buckets = {**buckets, None: default}
    with db:
        count = sum(snapshots(db, device, timestamp, 'codex_app_server', value, key)
                    for key, value in buckets.items())
        if not count:
            raise ValueError('missing quota')
        db.execute('UPDATE collector_status SET last_quota_success_ms=? WHERE device_id=?',
                   (timestamp, device))
    return count
