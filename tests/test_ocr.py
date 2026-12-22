"""Reading text in pictures into a Siftar block of the description.

Pictures are generated (flat colours, or black bars on white); the text a
"model" reads comes from a stand-in reader or from tiny generated ONNX graphs.
No real photos are used, and no real text from a library exists anywhere.
"""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import numpy as np
import pytest
from onnx import TensorProto, helper, save
from PIL import Image

from siftar.config import Config
from siftar.db import kv_get, tx, utcnow
from siftar.describe import blocks, state
from siftar.describe.blocks import Kind
from siftar.describe.job import DryRunRequired, SwitchedOff, set_on
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobKind, JobMode, JobState, create_job
from siftar.leave.guard import UNDO
from siftar.ledger import Action
from siftar.models import store as ms
from siftar.models.catalogue import CATALOGUE_DIR
from siftar.models.manifest import Manifest, dump_manifest, load_manifest
from siftar.models.store import ModelError, ModelStatus, ModelStore
from siftar.ocr import reader as R
from siftar.ocr.job import run_ocr_job
from siftar.ocr.selftest import run_ocr_self_test
from siftar.rails import PauseReason
from siftar.tagging import safety
from siftar.tagging.writer import TagWriter
from siftar.testing.mock_immich import CANARY, MockImmich
from siftar.undo import run_undo

# What the stand-in reader "sees" in picture i (by its red value). Plain words only.
TEXTS = {
    0: ["OPEN", "Daily 9-5"],
    1: ["Exit 12"],
    2: [],
    3: ["Platform 4"],
    4: ["Welcome"],
    5: ["Hello kid"],  # trips the minor-safety word list
}
WORDS = [w for lines in TEXTS.values() for line in lines for w in line.split() if len(w) > 4]


