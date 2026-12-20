"""Editing rules from the web page: check first, backup, refuse bad rules, undo."""

from __future__ import annotations

import tomllib

import pytest
from starlette.testclient import TestClient
from test_tagging import MAPPING

from siftar.api.app import create_app
from siftar.config import Config
from siftar.rules import edit
from siftar.rules.model import Rules, load_rules
from siftar.worker import run_one

KEY = "k" * 24
AUTH = {"authorization": f"Bearer {KEY}"}

START = """# my own notes
[[rules]]
title = "Beach album"
when = { all = ["Scene/Beach"] }
then = { album = "Beach" }

[[rules]]
title = "Dogs away"
when = { any = ["Animal/Dog"] }
then = { archive = true }
"""

BEACH = {"title": "Beach album", "when": {"all": ["Scene/Beach"]}, "then": {"album": "Beach"}}
DOGS = {"title": "Dogs away", "when": {"any": ["Animal/Dog"]}, "then": {"archive": True}}
SKY = {
    "title": "Sky favourites",
    "when": {"any": ["Scene/Sky"], "none": ["Style/Photo"], "type": "image"},
    "then": {"favorite": True, "rating": 4},
}
TRASH = {"title": "Forest out", "when": {"any": ["Scene/Forest"]}, "then": {"trash": True}}


def _cfg(cfg: Config, tmp_path, allow_trash: bool = False) -> Config:
    mapping = tmp_path / "mapping.toml"
    mapping.write_text(MAPPING)
    rules = tmp_path / "rules.toml"
    if not rules.exists():
        rules.write_text(START)
    raw = cfg.model_dump(mode="json")
    raw["tagging"] = {"mapping": str(mapping)}
    raw["rules"] = {"file": str(rules), "allow_trash": allow_trash}
    return Config.model_validate(raw)


@pytest.fixture
def ecfg(cfg, tmp_path):
    return _cfg(cfg, tmp_path)


@pytest.fixture
def http(ecfg, conn):
    c = TestClient(create_app(ecfg, admin_key=KEY))
    yield c
    c.close()


def _version(c: Config) -> str:
    return edit.version_of(c.rules.file.read_bytes())


def test_vocab_comes_from_the_mapping_only(ecfg):
    v = edit.vocab(ecfg)
    assert v["present"]
    assert v["tags"] == ["Animal/Dog", "Scene/Beach", "Scene/Forest", "Scene/Sky", "Style/Photo"]
    assert v["groups"] == ["Animal", "Scene", "Style"]


def test_check_is_a_dry_run(ecfg):
    before = ecfg.rules.file.read_bytes()
    res = edit.check(ecfg, {"rules": [DOGS, BEACH, SKY]})
    assert res["ok"] and res["problems"] == []
    assert res["summary"] == {
        "rules": 3,
        "added": 1,
        "removed": 0,
        "changed": 0,
        "moved": 2,
        "off": 0,
        "trash_rules": 0,
        "settings_changed": 0,
        "album_rules": 0,
        "album_rules_changed": 0,
        "duplicates_changed": 0,
    }
    assert ecfg.rules.file.read_bytes() == before


@pytest.mark.parametrize(
    "rule,code,field",
    [
        ({**BEACH, "title": ""}, "title", "title"),
        ({**BEACH, "title": "<b>x</b>"}, "title", "title"),
        ({**BEACH, "when": {"none": ["Scene/Sky"]}}, "needs_tags", "any"),
        ({**BEACH, "when": {"all": ["beach"]}}, "tag_format", "all"),
        ({**BEACH, "when": {"all": ["Secret/Thing"]}}, "tag_group_unknown", "all"),
        ({**BEACH, "then": {}}, "needs_action", "then"),
        ({**BEACH, "then": {"rating": 9}}, "rating_range", "rating"),
        ({**BEACH, "then": {"album": "a/b"}}, "album_name", "album"),
        ({**BEACH, "then": {"trash": True, "archive": True}}, "trash_alone", "then"),
        ({**BEACH, "colour": "red"}, "not_a_rule", None),
        ({**BEACH, "when": {"all": ["Scene/Beach"], "type": "gif"}}, "type", "type"),
    ],
)
def test_bad_rules_refused_with_codes(ecfg, rule, code, field):
    res = edit.check(ecfg, {"rules": [DOGS, rule]})
    assert not res["ok"]
    assert {"rule": 1, "code": code, "field": field} in res["problems"]
    for p in res["problems"]:
        assert p["code"] in edit.CODES
        assert p.get("field") is None or p["field"] in edit.FIELDS


