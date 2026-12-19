"""Score a video from a few frames, read with ffmpeg.

The playback video is streamed from Immich into a private temporary folder
(a RAM disk in the example compose file), a few evenly spaced frames are
decoded to memory, and the file is deleted straight away. ffmpeg runs with
local files only, no network protocols, a time limit, and its output
discarded, so nothing about the video reaches a log.

A label counts for the video only if at least ``min_agree`` frames show it:
its video score is the ``min_agree``-th highest frame score. Labels on the
minor-safety list are the exception: they take the highest frame score, so
the safety check errs towards skipping.
"""

from __future__ import annotations

import os
import shutil
import subprocess  # noqa: S404 - fixed argument lists, no shell
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import VideoConfig
from ..failures import AssetFault, ErrorCode
from ..tagging.safety import indicates_minor
from .imaging import decode


def ffmpeg_paths() -> tuple[str, str] | None:
    ff, fp = shutil.which("ffmpeg"), shutil.which("ffprobe")
    return (ff, fp) if ff and fp else None


def _env() -> dict[str, str]:
    # A bare environment: no proxies, no locale tricks, no inherited secrets.
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"}


def duration(ffprobe: str, path: Path, timeout: float) -> float:
    try:
        out = subprocess.run(  # noqa: S603
            [
                ffprobe,
                "-v",
                "quiet",
                "-protocol_whitelist",
                "file",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nw=1:nk=1",
                str(path),
            ],
            capture_output=True,
            timeout=timeout,
            env=_env(),
            check=False,
            stdin=subprocess.DEVNULL,
        )
        value = float(out.stdout.decode("ascii", "ignore").strip())
    except (subprocess.TimeoutExpired, ValueError, OSError):
        raise AssetFault(ErrorCode.DECODE) from None
    if not value > 0:
        raise AssetFault(ErrorCode.DECODE)
    return value


def frame(ffmpeg: str, path: Path, at: float, size: int, timeout: float) -> bytes:
    try:
        out = subprocess.run(  # noqa: S603
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "quiet",
                "-protocol_whitelist",
                "file",
                "-ss",
                f"{at:.3f}",
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-map_metadata",
                "-1",
                "-vf",
                f"scale={size}:{size}:force_original_aspect_ratio=decrease",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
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
    if out.returncode != 0 or not out.stdout:
        raise AssetFault(ErrorCode.DECODE)
    return out.stdout


def aggregate(frames: list[dict[str, float]], min_agree: int) -> dict[str, float]:
    k = max(1, min(min_agree, len(frames)))
    by_label: dict[str, list[float]] = {}
    for f in frames:
        for label, s in f.items():
            by_label.setdefault(label, []).append(s)
    out: dict[str, float] = {}
    for label, vals in by_label.items():
        vals.sort(reverse=True)
        if indicates_minor(label):
            out[label] = vals[0]
        elif len(vals) >= k:
            out[label] = vals[k - 1]
    return out


def score_video(
    fetch_to: Callable[[Path, int], int],
    score: Callable[[Any], dict[str, float]],
    vc: VideoConfig,
    *,
    size: int,
    timeout: float,
) -> tuple[dict[str, float], int]:
    """Download, read frames, score, delete. Returns (scores, frames read)."""
    tools = ffmpeg_paths()
    if tools is None:
        raise FileNotFoundError("ffmpeg")
    ffmpeg, ffprobe = tools
    with tempfile.TemporaryDirectory(prefix="sifter-", dir=vc.tmp_dir) as tmp:
        os.chmod(tmp, 0o700)
        path = Path(tmp) / "v"
        fetch_to(path, vc.max_bytes)
        dur = duration(ffprobe, path, timeout)
        if dur > vc.max_duration_s:
            raise AssetFault(ErrorCode.BAD_RESPONSE)
        n = vc.frames
        results: list[dict[str, float]] = []
        for i in range(n):
            at = dur * (i + 1) / (n + 1)
            try:
                img = decode(frame(ffmpeg, path, at, size, timeout))
            except AssetFault:
                continue
            results.append(score(img))
    if not results:
        raise AssetFault(ErrorCode.DECODE)
    return aggregate(results, vc.min_agree), len(results)