def png(color, size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class StandIn:
    """Reads the picture's red value and answers with TEXTS."""

    def __init__(self, store, m, **kw) -> None:  # noqa: ANN001
        self.calls = 0

    def read(self, img) -> list[str]:  # noqa: ANN001
        self.calls += 1
        return list(TEXTS.get(img.getpixel((0, 0))[0], []))


# -- blocks ----------------------------------------------------------------------


@pytest.mark.parametrize("user", ["", "my words", "line one\nline two\n", "  spaced  \n\n"])
def test_block_round_trip_keeps_user_text_exactly(user):
    with_block = blocks.add(user, Kind.OCR, "EXIT\nPlatform 4")
    found = blocks.find(with_block, Kind.OCR)
    assert len(found) == 1 and found[0].body == "EXIT\nPlatform 4"
    assert with_block.startswith(user)
    assert blocks.remove(with_block, found[0]) == user
    # Another kind's block is untouched by removing this one.
    both = blocks.add(with_block, Kind.CAPTION, "a dog")
    ocr = blocks.find(both, Kind.OCR)[0]
    left = blocks.remove(both, ocr)
    assert left == blocks.add(user, Kind.CAPTION, "a dog")


def test_lookalikes_and_partial_markers_are_not_blocks():
    assert blocks.find("x [Siftar: text in picture]\nA\n[/Siftar]", Kind.OCR) == []
    assert blocks.find("[Siftar: text in picture]\nA\n[/Siftar] more", Kind.OCR) == []
    assert blocks.find("[Siftar: text in picture]\nno end", Kind.OCR) == []


def test_clean_removes_markers_control_and_caps():
    body = blocks.clean(["  a\tb  ", "\x00\x1b[31m", "[/Siftar] x", "[ siftar: y", "", "z" * 900])
    assert "\x00" not in body and "\x1b" not in body
    assert "[/Siftar" not in body and "siftar" not in body.lower()
    assert body.split("\n")[0] == "a b"
    assert all(len(line) <= blocks.MAX_LINE_CHARS for line in body.split("\n"))
    assert len(blocks.clean(["word"] * 2000, max_chars=100)) <= 100


def test_mac_is_keyed_and_not_the_text():
    a = blocks.mac(b"k" * 32, Kind.OCR, "Exit 12")
    assert a != blocks.mac(b"j" * 32, Kind.OCR, "Exit 12")
    assert a != blocks.mac(b"k" * 32, Kind.CAPTION, "Exit 12")
    assert "Exit" not in a and len(a) == 32


# -- manifests -------------------------------------------------------------------


def _ocr_manifest(**over) -> dict:
    raw = {
        "name": "tiny-ocr",
        "version": "1.0.0",
        "task": "ocr",
        "format": "onnx",
        "output": "text",
        "license": "apache-2.0",
        "source": {"repo": "example-org/tiny-ocr", "revision": "0" * 40},
        "files": [
            {"path": "rec.onnx", "role": "model"},
            {"path": "det.onnx", "role": "detector"},
            {"path": "dict.txt", "role": "labels"},
        ],
    }
    raw.update(over)
    return raw


def test_ocr_manifest_rules():
    Manifest.model_validate(_ocr_manifest())
    with pytest.raises(ValueError):
        Manifest.model_validate(_ocr_manifest(files=[{"path": "rec.onnx", "role": "model"}]))
    with pytest.raises(ValueError):
        Manifest.model_validate(_ocr_manifest(output="multilabel"))
    with pytest.raises(ValueError):  # a detector file on a tagger
        Manifest.model_validate(_ocr_manifest(task="tag", output="multilabel"))
    with pytest.raises(ValueError):
        Manifest.model_validate(
            _ocr_manifest(
                files=[*_ocr_manifest()["files"][:2], {"path": "d.bin", "role": "labels"}]
            )
        )


def test_catalogue_text_reader_is_pinned_with_licence():
    m = load_manifest(CATALOGUE_DIR / "paddle-ocr-en.toml")
    assert m.task.value == "ocr" and m.locked and m.license == "apache-2.0"
    assert m.detector_file() is not None and m.labels_file() is not None
    assert load_manifest(CATALOGUE_DIR / "paddle-ocr-en.toml") == Manifest.model_validate(
        __import__("tomllib").loads(dump_manifest(m))
    )


# -- the reader, with tiny generated models --------------------------------------

CHARS = ["a", "b", "c"]


def install_tiny_ocr(root: Path, *, version: str = "1.0.0", reads: str = "ab") -> Manifest:
    """A detector that marks dark pixels as text, and a recogniser that always
    reads ``reads`` (over a 3-letter alphabet)."""
    store = ModelStore(root)
    store.ensure()
    det = helper.make_graph(
        [
            helper.make_node("ReduceMean", ["x", "axes"], ["m"], keepdims=1),
            helper.make_node("Mul", ["m", "k"], ["z"]),
            helper.make_node("Sigmoid", ["z"], ["p"]),
        ],
        "tiny-det",
        [helper.make_tensor_value_info("x", TensorProto.FLOAT, [1, 3, "h", "w"])],
        [helper.make_tensor_value_info("p", TensorProto.FLOAT, [1, 1, "h", "w"])],
        [
            helper.make_tensor("axes", TensorProto.INT64, [1], [1]),
            helper.make_tensor("k", TensorProto.FLOAT, [], [-6.0]),
        ],
    )
    # Logits for 6 steps over [blank, a, b, c, space]: the letters, blanks between.
    classes = len(CHARS) + 2
    steps = []
    for ch in reads:
        steps += [CHARS.index(ch) + 1, 0]
    logits = np.full((1, len(steps), classes), -5.0, dtype=np.float32)
    for t, c in enumerate(steps):
        logits[0, t, c] = 5.0
    probs = np.exp(logits) / np.exp(logits).sum(axis=2, keepdims=True)
    rec = helper.make_graph(
        [
            helper.make_node("ReduceSum", ["x"], ["s"], keepdims=0),
            helper.make_node("Mul", ["s", "zero"], ["z"]),
            helper.make_node("Add", ["c", "z"], ["y"]),
        ],
        "tiny-rec",
        [helper.make_tensor_value_info("x", TensorProto.FLOAT, [1, 3, 48, "w"])],
        [helper.make_tensor_value_info("y", TensorProto.FLOAT, list(probs.shape))],
        [
            helper.make_tensor("zero", TensorProto.FLOAT, [], [0.0]),
            helper.make_tensor("c", TensorProto.FLOAT, list(probs.shape), probs.flatten().tolist()),
        ],
    )
    m0 = Manifest.model_validate(_ocr_manifest(version=version))
    d = store.final_dir(m0)
    d.mkdir(parents=True, exist_ok=True)
    for g, name in ((det, "det.onnx"), (rec, "rec.onnx")):
        model = helper.make_model(g, opset_imports=[helper.make_opsetid("", 18)])
        model.ir_version = 9
        save(model, str(d / name))
    (d / "dict.txt").write_text("".join(c + "\n" for c in CHARS))
    files = []
    for f in m0.files:
        data = (d / f.path).read_bytes()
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


def bars(n: int = 1) -> Image.Image:
    img = Image.new("RGB", (400, 200), (255, 255, 255))
    for i in range(n):
        img.paste((0, 0, 0), (40, 30 + i * 60, 300, 60 + i * 60))
    return img


def test_reader_finds_lines_and_reads_them(tmp_path):
    m = install_tiny_ocr(tmp_path)
    r = R.OcrReader(ModelStore(tmp_path), m)
    assert len(r.boxes(bars(2))) == 2
    assert r.read(bars(2)) == ["ab", "ab"]
    assert r.read(Image.new("RGB", (300, 300), (255, 255, 255))) == []


def test_reader_refuses_changed_files_and_bad_charsets(tmp_path):
    m = install_tiny_ocr(tmp_path)
    store = ModelStore(tmp_path)
    (store.final_dir(m) / "dict.txt").write_text("a\nb\nc\nd\n")
    with pytest.raises(ModelError):
        R.OcrReader(store, m)
    (tmp_path / "x.txt").write_text("ab\ncd\n")
    with pytest.raises(ModelError):
        R.load_charset(tmp_path / "x.txt")


def test_regions_and_reading_order():
    mask = np.zeros((10, 20), bool)
    mask[1:3, 1:5] = True
    mask[1:3, 10:15] = True
    mask[6:8, 2:18] = True
    mask[3, 5] = True  # diagonal touch joins the first region
    found = sorted((y0, x0, y1, x1) for y0, x0, y1, x1, _ in R.regions(mask))
    assert found == [(1, 1, 4, 6), (1, 10, 3, 15), (6, 2, 8, 18)]
    order = R.reading_order([(10, 60, 50, 80), (100, 0, 150, 20), (0, 0, 50, 20)])
    assert order == [(0, 0, 50, 20), (100, 0, 150, 20), (10, 60, 50, 80)]


def test_self_test_passes_only_a_reader_that_reads(tmp_path, conn):
    m = install_tiny_ocr(tmp_path)
    ms.record(conn, m, ModelStatus.VERIFIED)
    res = run_ocr_self_test(conn, ModelStore(tmp_path), m)
    # The tiny reader always says "ab": the phrases don't read back.
    assert not res["passed"] and res["phrases_read"] == 0
    assert ms.status(conn, m.name, m.version) is ModelStatus.HELD

    class Good:
        def read(self, img):  # noqa: ANN001, ANN202
            from siftar.ocr.selftest import PHRASES, phrase_pictures

            for (text, *_), (_, pic) in zip(PHRASES, phrase_pictures(), strict=True):
                if np.array_equal(np.asarray(pic), np.asarray(img)):
                    return [text]
            return []

    ms.record(conn, m, ModelStatus.VERIFIED)
    assert run_ocr_self_test(conn, ModelStore(tmp_path), m, reader=Good())["passed"]


# -- the job ----------------------------------------------------------------------


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    raw["siftar"]["batch_size"] = 4
    raw["routing"]["enabled"] = False  # every picture is read
    c2 = Config.model_validate(raw)
    store = ModelStore(tmp_path / "models")
    store.ensure()
    m = load_manifest(CATALOGUE_DIR / "paddle-ocr-en.toml")
    store.manifest_path(m.name, m.version).write_text(dump_manifest(m))
    ms.record(conn, m, ModelStatus.ACTIVE)
    immich = MockImmich(n_images=len(TEXTS), n_videos=1)
    for i, aid in enumerate(immich.asset_ids()[: len(TEXTS)]):
        immich.previews[aid] = png((i, 200, 200))
    client = make_client(c2, c2.instance("main"), breaker=breaker, transport=immich.transport)
    run_inventory(conn, c2, "main", client, sleep=clock.sleep, clock=clock)
    yield c2, client, immich
    client.close()


def run(conn, c2, client, clock, **kw):  # noqa: ANN001, ANN201
    return run_ocr_job(
        conn, c2, "main", client, reader_factory=StandIn, sleep=clock.sleep, clock=clock, **kw
    )


def db_bytes(conn, data_dir: Path) -> bytes:  # noqa: ANN001
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    return b"".join(p.read_bytes() for p in data_dir.glob("siftar.db*"))


def test_switched_off_by_default(env, conn, clock):
    c2, client, _ = env
    assert kv_get(conn, "describe.on.ocr") is None
    with pytest.raises(SwitchedOff):
        run(conn, c2, client, clock)


def test_dry_run_counts_and_writes_nothing(env, conn, clock, data_dir, logbuf):
    c2, client, immich = env
    set_on(conn, Kind.OCR, True)
    before = {a: immich.description(a) for a in immich.asset_ids()}
    _, res = run(conn, c2, client, clock)
    assert res.state is JobState.DONE
    c = res.report.counts()
    assert c["assets_read"] == 6 and c["blocks_added"] == 4 and c["assets_unchanged"] == 1
    assert c["assets_safety_skipped"] == 1
    assert immich.writes == 0
    assert {a: immich.description(a) for a in immich.asset_ids()} == before
    assert conn.execute("SELECT COUNT(*) FROM describe_state").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM safety_holds").fetchone()[0] == 0
    with pytest.raises(DryRunRequired):
        run_ocr_job(
            conn,
            c2.model_copy(update={"ocr": c2.ocr.model_copy(update={"max_chars": 99})}),
            "main",
            client,
            live=True,
            reader_factory=StandIn,
        )
    out = logbuf.getvalue().encode() + res.report.to_json().encode() + db_bytes(conn, data_dir)
    for w in WORDS:
        assert w.encode() not in out
    assert CANARY.encode() not in out


def test_live_run_writes_blocks_and_keeps_user_text(env, conn, clock, data_dir, logbuf):
    c2, client, immich = env
    set_on(conn, Kind.OCR, True)
    with pytest.raises(DryRunRequired):
        run(conn, c2, client, clock, live=True)
    run(conn, c2, client, clock)
    ids = immich.asset_ids()
    user = {a: immich.description(a) for a in ids}
    job, res = run(conn, c2, client, clock, live=True)
    assert res.state is JobState.DONE
    c = res.report.counts()
    assert c["blocks_added"] == 4 and c["assets_safety_skipped"] == 1
    d0 = immich.description(ids[0])
    assert d0 == user[ids[0]] + "\n\n[Siftar: text in picture]\nOPEN\nDaily 9-5\n[/Siftar]"
    assert immich.description(ids[2]) == user[ids[2]]  # no text, no block
    assert immich.description(ids[5]) == user[ids[5]]  # safety: nothing added
    assert immich.description(ids[6]) == user[ids[6]]  # a video: not read
    rows = conn.execute(
        "SELECT before, after, target FROM ledger WHERE job_id = ? AND action = ?",
        (job, Action.DESCRIBE.value),
    ).fetchall()
    assert len(rows) == 4 and all(r["target"] == "ocr" and r["before"] is None for r in rows)
    out = logbuf.getvalue().encode() + res.report.to_json().encode() + db_bytes(conn, data_dir)
    for w in WORDS:
        assert w.encode() not in out
    assert CANARY.encode() not in out

    # Again: everything was read by this model already.
    _, res2 = run(conn, c2, client, clock)  # a fresh dry run is fine too
    _, res2 = run(conn, c2, client, clock, live=True)
    assert res2.report.counts().get("blocks_added", 0) == 0
    assert immich.description(ids[0]) == d0


def test_user_edits_are_left_alone(env, conn, clock):
    c2, client, immich = env
    set_on(conn, Kind.OCR, True)
    run(conn, c2, client, clock)
    job, _ = run(conn, c2, client, clock, live=True)
    ids = immich.asset_ids()
    edited = immich.description(ids[0]).replace("OPEN", "OPEN NOW")
    immich.set_description(ids[0], edited)
    removed = immich.description(ids[1]).split("\n\n[Siftar")[0]
    immich.set_description(ids[1], removed)
    # A new model version reads again.
    with tx(conn):
        conn.execute("UPDATE describe_state SET model = 'old@0'")
    run(conn, c2, client, clock)
    _, res = run(conn, c2, client, clock, live=True)
    c = res.report.counts()
    assert c["blocks_changed_by_you"] == 1 and c["blocks_removed_by_you"] == 1
    assert immich.description(ids[0]) == edited and immich.description(ids[1]) == removed
    assert state.get(conn, "main", ids[0], Kind.OCR).released
    # Undo leaves the edited and removed ones alone and takes the rest off.
    _, ures = run_undo(conn, c2, "main", client, job, live=True, sleep=clock.sleep, clock=clock)
    uc = ures.report.counts()
    assert uc["blocks_removed"] == 2 and uc["undo_conflicts"] == 2
    assert immich.description(ids[0]) == edited
    assert "[Siftar" not in immich.description(ids[3])


def test_undo_restores_descriptions_exactly(env, conn, clock):
    c2, client, immich = env
    set_on(conn, Kind.OCR, True)
    ids = immich.asset_ids()
    user = {a: immich.description(a) for a in ids}
    run(conn, c2, client, clock)
    job, _ = run(conn, c2, client, clock, live=True)
    _, dry = run_undo(conn, c2, "main", client, job, sleep=clock.sleep, clock=clock)
    assert dry.report.counts()["blocks_removed"] == 4
    assert immich.description(ids[0]) != user[ids[0]]
    _, res = run_undo(conn, c2, "main", client, job, live=True, sleep=clock.sleep, clock=clock)
    assert res.state is JobState.DONE
    assert {a: immich.description(a) for a in ids} == user
    assert all(state.get(conn, "main", a, Kind.OCR).mac is None for a in ids)


def test_description_changed_while_reading_is_skipped(env, conn, clock):
    c2, client, immich = env
    set_on(conn, Kind.OCR, True)
    run(conn, c2, client, clock)
    target = immich.asset_ids()[0]

    class Sneaky(StandIn):
        def read(self, img):  # noqa: ANN001, ANN202
            if img.getpixel((0, 0))[0] == 0:
                immich.set_description(target, "typed meanwhile")
            return super().read(img)

    _, res = run_ocr_job(
        conn, c2, "main", client, live=True, reader_factory=Sneaky, sleep=clock.sleep, clock=clock
    )
    assert res.report.counts()["assets_changed_while_reading"] == 1
    assert immich.description(target) == "typed meanwhile"


@pytest.mark.parametrize("seen", [["Hello kid"], ["I am 15", "years old"]])
def test_safety_hit_in_text_removes_siftar_tags_and_holds(env, conn, clock, monkeypatch, seen):
    monkeypatch.setitem(TEXTS, 5, seen)
    c2, client, immich = env
    set_on(conn, Kind.OCR, True)
    kid = immich.asset_ids()[5]
    # Siftar tagged it earlier.
    tag_job = create_job(conn, JobKind.TAG, JobMode.LIVE, instance="main")
    from siftar.rails import WriteBudget, WriteLimits
    from siftar.safelog import Report

    w = TagWriter(
        conn,
        client,
        "main",
        job_id=tag_job,
        live=True,
        budget=WriteBudget(WriteLimits()),
        report=Report(JobKind.TAG),
    )
    client.guard = UNDO  # stands for a tag job that asked
    w.apply(kid, ["Siftar/Scene/Sky"], 1)
    assert "Siftar/Scene/Sky" in immich.tag_values(kid)
    run(conn, c2, client, clock)
    job, res = run(conn, c2, client, clock, live=True)
    assert res.report.counts()["assets_safety_skipped"] == 1
    assert safety.held(conn, "main", kid)
    assert "Siftar/Scene/Sky" not in immich.tag_values(kid)
    assert "[Siftar" not in immich.description(kid)
    # Undoing the text job doesn't put Siftar's tags back on a held asset.
    _, ures = run_undo(conn, c2, "main", client, job, live=True, sleep=clock.sleep, clock=clock)
    assert ures.report.counts()["tags_kept_off_for_safety"] == 1
    assert "Siftar/Scene/Sky" not in immich.tag_values(kid)
    # And the tag planner gives it nothing from now on.
    from siftar.tagging.job import _Planner
    from siftar.tagging.vocab import Mapping

    p = _Planner(conn, c2, "main", Mapping.model_validate({}), {}, None)
    assert p.plan(kid).safety_skip


PAST_THE_CUT = {
    "word past max_chars": ["x" * 60, "y" * 60, "Hello kid"],
    "age past max_chars": ["x" * 60, "y" * 60, "I am 15", "years old"],
    "word past the line cap": ["x " * 300 + "kid"],
    "age past the line cap": ["x " * 300 + "15 years old"],
    "first line longer than max_chars": ["I am 15 years old " + "x" * 100],
    "age split by a hidden character": ["x" * 60, "y" * 60, "1\u200b5 years old"],
}


@pytest.mark.parametrize("case", PAST_THE_CUT)
def test_text_too_long_to_write_is_still_checked(env, conn, clock, monkeypatch, case):
    c2, client, immich = env
    # The line cap is 500, so those two cases need room for a whole line.
    room = 2000 if "line cap" in case else 100
    c2 = c2.model_copy(update={"ocr": c2.ocr.model_copy(update={"max_chars": room})})
    monkeypatch.setitem(TEXTS, 5, PAST_THE_CUT[case])
    assert not safety.text_flagged(blocks.clean(PAST_THE_CUT[case], max_chars=room))
    set_on(conn, Kind.OCR, True)
    aid = immich.asset_ids()[5]
    before = immich.description(aid)
    run(conn, c2, client, clock)
    _, res = run(conn, c2, client, clock, live=True)
    assert res.report.counts()["assets_safety_skipped"] == 1
    assert safety.held(conn, "main", aid) and immich.description(aid) == before


@pytest.mark.parametrize("text", [["Hello kid"], ["I am 15", "years old"]])
@pytest.mark.parametrize("model_too", [False, True])
def test_a_safety_hit_takes_off_what_an_ai_app_put_on(
    env, conn, clock, monkeypatch, model_too, text
):
    monkeypatch.setitem(TEXTS, 5, text)
    from ai_helpers import ai_app_put

    from siftar.ai import marks
    from siftar.ledger import Action, Change, record

    c2, client, immich = env
    set_on(conn, Kind.OCR, True)
    kid = immich.asset_ids()[5]
    aid = ai_app_put(conn, client, kid, "Siftar/Scene/Sun")
    if model_too:  # a model's tag that an app also put on
        job = create_job(conn, JobKind.TAG, JobMode.LIVE, instance="main")
        with tx(conn):
            tid = immich.tag_id("Siftar/Scene/Sun")
            record(conn, job, 1, Change("main", kid, Action.TAG_ADD, tid, False, True))
    run(conn, c2, client, clock)
    assert "Siftar/Scene/Sun" in immich.tag_values(kid)  # a dry run takes nothing off
    job, _ = run(conn, c2, client, clock, live=True)
    assert "Siftar/Scene/Sun" not in immich.tag_values(kid)
    assert kid not in client.album_members(aid)
    assert marks.effective(conn, "main", kid) == {} and not marks.albums_of(conn, "main", kid)
    run_undo(conn, c2, "main", client, job, live=True, sleep=clock.sleep, clock=clock)
    assert "Siftar/Scene/Sun" not in immich.tag_values(kid)
    assert kid not in client.album_members(aid)


def test_image_safety_scores_also_stop_text(env, conn, clock):
    c2, client, immich = env
    set_on(conn, Kind.OCR, True)
    aid = immich.asset_ids()[0]
    from siftar.tagging import scores

    with tx(conn):
        conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES ('t', '1', '[]', 'hf:x/y@0', 'active', ?)",
            (utcnow(),),
        )
        scores.put(conn, "main", aid, "t", "1", {"child": 0.5})
    run(conn, c2, client, clock)
    _, res = run(conn, c2, client, clock, live=True)
    assert res.report.counts()["assets_safety_skipped"] == 2
    assert "[Siftar" not in immich.description(aid)


