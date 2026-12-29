"""One transaction per changed rollout, including its parser checkpoint."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

from rollout import consume, relevant
from store import digest, now

CODEX = Path.home() / '.codex'
ZSTD = next((p for p in ('/opt/homebrew/bin/zstd', '/usr/local/bin/zstd', shutil.which('zstd'))
             if p and os.access(p, os.X_OK)), None)


@contextmanager
def decompressed(raw):
    if not ZSTD:
        raise FileNotFoundError('zstd')
    with subprocess.Popen([ZSTD, '-qdc'], stdin=raw, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        try:
            yield proc.stdout
        finally:
            proc.stdout.close()
        if proc.wait():
            raise OSError('zstd')


def anchor(file, offset):
    """Catch truncate-and-regrow between scans without hashing the whole prefix."""
    file.seek(0)
    head = file.read(min(512, offset))
    file.seek(max(0, offset - 1024))
    return hashlib.sha256(head + file.read(min(offset, 1024))).hexdigest()


def read_lines(db, device, stream, state, limit=None):
    size = 0
    chunk = 256 * 1024
    while limit is None or size < limit:
        line = stream.readline(chunk if limit is None else min(chunk, limit - size))
        if not line:
            break
        length = len(line)
        if length == chunk and not line.endswith(b'\n'):
            # Discard long tool results and image payloads in bounded pieces.
            keep = relevant(line)
            parts = [line] if keep else []
            while not line.endswith(b'\n'):
                line = stream.readline(chunk if limit is None else min(chunk, limit-size-length))
                if not line:
                    break
                length += len(line)
                if keep:
                    parts.append(line)
            if not keep:
                if limit is not None and not line.endswith(b'\n'):
                    break
                size += length
                continue
            line = b''.join(parts)
            del parts
        if limit is not None and not line.endswith(b'\n'):
            break
        size += length
        if line in (b'\n', b'\r\n'):
            continue
        try:
            consume(db, device, state, line)
        except (ValueError, TypeError, AttributeError, OverflowError, KeyError):
            state['invalid'] = state.get('invalid', 0) + 1
    return size


def ingest(db, device, path, key, stat, checkpoint, append_only=False):
    packed = path.name.endswith('.zst')
    state, offset, signature = {}, 0, None
    with path.open('rb') as raw:
        if os.fstat(raw.fileno()).st_ino != stat.st_ino:
            raise OSError('rotated')
        if packed:
            with decompressed(raw) as reader:
                processed = read_lines(db, device, reader, state)
            offset = stat.st_size
        else:
            if checkpoint:
                _, _, _, pos, old, cursor = checkpoint
                if 0 < pos <= stat.st_size and old == anchor(raw, pos):
                    state, offset = json.loads(cursor), pos
                elif pos and append_only:
                    raise OSError('changed prefix')
            raw.seek(offset)
            processed = read_lines(db, device, raw, state, stat.st_size - offset)
            offset += processed
            signature = anchor(raw, offset)
        end = os.fstat(raw.fileno())
        if end.st_size < stat.st_size or (end.st_mtime_ns != stat.st_mtime_ns
                                        and (packed or end.st_size == stat.st_size)):
            raise OSError('changed')
    db.execute('INSERT OR REPLACE INTO local_files VALUES (?,?,?,?,?,?,?)',
               (key, stat.st_ino, stat.st_size, stat.st_mtime_ns, offset, signature,
                json.dumps(state, separators=(',', ':'))))
    return processed


def scan_changes(db, device, paths, root=CODEX):
    """Fast path for live appends. Rotation and backfill stay on the normal scan."""
    cutoff = now() - 60_000
    budget = 2 * 1024 * 1024
    before = db.execute('SELECT coalesce(max(rowid),0) FROM usage_events').fetchone()[0]
    candidates = set()
    for path in paths:
        if path.is_symlink():
            continue
        if path.is_dir():
            candidates.update(path.glob('*.jsonl'))
        else:
            candidates.add(path)
    for path in candidates:
        try:
            if path.is_symlink() or not path.name.endswith('.jsonl'):
                continue
            info = path.stat()
            if info.st_mtime_ns // 1_000_000 < cutoff:
                continue
            key = digest(str(path.relative_to(root)))
            checkpoint = db.execute('''SELECT inode,size,modified_ns,offset,anchor,cursor_json
                                       FROM local_files WHERE file_key=?''', (key,)).fetchone()
            if checkpoint and (info.st_ino != checkpoint[0] or info.st_size <= checkpoint[1]):
                continue
            offset = checkpoint[3] if checkpoint else 0
            if info.st_size - offset > budget:
                continue
            with db:
                budget -= ingest(db, device, path, key, info, checkpoint, append_only=True)
        except OSError:
            # The ordinary scan discovers replacement files and retries errors.
            continue
    return db.execute('''SELECT count(*),max(timestamp_ms) FROM usage_events
        WHERE rowid>? AND is_auto_review=0 AND timestamp_ms BETWEEN ? AND ?''',
                      (before, cutoff, now())).fetchone()


def scan(db, device, root=CODEX, replay=False, recent=None):
    files = {r[0]: r[1:] for r in db.execute('SELECT * FROM local_files')} if not replay else {}
    stats = dict(files=0, changed=0, bytes=0, errors=0)
    start = now()
    def failed(_):
        stats['errors'] += 1

    for name in ('sessions', 'archived_sessions'):
        branch = root / name
        if name == 'archived_sessions' and not branch.exists():
            continue
        for directory, _, names in os.walk(branch, onerror=failed):
            for filename in names:
                if not filename.endswith(('.jsonl', '.jsonl.zst')):
                    continue
                path = Path(directory) / filename
                if path.is_symlink():
                    continue
                stats['files'] += 1
                key = digest(str(path.relative_to(root)))
                checkpoint = files.get(key)
                try:
                    info = path.stat()
                    if recent is not None and name == 'sessions' and filename.endswith('.jsonl'):
                        recent.append((info.st_mtime_ns, path, info.st_ino))
                    if checkpoint and checkpoint[:3] == (info.st_ino, info.st_size, info.st_mtime_ns):
                        continue
                    with db:
                        size = ingest(db, device, path, key, info, checkpoint)
                    stats['bytes'] += size
                    stats['changed'] += 1
                except OSError as error:
                    failed(error)
    stats['invalid_lines'] = db.execute(
        "SELECT coalesce(sum(json_extract(cursor_json,'$.invalid')),0) FROM local_files").fetchone()[0]
    with db:
        db.execute('''UPDATE collector_status SET last_scan_ms=?,
            last_success_ms=coalesce(?,last_success_ms) WHERE device_id=?''',
                   (start, None if stats['errors'] else now(), device))
    return stats
