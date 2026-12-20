"""Writing down speech in videos into a Siftar block of the description.

Videos are made-up bytes for the mock Immich. The "listener" is a stand-in that
answers by which video it got, or a tiny fake whisper-cli script. Where ffmpeg
is installed, its pipe is checked on tones and silence it generates itself.
No real recording is used and no real transcript exists anywhere.
"""

from __future__ import annotations

import datetime as dt
import os
import shutil
import signal
import struct
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from siftar.captions.window import Night  # noqa: F401 - the shared window module
from siftar.config import Config
from siftar.db import kv_get, tx, utcnow
from siftar.describe import state
from siftar.describe.blocks import Kind
from siftar.describe.job import DryRunRequired, SwitchedOff, set_on
from siftar.failures import AssetFault, ErrorCode
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobKind, JobMode, JobState, create_job
from siftar.models import store as ms
from siftar.models.catalogue import CATALOGUE_DIR
from siftar.models.manifest import Manifest, dump_manifest, load_manifest
from siftar.models.store import GGML_MAGIC, ModelStatus, ModelStore, sniff_ok
from siftar.rails import PauseReason
from siftar.speech import audio, whisper
from siftar.speech import job as sj
from siftar.tagging import safety
from siftar.testing.mock_immich import MockImmich
from siftar.undo import run_undo

UTC = dt.UTC
NIGHT = dt.datetime(2026, 12, 20, 2, 0, tzinfo=UTC)
DAY = dt.datetime(2026, 12, 20, 12, 0, tzinfo=UTC)

# What the stand-in "hears" in video i. Plain words only.
SAYS = {
    0: ["Welcome to the garden tour.", "The roses bloom in June."],
    1: [],  # nothing said
    2: ["Turn left at the old mill."],
    3: ["The kid is learning to swim."],  # trips the minor-safety word list
    4: ["Mix the flour and water slowly."],
}
WORDS = ["garden", "roses", "mill", "swim", "flour"]


def wav(samples: list[int], *, extra_chunk: bool = False) -> bytes:
    """A 16 kHz mono 16-bit WAV, optionally with a LIST chunk before data."""
    data = struct.pack(f"<{len(samples)}h", *samples)
    fmt = struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
    chunks = b"fmt " + struct.pack("<I", len(fmt)) + fmt
    if extra_chunk:
        info = b"INFOISFT\x05\x00\x00\x00test\x00\x00"
        chunks += b"LIST" + struct.pack("<I", len(info)) + info
    chunks += b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", 4 + len(chunks)) + b"WAVE" + chunks


LOUD = wav([3000, -3000] * 8000)
QUIET = wav([1, -1] * 8000)


# -- the model file: ggml for speech only ---------------------------------------------


def _speech_manifest(**over) -> dict:
    base = {
        "name": "tiny-ear",
        "version": "1.0.0",
        "task": "speech",
        "format": "ggml",
        "output": "text",
        "license": "mit",
        "source": {"repo": "example/tiny-ear", "revision": "0" * 40},
        "files": [{"path": "ggml-tiny.bin", "role": "model"}],
    }
    base.update(over)
    return base


def test_speech_manifest_rules():
    Manifest.model_validate(_speech_manifest())
    bad = [
        {"output": "multilabel"},
        {"files": [{"path": "a.bin", "role": "model"}, {"path": "b.bin", "role": "model"}]},
        {"files": [{"path": "m.gguf", "role": "model"}]},
        {"files": [{"path": "m.bin", "role": "labels"}]},
        {"format": "onnx", "files": [{"path": "m.onnx", "role": "model"}]},
    ]
    for over in bad:
        with pytest.raises(ValueError):
            Manifest.model_validate(_speech_manifest(**over))


@pytest.mark.parametrize("task", ["tagger", "ocr", "caption"])
def test_ggml_and_bin_refused_for_every_other_task(task):
    with pytest.raises(ValueError):
        Manifest.model_validate(_speech_manifest(task=task))
    for fmt, files in (
        ("onnx", [{"path": "m.bin", "role": "model"}]),
        ("gguf", [{"path": "m.bin", "role": "model"}, {"path": "p.gguf", "role": "projector"}]),
    ):
        with pytest.raises(ValueError):
            Manifest.model_validate(_speech_manifest(task=task, format=fmt, files=files))