def test_same_text_everywhere_pauses(env, conn, clock):
    c2, client, immich = env
    raw = c2.model_dump(mode="json")
    raw["rails"]["same_tag_min_assets"] = 3
    c3 = Config.model_validate(raw)
    set_on(conn, Kind.OCR, True)

    class Stuck(StandIn):
        def read(self, img):  # noqa: ANN001, ANN202
            return ["SAME"]

    def go(live: bool):  # noqa: ANN202
        return run_ocr_job(
            conn,
            c3,
            "main",
            client,
            live=live,
            reader_factory=Stuck,
            sleep=clock.sleep,
            clock=clock,
        )

    _, dry = go(False)
    assert dry.state is JobState.PAUSED and dry.reason is PauseReason.SAME_TAG


def test_only_text_style_pictures_with_routing(env, conn, clock):
    c2, client, immich = env
    raw = c2.model_dump(mode="json")
    raw["routing"]["enabled"] = True
    c3 = Config.model_validate(raw)
    set_on(conn, Kind.OCR, True)
    from siftar.routing.router import fingerprint

    fp = fingerprint(c3.routing.clip_model)
    ids = immich.asset_ids()
    with tx(conn):
        for aid, st in ((ids[0], "text"), (ids[1], "photo,text"), (ids[3], "photo")):
            conn.execute(
                "INSERT INTO asset_styles(instance, asset_id, styles, confidence, router, at)"
                " VALUES ('main', ?, ?, 'high', ?, ?)",
                (aid, st, fp, utcnow()),
            )
    _, res = run_ocr_job(
        conn, c3, "main", client, reader_factory=StandIn, sleep=clock.sleep, clock=clock
    )
    assert res.report.counts()["assets_read"] == 2


