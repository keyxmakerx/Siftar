"""New model versions: test against the active one, then switch with undo.

Runs on the controller side (database, no internet). The fetcher only drops
new versions into the store (see update.py). Here, ``tend`` records them,
runs the self-test, and compares each with the active version on the same
pictures: generated ones, plus the operator's public test pictures when
``[models] test_images`` is set. A new version is *ready* only when

* its self-test passed,
* at least ``agreement_threshold`` of the labels found by either version were
  found by both (counted over all test pictures), and
* every label of the active version that is on the minor-safety list is
  still there, so the safety filter keeps working with the new one.

Switching is never automatic unless ``update_policy = "auto"``. It needs a
dry run first (what would change, as counts), is refused while Siftar is
paused or a scoring or tagging job is running, is written to the ledger,
and can be undone: the previous version stays on disk and comes straight
back. Results here are counts and codes only.
"""

from __future__ import annotations

import datetime as _dt
import enum
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import safelog
from ..config import Config, UpdatePolicy
from ..db import kv_get, kv_set, tx, utcnow
from ..failures import ErrorCode, SiftarError
from ..jobs import JobKind, JobMode, JobState, job_row
from ..ledger import Action, Change, entries, mark_undone, record
from ..rails import KillSwitch
from ..safelog import Event, Level, Ref
from . import store as mstore
from .manifest import Manifest, Task
from .store import ModelStatus, ModelStore
from .update import read_check, request_check

MODEL_COMPARED = Event("models.compared")
MODEL_SWITCHED = Event("models.switched")
SWITCH_UNDONE = Event("models.switch_undone")
TEND_FAILED = Event("models.tend_failed", Level.WARNING)

CHECK_KV = "models.check"
REQUESTED_KV = "models.check_requested"
CATALOGUE_KV = "models.catalogue"  # the fetcher's catalogue downloads, as codes
LEDGER_INSTANCE = "models"  # ledger rows need an instance; a switch touches none
DRY_RUN_MAX_AGE_H = 24.0
# Jobs that load a model. A switch waits until none of them is running.
_USES_MODELS = (JobKind.SCORE.value, JobKind.TAG.value)
_DEFAULT_THRESHOLD = 0.35


class Refusal(enum.StrEnum):
    NOT_READY = "not_ready"
    SAME = "same_version"
    PAUSED = "paused"
    BUSY = "busy"
    NO_DRY_RUN = "dry_run_first"
    CHANGED = "changed_since"
    NOTHING = "nothing_to_undo"
    NOT_ACTIVE = "not_active"
    DELETED = "model_deleted"


class SwitchRefused(SiftarError):
    code = ErrorCode.INVARIANT

    def __init__(self, why: Refusal) -> None:
        self.why = why
        super().__init__()


ScorerFactory = Callable[[Manifest], Any]


def compared_key(name: str, version: str) -> str:
    return f"models.compared.{name}@{version}"


def audit(conn: sqlite3.Connection, actor: str, action: str, job_id: int | None) -> None:
    conn.execute(
        "INSERT INTO audit(at, actor, action, job_id) VALUES (?, ?, ?, ?)",
        (utcnow(), actor, action, job_id),
    )


def done_job(
    conn: sqlite3.Connection,
    kind: JobKind,
    mode: JobMode,
    params: dict[str, str | int],
    counters: dict[str, int] | None = None,
) -> int:
    """A finished job row, written inside the caller's transaction.

    Model switches happen at once in the database, so their jobs are born
    done and the worker never sees them waiting.
    """
    now = utcnow()
    cur = conn.execute(
        "INSERT INTO jobs(kind, instance, mode, state, counters, params, created_at, updated_at)"
        " VALUES (?, NULL, ?, ?, ?, ?, ?, ?)",
        (
            kind.value,
            mode.value,
            JobState.DONE.value,
            json.dumps(counters or {}),
            json.dumps(params, sort_keys=True),
            now,
            now,
        ),
    )
    return int(cur.lastrowid or 0)


# -- testing -------------------------------------------------------------------


