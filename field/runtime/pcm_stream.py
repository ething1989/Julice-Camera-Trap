"""Bounded PCM decoding for the Pi's libswresample 4 (FFmpeg 5)."""
import ctypes as c
import wave


def convert(src, rate):
    # Raspberry Pi OS Bookworm libswresample ABI: mono S16 to mono float32.
    lib = c.CDLL("libswresample.so.4")
    ptr = c.c_void_p
    plane = c.POINTER(ptr)
    lib.swr_alloc_set_opts.argtypes = [ptr, c.c_int64, c.c_int, c.c_int, c.c_int64,
                                       c.c_int, c.c_int, c.c_int, ptr]
    lib.swr_alloc_set_opts.restype = ptr
    lib.swr_init.argtypes = [ptr]
    lib.swr_convert.argtypes = [ptr, plane, c.c_int, plane, c.c_int]
    lib.swr_free.argtypes = [plane]
    lib.swr_free.restype = None
    if (src.getnchannels(), src.getsampwidth(), src.getframerate()) != (1, 2, 48000):
        raise ValueError("Expected mono 48kHz signed 16-bit WAV")
    if rate not in (16000, 32000):
        raise ValueError("Unexpected target")
    ctx = ptr(lib.swr_alloc_set_opts(None, 4, 3, rate, 4, 1, 48000, 0, None))
    if not ctx:
        raise MemoryError("resampler")
    try:
        if lib.swr_init(ctx) < 0:
            raise RuntimeError("swr_init")
        buf = c.create_string_buffer(4 * 8192)
        dst = (ptr * 1)(c.addressof(buf))
        remaining = src.getnframes()
        while True:
            chunk = src.readframes(min(remaining, 8192))
            if (not chunk and remaining) or len(chunk) % 2:
                raise EOFError("Truncated input")
            remaining -= len(chunk) // 2
            inp = (ptr * 1)(c.cast(c.c_char_p(chunk), ptr)) if chunk else None
            n = lib.swr_convert(ctx, dst, 8192, inp, len(chunk) // 2)
            if n < 0:
                raise RuntimeError("swr_convert")
            if n:
                yield buf[:4*n]
            elif not chunk:
                break
    finally:
        lib.swr_free(c.byref(ctx))


def decoded_chunks(path, rate, seconds=None):
    with wave.open(str(path), "rb") as src:
        if seconds and src.getnframes() > seconds * src.getframerate():
            raise ValueError("Requires trimming")
        yield from convert(src, rate)


def frame_bytes(chunks, samples):
    """Match the half-hop and right-aligned tail used by the FFmpeg stream."""
    width = 4 * samples
    step = 4 * max(1, samples // 2)
    block = bytearray()
    tail = b""
    for chunk in chunks:
        block.extend(chunk)
        while len(block) >= width:
            tail = bytes(block[:width])
            yield tail
            del block[:step]
    if len(block) % 4:
        raise EOFError("Incomplete sample")
    if not tail and block:
        yield bytes(block).ljust(width, b"\0")
    elif tail and len(block) > width - step:
        yield tail[len(block) - (width - step):step] + bytes(block)


def frames(path, samples, seconds):
    import numpy as np

    for frame in frame_bytes(decoded_chunks(path, 16000, seconds), samples):
        yield np.frombuffer(frame, dtype="<f4")
