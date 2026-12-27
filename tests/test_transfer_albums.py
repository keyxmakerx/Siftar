"""New transfer: the albums to pick from, and what each key may do."""

from __future__ import annotations

import datetime as dt
import re
import time
from pathlib import Path

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient
from test_transfer import ALBUM, AUTH, KEY, run, spec, two  # noqa: F401 - a fixture

from siftar.api.app import create_app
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
    assert read(two, http, "backup")["missing"] == {"source": [], "move": [], "target": []}


def test_needs_match_the_install_guide():
    text = (Path(__file__).parent.parent / "docs/install.md").read_text()
    for row, part in (("source", albums.SOURCE), ("target", albums.TARGET)):
        line = next(x for x in text.splitlines() if x.startswith(f"| Transfers: the {row}"))
        told = set(re.findall(r"`(\w+\.\w+)`", line.split("|")[2]))
        assert told - {"tag.read"} == set(part)  # tags only matter when picking by tag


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
