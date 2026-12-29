"""Single writer, atomic file checkpoints and local status."""
import argparse
import contextlib
import json
import os
import platform
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import events
import quota
import streams

VERSION = "1.0.0"


def now():
    return time.time_ns() // 1_000_000


def roots():
    homes = [Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"), Path.home() / ".codex"]
    homes.extend(Path(p) for p in os.getenv("TIBOMETER_EXTRA_HOMES", "").split(os.pathsep) if p)
    return list(dict.fromkeys(homes))


def connect(folder):
    db = sqlite3.connect(folder / "tibometer.sqlite", timeout=5)
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1):
        raise RuntimeError("unsupported schema")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA journal_size_limit=4194304")
    db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
    row = db.execute("SELECT device_id FROM collector_status").fetchone()
    device = row[0] if row else str(uuid.uuid4())
    with db:
        db.execute("""INSERT INTO collector_status(device_id,platform,collector_version)
            VALUES(?,?,?) ON CONFLICT(device_id) DO UPDATE SET collector_version=excluded.collector_version""",
            (device, platform.system().lower(), VERSION))
    return db, device


@contextlib.contextmanager
def exclusive(folder):
    with open(folder / "writer.lock", "a+b") as fp:
        fp.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def fingerprint(fp, offset):
    fp.seek(0)
    first = fp.read(min(512, offset))
    fp.seek(max(0, offset - 512))
    last = fp.read(min(512, offset))
    return events.identity(first.hex(), last.hex(), offset)


def ingest(db, device, path, force=False):
    key = events.digest(os.path.normcase(str(path.absolute())))
    row = db.execute("""SELECT mtime_ns,byte_offset,fingerprint,state,skipped
                        FROM checkpoints WHERE file_key=?""", (key,)).fetchone()
    stat = path.stat()
    if not force and row and (stat.st_mtime_ns, stat.st_size) == row[:2]:
        return 0, 0, row[4]
    compressed = path.suffix == ".zst"
    with streams.open_shared(path) as fp, db:
        stat = os.fstat(fp.fileno())
        start = skipped = 0
        sid = re.search(r"([0-9a-fA-F-]{36})\.jsonl", path.name)
        state = {"sid": events.digest(sid[1]) if sid else None}
        if (row and not compressed and not force and row[1] <= stat.st_size
                and fingerprint(fp, row[1]) == row[2] and row[1] < stat.st_size):
            start, state, skipped = row[1], json.loads(row[3]), row[4]
        fp.seek(start)
        offset = start
        for line in streams.compressed_lines(fp) if compressed else fp:
            if not line.endswith(b"\n") and not compressed:
                break  # a writer may have stopped in the middle of a UTF-8 sequence
            if not compressed:
                offset += len(line)
            try:
                events.consume(db, device, state, line)
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
                skipped += 1
        if compressed:
            offset = fp.tell()
        if os.fstat(fp.fileno()).st_size < offset:
            raise EOFError
        mark = fingerprint(fp, offset)
        db.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?,?,?,?)",
                   (key, stat.st_mtime_ns, offset, mark, json.dumps(state, separators=(",", ":")), skipped))
        return 1, offset - start, skipped


def paths(base):
    def onerror(error):
        raise error
    for root, _, names in os.walk(base, onerror=onerror):
        for name in names:
            if name.endswith((".jsonl", ".jsonl.zst")):
                yield Path(root) / name


def set_error(db, field, error):
    assert field in ("scan_error", "quota_error")
    db.execute(f"UPDATE runtime SET {field}=?", (error,))
    db.execute("""UPDATE collector_status SET last_error=(
        SELECT nullif(trim(coalesce(scan_error,'')||' '||coalesce(quota_error,'')), '') FROM runtime)""")


