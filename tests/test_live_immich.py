"""Siftar against a real, throwaway Immich server: write, then undo.

The other tests use an in-memory Immich, which only knows what we think
Immich does. This one runs the real ``siftar`` command line against the real
server, and looks at the result through Immich's own API. After each undo the
whole library must be exactly as it was before.

Skipped unless SIFTAR_LIVE_IMMICH holds the server's address. The server must
be brand new: the test makes the first account itself and stops if there is
one already, so it can't run against an Immich anyone uses. Pictures are
generated flat colours. See tests/live/immich.compose.yaml, and
.github/workflows/live.yml for how CI runs it.

With SIFTAR_LIVE_IMAGE set, commands run in that Siftar image instead of from
the source tree, read-only and without capabilities, as in compose.yaml.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from PIL import Image
from test_check import install
from test_dupvideo import RAW, dots
from test_scoring import NAME, install_model

from siftar import autotag
from siftar.config import load
from siftar.db import connect, tx, utcnow
from siftar.describe import blocks
from siftar.dupvideo import store as dups
from siftar.health import BreakerConfig, CircuitBreaker
from siftar.immich.client import ImmichClient
from siftar.instances import make_client
from siftar.leave import store as leave
from siftar.leave.guard import UNDO
from siftar.models.store import ModelStore
from siftar.tagging import scores
from siftar.worker import run_one

URL = os.environ.get("SIFTAR_LIVE_IMMICH", "").rstrip("/")
IMAGE = os.environ.get("SIFTAR_LIVE_IMAGE", "")
pytestmark = pytest.mark.skipif(not URL, reason="SIFTAR_LIVE_IMMICH is not set")

ROOT = Path(__file__).parent.parent
# What the tiny model answers for each colour (see test_scoring.W).
COLOURS = {
    "Sky": (40, 90, 230),
    "Grass": (40, 200, 40),
    "Sunset": (230, 60, 40),
    "Night": (10, 10, 10),
}
PER_COLOUR = 3
USER_TAG = "My own/Tag"
KEYS = {
    "main": ["Every key", "Tagging", "Rules: albums", "Rules: archive, favourite, rating"]
    + ["Rules: stacks", "Rules: trash", "Rules: rename", "Rules: duplicates as stacks"]
    + ["Leave alone"]
    + ["Transfers: the source", "Transfers in move mode"],
    "backup": ["Every key", "Transfers: the target"],
}


def documented_permissions(rows: list[str]) -> list[str]:
    """The permissions docs/install.md tells people to tick, so the docs are tested too."""
    text = (ROOT / "docs/install.md").read_text()
    out: set[str] = set()
    for row in rows:
        line = next(x for x in text.splitlines() if x.startswith(f"| {row}"))
        out |= set(re.findall(r"`(\w+\.\w+)`", line.split("|")[2]))
    return sorted(out)


def video(rgb: tuple[int, int, int]) -> bytes:
    """Four seconds of a flat colour, made by this machine's ffmpeg or the image's."""
    colour = "0x" + bytes(rgb).hex()
    return encode(["-f", "lavfi", "-i", f"color={colour}:s=480x480:r=10:d=4"])


def encode(args: list[str], data: bytes = b"") -> bytes:
    """An mp4 from ffmpeg, which reads ``data`` at pipe:0."""
    cmd = ["ffmpeg"]
    if not shutil.which("ffmpeg"):
        cmd = ["docker", "run", "--rm", "-i", "--entrypoint", "ffmpeg", IMAGE]
    cmd += ["-v", "error", *args, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-f", "mp4"]
    cmd += ["-movflags", "frag_keyframe+empty_moov", "pipe:1"]
    return subprocess.run(cmd, input=data, check=True, capture_output=True, timeout=120).stdout


def picture(rgb: tuple[int, int, int], n: int) -> bytes:
    """A flat colour; ``n`` changes one corner so that every file is different.

    Square, because the tiny model averages the padding other shapes get.
    """
    im = Image.new("RGB", (480, 480), rgb)
    im.paste((n * 7 % 256, n * 13 % 256, n * 29 % 256), (0, 0, 8, 8))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def photo(rgb: tuple[int, int, int]) -> bytes:
    """A flat colour as a camera would save it: made-up camera, a day, a place."""
    im = Image.new("RGB", (480, 480), rgb)
    exif = Image.Exif()
    exif[0x010F], exif[0x0110] = "Acme", "Shot One"
    exif.get_ifd(0x8769)[0x9003] = "2019:05:04 12:00:00"
    # The middle of a big city, so that every place name list has it.
    exif.get_ifd(0x8825).update({1: "N", 2: (38.0, 43.0, 20.0), 3: "W", 4: (9.0, 8.0, 21.0)})
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=95, exif=exif)
    return buf.getvalue()


@dataclass
class Account:
    """One Immich user, seen through Immich's own API with a full session."""

    http: httpx.Client
    user_id: str
    ids: dict[str, list[str]] = field(default_factory=dict)  # colour -> asset ids

    def call(self, method: str, path: str, **kw: Any) -> Any:
        r = self.http.request(method, path, **kw)
        # Everything on this server is made up, so its answer may be shown.
        assert r.is_success, f"{method} {path}: {r.status_code} {r.text[:500]}"
        return r.json() if r.content else None

    def api_key(self, permissions: list[str]) -> str:
        body = {"name": "siftar", "permissions": permissions}
        return self.call("POST", "/api-keys", json=body)["secret"]

    def upload(self, data: bytes, n: int, taken: dt.datetime, kind: str = "image/png") -> str:
        when = taken.isoformat().replace("+00:00", "Z")
        form = {"fileCreatedAt": when, "fileModifiedAt": when}
        if self.call("GET", "/server/version")["major"] < 4:
            form |= {"deviceAssetId": f"live-{n}", "deviceId": "live-test"}
        files = {"assetData": (f"made-up-{n}.{kind[-3:]}", data, kind)}
        return self.call("POST", "/assets", data=form, files=files)["id"]

    def all_assets(self, **query: Any) -> list[str]:
        body = {"size": 1000, **query}
        return sorted(
            a["id"] for a in self.call("POST", "/search/metadata", json=body)["assets"]["items"]
        )

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """All that Siftar could have changed, per asset."""
        albums: dict[str, set[str]] = {}
        for a in self.call("GET", "/albums"):
            for i in self.all_assets(albumIds=[a["id"]]):
                albums.setdefault(i, set()).add(a["albumName"])
        out = {}
        for i in sorted({x for ids in self.ids.values() for x in ids}):
            a = self.call("GET", f"/assets/{i}")
            out[i] = {
                "tags": sorted(t["value"] for t in a.get("tags") or []),
                "favorite": a["isFavorite"],
                "visibility": a["visibility"],
                "trashed": a["isTrashed"],
                "rating": a["exifInfo"].get("rating"),
                "description": a["exifInfo"].get("description") or "",
                "stacked": a.get("stack") is not None,
                "albums": sorted(albums.get(i, ())),
            }
        return out


