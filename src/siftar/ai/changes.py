"""Changes an AI app asks for: tags on items, merged tags, albums.

An app never sees an item. It names tags ("everything with Scene/Beach but not
Weather/Snow") and what should happen to the items that match. Every change
goes the same way:

1. ``propose`` checks it. A name that is hidden, reserved, unsafe or not one
   the app can see gets one and the same answer, whichever it was.
2. The worker does a practice run: it picks the items, counts, and keeps
   exactly those ids. Nothing is written.
3. With "Ask me" the operator sees the change and the count, and says yes or
   no. "Allowed" goes on alone, unless the change is large.
4. The real run checks everything again: AI access is on, the app is still
   connected and not denied, the yes is not too old, and no name in the change
   has been hidden since (looked up again before every batch). Then, item by item, that
   it is still one the change is about, still cleared by the child-safety
   check, and not carrying a hidden tag. It can't reach an item the practice
   run didn't count.

Putting items in an album that other people can see shows them those pictures.
So that always waits for a yes, whatever the permission says, and the run
stops if the album is shared more widely than when it was counted. An album
whose sharing can't be read counts as shared.

Items are left out, and only counted, if they carry a hidden tag or the
child-safety check hasn't cleared them. Writes go through the ledger with
their own actions (see ``marks``), within the write limits, and History can
undo them. Merging tags writes nothing itself: it saves the merge like the tag
map does (tagging/layer.py) and queues the usual dry run, which the operator
writes for real.

An app can't touch tags the operator put on items or items the operator put
in albums: only what Siftar or an AI app put there comes off. The exception is
an app the operator opened their own tags and albums to (see ``own``). A change
that names one of those always waits for a yes. Immich alone knows who has an
own tag, so the items are looked up there when the practice run starts, and
each one is checked again right before its write.
"""

from __future__ import annotations

import datetime as _dt
import enum
import json
import re
import sqlite3
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..check import gate
from ..config import Config
from ..db import tx, utcnow
from ..failures import ErrorCode, SiftarError
from ..immich.client import ImmichClient, Sharing
from ..instances import verify
from ..inventory import seen_since
from ..jobs import (
    JobKind,
    JobMode,
    JobResult,
    JobRunner,
    JobState,
    RunnerLimits,
    create_job,
    job_row,
)
from ..learned import LEARNED_FAMILY
from ..leave import guard as leave_guard
from ..ledger import Action, Change, record
from ..photos import marks as yours
from ..rails import KillSwitch, PauseReason, RailTripped, WriteBudget, WriteLimits
from ..rules import albums as album_steps
from ..rules.job import LARGE_MIN_ASSETS
from ..rules.model import Rules, load_rules
from ..tagging import layer as tag_layer
from ..tagging import registry
from ..tagging.job import model_versions
from ..tagging.safety import text_flagged
from ..tagging.vocab import load_mapping
from . import marks, names, own, store
from .counts import hidden_items
from .hidden import Hidden, fold
from .permissions import Permission, Setting, read
from .store import AiRefused, Connection, plain

MAX_OPEN = 5  # per connection, waiting for a practice run or an answer
MAX_NAMES = 20  # tags in one list
WAIT_FOR = _dt.timedelta(days=7)  # for an answer
YES_FOR = _dt.timedelta(hours=24)  # from the answer to the start of the real run
NO_FOR = _dt.timedelta(hours=24)  # the same change again is refused meanwhile

_SEG = r"[A-Za-z0-9][A-Za-z0-9 _.+'()&:-]{0,63}"
_TAG = re.compile(rf"{_SEG}(/{_SEG}){{1,3}}")
_TITLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _.,+'()&:!-]{0,63}")
_ALBUM = "~album"  # where a run meets a change to an album itself


class State(enum.StrEnum):
    COUNTING = "counting"  # the practice run is waiting or running
    WAITING = "waiting"  # for the operator's answer
    WRITING = "writing"  # the real run is waiting, running or paused
    DONE = "done"
    NOTHING = "nothing"  # no item to change
    DENIED = "denied"
    STOPPED = "stopped"  # a job stopped or failed, or the yes was no longer good
    EXPIRED = "expired"
    UNDONE = "undone"  # a merge that was taken back


OPEN = (State.COUNTING, State.WAITING, State.WRITING)


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.UTC)


