"""After an Immich update: what is taken over, what is asked, what still stops."""

from __future__ import annotations

import json

import pytest
from starlette.testclient import TestClient

from siftar import instances as inst
from siftar import server_settings as ss
from siftar.api import views
from siftar.api.app import create_app
from siftar.db import tx
from siftar.immich.client import Identity
from siftar.instances import make_client
from siftar.jobs import JobKind, JobMode, JobState, create_job, set_state
from siftar.rails import PauseReason, RailTripped

ADMIN = "a" * 24
AUTH = {"authorization": f"Bearer {ADMIN}"}
OTHER = "0c0c0c0c-0000-4000-8000-000000000002"


@pytest.fixture
def server(cfg, conn, immich, breaker, logbuf):
    """The file server ``main``, pinned at Immich 4.0.9."""
    immich.version = (4, 0, 9)

    class Server:
        def client(self):
            return make_client(
                cfg, cfg.instance("main"), breaker=breaker, transport=immich.transport
            )

        def verify(self, name="main"):
            with self.client() as c:
                inst.verify(conn, name, c)

        def stops(self, name="main"):
            with pytest.raises(RailTripped) as e:
                self.verify(name)
            assert e.value.reason is PauseReason.IDENTITY_CHANGED

        def pin(self):
            return inst.pinned(conn, "main").server_version

        def check(self):
            cid = ss.queue_check(cfg, conn, name="main", adding=False, url=None, api_key=None)
            ss.run_checks(conn, cfg, transport=immich.transport)
            return cid

    s = Server()
    s.verify()
    assert s.pin() == "4.0.9"
    return s


@pytest.fixture
def http(cfg, server):
    with TestClient(create_app(cfg, admin_key=ADMIN)) as c:
        yield c


def _accept(http, check, old, new, name="main"):
    return http.post(
        f"/api/servers/{name}/accept",
        headers=AUTH,
        json={"check": check, "old": old, "new": new},
    )


def _rows(conn):
    return [
        (r["kind"], json.loads(r["before"])["pin"][0], json.loads(r["after"])["pin"][0])
        for r in conn.execute("SELECT * FROM server_changes ORDER BY id")
    ]


def test_a_patch_asks_too_until_switched_on(server, http, cfg, conn, immich):
    immich.version = (4, 0, 10)
    server.stops()
    assert server.pin() == "4.0.9" and ss.listing(cfg, conn)["take_patches"] is False
    url = "/api/servers/patches"
    assert http.post(url, json={"on": True}).status_code == 401
    assert http.post(url, headers=AUTH, json={"on": "yes"}).status_code == 422
    assert http.post(url, headers=AUTH, json={"on": True}).json() == {"take_patches": True}
    assert ss.listing(cfg, conn)["take_patches"] is True
    server.verify()
    assert server.pin() == "4.0.10"
    http.post(url, headers=AUTH, json={"on": False})
    immich.version = (4, 0, 11)
    server.stops()