def wait_for(check, what: str, timeout_s: float = 120) -> None:  # noqa: ANN001
    end = time.monotonic() + timeout_s
    while not check():
        assert time.monotonic() < end, f"timed out waiting for {what}"
        time.sleep(0.5)


def settles_at(acct: Account, want: dict[str, dict[str, Any]]) -> None:
    """The library is ``want``, and still is once Immich's background jobs ran.

    Immich writes tags and ratings to sidecar files and reads them back later;
    a change that comes back that way would be a failed undo.
    """
    end = time.monotonic() + 30
    while (got := acct.snapshot()) != want and time.monotonic() < end:
        time.sleep(1)
    assert got == want
    time.sleep(5)
    assert acct.snapshot() == want


class Siftar:
    """The real command line, one process per command, with its own folders."""

    def __init__(self, home: Path, keys: dict[str, str]) -> None:
        self.home = home
        for d in ("data", "secrets", "models", "rules"):
            (home / d).mkdir()
        roles = {"main": ["tag", "reorganize", "source"], "backup": ["target"]}
        toml = [
            f'[siftar]\ndata_dir = "{home}/data"\nsecrets_dir = "{home}/secrets"',
            f'[models]\ndir = "{home}/models"',
            f'[tagging]\nmapping = "{home}/mapping.toml"',
            f'[rules]\nfile = "{home}/rules/rules.toml"\nallow_trash = true',
            "[rails]\nwrites_per_minute = 6000",
            "[transfer]\nmin_free_bytes = 0",
            "[retry]\nschedule_s = [1, 2]",
        ]
        for name, key in keys.items():
            f = home / "secrets" / f"{name}.key"
            f.write_text(key + "\n")
            f.chmod(0o600)
            toml.append(
                f'[[instances]]\nname = "{name}"\nurl = "{URL}"\nkey_file = "{name}.key"\n'
                f"roles = {json.dumps(roles[name])}"
            )
        (home / "siftar.toml").write_text("\n".join(toml) + "\n")
        (home / "mapping.toml").write_text(
            "".join(
                f'[[labels]]\nmodel = "{NAME}"\nlabel = "{c.lower()}"\ntag = "Scene/{c}"\n'
                "threshold = 0.6\n"
                for c in COLOURS
            )
        )

    def __call__(self, *args: str, code: int = 0) -> dict[str, Any]:
        cmd = [sys.executable, "-m", "siftar"]
        if IMAGE:
            cmd = ["docker", "run", "--rm", "--read-only", "--cap-drop", "ALL"]
            cmd += ["--security-opt", "no-new-privileges:true", "--network", "host"]
            cmd += ["--tmpfs", "/tmp", "--user", f"{os.getuid()}:{os.getgid()}"]
            cmd += ["-v", f"{self.home}:{self.home}", IMAGE]
        cmd += ["--config", str(self.home / "siftar.toml"), *args]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        # Output is counts, codes and ids only, by design.
        assert r.returncode == code, (
            f"siftar {' '.join(args)}: {r.returncode}\n{r.stdout}{r.stderr}"
        )
        return json.loads(r.stdout)

    def undo(self, kind: str, job: int, *where: str) -> dict[str, int]:
        """Dry run, then for real. Returns the live counts; nothing may be left over."""
        dry = self(kind, "undo", str(job), *where)["counts"]
        live = self(kind, "undo", str(job), *where, "--live")["counts"]
        assert "undo_conflicts" not in live, live
        assert dry["assets_changed"] == live["assets_changed"]
        return live