def _iso(t: _dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


def _no_name() -> AiRefused:
    """One answer for hidden, unknown, reserved and unsafe names alike."""
    return AiRefused("name_not_available")


# -- checking a change ---------------------------------------------------------------


def _rules(cfg: Config) -> Rules:
    try:
        return load_rules(cfg.rules.file)
    except (OSError, ValueError):
        return Rules()


def _tag(raw: object, seen: Mapping[str, str], cfg: Config, h: Hidden, *, new: bool) -> str:
    """The full path of a tag the app may name. ``new``: it needn't exist yet."""
    if not isinstance(raw, str):
        raise _no_name()
    parent = cfg.siftar.parent_tag
    key = fold(raw)
    for form in (key, f"{fold(parent)}/{key}"):
        if form in seen:
            return seen[form]
    if not new:
        raise _no_name()
    text = plain(raw, 300)
    if text.casefold().startswith(parent.casefold() + "/"):
        text = text[len(parent) + 1 :]
    if (
        not _TAG.fullmatch(text)
        or fold(text.split("/", 1)[0]) == fold(LEARNED_FAMILY)
        or text_flagged(text)
        or h.name(text)
        or h.name(f"{parent}/{text}")
    ):
        raise _no_name()
    return f"{parent}/{text}"


def _tags(raw: object, *args: Any, need: bool, new: bool = False) -> list[str]:
    if raw is None:
        raw = []
    if not isinstance(raw, list) or len(raw) > MAX_NAMES or (need and not raw):
        raise AiRefused("invalid")
    return sorted({_tag(t, *args, new=new) for t in raw})


def _album(
    raw: object, conn: sqlite3.Connection, cfg: Config, instance: str, mine: own.Own
) -> tuple[str, dict[str, str]]:
    """The title of an album the app may name, and its id if it's the operator's."""
    if isinstance(raw, str):
        key = plain(raw, 200).casefold()
        prefix = _rules(cfg).album_prefix.casefold()
        for title in names.albums(conn, cfg, instance):
            if key in (title.casefold(), prefix + title.casefold()):
                return title, {}
        for title, aid in mine.albums.items():
            if fold(raw) == fold(title):
                return title, {"own_album": aid}
    raise _no_name()


def _new_album(raw: object, conn: sqlite3.Connection, cfg: Config, c: Connection, h: Hidden) -> str:
    title = plain(raw, 200)
    prefix = _rules(cfg).album_prefix
    if prefix and title.casefold().startswith(prefix.casefold()):
        title = title[len(prefix) :]
    if (
        not _TITLE.fullmatch(title)
        or text_flagged(title)
        or h.in_title(title)
        or album_steps.find(album_steps.cached(conn, c.instance), title) is not None
        or title.casefold() in _rule_titles(cfg)
    ):
        raise _no_name()
    return title


def _rule_titles(cfg: Config) -> set[str]:
    """Every album name the operator's rules mention, on or off."""
    r = _rules(cfg)
    out = {x.then.album for x in r.rules}
    for a in r.albums:
        out |= {a.rename, a.to, a.into, a.name, *(a.merge or [])}
    if r.duplicates is not None:
        out.add(r.duplicates.album)
    return {t.casefold() for t in out if t}


def _checked(
    conn: sqlite3.Connection,
    cfg: Config,
    c: Connection,
    p: Permission,
    raw: Mapping[str, Any],
    mine: own.Own,
) -> dict[str, Any]:
    """The change with every name resolved, or AiRefused."""
    h = names.filters(conn, cfg)
    seen = {fold(t): t for t in names.tags(conn, cfg, c.instance)}
    at = (seen, cfg, h)
    if p is Permission.MERGE_TAGS:
        tags = _tags(raw.get("tags"), *at, need=True)
        into = _tag(raw.get("into"), *at, new=True)
        if into in tags:
            raise AiRefused("invalid")
        return {"op": "merge", "tags": tags, "into": into}
    if p is Permission.EDIT_ALBUMS:
        to = _new_album(raw.get("to"), conn, cfg, c, h)
        if raw.get("album") is None:
            return {"op": "album_new", "to": to}
        album, theirs = _album(raw["album"], conn, cfg, c.instance, mine)
        if not theirs and album.casefold() in _rule_titles(cfg):
            # The rule would make an album with the old name again.
            raise AiRefused("album_used_by_rule")
        return _untaught(
            conn, c.instance, {"op": "album_rename", "album": album, "to": to, **theirs}
        )
    # An app may leave the parent off Siftar's tags. Where the operator has a tag
    # of that very name, it means theirs, and Siftar's needs its full name.
    at = ({**{fold(t): t for t in mine.tags}, **seen}, cfg, h)

    def with_ids(body: dict[str, Any]) -> dict[str, Any]:
        used = {t for k in ("with", "without", "add", "remove") for t in body.get(k, ())}
        ids = {t: mine.tags[t] for t in sorted(used) if t in mine.tags}
        return _untaught(conn, c.instance, body | ({"own_tags": ids} if ids else {}))

    out: dict[str, Any] = {
        "with": _tags(raw.get("with"), *at, need=True),
        "without": _tags(raw.get("without"), *at, need=False),
    }
    if set(out["with"]) & set(out["without"]):
        raise AiRefused("invalid")
    if p is Permission.TAG_ITEMS:
        out |= {
            "op": "tags",
            "add": _tags(raw.get("add"), *at, need=False, new=True),
            "remove": _tags(raw.get("remove"), *at, need=False),
        }
        if not (out["add"] or out["remove"]) or set(out["add"]) & set(out["remove"]):
            raise AiRefused("invalid")
        return with_ids(out)
    if raw.get("do") not in ("add", "remove"):
        raise AiRefused("invalid")
    album, theirs = _album(raw.get("album"), conn, cfg, c.instance, mine)
    return with_ids(out | {"op": "album_items", "album": album, "do": raw["do"], **theirs})


def _untaught(conn: sqlite3.Connection, instance: str, body: dict[str, Any]) -> dict[str, Any]:
    if _teaches(conn, instance, body):
        raise AiRefused("used_as_examples")
    return body


def _teaches(conn: sqlite3.Connection, instance: str, body: Mapping[str, Any]) -> bool:
    """Whether it changes something a learned tag has as its examples."""
    ids = body.get("own_tags") or {}
    changed = [t for k in ("add", "remove") for t in body.get(k, ()) if t in ids]
    return any(own.taught(conn, instance, "tag", t, ids[t]) for t in changed) or (
        "own_album" in body
        and own.taught(conn, instance, "album", body["album"], body["own_album"])
    )


# -- asking --------------------------------------------------------------------------


def _names_ok(conn: sqlite3.Connection, cfg: Config, body: Mapping[str, Any]) -> bool:
    """Whether every name in a checked change may still be used: a tag may
    have been hidden since the app asked."""
    h = names.filters(conn, cfg)
    tags = [t for k in ("with", "without", "add", "remove", "tags") for t in body.get(k, ())]
    titles = [body[k] for k in ("album", "to") if k in body]
    if "into" in body:
        tags.append(body["into"])
    if any(h.name(t) or text_flagged(t) for t in tags):
        return False
    ok = names.album_filter(conn, cfg) if titles else None
    return ok is None or all(ok(t) for t in titles)


def propose(
    conn: sqlite3.Connection,
    cfg: Config,
    c: Connection,
    p: Permission,
    raw: Mapping[str, Any],
    reason: object,
    mine: own.Own | None = None,
) -> sqlite3.Row:
    """Check a change and set it going. The same change again returns the one
    already there. The endpoint has checked that ``p`` isn't denied. ``mine``: the
    operator's own tags and albums, if this app may name them now."""
    if c.permissions.get(p, Setting.DENIED) is Setting.DENIED:
        raise AiRefused("denied")
    body = json.dumps(_checked(conn, cfg, c, p, raw, mine or own.Own()), sort_keys=True)
    old = conn.execute(
        "SELECT id FROM ai_changes WHERE conn_id = ? AND body = ? ORDER BY id DESC LIMIT 1",
        (c.id, body),
    ).fetchone()
    if old is not None:
        r = row(conn, int(old["id"]))
        if state(conn, r) in OPEN:
            return r
        if r["state"] == State.DENIED.value and r["expires_at"] > _iso(_now()):
            return r
    open_ = sum(
        1
        for r in conn.execute("SELECT * FROM ai_changes WHERE conn_id = ?", (c.id,)).fetchall()
        if state(conn, r) in OPEN
    )
    if open_ >= MAX_OPEN:
        raise AiRefused("too_many_requests")
    merge = p is Permission.MERGE_TAGS
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO ai_changes(conn_id, permission, body, reason, state, at, expires_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                c.id,
                p.value,
                body,
                plain(reason, store.REASON_MAX),
                (State.WAITING if merge else State.COUNTING).value,
                utcnow(),
                _iso(_now() + WAIT_FOR),
            ),
        )
    cid = int(cur.lastrowid or 0)
    if merge:
        # Nothing to count yet: saving it queues the dry run that counts.
        if c.permissions[p] is Setting.ALLOWED and not _apart(conn, cfg, json.loads(body)):
            _merge(conn, cfg, row(conn, cid))
        return row(conn, cid)
    job = create_job(
        conn, JobKind.AI_CHANGE, JobMode.DRY_RUN, instance=c.instance, params={"change": cid}
    )
    _set(conn, cid, dry_job=job)
    return row(conn, cid)


