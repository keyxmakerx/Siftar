"""Score a video from frames, read with ffmpeg.

The playback video is streamed from Immich into a private temporary folder
(a RAM disk in the example compose file), frames are decoded to memory, and
the file is deleted straight away. ffmpeg runs with local files only, no
network protocols, a time limit, and its output discarded (the scene pass
reads only frame times from it), so nothing about the video reaches a log.

How many frames: longer videos get more, ``frames_per_minute``, never fewer
than ``frames`` and never more than ``max_frames``. Where: with
``scene_cuts`` on, one quick pass over small copies of the frames finds
where the shots change (every frame of videos up to
``scene_all_frames_up_to_s``, key frames only of longer ones), and frames
are taken from inside shots, so a short scene between two evenly spaced
frames is not missed (see ``pick_times``). If that pass fails or takes too
long, frames are evenly spaced, as before.

A label counts for the video only if at least ``min_agree`` frames show it:
its video score is the ``min_agree``-th highest frame score. Labels on the
minor-safety list are the exception: they take the highest frame score, so
the safety check errs towards skipping. Each label's frame scores are kept
too (``Frames``), so the tag plan can ask in how much of the video it shows
(its share of frames).
"""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess  # noqa: S404 - fixed argument lists, no shell
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import VideoConfig
from ..failures import AssetFault, ErrorCode
from ..tagging.plan import FRAME_FLOOR, Frames
from ..tagging.safety import indicates_minor
from .imaging import decode

__all__ = ["FRAME_FLOOR", "Frames"]

MIN_SHOT_S = 0.5  # shots shorter than this get no frame of their own
SCENE_MAX_CUTS = 2000  # more cut times than this are not read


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
    if not value > 0 or not math.isfinite(value):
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


_PTS = re.compile(rb"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")