@dataclass
class Live:
    main: Account
    backup: Account
    siftar: Siftar
    keys: dict[str, str]


@pytest.fixture(scope="module")
def live(tmp_path_factory) -> Live:
    # Two locks against ever running on someone's own server: this computer
    # only, and only a server that has never had an account.
    assert urlsplit(URL).hostname in ("127.0.0.1", "localhost"), "use a throwaway local server"
    api = URL + "/api"

    def session(email: str) -> Account:
        c = httpx.Client(base_url=api, timeout=60)
        r = c.post("/auth/login", json={"email": email, "password": "throwaway-1"})
        assert r.is_success, r.status_code
        body = r.json()
        c.cookies.clear()
        c.headers["authorization"] = f"Bearer {body['accessToken']}"
        return Account(c, body["userId"])

    config = httpx.get(f"{api}/server/config", timeout=60).json()
    assert config["isInitialized"] is False, "this Immich already has an account: not touching it"
    who = {"email": "main@example.org", "password": "throwaway-1", "name": "Main"}
    assert httpx.post(f"{api}/auth/admin-sign-up", json=who, timeout=60).is_success
    main = session("main@example.org")
    who = {"email": "backup@example.org", "password": "throwaway-1", "name": "Backup"}
    main.call("POST", "/admin/users", json=who)
    backup = session("backup@example.org")

    t0 = dt.datetime(2026, 1, 1, 12, tzinfo=dt.UTC)
    n = 0
    for c, (colour, rgb) in enumerate(COLOURS.items()):
        for k in range(PER_COLOUR):
            n += 1
            # Pictures of one colour are 2 seconds apart (a burst), colours a day apart.
            taken = t0 + dt.timedelta(days=c, seconds=2 * k)
            main.ids.setdefault(colour, []).append(main.upload(picture(rgb, n), n, taken))
    # One video, so that playback, frames and copying a video are covered too.
    clip = video(COLOURS["Night"])
    main.ids["Night"].append(main.upload(clip, n + 1, t0 + dt.timedelta(days=9), "video/mp4"))
    everything = [i for ids in main.ids.values() for i in ids]
    for i in everything:
        wait_for(
            lambda i=i: (
                main.http.get(f"/assets/{i}/thumbnail", params={"size": "preview"}).is_success
            ),
            "previews",
        )

    # Things the user did, which must survive all that follows.
    sky, grass = main.ids["Sky"], main.ids["Grass"]
    tag = main.call("PUT", "/tags", json={"tags": [USER_TAG]})[0]["id"]
    main.call("PUT", "/tags/assets", json={"tagIds": [tag], "assetIds": sky[:2]})
    main.call("POST", "/albums", json={"albumName": "My own album", "assetIds": grass})
    main.call("PUT", "/assets", json={"ids": sky[:1], "isFavorite": True})
    main.call("PUT", "/assets", json={"ids": grass[:1], "rating": 2})
    main.call("PUT", f"/assets/{sky[0]}", json={"description": "Made-up words"})
    wait_for(lambda: main.snapshot()[grass[0]]["rating"] == 2, "the rating")
    time.sleep(5)  # sidecar jobs

    keys = {
        "main": main.api_key(documented_permissions(KEYS["main"])),
        "backup": backup.api_key(documented_permissions(KEYS["backup"])),
    }
    siftar = Siftar(tmp_path_factory.mktemp("siftar"), keys)
    store = ModelStore(siftar.home / "models")
    m = install_model(store.root)
    store.write_receipt(m, files=len(m.files), nbytes=sum(f.bytes or 0 for f in m.files))
    siftar("models", "test", m.key)
    siftar("models", "activate", m.key)
    for name in keys:
        siftar("pin", "--instance", name)
    return Live(main, backup, siftar, keys)


def tag_everything(live: Live) -> tuple[int, dict[str, int]]:
    s = live.siftar
    s("inventory", "--instance", "main")
    s("score", "--instance", "main", "--model", NAME)
    s("tag", "plan", "--instance", "main")
    r = s("tag", "apply", "--instance", "main")
    return r["job"], r["counts"]


