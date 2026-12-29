"""Private stdio connection to the official Codex client. No auth-file access."""
import json
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import tempfile
import time

from store import HOME, VERSION

BUNDLED = Path('/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex')


class Client:
    def __init__(self, directory=HOME / 'client'):
        self.directory = directory
        self.process = None
        self.seq = 0
        self.buffer = b''

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self, immediate=False):
        p, self.process = self.process, None
        self.buffer = b''
        if p is None:
            return
        try:
            p.stdin.close()
            p.wait(timeout=0 if immediate else 3)
        except (OSError, subprocess.TimeoutExpired):
            p.kill()
            p.wait()
        finally:
            p.stdout.close()

    def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b'\n')

    def request(self, method, params, timeout=15):
        self.seq += 1
        self.send(dict(id=self.seq, method=method, params=params))
        deadline = time.monotonic() + timeout
        with selectors.DefaultSelector() as sel:
            sel.register(self.process.stdout, selectors.EVENT_READ)
            while time.monotonic() < deadline:
                if b'\n' not in self.buffer:
                    if not sel.select(max(0, deadline - time.monotonic())):
                        break
                    piece = os.read(self.process.stdout.fileno(), 65536)
                    if not piece or len(self.buffer) > 2**20:
                        raise RuntimeError('invalid client stream')
                    self.buffer += piece
                    continue
                line, self.buffer = self.buffer.split(b'\n', 1)
                reply = json.loads(line)
                if reply.get('id') == self.seq and 'method' not in reply:
                    if not isinstance(reply.get('result'), dict):
                        raise RuntimeError('app-server error')
                    return reply['result']
        raise TimeoutError('app-server timeout')

    def start(self, blank=None):
        binary = str(BUNDLED) if BUNDLED.is_file() else shutil.which('codex')
        if not binary:
            raise FileNotFoundError('Codex CLI')
        directory = str(self.directory)
        env = dict(os.environ, CODEX_SQLITE_HOME=directory, RUST_LOG='off')
        if blank:
            env['CODEX_HOME'] = blank
        # The CLI's SQLite diagnostics are independent of stderr and RUST_LOG.
        args = [binary, 'app-server', '--stdio', '--log-dir', os.devnull,
                '--disable', 'statsig_gates', '--disable', 'remote_plugin',
                '-c', 'sqlite_home=' + json.dumps(directory), '-c', 'analytics.enabled=false',
                '-c', 'feedback.enabled=false']
        self.process = subprocess.Popen(args, cwd=self.directory, env=env, bufsize=0,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL)
        self.request('initialize', {'clientInfo': {'name': 'tibometer', 'version': VERSION}})
        self.send({'method': 'initialized'})

    def read(self, timeout=15):
        if not self.process:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            # The CLI bootstraps a new state DB by indexing CODEX_HOME. Do that
            # against an empty home before allowing normal signed-in startup.
            with tempfile.TemporaryDirectory(prefix='codex-tibometer-') as empty:
                try:
                    self.start(empty)
                finally:
                    self.close()
            self.start()
        return self.request('account/rateLimits/read', {'excludeResetCreditDetails': True}, timeout)
