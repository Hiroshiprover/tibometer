"""TIB-EXPORT-1. The only path from local measurements to public bytes."""
import gzip
import io
import json
import math
import re
import zlib
from collections import defaultdict

PER_BUCKET = 300_000
PER_DAY = 288
MODELS = frozenset(("unknown", "codex-auto-review", "gpt-5.6-sol", "gpt-6-sol",
                    "gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol",
                    "gpt-6.1-terra", "gpt-6-luna",
                    "gpt-6.3-astra"))
TIERS = frozenset(("unknown", "default", "priority"))
EFFORTS = frozenset(("unknown", "none", "minimal", "low", "medium", "high",
                     "xhigh", "max", "ultra", "persistent"))
LABELS = (MODELS, TIERS, EFFORTS)
COUNTS = ("input", "cached", "cache_write", "output", "reasoning")
USAGE = ("v", "kind", "bucket", "model", "tier", "effort", "review", "requests", *COUNTS)
QUOTA = ("v", "kind", "bucket", "window_minutes", "used_percent", "reset_bucket")
FILE = re.compile(r"v1/(0|[1-9][0-9]{0,7})\.jsonl\.gz")
MAX_BYTES = 16 << 20


def require(ok):
    if not ok:
        raise ValueError("invalid TIB-EXPORT-1 data")


def uint(n):
    return type(n) is int and 0 <= n < 2**63


def valid(row, block):
    require(type(row) is dict and uint(row.get("v")) and row["v"] == 1)
    require(uint(row.get("bucket")) and row["bucket"] // PER_DAY == block)
    if row.get("kind") == "usage":
        require(row.keys() == set(USAGE))
        for name, allowed in zip(("model", "tier", "effort"), LABELS):
            require(type(row[name]) is str and row[name] in allowed)
        require(type(row["review"]) is bool and uint(row["requests"]) and row["requests"] > 0)
        for key in COUNTS:
            require(row[key] is None or uint(row[key]))
        for part, whole in (("cached", "input"), ("reasoning", "output")):
            if row[part] is not None and row[whole] is not None:
                require(row[part] <= row[whole])
        return {key: row[key] for key in USAGE}
    require(row.get("kind") == "quota" and row.keys() == set(QUOTA))
    require(uint(row["window_minutes"]) and row["window_minutes"] > 0)
    value = row["used_percent"]
    require(type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100)
    require(row["reset_bucket"] is None or uint(row["reset_bucket"]))
    return {key: row[key] for key in QUOTA}


def aggregate(db):
    groups = {}
    for ts, model, tier, effort, review, *counts in db.execute("""
        SELECT timestamp_ms,model,service_tier,reasoning_effort,is_auto_review,
        input_tokens,cached_input_tokens,cache_write_input_tokens,output_tokens,
        reasoning_output_tokens FROM usage_events"""):
        require(uint(ts) and uint(review) and review in (0, 1))
        labels = tuple(v if v in allowed else "unknown"
                       for v, allowed in zip((model, tier, effort), LABELS))
        key = (ts // PER_BUCKET, *labels, bool(review))
        totals = groups.setdefault(key, [0] * (1 + len(COUNTS)))
        totals[0] += 1
        for i, n in enumerate(counts, 1):
            require(n is None or uint(n))
            totals[i] = None if n is None or totals[i] is None else totals[i] + n
    for key in sorted(groups):
        yield dict(zip(USAGE, (1, "usage", *key, *groups[key])))


def observations(db):
    # Last observation in each window/bucket/reset segment.
    previous = {}
    for ts, window, used, reset in db.execute("""
          SELECT timestamp_ms,window_minutes,used_percent,resets_at_ms
          FROM quota_snapshots WHERE limit_id='codex' AND used_percent IS NOT NULL
          AND window_minutes IS NOT NULL ORDER BY timestamp_ms,source='codex_app_server',snapshot_id"""):
        if not (uint(ts) and uint(window) and window and type(used) in (float, int)
                and 0 <= used <= 100 and (reset is None or uint(reset))):
            continue
        percent = int(used) if int(used) == used else used
        row = dict(zip(QUOTA, (1, "quota", ts // PER_BUCKET, window, percent,
                               None if reset is None else reset // PER_BUCKET)))
        prev = previous.get(window)
        if prev:
            old, old_ts, boundary = prev
            advanced = boundary is None or reset is None or reset > boundary
            crossed = boundary is not None and old_ts < boundary <= ts
            if old["bucket"] != row["bucket"] or (advanced and (crossed or used < old["used_percent"])):
                yield old
        previous[window] = row, ts, reset
    for row, _, _ in previous.values():
        yield row


def order(r):
    return (r["bucket"], r["kind"] == "quota", r.get("window_minutes", 0),
            r.get("model"), r.get("tier"), r.get("effort"), r.get("review"))


def encode(rows, block):
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", compresslevel=9, fileobj=out, mtime=0) as stream:
        for row in rows:
            line = json.dumps(valid(row, block), separators=(",", ":"), allow_nan=False)
            stream.write(line.encode("utf-8") + b"\n")
    return out.getvalue()


def build(db):
    blocks = defaultdict(list)
    for series in (aggregate, observations):
        for row in series(db):
            blocks[row["bucket"] // PER_DAY].append(row)
    result = {}
    for block, rows in sorted(blocks.items()):
        # Python's stable sort preserves observation order within a reset.
        rows.sort(key=order)
        result[f"v1/{block}.jsonl.gz"] = encode(rows, block)
    return result


def unique(items):
    obj = dict(items)
    require(len(obj) == len(items))
    return obj


def decode(path, data):
    match = FILE.fullmatch(path)
    require(match and 0 < len(data) <= MAX_BYTES)
    require(data[:8] == b"\x1f\x8b\x08\0\0\0\0\0")
    block = int(match[1])
    inflater = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    plain = inflater.decompress(data, MAX_BYTES + 1)
    require(0 < len(plain) <= MAX_BYTES and inflater.eof and not inflater.unused_data)
    require(plain.endswith(b"\n") and b"\r" not in plain)
    rows = [valid(json.loads(line, object_pairs_hook=unique), block)
            for line in plain.decode("utf-8").splitlines()]
    for a, b in zip(rows, rows[1:]):
        require(order(a) < order(b) or (b["kind"] == "quota" and order(a) == order(b)))
    return rows
