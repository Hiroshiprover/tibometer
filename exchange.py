"""TIB-EXPORT-1. The only projection from private SQLite rows to public bytes."""
from collections import defaultdict
import gzip
import io
import json
import math
import re

STEP = 300_000
MODELS = frozenset('''codex-auto-review gpt-5.6-sol gpt-6-sol gpt-6-luna gpt-6-astra
                     gpt-6.1-sol gpt-6.1-terra gpt-6.2-sol gpt-6.2-astra gpt-6.3-astra'''.split())
TIERS = {'default', 'priority'}
EFFORTS = set('none minimal low medium high xhigh max ultra persistent'.split())
COUNTS = ('input', 'cached', 'cache_write', 'output', 'reasoning')
USAGE = ('v', 'kind', 'bucket', 'model', 'tier', 'effort', 'review', 'requests', *COUNTS)
QUOTA = ('v', 'kind', 'bucket', 'window_minutes', 'used_percent', 'reset_bucket')
PATH = re.compile(r'v1/(0|[1-9][0-9]*)\.jsonl\.gz')


def require(ok):
    if not ok:
        raise ValueError('invalid TIB-EXPORT-1 data')


def unsigned(n):
    return type(n) is int and 0 <= n < 2**63


def percent(n):
    return type(n) in (int, float) and 0 <= n <= 100 and math.isfinite(n)


def sort_key(row):
    if row['kind'] == 'usage':
        return (row['bucket'], 0, row['model'], row['tier'], row['effort'], row['review'])
    return (row['bucket'], 1, row['window_minutes'])


def validate(row, block):
    require(type(row) is dict and type(row.get('v')) is int and row['v'] == 1)
    require(unsigned(row.get('bucket')) and row['bucket'] // 288 == block)
    if row.get('kind') == 'usage':
        require(set(row) == set(USAGE))
        for key, allowed in zip(('model', 'tier', 'effort'), (MODELS, TIERS, EFFORTS)):
            require(type(row[key]) is str and (row[key] == 'unknown' or row[key] in allowed))
        require(type(row['review']) is bool and unsigned(row['requests']) and row['requests'] > 0)
        require(all(row[key] is None or unsigned(row[key]) for key in COUNTS))
        for a, b in (('cached', 'input'), ('reasoning', 'output')):
            require(row[a] is None or row[b] is None or row[a] <= row[b])
    else:
        require(row.get('kind') == 'quota' and set(row) == set(QUOTA))
        require(unsigned(row['window_minutes']) and row['window_minutes'] > 0)
        require(percent(row['used_percent']))
        require(row['reset_bucket'] is None or unsigned(row['reset_bucket']))


def usage_rows(db):
    groups = {}
    for ts, model, tier, effort, review, *counts in db.execute('''
            SELECT timestamp_ms,model,service_tier,reasoning_effort,is_auto_review,
                   input_tokens,cached_input_tokens,cache_write_input_tokens,
                   output_tokens,reasoning_output_tokens FROM usage_events'''):
        require(unsigned(ts) and unsigned(review) and review in (0, 1))
        category = tuple(value if value in allowed else 'unknown' for value, allowed in
                         zip((model, tier, effort), (MODELS, TIERS, EFFORTS)))
        key = (ts // STEP, *category, bool(review))
        if key not in groups:
            groups[key] = [0] * 6
        sums = groups[key]
        sums[0] += 1
        for i, value in enumerate(counts, 1):
            require(value is None or unsigned(value))
            sums[i] = None if value is None or sums[i] is None else sums[i] + value
    for key, sums in groups.items():
        yield dict(zip(USAGE, (1, 'usage', *key, *sums)))


def quota_rows(db):
    previous = None
    for ts, minutes, used, reset in db.execute('''
            SELECT timestamp_ms,window_minutes,used_percent,resets_at_ms FROM quota_snapshots
            WHERE limit_id='codex' ORDER BY window_minutes,timestamp_ms,
                (source='codex_app_server'),snapshot_id'''):
        if not (unsigned(ts) and unsigned(minutes) and minutes and percent(used)):
            continue
        require(reset is None or unsigned(reset))
        if previous:
            t, m, p, r = previous
            different = (m, t // STEP) != (minutes, ts // STEP)
            expired = r is not None and t < r <= ts and (reset is None or reset > r)
            dropped = used < p and (r is None or reset is None or reset > r)
            if different or expired or dropped:
                yield quota_row(*previous)
        previous = (ts, minutes, used, reset)
    if previous:
        yield quota_row(*previous)


def quota_row(ts, minutes, used, reset):
    value = int(used) if int(used) == used else used
    return dict(zip(QUOTA, (1, 'quota', ts // STEP, minutes, value,
                            reset // STEP if reset is not None else None)))


def encode(block, rows):
    require(unsigned(block) and rows)
    buffer = io.BytesIO()
    with gzip.GzipFile(filename='', mode='wb', fileobj=buffer, compresslevel=9, mtime=0) as out:
        for row in sorted(rows, key=sort_key):
            validate(row, block)
            keys = USAGE if row['kind'] == 'usage' else QUOTA
            line = json.dumps({k: row[k] for k in keys}, separators=(',', ':'), allow_nan=False)
            out.write(line.encode('utf-8') + b'\n')
    return buffer.getvalue()


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def decode(name, data):
    match = PATH.fullmatch(name)
    require(match and data[:8] == b'\x1f\x8b\x08\0\0\0\0\0')
    block = int(match[1])
    import zlib
    stream = zlib.decompressobj(31)
    payload = stream.decompress(data, 32 * 1024 * 1024)
    require(stream.eof and not stream.unused_data and payload.endswith(b'\n'))
    rows, last = [], None
    for line in payload[:-1].split(b'\n'):
        row = json.loads(line.decode('utf-8'), object_pairs_hook=unique)
        validate(row, block)
        key = sort_key(row)
        require(last is None or last < key or (last == key and row['kind'] == 'quota'))
        rows.append(row)
        last = key
    return rows


def export(db):
    grouped = defaultdict(list)
    db.execute('BEGIN')
    try:
        for generate in (usage_rows, quota_rows):
            for row in generate(db):
                grouped[row['bucket'] // 288].append(row)
    finally:
        db.rollback()
    return {f'v1/{block}.jsonl.gz': encode(block, rows) for block, rows in sorted(grouped.items())}
