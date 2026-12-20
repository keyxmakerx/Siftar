"""Video bytes -> 16 kHz mono WAV in memory, and a loudness check."""

from __future__ import annotations

import array
import os
import shutil
import signal
import subprocess  # noqa: S404 - fixed argument lists, no shell
import sys
import threading
import time
from collections.abc import Callable

from ..failures import AssetFault, ErrorCode

RATE = 16000
MAX_WAV = 7200 * RATE * 2 + 1024  # the most config allows, plus a header


class Timeout(AssetFault):
    code = ErrorCode.TIMEOUT


def env() -> dict[str, str]:
    # A bare environment: no proxies, no locale tricks, no inherited secrets.
    return {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": "/tmp"}  # noqa: S108


def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


def ffmpeg_args(ffmpeg: str, seconds: int) -> list[str]:
    return [
        ffmpeg,
        "-v",
        "quiet",
        "-protocol_whitelist",
        "pipe",
        "-i",
        "pipe:0",
        "-t",
        str(seconds),
        "-vn",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-bitexact",
        "-ac",
        "1",
        "-ar",
        str(RATE),
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        "pipe:1",
    ]


def run_piped(
    args: list[str],
    feed: Callable[[Callable[[bytes], None]], object] | bytes,
    *,
    timeout: float,
    max_out: int,
) -> tuple[int, bytes]:
    """Run ``args`` in its own process group, feeding stdin (bytes, or a
    function that calls a writer with chunks), and collect stdout in memory.

    Kills the whole group past ``timeout`` (raises Timeout) or past ``max_out``
    bytes of output. stderr is discarded. Returns (exit code, stdout).
    """
    proc = subprocess.Popen(  # noqa: S603
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env(),
        start_new_session=sys.platform != "win32",  # its own process group
        close_fds=True,
    )
    out: list[bytes] = []
    size = [0]
    too_big = [False]

    def read() -> None:
        assert proc.stdout is not None
        while True:
            b = proc.stdout.read(65536)
            if not b:
                return
            size[0] += len(b)
            if size[0] > max_out:
                too_big[0] = True
                _kill(proc)
                return
            out.append(b)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    timer = threading.Timer(timeout, lambda: _kill(proc))
    timer.start()
    started = time.monotonic()
    try:
        assert proc.stdin is not None
        if isinstance(feed, bytes | bytearray):
            try:
                proc.stdin.write(feed)
            except BrokenPipeError:
                pass
        else:
            feed(proc.stdin.write)
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        reader.join(timeout)
        code = proc.wait(timeout=max(1.0, timeout - (time.monotonic() - started)))
    except subprocess.TimeoutExpired:
        _kill(proc)
        raise Timeout() from None
    except BaseException:
        _kill(proc)
        raise
    finally:
        timer.cancel()
    if time.monotonic() - started >= timeout or (code < 0 and not too_big[0]):
        raise Timeout()
    if too_big[0]:
        raise AssetFault(ErrorCode.TOO_LARGE)
    return code, b"".join(out)


def pcm(wav: bytes) -> bytes:
    """The samples of a RIFF/WAVE file: the body of its "data" chunk.

    ffmpeg may add other chunks (LIST) before it, so the header is not
    always 44 bytes. A file that is not RIFF/WAVE gives no samples.
    """
    if len(wav) < 12 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
        return b""
    pos = 12
    while pos + 8 <= len(wav):
        cid = wav[pos : pos + 4]
        size = int.from_bytes(wav[pos + 4 : pos + 8], "little")
        body = pos + 8
        if cid == b"data":
            # A piped WAV may carry a placeholder size; take what is there.
            return wav[body : min(len(wav), body + size)] if size else wav[body:]
        pos = body + size + (size & 1)
    return b""


def loudness(wav: bytes) -> int:
    """RMS of the 16-bit samples in the data chunk (0..32767)."""
    samples = pcm(wav)
    if len(samples) < 2:
        return 0
    a = array.array("h")
    a.frombytes(samples[: len(samples) - len(samples) % 2])
    if sys.byteorder != "little":
        a.byteswap()
    step = max(1, len(a) // 200_000)  # a sample of the samples is enough
    vals = a[::step]
    return int((sum(v * v for v in vals) / len(vals)) ** 0.5)