@pytest.mark.parametrize("name", ["m.pt", "m.pth", "m.ckpt", "m.pkl", "m.safetensors.bin.pt"])
def test_pickle_formats_still_refused_for_speech(name):
    with pytest.raises(ValueError):
        Manifest.model_validate(_speech_manifest(files=[{"path": name, "role": "model"}]))


def test_ggml_magic_is_checked(tmp_path):
    from siftar.models.manifest import FileRole, Format

    def ok(head: bytes, role=FileRole.MODEL, fmt=Format.GGML) -> bool:  # noqa: ANN001
        p = tmp_path / "m.bin"
        p.write_bytes(head + b"\x00" * 60)
        return sniff_ok(p, role, fmt)

    assert GGML_MAGIC == b"lmgg"
    assert ok(b"lmgg")
    assert not ok(b"\x80\x04")  # a pickle
    assert not ok(b"PK\x03\x04")  # a torch zip
    assert not ok(b"GGUF")
    assert not ok(b"lmgg", role=FileRole.LABELS)
    # A ggml file never passes as another format's model.
    assert not ok(b"lmgg", fmt=Format.ONNX)


def test_catalogue_listener_is_pinned_with_licence():
    m = load_manifest(CATALOGUE_DIR / "whisper-base.toml")
    assert m.task.value == "speech" and m.format.value == "ggml" and m.license == "mit"
    assert m.locked and len(m.source.revision) == 40
    assert len(m.files) == 1 and m.files[0].sha256 and m.files[0].bytes
    docs = (Path(__file__).parents[1] / "docs" / "models.md").read_text()
    assert "`whisper-base`" in docs and "MIT" in docs


def test_whisper_build_is_pinned_in_every_image():
    root = Path(__file__).parents[1]
    for name in ("Dockerfile", "docker/vulkan.Dockerfile", "docker/rocm.Dockerfile"):
        text = (root / name).read_text()
        assert "ARG WHISPER_COMMIT=" in text and 'test "$(git rev-parse HEAD)"' in text, name
        assert "/opt/whisper/whisper-cli" in text, name
        commit = text.split("ARG WHISPER_COMMIT=", 1)[1].split()[0]
        assert len(commit) == 40, name


# -- audio: the pipe, the timeout, loudness -----------------------------------------------


def test_loudness_reads_the_data_chunk():
    assert audio.loudness(LOUD) == 3000
    assert audio.loudness(QUIET) == 1
    # ffmpeg can put other chunks before the samples; they don't count as sound.
    assert audio.loudness(wav([0] * 16000, extra_chunk=True)) == 0
    assert audio.loudness(wav([2000] * 100, extra_chunk=True)) == 2000
    assert audio.loudness(b"") == 0 and audio.pcm(b"not a wav file at all") == b""


def test_run_piped_feeds_and_collects():
    code, out = audio.run_piped(
        [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read()[::-1])"],
        lambda write: [write(b"abc"), write(b"def")],
        timeout=20,
        max_out=1024,
    )
    assert code == 0 and out == b"fedcba"


def test_run_piped_caps_output():
    with pytest.raises(AssetFault) as e:
        audio.run_piped(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 100000)"],
            b"",
            timeout=20,
            max_out=1000,
        )
    assert e.value.code is ErrorCode.TOO_LARGE


@pytest.mark.skipif(sys.platform == "win32", reason="process groups")
def test_run_piped_timeout_kills_the_whole_group(tmp_path):
    pidfile = tmp_path / "child.pid"
    script = textwrap.dedent(
        f"""\
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open({str(pidfile)!r}, "w").write(str(child.pid))
        time.sleep(60)
        """
    )
    started = time.monotonic()
    with pytest.raises(audio.Timeout):
        audio.run_piped([sys.executable, "-c", script], b"", timeout=1.5, max_out=1024)
    assert time.monotonic() - started < 15
    child = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        # A zombie still answers; reap it if it is ours (it is not: it was the
        # grandchild), so just check its state.
        stat = Path(f"/proc/{child}/stat")
        if stat.exists() and stat.read_text().split()[2] == "Z":
            break
        time.sleep(0.1)
    else:
        os.kill(child, signal.SIGKILL)
        pytest.fail("the child outlived the timeout")


