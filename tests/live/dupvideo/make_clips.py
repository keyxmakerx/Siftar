# ruff: noqa
"""Cut short clips from public test videos and make compressed copies of each.

One "original" per clip, encoded the way phones do it (a key frame every
second), then copies the way people's tools make them. Names are
<clip>__<version>.<ext>; the measuring script groups by <clip>.
"""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

XIPH = "https://media.xiph.org/video/derf/y4m/"
BLENDER = "https://download.blender.org/"
# Single camera shots, 8 seconds each.
SHOTS = """720p50_parkrun_ter 720p50_mobcal_ter 720p50_shields_ter 720p5994_stockholm_ter
in_to_tree_420_720p50 old_town_cross_420_720p50 ducks_take_off_420_720p50 park_joy_420_720p50
red_kayak_1080p snow_mnt_1080p speed_bag_1080p controlled_burn_1080p west_wind_easy_1080p
pedestrian_area_1080p25 sunflower_1080p25 tractor_1080p25""".split()
# Open films: 40 second pieces, with scene cuts. First address that answers wins.
FILMS = {
    "tears": (
        [
            BLENDER + "demo/movies/ToS/tears_of_steel_720p.mov",
            "https://media.xiph.org/tearsofsteel/tears_of_steel_1080p.webm",
        ],
        (30, 95, 160, 225, 290, 355, 420, 485),
    ),
}

X264 = ["-c:v", "libx264", "-preset", "fast"]
VERSIONS = {
    "original": ("mp4", 720, [*X264, "-crf", "18", "-g", "30", "-bf", "0"]),
    # Same key frames as the original: if Immich misses these, the test is at fault.
    "control": ("mp4", 720, [*X264, "-crf", "22", "-g", "30", "-bf", "0"]),
    "same-size": ("mp4", 720, [*X264, "-crf", "30"]),
    "same-size-hard": ("mp4", 720, [*X264, "-crf", "36"]),
    "480p": ("mp4", 480, [*X264, "-crf", "28"]),
    "chat-app": (
        "mp4",
        360,
        [*X264, "-profile:v", "baseline", "-b:v", "500k", "-maxrate", "700k", "-bufsize", "1M"],
    ),
    "hevc": (
        "mp4",
        720,
        ["-c:v", "libx265", "-preset", "fast", "-crf", "30", "-tag:v", "hvc1"]
        + ["-x265-params", "log-level=error"],
    ),
    "15fps": ("mp4", 480, ["-r", "15", *X264, "-crf", "28"]),
    # Not a plain compressed copy: the first 2 seconds are gone as well.
    "trimmed-odd": ("mp4", 720, ["-ss", "1.37", *X264, "-crf", "28"]),
    "end-cut": ("mp4", 720, ["-t", "6.4", *X264, "-crf", "28"]),
    "trimmed": ("mp4", 720, ["-ss", "2", *X264, "-crf", "28"]),
}


def ffmpeg(*args: str, timeout: int = 900) -> bool:
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", *args]
    try:
        return subprocess.run(cmd, timeout=timeout).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def cut(name: str, urls: list[str], start: int, seconds: int, work: Path) -> Path | None:
    out = work / f"{name}.mkv"
    for url in urls:
        seek = ["-ss", str(start)] if start else []
        lossless = ["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0"]
        args = [*seek, "-t", str(seconds), "-i", url, "-map", "0:v:0", "-an"]
        args += ["-vf", "scale=-2:720", "-pix_fmt", "yuv420p", *lossless, str(out)]
        if ffmpeg(*args) and out.exists() and out.stat().st_size > 100_000:
            return out
    print("no source for", name)
    return None


def main() -> None:
    out, work = Path(sys.argv[1]), Path(sys.argv[2])
    out.mkdir(parents=True)
    work.mkdir(parents=True)
    jobs = [(s, [XIPH + s + ".y4m"], 0, 8) for s in SHOTS]
    jobs += [(f"{f}-{t}", u, t, 40) for f, (u, starts) in FILMS.items() for t in starts]
    with ThreadPoolExecutor(3) as ex:
        cuts = [c for c in ex.map(lambda j: cut(*j, work), jobs) if c]
    shots = sum(c.stem in SHOTS for c in cuts)
    films = len(cuts) - shots
    print(f"clips: {shots} single shots, {films} film pieces")
    if shots < 8 or films < 6:
        sys.exit("too few clips for a fair answer")
    for c in cuts:
        for version, (ext, height, args) in VERSIONS.items():
            # Copies are made from the "original", as in real life, not from the source.
            src = c if version == "original" else out / f"{c.stem}__original.mp4"
            dst = out / f"{c.stem}__{version}.{ext}"
            scale = ["-vf", f"scale=-2:{height}", "-pix_fmt", "yuv420p"]
            if not ffmpeg("-i", str(src), *args, *scale, "-movflags", "+faststart", str(dst)):
                sys.exit(f"could not make {dst.name}")
        c.unlink()


main()