def test_dry_run_reads_a_sample_only(env, conn, clock):
    c2, client, immich = env
    raw = c2.model_dump(mode="json")
    raw["ocr"]["dry_run_sample"] = 3
    set_on(conn, Kind.OCR, True)
    _, res = run_ocr_job(
        conn,
        Config.model_validate(raw),
        "main",
        client,
        reader_factory=StandIn,
        sleep=clock.sleep,
        clock=clock,
    )
    assert res.report.counts()["assets_read"] == 3


def test_worker_runs_ocr_and_waits_when_switched_off(env, conn, clock, monkeypatch):
    c2, client, immich = env
    from siftar import worker

    monkeypatch.setattr("siftar.ocr.job.OcrReader", StandIn)
    job = create_job(conn, JobKind.OCR, JobMode.DRY_RUN, instance="main")
    assert worker.run_one(conn, c2, client_factory=lambda c, i: client) == job
    row = conn.execute("SELECT state, pause_reason FROM jobs WHERE id = ?", (job,)).fetchone()
    assert row["state"] == "paused" and row["pause_reason"] == "rules_changed"

    set_on(conn, Kind.OCR, True)

    class Ctx:
        def __enter__(self):  # noqa: ANN204
            return client

        def __exit__(self, *a):  # noqa: ANN002, ANN204
            return False

    job = create_job(conn, JobKind.OCR, JobMode.DRY_RUN, instance="main")
    worker.run_one(conn, c2, client_factory=lambda c, i: Ctx(), sleep=clock.sleep, clock=clock)
    assert conn.execute("SELECT state FROM jobs WHERE id = ?", (job,)).fetchone()[0] == "done"
    counts = json.loads(
        conn.execute("SELECT counters FROM jobs WHERE id = ?", (job,)).fetchone()[0]
    )
    assert counts["blocks_added"] == 4