def test_ffmpeg_args_only_read_the_pipe():
    args = audio.ffmpeg_args("ffmpeg", 600)
    assert args[args.index("-protocol_whitelist") + 1] == "pipe"
    assert args[args.index("-i") + 1] == "pipe:0" and args[-1] == "pipe:1"
    assert args[args.index("-t") + 1] == "600"
    assert "-vn" in args and "-map_metadata" in args
    # Nothing on the command line names the asset, the server or a key.
    assert not any("http" in a or "/" in a for a in args[1:])


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_ffmpeg_pipe_on_generated_sound(tmp_path):
    ff = shutil.which("ffmpeg")
    assert ff is not None

    def make(src: str, name: str) -> bytes:
        out = tmp_path / name
        subprocess.run(  # noqa: S603
            [ff, "-v", "quiet", "-f", "lavfi", "-i", src, "-t", "2", "-c:a", "aac", str(out)],
            check=True,
        )
        return out.read_bytes()

    tone = make("sine=frequency=440:sample_rate=16000", "tone.m4a")
    hush = make("anullsrc=r=16000:cl=mono", "hush.m4a")
    for data, loud in ((tone, True), (hush, False)):
        code, out = audio.run_piped(
            audio.ffmpeg_args(ff, 600),
            lambda write, d=data: [write(d[i : i + 4096]) for i in range(0, len(d), 4096)],
            timeout=60,
            max_out=audio.MAX_WAV,
        )
        assert code == 0 and audio.pcm(out)
        assert (audio.loudness(out) >= 200) is loud
    # Not a video at all: no sound comes out, and that is not a crash.
    code, out = audio.run_piped(audio.ffmpeg_args(ff, 600), b"x" * 5000, timeout=60, max_out=4096)
    assert not audio.pcm(out)


# -- whisper-cli: arguments and exit codes ----------------------------------------------

