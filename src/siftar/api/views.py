"""Read-only views: plain dicts of counts, states and ids."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .. import autotag
from ..config import Config
from ..db import kv_get
from ..jobs import JobKind, JobMode, JobState, job_row
from ..rails import PAUSE_KV, KillSwitch

PAGE = 50


def _job(r: sqlite3.Row) -> dict[str, Any]:
    params = json.loads(r["params"] or "{}")
    return {
        "target": params.get("target") if r["kind"] == JobKind.UNDO.value else None,
        "source": params.get("source") if r["kind"] == JobKind.TRANSFER.value else None,
        # the operator's own album title for the copies, as they typed it
        "into": params.get("into") if r["kind"] == JobKind.TRANSFER.value else None,
        "move": r["kind"] == JobKind.TRANSFER.value and params.get("mode") == "move",
        # rules that send items to the trash: writing needs the server's name typed
        "trash": r["kind"] == JobKind.REORGANIZE.value and bool(params.get("trash")),
        # a batch of tag new uploads (see autotag.py)
        "auto": r["kind"] == JobKind.TAG.value and bool(params.get("auto")),
        "id": r["id"],
        "kind": r["kind"],
        "instance": r["instance"],
        "mode": r["mode"],
        "state": r["state"],
        "reason": r["pause_reason"],
        "batch": r["batch"],
        "counts": json.loads(r["counters"] or "{}"),
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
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
            " GROUP BY pause_reason ORDER BY pause_reason"
        )
    ]
    for i in cfg.instances:
        at = autotag.load(conn, i.name)
        if at.get("on") and at.get("waiting"):
            waiting.append({"reason": f"autotag_{at['waiting']}", "instance": i.name, "servers": 1})
    parked = conn.execute("SELECT COUNT(*) FROM assets WHERE status = 'parked'").fetchone()[0]
    if parked:
        waiting.append({"reason": "parked_items", "items": parked})
    from ..server_settings import health

    hl = health(conn, cfg)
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
            " AND j.kind IN ('tag', 'reorganize', 'transfer', 'ocr', 'caption', 'speech')"
            " AND l.action NOT LIKE '%.create'"
        ).fetchone()[0],
    }
    return {
        "paused": ks.engaged(),
        "paused_by_you": by_you,
        "write_cap_per_minute": cfg.rails.writes_per_minute,
        "write_cap_per_run": cfg.rails.max_writes_per_run,
        "instances": [
            {
                "id": i.name,
                "url": i.url,  # the operator's own setting, for the "Open Immich" button
                "roles": [r.value for r in i.roles],
                "pinned": pinned.get(i.name, False),
                "source": "web" if i.from_web else "file",
                # ok, failing or unknown: from the worker's calls in the health window
                "health": hl.get(i.name, {}).get("state", "unknown"),
                "autotag": autotag.view(conn, cfg, i.name),  # tag new uploads
            }
            for i in cfg.instances
        ],
        "jobs": jobs,
        "waiting": waiting,
        "totals": totals,
    }


def jobs(conn: sqlite3.Connection, *, page: int = 0) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM jobs ORDER BY id DESC LIMIT ? OFFSET ?", (PAGE, page * PAGE)
    ).fetchall()
    return {"page": page, "jobs": [_job(r) for r in rows]}


def job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any]:
    return _job(job_row(conn, job_id))


def plan(conn: sqlite3.Connection, cfg: Config, job_id: int) -> dict[str, Any]:
    """A dry run's result, with the checks the web page shows before writing."""
    r = job_row(conn, job_id)
    j = _job(r)
    c = j["counts"]
    checks = [
        {
            "name": "same_tag",
            "state": "tripped" if r["pause_reason"] == "same_tag" else "ok",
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
        and r["kind"]
        in (
            JobKind.TAG.value,
            JobKind.REORGANIZE.value,
            JobKind.TRANSFER.value,
            JobKind.OCR.value,
            JobKind.CAPTION.value,
            JobKind.SPEECH.value,
        )
        and not (j["trash"] and not cfg.rules.allow_trash)
    )
    return {"job": j, "checks": checks, "can_write": writable}


def history(conn: sqlite3.Connection, *, page: int = 0, undone: bool | None = None) -> dict:
    """Changes by job and batch. Tag new uploads makes many small batches, so
    those are grouped by server and day (UTC), with the day's jobs listed."""
    sql = (
        "SELECT l.job_id, l.batch, j.kind, j.instance, j.params, j.mode, j.created_at,"
        " MIN(l.at) AS at, l.action, COUNT(*) AS n,"
        " SUM(l.undone_by IS NOT NULL) AS undone FROM ledger l JOIN jobs j ON j.id = l.job_id"
        " GROUP BY l.job_id, l.batch, l.action ORDER BY l.job_id DESC, l.batch DESC"
    )
    autos = {
        r["id"]
        for r in conn.execute(
            "SELECT id, params FROM jobs WHERE kind = ? AND mode = ? AND params LIKE '%\"auto\"%'",
            (JobKind.TAG.value, JobMode.LIVE.value),
        )
        if json.loads(r["params"] or "{}").get("auto")
    }
    groups: dict[tuple[object, ...], dict[str, Any]] = {}
    for row in conn.execute(sql):
        params = json.loads(row["params"] or "{}")
        auto = row["job_id"] in autos or (
            # an undo of tag new uploads batches is grouped the same way
            row["kind"] == JobKind.UNDO.value and params.get("target") in autos
        )
        day = row["created_at"][:10]
        key = (row["kind"], row["instance"], day) if auto else (row["job_id"], row["batch"])
        g = groups.setdefault(
            key,
            {
                "job": row["job_id"],
                "batch": row["batch"],
                "kind": row["kind"],
                "at": row["at"],
                "changes": {},
                "undone": 0,
                "total": 0,
                "undoable": 0,
            },
        )
        if auto:
            g.update(auto=True, day=day, instance=row["instance"])
            g.setdefault("jobs", [])
            if row["job_id"] not in g["jobs"]:
                g["jobs"].append(row["job_id"])
            g["at"] = min(g["at"], row["at"])
        g["changes"][row["action"]] = g["changes"].get(row["action"], 0) + row["n"]
        g["undone"] += row["undone"]
        g["total"] += row["n"]
        if not row["action"].endswith(".create"):  # made tags and albums are kept on undo
            g["undoable"] += row["n"]
    items = list(groups.values())
    if undone is not None:
        items = [g for g in items if (g["undoable"] > 0 and g["undone"] >= g["undoable"]) == undone]
    return {"page": page, "batches": items[page * PAGE : (page + 1) * PAGE]}


def models(conn: sqlite3.Connection, cfg: Config) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT name, version, status, test_result, styles, updated_at FROM models"
        " ORDER BY name, version"
    )
    out = []
    for r in rows:
        test = json.loads(r["test_result"]) if r["test_result"] else None
        styles = [x for x in (r["styles"] or "").split(",") if x]
        out.append(
            {
                "name": r["name"],
                "version": r["version"],
                "status": r["status"],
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
