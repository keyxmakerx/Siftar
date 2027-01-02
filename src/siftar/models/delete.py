"""Deleting a model version: its files go, what it saw of the library stays.

The fetcher is the only service that may write the model store, and it has no
database, so this takes three steps:

1. The web page's side (``delete``): dry run first, then the version's status
   becomes ``deleting`` (which also switches it off if it was on), with a ledger
   record, and a note ``requests/delete-<name>@<version>`` for the fetcher.
2. The fetcher (``take_deletes``) removes the files, the manifest and the
   receipt, and takes the note away last, so a stop half-way is done again.
3. The worker (``reap``) drops the row once the note is gone.

The scores stay on purpose. The child-safety check reads them for every model
that ever looked at an item (tagging/scores.py), so an item the model stopped
stays stopped; and a model that is added again needn't look at everything twice.

A deletion can't be undone, as the files are gone. A model from the catalogue
can be added again. Logs and reports hold counts, codes and model ids only.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .. import safelog
from ..config import Config
from ..db import tx
from ..jobs import JobKind, JobMode
from ..ledger import Action, Change, record
from ..safelog import Event, Level, Ref
from . import catalogue, switch
from . import store as mstore
from .store import ModelStatus, ModelStore
from .switch import Refusal, SwitchRefused
from .update import REQUEST_DIR, forget_removed, note_removed

MODEL_DELETE_ASKED = Event("models.delete_asked")
MODEL_DELETED = Event("models.deleted")
MODEL_DELETE_FAILED = Event("models.delete_failed", Level.WARNING)

DELETE_PREFIX = "delete-"
_KEY = re.compile(r"^([a-z][a-z0-9-]{0,31})@([0-9A-Za-z][0-9A-Za-z.+_-]{0,31})$")

# Jobs that may still hold a version that was switched off after they started:
# a switch only waits for scoring and tagging (switch.py).
_MAY_HOLD = (
    JobKind.OCR.value,
    JobKind.CAPTION.value,
    JobKind.SPEECH.value,
    JobKind.JUDGE.value,
    JobKind.LEARN.value,
    JobKind.CHECK.value,
    JobKind.PILES.value,
)
_IN_USE = (JobKind.SCORE.value, JobKind.TAG.value, *_MAY_HOLD)


def _note(root: Path, name: str, version: str) -> Path:
    return root / REQUEST_DIR / f"{DELETE_PREFIX}{name}@{version}"


def waiting(root: Path) -> set[tuple[str, str]]:
    """Versions the fetcher still has to remove."""
    out = set()
    for p in (root / REQUEST_DIR).glob(f"{DELETE_PREFIX}*"):
        k = _KEY.match(p.name[len(DELETE_PREFIX) :])
        if k:
            out.add((k[1], k[2]))
    return out


# -- the web page's side ------------------------------------------------------------


def _can_add_again(name: str) -> bool:
    from ..convert.service import recipe_for_model

    try:
        catalogue.get(name)
    except catalogue.NotInCatalogue:
        return recipe_for_model(name) is not None
    return True


def delete(
    conn: sqlite3.Connection, cfg: Config, name: str, version: str, *, live: bool, actor: str
) -> dict[str, Any]:
    """Delete one version. Dry run unless ``live``; live needs a recent dry run.

    Raises OSError if the note for the fetcher can't be left (nothing changes).
    """
    row = conn.execute(
        "SELECT status, files FROM models WHERE name = ? AND version = ?", (name, version)
    ).fetchone()
    if row is None or row["status"] == ModelStatus.DELETING.value:
        raise SwitchRefused(Refusal.DELETED)
    on = row["status"] == ModelStatus.ACTIVE.value
    # The dry run counts only for the state it showed: on or off.
    params: dict[str, str | int] = {"name": name, "version": version, "on": int(on)}
    counts = {
        "bytes": sum(int(f.get("bytes") or 0) for f in json.loads(row["files"])),
        "assets_scored": int(
            conn.execute(
                "SELECT COUNT(*) FROM scores WHERE model = ? AND model_version = ?",
                (name, version),
            ).fetchone()[0]
        ),
    }
    out: dict[str, Any] = {
        "name": name,
        "version": version,
        "on": on,
        "can_add_again": _can_add_again(name),
        "last_safety": on and switch.last_safety(conn, cfg, name, version),
        **counts,
    }
    if not live:
        with tx(conn):
            jid = switch.done_job(conn, JobKind.MODEL_DELETE, JobMode.DRY_RUN, params, counts)
            switch.audit(conn, actor, "models.delete.dry_run", jid)
        return {**out, "job": jid, "mode": "dry_run"}
    if not switch.recent_dry_run(conn, params, JobKind.MODEL_DELETE):
        raise SwitchRefused(Refusal.NO_DRY_RUN)
    with tx(conn):
        switch.rails(conn, cfg, kinds=_IN_USE if on else _MAY_HOLD)
        now = mstore.status(conn, name, version)
        if now is None or now is ModelStatus.DELETING:
            raise SwitchRefused(Refusal.DELETED)
        if (now is ModelStatus.ACTIVE) != on:
            raise SwitchRefused(Refusal.CHANGED)
        jid = switch.done_job(conn, JobKind.MODEL_DELETE, JobMode.LIVE, params, counts)
        mstore.mark_deleting_in_tx(conn, name, version)
        record(
            conn,
            jid,
            0,
            Change(
                instance=switch.LEDGER_INSTANCE,
                asset_id=None,
                action=Action.MODEL_DELETE,
                target=name,
                before=version,
                after=None,
            ),
        )
        switch.audit(conn, actor, "models.delete", jid)
        # Last, so that a folder that can't be written takes all of it back.
        note = _note(cfg.models.dir, name, version)
        note.parent.mkdir(parents=True, exist_ok=True)
        note.write_text("")
    safelog.emit(MODEL_DELETE_ASKED, model=Ref(name), job=Ref(f"job-{jid}"))
    return {**out, "job": jid, "mode": "live"}


# -- the fetcher's side (no database) -------------------------------------------------


def _remove_tree(folder: Path) -> None:
    if folder.is_symlink():
        folder.unlink()
    elif folder.exists():
        mstore.rmtree_read_only(folder)
    with contextlib.suppress(OSError):
        folder.parent.rmdir()  # the model's own folder, once its last version is gone


def take_deletes(store: ModelStore) -> int:
    """Remove the files of each version the page asked for. Returns how many.

    What can't be removed keeps its note and is tried again the next round.
    """
    from ..convert.service import recipe_for_model

    done = 0
    for name, version in sorted(waiting(store.root)):
        manifest = store.manifest_path(name, version)
        try:
            try:
                m = store.get_manifest(name, version)
            except (OSError, ValueError):
                m = None
            if m is not None and m.source.track is not None:
                # Else the next check for updates would fetch it right back.
                note_removed(store.root, m)
            _remove_tree(store.staging / name / version)
            _remove_tree(store.store / name / version)
            rec = recipe_for_model(name)
            if rec is not None and rec.version == version:
                (store.sources / rec.filename).unlink(missing_ok=True)
            (store.receipts / f"{name}@{version}.json").unlink(missing_ok=True)
            manifest.unlink(missing_ok=True)
            if not any(store.manifests.glob(f"{name}@*.toml")):
                forget_removed(store.root, name)
            catalogue.note_deleted(store.root, name, version)
            _note(store.root, name, version).unlink()
        except OSError:
            safelog.emit(MODEL_DELETE_FAILED, model=Ref(name))
            continue
        done += 1
        safelog.emit(MODEL_DELETED, model=Ref(name))
    return done


# -- the worker's side --------------------------------------------------------------


def gone(conn: sqlite3.Connection, root: Path) -> set[tuple[str, str]]:
    """Versions whose files are removed but whose row is still there: the worker
    drops it when it is next idle, which can take a while during a long job."""
    rows = conn.execute("SELECT name, version FROM models WHERE status = 'deleting'").fetchall()
    return {(r["name"], r["version"]) for r in rows} - waiting(root) if rows else set()


def reap(conn: sqlite3.Connection, root: Path) -> int:
    """Forget the versions the fetcher has removed. Runs before receipts are read,
    so one that was added again in the meantime starts afresh."""
    done = gone(conn, root)
    if not done:
        return 0
    with tx(conn):
        for name, version in done:
            conn.execute(
                "DELETE FROM models WHERE name = ? AND version = ? AND status = 'deleting'",
                (name, version),
            )
            conn.execute("DELETE FROM kv WHERE key = ?", (switch.compared_key(name, version),))
    return len(done)