def _pictures(cfg: Config) -> tuple[list[Any], float]:
    """Generated pictures, plus the operator's public test pictures if set."""
    from ..scoring.imaging import decode
    from ..scoring.selftest import _IMAGE_EXT, _load_expect, generated

    pics = generated()
    threshold = _DEFAULT_THRESHOLD
    folder = cfg.models.test_images
    if folder is not None and (folder / "expect.toml").is_file():
        expect, threshold, _ = _load_expect(folder)
        for fname in sorted(expect):
            p = folder / fname
            if p.suffix.lower() in _IMAGE_EXT and p.is_file():
                try:
                    pics.append(decode(p.read_bytes()))
                except SiftarError:
                    continue
    return pics, threshold


def compare(old: Any, new: Any, pictures: list[Any], threshold: float) -> dict[str, int]:
    """How far two versions agree, as counts. Labels are compared by name."""
    from ..tagging.safety import indicates_minor

    shared = union = 0
    for img in pictures:
        a = {k for k, v in old.score(img).items() if v >= threshold}
        b = {k for k, v in new.score(img).items() if v >= threshold}
        shared += len(a & b)
        union += len(a | b)
    old_labels, new_labels = set(old.info.labels), set(new.info.labels)
    return {
        "compare_pictures": len(pictures),
        "compare_labels": union,
        "compare_shared": shared,
        "agreement_pm": (1000 * shared) // union if union else 0,
        "labels_added": len(new_labels - old_labels),
        "labels_removed": len(old_labels - new_labels),
        "safety_labels_lost": sum(1 for n in old_labels - new_labels if indicates_minor(n)),
    }


def _default_factory(conn: sqlite3.Connection, cfg: Config, store: ModelStore) -> ScorerFactory:
    def make(m: Manifest) -> Any:
        from ..scoring.job import make_scorer
        from ..scoring.scorer import pick_backend

        kw: dict[str, Any] = {
            "backend": pick_backend(conn, cfg, m.name),
            "threads": cfg.accel.cpu_threads,
        }
        if m.task is Task.SOUND:
            kw.update(window_s=cfg.sound.window_s, min_windows=cfg.sound.min_windows)
        return make_scorer(store, m, **kw)

    return make