def test_server_ocr_flag(cfg, breaker):
    immich = MockImmich(server_ocr=True)
    with make_client(cfg, cfg.instance("main"), breaker=breaker, transport=immich.transport) as c:
        assert c.server_ocr() is True


# -- the API ------------------------------------------------------------------------


def test_api_switch_dry_run_write_and_undo(env, conn, clock):
    from starlette.testclient import TestClient

    from siftar.api.app import create_app
    from siftar.worker import run_one

    c2, client, immich = env
    key = "k" * 24
    auth = {"authorization": f"Bearer {key}"}

    class Ctx:
        def __enter__(self):  # noqa: ANN204
            return client

        def __exit__(self, *a):  # noqa: ANN002, ANN204
            return False

    def work() -> None:
        run_one(conn, c2, client_factory=lambda c, i: Ctx(), sleep=clock.sleep, clock=clock)

    import siftar.ocr.job as oj

    real = oj.OcrReader
    oj.OcrReader = StandIn
    try:
        with TestClient(create_app(c2, admin_key=key)) as http:
            assert http.get("/api/text", headers=auth).json()["ocr"]["on"] is False
            r = http.post("/api/jobs", headers=auth, json={"kind": "ocr", "instance": "main"})
            assert r.status_code == 409 and r.json()["error"] == "ocr_off"
            assert http.post("/api/text/ocr", headers=auth, json={"on": True}).json()["ocr"]["on"]
            r = http.post("/api/jobs", headers=auth, json={"kind": "ocr", "instance": "main"})
            assert r.status_code == 201
            dry = r.json()["job"]
            work()
            p = http.get(f"/api/jobs/{dry}/plan", headers=auth).json()
            assert p["can_write"] and {c["name"] for c in p["checks"]} >= {"same_text", "sample"}
            live = http.post(f"/api/jobs/{dry}/write", headers=auth, json={}).json()["job"]
            work()
            assert "[Siftar: text in picture]" in immich.description(immich.asset_ids()[0])
            t = http.get("/api/text", headers=auth)
            assert t.json()["ocr"]["blocks"] == 4 and t.json()["ocr"]["safety_held"] == 1
            for w in WORDS:
                assert w not in t.text
            u = http.post(f"/api/jobs/{live}/undo", headers=auth, json={"live": True})
            assert u.status_code == 201
            work()
            assert "[Siftar" not in immich.description(immich.asset_ids()[0])
            # Without an active text reader, no job can start.
            with tx(conn):
                conn.execute("UPDATE models SET status = 'retired' WHERE name = 'paddle-ocr-en'")
            r = http.post("/api/jobs", headers=auth, json={"kind": "ocr", "instance": "main"})
            assert r.status_code == 422 and r.json()["error"] == "ocr_model_missing"
    finally:
        oj.OcrReader = real


