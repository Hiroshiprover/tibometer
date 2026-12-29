"""Passive macOS event sources. No power assertions or sleep acknowledgements."""
import ctypes as ct
from datetime import date
import os
import select
import signal
import time

# Darwin sys/event.h and sys/fcntl.h. The Python 3.9 wrappers omit these flags.
NOTE_MACH_CONTINUOUS_TIME = 0x80
O_EVTONLY = 0x8000


def continuous_ms():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW) // 1_000_000


def clocks():
    return continuous_ms(), time.clock_gettime_ns(time.CLOCK_UPTIME_RAW) // 1_000_000


def sleep_between(start, end):
    # Reading the clocks isn't atomic. Ignore subsecond differences.
    gap = (end[0] - start[0]) - (end[1] - start[1])
    return gap if gap >= 1000 else 0


def _function(lib, name, result, *args):
    f = getattr(lib, name)
    f.argtypes, f.restype = args, result
    return f


def lid_reader():
    """Read just AppleClamshellState. No registration with the power manager."""
    try:
        io = ct.CDLL('/System/Library/Frameworks/IOKit.framework/IOKit')
        cf = ct.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation')
        ptr, uint = ct.c_void_p, ct.c_uint
        match = _function(io, 'IOServiceMatching', ptr, ct.c_char_p)
        service = _function(io, 'IOServiceGetMatchingService', uint, uint, ptr)
        get = _function(io, 'IORegistryEntryCreateCFProperty', ptr, uint, ptr, ptr, uint)
        release = _function(io, 'IOObjectRelease', uint, uint)
        string = _function(cf, 'CFStringCreateWithCString', ptr, ptr, ct.c_char_p, uint)
        free = _function(cf, 'CFRelease', None, ptr)
        boolean = _function(cf, 'CFBooleanGetValue', ct.c_bool, ptr)
    except (OSError, AttributeError):
        return lambda: None

    def read():
        root = service(0, match(b'IOPMrootDomain'))
        if not root:
            return None
        key = string(None, b'AppleClamshellState', 0x08000100)
        value = get(root, key, None, 0)
        free(key)
        release(root)
        if value:
            closed = boolean(value)
            free(value)
            return int(closed)
        return None
    return read


class Events:
    """Queue vnode changes while rate limited, without waking Python per write."""
    def __init__(self):
        self.files = select.kqueue()
        self.queue = select.kqueue()
        self.watches = {}
        self.pipe = os.pipe()
        self.failed = 0

    def __enter__(self):
        reader, writer = self.pipe
        os.set_blocking(writer, False)
        self.queue.control([select.kevent(reader, filter=select.KQ_FILTER_READ,
                                          flags=select.KQ_EV_ADD)], 0)
        self.old_fd = signal.set_wakeup_fd(writer)
        return self

    def __exit__(self, *_):
        signal.set_wakeup_fd(self.old_fd)
        self.queue.close()
        self.files.close()
        for fd, _ in self.watches.values():
            os.close(fd)
        for fd in self.pipe:
            os.close(fd)

    def refresh(self, root, recent):
        # Bound descriptors. A new rollout normally appears in today's directory.
        wanted = dict((p, ino) for _, p, ino in sorted(recent, reverse=True)[:32])
        directory = root / 'sessions' / date.today().strftime('%Y/%m/%d')
        while directory != root and not directory.is_dir():
            directory = directory.parent
        if directory != root:
            wanted[directory] = None
        for path, (fd, ino) in list(self.watches.items()):
            if path not in wanted or wanted[path] != ino or ino is None:
                os.close(fd)
                del self.watches[path]
        self.failed = 0
        for path, ino in wanted.items():
            if path in self.watches:
                continue
            fd = None
            try:
                fd = os.open(path, O_EVTONLY | os.O_NOFOLLOW)
                self.files.control([select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_RENAME | select.KQ_NOTE_DELETE)], 0)
                self.watches[path] = (fd, ino)
            except OSError:
                if fd is not None:
                    os.close(fd)
                self.failed += 1

    def wait(self, delay_ms, watch):
        # A relative continuous-time timer expires across sleep. Delivery still
        # requires macOS to schedule this process. Missed intervals never queue.
        flags = select.KQ_EV_ADD | select.KQ_EV_ONESHOT
        changes = [select.kevent(1, filter=select.KQ_FILTER_TIMER, flags=flags,
                                 fflags=NOTE_MACH_CONTINUOUS_TIME, data=max(1, delay_ms))]
        if watch:
            changes.append(select.kevent(self.files.fileno(), filter=select.KQ_FILTER_READ,
                                          flags=flags))
        ready = self.queue.control(changes, 3, None)
        if any(e.flags & select.KQ_EV_ERROR for e in ready):
            raise OSError('event source unavailable')
        if any(e.ident == self.pipe[0] for e in ready):
            os.read(self.pipe[0], 4096)
        if not watch:
            return []
        changed = {e.ident for e in self.files.control(None, 64, 0)}
        return [p for p, (fd, _) in self.watches.items() if fd in changed]
