"""Local preview and explicitly opted-in data exchange. No source checkout involved."""
import argparse
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import collector
from export_v1 import FILE, MAX_BYTES, build, decode, require

REMOTE = "https://github.com/Hiroshiprover/tibometer.git"
OWN = "refs/heads/data/windows"
PEER = "refs/heads/data/mac"
SUBJECT = "Update aggregate blocks"


def git_binary():
    if os.name == "nt":
        path = Path(sys.executable).parents[1] / "native/git/cmd/git.exe"
        if path.is_file():
            return str(path)
    return shutil.which("git") or "git"


class Store:
    """Dedicated object store. No checkout, filters or inherited index."""
    def __init__(self, path, remote):
        self.path, self.remote = path, str(remote)
        path.mkdir(parents=True, exist_ok=True)
        if not (path / ".git").exists():
            self.git("init", "-q", "-b", "data/windows")

    def git(self, *args, data=None):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", TZ="UTC",
                   GIT_AUTHOR_NAME="Tibometer", GIT_COMMITTER_NAME="Tibometer",
                   GIT_AUTHOR_EMAIL="", GIT_COMMITTER_EMAIL="")
        result = subprocess.run(
            [git_binary(), "-c", "core.autocrlf=false", "-c", "push.followTags=false", *args],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=self.path, env=env, timeout=90, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return result.stdout

    def heads(self):
        refs = self.git("ls-remote", "--heads", self.remote, "refs/heads/main", OWN, PEER)
        return {ref: sha for sha, ref in (line.split() for line in refs.decode().splitlines())}

    def fetch(self, ref, sha):
        if not sha:
            return {}
        self.git("fetch", "-q", "--no-tags", "--no-write-fetch-head", self.remote, ref)
        blobs = {}
        for entry in self.git("ls-tree", "-rz", sha).split(b"\0"):
            if not entry:
                continue
            info, path = entry.decode().split("\t", 1)
            mode, kind, oid = info.split()
            require(mode == "100644" and kind == "blob" and FILE.fullmatch(path))
            blobs[path] = oid
        return blobs

    def read(self, oid):
        require(int(self.git("cat-file", "-s", oid)) <= MAX_BYTES)
        return self.git("cat-file", "blob", oid)

    def publish(self, files, old, parent):
        require(old.keys() <= files.keys())  # refuse to silently drop earlier days
        if not files:
            return False
        entries = []
        changed = False
        for path, content in sorted(files.items()):
            decode(path, content)
            oid = self.git("hash-object", "-w", "--stdin", data=content).decode().strip()
            changed |= old.get(path) != oid
            entries.append(f"100644 blob {oid}\t{path[3:]}\n")
        if not changed:
            return False
        day_tree = self.git("mktree", data="".join(entries).encode()).strip()
        tree = self.git("mktree", data=b"040000 tree "+day_tree+b"\tv1\n").decode().strip()
        args = ["-p", parent] if parent else []
        commit = self.git("commit-tree", tree, *args, "-m", SUBJECT).decode().strip()
        self.git("update-ref", OWN, commit)
        self.git("push", "--no-follow-tags", self.remote, f"{commit}:{OWN}")
        return True


def import_peer(db, store, files):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS peer_blocks (
            block INTEGER PRIMARY KEY, blob TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS peer_stats (
            block INTEGER NOT NULL, position INTEGER NOT NULL, bucket INTEGER NOT NULL,
            kind TEXT NOT NULL, row_json TEXT NOT NULL, PRIMARY KEY(block,position))""")
        old = dict(db.execute("SELECT block,blob FROM peer_blocks"))
        incoming = {int(FILE.fullmatch(path)[1]): (path, oid) for path, oid in files.items()}
        for block in old.keys() - incoming.keys():
            db.execute("DELETE FROM peer_stats WHERE block=?", (block,))
            db.execute("DELETE FROM peer_blocks WHERE block=?", (block,))
        for block, (path, oid) in incoming.items():
            if old.get(block) == oid:
                continue
            rows = decode(path, store.read(oid))
            db.execute("DELETE FROM peer_stats WHERE block=?", (block,))
            db.executemany("INSERT INTO peer_stats VALUES(?,?,?,?,?)",
                           ((block, i, r["bucket"], r["kind"], json.dumps(r, separators=(",", ":")))
                            for i, r in enumerate(rows)))
            db.execute("INSERT OR REPLACE INTO peer_blocks VALUES(?,?)", (block, oid))


def export(db):
    db.execute("BEGIN")
    try:
        files = build(db)
        excluded = db.execute("""SELECT count(*) FROM quota_snapshots
            WHERE limit_id IS NOT 'codex'""").fetchone()[0]
        return files, excluded
    finally:
        db.rollback()


def sync(db, path, remote):
    store = Store(path, remote)
    heads = store.heads()
    require("refs/heads/main" in heads)
    if PEER in heads:
        import_peer(db, store, store.fetch(PEER, heads[PEER]))
    files, excluded = export(db)
    parent = heads.get(OWN)
    changed = store.publish(files, store.fetch(OWN, parent), parent)
    return dict(peer=PEER in heads, published=changed, excluded=excluded)


def enabled(folder):
    try:
        return (folder / "publish.enabled").read_bytes() == b"TIB-EXPORT-1"
    except OSError:
        return False


def run(folder, action):
    path = folder / "tibometer.sqlite"
    mode = "ro" if action == "preview" else "rw"
    with contextlib.closing(sqlite3.connect(path.as_uri()+"?mode="+mode, uri=True, timeout=10)) as db:
        if action == "preview":
            files, excluded = export(db)
            preview = folder / "preview"
            (preview / "v1").mkdir(parents=True, exist_ok=True)
            for name, blob in files.items():
                out = preview / name
                tmp = out.with_suffix(".tmp")
                tmp.write_bytes(blob)
                tmp.replace(out)
            return dict(blocks=len(files), compressed_bytes=sum(map(len, files.values())), excluded=excluded)
        if not enabled(folder):
            raise PermissionError
        with collector.exclusive(folder / "exchange"):
            return sync(db, folder / "exchange" / "git", REMOTE)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["preview", "sync"])
    action = parser.parse_args().action
    folder = Path(os.environ["LOCALAPPDATA"]) / "Tibometer"
    if action == "sync":
        if not enabled(folder):
            return 2
        (folder / "exchange").mkdir(exist_ok=True)
    try:
        result = run(folder, action)
    except Exception as exc:
        result = {"error": type(exc).__name__}
    if action == "sync":
        result["checked_ms"] = time.time_ns() // 1_000_000
        (folder / "exchange" / "last.json").write_text(json.dumps(result), encoding="ascii")
    if sys.stdout:
        print(json.dumps(result))
    return int("error" in result)


if __name__ == "__main__":
    sys.exit(main())
