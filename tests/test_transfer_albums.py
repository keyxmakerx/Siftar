"""New transfer: the albums to pick from, and what each key may do."""

from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient
from test_transfer import ALBUM, AUTH, KEY, run, spec, two  # noqa: F401 - a fixture

from siftar.api.app import WEB_DIR, create_app
from siftar.db import tx
from siftar.immich.client import _PickAlbumList
from siftar.leave import store as leave
from siftar.testing.mock_immich import CANARY
from siftar.transfer import TransferSpec, albums

URL = "/api/transfers/albums"
THEIRS = "a1b00000-0000-4000-8000-00000000dddd"


@pytest.fixture
def http(two):  # noqa: F811
    return TestClient(create_app(two[0], admin_key=KEY))


def read(two, http, name="main"):  # noqa: F811
    c2, conn, _, _, client = two
    r = http.post(URL, headers=AUTH, json={"instance": name})
    assert r.status_code == 202 and r.json()["state"] == "wanted" and r.json()["albums"] is None
    assert albums.tend(conn, c2, lambda _, n: client(n)) == 1
    return http.get(URL, headers=AUTH, params={"instance": name}).json()


def test_lists_own_albums_and_logs_no_name(two, http, logbuf):  # noqa: F811
    _, conn, src, dst, _ = two
    src.albums[THEIRS] = {"id": THEIRS, "albumName": "Theirs", "assets": set(), "ownerId": "x"}
    leave.add(conn, "main", leave.Kind.ALBUM, ALBUM, "Siftar")
    v = read(two, http)
    assert v["state"] == "ok" and THEIRS not in {a["id"] for a in v["albums"]}
    mine = next(a for a in v["albums"] if a["id"] == ALBUM)
    assert mine == {"id": ALBUM, "name": CANARY, "items": 4, "left_alone": True, "copies": False}
    assert src.writes == dst.writes == 0
    assert CANARY not in logbuf.getvalue()
    audit = conn.execute("SELECT * FROM audit").fetchall()
    assert not any(CANARY in str(tuple(r)) for r in audit)


def test_names_are_deleted_after_five_minutes(two, http):  # noqa: F811
    c2, conn, *_ = two
    read(two, http)
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=6)).isoformat(timespec="seconds")
    with tx(conn):
        conn.execute("UPDATE transfer_lists SET at = ?", (old,))
    assert http.get(URL, headers=AUTH, params={"instance": "main"}).json()["state"] == "none"
    assert albums.tend(conn, c2, None) == 0
    assert conn.execute("SELECT COUNT(*) FROM transfer_lists").fetchone()[0] == 0


def test_says_what_the_key_lacks(two, http):  # noqa: F811
    _, _, src, dst, _ = two
    src.permissions = ["asset.read", "album.read"]
    v = read(two, http)
    assert v["missing"]["source"] == ["asset.download"] and v["missing"]["move"] == ["asset.delete"]
    dst.permissions = ["all"]
    assert read(two, http, "backup")["missing"] == {
        "source": [],
        "move": [],
        "tags": [],
        "target": [],
        "target_tags": [],
    }


def test_needs_match_the_install_guide():
    text = (Path(__file__).parent.parent / "docs/install.md").read_text()
    for row, part in (("source", albums.SOURCE), ("target", albums.TARGET)):
        line = next(x for x in text.splitlines() if x.startswith(f"| Transfers: the {row}"))
        told = set(re.findall(r"`(\w+\.\w+)`", line.split("|")[2]))
        # Tags only matter when picking by tag or bringing tags along.
        more = albums.TARGET_TAGS if part is albums.TARGET else albums.TAGS
        assert told == {*part, *more}


@pytest.mark.parametrize(
    ("fault", "code"),
    [({"down": True}, None), ({"api_key": "other"}, "http_auth"), ({"version": (9, 9, 9)}, "id")],
)
def test_a_server_that_fails_gives_a_code(two, http, clock, fault, code):  # noqa: F811
    c2, conn, src, _, client = two
    run(c2, conn, client, spec(), clock)  # pins the server
    for k, x in fault.items():
        setattr(src, k, x)
    v = read(two, http)
    assert v["state"] == "failed" and v["albums"] is None
    assert v["code"] == ("identity_changed" if code == "id" else code or v["code"])
    assert v["code"]


def test_unknown_server_and_signed_out(http):
    assert http.post(URL, headers=AUTH, json={"instance": "nope"}).status_code == 404
    assert http.get(URL, params={"instance": "main"}).status_code == 401


def test_reads_while_a_job_runs(two, http):  # noqa: F811
    """On a thread of its own, so nothing on the worker's main thread is needed."""
    c2, _, _, _, client = two
    stop = albums.start(c2, lambda _, n: client(n))
    try:
        http.post(URL, headers=AUTH, json={"instance": "main"})
        until = time.monotonic() + 10
        while time.monotonic() < until:
            v = http.get(URL, headers=AUTH, params={"instance": "main"}).json()
            if v["state"] != "wanted":
                break
            time.sleep(0.1)
        assert v["state"] == "ok"
    finally:
        stop.set()


