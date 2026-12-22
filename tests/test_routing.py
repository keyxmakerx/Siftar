"""Ready-to-use models (the starter catalogue) and style routing with Immich's CLIP.

Immich's machine-learning service is faked: sentences get a made-up vector
per style, and pictures get whatever vector the test hands out next.
Pictures are generated colour blocks. No real photos, no real embeddings.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient
from test_scoring import LABELS, NAME, install_model
from test_servers import _add, keyring_dir, ring, web  # noqa: F401 - fixtures

from siftar import cli
from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import kv_get, kv_set, tx, utcnow
from siftar.instances import make_client
from siftar.inventory import run_inventory
from siftar.jobs import JobState
from siftar.models import catalogue
from siftar.models.manifest import Manifest, Style, dump_manifest
from siftar.models.store import ModelStore
from siftar.routing.clip import MlClient
from siftar.routing.job import counts, run_route_job
from siftar.routing.router import UNKNOWN, Router, fingerprint, load_prompts
from siftar.scoring.job import run_score_job
from siftar.scoring.labels import load_labels
from siftar.tagging.safety import indicates_minor
from siftar.testing.mock_immich import MockImmich

ROOT = Path(__file__).parent.parent
ADMIN = "a" * 24
AUTH = {"authorization": f"Bearer {ADMIN}"}
ML_URL = "http://immich-machine-learning:3003"
ORDER = [Style.PHOTO, Style.DRAWING, Style.RENDER, Style.TEXT]


def basis(style: Style, wobble: float = 0.0) -> list[float]:
    v = [0.0] * 8
    v[ORDER.index(style)] = 1.0
    v[7] = wobble  # same direction, slightly different vector
    return v


def mix(**w: float) -> list[float]:
    v = [0.0] * 8
    for k, x in w.items():
        v[ORDER.index(Style("3d" if k == "render" else k))] = x
    return v


# -- a pretend Immich ML ----------------------------------------------------------


@dataclass
class MockML:
    images: list[list[float]] = field(default_factory=list)  # handed out in order
    status: list[int] = field(default_factory=list)  # per image call; 200 when empty
    text_calls: int = 0
    image_calls: int = 0
    up: bool = True

    def __post_init__(self) -> None:
        self.prompts = load_prompts()

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ping":
            return httpx.Response(200 if self.up else 503, text="pong")
        assert request.url.path == "/predict" and request.method == "POST"
        body = request.content
        if b'"textual"' in body:
            self.text_calls += 1
            for s, texts in self.prompts.items():
                for i, t in enumerate(texts):
                    if b'name="text"\r\n\r\n' + t.encode() + b"\r\n" in body:
                        # Newer Immich answers the vector inside a string.
                        return httpx.Response(200, json={"clip": json.dumps(basis(s, i / 100))})
            return httpx.Response(422)
        assert b'"visual"' in body and b"image/jpeg" in body
        self.image_calls += 1
        code = self.status.pop(0) if self.status else 200
        if code != 200:
            return httpx.Response(code)
        vec = self.images.pop(0) if self.images else basis(Style.PHOTO)
        return httpx.Response(200, json={"clip": vec, "imageHeight": 1, "imageWidth": 1})

    def client(self, breaker) -> MlClient:
        return MlClient(ML_URL, "ViT-B-32__openai", breaker, transport=self.transport)


# -- the router ---------------------------------------------------------------------


@pytest.fixture
def router() -> Router:
    return Router({s: [basis(s)] for s in Style})


def test_router_picks_one_style_two_or_none(router):
    d = router.decide(basis(Style.DRAWING))
    assert d.styles == ("drawing",) and d.confidence == "high"
    # Close between drawing and 3D: both are kept, so both styles' models run.
    d = router.decide(mix(drawing=1.0, render=0.995))
    assert d.styles == ("drawing", "3d")
    # No style stands out: unknown, so every model runs.
    d = router.decide(mix(photo=1, drawing=1, render=1, text=1))
    assert d.styles == (UNKNOWN,) and d.confidence == "low"


def test_router_refuses_odd_vectors(router):
    with pytest.raises(ValueError):
        router.decide([1.0, 2.0])
    with pytest.raises(ValueError):
        router.decide([0.0] * 8)


def test_prompts_cover_every_style_and_fingerprint_follows_the_model():
    p = load_prompts()
    assert set(p) == set(Style) and all(p.values())
    assert fingerprint("ViT-B-32__openai") != fingerprint("ViT-L-14__openai")


# -- the route job --------------------------------------------------------------


@pytest.fixture
def env(cfg, conn, breaker, clock, tmp_path):
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    raw["siftar"]["batch_size"] = 4
    raw["video"] = {"enabled": False}
    raw["instances"][0]["ml_url"] = ML_URL
    c2 = Config.model_validate(raw)
    immich = MockImmich(n_images=6, n_videos=2)
    client = make_client(c2, c2.instance("main"), breaker=breaker, transport=immich.transport)
    run_inventory(conn, c2, "main", client, sleep=clock.sleep, clock=clock)
    yield c2, client, immich
    client.close()


def route(conn, cfg, client, ml, clock, breaker):
    return run_route_job(
        conn, cfg, "main", client, ml=ml.client(breaker), sleep=clock.sleep, clock=clock
    )


def test_route_job_sorts_and_keeps_only_style_names(env, conn, clock, breaker, logbuf):
    cfg, client, immich = env
    ml = MockML(
        images=[basis(Style.PHOTO)] * 2
        + [basis(Style.DRAWING)] * 2
        + [mix(drawing=1, render=0.995)]
        + [mix(photo=1, drawing=1, render=1, text=1)]
    )
    _, res = route(conn, cfg, client, ml, clock, breaker)
    assert res.state is JobState.DONE
    assert res.report["assets_sorted"] == 6 and res.report["style_photo"] == 2
    assert res.report["assets_two_styles"] == 1 and res.report["style_unknown"] == 1
    assert counts(conn, cfg)["drawing"] == 3 and counts(conn, cfg)["not_sorted"] == 2  # videos
    assert immich.writes == 0
    cols = [r[1] for r in conn.execute("PRAGMA table_info(asset_styles)")]
    assert cols == ["instance", "asset_id", "styles", "confidence", "router", "at"]
    # Embeddings are used and dropped: none are kept, and none are logged.
    # (The time of a line is left out: it can end in 00.995.)
    lines = [json.loads(line) for line in logbuf.getvalue().splitlines()]
    assert lines and all(line.pop("ts") for line in lines)
    assert "0.995" not in json.dumps(lines)
    # Done once: a second run sorts nothing and asks for the sentences no more.
    texts = ml.text_calls
    _, again = route(conn, cfg, client, ml, clock, breaker)
    assert again.report.counts().get("assets_sorted", 0) == 0 and ml.text_calls == texts


def test_route_job_sorts_again_after_a_model_change(env, conn, clock, breaker):
    cfg, client, _ = env
    route(conn, cfg, client, MockML(), clock, breaker)
    raw = cfg.model_dump(mode="json")
    raw["routing"]["clip_model"] = "ViT-L-14__openai"
    c3 = Config.model_validate(raw)
    assert counts(conn, c3)["not_sorted"] == 8
    _, res = route(conn, c3, client, MockML(), clock, breaker)
    assert res.report["assets_sorted"] == 6


def test_unreadable_picture_is_unknown_and_tried_again_later(env, conn, clock, breaker):
    cfg, client, _ = env
    ml = MockML(status=[400])
    _, res = route(conn, cfg, client, ml, clock, breaker)
    assert res.state is JobState.DONE and res.report["assets_unreadable"] == 1
    row = conn.execute("SELECT styles, confidence FROM asset_styles ORDER BY asset_id").fetchone()
    assert (row["styles"], row["confidence"]) == ("unknown", "error")
    # Not again today...
    _, res = route(conn, cfg, client, ml, clock, breaker)
    assert res.report.counts().get("assets_sorted", 0) == 0
    # ...but after a day.
    with tx(conn):
        conn.execute("UPDATE asset_styles SET at = '2000-01-01T00:00:00+00:00'")
    _, res = route(conn, cfg, client, ml, clock, breaker)
    assert res.report["assets_sorted"] == 1


def test_a_500_on_one_picture_is_that_pictures_fault_if_ml_is_up(env, conn, clock, breaker):
    cfg, client, _ = env
    ml = MockML(status=[500, 500, 500])
    _, res = route(conn, cfg, client, ml, clock, breaker)
    assert res.state is JobState.DONE
    assert res.report["assets_poison"] == 1 and res.report["assets_sorted"] == 5


def test_corrupt_preview_is_never_sent(env, conn, clock, breaker):
    cfg, client, immich = env
    immich.previews[immich.asset_ids()[0]] = b"\xff\xd8 not a jpeg"
    ml = MockML()
    _, res = route(conn, cfg, client, ml, clock, breaker)
    assert res.report["assets_unreadable"] == 1 and ml.image_calls == 5


def test_route_needs_a_machine_learning_address(cfg, conn):
    from siftar.routing.job import NoMlService

    with pytest.raises(NoMlService):
        run_route_job(conn, cfg, "main", client=None)  # type: ignore[arg-type]


# -- scoring runs only the models a style needs -----------------------------------


def _with_styles(root: Path, m: Manifest, styles: list[str]) -> Manifest:
    store = ModelStore(root)
    m2 = m.model_copy(update={"styles": [Style(s) for s in styles]})
    store.manifest_path(m.name, m.version).write_text(dump_manifest(m2))
    return store.get_manifest(m.name, m.version)


def _activate(conn, m):
    with tx(conn):
        conn.execute(
            "INSERT INTO models(name, version, files, source, status, updated_at)"
            " VALUES (?, ?, '[]', 'hf:x/y@0', 'active', ?)",
            (m.name, m.version, utcnow()),
        )


def test_score_job_skips_items_of_other_styles(env, conn, clock, breaker, tmp_path):
    cfg, client, _ = env
    m = _with_styles(cfg.models.dir, install_model(cfg.models.dir), ["photo"])
    _activate(conn, m)
    # 2 photos, 2 drawings, 1 drawing-or-3D, 1 not clear.
    ml = MockML(
        images=[basis(Style.PHOTO)] * 2
        + [basis(Style.DRAWING)] * 2
        + [mix(drawing=1, render=0.995)]
        + [mix(photo=1, drawing=1, render=1, text=1)]
    )
    route(conn, cfg, client, ml, clock, breaker)
    _, res = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.report["assets_scored"] == 3  # the photos and the unclear one
    assert res.report["assets_skipped_other_style"] == 3


def test_unsorted_items_run_every_model(env, conn, clock):
    cfg, client, _ = env
    m = _with_styles(cfg.models.dir, install_model(cfg.models.dir), ["drawing"])
    _activate(conn, m)
    _, res = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.report["assets_scored"] == 6


def test_a_model_with_safety_labels_scores_every_style(env, conn, clock, breaker):
    """Routing must never narrow what the child-safety filter sees."""
    cfg, client, _ = env
    labels = [*LABELS[:5], "child"]
    assert indicates_minor("child")
    m = _with_styles(cfg.models.dir, install_model(cfg.models.dir, labels=labels), ["drawing"])
    _activate(conn, m)
    route(conn, cfg, client, MockML(images=[basis(Style.PHOTO)] * 6), clock, breaker)
    assert counts(conn, cfg)["photo"] == 6
    _, res = run_score_job(conn, cfg, "main", client, NAME, sleep=clock.sleep, clock=clock)
    assert res.report["assets_scored"] == 6
    assert res.report["model_runs_on_every_style"] == 1
    assert res.report.counts().get("assets_skipped_other_style", 0) == 0


# -- manifests and labels -------------------------------------------------------------


def test_manifest_styles_round_trip_and_duplicates(tmp_path):
    m = install_model(tmp_path)
    m2 = _with_styles(tmp_path, m, ["drawing", "3d"])
    assert [s.value for s in m2.styles] == ["drawing", "3d"]
    raw = m2.model_dump(mode="json")
    raw["styles"] = ["photo", "photo"]
    with pytest.raises(ValueError, match="duplicate styles"):
        Manifest.model_validate(raw)
    raw["styles"] = ["anime"]
    with pytest.raises(ValueError):
        Manifest.model_validate(raw)


def test_labels_from_a_hugging_face_config(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"id2label": {"1": "dog", "0": "sky", "2": "tree"}}))
    assert load_labels(p, None)[0] == ["sky", "dog", "tree"]
    p.write_text(json.dumps({"id2label": {"0": "sky", "2": "tree"}}))
    with pytest.raises(Exception):  # noqa: B017 - a gap in the ids is refused
        load_labels(p, None)


# -- the starter catalogue ---------------------------------------------------------


def test_catalogue_manifests_are_pinned_and_safe():
    entries = catalogue.entries()
    assert {e.name for e in entries} == {
        "joycaption",
        "nudenet-320n",
        "paddle-ocr-en",
        "qwen4-35b",
        "smolvlm2-2b",
        "vit-photo-tagger",
        "wd-eva02-tagger",
        "wd-vit-tagger",
        "whisper-base",
        "yamnet-sounds",
    }
    files = sorted(p.stem for p in catalogue.CATALOGUE_DIR.glob("*.toml") if p.stem != "index")
    assert files == sorted(e.name for e in entries)
    docs = (ROOT / "docs/models.md").read_text()
    for e in entries:
        m = e.manifest
        assert m.locked and len(m.source.revision) == 40
        assert all(len(f.sha256 or "") == 64 and (f.bytes or 0) > 0 for f in m.files)
        # A describer looks at every picture and a listener at every video;
        # every other model says which styles.
        assert m.styles or m.task.value in ("caption", "speech", "sound")
        assert e.license and f"`{e.name}`" in docs and e.license in docs
    # Manifests only: no model files, and no labels files, in the repository.
    shipped = {p.suffix for p in catalogue.CATALOGUE_DIR.iterdir()}
    assert shipped == {".toml"}


def test_example_mapping_only_uses_catalogue_or_example_models():
    raw = tomllib.loads((ROOT / "config/mapping.example.toml").read_text())
    names = {r["model"] for r in raw.get("labels", [])}
    from siftar.convert import load_recipe, recipe_names

    converted = {load_recipe(r).name for r in recipe_names()}
    assert names <= {
        "example-tagger",
        "example-detector",
        *(e.name for e in catalogue.entries()),
        *converted,
    }
    assert not any(indicates_minor(r["label"]) for r in raw["labels"])


class StubFetcher:
    def __init__(self, store: ModelStore, ok: bool = True) -> None:
        self.store = store
        self.ok = ok
        self.fetched: list[str] = []

    def fetch(self, m):  # noqa: ANN001, ANN201
        self.fetched.append(m.key)

        class R:
            ok = self.ok

        return R()


def test_add_from_catalogue_goes_through_the_fetcher(tmp_path, monkeypatch):
    store = ModelStore(tmp_path / "models")
    store.ensure()
    with pytest.raises(catalogue.NotInCatalogue):
        catalogue.request_add(store.root, "../../etc")
    catalogue.request_add(store.root, "wd-vit-tagger")
    assert catalogue.requested(store.root) == {"wd-vit-tagger"}
    # A stray note for something not in the catalogue is dropped.
    (store.root / "requests" / "add-made-up").write_text("x")
    assert catalogue.overview(None, store.root)[1]["state"] == "waiting"
    monkeypatch.setattr(catalogue.shutil, "disk_usage", lambda p: type("U", (), {"free": 10**13}))
    f = StubFetcher(store)
    added = catalogue.take_requests(store)
    assert [m.key for m in added] == ["wd-vit-tagger@3.0.0"]
    assert catalogue.read_status(store.root)["wd-vit-tagger"]["state"] == "downloading"
    assert catalogue.fetch_requested(f, added) == {"wd-vit-tagger": "fetched"}
    assert f.fetched == ["wd-vit-tagger@3.0.0"]
    assert not catalogue.requested(store.root)
    assert store.manifest_path("wd-vit-tagger", "3.0.0").exists()
    states = {e["name"]: e["state"] for e in catalogue.overview(None, store.root)}
    assert states == {
        "hydra": "not_added",  # a converted model (tests/test_convert_service.py)
        "nudenet-320n": "not_added",
        "paddle-ocr-en": "not_added",
        "joycaption": "not_added",
        "qwen4-35b": "not_added",
        "smolvlm2-2b": "not_added",
        "vit-photo-tagger": "not_added",
        "wd-eva02-tagger": "not_added",
        "wd-vit-tagger": "downloaded",
        "whisper-base": "not_added",
        "yamnet-sounds": "not_added",
    }


def test_fetch_waits_for_disk_space(tmp_path, monkeypatch):
    store = ModelStore(tmp_path / "models")
    store.ensure()
    catalogue.request_add(store.root, "vit-photo-tagger")
    monkeypatch.setattr(catalogue.shutil, "disk_usage", lambda p: type("U", (), {"free": 1}))
    f = StubFetcher(store)
    assert catalogue.fetch_requested(f, catalogue.take_requests(store)) == {
        "vit-photo-tagger": "disk_space"
    }
    assert not f.fetched


def test_cli_catalogue_list_and_add(cfg, tmp_path, capsys):
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    conf = tmp_path / "siftar.toml"
    conf.write_text(
        f'[siftar]\ndata_dir = "{raw["siftar"]["data_dir"]}"\n'
        f'[models]\ndir = "{raw["models"]["dir"]}"\n'
    )
    assert cli.main(["--config", str(conf), "models", "catalogue"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["added"] for r in out["catalogue"]] == [False] * 10
    assert cli.main(["--config", str(conf), "models", "catalogue", "add", "vit-photo-tagger"]) == 0
    assert json.loads(capsys.readouterr().out)["added"] == "vit-photo-tagger@1.0.0"
    assert cli.main(["--config", str(conf), "models", "catalogue", "add", "nope"]) == 2


# -- the web page's view and actions -----------------------------------------------


@pytest.fixture
def http(cfg, conn, tmp_path):
    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    c = TestClient(create_app(Config.model_validate(raw), admin_key=ADMIN))
    yield c, Path(raw["models"]["dir"])
    c.close()


def test_models_page_shows_catalogue_styles_and_counts_only(http, conn):
    c, root = http
    body = c.get("/api/models", headers=AUTH).json()
    assert [e["state"] for e in body["catalogue"]] == ["not_added"] * 11
    assert set(body["catalogue"][0]) == {
        "name",
        "version",
        "title",
        "summary",
        "license",
        "upstream",
        "bytes",
        "ram_bytes",
        "styles",
        "needs_safety_model",
        "hears",
        "state",
    }
    assert [e["needs_safety_model"] for e in body["catalogue"]].count(True) == 1
    assert [e["hears"] for e in body["catalogue"]].count(True) == 1
    assert body["safety_model"] is False
    r = body["routing"]
    assert r["enabled"] and r["servers"] == [{"name": "main", "ml": False}]
    assert set(r["counts"]) == {
        "photo",
        "drawing",
        "3d",
        "text",
        "unknown",
        "two_styles",
        "not_sorted",
    }
    r = c.post("/api/models/catalogue", headers=AUTH, json={"name": "wd-vit-tagger"})
    assert r.status_code == 202
    assert (root / "requests" / "add-wd-vit-tagger").exists()
    r = c.post("/api/models/catalogue", headers=AUTH, json={"name": "not-there"})
    assert r.status_code == 404
    audit = [a[0] for a in conn.execute("SELECT action FROM audit")]
    assert "models.catalogue.add" in audit


def test_sort_by_style_needs_a_machine_learning_address(http):
    c, _ = http
    r = c.post("/api/jobs", headers=AUTH, json={"kind": "route", "instance": "main"})
    assert r.status_code == 422 and r.json()["error"] == "ml_url_missing"


def test_tend_passes_the_fetchers_catalogue_status_on(cfg, conn, tmp_path):
    from siftar.models.switch import CATALOGUE_KV, tend

    raw = cfg.model_dump(mode="json")
    raw["models"]["dir"] = str(tmp_path / "models")
    c2 = Config.model_validate(raw)
    store = ModelStore(c2.models.dir)
    store.ensure()
    (store.root / catalogue.STATUS_FILE).write_text(
        json.dumps(
            {
                "wd-vit-tagger": {"version": "3.0.0", "state": "refused", "at": "x"},
                "BAD NAME": {"state": "fetched"},
            }
        )
    )
    tend(conn, c2, store=store)
    assert json.loads(kv_get(conn, CATALOGUE_KV)) == {
        "wd-vit-tagger": {"version": "3.0.0", "state": "refused", "at": "x"}
    }
    states = {e["name"]: e["state"] for e in catalogue.overview(conn, store.root)}
    assert states["wd-vit-tagger"] == "refused"


# -- the machine-learning address on Settings > Immich servers ----------------------


def _test_again(http, checks, name="archive"):
    cid = http.post("/api/servers/check", headers=AUTH, json={"name": name}).json()["check"]
    assert checks() == 1
    return cid


def _ml(http, name="archive"):
    servers = http.get("/api/servers", headers=AUTH).json()["servers"]
    return {s["id"]: s for s in servers}[name]["ml_url"]


def test_machine_learning_address_set_kept_cleared_and_undone(web):  # noqa: F811
    http, checks, *_ = web
    _, r = _add(http, checks, roles=("tag",))
    assert r.status_code == 201 and _ml(http) is None
    save = {"name": "archive", "roles": ["tag"]}
    cid = _test_again(http, checks)
    r = http.post("/api/servers", headers=AUTH, json={**save, "check": cid, "ml_url": ML_URL + "/"})
    assert r.status_code == 201 and _ml(http) == ML_URL
    changed = r.json()["change"]
    # Left out: kept.
    cid = _test_again(http, checks)
    http.post("/api/servers", headers=AUTH, json={**save, "check": cid, "roles": ["tag", "target"]})
    assert _ml(http) == ML_URL
    # Public addresses need https, like the server's own address.
    cid = _test_again(http, checks)
    r = http.post(
        "/api/servers", headers=AUTH, json={**save, "check": cid, "ml_url": "http://ml.example.com"}
    )
    assert r.status_code == 409 and r.json()["error"] == "ml_url_policy"
    # Empty: removed.
    r = http.post("/api/servers", headers=AUTH, json={**save, "check": cid, "ml_url": ""})
    assert r.status_code == 201 and _ml(http) is None
    assert http.post(f"/api/servers/changes/{changed}/undo", headers=AUTH).status_code == 409


# -- tag new uploads sorts its own items first ----------------------------------------


def test_new_uploads_are_sorted_then_scored_by_their_styles_models(
    cfg, conn, breaker, clock, tmp_path, monkeypatch
):
    import test_autotag as ta

    from siftar import autotag
    from siftar.routing import job as rjob

    e = ta._make_env(cfg, conn, breaker, clock, tmp_path, video={"enabled": False})
    raw = e.cfg.model_dump(mode="json")
    raw["instances"][0]["ml_url"] = ML_URL
    e.cfg = Config.model_validate(raw)
    store = ModelStore(e.cfg.models.dir)
    _with_styles(store.root, store.get_manifest(NAME, "1.0.0"), ["drawing"])
    ml = MockML(images=[basis(Style.PHOTO)] * 2 + [basis(Style.DRAWING)])
    monkeypatch.setattr(rjob, "ml_client", lambda cfg_, inst: ml.client(breaker))
    try:
        e.backfill()  # nothing sorted yet: every model runs
        autotag.switch_on(e.conn, e.cfg, "main")
        new = e.immich.add_uploads(3, updated_at=ta._later(1))
        e.tend()
        e.work()
        assert ml.image_calls == 3
        tagged = [a for a in new if e.tags(a)]
        assert len(tagged) == 1  # only the drawing went through the drawing model
        assert counts(conn, e.cfg)["photo"] == 2
    finally:
        e.client.close()


def test_page_sees_the_download_start_and_why_it_failed(cfg, conn, tmp_path, monkeypatch):
    """The page reads the fetcher's copy in requests/, so a stale "failed" from an
    earlier try doesn't hide a running download, and a failure says why."""
    from siftar.failures import ErrorCode
    from siftar.models.fetcher import FetchError, Refusal, Refused
    from siftar.models.switch import CATALOGUE_KV

    store = ModelStore(tmp_path / "models")
    store.ensure()
    monkeypatch.setattr(catalogue.shutil, "disk_usage", lambda p: type("U", (), {"free": 10**13}))
    # The worker last saw an earlier try fail.
    old = {
        "wd-vit-tagger": {"version": "3.0.0", "state": "failed", "at": "2000-01-01T00:00:00+00:00"}
    }
    with tx(conn):
        kv_set(conn, CATALOGUE_KV, json.dumps(old))
    # The web service sees only requests/: hide the fetcher's own file from it.
    (store.root / "requests").mkdir(exist_ok=True)
    web_root = tmp_path / "web-view"
    (web_root / "requests").mkdir(parents=True)

    def page() -> dict:
        for p in (store.root / "requests").iterdir():
            (web_root / "requests" / p.name).write_bytes(p.read_bytes())
        for p in list((web_root / "requests").iterdir()):
            if not (store.root / "requests" / p.name).exists():
                p.unlink()
        return {e["name"]: e for e in catalogue.overview(conn, web_root)}["wd-vit-tagger"]

    assert page()["state"] == "failed"
    catalogue.request_add(store.root, "wd-vit-tagger")
    assert page()["state"] == "waiting"
    added = catalogue.take_requests(store)
    assert page()["state"] == "downloading"  # not the stale "failed"

    class Raises(StubFetcher):
        def __init__(self, store, exc):  # noqa: ANN001
            super().__init__(store)
            self.exc = exc

        def fetch(self, m):  # noqa: ANN001, ANN201
            raise self.exc

    for exc, state, why in [
        (FetchError(ErrorCode.CONNECT), "failed", "connect"),
        (OSError(), "failed", "io"),
        (Refused(Refusal.HASH), "refused", "hash"),
    ]:
        catalogue.fetch_requested(Raises(store, exc), added)
        e = page()
        assert (e["state"], e["why"]) == (state, why)

    class Report:
        ok = False
        refused = {"model.onnx": Refusal.TOO_LARGE}

    class Refuses(StubFetcher):
        def fetch(self, m):  # noqa: ANN001, ANN201
            return Report()

    catalogue.fetch_requested(Refuses(store), added)
    assert page()["why"] == "too_large"
    # Codes only: anything else in the file is dropped.
    mirror = store.root / "requests" / catalogue.MIRROR_FILE
    raw = json.loads(mirror.read_text())
    raw["wd-vit-tagger"]["why"] = "some free text"
    mirror.write_text(json.dumps(raw))
    assert "why" not in page()
    assert not catalogue.requested(store.root)  # the mirror is never a request
    catalogue.fetch_requested(StubFetcher(store), added)
    assert page()["state"] == "downloaded" and "why" not in page()