FAKE_WHISPER = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys
    here = os.path.dirname(sys.argv[0])
    json.dump(sys.argv[1:], open(os.path.join(here, "args.json"), "w"))
    json.dump(dict(os.environ), open(os.path.join(here, "env.json"), "w"))
    data = sys.stdin.buffer.read()
    mode = open(os.path.join(here, "mode")).read().strip()
    if mode == "fail":
        sys.exit(4)
    if mode == "hang":
        import time
        time.sleep(60)
    sys.stderr.write("lots of progress messages\\n")
    sys.stdout.write(" A plain sentence.\\n\\n Another one.\\n" if data else "")
    """
)


@pytest.fixture
def fake_whisper(tmp_path):
    d = tmp_path / "w"
    d.mkdir()
    exe = d / "whisper-cli"
    exe.write_text(FAKE_WHISPER.format(python=sys.executable))
    exe.chmod(0o755)
    (d / "mode").write_text("ok")
    return exe


def test_whisper_reads_stdin_and_prints_only_words(fake_whisper, tmp_path, logbuf):
    import json

    lines = whisper.transcribe(
        fake_whisper, tmp_path / "m.bin", LOUD, language="auto", threads=2, timeout=20
    )
    assert lines == ["A plain sentence.", "Another one."]
    args = json.loads((fake_whisper.parent / "args.json").read_text())
    assert args[-1] == "-"  # audio on stdin
    assert args[args.index("-of") + 1] == "-" and "-otxt" in args and "-np" in args
    env = json.loads((fake_whisper.parent / "env.json").read_text())
    assert set(env) <= {"PATH", "LC_ALL", "HOME"}  # a bare environment
    assert "progress" not in logbuf.getvalue()


def test_whisper_failure_and_hang(fake_whisper, tmp_path, logbuf):
    (fake_whisper.parent / "mode").write_text("fail")
    with pytest.raises(AssetFault) as e:
        whisper.transcribe(
            fake_whisper, tmp_path / "m.bin", LOUD, language="en", threads=1, timeout=20
        )
    assert e.value.code is ErrorCode.MODEL_OUTPUT
    assert "speech.whisper_exited" in logbuf.getvalue() and "exit_code" in logbuf.getvalue()
    (fake_whisper.parent / "mode").write_text("hang")
    with pytest.raises(audio.Timeout):
        whisper.transcribe(
            fake_whisper, tmp_path / "m.bin", LOUD, language="en", threads=1, timeout=1
        )


# -- the job ----------------------------------------------------------------------------


class Ear:
    """Hears SAYS[i] in video i (the made-up video bytes name it)."""

    def __init__(self) -> None:
        self.heard: list[int] = []

    def to_wav(self, ids: list[str]):  # noqa: ANN201
        def f(asset_id: str) -> bytes:
            i = ids.index(asset_id)
            self.heard.append(i)
            if i == 1:
                return QUIET
            return LOUD[:-2] + struct.pack("<h", i)  # the last sample says which

        return f

    def transcribe(self, w: bytes) -> list[str]:
        return list(SAYS[struct.unpack("<h", w[-2:])[0]])


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    raw["siftar"]["batch_size"] = 2
    raw["speech"].update(timezone="UTC", dry_run_sample=10)
    c2 = Config.model_validate(raw)
    store = ModelStore(tmp_path / "models")
    store.ensure()
    m = load_manifest(CATALOGUE_DIR / "whisper-base.toml")
    store.manifest_path(m.name, m.version).write_text(dump_manifest(m))
    ms.record(conn, m, ModelStatus.ACTIVE)
    immich = MockImmich(n_images=3, n_videos=len(SAYS))
    vids = immich.asset_ids()[3:]
    for i, aid in enumerate(vids):
        immich.videos[aid] = b"made-up video %d" % i
    client = make_client(c2, c2.instance("main"), breaker=breaker, transport=immich.transport)
    run_inventory(conn, c2, "main", client, sleep=clock.sleep, clock=clock)
    yield c2, client, immich, vids
    client.close()


def go(conn, c2, client, clock, vids, *, now=NIGHT, ear=None, **kw):  # noqa: ANN001, ANN201
    ear = ear or Ear()
    return sj.run_speech_job(
        conn,
        c2,
        "main",
        client,
        transcribe=ear.transcribe,
        to_wav=ear.to_wav(vids),
        now=lambda: now if not callable(now) else now(),
        sleep=clock.sleep,
        clock=clock,
        **kw,
    )


def test_switched_off_by_default(env, conn, clock):
    c2, client, _, vids = env
    assert kv_get(conn, "describe.on.speech") is None
    with pytest.raises(SwitchedOff):
        go(conn, c2, client, clock, vids)


def test_dry_run_any_time_counts_and_writes_nothing(env, conn, clock, logbuf):
    c2, client, immich, vids = env
    set_on(conn, Kind.SPEECH, True)
    before = {a: immich.description(a) for a in immich.asset_ids()}
    _, res = go(conn, c2, client, clock, vids, now=DAY)
    assert res.state is JobState.DONE
    c = res.report.counts()
    assert c["videos_listened"] == 5 and c["videos_silent"] == 1
    assert c["blocks_added"] == 3 and c["assets_safety_skipped"] == 1
    assert c["pictures_skipped"] == 3
    assert {a: immich.description(a) for a in immich.asset_ids()} == before
    out = logbuf.getvalue()
    for w in WORDS:
        assert w not in out


def test_live_run_only_in_the_night(env, conn, clock):
    c2, client, immich, vids = env
    set_on(conn, Kind.SPEECH, True)
    with pytest.raises(DryRunRequired):
        go(conn, c2, client, clock, vids, live=True)
    go(conn, c2, client, clock, vids, now=DAY)
    ear = Ear()
    job, res = go(conn, c2, client, clock, vids, now=DAY, live=True, ear=ear)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.NIGHT_WINDOW
    assert ear.heard == []
    _, res = go(conn, c2, client, clock, vids, live=True, job_id=job)
    assert res.state is JobState.DONE
    assert "\n\n[Siftar: speech]\nWelcome" in immich.description(vids[0])
    assert "[Siftar" not in immich.description(vids[1])  # nothing said
    assert state.counts(conn, None, Kind.SPEECH)["blocks"] == 3
    # The video with a child in its words: held, nothing written.
    assert safety.held(conn, "main", vids[3]) and "[Siftar" not in immich.description(vids[3])
    # Pictures are never touched.
    for a in immich.asset_ids()[:3]:
        assert "[Siftar" not in immich.description(a)


def test_night_ending_pauses_and_resumes(env, conn, clock):
    c2, client, _, vids = env
    set_on(conn, Kind.SPEECH, True)
    go(conn, c2, client, clock, vids, now=DAY)
    times = iter([NIGHT] * 4 + [dt.datetime(2026, 12, 20, 6, 0, tzinfo=UTC)] * 50)
    job, res = go(conn, c2, client, clock, vids, now=lambda: next(times), live=True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.NIGHT_WINDOW
    done = state.counts(conn, None, Kind.SPEECH)["blocks"]
    assert done < 3
    _, res = go(conn, c2, client, clock, vids, live=True, job_id=job)
    assert res.state is JobState.DONE and state.counts(conn, None, Kind.SPEECH)["blocks"] == 3


def test_held_videos_are_never_downloaded(env, conn, clock):
    c2, client, _, vids = env
    set_on(conn, Kind.SPEECH, True)
    with tx(conn):
        safety.hold(conn, "main", vids[0], "caption")
    ear = Ear()
    go(conn, c2, client, clock, vids, ear=ear)
    assert 0 not in ear.heard and ear.heard


def test_tools_missing_pauses(env, conn, clock):
    c2, client, _, _ = env
    set_on(conn, Kind.SPEECH, True)
    raw = c2.model_dump(mode="json")
    raw["speech"]["whisper_cli"] = "/nonexistent/whisper-cli"
    c3 = Config.model_validate(raw)
    _, res = sj.run_speech_job(conn, c3, "main", client, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.WHISPER_MISSING


def test_no_sound_track_counts_and_is_not_retried(env, conn, clock):
    c2, client, _, vids = env
    set_on(conn, Kind.SPEECH, True)
    ear = Ear()
    _, res = go(conn, c2, client, clock, vids, ear=ear)

    class Mute(Ear):
        def to_wav(self, ids):  # noqa: ANN001, ANN201
            return lambda asset_id: b""

    _, res = go(conn, c2, client, clock, vids, ear=Mute())
    assert res.report.counts()["videos_no_sound"] == 5
    assert res.state is JobState.DONE


def test_long_transcripts_are_capped(env, conn, clock):
    c2, client, immich, vids = env
    set_on(conn, Kind.SPEECH, True)

    class Chatty(Ear):
        def transcribe(self, w: bytes) -> list[str]:
            return ["Words and more words."] * 1000

    go(conn, c2, client, clock, vids, ear=Chatty())
    go(conn, c2, client, clock, vids, ear=Chatty(), live=True)
    block = immich.description(vids[0]).split("[Siftar: speech]", 1)[1]
    assert len(block) < c2.speech.max_chars + 20


def test_switching_off_mid_run_pauses(env, conn, clock):
    c2, client, _, vids = env
    set_on(conn, Kind.SPEECH, True)

    class Off(Ear):
        def transcribe(self, w: bytes) -> list[str]:
            set_on(conn, Kind.SPEECH, False)
            return super().transcribe(w)

    _, res = go(conn, c2, client, clock, vids, ear=Off())
    assert res.state is JobState.PAUSED and res.reason is PauseReason.OPERATOR


def test_undo_takes_speech_back_out(env, conn, clock):
    c2, client, immich, vids = env
    set_on(conn, Kind.SPEECH, True)
    immich.set_description(vids[2], "my own words")
    user = {a: immich.description(a) for a in immich.asset_ids()}
    go(conn, c2, client, clock, vids)
    job, _ = go(conn, c2, client, clock, vids, live=True)
    assert immich.description(vids[2]).startswith("my own words\n\n[Siftar: speech]")
    _, res = run_undo(conn, c2, "main", client, job, live=True, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE
    held = vids[3]
    assert {a: immich.description(a) for a in immich.asset_ids() if a != held} == {
        a: d for a, d in user.items() if a != held
    }


# -- every night, the worker, the API ------------------------------------------------------


def test_nightly_queues_only_with_a_dry_run(env, conn, clock):
    c2, client, _, vids = env
    assert sj.tend(conn, c2, now=lambda: NIGHT) is None  # switched off
    set_on(conn, Kind.SPEECH, True)
    sj.set_nightly(conn, True)
    assert sj.tend(conn, c2, now=lambda: NIGHT) is None  # no dry run yet
    go(conn, c2, client, clock, vids, now=DAY)
    assert sj.tend(conn, c2, now=lambda: DAY) is None  # daytime
    jid = sj.tend(conn, c2, now=lambda: NIGHT)
    assert jid is not None
    row = conn.execute("SELECT kind, mode, state FROM jobs WHERE id = ?", (jid,)).fetchone()
    assert row["kind"] == "speech" and row["mode"] == "live" and row["state"] == "pending"
    assert sj.tend(conn, c2, now=lambda: NIGHT) is None  # one at a time


def test_worker_waits_when_settings_changed(env, conn):
    from siftar import worker

    c2, client, _, _ = env
    job = create_job(conn, JobKind.SPEECH, JobMode.DRY_RUN, instance="main")
    worker.run_one(conn, c2, client_factory=lambda c, i: client)
    row = conn.execute("SELECT state, pause_reason FROM jobs WHERE id = ?", (job,)).fetchone()
    assert row["state"] == "paused" and row["pause_reason"] == "rules_changed"
    set_on(conn, Kind.SPEECH, True)
    live = create_job(
        conn, JobKind.SPEECH, JobMode.LIVE, instance="main", rules_version=sj.version(conn, c2)
    )
    raw = c2.model_dump(mode="json")
    raw["speech"]["language"] = "de"
    worker.run_one(conn, Config.model_validate(raw), client_factory=lambda c, i: client)
    row = conn.execute("SELECT state, pause_reason FROM jobs WHERE id = ?", (live,)).fetchone()
    assert row["state"] == "paused" and row["pause_reason"] == "rules_changed"


def test_api_switches_and_jobs(env, conn):
    from starlette.testclient import TestClient

    from siftar.api.app import create_app

    c2, _, _, _ = env
    key = "k" * 24
    auth = {"authorization": f"Bearer {key}"}
    with TestClient(create_app(c2, admin_key=key)) as http:
        sp = http.get("/api/text", headers=auth).json()["speech"]
        assert sp["on"] is False and sp["nightly"] is False and sp["window"] == "01:00-06:00"
        assert sp["model"] == "whisper-base" and "tools" in sp
        r = http.post("/api/jobs", headers=auth, json={"kind": "speech", "instance": "main"})
        assert r.status_code == 409 and r.json()["error"] == "speech_off"
        r = http.post("/api/text/speech", headers=auth, json={"nightly": True})
        assert r.status_code == 409
        r = http.post("/api/text/speech", headers=auth, json={"on": True, "nightly": True})
        assert r.json()["speech"]["on"] and r.json()["speech"]["nightly"]
        r = http.post("/api/jobs", headers=auth, json={"kind": "speech", "instance": "main"})
        assert r.status_code == 201
        r = http.post("/api/text/speech", headers=auth, json={"on": False})
        assert not r.json()["speech"]["nightly"]
        audit = [
            a for (a,) in conn.execute("SELECT action FROM audit WHERE action LIKE 'speech.%'")
        ]
        assert "speech.nightly_on" in audit and "speech.off" in audit
        assert utcnow()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_download_errors_fail_and_retry_not_no_sound(env, conn, clock):
    """Only ffmpeg's own failure counts as "no sound"; an Immich error while
    streaming the video fails the item, so it is tried again later."""
    c2, client, immich, vids = env
    set_on(conn, Kind.SPEECH, True)
    for a in vids:
        immich.videos.pop(a, None)  # the server has no playback file: 404
    _, res = sj.run_speech_job(
        conn,
        c2,
        "main",
        client,
        transcribe=Ear().transcribe,
        now=lambda: NIGHT,
        sleep=clock.sleep,
        clock=clock,
    )
    c = res.report.counts()
    assert c.get("videos_no_sound", 0) == 0 and c.get("videos_listened", 0) == 0
    failed = conn.execute(
        "SELECT COUNT(*) FROM assets WHERE instance = 'main' AND type = 'video'"
        " AND status = 'failed' AND next_retry IS NOT NULL"
    ).fetchone()[0]
    assert failed == len(vids)
    assert state.counts(conn, None, Kind.SPEECH)["blocks"] == 0