def row(conn: sqlite3.Connection, cid: int) -> sqlite3.Row:
    r = conn.execute(
        "SELECT x.*, c.name, c.instance, c.permissions, c.revoked_at FROM ai_changes x"
        " JOIN ai_connections c ON c.id = x.conn_id WHERE x.id = ?",
        (cid,),
    ).fetchone()
    if r is None:
        raise KeyError("change")
    return r


def _set(conn: sqlite3.Connection, cid: int, **values: Any) -> None:
    sets = ", ".join(f"{k} = ?" for k in values)  # names from this module only
    with tx(conn):
        conn.execute(f"UPDATE ai_changes SET {sets} WHERE id = ?", (*values.values(), cid))  # noqa: S608


def state(conn: sqlite3.Connection, r: sqlite3.Row) -> State:
    """Where a change stands, with what became of its job."""
    s = State(r["state"])
    if s is State.WAITING and r["expires_at"] <= _iso(_now()):
        return State.EXPIRED
    job = {State.COUNTING: r["dry_job"], State.WRITING: r["live_job"]}.get(s)
    if job is not None and job_row(conn, job)["state"] == JobState.FAILED.value:
        return State.STOPPED
    if s is State.DONE and r["save_id"] is not None:
        save = conn.execute(
            "SELECT undone_by FROM mapping_saves WHERE id = ?", (r["save_id"],)
        ).fetchone()
        if save is not None and save["undone_by"] is not None:
            return State.UNDONE  # taken back on the Tag map
    return s


