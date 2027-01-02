"""Read-only views: plain dicts of counts, states and ids."""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
from typing import Any

from .. import autorules, autotag, carry_on, effort
from ..ai import changes as ai_changes
from ..ai import store as ai_store
from ..config import Config
from ..db import kv_get
from ..jobs import WRITABLE, JobKind, JobMode, JobState, job_row
from ..notify.conditions import NOT_FOR_YOU
from ..rails import PAUSE_KV, KillSwitch
from ..rules.job import HITS_KEY, SAYS_KEY
from ..server_settings import changed_server
from ..tagging import runaway
from ..tagging.job import GROUP_KEY, group_counts

PAGE = 50
# The worker notes it is alive every 15 s; after this long without a note
# the page says it isn't running.
WORKER_GONE_S = 90


def _progress(r: sqlite3.Row) -> dict[str, Any] | None:
    """A running (or paused) job's progress: numbers and times only."""
    try:
        p = json.loads(r["progress"] or "null")
    except ValueError:
        return None
    if not isinstance(p, dict):
        return None
    out: dict[str, Any] = {}
    for k in ("done", "total", "since_done"):
        v = p.get(k)
        out[k] = v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None
    for k in ("since", "at"):
        v = p.get(k)
        out[k] = v if isinstance(v, str) and len(v) <= 40 else None
    out["waiting"] = p.get("waiting") if p.get("waiting") in ("service",) else None
    return out


ABOUT_RULES = ("rule_facts", "rule_drop", "rule_jump")
AUTO_KINDS = (JobKind.TAG.value, JobKind.REORGANIZE.value)


def _carried(carry: str | None) -> str | list[str] | None:
    return carry if carry in (None, "all") else str(carry).split(",")


