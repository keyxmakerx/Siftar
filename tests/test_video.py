"""Videos: frames read with ffmpeg, two-frame agreement, limits and clean-up.

Test videos are generated with ffmpeg's colour source. The canary sits in
their metadata.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from test_scoring import NAME, install_model

from sifter.config import Config
from sifter.db import tx, utcnow
from sifter.instances import make_client
from sifter.inventory import run_inventory
from sifter.jobs import JobState
from sifter.scoring import video
from sifter.scoring.job import run_score_job
from sifter.tagging import scores
from sifter.testing.mock_immich import CANARY, MockImmich

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


def make_video(tmp: Path, *colours: str, seconds: float = 1.0) -> bytes:
    """An mp4 showing each colour in turn for ``seconds``."""
    args = ["ffmpeg", "-v", "quiet", "-y"]
    for c in colours:
        args += ["-f", "lavfi", "-i", f"color=c={c}:s=96x64:d={seconds}:r=10"]
    n = len(colours)
    filt = "".join(f"[{i}:v]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]"
    out = tmp / "out.mp4"
    args += [
        "-filter_complex",
        filt,
        "-map",
        "[v]",
        "-pix_fmt",
        "yuv420p",
        "-metadata",
        f"title={CANARY}",
        "-metadata",
        f"comment={CANARY}",
        str(out),
    ]
    subprocess.run(args, check=True)
    return out.read_bytes()


def test_aggregate_two_frame_agreement():
    frames = [{"sky": 0.9, "dog": 0.8}, {"sky": 0.7}, {"sky": 0.6, "child": 0.3}]
    out = video.aggregate(frames, 2)
    assert out["sky"] == 0.7  # second best frame
    assert "dog" not in out  # one frame only
    assert out["child"] == 0.3  # safety labels keep their highest frame
    assert video.aggregate([{"dog": 0.8}], 2) == {"dog": 0.8}  # one frame read: k = 1


@pytest.fixture
def venv(cfg, conn, breaker, clock, tmp_path):
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    raw["sifter"]["batch_size"] = 10
    vt = tmp_path / "vtmp"
    vt.mkdir()
    raw["video"] = {"frames": 4, "min_agree": 2, "tmp_dir": str(vt)}
    c2 = Config.model_validate(raw)
    install_model(tmp_path / "models")
    with tx(conn):
        conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES (?, '1.0.0', '[]', 'hf:x/y@0', 'active', ?)",
            (NAME, utcnow()),
        )
    immich = MockImmich(n_images=1, n_videos=3)
    client = make_client(c2, c2.instance("main"), breaker=breaker, transport=immich.transport)
    run_inventory(conn, c2, "main", client, sleep=clock.sleep, clock=clock)
    yield c2, client, immich, vt
    client.close()


def _scores(conn, aid):
    return scores.get(conn, "main", aid, {NAME: "1.0.0"})[0].scores


def test_videos_scored_from_frames(venv, conn, clock, tmp_path, logbuf):
    cfg, client, immich, vt = venv
    v1, v2, v3 = immich.asset_ids()[1:]
    immich.videos[v1] = make_video(tmp_path, "0x1440e6", seconds=2)  # blue all through
    immich.videos[v2] = make_video(tmp_path, "0x14e628", "0x1440e6", "0x1440e6", "0x1440e6")
    immich.videos[v3] = b"\x00\x00\x00 not a video"
    _, res = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE
    assert res.report["videos_scored"] == 2 and res.report["video_frames"] == 8
    assert res.report["assets_failed"] == 1 and res.report["error.decode"] == 1
    assert _scores(conn, v1)["sky"] > 0.9
    # Green shows on one of four frames only: not enough frames agree.
    assert _scores(conn, v2).get("grass", 0.0) < 0.5
    assert list(vt.iterdir()) == []  # every temporary file is gone
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    for blob in (logbuf.getvalue(), res.report.to_json(), cfg.db_path.read_bytes()):
        data = blob.encode() if isinstance(blob, str) else blob
        assert CANARY.encode() not in data


def test_video_too_big_is_skipped(venv, conn, clock, tmp_path):
    cfg, client, immich, vt = venv
    raw = cfg.model_dump(mode="json")
    raw["video"]["max_bytes"] = 1024
    small = Config.model_validate(raw)
    for aid in immich.asset_ids()[1:]:
        immich.videos[aid] = make_video(tmp_path, "blue", seconds=3)
        assert len(immich.videos[aid]) > 1024
    _, res = run_score_job(conn, small, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.report["assets_failed"] == 3 and res.report["error.bad_response"] == 3
    assert list(vt.iterdir()) == []


def test_without_ffmpeg_videos_use_the_preview(venv, conn, clock, monkeypatch):
    cfg, client, immich, vt = venv
    monkeypatch.setattr(video, "ffmpeg_paths", lambda: None)
    _, res = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE
    assert res.report["videos_preview_only"] == 3 and res.report["assets_scored"] == 4