def test_an_unexpected_error_fails_once_and_the_reader_lives(two, http, logbuf):  # noqa: F811
    c2, _, _, _, client = two
    calls = []

    def factory(_, name):
        calls.append(name)
        if len(calls) == 1:
            raise RuntimeError(CANARY)
        return client(name)

    def answer():
        http.post(URL, headers=AUTH, json={"instance": "main"})
        until = time.monotonic() + 10
        while time.monotonic() < until:
            v = http.get(URL, headers=AUTH, params={"instance": "main"}).json()
            if v["state"] != "wanted":
                return v
            time.sleep(0.05)
        raise AssertionError("no answer")

    stop = albums.start(c2, factory)
    try:
        v = answer()
        assert (v["state"], v["code"]) == ("failed", "unknown")
        time.sleep(albums.POLL_S * 2.2)
        assert len(calls) == 1  # not tried again by itself
        assert answer()["state"] == "ok"
    finally:
        stop.set()
    assert CANARY not in logbuf.getvalue()


def test_the_reader_outlives_a_fault_outside_a_read(two, http, monkeypatch):  # noqa: F811
    c2, _, _, _, client = two
    real, calls = albums.prune, []

    def prune(conn):
        calls.append(1)
        if len(calls) == 1:
            raise TypeError
        real(conn)

    monkeypatch.setattr(albums, "prune", prune)
    http.post(URL, headers=AUTH, json={"instance": "main"})
    stop = albums.start(c2, lambda _, n: client(n))
    try:
        until = time.monotonic() + 10
        state = "wanted"
        while state == "wanted" and time.monotonic() < until:
            state = http.get(URL, headers=AUTH, params={"instance": "main"}).json()["state"]
            time.sleep(0.05)
        assert state == "ok" and len(calls) >= 2
    finally:
        stop.set()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_the_name_the_page_fills_in_is_one_the_server_takes():
    line = next(x for x in (WEB_DIR / "transfers.js").read_text().splitlines() if "const fit" in x)
    names = ["A\tb\r\nc", " " + "é" * 199 + " x", "\U0001f33b" * 300, "\n\t", "Lisbon 2024"]
    js = f"{line}\nconsole.log(JSON.stringify({json.dumps(names)}.map(fit)));"
    out = subprocess.run(["node", "-e", js], capture_output=True, check=True, timeout=30)
    got = json.loads(out.stdout)
    assert got == ["A b c", "é" * 199, "\U0001f33b" * 200, "", "Lisbon 2024"]
    assert all(spec(into=n).into == n for n in got if n)


def test_the_copies_keep_the_albums_name(two, http, clock):  # noqa: F811
    c2, conn, _, dst, client = two
    name = "Été 2024 – Zoë & 友達 #1"
    sp = spec(into=f"  {name} ")
    assert sp.into == name and TransferSpec.from_job("backup", sp.params()) == sp
    run(c2, conn, client, sp, clock)
    run(c2, conn, client, sp, clock, live=True)
    made = [a for a in dst.albums.values() if a["albumName"] == name]
    assert len(made) == 1 and len(made[0]["assets"]) == 4
    listed = read(two, http, "backup")["albums"]
    assert [a["copies"] for a in listed if a["name"] == name] == [True]
    for bad in ("", "   ", "two\nlines", "x" * 201):
        with pytest.raises(ValidationError):
            spec(into=bad)


def test_an_album_without_a_count():
    got = _PickAlbumList.model_validate({"items": [{"id": "a", "albumName": "b"}]})
    assert got.items[0].assetCount is None


def test_lists_siftars_tags_only(two, http, logbuf):  # noqa: F811
    _, conn, src, _, _ = two
    src._upsert([f"Siftar/Scene/{CANARY}", "Siftar/Scene/beach", "Mine/Own", "Siftarish/A/B"])
    v = read(two, http)
    # Not the family alone, which a transfer can't pick by.
    assert v["tags"] == ["Scene/beach", f"Scene/{CANARY}"]
    assert all(TransferSpec(source="main", target="backup", tags=[t]) for t in v["tags"])
    assert src.writes == 0 and CANARY not in logbuf.getvalue()
    assert not any(CANARY in str(tuple(r)) for r in conn.execute("SELECT * FROM audit"))
    http.post(URL, headers=AUTH, json={"instance": "main"})
    assert conn.execute("SELECT tags FROM transfer_lists").fetchone()[0] is None  # asked again


def test_albums_are_listed_when_tags_cannot_be_read(two, http, monkeypatch):  # noqa: F811
    from siftar.failures import SiftarError
    from siftar.immich.client import ImmichClient

    def refuse(*_):
        raise SiftarError()

    two[2].permissions = [*albums.SOURCE]
    monkeypatch.setattr(ImmichClient, "tags_under", refuse)
    v = read(two, http)
    assert v["state"] == "ok" and v["albums"] and v["tags"] is None
    assert v["missing"]["tags"] == ["tag.read"] and v["missing"]["source"] == []


def test_a_job_picked_by_tag_says_so(two, http):  # noqa: F811
    body = {
        "kind": "transfer",
        "source": "main",
        "instance": "backup",
        "tags": ["Scene/Sky", "A/B"],
    }
    job = http.post("/api/jobs", headers=AUTH, json=body).json()["job"]
    listed = http.get("/api/jobs", headers=AUTH).json()["jobs"]
    assert next(j for j in listed if j["id"] == job)["picked_tags"] == ["Scene/Sky", "A/B"]
