"""Converting from the Models page: the fetcher and converter hand-offs.

Everything is generated: a tiny recipe in a temporary folder, a tiny source
file, and a fake converter child that writes a tiny converted folder (see
test_hydra.converted_folder). No torch, no network, no real model.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import signal
from pathlib import Path

import pytest
from test_hydra import converted_folder

import siftar.convert as convpkg
from siftar import cli
from siftar.convert import service as cs
from siftar.models import catalogue
from siftar.models import store as ms
from siftar.models.store import ModelStore

SOURCE = b"\x10\x00\x00\x00\x00\x00\x00\x00" + b'{"a":"b"}       ' + b"\x00" * 64


@pytest.fixture
def recipe(tmp_path, monkeypatch):
    d = tmp_path / "recipes"
    d.mkdir()
    (d / "tiny-1.toml").write_text(
        "\n".join(
            [
                'name = "tiny-naflex"',
                'version = "1.0.0"',
                'kind = "hydra2"',
                'license = "apache-2.0"',
                'repo = "example-org/tiny-naflex"',
                f'revision = "{"0" * 40}"',
                'path = "models/tiny.safetensors"',
                f'sha256 = "{hashlib.sha256(SOURCE).hexdigest()}"',
                f"bytes = {len(SOURCE)}",
                'architecture = "tiny"',
                'title = "Tiny tagger"',
                'summary = "A generated test model."',
                "out_bytes = 4096",
            ]
        )
        + "\n"
    )
    monkeypatch.setattr(convpkg, "RECIPES_DIR", d)
    return convpkg.load_recipe("tiny-1")


@pytest.fixture
def env(tmp_path, recipe, monkeypatch):
    root = tmp_path / "models"
    store = ModelStore(root)
    store.ensure()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv(cs.WORK_ENV, str(work))
    return store, work


class FakeFetcher:
    def __init__(self, store, data=SOURCE):
        self.store, self.data, self.calls = store, data, 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def fetch_source(self, rec):
        self.calls += 1
        if self.data is None:
            return None  # refused (the real one logs the reason code)
        dest = self.store.sources / rec.filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.data)
        return dest


class FakeProc:
    """A converter child: finishes on the n-th poll with ``code``."""

    def __init__(self, out_root: Path, *, code=0, polls=1, write=True, doc=None):
        self.out_root, self.code, self.left, self.write = out_root, code, polls, write
        self.doc = doc if doc is not None else {"converted": "tiny-naflex@1.0.0"}
        self.killed = False
        self.stdout = None

    def poll(self):
        if self.killed:
            return -signal.SIGKILL
        self.left -= 1
        if self.left > 0:
            return None
        if self.write and self.code == 0:
            converted_folder(self.out_root / "tiny-naflex-1.0.0")
        import io

        # Exactly what the real child prints (indented, several lines).
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli._out(self.doc)
        self.stdout = io.StringIO(buf.getvalue())
        return self.code

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        return -signal.SIGKILL


def converter(store, work, procs, **kw):
    started = []

    def start(key, sources, out):
        p = procs.pop(0)(out)
        started.append(p)
        return cs.Child(p)

    c = cs.Converter(
        work,
        store.sources,
        start=start,
        sleep=lambda s: None,
        mem_limit=kw.pop("mem_limit", lambda: 16 * 1024**3),
        mem_free=kw.pop("mem_free", lambda: 12 * 1024**3),
        **kw,
    )
    return c, started


def roomy(monkeypatch):
    monkeypatch.setattr(cs.shutil, "disk_usage", lambda p: type("U", (), {"free": 10**13}))


def tend(store, work, fetcher=None):
    f = fetcher or FakeFetcher(store)
    words = cs.tend(store, lambda: f, work=work)
    catalogue.note_conversions(store.root, words)
    return {k: (w.state, w.why) for k, w in words.items()}, f


def state(store):
    return next(c for c in catalogue.overview(None, store.root) if c["name"] == "tiny-naflex")


# -- the whole way through -------------------------------------------------------------


def test_add_downloads_converts_imports_and_cleans_up(env, monkeypatch, conn):
    store, work = env
    roomy(monkeypatch)
    card = state(store)
    assert card["state"] == "not_added" and card["converts"] and card["styles"] == []
    assert card["bytes"] == 4096 and card["source_bytes"] == len(SOURCE)

    catalogue.request_add(store.root, "tiny-naflex")
    assert state(store)["state"] == "waiting"

    words, f = tend(store, work)
    # Handed over, but no converter has ever written a heartbeat: say so.
    assert words == {"tiny-naflex": ("no_converter", None)} and f.calls == 1
    assert (store.sources / "tiny.safetensors").is_file()
    assert list(cs.read_wants(work)) == ["tiny-1"]
    assert state(store)["state"] == "no_converter"

    c, started = converter(store, work, [lambda out: FakeProc(out, polls=2)])
    c.beat(None)  # it started (docker compose up -d converter)
    assert tend(store, work)[0] == {"tiny-naflex": ("converting", None)}
    assert state(store)["state"] == "converting"
    assert c.serve(rounds=1) == 1
    assert cs.read_status(work)["tiny-1"]["state"] == "converted"
    # Nothing in the store until the fetcher has checked and imported it.
    assert not store.manifest_path("tiny-naflex", "1.0.0").exists()

    words, _ = tend(store, work)
    assert words == {"tiny-naflex": ("fetched", None)}
    assert store.manifest_path("tiny-naflex", "1.0.0").is_file()
    assert (store.receipts / "tiny-naflex@1.0.0.json").is_file()
    # Work files, the hand-off note and the 1 GB download are gone.
    assert not cs.out_dir(work, convpkg.load_recipe("tiny-1")).exists()
    assert cs.read_wants(work) == {}
    assert not (store.sources / "tiny.safetensors").exists()
    assert state(store)["state"] == "downloaded"

    # The worker records and re-verifies it like any download; it is not switched on.
    assert ms.sync_receipts(conn, store)["verified"] == 1
    assert ms.status(conn, "tiny-naflex", "1.0.0") is ms.ModelStatus.VERIFIED
    assert catalogue.overview(conn, store.root)[-1]["state"] == "verified"
    # Nothing more happens on later rounds.
    assert tend(store, work)[0] == {}


def test_source_already_here_is_not_downloaded_again(env, monkeypatch):
    store, work = env
    roomy(monkeypatch)
    store.sources.mkdir(parents=True, exist_ok=True)
    (store.sources / "tiny.safetensors").write_bytes(SOURCE)
    catalogue.request_add(store.root, "tiny-naflex")
    words, f = tend(store, work)
    assert words["tiny-naflex"][0] == "no_converter" and f.calls == 0 and cs.read_wants(work)


# -- undo: cancel at each step ----------------------------------------------------------


def test_cancel_while_waiting_removes_the_ask(env, monkeypatch):
    store, work = env
    roomy(monkeypatch)
    catalogue.request_add(store.root, "tiny-naflex")
    catalogue.request_cancel(store.root, "tiny-naflex")
    assert cs.requested(store.root) == set()
    words, f = tend(store, work)
    assert words == {"tiny-naflex": ("cancelled", None)} and f.calls == 0
    assert state(store)["state"] == "not_added"


def test_cancel_during_conversion_stops_the_child_and_leaves_nothing(env, monkeypatch):
    store, work = env
    roomy(monkeypatch)
    catalogue.request_add(store.root, "tiny-naflex")
    tend(store, work)
    before = sorted(
        p.relative_to(store.root) for p in store.root.rglob("*") if "sources" not in p.parts
    )

    c, started = converter(store, work, [lambda out: FakeProc(out, polls=100)])
    rec = convpkg.load_recipe("tiny-1")

    def sleep(_s):
        # The page's Cancel arrives while the child runs.
        if not cs.cancelled(store.root):
            catalogue.request_cancel(store.root, "tiny-naflex")
            tend(store, work)

    c.sleep = sleep
    c.run_one("tiny-1", cs.read_wants(work)["tiny-1"])
    assert started and started[0].killed
    assert not cs.out_dir(work, rec).exists()
    assert "tiny-1" not in cs.read_status(work)
    assert not (store.sources / "tiny.safetensors").exists()
    after = sorted(
        p.relative_to(store.root) for p in store.root.rglob("*") if "sources" not in p.parts
    )
    # The model store is exactly as it was (apart from the page's request notes).
    strip = lambda xs: [x for x in xs if x.parts[0] != "requests" and x.name != "catalogue.json"]  # noqa: E731
    assert strip(after) == strip(before)
    assert state(store)["state"] == "not_added"


# -- safety rails: each refusal says why and touches nothing ----------------------------


def test_no_work_volume_or_no_room_refuses_before_downloading(env, monkeypatch, tmp_path):
    store, work = env
    catalogue.request_add(store.root, "tiny-naflex")
    words, f = cs.tend(store, lambda: FakeFetcher(store), work=tmp_path / "missing"), None
    assert {k: (w.state, w.why) for k, w in words.items()} == {
        "tiny-naflex": ("failed", "not_set_up")
    }

    monkeypatch.setattr(cs.shutil, "disk_usage", lambda p: type("U", (), {"free": 10}))
    catalogue.request_add(store.root, "tiny-naflex")
    words, f = tend(store, work)
    assert words == {"tiny-naflex": ("disk_space", None)} and f.calls == 0
    assert state(store)["state"] == "disk_space"
    assert cs.read_wants(work) == {}


def test_bad_or_refused_source_is_thrown_away(env, monkeypatch):
    store, work = env
    roomy(monkeypatch)
    for data in (None, SOURCE[:-1] + b"\x01"):
        catalogue.request_add(store.root, "tiny-naflex")
        words, _ = tend(store, work, FakeFetcher(store, data))
        assert words == {"tiny-naflex": ("failed", "source")}
        assert not (store.sources / "tiny.safetensors").exists()
        assert cs.read_wants(work) == {}
    card = state(store)
    assert card["state"] == "failed" and card["why"] == "source"


@pytest.mark.parametrize(
    ("kw", "proc", "why"),
    [
        ({"mem_limit": lambda: 6 * 1024**3}, None, "memory_limit"),
        ({"mem_free": lambda: 2 * 1024**3}, None, "memory"),
        ({}, {"code": -signal.SIGKILL}, "killed"),
        ({}, {"code": 2, "doc": {"error": "refused", "code": "model_output"}}, "check"),
        ({}, {"code": 1, "doc": {}}, "crashed"),
        ({}, {"code": 0, "write": False}, "crashed"),  # said done, but wrote nothing
    ],
)
def test_converter_failures_reach_the_page_as_codes(env, monkeypatch, kw, proc, why):
    store, work = env
    roomy(monkeypatch)
    catalogue.request_add(store.root, "tiny-naflex")
    tend(store, work)
    procs = [lambda out, p=proc or {}: FakeProc(out, **p)]
    c, started = converter(store, work, procs, **kw)
    c.serve(rounds=1)
    assert bool(started) is (proc is not None)  # memory is checked before starting
    tend_words, _ = tend(store, work)
    assert tend_words == {"tiny-naflex": ("failed", why)}
    card = state(store)
    assert card["state"] == "failed" and card["why"] == why
    # Nothing reached the store, and nothing is retried on its own.
    assert not store.manifest_path("tiny-naflex", "1.0.0").exists()
    assert c.next_job() is None
    # "Try again" works and reuses the download.
    catalogue.request_add(store.root, "tiny-naflex")
    words, f = tend(store, work)
    assert words["tiny-naflex"][0] == "converting" and f.calls == 0


def test_restart_mid_conversion_is_reported_not_left_hanging(env, monkeypatch):
    store, work = env
    roomy(monkeypatch)
    catalogue.request_add(store.root, "tiny-naflex")
    tend(store, work)
    want = cs.read_wants(work)["tiny-1"]
    # The service died while converting (status still says so).
    (work / cs.STATUS).write_text(
        json.dumps(
            {"tiny-1": {"id": want, "state": "converting", "at": "2026-01-01T00:00:00+00:00"}}
        )
    )
    c, started = converter(store, work, [])
    c.serve(rounds=1)
    assert not started
    assert tend(store, work)[0] == {"tiny-naflex": ("failed", "interrupted")}


def test_timeout_kills_the_child(env, monkeypatch):
    store, work = env
    roomy(monkeypatch)
    catalogue.request_add(store.root, "tiny-naflex")
    tend(store, work)
    t = iter(range(0, 10**6, 1000))
    c, started = converter(
        store, work, [lambda out: FakeProc(out, polls=10**6)], clock=lambda: next(t), timeout_s=5000
    )
    c.serve(rounds=1)
    assert started[0].killed
    assert tend(store, work)[0] == {"tiny-naflex": ("failed", "timeout")}


def test_tampered_output_is_not_imported(env, monkeypatch):
    store, work = env
    roomy(monkeypatch)
    catalogue.request_add(store.root, "tiny-naflex")
    tend(store, work)
    c, _ = converter(store, work, [lambda out: FakeProc(out)])
    c.serve(rounds=1)
    out = cs.out_dir(work, convpkg.load_recipe("tiny-1"))
    (out / "labels.csv").write_text("name,category\nsomething else,general\n")
    assert tend(store, work)[0] == {"tiny-naflex": ("failed", "import")}
    # No half-imported model: neither files nor a manifest without files.
    assert not store.manifest_path("tiny-naflex", "1.0.0").exists()
    assert not list(store.store.rglob("*.onnx"))
    assert not out.exists() and cs.read_wants(work) == {}


def test_only_known_names_and_well_formed_notes_count(env, monkeypatch):
    store, work = env
    with pytest.raises(catalogue.NotInCatalogue):
        catalogue.request_add(store.root, "not-a-recipe")
    with pytest.raises(catalogue.NotInCatalogue):
        catalogue.request_cancel(store.root, "wd-vit-tagger")  # downloads can't be cancelled
    (work / "want").mkdir()
    (work / "want" / "tiny-1.json").write_text('{"id": "../../etc"}')
    (work / "want" / "other.json").write_text('{"id": "0123456789abcdef"}')
    assert cs.read_wants(work) == {}
    (work / cs.STATUS).write_text('{"tiny-1": {"id": "x", "state": "converted"}}')
    assert cs.read_status(work) == {}


def test_heartbeat_and_idle_service(env):
    store, work = env
    c, started = converter(store, work, [])
    assert c.serve(rounds=2) == 0 and not started
    assert cs.heartbeat_age(work, __import__("time").time()) < 60


def test_page_api_add_and_cancel(env, conn):
    from siftar.models import switch as msw

    store, _ = env
    catalogue.request_add(store.root, "tiny-naflex")
    msw.audit_add(conn, "api")
    catalogue.request_cancel(store.root, "tiny-naflex")
    msw.audit_add(conn, "api", cancel=True)
    actions = [r["action"] for r in conn.execute("SELECT action FROM audit ORDER BY id")]
    assert actions[-2:] == ["models.catalogue.add", "models.catalogue.cancel"]


def test_shipped_hydra_recipe_is_offered_on_the_page():
    cards = {c["name"]: c for c in catalogue.converted_cards()}
    h = cards["hydra"]
    assert h["converts"] and h["styles"] == [] and h["bytes"] > h["source_bytes"]
    assert h["ram_bytes"] == cs.RAM_NEED


def test_child_output_is_read_as_the_cli_prints_it(capsys):
    # Beta 5 read only single-line JSON, so a finished conversion looked like a
    # crash and its output was thrown away. The CLI prints indented JSON.
    cli._out({"converted": "x@1.0.0", "labels": 3, "next": "y"})
    text = capsys.readouterr().out
    assert "\n  " in text  # several lines
    assert cs.parse_output(text)["converted"] == "x@1.0.0"
    assert cs.parse_output("noise {not json\n" + text)["labels"] == 3
    assert cs.parse_output('{"a": 1}\n{"b": 2}') == {"b": 2}
    assert cs.parse_output("") == {} and cs.parse_output("[1, 2]") == {}