def test_tags_go_on_and_come_off(live):
    before = live.main.snapshot()
    n = len(before)
    s = live.siftar
    assert s("inventory", "--instance", "main")["state"] == "done"
    assert s("score", "--instance", "main", "--model", NAME)["state"] == "done"

    plan = s("tag", "plan", "--instance", "main")["counts"]
    assert plan["tags_added"] == n and plan["assets_changed"] == n
    assert live.main.snapshot() == before  # a dry run writes nothing

    done = s("tag", "apply", "--instance", "main")
    assert done["counts"]["tags_added"] == n
    want = {i: dict(v) for i, v in before.items()}
    for colour, ids in live.main.ids.items():
        for i in ids:
            want[i]["tags"] = sorted([*before[i]["tags"], f"Siftar/Scene/{colour}"])
    settles_at(live.main, want)

    again = s("tag", "apply", "--instance", "main")["counts"]
    assert again["assets_unchanged"] == n and "tags_added" not in again

    undone = s.undo("tag", done["job"], "--instance", "main")
    assert undone["tags_removed"] == n
    settles_at(live.main, before)


RULES = """
album_prefix = "Siftar: "
stack_within_s = 5
[[rules]]
title = "Sky"
when = { all = ["Scene/Sky"] }
then = { album = "Sky", favorite = true }
[[rules]]
title = "Grass"
when = { all = ["Scene/Grass"] }
then = { archive = true, rating = 4 }
[[rules]]
title = "Sunset"
when = { all = ["Scene/Sunset"] }
then = { stack = true }
[[rules]]
title = "Night"
when = { all = ["Scene/Night"] }
then = { trash = true }
"""


def test_rules_apply_and_undo(live):
    before = live.main.snapshot()
    tag_job, _ = tag_everything(live)
    tagged = live.main.snapshot()
    s = live.siftar
    (s.home / "rules/rules.toml").write_text(RULES)
    s("rules", "plan", "--instance", "main")
    assert live.main.snapshot() == tagged
    done = s(
        "rules", "apply", "--instance", "main", "--confirm-large", "--confirm-trash", "main"
    )  # fmt: skip

    want = {i: dict(v) for i, v in tagged.items()}
    for i in live.main.ids["Sky"]:
        want[i] |= {"favorite": True, "albums": ["Siftar: Sky"]}
    for i in live.main.ids["Grass"]:
        want[i] |= {"visibility": "archive", "rating": 4}
    for i in live.main.ids["Sunset"]:
        want[i] |= {"stacked": True}
    for i in live.main.ids["Night"]:
        want[i] |= {"trashed": True}
    settles_at(live.main, want)

    s.undo("rules", done["job"], "--instance", "main")
    settles_at(live.main, tagged)
    s.undo("tag", tag_job, "--instance", "main")
    settles_at(live.main, before)


@pytest.mark.parametrize(("mode", "colour"), [("copy", "Sunset"), ("move", "Night")])
def test_transfer_and_undo(live, mode, colour):
    main, backup, s = live.main, live.backup, live.siftar
    before = main.snapshot()
    ids = main.ids[colour]
    title = f"Picked to {mode}"
    album = main.call("POST", "/albums", json={"albumName": title, "assetIds": ids})["id"]
    # One of Siftar's tags and one of the user's own: only the first goes along.
    carried = main.call("PUT", "/tags", json={"tags": ["Siftar/Made/Carried"]})[0]["id"]
    own = main.call("PUT", "/tags", json={"tags": [USER_TAG]})[0]["id"]
    main.call("PUT", "/tags/assets", json={"tagIds": [carried, own], "assetIds": ids})
    time.sleep(5)  # sidecar jobs
    picked = main.snapshot()
    sums = {main.call("GET", f"/assets/{i}")["checksum"] for i in ids}

    args = ["--from", "main", "--to", "backup", "--album", album, "--into", colour, "--with-tags"]
    confirm = []
    if mode == "move":
        args.append("--move")
        confirm = ["--confirm-target", "backup"]
    s("transfer", "plan", *args)
    assert backup.all_assets() == []
    done = s("transfer", "apply", *args, *confirm)
    assert done["counts"]["copied"] == len(ids)

    copies = backup.all_assets()
    assert {backup.call("GET", f"/assets/{i}")["checksum"] for i in copies} == sums
    assert len(copies) == len(ids)
    # Still there once Immich has read each new file's own details.
    for _ in range(2):
        for i in copies:
            on = {t["value"] for t in backup.call("GET", f"/assets/{i}")["tags"]}
            assert on == {"Siftar/Made/Carried"}
        time.sleep(5)
    want = {i: dict(v) for i, v in picked.items()}
    if mode == "move":
        for i in ids:
            want[i] |= {"trashed": True}
        # Items in the trash aren't listed in their album until they come back.
        for i in ids:
            want[i]["albums"] = main.snapshot()[i]["albums"]
    settles_at(main, want)

    s.undo("transfer", done["job"], "--to", "backup")
    settles_at(main, picked)
    assert backup.all_assets() == []
    assert all(backup.call("GET", f"/assets/{i}")["isTrashed"] for i in copies)
    main.call("DELETE", f"/albums/{album}")
    # Off the items one tag at a time, and off for good, before the tag itself goes:
    # deleting a tag leaves it in the sidecar files, and Immich can read it back.
    main.call("DELETE", f"/tags/{own}/assets", json={"ids": ids})
    tagged = {i: dict(v) for i, v in before.items()}
    for i in ids:
        tagged[i]["tags"] = sorted([*before[i]["tags"], "Siftar/Made/Carried"])
    settles_at(main, tagged)
    main.call("DELETE", f"/tags/{carried}/assets", json={"ids": ids})
    settles_at(main, before)
    main.call("DELETE", f"/tags/{carried}")
    settles_at(main, before)