def test_live_job_waits_when_settings_changed(env, conn, clock):
    from siftar import worker

    c2, client, immich = env
    set_on(conn, Kind.OCR, True)
    from siftar.ocr.job import version

    job = create_job(
        conn, JobKind.OCR, JobMode.LIVE, instance="main", rules_version=version(conn, c2)
    )
    raw = c2.model_dump(mode="json")
    raw["ocr"]["max_chars"] = 50
    c3 = Config.model_validate(raw)
    worker.run_one(conn, c3, client_factory=lambda c, i: client)
    row = conn.execute("SELECT state, pause_reason FROM jobs WHERE id = ?", (job,)).fetchone()
    assert row["state"] == "paused" and row["pause_reason"] == "rules_changed"


@pytest.mark.parametrize("live", [False, True])
def test_a_stopped_run_goes_on_where_it_was(env, conn, clock, monkeypatch, live):
    import siftar.ocr.job as oj
    from siftar import carry_on, worker
    from siftar.jobs import JobRunner, ask_stop, job_row

    c2, client, _ = env
    raw = c2.model_dump(mode="json")
    raw["siftar"]["batch_size"] = 2
    raw["ocr"]["dry_run_sample"] = 5
    c2 = Config.model_validate(raw)
    monkeypatch.setattr(oj, "OcrReader", StandIn)
    set_on(conn, Kind.OCR, True)
    whole, res = run(conn, c2, client, clock)
    assert res.state is JobState.DONE and res.report["assets_ok"] == 5
    if live:
        whole = None

    seen = []
    one = JobRunner._one

    def watched(self, asset_id, *a):  # noqa: ANN001, ANN002, ANN202
        one(self, asset_id, *a)
        seen.append(asset_id)
        if len(seen) == 3:
            with tx(conn):
                ask_stop(conn, self.job_id)

    monkeypatch.setattr(JobRunner, "_one", watched)
    version = oj.version(conn, c2)
    job = create_job(
        conn,
        JobKind.OCR,
        JobMode.LIVE if live else JobMode.DRY_RUN,
        instance="main",
        rules_version=version,
    )

    class Ctx:
        def __enter__(self):  # noqa: ANN204
            return client

        def __exit__(self, *a):  # noqa: ANN002, ANN204
            return False

    def work() -> None:
        worker.run_one(conn, c2, client_factory=lambda c, i: Ctx(), sleep=clock.sleep, clock=clock)

    work()
    assert len(seen) == 3
    with tx(conn):  # asked and queued in one transaction, as the page does
        assert carry_on.refusal(conn, c2, job_row(conn, job)) is None
        carry_on.go_on(conn, job_row(conn, job))
    work()
    row = job_row(conn, job)
    assert row["state"] == "done" and len(seen) == len(set(seen))
    counts = json.loads(row["counters"])
    if live:
        assert counts["blocks_added"] == 4 and counts["assets_ok"] == len(TEXTS)
    else:  # it reads the rest of its sample, not a new one
        assert counts == json.loads(job_row(conn, whole)["counters"])
    set_on(conn, Kind.OCR, False)
