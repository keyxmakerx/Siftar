"""Describing pictures overnight into a Siftar block of the description.

Pictures are generated flat colours. The "model" is a stand-in that answers
by colour, or a tiny fake llama-server (a Python script on a unix socket).
No real photos are used and no real description exists anywhere.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import sys
import textwrap
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image

from siftar.captions import lease as L
from siftar.captions import nightly, window
from siftar.captions.client import CaptionClient, CaptionError
from siftar.captions.job import run_caption_job, set_nightly
from siftar.captions.job import version as caption_version
from siftar.captions.server import Supervisor, command, resolve
from siftar.config import Config
from siftar.db import kv_get, tx, utcnow
from siftar.describe import state
from siftar.describe.blocks import Kind
from siftar.describe.job import DryRunRequired, SwitchedOff, set_on
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobKind, JobMode, JobState, create_job
from siftar.models import store as ms
from siftar.models.catalogue import CATALOGUE_DIR
from siftar.models.manifest import Manifest, dump_manifest, load_manifest
from siftar.models.store import ModelStatus, ModelStore
from siftar.rails import PauseReason, RailTripped
from siftar.tagging import safety
from siftar.testing.mock_immich import MockImmich
from siftar.undo import run_undo

UTC = dt.UTC

# What the stand-in "sees" in picture i (by its red value, i * 40). Plain words only.
SAYS = {
    0: "A red sign on a brick wall.",
    1: "A blue door with a round handle.",
    2: "",
    3: "A green field under a grey sky.",
    4: "A cat asleep on a sofa.",
    5: "A kid riding a bike.",  # trips the minor-safety word list
}
WORDS = ["brick", "handle", "field", "sofa", "riding"]


def png(color, size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class StandIn:
    def __init__(self) -> None:
        self.calls = 0

    def caption(self, jpeg: bytes) -> str:
        self.calls += 1
        r = Image.open(io.BytesIO(jpeg)).convert("RGB").getpixel((0, 0))[0]
        return SAYS.get(round(r / 40), "")

    def close(self) -> None:
        pass


# -- the night window -------------------------------------------------------------


def at(s: str, tz: str = "UTC") -> dt.datetime:
    from zoneinfo import ZoneInfo

    return dt.datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(tz)).astimezone(UTC)


def test_window_inside_and_outside():
    w = "01:00-06:00"
    assert window.current(at("2026-12-20T00:59"), w, "UTC") is None
    n = window.current(at("2026-12-20T01:00"), w, "UTC")
    assert n is not None and n.end == at("2026-12-20T06:00")
    assert window.current(at("2026-12-20T05:59"), w, "UTC") is not None
    assert window.current(at("2026-12-20T06:00"), w, "UTC") is None
    assert window.next_start(at("2026-12-20T07:00"), w, "UTC") == at("2026-12-21T01:00")


def test_window_crossing_midnight():
    w = "22:00-06:00"
    assert window.current(at("2026-12-20T21:59"), w, "UTC") is None
    late = window.current(at("2026-12-20T23:30"), w, "UTC")
    early = window.current(at("2026-12-21T03:00"), w, "UTC")
    assert late is not None and late == early
    assert late.start == at("2026-12-20T22:00") and late.end == at("2026-12-21T06:00")
    assert window.current(at("2026-12-21T06:00"), w, "UTC") is None
    assert window.next_start(at("2026-12-21T12:00"), w, "UTC") == at("2026-12-21T22:00")


def test_window_over_clock_changes():
    tz = "Europe/Berlin"
    # Clocks go forward at 02:00 on 29 March 2026: that night is an hour shorter.
    spring = window.current(at("2026-03-29T01:30", tz), "01:00-06:00", tz)
    assert spring is not None and spring.end - spring.start == dt.timedelta(hours=4)
    # Back at 03:00 on 25 October 2026: an hour longer, and never counted twice.
    autumn = window.current(at("2026-10-25T04:00", tz), "01:00-06:00", tz)
    assert autumn is not None and autumn.end - autumn.start == dt.timedelta(hours=6)
    # A window across midnight over the change.
    n = window.current(at("2026-03-29T03:30", tz), "22:00-06:00", tz)
    assert n is not None and n.end - n.start == dt.timedelta(hours=7)
    # Every minute of a week is either in exactly one night or none.
    t = at("2026-03-25T00:00", tz)
    for _ in range(7 * 24 * 4):
        n = window.current(t, "22:00-06:00", tz)
        if n is not None:
            assert n.start <= t < n.end
        t += dt.timedelta(minutes=15)


def test_window_settings_are_checked():
    from pydantic import ValidationError

    from siftar.config import CaptionsConfig

    for bad in ("25:00-06:00", "01:00-01:00", "1:00-6:00", "01:60-02:00"):
        with pytest.raises(ValidationError):
            CaptionsConfig(window=bad)
    assert CaptionsConfig(window="22:00-06:00").window == "22:00-06:00"


# -- the shared files ---------------------------------------------------------------


def test_lease_round_trip_and_refusals(tmp_path):
    lease = L.Lease("smolvlm2-2b", "1.0.0", "vulkan", 123.5)
    L.write_lease(tmp_path, lease)
    assert L.read_lease(tmp_path) == lease
    bad = [
        {"model": "../etc", "version": "1", "backend": "cpu", "until": 1},
        {"model": "/models/x", "version": "1", "backend": "cpu", "until": 1},
        {"model": "a", "version": "../1", "backend": "cpu", "until": 1},
        {"model": "a", "version": "1", "backend": "cuda", "until": 1},
        {"model": "a", "version": "1", "backend": "cpu", "until": True},
        {"model": "a", "version": "1", "backend": "cpu", "until": 1, "path": "/x"},
    ]
    for b in bad:
        (tmp_path / L.WANT).write_text(json.dumps(b))
        assert L.read_lease(tmp_path) is None
    (tmp_path / L.WANT).write_text("x" * (L.MAX_BYTES + 1))
    assert L.read_lease(tmp_path) is None
    (tmp_path / L.WANT).unlink()
    (tmp_path / "elsewhere.json").write_text(json.dumps(bad[0] | {"model": "a"}))
    (tmp_path / L.WANT).symlink_to(tmp_path / "elsewhere.json")
    assert L.read_lease(tmp_path) is None


def test_status_fields_are_checked(tmp_path):
    (tmp_path / L.STATUS).write_text(
        json.dumps({"state": "ready", "model": "A B /x", "code": "Has Spaces!", "restarts": "2"})
    )
    st = L.read_status(tmp_path)
    assert st is not None and st.model == "" and st.code == "" and st.restarts == 0
    (tmp_path / L.STATUS).write_text(json.dumps({"state": "dancing"}))
    assert L.read_status(tmp_path) is None


# -- manifests ----------------------------------------------------------------------


def _cap_manifest(**over) -> dict:
    base = {
        "name": "tiny-cap",
        "version": "1.0.0",
        "task": "caption",
        "format": "gguf",
        "output": "text",
        "license": "apache-2.0",
        "source": {"repo": "example/tiny-cap", "revision": "0" * 40},
        "files": [
            {"path": "model.gguf", "role": "model"},
            {"path": "mmproj.gguf", "role": "projector"},
        ],
    }
    base.update(over)
    return base


def test_caption_manifest_rules():
    Manifest.model_validate(_cap_manifest())
    with pytest.raises(ValueError):
        Manifest.model_validate(_cap_manifest(files=[{"path": "model.gguf", "role": "model"}]))
    with pytest.raises(ValueError):
        Manifest.model_validate(_cap_manifest(output="multilabel"))
    with pytest.raises(ValueError):
        Manifest.model_validate(
            _cap_manifest(
                format="onnx",
                files=[
                    {"path": "m.onnx", "role": "model"},
                    {"path": "p.gguf", "role": "projector"},
                ],
            )
        )
    with pytest.raises(ValueError):  # pickle-capable weights are never allowed
        Manifest.model_validate(
            _cap_manifest(
                files=[{"path": "m.gguf", "role": "model"}, {"path": "p.bin", "role": "projector"}]
            )
        )


def test_catalogue_describer_is_pinned_with_licence():
    m = load_manifest(CATALOGUE_DIR / "smolvlm2-2b.toml")
    assert m.task.value == "caption" and m.license == "apache-2.0" and m.locked
    assert len(m.source.revision) == 40
    assert all(f.sha256 and f.bytes for f in m.files)
    assert "smolvlm2-2b" in (Path(__file__).parents[1] / "docs" / "models.md").read_text()


# -- the captioner service ----------------------------------------------------------

FAKE_SERVER = textwrap.dedent(
    """\
    #!{python}
    import json, os, socketserver, sys
    from http.server import BaseHTTPRequestHandler
    args = sys.argv[1:]
    sock = args[args.index("--host") + 1]
    mode = open(os.path.join(os.path.dirname(sys.argv[0]), "mode")).read().strip()
    with open(os.path.join(os.path.dirname(sys.argv[0]), "args.json"), "w") as fh:
        json.dump(args, fh)
    if mode == "crash":
        sys.exit(3)
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def address_string(self):
            return "local"
        def do_GET(self):
            self.send_response(200 if self.path == "/health" else 404)
            self.send_header("content-length", "2")
            self.end_headers()
            self.wfile.write(b"{{}}")
        def do_POST(self):
            n = int(self.headers["content-length"])
            json.loads(self.rfile.read(n))
            text = "" if mode == "empty" else "A circle, square or triangle on white."
            body = json.dumps({{"choices": [{{"message": {{"content": text}}}}]}}).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    class S(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
    S(sock, H).serve_forever()
    """
)


def install_tiny_captioner(root: Path) -> Manifest:
    store = ModelStore(root)
    store.ensure()
    m0 = Manifest.model_validate(_cap_manifest())
    d = store.final_dir(m0)
    d.mkdir(parents=True, exist_ok=True)
    files = []
    for f in m0.files:
        data = b"GGUF\x03\x00\x00\x00" + f.path.encode() * 8
        (d / f.path).write_bytes(data)
        files.append(
            {
                "path": f.path,
                "role": f.role.value,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
            }
        )
    m = m0.model_copy(update={"files": [type(m0.files[0]).model_validate(x) for x in files]})
    store.manifest_path(m.name, m.version).write_text(dump_manifest(m))
    return store.get_manifest(m.name, m.version)


@pytest.fixture
def sup_cfg(cfg, tmp_path):
    # A short folder: unix socket paths are limited to about 100 bytes.
    import tempfile

    run = Path(tempfile.mkdtemp(prefix="cap", dir="/tmp"))
    bindir = tmp_path / "llama"
    bindir.mkdir()
    exe = bindir / "llama-server"
    exe.write_text(FAKE_SERVER.format(python=sys.executable))
    exe.chmod(0o755)
    (bindir / "mode").write_text("ok")
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    raw["accel"]["llama_cpp"] = {"cpu": str(bindir)}
    raw["captions"].update(run_dir=str(run), start_timeout_s=20, model="tiny-cap")
    c = Config.model_validate(raw)
    install_tiny_captioner(tmp_path / "models")
    yield c, bindir
    for p in run.iterdir():
        p.unlink()
    run.rmdir()


def test_supervisor_starts_tests_and_stops(sup_cfg, logbuf):
    c, bindir = sup_cfg
    sup = Supervisor(c)
    run = c.captions.run_dir
    try:
        sup.step()
        assert L.read_status(run) is None  # nothing asked for yet
        L.write_lease(run, L.Lease("tiny-cap", "1.0.0", "vulkan", time.time() + 600))
        sup.step()
        st = L.read_status(run)
        assert st is not None and st.state == "ready" and st.model == "tiny-cap@1.0.0"
        assert st.backend == "cpu"  # no Vulkan build here: the CPU one
        args = json.loads((bindir / "args.json").read_text())
        # Files come from the model store, and the server only listens on the socket.
        assert args[args.index("--host") + 1] == str(run / L.SOCK)
        assert args[args.index("-m") + 1].startswith(str(c.models.dir))
        assert args[args.index("-np") + 1] == "1" and "--offline" in args
        assert args[args.index("--cache-ram") + 1] == "0"
        with CaptionClient(run) as cl:
            assert cl.healthy()
        L.drop_lease(run)
        sup.step()
        assert L.read_status(run).state == "stopped"
        assert sup.proc is None and not (run / L.SOCK).exists()
    finally:
        sup.stop()
    out = logbuf.getvalue()
    assert "triangle on white" not in out and "captioner.ready" in out


def test_supervisor_expired_lease_stops(sup_cfg):
    c, _ = sup_cfg
    now = [time.time()]
    sup = Supervisor(c, clock=lambda: now[0], sleep=lambda s: time.sleep(0.05))
    run = c.captions.run_dir
    try:
        L.write_lease(run, L.Lease("tiny-cap", "1.0.0", "cpu", now[0] + 60))
        sup.step()
        assert L.read_status(run).state == "ready"
        now[0] += 61
        sup.step()
        assert L.read_status(run).state == "stopped" and sup.proc is None
    finally:
        sup.stop()


def test_supervisor_refuses_unknown_or_changed_models(sup_cfg, logbuf):
    c, _ = sup_cfg
    run = c.captions.run_dir
    sup = Supervisor(c)
    L.write_lease(run, L.Lease("not-there", "1.0.0", "cpu", time.time() + 600))
    sup.step()
    assert L.read_status(run).code == "model_unknown" and sup.proc is None
    # A file changed on disk after it was checked in.
    m = ModelStore(c.models.dir).get_manifest("tiny-cap", "1.0.0")
    p = ModelStore(c.models.dir).final_dir(m) / "model.gguf"
    p.write_bytes(b"GGUF" + b"changed" * 4)
    L.write_lease(run, L.Lease("tiny-cap", "1.0.0", "cpu", time.time() + 600))
    sup.step()
    assert L.read_status(run).code == "model_not_verified" and sup.proc is None
    assert "captioner.refused" in logbuf.getvalue()


def test_resolve_refuses_non_caption_models_and_links(sup_cfg, tmp_path):
    c, _ = sup_cfg
    store = ModelStore(c.models.dir)
    m = store.get_manifest("tiny-cap", "1.0.0")
    d = store.final_dir(m)
    real = d / "model.gguf"
    outside = tmp_path / "outside.gguf"
    outside.write_bytes(real.read_bytes())
    real.unlink()
    real.symlink_to(outside)
    from siftar.captions.server import Refused

    with pytest.raises(Refused) as e:
        resolve(store, L.Lease("tiny-cap", "1.0.0", "cpu", 0))
    assert e.value.code in ("outside_store", "model_not_verified")


def test_supervisor_self_test_must_pass(sup_cfg):
    c, bindir = sup_cfg
    (bindir / "mode").write_text("empty")
    run = c.captions.run_dir
    sup = Supervisor(c)
    try:
        L.write_lease(run, L.Lease("tiny-cap", "1.0.0", "cpu", time.time() + 600))
        sup.step()
        st = L.read_status(run)
        assert st.state == "failed" and st.code == "self_test_failed" and sup.proc is None
        sup.step()  # the same lease is not retried over and over
        assert L.read_status(run).code == "self_test_failed"
    finally:
        sup.stop()


def test_supervisor_counts_crashes(sup_cfg, logbuf):
    c, bindir = sup_cfg
    run = c.captions.run_dir
    sup = Supervisor(c)
    try:
        L.write_lease(run, L.Lease("tiny-cap", "1.0.0", "cpu", time.time() + 600))
        sup.step()
        assert L.read_status(run).state == "ready"
        (bindir / "mode").write_text("crash")
        sup.proc.kill()
        sup.proc.wait()
        sup.step()  # restarted once; this build now exits at once
        sup.step()  # and it is not retried for the same lease
        st = L.read_status(run)
        assert st.state == "failed" and st.code in ("crashed", "start_failed")
        assert st.restarts >= 1
    finally:
        sup.stop()
    assert "captioner.exited" in logbuf.getvalue() and "exit_code" in logbuf.getvalue()


def test_command_cpu_has_no_gpu_layers(cfg, tmp_path):
    a = command(
        cfg,
        Path("/x/llama-server"),
        Path("/m/a.gguf"),
        Path("/m/p.gguf"),
        Path("/r/s.sock"),
        gpu=False,
    )
    assert a[a.index("-ngl") + 1] == "0" and "--no-mmproj-offload" in a
    g = command(
        cfg,
        Path("/x/llama-server"),
        Path("/m/a.gguf"),
        Path("/m/p.gguf"),
        Path("/r/s.sock"),
        gpu=True,
    )
    assert g[g.index("-ngl") + 1] != "0"


# -- the client ---------------------------------------------------------------------


def test_client_answers_and_failures(tmp_path):
    def answer(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert body["temperature"] == 0 and body["messages"][0]["content"][0]["type"] == "image_url"
        return httpx.Response(200, json={"choices": [{"message": {"content": "A box."}}]})

    with CaptionClient(tmp_path, transport=httpx.MockTransport(answer)) as c:
        assert c.caption(b"jpeg") == "A box."
    with CaptionClient(tmp_path, transport=httpx.MockTransport(lambda r: httpx.Response(503))) as c:
        with pytest.raises(RailTripped):
            c.caption(b"jpeg")
    with CaptionClient(
        tmp_path, transport=httpx.MockTransport(lambda r: httpx.Response(200, text="x"))
    ) as c:
        with pytest.raises(CaptionError):
            c.caption(b"jpeg")
    with CaptionClient(tmp_path) as c:  # nothing listening on the socket
        with pytest.raises(RailTripped):
            c.caption(b"jpeg")
        assert not c.healthy()


# -- the job ------------------------------------------------------------------------

NIGHT = at("2026-12-20T02:00")
DAY = at("2026-12-20T12:00")


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    import tempfile

    run = Path(tempfile.mkdtemp(prefix="capj", dir="/tmp"))
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    raw["siftar"]["batch_size"] = 4
    raw["captions"].update(run_dir=str(run), timezone="UTC", start_timeout_s=0.01)
    c2 = Config.model_validate(raw)
    store = ModelStore(tmp_path / "models")
    store.ensure()
    m = load_manifest(CATALOGUE_DIR / "smolvlm2-2b.toml")
    store.manifest_path(m.name, m.version).write_text(dump_manifest(m))
    ms.record(conn, m, ModelStatus.ACTIVE)
    L.write_status(run, L.Status("ready", model=m.key, backend="cpu"))
    immich = MockImmich(n_images=len(SAYS), n_videos=2)
    for i, aid in enumerate(immich.asset_ids()[: len(SAYS)]):
        immich.previews[aid] = png((i * 40, 200, 200))
    client = make_client(c2, c2.instance("main"), breaker=breaker, transport=immich.transport)
    run_inventory(conn, c2, "main", client, sleep=clock.sleep, clock=clock)
    yield c2, client, immich
    client.close()
    for p in run.iterdir():
        p.unlink()
    run.rmdir()


def go(conn, c2, client, clock, *, now=NIGHT, cap=None, **kw):  # noqa: ANN001, ANN201
    return run_caption_job(
        conn,
        c2,
        "main",
        client,
        caption_client=cap or StandIn(),
        now=lambda: now if not callable(now) else now(),
        sleep=clock.sleep,
        clock=clock,
        **kw,
    )


def test_switched_off_by_default(env, conn, clock):
    c2, client, _ = env
    assert kv_get(conn, "describe.on.caption") is None
    with pytest.raises(SwitchedOff):
        go(conn, c2, client, clock)


def test_dry_run_any_time_counts_and_writes_nothing(env, conn, clock, logbuf):
    c2, client, immich = env
    set_on(conn, Kind.CAPTION, True)
    before = {a: immich.description(a) for a in immich.asset_ids()}
    _, res = go(conn, c2, client, clock, now=DAY)
    assert res.state is JobState.DONE
    c = res.report.counts()
    assert c["assets_read"] == 6 and c["blocks_added"] == 4 and c["assets_safety_skipped"] == 1
    assert c["videos_skipped"] == 2
    assert {a: immich.description(a) for a in immich.asset_ids()} == before
    out = logbuf.getvalue()
    for w in WORDS:
        assert w not in out
    # The lease is dropped once the job ends.
    assert L.read_lease(c2.captions.run_dir) is None


def test_one_unusable_answer_fails_only_that_picture(env, conn, clock):
    c2, client, _ = env

    class Odd(StandIn):
        def caption(self, jpeg: bytes) -> str:
            text = super().caption(jpeg)
            if self.calls == 2:
                raise CaptionError()
            return text

    set_on(conn, Kind.CAPTION, True)
    cap = Odd()
    _, res = go(conn, c2, client, clock, now=DAY, cap=cap)
    assert res.state is JobState.DONE and cap.calls >= 6
    assert res.report.counts()["assets_read"] == 5


def test_unusable_answers_in_a_row_pause_the_run(env, conn, clock):
    c2, client, _ = env

    class Broken(StandIn):
        def caption(self, jpeg: bytes) -> str:
            super().caption(jpeg)
            raise CaptionError()

    set_on(conn, Kind.CAPTION, True)
    cap = Broken()
    _, res = go(conn, c2, client, clock, now=DAY, cap=cap)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.CAPTION_ANSWERS
    assert cap.calls == 5


def test_live_run_only_in_the_night(env, conn, clock):
    c2, client, immich = env
    set_on(conn, Kind.CAPTION, True)
    with pytest.raises(DryRunRequired):
        go(conn, c2, client, clock, live=True)
    go(conn, c2, client, clock, now=DAY)
    cap = StandIn()
    job, res = go(conn, c2, client, clock, now=DAY, live=True, cap=cap)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.NIGHT_WINDOW
    assert cap.calls == 0
    _, res = go(conn, c2, client, clock, live=True, job_id=job)
    assert res.state is JobState.DONE
    first = immich.asset_ids()[0]
    assert "[Siftar: description]" in immich.description(first)
    assert state.counts(conn, None, Kind.CAPTION)["blocks"] == 4
    # The kid picture: held, nothing written, Siftar's tags off.
    kid = immich.asset_ids()[5]
    assert safety.held(conn, "main", kid) and "[Siftar" not in immich.description(kid)


def test_night_ending_pauses_and_drops_the_lease(env, conn, clock):
    c2, client, immich = env
    set_on(conn, Kind.CAPTION, True)
    go(conn, c2, client, clock, now=DAY)
    times = iter([NIGHT] * 4 + [at("2026-12-20T06:00")] * 50)
    job, res = go(conn, c2, client, clock, now=lambda: next(times), live=True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.NIGHT_WINDOW
    assert L.read_lease(c2.captions.run_dir) is None
    done = state.counts(conn, None, Kind.CAPTION)["blocks"]
    assert 0 < done < 4
    # The next night picks it up where it stopped.
    _, res = go(conn, c2, client, clock, live=True, job_id=job)
    assert res.state is JobState.DONE and state.counts(conn, None, Kind.CAPTION)["blocks"] == 4


def test_held_pictures_never_reach_the_model(env, conn, clock):
    c2, client, immich = env
    set_on(conn, Kind.CAPTION, True)
    ids = immich.asset_ids()
    with tx(conn):
        safety.hold(conn, "main", ids[0], "ocr")
    seen: list[int] = []

    class Spy(StandIn):
        def caption(self, jpeg: bytes) -> str:
            seen.append(round(Image.open(io.BytesIO(jpeg)).getpixel((0, 0))[0] / 40))
            return super().caption(jpeg)

    go(conn, c2, client, clock, cap=Spy())
    assert 0 not in seen and seen


def test_captioner_not_ready_pauses(env, conn, clock):
    c2, client, _ = env
    set_on(conn, Kind.CAPTION, True)
    L.write_status(c2.captions.run_dir, L.Status("stopped"))
    _, res = go(conn, c2, client, clock)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.CAPTIONER_NOT_READY
    L.write_status(
        c2.captions.run_dir, L.Status("failed", model="smolvlm2-2b@1.0.0", code="self_test_failed")
    )
    _, res = go(conn, c2, client, clock)
    assert res.reason is PauseReason.CAPTIONER_NOT_READY
    assert res.report.counts().get("captioner.self_test_failed") == 1


def test_switching_off_mid_run_pauses(env, conn, clock):
    c2, client, _ = env
    set_on(conn, Kind.CAPTION, True)

    class Off(StandIn):
        def caption(self, jpeg: bytes) -> str:
            set_on(conn, Kind.CAPTION, False)
            return super().caption(jpeg)

    _, res = go(conn, c2, client, clock, cap=Off())
    assert res.state is JobState.PAUSED and res.reason is PauseReason.OPERATOR


def test_undo_takes_descriptions_back_out(env, conn, clock):
    c2, client, immich = env
    set_on(conn, Kind.CAPTION, True)
    ids = immich.asset_ids()
    immich.set_description(ids[1], "my own words")
    user = {a: immich.description(a) for a in ids}
    go(conn, c2, client, clock)
    job, _ = go(conn, c2, client, clock, live=True)
    assert immich.description(ids[1]).startswith("my own words\n\n[Siftar: description]")
    _, res = run_undo(conn, c2, "main", client, job, live=True, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE
    assert {a: immich.description(a) for a in ids} == user


# -- every night --------------------------------------------------------------------


def test_nightly_queues_and_resumes(env, conn, clock):
    c2, client, _ = env
    assert nightly.tend(conn, c2, now=lambda: NIGHT) is None  # switched off
    set_on(conn, Kind.CAPTION, True)
    set_nightly(conn, True)
    assert nightly.tend(conn, c2, now=lambda: NIGHT) is None  # no dry run yet
    go(conn, c2, client, clock, now=DAY)
    assert nightly.tend(conn, c2, now=lambda: DAY) is None  # daytime
    jid = nightly.tend(conn, c2, now=lambda: NIGHT)
    assert jid is not None
    row = conn.execute("SELECT mode, state, params FROM jobs WHERE id = ?", (jid,)).fetchone()
    assert row["mode"] == "live" and row["state"] == "pending"
    assert nightly.tend(conn, c2, now=lambda: NIGHT) is None  # one at a time
    # It ran into the end of the night and paused: next night it is resumed.
    with tx(conn):
        conn.execute(
            "UPDATE jobs SET state = 'paused', pause_reason = 'night_window' WHERE id = ?", (jid,)
        )
    assert nightly.tend(conn, c2, now=lambda: DAY) is None
    assert nightly.tend(conn, c2, now=lambda: NIGHT + dt.timedelta(days=1)) == jid
    assert conn.execute("SELECT state FROM jobs WHERE id = ?", (jid,)).fetchone()[0] == "pending"


def test_written_job_waits_for_the_night_without_every_night(env, conn, clock):
    c2, client, _ = env
    set_on(conn, Kind.CAPTION, True)
    go(conn, c2, client, clock, now=DAY)
    job, res = go(conn, c2, client, clock, now=DAY, live=True)
    assert res.reason is PauseReason.NIGHT_WINDOW
    assert nightly.tend(conn, c2, now=lambda: NIGHT) == job


def test_worker_waits_when_switched_off_or_settings_changed(env, conn):
    from siftar import worker

    c2, client, _ = env
    job = create_job(conn, JobKind.CAPTION, JobMode.DRY_RUN, instance="main")
    worker.run_one(conn, c2, client_factory=lambda c, i: client)
    row = conn.execute("SELECT state, pause_reason FROM jobs WHERE id = ?", (job,)).fetchone()
    assert row["state"] == "paused" and row["pause_reason"] == "rules_changed"
    set_on(conn, Kind.CAPTION, True)
    live = create_job(
        conn,
        JobKind.CAPTION,
        JobMode.LIVE,
        instance="main",
        rules_version=caption_version(conn, c2),
    )
    raw = c2.model_dump(mode="json")
    raw["captions"]["max_chars"] = 50
    worker.run_one(conn, Config.model_validate(raw), client_factory=lambda c, i: client)
    row = conn.execute("SELECT state, pause_reason FROM jobs WHERE id = ?", (live,)).fetchone()
    assert row["state"] == "paused" and row["pause_reason"] == "rules_changed"


# -- the API ------------------------------------------------------------------------


def test_api_switches_and_jobs(env, conn):
    from starlette.testclient import TestClient

    from siftar.api.app import create_app

    c2, _, _ = env
    key = "k" * 24
    auth = {"authorization": f"Bearer {key}"}
    with TestClient(create_app(c2, admin_key=key)) as http:
        cap = http.get("/api/text", headers=auth).json()["caption"]
        assert cap["on"] is False and cap["nightly"] is False and cap["window"] == "01:00-06:00"
        r = http.post("/api/jobs", headers=auth, json={"kind": "caption", "instance": "main"})
        assert r.status_code == 409 and r.json()["error"] == "captions_off"
        r = http.post("/api/text/caption", headers=auth, json={"nightly": True})
        assert r.status_code == 409
        r = http.post("/api/text/caption", headers=auth, json={"on": True, "nightly": True})
        assert r.json()["caption"]["on"] and r.json()["caption"]["nightly"]
        r = http.post("/api/jobs", headers=auth, json={"kind": "caption", "instance": "main"})
        assert r.status_code == 201
        # Switching off also stops every night.
        r = http.post("/api/text/caption", headers=auth, json={"on": False})
        assert not r.json()["caption"]["nightly"]
        r = http.post("/api/text/caption", headers=auth, json={"on": True, "path": "/x"})
        assert r.status_code == 422
        assert os.environ.get("SIFTAR_LOG_STRICT", "") in ("", "1")
        audit = [
            a for (a,) in conn.execute("SELECT action FROM audit WHERE action LIKE 'caption.%'")
        ]
        assert "caption.nightly_on" in audit and "caption.off" in audit
        assert utcnow()