def test_the_leave_alone_list_and_birthdays(live):
    """People, albums and tags as Immich really tells them, with a key that has
    only the documented permissions: none for people."""
    main, s = live.main, live.siftar
    s.undo("tag", tag_everything(live)[0], "--instance", "main")
    child, adult = main.ids["Sky"][2], main.ids["Sunset"][0]
    listed, plain = main.ids["Grass"][0], main.ids["Grass"][1]
    people = {}
    for name, born, asset in (("Child", "2015-06-01", child), ("Adult", "1980-06-01", adult)):
        who = main.call("POST", "/people", json={"name": name, "birthDate": born})["id"]
        box = {"imageWidth": 64, "imageHeight": 64, "x": 8, "y": 8, "width": 16, "height": 16}
        main.call("POST", "/faces", json={"assetId": asset, "personId": who, **box})
        people[name] = who
    album = main.call("POST", "/albums", json={"albumName": "Mine", "assetIds": [listed]})["id"]

    # Reading alone is enough to know, without person.read.
    key = main.api_key(documented_permissions(["Leave alone"]))
    assert "person.read" not in documented_permissions([*KEYS["main"], "Leave alone"])
    breaker = CircuitBreaker("main", BreakerConfig(consecutive_failures=5, cooldown_s=300))
    with ImmichClient(URL, key, breaker) as c:
        told = {x.id: x for page in c.iter_people(page_size=5) for x in page}
        assert {i for i, x in told.items() if x.under_18} == {child}
        assert all(x.under_18 is not None for x in told.values())
        for i, minor in ((child, True), (adult, False), (plain, False)):
            assert c.who_and_what(i).under_18 is minor
        assert people["Adult"] in c.who_and_what(adult).people
        # Someone hidden in Immich's list of people still counts.
        main.call("PUT", f"/people/{people['Child']}", json={"isHidden": True})
        told = {x.id for page in c.iter_people() for x in page if x.under_18}
        assert (told, c.who_and_what(child).under_18) == ({child}, True)
        main.call("PUT", f"/people/{people['Child']}", json={"isHidden": False})
        found = [x.id for p, _ in c.iter_assets(person_id=people["Adult"]) for x in p]
        assert found == [adult]
        nobody = [
            x for p, _ in c.iter_assets(person_id="00000000-0000-4000-8000-000000000000") for x in p
        ]
        assert nobody == []

    before = main.snapshot()
    conn = connect(s.home / "data" / "siftar.db")
    try:
        with tx(conn):  # as an hour later
            conn.execute("DELETE FROM kv WHERE key LIKE 'leave.birthdays%'")
        leave.add(conn, "main", leave.Kind.ALBUM, album, "Siftar")
        leave.add(conn, "main", leave.Kind.PERSON, people["Adult"], "Siftar")
        leave.add(conn, "main", leave.Kind.TAG, USER_TAG, "Siftar")
    finally:
        conn.close()
    plan = s("tag", "plan", "--instance", "main")["counts"]
    alone = {listed, adult, *main.ids["Sky"][:2]}
    assert plan["assets_left_alone"] == len(alone) and plan["assets_safety_skipped"] == 1
    done = s("tag", "apply", "--instance", "main")
    want = {i: dict(v) for i, v in before.items()}
    for colour, ids in main.ids.items():
        for i in ids:
            if i not in alone | {child}:
                want[i]["tags"] = sorted([*before[i]["tags"], f"Siftar/Scene/{colour}"])
    settles_at(main, want)
    s.undo("tag", done["job"], "--instance", "main")
    settles_at(main, before)

    # An album that is gone stops the next job.
    main.call("DELETE", f"/albums/{album}")
    assert s("tag", "plan", "--instance", "main", code=2)["state"] == "paused"
    conn = connect(s.home / "data" / "siftar.db")
    try:
        for e in leave.entries(conn, "main"):
            leave.remove(conn, e["id"])
    finally:
        conn.close()
    for who in people.values():
        main.call("DELETE", f"/people/{who}")