def recent(conn: sqlite3.Connection, conn_id: int | None = None, limit: int = 30) -> list[Any]:
    """The latest changes, newest first, as (row, state)."""
    rows = conn.execute(
        "SELECT x.id FROM ai_changes x JOIN ai_connections c ON c.id = x.conn_id"
        " WHERE (? IS NULL OR x.conn_id = ?) ORDER BY x.id DESC LIMIT ?",
        (conn_id, conn_id, limit),
    ).fetchall()
    got = [row(conn, int(r["id"])) for r in rows]
    return [(r, state(conn, r)) for r in got]


def waiting(conn: sqlite3.Connection) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM ai_changes x JOIN ai_connections c ON c.id = x.conn_id"
            " WHERE x.state = ? AND x.expires_at > ? AND c.revoked_at IS NULL",
            (State.WAITING.value, _iso(_now())),
        ).fetchone()[0]
    )


def _large(conn: sqlite3.Connection, cfg: Config, instance: str, changed: int) -> bool:
    total = conn.execute(
        "SELECT COUNT(*) FROM assets WHERE instance = ? AND seen_at >= ?",
        (instance, seen_since(conn, instance)),
    ).fetchone()[0]
    return changed >= LARGE_MIN_ASSETS and changed > cfg.rails.large_change_ratio * total


def view(conn: sqlite3.Connection, cfg: Config) -> list[dict[str, Any]]:
    """For the signed-in page: what each change would do, in full."""
    open_saves = {s["id"] for s in tag_layer.saves(conn) if s["can_undo"]}
    return [
        {
            "id": r["id"],
            "connection": r["name"],
            "instance": r["instance"],
            "permission": r["permission"],
            "body": {k: v for k, v in json.loads(r["body"]).items() if not k.startswith("own_")},
            "own": own.touches(json.loads(r["body"])),
            "reason": r["reason"],
            "state": s.value,
            "items": r["items"],
            "apart": s is State.WAITING and _apart(conn, cfg, json.loads(r["body"])),
            "shared_people": bool((r["shared"] or 0) & Sharing.PEOPLE),
            "shared_link": bool((r["shared"] or 0) & Sharing.LINK),
            "large": s is State.WAITING and _large(conn, cfg, r["instance"], r["items"] or 0),
            "job": r["live_job"] or r["dry_job"],
            "at": r["at"],
            "can_undo": s is State.DONE and r["save_id"] in open_saves,
        }
        for r, s in recent(conn)
        if s is not State.WAITING or r["revoked_at"] is None
    ]


# -- the operator's answer -------------------------------------------------------------


def answer(conn: sqlite3.Connection, cfg: Config, cid: int, yes: bool) -> None:
    r = row(conn, cid)
    if state(conn, r) is not State.WAITING or r["revoked_at"] is not None:
        raise KeyError("change")
    if not yes:
        _set(
            conn,
            cid,
            state=State.DENIED.value,
            decided_at=utcnow(),
            expires_at=_iso(_now() + NO_FOR),
        )
        _audit(conn, "ai.change_deny")
        return
    if not _allowed(conn, r):
        raise AiRefused("ai_not_allowed")
    if not _names_ok(conn, cfg, json.loads(r["body"])):
        raise _no_name()
    if json.loads(r["body"])["op"] == "merge":
        _merge(conn, cfg, r)
    else:
        _write(conn, r)
    _audit(conn, "ai.change_approve")


def _audit(conn: sqlite3.Connection, action: str) -> None:
    with tx(conn):
        store.audit(conn, action)


def _allowed(conn: sqlite3.Connection, r: sqlite3.Row) -> bool:
    """AI access is on, and the app still connected and not denied this."""
    now = read(r["permissions"])
    need = {Permission(r["permission"])}
    if own.touches(json.loads(r["body"])):
        need.add(Permission.OWN_NAMES)
    return (
        store.enabled(conn)
        and r["revoked_at"] is None
        and all(now[p] is not Setting.DENIED for p in need)
    )


def _write(conn: sqlite3.Connection, r: sqlite3.Row) -> int:
    """Queue the real run, once."""
    with tx(conn):
        cur = conn.execute(
            "UPDATE ai_changes SET state = ?, decided_at = ? WHERE id = ? AND state IN (?, ?)",
            (
                State.WRITING.value,
                utcnow(),
                r["id"],
                State.WAITING.value,
                State.COUNTING.value,
            ),
        )
        if cur.rowcount != 1:
            raise KeyError("change")
    job = create_job(
        conn,
        JobKind.AI_CHANGE,
        JobMode.LIVE,
        instance=r["instance"],
        params={"change": int(r["id"])},
        from_job=r["dry_job"],
    )
    _set(conn, int(r["id"]), live_job=job)
    return job


