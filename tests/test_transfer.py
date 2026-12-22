"""Transfers: copy from one (mock) Immich to another, check, carry, undo."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from siftar.api.app import create_app
from siftar.config import Config
from siftar.db import connect, migrate, tx
from siftar.health import BreakerConfig, CircuitBreaker
from siftar.instances import make_client
from siftar.jobs import JobState
from siftar.rails import PauseReason
from siftar.testing.mock_immich import CANARY, USER_ALBUM_ID, MockImmich
from siftar.transfer import DryRunRequired, RolesMismatch, TransferSpec, run_transfer_job
from siftar.undo import run_undo
from siftar.worker import run_one

ALBUM = "a1b00000-0000-4000-8000-00000000bbbb"
KEY = "k" * 24
AUTH = {"authorization": f"Bearer {KEY}"}


@pytest.fixture
def two(cfg, secrets_dir, clock, logbuf):
    (secrets_dir / "backup.key").write_text("test-key\n")
    (secrets_dir / "backup.key").chmod(0o600)
    raw = cfg.model_dump(mode="json")
    raw["instances"] = [
        {
            "name": "main",
            "url": "http://immich-a:2283",
            "key_file": "main.key",
            "roles": ["source"],
        },
        {
            "name": "backup",
            "url": "http://immich-b:2283",
            "key_file": "backup.key",
            "roles": ["target"],
        },
    ]
    raw["siftar"]["batch_size"] = 3
    c2 = Config.model_validate(raw)
    src = MockImmich(n_images=6, owner_id="0b0b0b0b-0000-4000-8000-0000000000a1")
    dst = MockImmich(n_images=0, owner_id="0b0b0b0b-0000-4000-8000-0000000000b2")
    ids = src.asset_ids()
    # The picked album: four of the six items.
    src.albums[ALBUM] = {"id": ALBUM, "albumName": CANARY, "assets": set(ids[:4])}
    # The target already holds one of them (same bytes).
    dst.assets.append(dict(src.assets[0], tags=[], _data=src.original_bytes(ids[0])))
    dst.assets[-1]["id"] = "d0000000-0000-4000-8000-000000000001"
    dst._by_id = {a["id"]: a for a in dst.assets}
    dst.albums[USER_ALBUM_ID]["assets"] = set()
    mocks = {"main": src, "backup": dst}

    def client(name):
        br = CircuitBreaker(
            name, BreakerConfig(consecutive_failures=5, cooldown_s=300), clock=clock
        )
        return make_client(c2, c2.instance(name), breaker=br, transport=mocks[name].transport)

    conn = connect(c2.db_path)
    migrate(conn)
    yield c2, conn, src, dst, client
    conn.close()


def spec(**kw):
    return TransferSpec(source="main", target="backup", album=ALBUM, **kw)


def run(c2, conn, client, sp, clock, **kw):
    return run_transfer_job(
        conn, c2, sp, client("main"), client("backup"), sleep=clock.sleep, clock=clock, **kw
    )


def test_spec_rules():
    with pytest.raises(ValidationError):
        TransferSpec(source="main", target="main", album=ALBUM)
    with pytest.raises(ValidationError):
        TransferSpec(source="main", target="backup")
    with pytest.raises(ValidationError):
        TransferSpec(source="main", target="backup", album="not-an-id")
    s = TransferSpec(source="main", target="backup", album=ALBUM.upper(), into="Holiday")
    assert s.album == ALBUM
    assert TransferSpec.from_job("backup", s.params()) == s
    assert s.version() != spec().version()


def test_roles_must_match(two, clock):
    c2, conn, src, dst, client = two
    with pytest.raises(RolesMismatch):
        run_transfer_job(
            conn,
            c2,
            TransferSpec(source="backup", target="main", album=ALBUM),
            client("backup"),
            client("main"),
        )


def test_dry_run_counts_and_writes_nothing(two, clock):
    c2, conn, src, dst, client = two
    _, res = run(c2, conn, client, spec(), clock)
    r = res.report
    assert res.state is JobState.DONE
    assert r["picked"] == 4 and r["already_there"] == 1 and r["to_copy"] == 3
    assert r["megabytes_to_copy"] >= 3 and r["target_free_megabytes"] > 0
    assert src.writes == 0 and dst.writes == 0
    assert conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 0


def test_live_needs_a_dry_run(two, clock):
    c2, conn, src, dst, client = two
    with pytest.raises(DryRunRequired):
        run(c2, conn, client, spec(), clock, live=True)


def test_copy_carry_and_undo(two, clock, logbuf):
    c2, conn, src, dst, client = two
    ids = src.asset_ids()
    src.assets[1]["isFavorite"] = True
    src.assets[2]["visibility"] = "archive"
    src.assets[3]["exifInfo"]["rating"] = 4
    sp = spec(into="Holiday copies")
    run(c2, conn, client, sp, clock)
    job, res = run(c2, conn, client, sp, clock, live=True)
    r = res.report
    assert res.state is JobState.DONE
    assert r["copied"] == 3 and r["already_there"] == 1 and src.writes == 0

    copies = {dst._fill(a)["checksum"]: a for a in dst.assets}
    for i in range(4):
        s = src._fill(src.assets[i])
        assert s["checksum"] in copies  # byte for byte
        c = copies[s["checksum"]]
        assert c["originalFileName"] == s["originalFileName"]  # the name travels
    assert copies[src.assets[1]["checksum"]]["isFavorite"] is True
    assert copies[src.assets[2]["checksum"]]["visibility"] == "archive"
    assert copies[src.assets[3]["checksum"]]["exifInfo"]["rating"] == 4
    album = next(a for a in dst.albums.values() if a["albumName"] == "Holiday copies")
    assert len(album["assets"]) == 4
    assert dst.albums[USER_ALBUM_ID]["assets"] == set()

    states = dict(
        conn.execute("SELECT source_asset, state FROM transfers WHERE job_id = ?", (job,))
    )
    assert sorted(states.values()) == ["copied", "copied", "copied", "linked"]
    assert states[ids[0]] == "linked"

    # Running it again copies nothing new.
    run(c2, conn, client, sp, clock)
    _, again = run(c2, conn, client, sp, clock, live=True)
    assert again.report["copied"] == 0 and again.report["already_there"] == 4

    # Undo: dry run, then live. Only Siftar's three copies go to the trash.
    _, u = run_undo(conn, c2, "backup", client("backup"), job, sleep=clock.sleep, clock=clock)
    assert u.report["copies_trashed"] == 3 and not any(a["isTrashed"] for a in dst.assets)
    _, u = run_undo(
        conn, c2, "backup", client("backup"), job, live=True, sleep=clock.sleep, clock=clock
    )
    assert u.report["copies_trashed"] == 3
    trashed = [a for a in dst.assets if a["isTrashed"]]
    assert len(trashed) == 3
    assert not dst._by_id["d0000000-0000-4000-8000-000000000001"]["isTrashed"]
    assert src.writes == 0

    # Nothing from the libraries reached the logs or the database.
    db = b"".join(p.read_bytes() for p in c2.siftar.data_dir.glob("siftar.db*"))
    assert CANARY.encode() not in db
    assert CANARY not in logbuf.getvalue()
    assert b"Holiday copies" in db  # the operator's own album title, in the job's params


def test_damaged_download_is_not_uploaded(two, clock):
    c2, conn, src, dst, client = two
    bad = src.asset_ids()[2]
    src.corrupt_originals.add(bad)
    run(c2, conn, client, spec(), clock)
    _, res = run(c2, conn, client, spec(), clock, live=True)
    assert res.report["copied"] == 2 and res.report["error.checksum"] == 1
    assert len(dst.assets) == 3  # the one already there + two copies


def test_left_out(two, clock):
    c2, conn, src, dst, client = two
    src.assets[1]["visibility"] = "locked"
    src.assets[2]["visibility"] = "hidden"
    src._fill(src.assets[3])
    src.assets[3]["exifInfo"]["fileSizeInByte"] = 10**12
    src.assets[3]["livePhotoVideoId"] = None
    _, res = run(c2, conn, client, spec(), clock)
    r = res.report
    assert r["locked_skipped"] == 1 and r["hidden_skipped"] == 1 and r["too_large_skipped"] == 1
    assert r["to_copy"] == 0


def test_motion_parts_are_counted(two, clock):
    c2, conn, src, dst, client = two
    src.assets[1]["livePhotoVideoId"] = src.asset_ids()[5]
    _, res = run(c2, conn, client, spec(), clock)
    assert res.report["motion_parts_not_carried"] == 1


def test_stops_before_the_target_fills(two, clock):
    c2, conn, src, dst, client = two
    run(c2, conn, client, spec(), clock)
    dst.free_bytes = c2.transfer.min_free_bytes + 10
    _, res = run(c2, conn, client, spec(), clock, live=True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.TARGET_SPACE
    assert dst.writes == 0


def test_pauses_after_a_batch_of_bytes_and_continues(two, clock):
    c2, conn, src, dst, client = two
    raw = c2.model_dump(mode="json")
    raw["transfer"]["batch_bytes"] = 1024
    small = Config.model_validate(raw)
    run(small, conn, client, spec(), clock)
    job, res = run(small, conn, client, spec(), clock, live=True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.RUN_CAP
    assert res.report["copied"] == 1
    for _ in range(3):
        job, res = run(small, conn, client, spec(), clock, live=True, job_id=job)
    assert res.state is JobState.DONE
    n = conn.execute("SELECT COUNT(*) FROM transfers WHERE state = 'copied'").fetchone()[0]
    assert n == 3 and len(dst.assets) == 4


def test_pick_by_siftar_tags(two, clock):
    c2, conn, src, dst, client = two
    ids = src.asset_ids()
    sky = src._upsert(["Siftar/Scene/Sky"])[0]
    for aid in ids[4:6]:
        src._by_id[aid]["tags"].append(dict(sky))
    sp = TransferSpec(source="main", target="backup", tags=["Scene/Sky"])
    _, res = run(c2, conn, client, sp, clock)
    assert res.report["picked"] == 2 and res.report["to_copy"] == 2
    sp = TransferSpec(source="main", target="backup", tags=["Scene/Sky", "Scene/Beach"])
    _, res = run(c2, conn, client, sp, clock)
    assert res.report["picked"] == 0 and res.report["tags_not_on_source"] == 1


def test_from_the_web_page(two, clock):
    c2, conn, src, dst, client = two

    def work():
        return run_one(
            conn, c2, client_factory=lambda cfg, name: client(name), sleep=clock.sleep, clock=clock
        )

    http = TestClient(create_app(c2, admin_key=KEY))
    bad = {"kind": "transfer", "instance": "main", "source": "backup", "album": ALBUM}
    assert http.post("/api/jobs", headers=AUTH, json=bad).json() == {"error": "roles"}
    assert (
        http.post(
            "/api/jobs",
            headers=AUTH,
            json={"kind": "tag", "instance": "backup", "album": ALBUM},
        ).status_code
        == 422
    )
    body = {"kind": "transfer", "instance": "backup", "source": "main", "album": ALBUM}
    dry = http.post("/api/jobs", headers=AUTH, json=body).json()["job"]
    assert work() == dry
    plan = http.get(f"/api/jobs/{dry}/plan", headers=AUTH).json()
    assert plan["can_write"] and plan["job"]["source"] == "main"
    assert plan["job"]["counts"]["to_copy"] == 3
    assert {c["name"] for c in plan["checks"]} >= {"copy_only", "target_space"}
    live = http.post(f"/api/jobs/{dry}/write", headers=AUTH).json()["job"]
    work()
    assert http.get(f"/api/jobs/{live}", headers=AUTH).json()["counts"]["copied"] == 3
    hist = http.get("/api/history", headers=AUTH).json()["batches"]
    assert sum(b["changes"].get("asset.upload", 0) for b in hist) == 3
    u = http.post(f"/api/jobs/{live}/undo", headers=AUTH, json={"live": True}).json()["job"]
    work()
    assert http.get(f"/api/jobs/{u}", headers=AUTH).json()["counts"]["copies_trashed"] == 3
    for path in ("/api/status", "/api/jobs", "/api/history", f"/api/jobs/{dry}/plan"):
        assert CANARY not in http.get(path, headers=AUTH).text
    http.close()


# -- move ---------------------------------------------------------------------


def _trashed(m):
    return {a["id"] for a in m.assets if a["isTrashed"]}


def test_move_dry_run_counts_and_writes_nothing(two, clock):
    c2, conn, src, dst, client = two
    src.assets[1]["livePhotoVideoId"] = src.asset_ids()[5]
    _, res = run(c2, conn, client, spec(mode="move"), clock)
    r = res.report
    assert r["to_copy"] == 3 and r["already_there"] == 1
    assert r["to_move"] == 3 and r["kept_on_source_motion"] == 1
    assert src.writes == 0 and dst.writes == 0


def test_move_checks_then_trashes_originals_and_undo_restores(two, clock):
    c2, conn, src, dst, client = two
    ids = src.asset_ids()
    sp = spec(mode="move")
    run(c2, conn, client, sp, clock)
    job, res = run(c2, conn, client, sp, clock, live=True)
    assert res.state is JobState.DONE
    assert res.report["copied"] == 3 and res.report["moved"] == 4
    assert _trashed(src) == set(ids[:4])  # in the trash, not gone
    assert not _trashed(dst)
    # Every moved original has a matching copy on the target.
    held = {dst._fill(a)["checksum"] for a in dst.assets if not a["isTrashed"]}
    assert all(src._fill(src._by_id[i])["checksum"] in held for i in ids[:4])

    _, u = run_undo(
        conn,
        c2,
        "backup",
        client("backup"),
        job,
        live=True,
        others={"main": client("main")},
        sleep=clock.sleep,
        clock=clock,
    )
    assert u.report["originals_restored"] == 4 and u.report["copies_trashed"] == 3
    assert not _trashed(src)
    assert len(_trashed(dst)) == 3
    assert not dst._by_id["d0000000-0000-4000-8000-000000000001"]["isTrashed"]


def test_undo_of_a_move_needs_the_source(two, clock):
    c2, conn, src, dst, client = two
    sp = spec(mode="move")
    run(c2, conn, client, sp, clock)
    job, _ = run(c2, conn, client, sp, clock, live=True)
    from siftar.undo import CannotUndo

    with pytest.raises(CannotUndo):
        run_undo(conn, c2, "backup", client("backup"), job, sleep=clock.sleep, clock=clock)


def test_move_pauses_at_the_removal_cap(two, clock):
    c2, conn, src, dst, client = two
    raw = c2.model_dump(mode="json")
    raw["rails"]["destructive_cap"] = 2
    small = Config.model_validate(raw)
    sp = spec(mode="move")
    run(small, conn, client, sp, clock)
    job, res = run(small, conn, client, sp, clock, live=True)
    assert res.state is JobState.PAUSED and res.reason is PauseReason.DESTRUCTIVE_CAP
    assert len(_trashed(src)) == 2
    for _ in range(3):
        job, res = run(small, conn, client, sp, clock, live=True, job_id=job)
    assert res.state is JobState.DONE and len(_trashed(src)) == 4


def test_move_finishes_an_original_after_a_failed_trash_call(two, clock):
    c2, conn, src, dst, client = two
    sp = spec(mode="move")
    run(c2, conn, client, sp, clock)
    failed = {"n": 0}

    def flaky(request):
        import httpx

        if request.method == "DELETE" and request.url.path == "/api/assets" and not failed["n"]:
            failed["n"] += 1
            return httpx.Response(503, json={"message": CANARY})
        return None

    src.hook = flaky
    _, res = run(c2, conn, client, sp, clock, live=True)
    assert res.state is JobState.DONE and failed["n"] == 1
    assert res.report["copied"] == 3 and res.report["moved"] == 4
    assert len(dst.assets) == 4  # no second copy of the one that failed to move


def test_move_from_the_web_page_needs_the_target_typed(two, clock):
    c2, conn, src, dst, client = two

    def work():
        return run_one(
            conn, c2, client_factory=lambda cfg, name: client(name), sleep=clock.sleep, clock=clock
        )

    http = TestClient(create_app(c2, admin_key=KEY))
    body = {
        "kind": "transfer",
        "instance": "backup",
        "source": "main",
        "album": ALBUM,
        "mode": "move",
    }
    dry = http.post("/api/jobs", headers=AUTH, json=body).json()["job"]
    work()
    plan = http.get(f"/api/jobs/{dry}/plan", headers=AUTH).json()
    assert plan["job"]["move"] and {c["name"] for c in plan["checks"]} >= {
        "move_gate",
        "destructive_cap",
    }
    url = f"/api/jobs/{dry}/write"
    assert http.post(url, headers=AUTH).json() == {"error": "confirm_target"}
    assert (
        http.post(url, headers=AUTH, json={"confirm_target": "main"}).json()["error"]
        == "confirm_target"
    )
    live = http.post(url, headers=AUTH, json={"confirm_target": "backup"}).json()["job"]
    work()
    assert http.get(f"/api/jobs/{live}", headers=AUTH).json()["counts"]["moved"] == 4
    u = http.post(f"/api/jobs/{live}/undo", headers=AUTH, json={"live": True}).json()["job"]
    work()
    counts = http.get(f"/api/jobs/{u}", headers=AUTH).json()["counts"]
    assert counts["originals_restored"] == 4 and not _trashed(src)
    http.close()


@pytest.mark.parametrize("duration", ["0:00:05.00000", 5000, None])
def test_a_video_copies_whatever_way_its_length_is_told(two, clock, duration):
    # Text before Immich v3, milliseconds since.
    c2, conn, src, dst, client = two
    src.assets[1] |= {"type": "VIDEO", "duration": duration}
    s, t = client("main"), client("backup")
    kw = {"sleep": clock.sleep, "clock": clock}
    run_transfer_job(conn, c2, spec(), s, t, **kw)
    _, res = run_transfer_job(conn, c2, spec(), s, t, live=True, **kw)
    assert res.state is JobState.DONE and res.report["copied"] == 3


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_a_stopped_run_goes_on_where_it_was(two, clock, monkeypatch, mode):
    from siftar.jobs import JobRunner, ask_stop, job_row

    c2, conn, src, dst, client = two
    seen = []
    one = JobRunner._one

    def watched(self, asset_id, *a):
        one(self, asset_id, *a)
        seen.append(asset_id)
        if len(seen) == stop_at:
            with tx(conn):
                ask_stop(conn, self.job_id)

    monkeypatch.setattr(JobRunner, "_one", watched)

    def work():
        run_one(conn, c2, client_factory=lambda c, i: client(i), sleep=clock.sleep, clock=clock)

    key = "k" * 24
    auth = {"authorization": f"Bearer {key}"}
    with TestClient(create_app(c2, admin_key=key)) as http:
        ask = {"kind": "transfer", "instance": "backup", "source": "main", "album": ALBUM}
        if mode == "move":
            ask["mode"] = "move"
        stop_at = 0
        dry = http.post("/api/jobs", headers=auth, json=ask).json()["job"]
        work()
        body = {"confirm_target": "backup"} if mode == "move" else {}
        live = http.post(f"/api/jobs/{dry}/write", headers=auth, json=body).json()["job"]
        seen.clear()
        stop_at = 2
        work()
        assert job_row(conn, live)["state"] == "failed"
        if mode == "move":
            r = http.post(f"/api/jobs/{live}/continue", headers=auth, json={})
            assert r.json() == {"error": "confirm_target"}
        r = http.post(f"/api/jobs/{live}/continue", headers=auth, json=body)
        assert r.status_code == 200, r.text
        work()
    assert job_row(conn, live)["state"] == "done"
    assert len(seen) == 4 and len(set(seen)) == 4
    uploads = conn.execute(
        "SELECT COUNT(*) FROM ledger WHERE job_id = ? AND action = 'asset.upload'", (live,)
    ).fetchone()[0]
    assert uploads == 3  # the fourth was there already