def test_the_other_calls_siftar_makes(live):
    """Client calls the jobs above don't reach, against the real answers."""
    main = live.main
    before = main.snapshot()
    a, b = main.ids["Sky"][1], main.ids["Sky"][0]
    breaker = CircuitBreaker("main", BreakerConfig(consecutive_failures=5, cooldown_s=300))
    with ImmichClient(URL, live.keys["main"], breaker) as c:
        c.guard = UNDO  # stands for the check a job puts in (see test_leave.py)
        assert c.identity().key_owner == main.user_id
        assert c.key_permissions() == documented_permissions(KEYS["main"])
        assert isinstance(c.server_ocr(), bool)
        assert c.duplicates() == []
        # New transfer's list: own albums with their counts.
        mine = main.call("POST", "/albums", json={"albumName": "To pick", "assetIds": [a, b]})
        found = {x.id: (x.name, x.items) for x in c.album_choices(main.user_id)}
        assert found[mine["id"]] == ("To pick", 2)
        main.call("DELETE", f"/albums/{mine['id']}")

        # Siftar's text block, onto an empty description and onto the user's own,
        # and off again. Each write waits for Immich to copy the one before to the
        # item's sidecar file and read it back: a job never writes an item twice in
        # a row, and Immich can lose one of two such writes to the same item.
        block = blocks.clean(["made-up line one", "made-up line two"])
        own = {a: "", b: "Made-up words"}
        want = {i: dict(v) for i, v in before.items()}
        for i, mine in own.items():
            assert c.description(i) == mine
            want[i]["description"] = blocks.add(mine, blocks.Kind.OCR, block)
            c.set_description(i, want[i]["description"])
        settles_at(main, want)
        for i, mine in own.items():
            now = c.description(i)
            (found,) = blocks.find(now, blocks.Kind.OCR)
            assert found.body == block and blocks.remove(now, found) == mine
            c.set_description(i, mine)
        settles_at(main, before)

        # Small pages, and "changed since", which tag new uploads lives on.
        seen = [x.id for page, _ in c.iter_assets(page_size=5) for x in page]
        assert sorted(seen) == sorted(before) and len(seen) == len(set(seen))
        future = [
            x for page, _ in c.iter_assets(updated_after="2099-01-01T00:00:00.000Z") for x in page
        ]
        assert future == []

        album = c.create_album("Siftar: made up")
        c.rename_album(album, "Siftar: renamed")
        assert c.album_ids_named("Siftar: renamed") == [album]
        assert c.album_owner(album) == main.user_id
        assert c.album_owner("00000000-0000-4000-8000-000000000000") is None
        c.add_to_album(album, a)
        assert c.album_members(album) == [a] and album in c.album_ids(a)
        c.remove_from_album(album, a)
        assert c.album_members(album) == []
        main.call("DELETE", f"/albums/{album}")
    settles_at(main, before)


def test_new_uploads_are_tagged_and_sorted_by_themselves(live):
    """The whole way: a photo comes in, the worker tags it, the rules sort it."""
    main, s = live.main, live.siftar
    before = main.snapshot()
    rules = (
        '[[rules]]\ntitle = "Sky"\nwhen = { all = ["Scene/Sky"] }\n'
        'then = { album = "New sky", rating = 4 }\n'
    )
    (s.home / "rules/rules.toml").write_text(rules)
    where = ("--instance", "main")
    tag_job, _ = tag_everything(live)
    assert s("autotag", "on", "main")["on"]
    assert s("autorules", "on", "main", code=2) == {"refused": "dry_run_required"}
    s("rules", "plan", *where)
    assert s("autorules", "on", "main", code=2) == {"refused": "needs_real_run"}
    full = s("rules", "apply", *where, "--confirm-large")["job"]
    assert s("autorules", "on", "main")["on"]
    ready = main.snapshot()

    when = dt.datetime(2026, 2, 1, 12, tzinfo=dt.UTC)
    new = {
        c: main.upload(picture(COLOURS[c], 200 + k), 200 + k, when + dt.timedelta(days=k))
        for k, c in enumerate(("Sky", "Grass"))
    }
    for i in new.values():
        wait_for(
            lambda i=i: (
                main.http.get(f"/assets/{i}/thumbnail", params={"size": "preview"}).is_success
            ),
            "previews",
        )
    main.ids["New"] = list(new.values())  # so that snapshots cover them
    fresh = {i: v for i, v in main.snapshot().items() if i in new.values()}

    # The worker's idle step and its jobs, until both batches are through.
    cfg = load(s.home / "siftar.toml")
    conn = connect(cfg.db_path)
    try:
        for _ in range(4):
            autotag.tend(conn, cfg, lambda c, n: make_client(c, c.instance(n)), force=True)
            while run_one(conn, cfg) is not None:
                pass
        sorted_by = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM jobs WHERE kind = 'reorganize' AND params LIKE '%\"auto\"%'"
                " AND state = 'done'"
            )
        ]
    finally:
        conn.close()
    assert len(sorted_by) == 1
    want = {i: dict(v) for i, v in (ready | fresh).items()}
    for colour, i in new.items():
        want[i]["tags"] = [f"Siftar/Scene/{colour}"]
    tagged = {i: dict(v) for i, v in want.items()}
    want[new["Sky"]] |= {"albums": ["Siftar: New sky"], "rating": 4}
    settles_at(main, want)

    s.undo("rules", sorted_by[0], *where)
    settles_at(main, tagged)
    s("autorules", "off", "main")
    s("autotag", "off", "main")
    s.undo("rules", full, *where)
    main.call("DELETE", "/assets", json={"ids": main.ids.pop("New"), "force": True})
    s.undo("tag", tag_job, *where)
    settles_at(main, before)