def test_duplicate_titles_refused(ecfg):
    res = edit.check(ecfg, {"rules": [BEACH, {**DOGS, "title": "beach ALBUM"}]})
    assert res["problems"] == [{"rule": 1, "code": "title_taken", "field": "title"}]


def test_save_writes_backs_up_and_undo_restores(ecfg, conn):
    old = ecfg.rules.file.read_bytes()
    sid = edit.save(
        conn, ecfg, {"base": _version(ecfg), "rules": [SKY, BEACH, {**DOGS, "enabled": False}]}
    )
    r = load_rules(ecfg.rules.file)
    assert [x.title for x in r.rules] == ["Sky favourites", "Beach album", "Dogs away"]
    assert [x.enabled for x in r.rules] == [True, True, False]
    assert r.rules[0].when.none == ["Style/Photo"] and r.rules[0].then.rating == 4
    backup = ecfg.siftar.data_dir / edit.BACKUP_DIR / f"{sid:06d}.toml"
    assert backup.read_bytes() == old
    assert (backup.stat().st_mode & 0o777) == 0o600
    row = conn.execute("SELECT * FROM rules_saves WHERE id = ?", (sid,)).fetchone()
    assert (row["kind"], row["rules_before"], row["rules_after"]) == ("save", 2, 3)
    assert conn.execute("SELECT action FROM audit").fetchall()[-1][0] == "rules.save"

    uid = edit.undo(conn, ecfg, sid)
    assert ecfg.rules.file.read_bytes() == old  # the hand-written file, comments and all
    with pytest.raises(edit.EditRefused) as e:
        edit.undo(conn, ecfg, sid)
    assert e.value.code == "already_undone"
    # An undo is a save too: undoing it brings the page's version back.
    edit.undo(conn, ecfg, uid)
    assert [x.title for x in load_rules(ecfg.rules.file).rules][0] == "Sky favourites"


def test_save_refuses_over_a_hand_edit(ecfg, conn):
    base = _version(ecfg)
    ecfg.rules.file.write_text(START + "\n# edited by hand\n")
    with pytest.raises(edit.EditRefused) as e:
        edit.save(conn, ecfg, {"base": base, "rules": [SKY]})
    assert e.value.code == "rules_changed_on_disk"
    assert "edited by hand" in ecfg.rules.file.read_text()


def test_undo_leaves_later_hand_edits_alone(ecfg, conn):
    sid = edit.save(conn, ecfg, {"base": _version(ecfg), "rules": [SKY]})
    ecfg.rules.file.write_text(ecfg.rules.file.read_text() + "# mine\n")
    with pytest.raises(edit.EditRefused) as e:
        edit.undo(conn, ecfg, sid)
    assert e.value.code == "rules_changed_since"
    assert ecfg.rules.file.read_text().endswith("# mine\n")


def test_no_change_and_bad_rules_write_nothing(ecfg, conn):
    edit.save(conn, ecfg, {"base": _version(ecfg), "rules": [BEACH, DOGS]})
    saved = ecfg.rules.file.read_bytes()
    with pytest.raises(edit.EditRefused) as e:
        edit.save(conn, ecfg, {"base": _version(ecfg), "rules": [BEACH, DOGS]})
    assert e.value.code == "no_change"
    with pytest.raises(edit.EditRefused) as e:
        edit.save(conn, ecfg, {"base": _version(ecfg), "rules": [{**BEACH, "then": {}}]})
    assert e.value.code == "rule_invalid" and e.value.problems
    assert ecfg.rules.file.read_bytes() == saved
    assert conn.execute("SELECT COUNT(*) FROM rules_saves").fetchone()[0] == 1