def _needs_test(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Downloaded versions, and tested ones last compared with another active version."""
    out = []
    for r in conn.execute(
        "SELECT name, version, status FROM models WHERE status IN ('verified', 'tested')"
        " ORDER BY name, version"
    ):
        if r["status"] == ModelStatus.VERIFIED.value:
            out.append((r["name"], r["version"]))
            continue
        against = kv_get(conn, compared_key(r["name"], r["version"]))
        if against is not None and json.loads(against) != mstore.active_version(conn, r["name"]):
            out.append((r["name"], r["version"]))
    return out


def test_new_versions(
    conn: sqlite3.Connection,
    cfg: Config,
    store: ModelStore,
    *,
    scorer_factory: ScorerFactory | None = None,
) -> dict[str, int]:
    from ..scoring.selftest import run_self_test

    make = scorer_factory or _default_factory(conn, cfg, store)
    counts = {"tested": 0, "ready": 0, "held": 0}
    needed = int(round(cfg.models.agreement_threshold * 1000))
    pictures: tuple[list[Any], float] | None = None
    for name, version in _needs_test(conn):
        counts["tested"] += 1
        try:
            m = store.get_manifest(name, version)
        except (OSError, ValueError):
            mstore.hold(conn, name, version)
            counts["held"] += 1
            continue
        if m.task is Task.OCR:
            counts["ready" if _test_ocr(conn, cfg, store, m) else "held"] += 1
            continue
        if m.task in (Task.CAPTION, Task.SPEECH):
            counts["ready" if _test_caption(conn, store, m) else "held"] += 1
            continue
        try:
            new = make(m)
        except SiftarError:
            new = None
        res = run_self_test(conn, store, m, images=cfg.models.test_images, scorer=new)
        active = mstore.active_version(conn, name)
        if not res["passed"] or new is None:
            if res["passed"]:
                mstore.hold(conn, name, version)
            counts["held"] += 1
            continue
        if active is None or active == version:
            with tx(conn):
                kv_set(conn, compared_key(name, version), json.dumps(active))
            counts["ready"] += 1
            continue
        if m.task is Task.SOUND:
            from ..scoring.sound import generated as sounds

            inputs = (sounds(new.rate), _DEFAULT_THRESHOLD)
        else:
            if pictures is None:
                pictures = _pictures(cfg)
            inputs = pictures
        try:
            old = make(store.get_manifest(name, active))
            cmp = compare(old, new, *inputs)
        except (SiftarError, OSError, ValueError):
            cmp = {"compare_failed": 1}
        ok = (
            cmp.get("compare_labels", 0) > 0
            and cmp.get("agreement_pm", 0) >= needed
            and cmp.get("safety_labels_lost", 0) == 0
        )
        result = {k: v for k, v in res.items() if k != "passed"}
        result.update(cmp, agreement_needed_pm=needed)
        with tx(conn):
            conn.execute(
                "UPDATE models SET status = ?, test_result = ?, updated_at = ?"
                " WHERE name = ? AND version = ? AND status != 'deleting'",
                (
                    (ModelStatus.TESTED if ok else ModelStatus.HELD).value,
                    json.dumps({"passed": ok, **result}),
                    utcnow(),
                    name,
                    version,
                ),
            )
            kv_set(conn, compared_key(name, version), json.dumps(active))
        safelog.emit(
            MODEL_COMPARED,
            model=Ref(name),
            agreement_pm=cmp.get("agreement_pm", 0),
            pictures=cmp.get("compare_pictures", 0),
            ready=ok,
        )
        counts["ready" if ok else "held"] += 1
    return counts


def _test_ocr(conn: sqlite3.Connection, cfg: Config, store: ModelStore, m: Manifest) -> bool:
    """Self-test a text reader; a new version must read at least as well as the active one."""
    from ..ocr.reader import OcrReader
    from ..ocr.selftest import phrases_read, run_ocr_self_test
    from ..scoring.scorer import pick_backend

    def load(man: Manifest) -> OcrReader:
        return OcrReader(
            store, man, backend=pick_backend(conn, cfg, man.name), threads=cfg.accel.cpu_threads
        )

    try:
        new = load(m)
    except SiftarError:
        new = None
    res = run_ocr_self_test(conn, store, m, reader=new, record=False)
    active = mstore.active_version(conn, m.name)
    ok = bool(res["passed"])
    result = {k: v for k, v in res.items() if k != "passed"}
    if ok and new is not None and active is not None and active != m.version:
        try:
            old = phrases_read(load(store.get_manifest(m.name, active)))
        except (SiftarError, OSError, ValueError):
            old = 0
        result["active_phrases_read"] = old
        ok = int(res.get("phrases_read", 0)) >= old
    # Text readers have no labels to compare: reading as well counts as agreeing.
    result["agreement_pm"] = 1000 if ok else 0
    with tx(conn):
        conn.execute(
            "UPDATE models SET status = ?, test_result = ?, updated_at = ?"
            " WHERE name = ? AND version = ? AND status != 'deleting'",
            (
                (ModelStatus.TESTED if ok else ModelStatus.HELD).value,
                json.dumps({"passed": ok, **result}),
                utcnow(),
                m.name,
                m.version,
            ),
        )
        kv_set(conn, compared_key(m.name, m.version), json.dumps(active))
    return ok


def _test_caption(conn: sqlite3.Connection, store: ModelStore, m: Manifest) -> bool:
    """Captioning models run only in the captioner service, which tests each
    one on generated pictures every time it starts it (and refuses it if that
    fails). Speech models have no fair generated test. Here: the files must be
    the pinned ones (fingerprints, and the ggml magic for speech)."""
    res = store.verify_dir(m, store.final_dir(m))
    ok = res.ok
    where = "captioner" if m.task is Task.CAPTION else "files_only"
    result = {"files": res.files, "tested_in": where, "agreement_pm": 1000 if ok else 0}
    with tx(conn):
        conn.execute(
            "UPDATE models SET status = ?, test_result = ?, updated_at = ?"
            " WHERE name = ? AND version = ? AND status != 'deleting'",
            (
                (ModelStatus.TESTED if ok else ModelStatus.HELD).value,
                json.dumps({"passed": ok, **result}),
                utcnow(),
                m.name,
                m.version,
            ),
        )
        kv_set(
            conn, compared_key(m.name, m.version), json.dumps(mstore.active_version(conn, m.name))
        )
    return ok


def tend(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    store: ModelStore | None = None,
    scorer_factory: ScorerFactory | None = None,
) -> dict[str, int]:
    """The worker's model chores: import the fetcher's work, test, maybe switch."""
    store = store or ModelStore(cfg.models.dir)
    check = read_check(store.root)
    if check is not None:
        with tx(conn):
            kv_set(conn, CHECK_KV, json.dumps(check, sort_keys=True))
    from .catalogue import read_status

    cat = read_status(store.root)
    if cat:
        with tx(conn):
            kv_set(conn, CATALOGUE_KV, json.dumps(cat, sort_keys=True))
    from .delete import reap

    reap(conn, store.root)
    counts = dict(mstore.sync_receipts(conn, store))
    counts.update(test_new_versions(conn, cfg, store, scorer_factory=scorer_factory))
    counts["switched"] = 0
    if cfg.models.update_policy is UpdatePolicy.AUTO:
        for u in ready(conn, cfg):
            if u["from"] is None:
                continue  # a model's first version is always switched on by hand
            try:
                plan_switch(conn, cfg, u["name"], u["to"], actor="scheduler")
                switch(conn, cfg, u["name"], u["to"], actor="scheduler")
                counts["switched"] += 1
            except SwitchRefused:
                continue
    return counts


# -- what is ready ---------------------------------------------------------------


def _test(row: sqlite3.Row) -> dict[str, Any]:
    return json.loads(row["test_result"]) if row["test_result"] else {}


def ready(conn: sqlite3.Connection, cfg: Config) -> list[dict[str, Any]]:
    """Versions that may be switched on now, with their test counts."""
    needed = int(round(cfg.models.agreement_threshold * 1000))
    out = []
    for r in conn.execute(
        "SELECT name, version, test_result FROM models WHERE status = 'tested'"
        " ORDER BY name, updated_at DESC"
    ):
        t = _test(r)
        active = mstore.active_version(conn, r["name"])
        against = kv_get(conn, compared_key(r["name"], r["version"]))
        if not t.get("passed") or against is None or json.loads(against) != active:
            continue
        if active is not None and t.get("agreement_pm", 0) < needed:
            continue
        out.append(
            {
                "name": r["name"],
                "from": active,
                "to": r["version"],
                "agreement_pm": t.get("agreement_pm"),
                "agreement_needed_pm": needed,
                "compare_pictures": t.get("compare_pictures", 0),
                "test_pictures": t.get("test_pictures", 0),
                "labels_added": t.get("labels_added", 0),
                "labels_removed": t.get("labels_removed", 0),
                # You switched it off yourself: the page doesn't offer it as new.
                "switched_off": active is None and _switched_off(conn, r["name"]),
            }
        )
    return out


def _switched_off(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT after, undone_by FROM ledger WHERE action = ? AND target = ?"
        " ORDER BY id DESC LIMIT 1",
        (Action.MODEL_SWITCH.value, name),
    ).fetchone()
    return row is not None and row["undone_by"] is None and row["after"] in (None, "null")


def held_updates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Newer versions that failed a check, with the counts that failed."""
    out = []
    for r in conn.execute(
        "SELECT name, version, test_result FROM models WHERE status = 'held'"
        " ORDER BY updated_at DESC LIMIT 10"
    ):
        t = _test(r)
        out.append(
            {
                "name": r["name"],
                "version": r["version"],
                "kept_by_you": bool(t.get(mstore.KEPT)),
                "agreement_pm": t.get("agreement_pm"),
                "agreement_needed_pm": t.get("agreement_needed_pm"),
                "safety_labels_lost": t.get("safety_labels_lost", 0),
                "self_test_passed": not (
                    t.get("load_failed") or t.get("generated_bad") or t.get("generated_unstable")
                ),
            }
        )
    return out


def preview(conn: sqlite3.Connection, cfg: Config, name: str, version: str) -> dict[str, Any]:
    """What switching would change, as counts. Raises SwitchRefused if it may not."""
    active = mstore.active_version(conn, name)
    if active == version:
        raise SwitchRefused(Refusal.SAME)
    u = next((x for x in ready(conn, cfg) if x["name"] == name and x["to"] == version), None)
    if u is None:
        raise SwitchRefused(Refusal.NOT_READY)
    rescore = 0
    if active is not None:
        rescore = conn.execute(
            "SELECT COUNT(*) FROM scores WHERE model = ? AND model_version = ?", (name, active)
        ).fetchone()[0]
    return {**u, "assets_to_rescore": int(rescore)}


def _counts(p: dict[str, Any]) -> dict[str, int]:
    return {k: int(v) for k, v in p.items() if isinstance(v, int) and not isinstance(v, bool)}


def _params(name: str, version: str, active: str | None) -> dict[str, str | int]:
    return {"name": name, "version": version, "from": active or ""}


def plan_switch(
    conn: sqlite3.Connection, cfg: Config, name: str, version: str, *, actor: str
) -> tuple[int, dict[str, Any]]:
    """The dry run: records what a switch would change. Changes nothing."""
    p = preview(conn, cfg, name, version)
    with tx(conn):
        jid = done_job(
            conn,
            JobKind.MODEL_SWITCH,
            JobMode.DRY_RUN,
            _params(name, version, p["from"]),
            _counts(p),
        )
        audit(conn, actor, "models.switch.dry_run", jid)
    return jid, p


def rails(
    conn: sqlite3.Connection,
    cfg: Config,
    *,
    paused_ok: bool = False,
    kinds: tuple[str, ...] = _USES_MODELS,
) -> None:
    if not paused_ok and KillSwitch(cfg.siftar.data_dir, conn).engaged():
        raise SwitchRefused(Refusal.PAUSED)
    marks = ",".join("?" * len(kinds))
    busy = conn.execute(
        f"SELECT COUNT(*) FROM jobs WHERE state = 'running' AND kind IN ({marks})",  # noqa: S608
        kinds,
    ).fetchone()[0]
    if busy:
        raise SwitchRefused(Refusal.BUSY)


def recent_dry_run(
    conn: sqlite3.Connection,
    params: dict[str, str | int],
    kind: JobKind = JobKind.MODEL_SWITCH,
) -> bool:
    row = conn.execute(
        "SELECT updated_at FROM jobs WHERE kind = ? AND mode = ? AND state = ? AND params = ?"
        " ORDER BY id DESC LIMIT 1",
        (
            kind.value,
            JobMode.DRY_RUN.value,
            JobState.DONE.value,
            json.dumps(params, sort_keys=True),
        ),
    ).fetchone()
    if row is None:
        return False
    at = _dt.datetime.fromisoformat(row["updated_at"])
    return _dt.datetime.now(_dt.UTC) - at <= _dt.timedelta(hours=DRY_RUN_MAX_AGE_H)


def switch(conn: sqlite3.Connection, cfg: Config, name: str, version: str, *, actor: str) -> int:
    """Switch a model to a ready version. Needs a dry run of the same switch."""
    p = preview(conn, cfg, name, version)
    rails(conn, cfg)
    params = _params(name, version, p["from"])
    if not recent_dry_run(conn, params):
        raise SwitchRefused(Refusal.NO_DRY_RUN)
    with tx(conn):
        if mstore.active_version(conn, name) != p["from"]:
            raise SwitchRefused(Refusal.CHANGED)
        jid = done_job(conn, JobKind.MODEL_SWITCH, JobMode.LIVE, params, _counts(p))
        mstore.activate_in_tx(conn, name, version)
        record(
            conn,
            jid,
            0,
            Change(
                instance=LEDGER_INSTANCE,
                asset_id=None,
                action=Action.MODEL_SWITCH,
                target=name,
                before=p["from"],
                after=version,
            ),
        )
        audit(conn, actor, "models.switch", jid)
    safelog.emit(MODEL_SWITCHED, model=Ref(name), job=Ref(f"job-{jid}"))
    return jid


def last_safety(conn: sqlite3.Connection, cfg: Config, name: str, version: str) -> bool:
    """True if ``name`` is the last model in use with child-safety labels that
    checks pictures. Without one, new pictures aren't checked by such a model,
    and learned and detector tags wait (tagging/job.py)."""
    from ..tagging.job import model_versions, seeing_models
    from ..tagging.vocab import load_mapping

    try:
        if ModelStore(cfg.models.dir).get_manifest(name, version).task is not Task.TAG:
            return False
    except (KeyError, OSError, ValueError, TypeError, SiftarError):
        pass  # can't be read: err towards saying so
    if not seeing_models(cfg, {name: version}):
        return False
    try:
        others = model_versions(conn, load_mapping(cfg.tagging.mapping))
    except (OSError, ValueError):
        others = {}
    others.pop(name, None)
    return not seeing_models(cfg, others)


def switch_off(
    conn: sqlite3.Connection, cfg: Config, name: str, *, live: bool, actor: str
) -> dict[str, Any]:
    """Switch a model off (no version active). Dry run unless ``live``; live
    needs a recent dry run. The version goes back to "tested", so it can be
    switched on again, and "Switch back" in History undoes this like any switch.
    Items it had flagged for safety stay stopped (tagging/scores.py).
    """
    active = mstore.active_version(conn, name)
    if active is None:
        raise SwitchRefused(Refusal.NOT_ACTIVE)
    params = _params(name, "", active)
    scored = conn.execute(
        "SELECT COUNT(*) FROM scores WHERE model = ? AND model_version = ?", (name, active)
    ).fetchone()[0]
    counts = {"assets_scored": int(scored)}
    out: dict[str, Any] = {"name": name, "from": active, "to": None, **counts}
    out["last_safety"] = last_safety(conn, cfg, name, active)
    if not live:
        with tx(conn):
            jid = done_job(conn, JobKind.MODEL_SWITCH, JobMode.DRY_RUN, params, counts)
            audit(conn, actor, "models.switch_off.dry_run", jid)
        return {**out, "job": jid, "mode": "dry_run"}
    rails(conn, cfg)
    if not recent_dry_run(conn, params):
        raise SwitchRefused(Refusal.NO_DRY_RUN)
    with tx(conn):
        if mstore.active_version(conn, name) != active:
            raise SwitchRefused(Refusal.CHANGED)
        jid = done_job(conn, JobKind.MODEL_SWITCH, JobMode.LIVE, params, counts)
        conn.execute(
            "UPDATE models SET status = 'tested', updated_at = ? WHERE name = ? AND"
            " status = 'active'",
            (utcnow(), name),
        )
        # With nothing on, it stands as a first version: ready to switch on
        # again by hand (the auto policy never switches a first version on).
        kv_set(conn, compared_key(name, active), json.dumps(None))
        record(
            conn,
            jid,
            0,
            Change(
                instance=LEDGER_INSTANCE,
                asset_id=None,
                action=Action.MODEL_SWITCH,
                target=name,
                before=active,
                after=None,
            ),
        )
        audit(conn, actor, "models.switch_off", jid)
    safelog.emit(MODEL_SWITCHED, model=Ref(name), job=Ref(f"job-{jid}"))
    return {**out, "job": jid, "mode": "live"}


def undo_switch(
    conn: sqlite3.Connection, cfg: Config, job_id: int, *, live: bool, actor: str
) -> dict[str, Any]:
    """Switch back to the version that was on before ``job_id``.

    Dry run unless ``live``. Allowed while paused (going back is the safe
    way), not while a job is using the model, and only if nothing else
    switched the model since.
    """
    r = job_row(conn, job_id)
    if r["kind"] != JobKind.MODEL_SWITCH.value or r["mode"] != JobMode.LIVE.value:
        raise SwitchRefused(Refusal.NOTHING)
    es = [e for e in entries(conn, job_id) if e.action is Action.MODEL_SWITCH]
    if not es:
        raise SwitchRefused(Refusal.NOTHING)
    e = es[-1]
    name = str(e.target)
    back = e.before or None
    now = mstore.active_version(conn, name)
    if now != e.after:
        raise SwitchRefused(Refusal.CHANGED)
    # After a switch, the old version is retired; after a switch off, it is
    # back to tested.
    was = ModelStatus.TESTED if e.after is None else ModelStatus.RETIRED
    if back is not None:
        st = mstore.status(conn, name, back)
        if st is None or st is ModelStatus.DELETING:
            raise SwitchRefused(Refusal.DELETED)
        if st is not was:
            raise SwitchRefused(Refusal.CHANGED)
    out: dict[str, Any] = {"name": name, "from": now, "to": back, "live": live}
    if back is None and now is not None:  # this switches the model off
        out["last_safety"] = last_safety(conn, cfg, name, now)
    if not live:
        return out
    rails(conn, cfg, paused_ok=True)
    with tx(conn):
        if mstore.active_version(conn, name) != now:
            raise SwitchRefused(Refusal.CHANGED)
        ujid = done_job(conn, JobKind.UNDO, JobMode.LIVE, {"target": job_id})
        if back is not None:
            mstore.activate_in_tx(conn, name, back)
        else:
            conn.execute(
                "UPDATE models SET status = 'tested', updated_at = ? WHERE name = ? AND"
                " status = 'active'",
                (utcnow(), name),
            )
        mark_undone(conn, e.id, ujid)
        audit(conn, actor, "models.switch.undo", ujid)
    safelog.emit(SWITCH_UNDONE, model=Ref(name), job=Ref(f"job-{ujid}"))
    return {**out, "job": ujid}


# -- keep the current version ----------------------------------------------------


def keep_current(
    conn: sqlite3.Connection, cfg: Config, name: str, version: str, *, undo: bool, actor: str
) -> dict[str, Any]:
    """Set a ready version aside ("Keep current"), or bring it back to be tested again."""
    st = mstore.status(conn, name, version)
    if not undo:
        if st is not ModelStatus.TESTED:
            raise SwitchRefused(Refusal.NOT_READY)
        row = conn.execute(
            "SELECT test_result FROM models WHERE name = ? AND version = ?", (name, version)
        ).fetchone()
        t = _test(row)
        t[mstore.KEPT] = 1
        with tx(conn):
            conn.execute(
                "UPDATE models SET status = 'held', test_result = ?, updated_at = ?"
                " WHERE name = ? AND version = ?",
                (json.dumps(t), utcnow(), name, version),
            )
            audit(conn, actor, "models.keep_current", None)
        return {"name": name, "version": version, "status": "held"}
    if st is not ModelStatus.HELD:
        raise SwitchRefused(Refusal.NOTHING)
    with tx(conn):
        conn.execute(
            "UPDATE models SET status = 'verified', test_result = NULL, updated_at = ?"
            " WHERE name = ? AND version = ?",
            (utcnow(), name, version),
        )
        audit(conn, actor, "models.keep_current.undo", None)
    return {"name": name, "version": version, "status": "verified"}


# -- the web page's view ---------------------------------------------------------


def last_switch(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT l.job_id, l.target, l.before, l.after, l.at, l.undone_by FROM ledger l"
        " WHERE l.action = ? ORDER BY l.id DESC LIMIT 1",
        (Action.MODEL_SWITCH.value,),
    ).fetchone()
    if row is None:
        return None
    before = json.loads(row["before"]) if row["before"] else None
    after = json.loads(row["after"]) if row["after"] else None
    return {
        "job": row["job_id"],
        "name": row["target"],
        "from": before,
        "to": after,
        # False once the model was switched again, or a version of it deleted.
        "can_switch_back": mstore.active_version(conn, row["target"]) == after
        and (
            before is None
            or mstore.status(conn, row["target"], before)
            in (ModelStatus.TESTED, ModelStatus.RETIRED)
        ),
        "at": row["at"],
        "undone": row["undone_by"] is not None,
    }


def overview(conn: sqlite3.Connection, cfg: Config) -> dict[str, Any]:
    check = kv_get(conn, CHECK_KV)
    asked = kv_get(conn, REQUESTED_KV)
    last = json.loads(check) if check else None
    return {
        "policy": cfg.models.update_policy.value,
        "check_every_h": cfg.models.check_every_h,
        "test_pictures_set": cfg.models.test_images is not None,
        "last_check": last,
        "checking": asked is not None and (last is None or str(last.get("at", "")) < asked),
        "ready": ready(conn, cfg),
        "held": held_updates(conn),
        "last_switch": last_switch(conn),
    }


def ask_for_check(conn: sqlite3.Connection, cfg: Config, *, actor: str) -> str:
    """Leave a request for the fetcher. Raises OSError if its folder isn't writable."""
    request_check(Path(cfg.models.dir))
    at = utcnow()
    with tx(conn):
        kv_set(conn, REQUESTED_KV, at)
        audit(conn, actor, "models.check", None)
    return at


def audit_add(conn: sqlite3.Connection, actor: str, *, cancel: bool = False) -> None:
    """Note an "Add models" request or its cancel (audit holds codes only)."""
    with tx(conn):
        audit(conn, actor, "models.catalogue.cancel" if cancel else "models.catalogue.add", None)