def scene_cuts(
    ffmpeg: str, path: Path, threshold: float, timeout: float, *, keyframes_only: bool = False
) -> list[float] | None:
    """Times (seconds) where the shot changes, from small copies of the frames
    (``keyframes_only``: only the key frames, much quicker on long videos, but
    a cut with no key frame is missed).

    None if the pass failed or ran out of time (the caller spaces frames
    evenly then). Only the frame times are read from ffmpeg's output."""
    skip = ["-skip_frame", "nokey"] if keyframes_only else []
    try:
        out = subprocess.run(  # noqa: S603
            [
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-v",
                "info",
                "-protocol_whitelist",
                "file",
                *skip,
                "-i",
                str(path),
                "-an",
                "-sn",
                "-dn",
                "-map_metadata",
                "-1",
                "-vf",
                f"scale=160:-2,select='gt(scene\\,{threshold:.3f})',showinfo",
                "-fps_mode",
                "passthrough",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            timeout=timeout,
            env=_env(),
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if out.returncode != 0:
        return None
    cuts: list[float] = []
    for line in out.stderr.splitlines():
        if b"Parsed_showinfo" not in line:
            continue
        m = _PTS.search(line)
        if m:
            cuts.append(float(m.group(1)))
            if len(cuts) >= SCENE_MAX_CUTS:
                break
    return sorted(set(cuts))


def frame_count(vc: VideoConfig, dur: float) -> int:
    """How many frames a video of ``dur`` seconds gets."""
    want = math.ceil(dur / 60.0 * vc.frames_per_minute)
    return max(vc.frames, min(vc.max_frames, want))


def even_times(dur: float, n: int) -> list[float]:
    return [dur * (i + 1) / (n + 1) for i in range(n)]


def pick_times(dur: float, n: int, cuts: list[float] | None) -> list[float]:
    """Where to take ``n`` frames in a video of ``dur`` seconds.

    No cuts: evenly spaced. Otherwise the video is cut into shots. With no
    more (long enough) shots than frames, every shot gets a frame from its
    middle, and longer shots get more, spread evenly. With more shots,
    each evenly spaced time moves to the middle of the shot it falls in, and
    a shot never gets two."""
    if not cuts:
        return even_times(dur, n)
    edges = [0.0, *(c for c in cuts if 0.0 < c < dur), dur]
    shots = [(a, b) for a, b in zip(edges, edges[1:], strict=False) if b - a >= MIN_SHOT_S]
    if not shots:
        return even_times(dur, n)
    if len(shots) <= n:
        # Each shot gets one; the rest go one at a time to the shot with the
        # most time per frame, spread evenly inside it.
        count = [1] * len(shots)
        for _ in range(n - len(shots)):
            j = max(range(len(shots)), key=lambda k: (shots[k][1] - shots[k][0]) / count[k])
            count[j] += 1
        picks = [
            a + (b - a) * (i + 1) / (c + 1)
            for (a, b), c in zip(shots, count, strict=True)
            for i in range(c)
        ]
        return sorted(picks)
    spread: list[float] = []
    used: set[int] = set()
    for t in even_times(dur, n):
        j = next((k for k, (a, b) in enumerate(shots) if a <= t < b), None)
        if j is None or j in used:
            # Between shots that are too short, or a long shot already used.
            free = [k for k in range(len(shots)) if k not in used]
            j = min(free, key=lambda k: abs((shots[k][0] + shots[k][1]) / 2 - t))
        used.add(j)
        a, b = shots[j]
        spread.append((a + b) / 2)
    return sorted(spread)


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
            out[label] = vals[0]  # never averaged, never needs agreement
        elif len(vals) >= k:
            out[label] = vals[k - 1]
    return out


def frame_scores(frames: list[dict[str, float]]) -> Frames:
    by_label: dict[str, list[float]] = {}
    for f in frames:
        for label, s in f.items():
            if s >= FRAME_FLOOR:
                by_label.setdefault(label, []).append(round(float(s), 3))
    return Frames(len(frames), {k: tuple(sorted(v, reverse=True)) for k, v in by_label.items()})


@dataclass(frozen=True)
class Read:
    """What reading a video gave: the frames that decoded, and how they were picked."""

    images: list[bytes]
    wanted: int
    scene: str  # "cuts", "even" (no cuts found or off) or "fell_back"


# One video at a time is held on disk, also with several models at work: the
# folder is a small RAM disk in the example compose file.
_one_video = threading.Lock()


def read_frames(
    fetch_to: Callable[[Path, int], int],
    vc: VideoConfig,
    *,
    size: int,
    timeout: float,
) -> Read:
    """Download the video, read its frames as PNG bytes, delete it."""
    tools = ffmpeg_paths()
    if tools is None:
        raise FileNotFoundError("ffmpeg")
    ffmpeg, ffprobe = tools
    with _one_video, tempfile.TemporaryDirectory(prefix="siftar-", dir=vc.tmp_dir) as tmp:
        os.chmod(tmp, 0o700)
        path = Path(tmp) / "v"
        fetch_to(path, vc.max_bytes)
        dur = duration(ffprobe, path, timeout)
        if dur > vc.max_duration_s:
            raise AssetFault(ErrorCode.BAD_RESPONSE)
        n = frame_count(vc, dur)
        cuts: list[float] | None = None
        scene = "even"
        if vc.scene_cuts:
            cuts = scene_cuts(
                ffmpeg,
                path,
                vc.scene_threshold,
                vc.scene_timeout_s,
                keyframes_only=dur > vc.scene_all_frames_up_to_s,
            )
            if cuts is None:
                scene = "fell_back"
            elif cuts:
                scene = "cuts"
        images: list[bytes] = []
        for at in pick_times(dur, n, cuts):
            try:
                images.append(frame(ffmpeg, path, at, size, timeout))
            except AssetFault:
                continue
    if not images:
        raise AssetFault(ErrorCode.DECODE)
    return Read(images, n, scene)


@dataclass(frozen=True)
class Scored:
    scores: dict[str, float]
    frames: Frames
    scene: str


def score_video(
    fetch_to: Callable[[Path, int], int],
    score: Callable[[Any], dict[str, float]],
    vc: VideoConfig,
    *,
    size: int,
    timeout: float,
) -> Scored:
    """Download, read frames, score, delete."""
    got = read_frames(fetch_to, vc, size=size, timeout=timeout)
    results: list[dict[str, float]] = []
    for raw in got.images:
        try:
            img = decode(raw)
        except AssetFault:
            continue
        results.append(score(img))
    if not results:
        raise AssetFault(ErrorCode.DECODE)
    return Scored(aggregate(results, vc.min_agree), frame_scores(results), got.scene)