def test_rules_on_more_than_tags(live):
    """People, places, days, cameras and albums, as Immich really tells them."""
    main, backup, s = live.main, live.backup, live.siftar
    where = ("--instance", "main")
    before = main.snapshot()
    shot = main.upload(photo(COLOURS["Sky"]), 300, dt.datetime.now(dt.UTC), "image/jpg")
    main.ids["New"] = [shot]
    wait_for(
        lambda: main.http.get(f"/assets/{shot}/thumbnail", params={"size": "preview"}).is_success,
        "previews",
    )

    def place() -> str | None:
        info = main.call("GET", f"/assets/{shot}")["exifInfo"]
        if not info.get("city"):  # Immich may still be loading its list of places
            main.call("POST", "/assets/jobs", json={"assetIds": [shot], "name": "refresh-metadata"})
            time.sleep(3)
        return info.get("city")

    wait_for(place, "the place")
    info = main.call("GET", f"/assets/{shot}")["exifInfo"]
    grass, sunset = main.ids["Grass"][1], main.ids["Sunset"]
    who = main.call("POST", "/people", json={"name": "Adult", "birthDate": "1980-06-01"})["id"]
    box = {"imageWidth": 64, "imageHeight": 64, "x": 8, "y": 8, "width": 16, "height": 16}
    main.call("POST", "/faces", json={"assetId": grass, "personId": who, **box})
    # Someone else's album, which they share with this user.
    guest = [{"userId": main.user_id, "role": "editor"}]
    shared = backup.call("POST", "/albums", json={"albumName": "Theirs", "albumUsers": guest})["id"]
    main.call("PUT", f"/albums/{shared}/assets", json={"ids": sunset[:1]})

    # The key needs no more than the install guide says.
    key = main.api_key(documented_permissions(["Rules: people, places"]))
    breaker = CircuitBreaker("main", BreakerConfig(consecutive_failures=5, cooldown_s=300))
    with ImmichClient(URL, key, breaker) as c:
        told = {d.id: d for page in c.iter_details(people=True, page_size=5) for d in page}
        assert set(told) == set(main.snapshot())
        assert {i for i, d in told.items() if who in d.people} == {grass}
        assert told[shot] == c.details(shot) and told[grass] == c.details(grass)
        assert told[shot].day == "2019-05-04" and told[shot].places
        assert all(d.day for d in told.values())
        assert shared in c.album_ids() and shared in c.album_ids(sunset[0])

    tag_job, _ = tag_everything(live)
    tagged = main.snapshot()
    city = json.dumps(f"{info['city']}, {info['country']}".upper(), ensure_ascii=False)
    (s.home / "rules/rules.toml").write_text(f"""
[[rules]]
title = "Person"
when = {{ any = ["Scene/Grass", "Scene/Sky"], people = ["{who}"], server = "main" }}
then = {{ album = "Them" }}
[[rules]]
title = "Place"
when = {{ all = ["Scene/Sky"], places = [{city}] }}
then = {{ archive = true }}
[[rules]]
title = "Camera and day"
when = {{ all = ["Scene/Sky"], cameras = ["acme shot one"], taken_to = "2019-12-31" }}
then = {{ rating = 4 }}
[[rules]]
title = "Not filed yet"
when = {{ any = ["Scene/Sunset", "Scene/Grass"], in_no_album = true }}
then = {{ album = "To file" }}
""")
    s("rules", "plan", *where)
    assert main.snapshot() == tagged
    done = s("rules", "apply", *where, "--confirm-large")["job"]
    want = {i: dict(v) for i, v in tagged.items()}
    want[grass]["albums"] = sorted([*want[grass]["albums"], "Siftar: Them"])
    want[shot] |= {"visibility": "archive", "rating": 4}
    for i in sunset[1:]:
        want[i]["albums"] = ["Siftar: To file"]
    settles_at(main, want)
    # The archived photo is still told about, and Siftar's own album isn't in the way.
    assert "assets_changed" not in s("rules", "plan", *where)["counts"]

    s.undo("rules", done, *where)
    settles_at(main, tagged)
    main.call("DELETE", f"/people/{who}")
    assert s("rules", "plan", *where, code=2)["state"] == "paused"
    backup.call("DELETE", f"/albums/{shared}")
    main.call("DELETE", "/assets", json={"ids": main.ids.pop("New"), "force": True})
    s.undo("tag", tag_job, *where)
    settles_at(main, before)


