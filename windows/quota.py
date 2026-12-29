"""The only network client is the installed Codex app-server over private stdio."""
import json
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path


def executable():
    if os.name == "nt":
        folder = Path(os.environ["LOCALAPPDATA"]) / "OpenAI/Codex/bin"
        # Desktop replaces versioned directories during updates.
        options = list(folder.glob("*/codex.exe"))
        if options:
            return str(max(options, key=lambda p: p.stat().st_mtime_ns))
    path = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if not path:
        raise FileNotFoundError
    return path


def receive(stream, inbox):
    try:
        for line in stream:
            try:
                item = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(item, dict) and isinstance(item.get("id"), int) and "method" not in item:
                inbox.put(item)
    except (OSError, ValueError):
        pass
    finally:
        inbox.put(None)


class Client:
    def __init__(self):
        self.proc = None
        self.serial = 0

    def close(self):
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        proc.stdout.close()

    def send(self, method, params=None, *, notify=False):
        msg = {"method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self.serial += 1
            msg["id"] = self.serial
        self.proc.stdin.write(json.dumps(msg).encode() + b"\n")
        self.proc.stdin.flush()
        if notify:
            return
        deadline = time.monotonic() + 18
        while True:
            reply = self.inbox.get(timeout=max(0, deadline - time.monotonic()))
            if reply is None:
                raise EOFError
            if reply["id"] == self.serial:
                if "error" in reply or not isinstance(reply.get("result"), dict):
                    raise RuntimeError("rpc error")
                return reply["result"]

    def read(self):
        try:
            if not self.proc or self.proc.poll() is not None:
                self.close()
                self.inbox = queue.Queue()
                self.proc = subprocess.Popen(
                    [executable(), "app-server", "--stdio", "-c", "analytics.enabled=false"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                threading.Thread(target=receive, args=(self.proc.stdout, self.inbox),
                                 daemon=True).start()
                self.send("initialize", {"clientInfo": {"name": "tibometer", "version": "1.0.0"}})
                self.send("initialized", notify=True)
            return self.send("account/rateLimits/read")
        except Exception:
            self.close()
            raise