def _apart(conn: sqlite3.Connection, cfg: Config, body: Mapping[str, Any]) -> bool:
    """Whether a merge would make one tag of two the operator marked "Not the
    same" on the Tag map, also through tags merged before."""
    if body["op"] != "merge":
        return False
    cut = len(cfg.siftar.parent_tag) + 1
    layer = tag_layer.load(conn)
    one = {layer.tag(t[cut:]) for t in (*body["tags"], body["into"])}
    for r in conn.execute("SELECT tag_a, tag_b FROM tag_map_apart"):
        a, b = layer.tag(r["tag_a"]), layer.tag(r["tag_b"])
        if a != b and a in one and b in one:
            return True
    return False


def _merge(conn: sqlite3.Connection, cfg: Config, r: sqlite3.Row) -> None:
    """Save the merge and queue a tag dry run on the app's server."""
    from ..tagging.job import tag_rules_version

    body = json.loads(r["body"])
    # Hidden since it was asked for, or no longer a tag the app may name: no.
    if not _names_ok(conn, cfg, body):
        raise _no_name()
    cut = len(cfg.siftar.parent_tag) + 1
    change = {"op": "merge", "tags": [t[cut:] for t in body["tags"]], "into": body["into"][cut:]}
    base = tag_layer.version(tag_layer.load(conn))
    try:
        save = tag_layer.save(conn, cfg, {"base": base, "changes": [change]})
    except (tag_layer.LayerRefused, ValueError):
        _set(conn, int(r["id"]), state=State.STOPPED.value, decided_at=utcnow())
        raise _no_name() from None
    _set(conn, int(r["id"]), state=State.DONE.value, save_id=save, decided_at=utcnow())
    job = create_job(
        conn,
        JobKind.TAG,
        JobMode.DRY_RUN,
        instance=r["instance"],
        rules_version=tag_rules_version(conn, cfg.tagging.mapping, r["instance"]),
    )
    _set(conn, int(r["id"]), dry_job=job)


def undo_merge(conn: sqlite3.Connection, cid: int) -> None:
    """Take a merge back, while nothing was saved to the mapping after it."""
    r = row(conn, cid)
    if r["save_id"] is None or r["state"] != State.DONE.value:
        raise KeyError("change")
    try:
        tag_layer.undo(conn, int(r["save_id"]))
    except tag_layer.LayerRefused as exc:
        raise AiRefused(exc.code) from None
    _set(conn, cid, state=State.UNDONE.value)
    _audit(conn, "ai.change_undo")


# -- the worker's side ---------------------------------------------------------------


class _Items:
    """Which items a change may touch, decided the same way in both runs."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        client: ImmichClient,
        body: Mapping[str, Any],
    ) -> None:
        self.conn, self.cfg, self.instance, self.client = conn, cfg, instance, client
        ids = body.get("own_tags") or {}
        self.want = {fold(t) for t in body.get("with", ()) if t not in ids}
        self.none = {fold(t) for t in body.get("without", ()) if t not in ids}
        self.own_want = {ids[t] for t in body.get("with", ()) if t in ids}
        self.own_none = {ids[t] for t in body.get("without", ()) if t in ids}
        self.h: Hidden | None = None
        self.away: set[str] = set()
        self.need: dict[str, str] | None = None
        self.models: str | None = None

    def refresh(self) -> None:
        """Before every batch: hidden tags and the models may have changed."""
        try:
            mapping = load_mapping(self.cfg.tagging.mapping)
        except (OSError, ValueError):
            self.need = None  # nothing is cleared then
        else:
            models = gate.fingerprint(self.conn, mapping)
            if models != self.models:
                self.need = gate.safety_set(self.cfg, model_versions(self.conn, mapping))
                self.models = models
        h = names.filters(self.conn, self.cfg)
        if h != self.h:
            self.away = hidden_items(self.conn, h, self.client)
            self.h = h

    def named(self, tag_ids: set[str]) -> set[str] | None:
        """Folded names of these tags. None: one is hidden, or has no name any
        more, so it can't be compared with the hidden ones."""
        assert self.h is not None
        by_id = registry.reverse(self.conn, self.instance)
        if any(t not in by_id or self.h.items(by_id[t]) for t in tag_ids):
            return None
        return {fold(by_id[t]) for t in tag_ids}

    def candidates(self) -> dict[str, set[str]]:
        """Items to look at, with the tags Siftar has on them. For an own tag
        Immich is asked; it may name a few too many (tags below it count
        there), which ``own_fits`` sorts out one by one."""
        have = marks.effective(self.conn, self.instance)
        if not self.own_want:
            return have
        found: set[str] | None = None
        for tag_id in sorted(self.own_want):
            got = {a.id for page, _ in self.client.iter_assets(tag_ids=[tag_id]) for a in page}
            found = got if found is None else found & got
        seen = {
            r["asset_id"]
            for r in self.conn.execute(
                "SELECT asset_id FROM assets WHERE instance = ? AND seen_at >= ?",
                (self.instance, seen_since(self.conn, self.instance)),
            )
        }
        return {a: have.get(a, set()) for a in (found or set()) & seen}

    def own_fits(self, present: set[str]) -> bool:
        return self.own_want <= present and not self.own_none & present

    def fits(self, asset_id: str, tag_ids: set[str]) -> bool:
        if not self.need or asset_id in self.away:
            return False
        have = self.named(tag_ids)
        return (
            have is not None
            and self.want <= have
            and not self.none & have
            and gate.clear(self.conn, self.instance, asset_id, self.need)
        )