def test_duplicate_videos_immich_misses(live):
    """A film and a small, hard compressed copy: found, said to be the same, and
    then stacked or put in an album by the duplicates rule. With undo."""
    main, s = live.main, live.siftar
    where = ("--instance", "main")
    before = main.snapshot()
    checker = "example-safety-check"  # a model with child-safety labels, next to NAME
    film = encode([*RAW, "-i", "pipe:0"], dots(1))
    small = encode(["-i", "pipe:0", "-vf", "scale=96:72", "-crf", "34"], film)
    other = encode([*RAW, "-i", "pipe:0"], dots(2))
    when = dt.datetime(2026, 3, 1, 12, tzinfo=dt.UTC)
    first, copy, alone = main.ids["New"] = [
        main.upload(data, 400 + k, when + dt.timedelta(days=k), "video/mp4")
        for k, data in enumerate((film, small, other))
    ]

    # The key needs no more than the install guide says.
    key = main.api_key(documented_permissions(["Duplicate videos Immich misses"]))
    breaker = CircuitBreaker("main", BreakerConfig(consecutive_failures=5, cooldown_s=300))
    with ImmichClient(URL, key, breaker) as c:
        for i in main.ids["New"]:
            wait_for(lambda i=i: c.video_facts(i).length and c.video_facts(i).width, "the length")
        facts = {i: c.video_facts(i) for i in main.ids["New"]}
        for i, data, width in ((first, film, 192), (copy, small, 96), (alone, other, 192)):
            f = facts[i]
            assert 7.5 < f.length < 8.5 and f.size == len(data) and f.width == width
            assert f.file and f.shown and not (f.trashed or f.favorite or f.stack)
        listed, start = {}, None
        while True:
            page, start = c.videos(page_size=2, start=start)
            listed |= {v.id: v for v in page}
            if start is None:
                break
        assert {i: listed[i] for i in facts} == facts and len(listed) == 4  # and the flat one
        assert c.duplicates() == []
        path = s.home / "playback"
        c.video_to(first, path, max_bytes=10**7)
        assert path.stat().st_size > 1000
        path.unlink()
    ready = main.snapshot()

    s("inventory", *where)
    cfg = load(s.home / "siftar.toml")
    mapping = s.home / "mapping.toml"
    was = mapping.read_text()
    conn = connect(cfg.db_path)
    try:
        # It has looked at them all. Only models in the mapping count.
        mapping.write_text(
            f'{was}[[labels]]\nmodel = "{checker}"\nlabel = "sky"\ntag = "Scene/Sky"\n'
        )
        install(cfg.models.dir, checker, ["sky", "child"])
        with tx(conn):
            conn.execute(
                "INSERT INTO models(name, version, files, source, status, updated_at)"
                " VALUES (?, '1.0.0', '[]', 'hf:x/y@0', 'active', ?)",
                (checker, utcnow()),
            )
            for i, name in [(i, n) for i in facts for n in (checker, NAME)]:
                scores.put(conn, "main", i, name, "1.0.0", {"sky": 0.1})
        for step in (dups.LIST, dups.READ):
            jid = dups.start(conn, cfg, "main", step)
            assert s("worker", "--once") == {"ran": jid}
            state = conn.execute("SELECT state FROM jobs WHERE id = ?", (jid,)).fetchone()[0]
            assert state == "done"
        (group,) = dups.view(conn, cfg, "main")["open"]
        assert {v["id"] for v in group["videos"]} == {first, copy}
        assert main.snapshot() == ready
        dups.say_same(conn, cfg, group["id"])

        for rule, change in (
            ("stack = true", {"stacked": True}),
            ('album = "Twice"', {"albums": ["Siftar: Twice"]}),
        ):
            (s.home / "rules/rules.toml").write_text(f"[duplicates]\n{rule}\n")
            assert s("rules", "plan", *where)["counts"]["dup_yours"] == 1
            assert main.snapshot() == ready
            done = s("rules", "apply", *where, "--confirm-large")["job"]
            want = {i: dict(v) for i, v in ready.items()}
            for i in (first, copy):
                want[i] |= change
            settles_at(main, want)
            if "stacked" in change:  # the larger picture is the one you see
                stack = main.call("GET", f"/assets/{copy}")["stack"]
                assert stack["primaryAssetId"] == first
            s.undo("rules", done, *where)
            settles_at(main, ready)

        (same,) = dups.view(conn, cfg, "main")["same"]
        dups.take_back(conn, same["id"])
        dups.forget(conn, "main")
        with tx(conn):  # only this test's model
            conn.execute("DELETE FROM scores WHERE model = ?", (checker,))
            conn.execute("DELETE FROM models WHERE name = ?", (checker,))
    finally:
        conn.close()
        mapping.write_text(was)
    main.call("DELETE", "/assets", json={"ids": main.ids.pop("New"), "force": True})
    settles_at(main, before)