def test_trash_rules_stay_gated(cfg, tmp_path, conn):
    off = _cfg(cfg, tmp_path, allow_trash=False)
    res = edit.check(off, {"rules": [BEACH, TRASH]})
    assert res["problems"] == [{"rule": 1, "code": "trash_off", "field": "then"}]
    # Switched off, a trash rule can be kept in the file.
    assert edit.check(off, {"rules": [BEACH, {**TRASH, "enabled": False}]})["ok"]

    on = _cfg(cfg, tmp_path, allow_trash=True)
    edit.save(conn, on, {"base": _version(on), "rules": [BEACH, TRASH]})
    # An existing trash rule, unchanged, doesn't block other edits once trash is off again.
    assert edit.check(off, {"rules": [TRASH, BEACH, DOGS]})["ok"]
    changed = {**TRASH, "when": {"any": ["Scene/Sky"]}}
    assert edit.check(off, {"rules": [changed]})["problems"][0]["code"] == "trash_off"


def test_written_file_reads_back_exactly(ecfg, conn):
    tricky = {
        "title": "Art & crafts: Pat's (2024)",
        "when": {"all": ["Style/Photo"], "any": ["Scene/Sky", "Scene/Beach"]},
        "then": {"album": "Crafts: Sam's best", "favorite": False, "rating": 0},
    }
    edit.save(conn, ecfg, {"base": _version(ecfg), "rules": [tricky, SKY], "stack_within_s": 2.5})
    data = tomllib.loads(ecfg.rules.file.read_text())
    r = Rules.model_validate(data)
    assert r.stack_within_s == 2.5
    from siftar.rules.model import Rule

    assert r.rules[0] == Rule.model_validate(tricky)
    assert r.rules[1].when.type == "image"


def test_disabled_rules_do_nothing(ecfg):
    from siftar.rules.model import desired, has_trash, stack_rules

    r = Rules.model_validate(
        {
            "rules": [
                {**BEACH, "enabled": False},
                {**TRASH, "enabled": False},
                {**SKY, "then": {"stack": True}, "enabled": False},
            ]
        }
    )
    assert desired(r, {"Scene/Beach"}, "image") == (set(), {}, 0)
    assert not has_trash(r) and stack_rules(r) == []


# -- through the API ---------------------------------------------------------------


def test_api_read_has_editor_data(http, ecfg):
    body = http.get("/api/rules", headers=AUTH).json()
    assert body["version"] == _version(ecfg)
    assert body["vocab"]["groups"] == ["Animal", "Scene", "Style"]
    assert body["saves"] == []
    assert [x["enabled"] for x in body["rules"]] == [True, True]


def test_api_save_leads_into_a_dry_run_and_undo(http, ecfg, conn, breaker, clock):
    v = http.get("/api/rules", headers=AUTH).json()["version"]
    chk = http.post("/api/rules/check", headers=AUTH, json={"rules": [SKY, BEACH, DOGS]})
    assert chk.status_code == 200 and chk.json()["ok"] and "_rules" not in chk.json()

    r = http.post(
        "/api/rules", headers=AUTH, json={"base": v, "rules": [SKY, BEACH], "instance": "main"}
    )
    assert r.status_code == 201
    out = r.json()
    assert out["mode"] == "dry_run"
    job = conn.execute("SELECT * FROM jobs WHERE id = ?", (out["job"],)).fetchone()
    assert (job["kind"], job["mode"], job["state"]) == ("reorganize", "dry_run", "pending")
    assert job["rules_version"] == _version(ecfg)
    assert [x.title for x in load_rules(ecfg.rules.file).rules] == ["Sky favourites", "Beach album"]

    saves = http.get("/api/rules", headers=AUTH).json()["saves"]
    assert saves[0]["id"] == out["save"] and saves[0]["job"] == out["job"] and saves[0]["can_undo"]

    u = http.post(f"/api/rules/saves/{out['save']}/undo", headers=AUTH, json={})
    assert u.status_code == 200
    assert ecfg.rules.file.read_text() == START
    again = http.post(f"/api/rules/saves/{out['save']}/undo", headers=AUTH, json={})
    assert again.status_code == 409 and again.json() == {"error": "already_undone"}
    assert http.post("/api/rules/saves/999/undo", headers=AUTH, json={}).status_code == 404