def run_change_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    *,
    live: bool,
    job_id: int,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    cid = int(json.loads(job_row(conn, job_id)["params"])["change"])
    r = row(conn, cid)
    if r["instance"] != instance or r["live_job" if live else "dry_job"] != job_id:
        raise SiftarError(ErrorCode.INVARIANT)
    body = json.loads(r["body"])
    kwargs = {k: v for k, v in (("sleep", sleep), ("clock", clock)) if v is not None}
    items = _Items(conn, cfg, instance, client, body)

    def still_allowed() -> None:
        """Before every batch, so taking access away, or hiding a tag the
        change names, stops a run under way."""
        now = row(conn, cid)
        if (
            State(now["state"]) not in (State.COUNTING, State.WRITING)
            or not _allowed(conn, now)
            or not _names_ok(conn, cfg, body)
        ):
            _set(conn, cid, state=State.STOPPED.value)
            raise RailTripped(PauseReason.OPERATOR)

    def sharing() -> int:
        """Who else sees the album this puts items in."""
        if body["op"] != "album_items" or body["do"] != "add":
            return 0
        aid = _album_id(conn, instance, body)
        return 0 if aid is None else int(client.album_sharing(aid))

    def same_own() -> None:
        """The operator's own tags and album are still the ones they approved."""
        if own.touches(body) and (
            not own.still_there(client, body) or _teaches(conn, instance, body)
        ):
            _set(conn, cid, state=State.STOPPED.value)
            raise RailTripped(PauseReason.OPERATOR)

    def before_batch() -> None:
        verify(conn, instance, client)
        still_allowed()
        known = row(conn, cid)["shared"]
        now = sharing()
        if not live:
            _set(conn, cid, shared=now | (known or 0))
        elif now & ~(known or 0):  # shared with more than the yes covered
            _set(conn, cid, state=State.STOPPED.value, shared=now)
            raise RailTripped(PauseReason.OPERATOR)
        items.refresh()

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
    rep = runner.report
    fresh = job_row(conn, job_id)["batch"] == 0
    try:
        still_allowed()
        if live and fresh and r["decided_at"] <= _iso(_now() - YES_FOR):
            _set(conn, cid, state=State.EXPIRED.value)
            raise RailTripped(PauseReason.OPERATOR)
        reason = leave_guard.begin(conn, instance, client, runner)
        if reason is not None:
            raise RailTripped(reason)
        runner.guard(same_own)
        whole = body["op"] in ("album_new", "album_rename")
        if not live and fresh and not whole:
            runner.guard(before_batch)
            _pick(conn, cid, instance, items)
        if live and fresh:
            parent = cfg.siftar.parent_tag
            runner.guard(lambda: registry.sync(conn, client, instance, parent))
    except RailTripped as trip:
        return job_id, _closed(conn, job_id, runner.pause(trip.reason))

    budget = WriteBudget(
        WriteLimits(
            per_minute=cfg.rails.writes_per_minute,
            per_run=cfg.rails.max_writes_per_run,
            tags_per_asset=cfg.rails.max_tags_per_asset,
        ),
        **kwargs,
    )
    run = _Run(conn, cfg, instance, client, body, items, job_id, live, budget, rep.add, cid)
    size = cfg.siftar.batch_size

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        if whole:
            return [_ALBUM], None
        ids = [
            x["asset_id"]
            for x in conn.execute(
                "SELECT asset_id FROM ai_change_items WHERE change_id = ? AND asset_id > ?"
                " ORDER BY asset_id LIMIT ?",
                (cid, cursor or "", size),
            )
        ]
        return ids, (ids[-1] if len(ids) == size else None)

    def remaining(cursor: str | None) -> int:
        if whole:
            return 1
        n = conn.execute(
            "SELECT COUNT(*) FROM ai_change_items WHERE change_id = ? AND asset_id > ?",
            (cid, cursor or ""),
        ).fetchone()[0]
        return int(n)

    result = runner.run(fetch, run.album if whole else run.item, remaining=remaining)
    if result.state is JobState.DONE:
        _finish(conn, cfg, cid, live, result.report["assets_changed"])
    return job_id, _closed(conn, job_id, result)