def test_a_newer_patch_is_taken_over_and_recorded(server, cfg, conn, immich, logbuf):
    ss.set_patches(conn, True)
    immich.version = (4, 0, 10)  # as numbers, 10 is newer than 9
    server.verify()
    assert server.pin() == "4.0.10"
    assert _rows(conn) == [("patch", "4.0.9", "4.0.10")]
    audit = conn.execute("SELECT actor, action FROM audit ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(audit) == ("worker", "server.patch")
    change = ss.listing(cfg, conn)["changes"][0]
    assert change["versions"] == ["4.0.9", "4.0.10"] and change["can_undo"] is False
    line = next(x for x in logbuf.getvalue().splitlines() if "version_accepted" in x)
    assert json.loads(line)["new_patch"] == 10 and immich.owner_id not in line
    server.verify()
    assert len(_rows(conn)) == 1


@pytest.mark.parametrize("version", [(4, 0, 8), (4, 1, 0), (4, 1, 10), (5, 0, 0), (3, 0, 10)])
def test_any_other_version_stops(server, conn, immich, version):
    ss.set_patches(conn, True)
    immich.version = version
    server.stops()
    server.stops()
    assert server.pin() == "4.0.9" and _rows(conn) == []


def test_another_account_stops_also_with_a_patch(server, http, conn, immich):
    ss.set_patches(conn, True)
    immich.version, immich.owner_id = (4, 0, 10), OTHER
    server.stops()
    assert server.pin() == "4.0.9"
    r = _accept(http, server.check(), "4.0.9", "4.0.10")
    assert (r.status_code, r.json()["error"]) == (409, "new_account_here")
    assert _rows(conn) == []


@pytest.mark.parametrize(
    ("old", "new"),
    [("4.0.9", "4.0.x"), ("4.0.9", ""), ("4.0.9", "4.0.10-rc1"), ("v4.0.9", "v4.0.10")]
    + [("2.5.0", "2.5.1"), ("5.0.0", "5.0.1"), (None, "4.0.1"), ("4.0.9", "4.0.10\n")],
)
def test_no_clear_version_no_pass(old, new):
    assert not inst.is_patch(Identity(old, "a"), Identity(new, "a"))


def test_a_newer_save_is_never_overwritten(server, conn):
    want = inst.pinned(conn, "main")
    inst.pin(conn, "main", Identity("4.2.0", want.key_owner))  # saved meanwhile
    assert ss.take_patch(conn, "main", want, "4.0.10") is False
    assert server.pin() == "4.2.0" and _rows(conn) == []


def _paused(conn, **kw):
    kw = {"instance": "main", "params": {"model": "m"}, **kw}
    jid = create_job(conn, kw.pop("kind", JobKind.SCORE), JobMode.DRY_RUN, **kw)
    set_state(conn, jid, JobState.PAUSED, PauseReason.IDENTITY_CHANGED)
    return jid


def test_accept_on_the_job(server, http, cfg, conn, immich):
    immich.version = (4, 1, 0)
    server.stops()
    jid, other = _paused(conn), _paused(conn)
    seen = http.get(f"/api/jobs/{jid}", headers=AUTH).json()["immich"]
    assert seen == {
        "instance": "main",
        "old": "4.0.9",
        "new": "4.1.0",
        "account": True,
        "tested": True,
        "accepted": False,
    }
    cid = server.check()
    assert _accept(http, cid, "4.0.9", "4.1.0").status_code == 200
    assert server.pin() == "4.1.0" and _rows(conn) == [("version", "4.0.9", "4.1.0")]
    # Accepting continues only the jobs it was asked to, and a test counts once.
    for j in (jid, other):
        v = views.job(conn, j, cfg)
        assert v["state"] == "paused"
        assert v["immich"] == {"instance": "main", "new": "4.1.0", "accepted": True}
    assert _accept(http, cid, "4.0.9", "4.1.0").json()["error"] == "check_used"
    server.verify()
    # If Immich changes again, it stops again.
    immich.version = (4, 2, 0)
    server.stops()


def test_only_the_version_on_the_button_is_accepted(server, http, conn, immich):
    immich.version = (4, 1, 0)
    server.stops()
    immich.version = (4, 2, 0)  # between seeing the button and pressing it
    cid = server.check()
    assert _accept(http, cid, "4.0.9", "4.1.0").json()["error"] == "version_moved"
    assert _accept(http, cid, "4.0.8", "4.2.0").json()["error"] == "version_moved"
    assert server.pin() == "4.0.9" and _rows(conn) == []


def test_accept_needs_a_fresh_test_of_the_saved_server(server, http, conn, immich):
    immich.version = (4, 1, 0)
    cid = server.check()
    with tx(conn):
        conn.execute("UPDATE server_checks SET url = 'http://immich-other:2283'")
    assert _accept(http, cid, "4.0.9", "4.1.0").json()["error"] == "check_other_server"
    cid = server.check()
    with tx(conn):
        conn.execute("UPDATE server_checks SET finished_at = '2020-01-01T00:00:00+00:00'")
    assert _accept(http, cid, "4.0.9", "4.1.0").json()["error"] == "check_too_old"
    body = {"check": cid, "old": "4.0.9", "new": "4.1.0"}
    assert http.post("/api/servers/main/accept", json=body).status_code == 401
    assert _accept(http, cid, "4.0.9", "4.1.0", name="nope").status_code == 404


def test_an_untested_major_is_not_accepted(server, http, conn, immich):
    immich.version = (5, 0, 0)
    server.stops()
    assert views.job(conn, _paused(conn))["immich"]["tested"] is False
    cid = server.check()
    assert _accept(http, cid, "4.0.9", "5.0.0").json()["error"] == "version_untested"
    assert server.pin() == "4.0.9"


def test_a_copy_names_the_server_that_changed(server, conn, immich):
    inst.pin(conn, "archive", Identity("4.0.9", immich.owner_id))
    copy = _paused(conn, kind=JobKind.TRANSFER, instance="archive", params={"source": "main"})
    undo = _paused(conn, kind=JobKind.UNDO, instance="archive", params={"target": copy})
    immich.version = (4, 1, 0)
    server.stops("archive")
    assert views.job(conn, copy)["immich"]["instance"] == "archive"
    inst.pin(conn, "archive", Identity("4.1.0", immich.owner_id))
    assert views.job(conn, copy)["immich"]["accepted"] is True
    server.stops("main")
    assert views.job(conn, copy)["immich"]["instance"] == "main"
    assert views.job(conn, undo)["immich"]["instance"] == "main"


def test_a_test_in_settings_tells_a_paused_job_what_changed(server, conn, immich):
    """Also for jobs paused by a version that kept no note of it."""
    with tx(conn):  # pinned long before the job paused
        conn.execute("UPDATE instances SET pinned_at = '2020-01-01T00:00:00+00:00'")
    jid = _paused(conn)
    immich.version = (4, 1, 0)
    assert views.job(conn, jid)["immich"] is None
    server.check()
    assert views.job(conn, jid)["immich"]["new"] == "4.1.0"
    immich.version = (4, 0, 9)
    server.check()
    assert views.job(conn, jid)["immich"] is None


def test_saving_another_account_clears_what_was_seen(server, cfg, conn, immich):
    """Else a paused job keeps asking for the save that was just made."""
    jid = _paused(conn)
    immich.owner_id = OTHER
    server.stops()
    assert views.job(conn, jid)["immich"]["account"] is False
    before = ss._snapshot(conn, "main")
    with tx(conn):  # what save() does once the name was typed
        ss._apply(conn, "main", {**before, "pin": ["4.0.9", OTHER]})
    assert views.job(conn, jid)["immich"]["accepted"] is True


@pytest.mark.parametrize("kind", [ss.Kind.VERSION, ss.Kind.PATCH])
def test_an_edit_before_an_update_says_why_it_cannot_be_undone(server, conn, kind):
    before = ss._snapshot(conn, "main")
    with tx(conn):
        edit = ss._record(conn, "main", ss.Kind.EDIT, before, before)
        ss._move_version(conn, "main", inst.pinned(conn, "main"), "4.0.10", kind, "api")
    with pytest.raises(ss.Refused) as e:
        ss.undo(conn, edit)
    assert e.value.code == "server_updated_since"  # not: undo the newer one first
    update = conn.execute("SELECT max(id) FROM server_changes").fetchone()[0]
    with pytest.raises(ss.Refused) as e:
        ss.undo(conn, update)
    assert e.value.code == "server_version"


def _state(conn, jid):
    r = conn.execute("SELECT state, pause_reason FROM jobs WHERE id = ?", (jid,)).fetchone()
    return tuple(r)


def _accept_for(http, check, jobs, name="main"):
    body = {"check": check, "old": "4.0.9", "new": "4.1.0", "jobs": jobs}
    return http.post(f"/api/servers/{name}/accept", headers=AUTH, json=body)


def test_one_accept_in_settings_continues_the_jobs_it_names(server, http, conn, immich):
    named, unnamed = _paused(conn), _paused(conn)
    capped = create_job(conn, JobKind.SCORE, JobMode.DRY_RUN, instance="main")
    set_state(conn, capped, JobState.PAUSED, PauseReason.RUN_CAP)
    immich.version = (4, 1, 0)
    cid = server.check()
    assert http.get(f"/api/servers/checks/{cid}", headers=AUTH).json()["jobs"] == [named, unnamed]
    r = _accept_for(http, cid, [named, capped, 999])
    assert r.status_code == 200 and r.json()["jobs"] == [named]
    assert _state(conn, named) == ("pending", None)
    assert _state(conn, unnamed) == ("paused", "identity_changed")
    assert _state(conn, capped) == ("paused", "run_cap")
    server.verify()  # and it doesn't pause again


def test_a_refused_accept_continues_nothing(server, http, conn, immich):
    jid = _paused(conn)
    immich.version, immich.owner_id = (4, 1, 0), OTHER
    cid = server.check()
    assert http.get(f"/api/servers/checks/{cid}", headers=AUTH).json()["jobs"] == []
    assert _accept_for(http, cid, [jid]).json()["error"] == "new_account_here"
    assert _state(conn, jid) == ("paused", "identity_changed")


def test_a_copy_waits_until_both_its_servers_are_accepted(server, http, conn, immich):
    inst.pin(conn, "archive", Identity("4.0.9", immich.owner_id))
    copy = _paused(conn, kind=JobKind.TRANSFER, instance="archive", params={"source": "main"})
    immich.version = (4, 1, 0)
    server.stops("archive")
    cid = server.check()  # main changed too, so its button doesn't promise the copy
    assert http.get(f"/api/servers/checks/{cid}", headers=AUTH).json()["jobs"] == []
    r = _accept_for(http, cid, [copy])
    assert r.json()["jobs"] == [] and _state(conn, copy)[0] == "paused"
    assert views.job(conn, copy)["immich"]["instance"] == "archive"
    assert ss.waiting_on(conn, "archive") == [copy]  # now that one is enough
