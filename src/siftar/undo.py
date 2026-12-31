"""Undo a live job: put back exactly what it changed, newest change first.

Works for tag, rule and transfer jobs. Items a rule or a move sent to the
trash are taken back out first; stacks Siftar made are taken apart, unless
the user changed them. Undoing a transfer moves Siftar's
copies to the target's trash (Immich keeps them there for a while), and takes
them out of the transfer's album first. A change is reversed only if nothing else
has touched the same thing since: a later job's change to the same tag,
album or field on the same asset is left alone and counted as a conflict,
and so is a field the user has changed by hand. Undo is a dry run unless it
is asked to go live.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from pathlib import Path

from .config import Config
from .db import tx
from .failures import ErrorCode, SiftarError
from .immich.client import AssetState, ImmichClient
from .instances import verify
from .jobs import JobKind, JobMode, JobResult, JobRunner, RunnerLimits, create_job, job_row
from .leave.guard import UNDO
from .ledger import Action, Change, Entry, entries, inverse, mark_undone, record
from .photos import marks as yours
from .rails import KillSwitch, WriteBudget, WriteLimits
from .safelog import Report
from .tagging import safety
from .tagging.scores import safety_flagged

UNDOABLE = {
    Action.TAG_ADD,
    Action.TAG_REMOVE,
    Action.AI_TAG_ADD,
    Action.AI_TAG_REMOVE,
    Action.YOU_TAG_ADD,
    Action.YOU_TAG_REMOVE,
    Action.ALBUM_ADD,
    Action.ALBUM_REMOVE,
    Action.ASSET_UPDATE,
    Action.ASSET_UPLOAD,
    Action.ASSET_RETIRE,
    Action.STACK_CREATE,
    Action.DESCRIBE,
    Action.ALBUM_MERGE_IN,
    Action.ALBUM_MERGE_OUT,
    Action.AI_ALBUM_ADD,
    Action.AI_ALBUM_REMOVE,
    Action.AI_OWN_TAG_ADD,
    Action.AI_OWN_TAG_REMOVE,
    Action.AI_OWN_ALBUM_ADD,
    Action.AI_OWN_ALBUM_REMOVE,
}
# Album-level changes (no asset): undone last, after the items.
ALBUM_LEVEL = {Action.ALBUM_RENAME, Action.ALBUM_ADOPT, Action.AI_OWN_ALBUM_RENAME}
_ALBUM_KEY = "~albums"  # where the run meets the album-level changes
_FAMILY = {
    Action.TAG_ADD: "tag",
    Action.TAG_REMOVE: "tag",
    Action.AI_TAG_ADD: "tag",
    Action.AI_TAG_REMOVE: "tag",
    Action.YOU_TAG_ADD: "tag",
    Action.YOU_TAG_REMOVE: "tag",
    Action.ALBUM_ADD: "album",
    Action.ALBUM_REMOVE: "album",
    Action.ASSET_UPDATE: "field",
    Action.ASSET_UPLOAD: "copy",
    Action.ASSET_RETIRE: "retire",
    Action.STACK_CREATE: "stack",
    Action.ALBUM_MERGE_IN: "album",
    Action.ALBUM_MERGE_OUT: "album",
    Action.AI_ALBUM_ADD: "album",
    Action.AI_ALBUM_REMOVE: "album",
    Action.AI_OWN_TAG_ADD: "tag",
    Action.AI_OWN_TAG_REMOVE: "tag",
    Action.AI_OWN_ALBUM_ADD: "album",
    Action.AI_OWN_ALBUM_REMOVE: "album",
    Action.DESCRIBE: "describe",
}

_TAG_ON = {Action.TAG_ADD, Action.AI_TAG_ADD}
_PLAN_TAGS = {Action.TAG_ADD, Action.TAG_REMOVE, Action.AI_TAG_ADD, Action.AI_TAG_REMOVE}
ONLY = "only"  # in an undo's params: the ledger entries it is for
_ALBUM_IN = {
    Action.ALBUM_ADD,
    Action.ALBUM_MERGE_IN,
    Action.AI_ALBUM_ADD,
    Action.AI_OWN_ALBUM_ADD,
}
_OWN_ON = {Action.AI_OWN_TAG_ADD, Action.AI_OWN_ALBUM_ADD}

UNDO_KINDS = {
    JobKind.TAG.value,
    JobKind.REORGANIZE.value,
    JobKind.TRANSFER.value,
    JobKind.OCR.value,
    JobKind.CAPTION.value,
    JobKind.SPEECH.value,
    JobKind.AI_CHANGE.value,
    JobKind.JUDGE.value,
    JobKind.FIX.value,
}


class CannotUndo(SiftarError):
    code = ErrorCode.INVARIANT


def _later_touch(conn: sqlite3.Connection, e: Entry) -> bool:
    # The operator's corrections and everything else don't count for each other:
    # what a correction says holds either way (photos/marks.py).
    mine = e.action in yours.ACTIONS
    acts = [
        a.value
        for a, f in _FAMILY.items()
        if f == _FAMILY[e.action] and (a in yours.ACTIONS) == mine
    ]
    by_undo = " AND job_id NOT IN (SELECT id FROM jobs WHERE kind = 'undo')" if mine else ""
    marks = ",".join("?" * len(acts))
    row = conn.execute(
        "SELECT 1 FROM ledger WHERE instance = ? AND asset_id = ? AND target = ? AND id > ?"  # noqa: S608
        f" AND undone_by IS NULL AND job_id != ? AND action IN ({marks}){by_undo} LIMIT 1",
        (e.instance, e.asset_id, e.target, e.id, e.job_id, *acts),
    ).fetchone()
    return row is not None


def _stopped(conn: sqlite3.Connection, instance: str, asset_id: str) -> bool:
    return safety.held(conn, instance, asset_id) or safety_flagged(conn, instance, asset_id)


def _originals(conn: sqlite3.Connection, instance: str) -> dict[str, list[tuple[str, str]]]:
    """Copy -> what it is a copy of. An original that is stopped stops its copies too."""
    out: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for r in conn.execute(
        "SELECT DISTINCT target_asset, source_instance, source_asset FROM transfers"
        " WHERE target_instance = ? AND target_asset IS NOT NULL",
        (instance,),
    ):
        out[r["target_asset"]].append((r["source_instance"], r["source_asset"]))
    return out


def _field_value(st: AssetState, field: str) -> object:
    return {"favorite": st.favorite, "visibility": st.visibility, "rating": st.rating}[field]


def _rehold(conn: sqlite3.Connection, e: Entry, job_id: int) -> None:
    """Keep the holds table in step after a field change is undone."""
    field = e.target or ""
    row = conn.execute(
        "SELECT original FROM holds WHERE instance = ? AND asset_id = ? AND field = ?",
        (e.instance, e.asset_id, field),
    ).fetchone()
    if row is not None:
        if json.loads(row["original"]) == e.before:
            conn.execute(
                "DELETE FROM holds WHERE instance = ? AND asset_id = ? AND field = ?",
                (e.instance, e.asset_id, field),
            )
        else:
            conn.execute(
                "UPDATE holds SET value = ? WHERE instance = ? AND asset_id = ? AND field = ?",
                (json.dumps(e.before), e.instance, e.asset_id, field),
            )
    else:
        # Undoing a release: Siftar holds the field again.
        conn.execute(
            "INSERT INTO holds(instance, asset_id, field, original, value, job_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (e.instance, e.asset_id, field, json.dumps(e.after), json.dumps(e.before), job_id),
        )


def run_undo(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    target_job: int,
    *,
    live: bool = False,
    job_id: int | None = None,
    others: dict[str, ImmichClient] | None = None,
    only: frozenset[int] | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    """Undo ``target_job``. ``others`` holds clients for other instances a job
    touched: a move's source, where its originals are restored. ``only``: just
    these entries of its record, for one correction on the Photos page."""
    clients = {instance: client, **(others or {})}
    try:
        row = job_row(conn, target_job)
    except KeyError:
        raise CannotUndo() from None
    if (
        row["kind"] not in UNDO_KINDS
        or row["mode"] != JobMode.LIVE.value
        or row["instance"] != instance
    ):
        raise CannotUndo()

    todo = [e for e in entries(conn, target_job) if e.action in UNDOABLE and e.asset_id]
    if only is not None:
        todo = [e for e in todo if e.id in only and e.action in yours.ACTIONS]
    if any(e.instance not in clients for e in todo):
        raise CannotUndo()
    by_asset: dict[str, list[Entry]] = defaultdict(list)
    for e in todo:
        by_asset[e.asset_id or ""].append(e)
    # Moved originals come back first, so nothing sits only in a trash.
    order = sorted(
        by_asset, key=lambda a: (all(e.action is not Action.ASSET_RETIRE for e in by_asset[a]), a)
    )
    album_level = [
        e for e in entries(conn, target_job) if e.action in ALBUM_LEVEL and not e.asset_id
    ]
    if only is not None:
        album_level = []
    if album_level:
        order.append(_ALBUM_KEY)

    if job_id is None:
        job_id = create_job(
            conn,
            JobKind.UNDO,
            JobMode.LIVE if live else JobMode.DRY_RUN,
            instance=instance,
            params={
                "target": target_job,
                **({ONLY: ",".join(map(str, sorted(only)))} if only is not None else {}),
            },
        )
    kwargs = {}
    if sleep is not None:
        kwargs["sleep"] = sleep
    if clock is not None:
        kwargs["clock"] = clock
    there: dict[str, set[str]] = {}  # the operator's own tags and albums, read once a batch

    def before_batch() -> None:
        for n, c in sorted(clients.items()):
            verify(conn, n, c)
        there.clear()

    def gone(c: Change) -> bool:
        """Whether an own tag or album to put an item back in was deleted since.
        Immich doesn't always say so when asked to add to it."""
        family = _FAMILY[c.action]
        if family not in there:
            there[family] = set(
                client.tags_matching(lambda _: True).values()
                if family == "tag"
                else client.albums_of_user(client.identity().key_owner)
            )
        return c.target not in there[family]

    runner = JobRunner(
        conn,
        job_id,
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
        breaker=client.breaker,
        limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
        before_batch=before_batch,
        probe=client.ping,
        **kwargs,
    )
    budget = WriteBudget(
        WriteLimits(
            per_minute=cfg.rails.writes_per_minute,
            per_run=cfg.rails.max_writes_per_run,
            tags_per_asset=cfg.rails.max_tags_per_asset,
        ),
        **kwargs,
    )
    if live and row["kind"] == JobKind.TAG.value:
        from .tagging.settle import unsettle

        with tx(conn):
            unsettle(conn, instance)
    originals = _originals(conn, instance) if row["kind"] == JobKind.TRANSFER.value else {}
    rep = runner.report
    size = cfg.siftar.batch_size

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        start = int(cursor or 0)
        ids = order[start : start + size]
        nxt = str(start + size) if start + size < len(order) else None
        return ids, nxt

    def count(c: Change) -> None:
        rep.add(
            {
                Action.TAG_ADD: "tags_added",
                Action.TAG_REMOVE: "tags_removed",
                Action.AI_TAG_ADD: "tags_added",
                Action.AI_TAG_REMOVE: "tags_removed",
                Action.YOU_TAG_ADD: "tags_added",
                Action.YOU_TAG_REMOVE: "tags_removed",
                Action.ALBUM_ADD: "album_adds",
                Action.ALBUM_REMOVE: "album_removes",
                Action.ASSET_UPDATE: "fields_set",
                Action.ASSET_TRASH: "copies_trashed",
                Action.ASSET_RESTORE: "originals_restored",
                Action.STACK_DELETE: "stacks_taken_apart",
                Action.DESCRIBE: "blocks_removed",
                Action.ALBUM_MERGE_IN: "album_adds",
                Action.ALBUM_MERGE_OUT: "album_removes",
                Action.AI_ALBUM_ADD: "album_adds",
                Action.AI_ALBUM_REMOVE: "album_removes",
                Action.AI_OWN_TAG_ADD: "tags_added",
                Action.AI_OWN_TAG_REMOVE: "tags_removed",
                Action.AI_OWN_ALBUM_ADD: "album_adds",
                Action.AI_OWN_ALBUM_REMOVE: "album_removes",
            }[c.action]
        )

    def prefix() -> str:
        from .rules.model import load_rules

        try:
            return load_rules(cfg.rules.file).album_prefix
        except (OSError, ValueError):
            return "Siftar: "

    def albums_work(batch: int) -> None:
        """Renames back, adoptions let go. Newest first; only what is still so."""
        for e in sorted(album_level, key=lambda x: x.id, reverse=True):
            if conn.execute("SELECT undone_by FROM ledger WHERE id = ?", (e.id,)).fetchone()[0]:
                continue
            aid = e.target or ""
            if e.action is Action.AI_OWN_ALBUM_RENAME:
                if aid not in client.album_ids_named(str(e.after)):
                    rep.add("undo_conflicts")  # renamed again, or gone
                    continue
                if live:
                    with tx(conn):
                        client.rename_album(aid, str(e.before))
                        back = Change(e.instance, None, e.action, aid, e.after, e.before)
                        record(conn, job_id, batch, back)
                        mark_undone(conn, e.id, job_id)
                rep.add("albums_renamed")
                continue
            if e.action is Action.ALBUM_RENAME:
                row = conn.execute(
                    "SELECT 1 FROM album_ids WHERE instance = ? AND value = ? AND album_id = ?",
                    (e.instance, e.after, aid),
                ).fetchone()
                taken = conn.execute(
                    "SELECT 1 FROM album_ids WHERE instance = ? AND value = ?",
                    (e.instance, e.before),
                ).fetchone()
                if row is None or taken is not None:
                    rep.add("undo_conflicts")  # renamed again, or the old name is in use
                    continue
                if not live:
                    rep.add("albums_renamed")
                    continue
                with tx(conn):
                    client.rename_album(aid, prefix() + str(e.before))
                    conn.execute(
                        "UPDATE album_ids SET value = ? WHERE instance = ? AND album_id = ?",
                        (e.before, e.instance, aid),
                    )
                    record(
                        conn,
                        job_id,
                        batch,
                        Change(
                            e.instance,
                            None,
                            Action.ALBUM_RENAME,
                            aid,
                            before=e.after,
                            after=e.before,
                        ),
                    )
                    mark_undone(conn, e.id, job_id)
                rep.add("albums_renamed")
                continue
            # Adoption: only once nothing Siftar did in that album is left.
            last: dict[str, str] = {}
            for r in conn.execute(
                "SELECT asset_id, action FROM ledger WHERE instance = ? AND target = ?"
                " AND asset_id IS NOT NULL AND undone_by IS NULL ORDER BY id",
                (e.instance, aid),
            ):
                if _FAMILY.get(Action(r["action"])) == "album":
                    last[r["asset_id"]] = r["action"]
            if any(a in _ALBUM_IN for a in last.values()):
                rep.add("adopt_in_use")
                continue
            if not live:
                rep.add("albums_let_go")
                continue
            with tx(conn):
                conn.execute(
                    "DELETE FROM owned WHERE instance = ? AND kind = 'album' AND object_id = ?"
                    " AND adopted = 1",
                    (e.instance, aid),
                )
                conn.execute(
                    "DELETE FROM album_ids WHERE instance = ? AND album_id = ?", (e.instance, aid)
                )
                record(
                    conn,
                    job_id,
                    batch,
                    Change(e.instance, None, Action.ALBUM_ADOPT, aid, before=True, after=False),
                )
                mark_undone(conn, e.id, job_id)
            rep.add("albums_let_go")

    def work(asset_id: str, batch: int) -> None:
        if asset_id == _ALBUM_KEY:
            albums_work(batch)
            return
        # Entries already undone by an earlier, interrupted run of this undo are gone.
        pending = [
            (e, c)
            for e, c in inverse(by_asset[asset_id])
            if conn.execute("SELECT undone_by FROM ledger WHERE id = ?", (e.id,)).fetchone()[0]
            is None
        ]
        ready: list[tuple[Entry, Change]] = []
        settled: list[Entry] = []
        # Stopped by the child-safety check, as of now: held, or flagged by what
        # any model has said since. Nothing Siftar or an AI app put on comes back.
        kept_off = _stopped(conn, instance, asset_id) or any(
            _stopped(conn, *o) for o in originals.get(asset_id, ())
        )
        gone_ids = [e.id for e, _ in pending]
        you = set().union(*yours.of(conn, instance, asset_id, without=gone_ids))
        back = yours.tags_without(conn, instance, asset_id, gone_ids)
        for e, c in pending:
            if _later_touch(conn, e):
                rep.add("undo_conflicts")
            elif e.action in yours.ACTIONS:
                # Back to what the rest of the record says, not to the opposite.
                if kept_off and e.action is Action.YOU_TAG_REMOVE:
                    rep.add("tags_kept_off_for_safety")
                else:
                    ready.append((e, c))
            elif e.action in _PLAN_TAGS and e.target in you:
                # They corrected this tag since: it stays as they set it.
                settled.append(e)
                rep.add("tags_left_to_you")
            elif kept_off and c.action in _TAG_ON:
                # Siftar's tags stay off.
                rep.add("tags_kept_off_for_safety")
            elif kept_off and c.action in _OWN_ON and row["kind"] != JobKind.AI_CHANGE.value:
                # An app had put it on and the safety check took it off. (What an
                # app took off was the operator's own, and does come back.)
                rep.add("own_kept_off_for_safety")
            elif kept_off and c.action in {Action.ALBUM_ADD, Action.AI_ALBUM_ADD}:
                rep.add("albums_kept_out_for_safety")  # likewise, a place in an album
            elif c.action in _OWN_ON and c.after and gone(c):
                # Nothing to put back; the rest of the item still is.
                tag = c.action is Action.AI_OWN_TAG_ADD
                rep.add("own_tags_gone" if tag else "own_albums_gone")
            elif c.action is Action.DESCRIBE and c.before is None:
                # Siftar removed a block; its text was never kept, so it can't come back.
                rep.add("blocks_not_restorable")
            else:
                ready.append((e, c))
        if live and settled:
            with tx(conn):
                for e in settled:
                    mark_undone(conn, e.id, job_id)
        # A correction that changed nothing, or whose tag is no longer anyone's
        # either way, is only forgotten.
        same = {
            e.id
            for e, _ in ready
            if e.action in yours.ACTIONS
            and (
                e.before == e.after
                or ((e.target or "") in back) == (e.action is Action.YOU_TAG_ADD)
            )
        }
        if live and same:
            with tx(conn):
                for i in same:
                    mark_undone(conn, i, job_id)
        rep.add("already_right", len(same))
        ready = [(e, c) for e, c in ready if e.id not in same]
        if not ready:
            rep.add("assets_unchanged")
            return
        rep.add("assets_changed")
        if not live:
            for _, c in ready:
                count(c)
            return
        budget.acquire()
        tags: set[str] | None = None
        albums: set[str] | None = None
        state: AssetState | None = None
        for e, c in ready:
            target = c.target or ""
            if c.action is Action.ASSET_RESTORE:
                src = clients[e.instance]
                with tx(conn):
                    if src.asset(asset_id).isTrashed:
                        src.restore([asset_id])
                        record(conn, job_id, batch, c)
                        count(c)
                    else:
                        rep.add("already_right")
                    mark_undone(conn, e.id, job_id)
                continue
            if c.action is Action.STACK_DELETE:
                # Only a stack still as Siftar made it; one you changed stays.
                with tx(conn):
                    now = client.stack_assets(target)
                    if now is None:
                        rep.add("already_right")
                    elif now != set(e.after or []):
                        rep.add("stacks_changed_by_you")
                        continue
                    else:
                        client.delete_stack(target)
                        record(conn, job_id, batch, c)
                        count(c)
                    mark_undone(conn, e.id, job_id)
                continue
            if c.action is Action.DESCRIBE:
                _undo_block(conn, client, e, c, job_id, batch, rep)
                continue
            with tx(conn):
                if _FAMILY.get(c.action) == "tag":
                    if tags is None:
                        tags = client.asset_tags(asset_id)[1]
                    want_on = c.action in {
                        *_TAG_ON,
                        Action.AI_OWN_TAG_ADD,
                        Action.YOU_TAG_ADD,
                    } and bool(c.after)
                    if want_on != (target in tags):
                        if want_on:
                            client.add_tags(asset_id, [target])
                        else:
                            client.remove_tag(asset_id, target)
                        record(conn, job_id, batch, c)
                        count(c)
                    else:
                        rep.add("already_right")
                elif _FAMILY.get(c.action) == "album":
                    if albums is None:
                        albums = client.album_ids(asset_id)
                    want_in = c.action in _ALBUM_IN and bool(c.after)
                    if want_in != (target in albums):
                        if want_in:
                            client.add_to_album(target, asset_id)
                        else:
                            client.remove_from_album(target, asset_id)
                        record(conn, job_id, batch, c)
                        count(c)
                    else:
                        rep.add("already_right")
                elif c.action is Action.ASSET_TRASH:
                    # A copy Siftar uploaded: into the target's trash, not deleted.
                    if not client.asset(asset_id).isTrashed:
                        client.trash([asset_id])
                        record(conn, job_id, batch, c)
                        count(c)
                    else:
                        rep.add("already_right")
                else:
                    if state is None:
                        state = client.asset_state(asset_id)
                    from .rules.model import FIELDS

                    if _field_value(state, target) != e.after:
                        # The user changed it since; leave their value.
                        rep.add("undo_conflicts")
                        continue
                    client.update_asset(asset_id, **{FIELDS[target]: e.before})
                    record(conn, job_id, batch, c)
                    _rehold(conn, e, job_id)
                    count(c)
                mark_undone(conn, e.id, job_id)

    # Undo works on items that are left alone too: it only takes back what Siftar did.
    before = {n: c.guard for n, c in clients.items()}
    try:
        for c in clients.values():
            c.guard = UNDO
        return job_id, runner.run(fetch, work, remaining=lambda c: max(0, len(order) - int(c or 0)))
    finally:
        for n, c in clients.items():
            c.guard = before[n]


def _undo_block(
    conn: sqlite3.Connection,
    client: ImmichClient,
    e: Entry,
    c: Change,
    job_id: int,
    batch: int,
    rep: Report,
) -> None:
    """Take Siftar's block back off, if it is still exactly as Siftar wrote it."""
    from .describe import blocks, state
    from .describe.blocks import Kind

    kind = Kind(e.target or "")
    key = state.key(conn)
    asset_id = e.asset_id or ""
    desc = client.description(asset_id)
    mine = [f for f in blocks.find(desc, kind) if blocks.mac(key, kind, f.body) == e.after]
    if not mine:
        # Changed or removed since: theirs now, left alone.
        rep.add("undo_conflicts")
        return
    with tx(conn):
        client.set_description(asset_id, blocks.remove(desc, mine[0]))
        record(conn, job_id, batch, Change(c.instance, asset_id, c.action, c.target, e.after, None))
        st = state.get(conn, e.instance, asset_id, kind)
        state.put(
            conn,
            e.instance,
            asset_id,
            kind,
            mac=None,
            model=None,
            job_id=job_id,
            released=st.released,
        )
        mark_undone(conn, e.id, job_id)
    rep.add("blocks_removed")
