"""Streaming readers. No extraction of private rollouts to disk."""
import ctypes as ct
import os
import sys
from pathlib import Path


def open_shared(path):
    if os.name != "nt":
        return open(path, "rb")
    import msvcrt
    from ctypes import wintypes as w
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, ct.c_void_p, w.DWORD, w.DWORD, w.HANDLE]
    create.restype = w.HANDLE
    # GENERIC_READ, share read/write/delete, OPEN_EXISTING, sequential scan.
    handle = create(str(path), 0x80000000, 7, None, 3, 0x08000000, None)
    if handle == w.HANDLE(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except Exception:
        kernel.CloseHandle(w.HANDLE(handle))
        raise
    return os.fdopen(fd, "rb")


class Buffer(ct.Structure):
    _fields_ = [("data", ct.c_void_p), ("size", ct.c_size_t), ("pos", ct.c_size_t)]


def library():
    dll = os.getenv("TIBOMETER_ZSTD_DLL")
    if not dll and os.name == "nt":
        dll = Path(sys.executable).parents[1] / "native/git/ucrt64/bin/libzstd.dll"
    if dll and not Path(dll).is_absolute():
        raise ValueError("absolute library path required")
    lib = ct.CDLL(str(dll or "libzstd.so.1"))
    ptr, size = ct.c_void_p, ct.c_size_t
    lib.ZSTD_createDStream.restype = ptr
    lib.ZSTD_freeDStream.argtypes = [ptr]
    lib.ZSTD_freeDStream.restype = size
    lib.ZSTD_initDStream.argtypes = [ptr]
    lib.ZSTD_initDStream.restype = size
    lib.ZSTD_decompressStream.argtypes = [ptr, ct.POINTER(Buffer), ct.POINTER(Buffer)]
    lib.ZSTD_decompressStream.restype = size
    lib.ZSTD_isError.argtypes = [size]
    return lib


def zstd_chunks(fp):
    try:
        from compression import zstd
    except ImportError:
        pass
    else:
        decoder = None
        while chunk := fp.read(131072):
            while chunk:
                if decoder is None or decoder.eof:
                    decoder = zstd.ZstdDecompressor()
                try:
                    yield decoder.decompress(chunk)
                except zstd.ZstdError as exc:
                    raise ValueError("invalid zstd") from exc
                chunk = decoder.unused_data
        if decoder is None or not decoder.eof:
            raise EOFError
        return

    lib = library()
    stream = lib.ZSTD_createDStream()
    if not stream:
        raise MemoryError
    try:
        if lib.ZSTD_isError(lib.ZSTD_initDStream(stream)):
            raise ValueError("zstd init")
        out = ct.create_string_buffer(131072)
        left = 1
        while chunk := fp.read(131072):
            src = Buffer(ct.cast(ct.c_char_p(chunk), ct.c_void_p), len(chunk), 0)
            while True:
                dest = Buffer(ct.addressof(out), len(out), 0)
                left = lib.ZSTD_decompressStream(stream, ct.byref(dest), ct.byref(src))
                if lib.ZSTD_isError(left):
                    raise ValueError("invalid zstd")
                if dest.pos:
                    yield out[:dest.pos]
                if src.pos == src.size and (not left or dest.pos < dest.size):
                    break
        if left:
            raise EOFError
    finally:
        lib.ZSTD_freeDStream(stream)


def compressed_lines(fp):
    tail = bytearray()
    for chunk in zstd_chunks(fp):
        parts = chunk.split(b"\n")
        tail.extend(parts[0])
        if len(parts) > 1:
            yield bytes(tail) + b"\n"
            tail = bytearray(parts[-1])
            for line in parts[1:-1]:
                yield line + b"\n"
    if tail:
        yield bytes(tail)