def _job(r: sqlite3.Row) -> dict[str, Any]:
    params = json.loads(r["params"] or "{}")
    counts = json.loads(r["counters"] or "{}")
    return {
        "target": params.get("target") if r["kind"] == JobKind.UNDO.value else None,
        "source": params.get("source") if r["kind"] == JobKind.TRANSFER.value else None,
        # second opinions, and a model looking at the library: which model
        "model": params.get("model")
        if r["kind"] in (JobKind.JUDGE.value, JobKind.SCORE.value)
        else None,
        # the operator's own album title for the copies, as they typed it
        "into": params.get("into") if r["kind"] == JobKind.TRANSFER.value else None,
        "picked_tags": [t for t in str(params.get("tags") or "").split(",") if t]
        if r["kind"] == JobKind.TRANSFER.value
        else [],
        "picked_any": r["kind"] == JobKind.TRANSFER.value and params.get("match") == "any",
        # Siftar's tags for the copies: "all", the ones picked, or null for none
        "carried_tags": _carried(params.get("carry"))
        if r["kind"] == JobKind.TRANSFER.value
        else None,
        "move": r["kind"] == JobKind.TRANSFER.value and params.get("mode") == "move",
        # rules that send items to the trash: writing needs the server's name typed
        "trash": r["kind"] == JobKind.REORGANIZE.value and bool(params.get("trash")),
        # a batch of tag new uploads, or of rules on new uploads (see autotag.py
        # and autorules.py)
        "auto": r["kind"] in AUTO_KINDS and bool(params.get("auto")),
        # a learn job that only gets pictures ready to answer yes or no about
        "asks": r["kind"] in (JobKind.LEARN.value, JobKind.PILES.value)
        and params.get("step") == "ask",
        "id": r["id"],
        "kind": r["kind"],
        "instance": r["instance"],
        "mode": r["mode"],
        "state": r["state"],
        "reason": r["pause_reason"],
        "batch": r["batch"],
        # counts by tag group are in the plan, with the groups' names; counts by
        # rule are for rules on new uploads only
        "counts": {
            k: n for k, n in counts.items() if not k.startswith((GROUP_KEY, HITS_KEY, SAYS_KEY))
        },
        # the rules a pause is about, by number
        "rules": autorules.rule_numbers(params, "rules_at")
        if r["state"] == "paused" and r["pause_reason"] in ABOUT_RULES
        else [],
        "progress": _progress(r),
        # a live job: the dry run it was written from (None: from before, or not one)
        "from_job": r["from_job"],
        # a finished dry run the operator put aside without writing it
        "dismissed": r["dismissed_at"] is not None,
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def _more(
    conn: sqlite3.Connection, rows: list[sqlite3.Row], cfg: Config | None
) -> list[dict[str, Any]]:
    """What a job's own row can't say: the real run written from a dry run,
    whether a running job was asked to stop, and (with ``cfg``) whether a
    stopped one can go on from where it was, or why not."""
    from ..jobs import stop_asked

    out = [_job(r) for r in rows]
    written = _written(conn, [j["id"] for j in out if j["mode"] == JobMode.DRY_RUN.value])
    if cfg is not None and any(carry_on.stopped(r) for r in rows):
        from ..server_settings import effective

        cfg = effective(cfg, conn)
    for r, j in zip(rows, out, strict=True):
        j["can_continue"], j["no_continue"] = False, None
        if cfg is not None and carry_on.stopped(r):
            j["no_continue"] = carry_on.refusal(conn, cfg, r)
            j["can_continue"] = j["no_continue"] is None
        w = written.get(j["id"])
        if cfg is not None and w is not None and w["state"] == JobState.FAILED.value:
            w["can_continue"] = carry_on.refusal(conn, cfg, job_row(conn, w["id"])) is None
        j["written_as"] = written.get(j["id"])
        j["paused_again"] = j["state"] == JobState.PAUSED.value and _was_continued(conn, j["id"])
        j["immich"] = changed_server(conn, r)
        j["runaway"] = runaway.state(conn, r)
        j["stopping"] = j["state"] == JobState.RUNNING.value and stop_asked(conn, j["id"])
    return out


def _was_continued(conn: sqlite3.Connection, job_id: int) -> bool:
    """Whether Continue was pressed on a job before."""
    row = conn.execute(
        "SELECT 1 FROM audit WHERE job_id = ? AND action IN"
        " ('continue', 'continue.confirmed', 'continue.stopped') LIMIT 1",
        (job_id,),
    ).fetchone()
    return row is not None


def _paused_jobs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Paused jobs that go on only once the operator does something, newest
    first. Batches of new uploads have a line of their own."""
    rows = conn.execute("SELECT * FROM jobs WHERE state = 'paused' ORDER BY id DESC").fetchall()
    return [
        {k: j[k] for k in ("id", "kind", "model", "instance", "reason", "rules")}
        | {"immich": changed_server(conn, r)}
        for r, j in ((r, _job(r)) for r in rows)
        if j["reason"] not in NOT_FOR_YOU and not j["auto"]
    ]


def _written(conn: sqlite3.Connection, ids: list[int]) -> dict[int, dict[str, Any]]:
    """For dry runs: the newest live job written from each, with its state."""
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT id, from_job, state, pause_reason FROM jobs WHERE from_job IN ({marks})"  # noqa: S608
        " ORDER BY id",
        ids,
    )
    return {
        r["from_job"]: {"id": r["id"], "state": r["state"], "reason": r["pause_reason"]}
        for r in rows
    }


def written_as(conn: sqlite3.Connection, job_id: int) -> dict[str, Any] | None:
    return _written(conn, [job_id]).get(job_id)


def worker(conn: sqlite3.Connection) -> dict[str, Any]:
    """Is the worker running? From its alive note (see worker.ALIVE_KV)."""
    from ..worker import ALIVE_KV

    seen: str | None = None
    try:
        doc = json.loads(kv_get(conn, ALIVE_KV) or "null")
        if isinstance(doc, dict) and isinstance(doc.get("at"), str):
            seen = doc["at"]
    except ValueError:
        seen = None
    state = "unknown"  # never seen: not started yet, or older than this page
    if seen is not None:
        try:
            at = _dt.datetime.fromisoformat(seen)
            age = (_dt.datetime.now(_dt.UTC) - at).total_seconds()
            state = "running" if age <= WORKER_GONE_S else "stopped"
        except (ValueError, TypeError):  # not a time, or one without a zone
            seen = None
    busy = [
        r["id"] for r in conn.execute("SELECT id FROM jobs WHERE state = 'running' ORDER BY id")
    ]
    if state == "stopped":
        busy = []
    queued = conn.execute("SELECT COUNT(*) FROM jobs WHERE state = 'pending'").fetchone()[0]
    return {
        "state": state,
        "seen_at": seen,
        "job": busy[0] if busy else None,
        "jobs": busy,  # more than one while several models look at once
        "queued": queued,
    }


def status(conn: sqlite3.Connection, cfg: Config) -> dict[str, Any]:
    ks = KillSwitch(cfg.siftar.data_dir, conn)
    by_you = kv_get(conn, PAUSE_KV) == "1"
    jobs = {
        r["state"]: r["n"]
        for r in conn.execute("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state")
    }
    waiting = [
        {"reason": r["pause_reason"], "jobs": r["n"]}
        for r in conn.execute(
            "SELECT pause_reason, COUNT(*) AS n FROM jobs WHERE state = 'paused'"
            # Giving way to other jobs is not waiting for anybody.
            " AND COALESCE(pause_reason, '') != 'judge_turn'"
            " GROUP BY pause_reason ORDER BY pause_reason"
        )
    ]
    for i in cfg.instances:
        at = autotag.load(conn, i.name)
        if at.get("on") and at.get("waiting"):
            waiting.append({"reason": f"autotag_{at['waiting']}", "instance": i.name, "servers": 1})
        ar = autorules.load(conn, i.name)
        if ar["on"] and at.get("on") and ar.get("waiting"):
            waiting.append(
                {"reason": f"autorules_{ar['waiting']}", "instance": i.name, "servers": 1}
            )
    asks = ai_store.waiting(conn) + ai_changes.waiting(conn) * ai_store.enabled(conn)
    if asks:
        waiting.append({"reason": "ai_requests", "requests": asks})
    parked = conn.execute("SELECT COUNT(*) FROM assets WHERE status = 'parked'").fetchone()[0]
    if parked:
        waiting.append({"reason": "parked_items", "items": parked})
    from ..server_settings import health, open_urls

    hl = health(conn, cfg)
    opens = open_urls(conn)
    pinned = {
        r["id"]: r["key_owner"] is not None
        for r in conn.execute("SELECT id, key_owner FROM instances")
    }
    totals = {
        "items_with_siftar_tags": conn.execute(
            "SELECT COUNT(DISTINCT asset_id) FROM ledger WHERE action = 'tag.add'"
            " AND undone_by IS NULL"
        ).fetchone()[0],
        "albums_owned": conn.execute("SELECT COUNT(*) FROM owned WHERE kind = 'album'").fetchone()[
            0
        ],
        "tags_owned": conn.execute("SELECT COUNT(*) FROM owned WHERE kind = 'tag'").fetchone()[0],
        "undoable_jobs": conn.execute(
            "SELECT COUNT(DISTINCT job_id) FROM ledger l JOIN jobs j ON j.id = l.job_id"
            " WHERE l.undone_by IS NULL"
            " AND j.kind IN ('tag', 'reorganize', 'transfer', 'ocr', 'caption', 'speech', 'judge',"
            " 'fix')"
            " AND l.action NOT LIKE '%.create'"
        ).fetchone()[0],
    }
    return {
        "paused": ks.engaged(),
        "paused_by_you": by_you,
        "effort": effort.level(conn).value,  # how much of the server model jobs may use
        "models_at_once": effort.models_set(conn),
        # When the worker went back to one model by itself, if it did.
        "models_lowered_at": kv_get(conn, effort.LOWERED_KV),
        "write_cap_per_minute": cfg.rails.writes_per_minute,
        "write_cap_per_run": cfg.rails.max_writes_per_run,
        "instances": [
            {
                "id": i.name,
                "open_url": opens.get(i.name, i.url),  # where links to it open in a browser
                "roles": [r.value for r in i.roles],
                "pinned": pinned.get(i.name, False),
                "source": "web" if i.from_web else "file",
                # ok, failing or unknown: from the worker's calls in the health window
                "health": hl.get(i.name, {}).get("state", "unknown"),
                "autotag": autotag.view(conn, cfg, i.name),  # tag new uploads
                "autorules": autorules.view(conn, cfg, i.name),  # and sort them with rules
            }
            for i in cfg.instances
        ],
        "jobs": jobs,
        "waiting": waiting,
        "paused_jobs": _paused_jobs(conn),
        "totals": totals,
        "worker": worker(conn),
    }


def jobs(conn: sqlite3.Connection, cfg: Config | None = None, *, page: int = 0) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM jobs ORDER BY id DESC LIMIT ? OFFSET ?", (PAGE + 1, page * PAGE)
    ).fetchall()
    more, rows = len(rows) > PAGE, rows[:PAGE]
    if page == 0 and more:
        # Jobs that run, queue or wait for you always show, however old.
        rows += conn.execute(
            "SELECT * FROM jobs WHERE state IN ('pending', 'running', 'paused') AND id < ?"
            " ORDER BY id DESC",
            (rows[-1]["id"],),
        ).fetchall()
    return {"page": page, "more": more, "jobs": _more(conn, rows, cfg)}


def job(conn: sqlite3.Connection, job_id: int, cfg: Config | None = None) -> dict[str, Any]:
    return _more(conn, [job_row(conn, job_id)], cfg)[0]


def plan(conn: sqlite3.Connection, cfg: Config, job_id: int) -> dict[str, Any]:
    """A dry run's result, with the checks the web page shows before writing."""
    r = job_row(conn, job_id)
    j = _more(conn, [r], cfg)[0]
    c = j["counts"]
    asking = runaway.unanswered(conn, r)
    checks = [
        {
            "name": "same_tag",
            "state": "tripped" if r["pause_reason"] == "same_tag" else "ask" if asking else "ok",
            "threshold": cfg.rails.same_tag_ratio,
        },
        {"name": "safety_filter", "state": "on", "value": c.get("assets_safety_skipped", 0)},
        {"name": "own_tags_only", "state": "on"},
        {
            "name": "failed_items",
            "state": "warn" if c.get("assets_failed", 0) else "ok",
            "value": c.get("assets_failed", 0) + c.get("assets_parked", 0),
        },
    ]
    if r["kind"] == JobKind.TRANSFER.value:
        need = c.get("megabytes_to_copy", 0) * 1024 * 1024 + cfg.transfer.min_free_bytes
        free = c.get("target_free_megabytes", 0) * 1024 * 1024
        move = j["move"]
        checks = [
            {"name": "move_gate", "state": "on", "value": c.get("to_move", c.get("moved", 0))}
            if move
            else {"name": "copy_only", "state": "on"},
            {
                "name": "target_space",
                "state": "ok" if free >= need else "tripped",
                "value": c.get("target_free_megabytes", 0),
            },
            {"name": "locked_stay", "state": "on", "value": c.get("locked_skipped", 0)},
            *(
                [
                    {
                        "name": "destructive_cap",
                        "state": "on",
                        "threshold": cfg.rails.destructive_cap,
                    }
                ]
                if move
                else []
            ),
            checks[-1],
        ]
    if j["trash"]:
        checks[2:2] = [
            {
                "name": "trash_gate",
                "state": "on" if cfg.rules.allow_trash else "tripped",
                "value": c.get("to_trash", c.get("trashed", 0)),
            },
            {"name": "favorites_kept", "state": "on", "value": c.get("trash_skipped_favorite", 0)},
            {"name": "destructive_cap", "state": "on", "threshold": cfg.rails.destructive_cap},
        ]
    losing = autorules.rule_numbers(json.loads(r["params"] or "{}"), "rules_losing")
    if losing:
        checks.insert(0, {"name": "rule_drop", "state": "warn", "rules": losing})
    if r["kind"] in (JobKind.OCR.value, JobKind.CAPTION.value, JobKind.SPEECH.value):
        checks = [
            {
                "name": "same_text",
                "state": "tripped" if r["pause_reason"] == "same_tag" else "ok",
                "threshold": cfg.rails.same_tag_ratio,
            },
            {"name": "safety_filter", "state": "on", "value": c.get("assets_safety_skipped", 0)},
            {"name": "your_text_kept", "state": "on", "value": c.get("blocks_changed_by_you", 0)},
            {
                "name": "sample",
                "state": "on",
                "value": c.get("assets_read", 0),
                "what": "videos" if r["kind"] == JobKind.SPEECH.value else "pictures",
            },
            checks[-1],
        ]
        if r["kind"] == JobKind.CAPTION.value:
            checks.insert(
                -1,
                {
                    "name": "night_window",
                    "state": "on",
                    "window": cfg.captions.window,
                    "videos_skipped": c.get("videos_skipped", 0),
                },
            )
        if r["kind"] == JobKind.SPEECH.value:
            checks.insert(
                -1,
                {
                    "name": "night_window_speech",
                    "state": "on",
                    "window": cfg.speech.window,
                    "pictures_skipped": c.get("pictures_skipped", 0),
                    "silent": c.get("videos_silent", 0) + c.get("videos_no_sound", 0),
                },
            )
    if r["kind"] == JobKind.JUDGE.value:
        checks = [
            {"name": "judge_cleared", "state": "on", "value": c.get("pictures_not_cleared", 0)},
            {
                "name": "judge_holds",
                "state": "tripped" if r["pause_reason"] == "judge_holds" else "on",
                "value": c.get("pictures_held", 0),
                "seen": c.get("pictures_held", 0) + c.get("pictures_judged", 0),
                "live": r["mode"] == JobMode.LIVE.value,
            },
            {"name": "judge_not_alone", "state": "on"},
            {"name": "safety_filter", "state": "on", "value": c.get("assets_safety_skipped", 0)},
            checks[-1],
        ]
    if r["kind"] == JobKind.REORGANIZE.value and any(
        c.get(k)
        for k in (
            "items_to_merge",
            "items_merged",
            "albums_to_adopt",
            "albums_adopted",
            "albums_to_rename",
            "albums_renamed",
            "albums_left_empty",
        )
    ):
        # Album clean-ups: counts only, never an album's name.
        checks[2:2] = [
            {
                "name": "album_gate",
                "state": "on",
                "value": c.get("items_to_merge", c.get("items_merged", 0)),
                "adopt": c.get("albums_to_adopt", c.get("albums_adopted", 0)),
                "rename": c.get("albums_to_rename", c.get("albums_renamed", 0)),
                "empty": c.get("albums_left_empty", 0),
                "threshold": cfg.rails.album_cap,
            }
        ]
    done = r["state"] == JobState.DONE.value
    writable = (
        done
        and r["mode"] == JobMode.DRY_RUN.value
        and r["kind"] in WRITABLE
        and not j["dismissed"]
        and not (j["trash"] and not cfg.rules.allow_trash)
        and not asking
        and not runaway.left_out(conn, r)
    )
    # Tags added by group, named as in the operator's mapping. No single tags.
    groups = group_counts(json.loads(r["params"] or "{}"), json.loads(r["counters"] or "{}"))
    # How many items each rule that asks for more than tags matches, by number.
    head = SAYS_KEY + "r"
    says = {
        int(k[len(head) :]) + 1: n
        for k, n in json.loads(r["counters"] or "{}").items()
        if k.startswith(head)
    }
    return {
        "job": j,
        "checks": checks,
        "can_write": writable,
        "groups": groups,
        # tags that would go on nearly every item, by name, and the answers
        "runaway": runaway.view(conn, r, cfg.rails.same_tag_ratio),
        "rules": [{"rule": k, "items": n} for k, n in sorted(says.items())]
        if done and r["mode"] == JobMode.DRY_RUN.value
        else [],
    }


def history(conn: sqlite3.Connection, *, page: int = 0, undone: bool | None = None) -> dict:
    """Changes by job, newest first, with how many batches each made. Tag new
    uploads, and rules on new uploads, make many small jobs, so those are
    grouped by server and day (UTC), with the day's jobs listed."""
    sql = (
        "SELECT l.job_id, l.batch, j.kind, j.instance, j.params, j.mode, j.created_at,"
        " MIN(l.at) AS at, l.action, COUNT(*) AS n,"
        " SUM(l.undone_by IS NOT NULL) AS undone FROM ledger l JOIN jobs j ON j.id = l.job_id"
        " GROUP BY l.job_id, l.batch, l.action ORDER BY l.job_id DESC, l.batch DESC"
    )
    autos = {
        r["id"]: r["kind"]
        for r in conn.execute(
            "SELECT id, kind, params FROM jobs WHERE kind IN (?, ?) AND mode = ?"
            " AND params LIKE '%\"auto\"%'",
            (*AUTO_KINDS, JobMode.LIVE.value),
        )
        if json.loads(r["params"] or "{}").get("auto")
    }
    groups: dict[tuple[object, ...], dict[str, Any]] = {}
    seen: dict[tuple[object, ...], set[tuple[int, int]]] = {}
    for row in conn.execute(sql):
        params = json.loads(row["params"] or "{}")
        auto = row["job_id"] in autos or (
            # an undo of tag new uploads batches is grouped the same way
            row["kind"] == JobKind.UNDO.value and params.get("target") in autos
        )
        day = row["created_at"][:10]
        # what the batches did; for an undo, what the undone ones did
        did = autos.get(row["job_id"]) or autos.get(params.get("target"))
        key = (row["kind"], row["instance"], day, did) if auto else (row["job_id"],)
        g = groups.setdefault(
            key,
            {
                "job": row["job_id"],
                "batches": 0,
                "kind": row["kind"],
                "mode": row["mode"],
                "instance": row["instance"],
                "move": row["kind"] == JobKind.TRANSFER.value and params.get("mode") == "move",
                "source": params.get("source") if row["kind"] == JobKind.TRANSFER.value else None,
                "at": row["at"],
                "changes": {},
                "undone": 0,
                "total": 0,
                "undoable": 0,
            },
        )
        seen.setdefault(key, set()).add((row["job_id"], row["batch"]))
        g["at"] = min(g["at"], row["at"])
        if auto:
            g.update(auto=True, day=day, of=did)
            g.setdefault("jobs", [])
            if row["job_id"] not in g["jobs"]:
                g["jobs"].append(row["job_id"])
        g["changes"][row["action"]] = g["changes"].get(row["action"], 0) + row["n"]
        g["undone"] += row["undone"]
        g["total"] += row["n"]
        # Made tags and albums are kept on undo; a deleted model can't come back.
        if not row["action"].endswith(".create") and row["action"] != "model.delete":
            g["undoable"] += row["n"]
    for key, g in groups.items():
        g["batches"] = len(seen[key])
    items = list(groups.values())
    if undone is not None:
        items = [g for g in items if (g["undoable"] > 0 and g["undone"] >= g["undoable"]) == undone]
    return {
        "page": page,
        "more": len(items) > (page + 1) * PAGE,
        "batches": items[page * PAGE : (page + 1) * PAGE],
    }


def models(conn: sqlite3.Connection, cfg: Config) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT name, version, status, files, test_result, styles, updated_at FROM models"
        " ORDER BY name, version"
    )
    from ..models.delete import gone as gone_versions

    gone = gone_versions(conn, cfg.models.dir)
    out = []
    for r in rows:
        if (r["name"], r["version"]) in gone:
            continue  # its files are deleted; the worker drops the row when it is idle
        test = json.loads(r["test_result"]) if r["test_result"] else None
        styles = [x for x in (r["styles"] or "").split(",") if x]
        out.append(
            {
                "name": r["name"],
                "version": r["version"],
                "status": r["status"],
                "bytes": sum(int(f.get("bytes") or 0) for f in json.loads(r["files"])),
                "test": test,
                "backend": kv_get(conn, f"accel.pick.{r['name']}"),
                "styles": styles,
                # A model with labels on the minor-safety list runs on every picture.
                "every_style": not styles or bool((test or {}).get("labels_on_safety_list")),
            }
        )
    from ..models import catalogue
    from ..models.switch import overview
    from ..routing.job import available, counts
    from .learned_routes import _has_safety_model

    return {
        "models": out,
        "updates": overview(conn, cfg),
        "catalogue": catalogue.overview(conn, cfg.models.dir),
        # Detector tags (and learned tags) need one: see tagging/job.py.
        "safety_model": _has_safety_model(conn, cfg),
        "routing": {
            "enabled": cfg.routing.enabled,
            "servers": [
                {"name": i.name, "ml": available(cfg, i.name)}
                for i in cfg.instances
                if "tag" in [r.value for r in i.roles]
            ],
            "counts": counts(conn, cfg),
        },
    }