def test_api_refuses_with_codes_only(http, ecfg):
    v = _version(ecfg)
    bad = {**BEACH, "title": "Secret name <x>", "when": {"all": ["Secret/Thing"]}}
    r = http.post("/api/rules", headers=AUTH, json={"base": v, "rules": [bad], "instance": "main"})
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "rule_invalid"
    assert "Secret" not in r.text  # never echoes what was sent
    assert {p["code"] for p in body["problems"]} <= edit.CODES
    stale = http.post(
        "/api/rules", headers=AUTH, json={"base": "rules-0", "rules": [SKY], "instance": "main"}
    )
    assert stale.status_code == 409 and stale.json() == {"error": "rules_changed_on_disk"}
    assert (
        http.post(
            "/api/rules", headers=AUTH, json={"base": v, "rules": [SKY], "instance": "nope"}
        ).status_code
        == 404
    )
    assert http.post("/api/rules", headers=AUTH, json={"rules": [SKY]}).status_code == 422
    assert ecfg.rules.file.read_text() == START


def test_api_broken_file_still_offers_undo(http, ecfg, conn):
    sid = edit.save(conn, ecfg, {"base": _version(ecfg), "rules": [SKY]})
    body = http.get("/api/rules", headers=AUTH).json()
    assert body["saves"][0]["can_undo"]
    # A hand edit that breaks the file: the page can still load and replace it.
    ecfg.rules.file.write_text("[[rules]]\ntitle = 3\n")
    body = http.get("/api/rules", headers=AUTH).json()
    assert body["invalid"] and body["rules"] == [] and not body["saves"][0]["can_undo"]
    r = http.post(
        "/api/rules",
        headers=AUTH,
        json={"base": body["version"], "rules": [BEACH], "instance": "main"},
    )
    assert r.status_code == 201
    assert sid != r.json()["save"]


def test_saved_rules_dry_run_runs(http, ecfg, conn, breaker, clock):
    from siftar.instances import make_client
    from siftar.testing.mock_immich import MockImmich

    immich = MockImmich(n_images=4)

    def factory(cfg_, instance):
        return make_client(
            cfg_, cfg_.instance(instance), breaker=breaker, transport=immich.transport
        )

    v = _version(ecfg)
    out = http.post(
        "/api/rules", headers=AUTH, json={"base": v, "rules": [SKY], "instance": "main"}
    ).json()
    run_one(conn, ecfg, client_factory=factory, sleep=clock.sleep, clock=clock)
    plan = http.get(f"/api/jobs/{out['job']}/plan", headers=AUTH).json()
    assert plan["job"]["state"] == "done" and plan["can_write"]


def test_logs_hold_counts_only(ecfg, conn, logbuf):
    sid = edit.save(conn, ecfg, {"base": _version(ecfg), "rules": [SKY, BEACH]})
    edit.undo(conn, ecfg, sid)
    text = logbuf.getvalue()
    assert "rules.file.saved" in text and "rules.file.restored" in text
    for name in ("Sky", "Beach", "Dogs", "rules.toml", str(ecfg.rules.file)):
        assert name not in text
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    db = ecfg.db_path.read_bytes()
    assert b"Sky favourites" not in db and b"Scene/Beach" not in db