def scan(db, device, homes, force=False):
    start = now()
    files = size = bad = errors = seen = 0
    for home in homes:
        for name in ("sessions", "archived_sessions"):
            try:
                for path in paths(home / name):
                    seen += 1
                    try:
                        count, read, skipped = ingest(db, device, path, force)
                    except (OSError, EOFError, ValueError, ImportError):
                        errors += 1
                        continue
                    files += count
                    size += read
                    bad += skipped
            except FileNotFoundError:
                if name == "sessions":
                    errors += 1
            except OSError:
                errors += 1
    end = now()
    error = f"scan:unavailable={errors},malformed={bad}" if errors or bad or not seen else None
    with db:
        db.execute("UPDATE runtime SET scanned_files=?,read_bytes=?,scan_ms=?", (files, size, end-start))
        db.execute("""UPDATE collector_status SET last_scan_ms=?,
                      last_success_ms=CASE WHEN ? IS NULL THEN ? ELSE last_success_ms END""", (start, error, end))
        set_error(db, "scan_error", error)
    return {"seen": seen, "read": files, "bytes": size, "ms": end-start, "error": error}


def poll(db, device, client):
    try:
        result = client.read()
        ts = now()
        with db:
            if not events.snapshots(db, device, ts, "codex_app_server", result):
                raise ValueError
            db.execute("UPDATE collector_status SET last_quota_success_ms=?", (ts,))
            set_error(db, "quota_error", None)
    except Exception as exc:
        client.close()
        with db:
            set_error(db, "quota_error", "quota:" + type(exc).__name__)


def serve(db, device, folder):
    from exchange import enabled
    client = quota.Client()
    stop = folder / "stop.request"
    backfill = folder / "backfill.request"
    with db:
        db.execute("UPDATE runtime SET pid=?", (os.getpid(),))
    try:
        next_scan = next_quota = next_sync = 0
        job = None
        while not stop.exists():
            tick = time.monotonic()
            force = backfill.exists()
            if tick >= next_scan or force:
                scan(db, device, roots(), force)
                if force:
                    backfill.unlink(missing_ok=True)
                next_scan = tick + 15
            if tick >= next_quota and not stop.exists():
                poll(db, device, client)
                next_quota = tick + 60
            if job is not None and job.poll() is not None:
                if job.returncode:
                    next_sync = tick + 300
                job = None
            if tick >= next_sync and job is None and not stop.exists():
                next_sync = tick + 60
                if enabled(folder) and folder == Path(os.environ["LOCALAPPDATA"]) / "Tibometer":
                    try:
                        job = subprocess.Popen(
                            [sys.executable, "-B", str(Path(__file__).with_name("exchange.py")), "sync"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                        next_sync = tick + 7200
                    except OSError:
                        next_sync = tick + 300
            time.sleep(max(0.01, min(1, min(next_quota, next_scan) - time.monotonic())))
    finally:
        client.close()
        with db:
            db.execute("UPDATE runtime SET pid=NULL")
        stop.unlink(missing_ok=True)


def status(folder):
    path = folder / "tibometer.sqlite"
    if not path.is_file():
        return {"installed": False}
    with contextlib.closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        data = dict(db.execute("SELECT * FROM collector_status CROSS JOIN runtime").fetchone())
        for table in ("usage_events", "quota_snapshots"):
            data[table] = db.execute("SELECT count(*) FROM "+table).fetchone()[0]
        data["live"] = [dict(r) for r in db.execute("""SELECT timestamp_ms,limit_id,window_minutes,
          used_percent,resets_at_ms,plan_type,credits_balance FROM quota_snapshots
          WHERE source='codex_app_server' AND timestamp_ms=(SELECT last_quota_success_ms FROM collector_status)""")]
        return data


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["serve", "status", "scan", "backfill"])
    parser.add_argument("--data", type=Path, default=Path(os.environ.get("LOCALAPPDATA", ".")) / "Tibometer")
    args = parser.parse_args()
    folder = args.data.resolve()
    if args.action == "status":
        print(json.dumps(status(folder), indent=2))
        return 0
    folder.mkdir(exist_ok=True, parents=True)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(exclusive(folder))
        except OSError:
            if args.action == "backfill":
                request = folder / "backfill.request"
                request.touch()
                for _ in range(120):
                    if not request.exists():
                        result = status(folder)
                        print(json.dumps(result, indent=2))
                        return int(bool(result["scan_error"]))
                    time.sleep(1)
            if args.action != "serve":
                print("writer busy")
            return 2
        db, device = connect(folder)
        stack.callback(db.close)
        if args.action == "serve":
            serve(db, device, folder)
        else:
            result = scan(db, device, roots(), args.action == "backfill")
            print(json.dumps(result))
            return int(bool(result["error"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