def _album_id(conn: sqlite3.Connection, instance: str, body: Mapping[str, Any]) -> str | None:
    return body.get("own_album") or album_steps.cached(conn, instance).get(body["album"])


def _closed(conn: sqlite3.Connection, job_id: int, result: JobResult) -> JobResult:
    """A run whose change is over can't be continued: end the job as well."""
    if result.reason is not PauseReason.OPERATOR or result.state is not JobState.PAUSED:
        return result
    with tx(conn):
        conn.execute(
            "UPDATE jobs SET state = ?, updated_at = ? WHERE id = ?",
            (JobState.FAILED.value, utcnow(), job_id),
        )
    return JobResult(JobState.FAILED, result.reason, result.report)


def _pick(conn: sqlite3.Connection, cid: int, instance: str, items: _Items) -> None:
    """Keep the ids of the items the change is about. Ids only, in the database."""
    found = [a for a, t in items.candidates().items() if items.fits(a, t)]
    with tx(conn):
        conn.execute("DELETE FROM ai_change_items WHERE change_id = ?", (cid,))
        conn.executemany(
            "INSERT INTO ai_change_items(change_id, asset_id) VALUES (?, ?)",
            [(cid, a) for a in found],
        )


def _finish(conn: sqlite3.Connection, cfg: Config, cid: int, live: bool, changed: int) -> None:
    if live:
        _set(conn, cid, state=State.DONE.value, items=changed)
        return
    if not changed:
        _set(conn, cid, state=State.NOTHING.value, items=0)
        return
    _set(conn, cid, items=changed, expires_at=_iso(_now() + WAIT_FOR))
    r = row(conn, cid)
    large = _large(conn, cfg, r["instance"], changed)
    alone = read(r["permissions"])[Permission(r["permission"])] is Setting.ALLOWED
    theirs = own.touches(json.loads(r["body"]))
    if alone and not (large or theirs or r["shared"]) and _allowed(conn, r):
        _write(conn, r)
    else:
        _set(conn, cid, state=State.WAITING.value)


