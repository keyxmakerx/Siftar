"""What Siftar keeps of a video to compare it with others: its fingerprint.

ffmpeg shrinks the video to 8 x 8 grey cells, 8 times a second. Of each such
moment three things are kept, never the picture:

* what moved since half a second before: 64 small numbers (4 bits each),
  relative to how much moved, and that amount,
* one bit per cell for the shape of the picture (is the next cell brighter?),
* how much contrast it has, so plain and dark moments can be passed over.

Movement tells two takes of one scene apart: the background is the same, but
nobody moves twice in exactly the same way. Compressing, shrinking or a lower
frame rate hardly change it.

A long video isn't read whole: only its last minute, and 20 seconds of every
two minutes, counted from the end. So the same moments are read in a copy
whose start was cut off. Moments are numbered from the end too (0 is the end,
-8 a second before it).

The video is read from a local file with ffmpeg as everywhere else (see
scoring/video.py): no network, a time limit, an empty environment.
"""

from __future__ import annotations

import math
import struct
import subprocess  # noqa: S404 - fixed argument lists, no shell
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ..failures import AssetFault, ErrorCode
from ..scoring.video import _env

VERSION = 1  # of all below: other numbers can't be compared with these
RATE = 8  # moments a second
LAG = 4  # movement: since this many moments before
SIDE = 8
CELLS = SIDE * SIDE
STEP = 2.5  # movement is kept in steps of the usual movement / STEP
WHOLE_S = 180.0  # up to this long, a video is read whole
LAST_S = 60.0
EVERY_S = 120.0
PART_S = 20.0
MIN_S = 3.0  # shorter ones are never compared

_HEAD = struct.Struct("<BI")
_ROW = np.dtype([("at", "<i4"), ("moved", "u1"), ("contrast", "u1"), ("shape", "u1", (8,))])


@dataclass(frozen=True, repr=False)
class Print:
    at: np.ndarray  # int32, the moments, counted from the end
    motion: np.ndarray  # uint8, n x 32: two cells in a byte
    moved: np.ndarray  # uint8, in eighths of a grey level
    contrast: np.ndarray  # uint8, grey levels
    shape: np.ndarray  # uint8, n x 8: one bit for each cell

    def pack(self) -> bytes:
        rows = np.empty(len(self.at), dtype=_ROW)
        rows["at"], rows["moved"], rows["contrast"] = self.at, self.moved, self.contrast
        rows["shape"] = self.shape
        return _HEAD.pack(VERSION, len(rows)) + rows.tobytes() + self.motion.tobytes()


def unpack(raw: bytes) -> Print:
    version, n = _HEAD.unpack_from(raw)
    if version != VERSION or len(raw) != _HEAD.size + n * (_ROW.itemsize + CELLS // 2):
        raise ValueError("fingerprint")
    rows = np.frombuffer(raw, _ROW, n, _HEAD.size)
    motion = np.frombuffer(raw, np.uint8, n * CELLS // 2, _HEAD.size + n * _ROW.itemsize)
    return Print(
        rows["at"], motion.reshape(n, CELLS // 2), rows["moved"], rows["contrast"], rows["shape"]
    )


def cells(motion: np.ndarray) -> np.ndarray:
    """The packed movement as n x 64 numbers from -7 to 7."""
    out = np.empty((len(motion), CELLS), dtype=np.int8)
    out[:, ::2] = (motion & 15).astype(np.int8) - 8
    out[:, 1::2] = (motion >> 4).astype(np.int8) - 8
    return out


def parts(dur: float) -> list[tuple[float, float]]:
    """Which parts of a video to read: (start, seconds), in order."""
    if dur <= WHOLE_S:
        return [(0.0, dur)]
    out = [(dur - LAST_S, LAST_S)]
    k = 1
    while (start := dur - k * EVERY_S - PART_S) >= 0:
        out.append((start, PART_S))
        k += 1
    return out[::-1]


def of_frames(frames: np.ndarray, first: int) -> Print:
    """From one unbroken run of n x 8 x 8 grey frames; ``first`` is the number
    of its first moment."""
    f = frames.astype(np.float32)
    now = f[LAG:]
    d = now - f[:-LAG]
    d = (d - d.mean((1, 2), keepdims=True)).reshape(len(d), CELLS)
    moved = np.sqrt((d**2).mean(1))
    q = np.clip(np.rint(d / np.maximum(moved, 1e-6)[:, None] * STEP), -7, 7).astype(np.int8)
    nibble = (q + 8).astype(np.uint8)
    brighter = (np.roll(now, -1, axis=2) > now).reshape(len(now), CELLS)
    return Print(
        np.arange(first + LAG, first + len(frames), dtype=np.int32),
        nibble[:, ::2] | (nibble[:, 1::2] << 4),
        np.clip(np.rint(moved * 8), 0, 255).astype(np.uint8),
        np.clip(np.rint(now.reshape(len(now), CELLS).std(1)), 0, 255).astype(np.uint8),
        np.packbits(brighter, axis=1),
    )


def _frames(ffmpeg: str, path: Path, start: float, seconds: float, timeout: float) -> np.ndarray:
    seek = ["-ss", f"{start:.3f}", "-t", f"{seconds:.3f}"] if start > 0 else []
    try:
        out = subprocess.run(  # noqa: S603
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "quiet",
                "-protocol_whitelist",
                "file",
                *seek,
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-map_metadata",
                "-1",
                "-vf",
                f"fps={RATE},scale={SIDE}:{SIDE}:flags=area,format=gray",
                "-f",
                "rawvideo",
                "pipe:1",
            ],
            capture_output=True,
            timeout=timeout,
            env=_env(),
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, OSError):
        raise AssetFault(ErrorCode.DECODE) from None
    n = len(out.stdout) // CELLS
    return np.frombuffer(out.stdout, np.uint8, n * CELLS).reshape(n, SIDE, SIDE)


def read(
    ffmpeg: str,
    path: Path,
    dur: float,
    *,
    timeout: float,
    between: Callable[[], None] = lambda: None,
) -> Print:
    """The fingerprint of a video file that is ``dur`` seconds long."""
    got = []
    for start, seconds in parts(dur):
        between()
        f = _frames(ffmpeg, path, start, seconds, timeout)
        if len(f) > LAG:
            got.append(of_frames(f, math.floor((start - dur) * RATE + 0.5)))
    if not got:
        raise AssetFault(ErrorCode.DECODE)
    return Print(
        *(
            np.concatenate([getattr(p, k) for p in got])
            for k in ("at", "motion", "moved", "contrast", "shape")
        )
    )