def rules(cfg: Config, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """The operator's own rules, as written. The one place names appear.

    With ``conn``, also what the editor needs: the file's version (sent back
    on save), tag paths from the operator's mapping, and recent saves.
    """
    from ..rules import edit
    from ..rules.model import load_rules

    path = cfg.rules.file
    extra: dict[str, Any] = {}
    if conn is not None:
        data = path.read_bytes() if path.exists() else None
        extra = {
            "version": edit.version_of(data),
            "vocab": edit.vocab(cfg),
            "saves": edit.saves(conn, cfg),
        }
    if not path.exists():
        return {"rules": [], "present": False, "allow_trash": cfg.rules.allow_trash, **extra}
    try:
        r = load_rules(path)
    except (OSError, ValueError):
        if conn is None:
            raise
        # A hand edit broke the file: the page says so and offers undo of the last save.
        return {
            "rules": [],
            "present": True,
            "invalid": True,
            "allow_trash": cfg.rules.allow_trash,
            **extra,
        }
    return {
        "present": True,
        "allow_trash": cfg.rules.allow_trash,
        "stack_within_s": r.stack_within_s,
        "album_prefix": r.album_prefix,
        "rules": [x.model_dump(exclude_none=True) for x in r.rules],
        "albums": [x.model_dump(exclude_none=True, exclude_defaults=True) for x in r.albums],
        "duplicates": r.duplicates.model_dump(exclude_none=True) if r.duplicates else None,
        **extra,
    }