class _Run:
    """One item, or one album, at a time. In a practice run only the counts."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        client: ImmichClient,
        body: Mapping[str, Any],
        items: _Items,
        job_id: int,
        live: bool,
        budget: WriteBudget,
        count: Any,
        cid: int,
    ) -> None:
        self.conn, self.cfg, self.instance, self.client = conn, cfg, instance, client
        self.body, self.items, self.job_id, self.live = body, items, job_id, live
        self.budget, self.count, self.cid = budget, count, cid
        self.own_tags: dict[str, str] = body.get("own_tags") or {}

    def _record(
        self, batch: int, asset: str | None, action: Action, target: str, **kw: Any
    ) -> None:
        record(self.conn, self.job_id, batch, Change(self.instance, asset, action, target, **kw))

    def item(self, asset_id: str, batch: int) -> None:
        have = marks.effective(self.conn, self.instance, asset_id).get(asset_id, set())
        present = self.client.asset_tags(asset_id)[1] if self.own_tags else None
        if not self.items.fits(asset_id, have) or (
            present is not None and not self.items.own_fits(present)
        ):
            if self.live:
                self.count("left_out_changed_since")
            self._drop(asset_id)
            return
        done = (
            self._tags(asset_id, have, batch, present)
            if self.body["op"] == "tags"
            else (self._place(asset_id, batch))
        )
        self.count("assets_changed" if done else "assets_unchanged")
        if not done:
            self._drop(asset_id)

    def _drop(self, asset_id: str) -> None:
        """A practice run keeps exactly the items it counted."""
        if not self.live:
            with tx(self.conn):
                self.conn.execute(
                    "DELETE FROM ai_change_items WHERE change_id = ? AND asset_id = ?",
                    (self.cid, asset_id),
                )

    def _tags(self, asset_id: str, have: set[str], batch: int, present: set[str] | None) -> bool:
        cached = registry.cached(self.conn, self.instance)
        theirs = self.own_tags
        ours = {k: [t for t in self.body[k] if t not in theirs] for k in ("add", "remove")}
        # What the operator corrected themselves stays as they set it.
        you_on, you_off = yours.of(self.conn, self.instance, asset_id)
        off = sorted(({cached[t] for t in ours["remove"] if t in cached} & have) - you_on)
        new = [t for t in ours["add"] if cached.get(t) not in have | you_off]
        now = present or set()
        own_on = sorted({theirs[t] for t in self.body["add"] if t in theirs} - now)
        own_off = sorted({theirs[t] for t in self.body["remove"] if t in theirs} & now)
        if len(have) - len(off) + len(new) > self.cfg.rails.max_tags_per_asset:
            self.count("tags_dropped_by_limit", len(new))
            new = []
        if not (new or off or own_on or own_off):
            return False
        if present is None:
            _, present = self.client.asset_tags(asset_id)
        there = [t for t in new if cached.get(t) in present]  # the operator's own: not claimed
        new = [t for t in new if t not in there]
        self.count("tags_already_present", len(there))
        if not (new or off or own_on or own_off):
            return False
        if not self.live:
            self.count("tags_added", len(new) + len(own_on))
            self.count("tags_removed", len(off) + len(own_off))
            return True
        self.budget.acquire()
        if own_on:
            with tx(self.conn):
                self.client.add_tags(asset_id, own_on)
                for t in own_on:
                    self._record(
                        batch, asset_id, Action.AI_OWN_TAG_ADD, t, before=False, after=True
                    )
            self.count("tags_added", len(own_on))
        for t in own_off:
            with tx(self.conn):
                self.client.remove_tag(asset_id, t)
                self._record(batch, asset_id, Action.AI_OWN_TAG_REMOVE, t, before=True, after=False)
            self.count("tags_removed")
        if new:
            ids, made = registry.ensure(
                self.conn, self.client, self.instance, new, job_id=self.job_id, batch=batch
            )
            self.count("tags_created", made)
            put = sorted(ids.values())
            with tx(self.conn):
                self.client.add_tags(asset_id, put)
                for t in put:
                    self._record(batch, asset_id, Action.AI_TAG_ADD, t, before=False, after=True)
            self.count("tags_added", len(put))
        for t in off:
            on = t in present
            with tx(self.conn):
                if on:
                    self.client.remove_tag(asset_id, t)
                self._record(batch, asset_id, Action.AI_TAG_REMOVE, t, before=on, after=False)
            self.count("tags_removed" if on else "tags_gone_already")
        return True

    def _place(self, asset_id: str, batch: int) -> bool:
        theirs = self.body.get("own_album")
        aid = _album_id(self.conn, self.instance, self.body)
        if aid is None:
            self.count("album_gone")
            return False
        add = self.body["do"] == "add"
        inside = aid in self.client.album_ids(asset_id)
        if inside == add:
            return False
        if (
            not add
            and not theirs
            and asset_id not in marks.album_items(self.conn, self.instance, aid)
        ):
            self.count("album_items_yours")  # the operator put it there: it stays
            return False
        if self.live:
            self.budget.acquire()
            with tx(self.conn):
                if add:
                    self.client.add_to_album(aid, asset_id)
                else:
                    self.client.remove_from_album(aid, asset_id)
                if theirs:
                    act = Action.AI_OWN_ALBUM_ADD if add else Action.AI_OWN_ALBUM_REMOVE
                else:
                    act = Action.AI_ALBUM_ADD if add else Action.AI_ALBUM_REMOVE
                self._record(batch, asset_id, act, aid, before=not add, after=add)
        self.count("album_adds" if add else "album_removes")
        return True

    def album(self, _: str, batch: int) -> None:
        """Make or rename an album, if its name is still free."""
        conn, instance, to = self.conn, self.instance, self.body["to"]
        prefix = _rules(self.cfg).album_prefix
        cached = album_steps.cached(conn, instance)
        h = names.filters(conn, self.cfg)
        if album_steps.find(cached, to) is not None or h.in_title(to):
            self.count("album_name_taken")
            return
        if self.body["op"] == "album_new":
            if self.live:
                self.budget.acquire()
                aid = self.client.create_album(prefix + to)
                now = utcnow()
                with tx(conn):
                    conn.execute(
                        "INSERT INTO album_ids(instance, value, album_id, created_at)"
                        " VALUES (?, ?, ?, ?)",
                        (instance, to, aid, now),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO owned(instance, kind, object_id, job_id,"
                        " created_at) VALUES (?, 'album', ?, ?, ?)",
                        (instance, aid, self.job_id, now),
                    )
                    self._record(batch, None, Action.ALBUM_CREATE, aid)
            self.count("albums_created")
            self.count("assets_changed")
            return
        old = self.body["album"]
        if theirs := self.body.get("own_album"):
            if self.live:
                self.budget.acquire()
                with tx(conn):
                    self.client.rename_album(theirs, to)
                    act = Action.AI_OWN_ALBUM_RENAME
                    self._record(batch, None, act, theirs, before=old, after=to)
            self.count("albums_renamed")
            self.count("assets_changed")
            return
        aid = cached.get(old)
        own = conn.execute(
            "SELECT adopted FROM owned WHERE instance = ? AND kind = 'album' AND object_id = ?",
            (instance, aid),
        ).fetchone()
        if aid is None or own is None or own["adopted"] or old.casefold() in _rule_titles(self.cfg):
            self.count("rename_not_siftars")
            return
        if self.live:
            self.budget.acquire()
            with tx(conn):
                self.client.rename_album(aid, prefix + to)
                conn.execute(
                    "UPDATE album_ids SET value = ? WHERE instance = ? AND album_id = ?",
                    (to, instance, aid),
                )
                self._record(batch, None, Action.ALBUM_RENAME, aid, before=old, after=to)
        self.count("albums_renamed")
        self.count("assets_changed")
