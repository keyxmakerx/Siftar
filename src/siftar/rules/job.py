"""The rules job: apply the operator's rules to every asset.

Per asset, rules see only Siftar's own tags. What they want is compared with
what Siftar did before:

* **Albums.** Siftar adds the asset to the rule's Siftar-owned album, and
  removes it later only if Siftar added it. Albums Siftar did not create are
  never touched.
* **Fields** (archive, favourite, rating). Siftar remembers the value it
  found (the original) and the value it set (a hold). When no rule wants the
  field any more, the original comes back, but only if the value is still
  the one Siftar set. If the user changed it, their value stays and Siftar
  lets go.

* **Trash.** A rule can send an item to Immich's trash (never a hard
  delete). Only with ``rules.allow_trash`` on, a typed confirmation, and at
  most ``rails.destructive_cap`` items per run. Favourites are never trashed.
  Siftar trashes an item once: if you take it back out, it stays out. Undo
  takes it out of the trash again. A rule must match on the models' tags and
  also with the changes AI apps made to them, so those can only keep an item
  out of the trash.

* **Stacks.** Items a stack rule matches, taken within ``stack_within_s``
  of each other, become one Immich stack, the favourite (or else the first
  taken) on top. Items already in a stack are left alone, and Siftar stacks
  an item once: if you take its stack apart, it stays apart. Undo takes
  Siftar's stacks apart, unless you changed them.

Rules can also ask for people, places, days, cameras and "in no album". Immich
answers those before anything is planned (see facts.py).

Items on the leave-alone list are passed over: nothing is done to them, and
what Siftar did before stays. A stack or duplicate group with one of them in it
is left out whole. For an item the child-safety filter holds, rules only take
back what they did.

Rules can also run by themselves on new uploads (see autorules.py): a live run
over just those items, with a ``Scope``. It only does albums and details, and
passes over an item that an earlier rules run has touched, so it never takes
anything back, unless the child-safety filter stops the item. An item that is
looked at again, because Immich may know more about it by now, only gets
something added.

A live run needs a recent dry run of the same rules, and pauses before any
write if more than ``large_change_ratio`` of assets would change.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..ai import marks
from ..carry_on import was_continued
from ..config import Config
from ..db import tx, utcnow
from ..dupvideo import store as dup_videos
from ..failures import AssetFault, ErrorCode, SiftarError
from ..immich.client import AssetState, ImmichClient, VideoFacts
from ..instances import ensure_row, verify
from ..jobs import (
    JobKind,
    JobMode,
    JobResult,
    JobRunner,
    JobState,
    RunnerLimits,
    begun,
    create_job,
    job_row,
    recent_dry_run,
)
from ..leave import guard as leave_guard
from ..ledger import Action, Change, current_targets, record
from ..photos import marks as yours
from ..rails import KillSwitch, PauseReason, RailTripped, WriteBudget, WriteLimits
from ..tagging import layer as tag_layer
from ..tagging import registry, safety
from ..tagging import shares as tag_shares
from ..tagging.job import tag_rules_version
from ..tagging.scores import safety_flagged
from . import albums as album_steps
from . import merged
from .facts import Facts, dropped, note_albums, note_matches, telling_titles
from .model import (
    FIELDS,
    Rules,
    Says,
    automatic,
    desired,
    has_share,
    has_trash,
    load_rules,
    matching,
    stack_rules,
    tagged,
    wants_trash,
)

# A dry run counts how many items each rule matches, as "rule_hits.r3" (the
# rule's place in the file), and the items it looked at, as "rule_hits.all".
HITS_KEY = "rule_hits."

# How many items each rule that asks for more than tags matches: "rule_says.r3".
SAYS_KEY = "rule_says."

DUPLICATES = "~"  # in a version, before what was said about duplicate videos

LARGE_MIN_ASSETS = 20  # below this many changed assets, never ask for a confirmation


class DryRunRequired(SiftarError):
    code = ErrorCode.DRY_RUN_REQUIRED


class ConfirmRequired(SiftarError):
    """Rules that trash need the instance's name typed before a live run."""

    code = ErrorCode.CONFIRM_REQUIRED


@dataclass(frozen=True)
class Scope:
    """Run on these items only, by itself (rules on new uploads)."""

    # item -> the first job that tried it (this one, unless it failed before)
    items: Mapping[str, int]
    # Told which rules match each item, before anything is written. Raises
    # RailTripped to pause.
    observe: Callable[[dict[str, list[int]]], None]
    # Items looked at before: this time only things are added to them.
    second: Collection[str] = frozenset()
    # Told which items to look at again later.
    again: Callable[[str], None] = lambda _: None


def rules_version(path: Path) -> str:
    return "rules-" + hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def run_version(
    conn: sqlite3.Connection,
    path: Path,
    layer: tag_layer.Layer | None = None,
    *,
    instance: str | None = None,
) -> str:
    """What a rules dry run and its live run must share: the rules file, the
    tags merged on the web page (merging changes what a rule matches) and, with
    the duplicates rule on, the videos that server's operator said are the same.
    No ``instance``: a run on new uploads, which leaves duplicates out."""
    base = rules_version(path) if path.exists() else "rules-inline"
    merged = tag_layer.merges_version(tag_layer.load(conn) if layer is None else layer)
    version = base if merged is None else f"{base}+{merged}"
    said = dup_videos.rule_version(conn, instance) if instance is not None else None
    if said is not None and _duplicates_on(path):
        version += DUPLICATES + said
    return version


def _duplicates_on(path: Path) -> bool:
    try:
        return load_rules(path).dup_mode() is not None
    except (OSError, ValueError):
        return False


# What a run noted about its own pauses and warnings.
RULE_NOTES = ("rules_at", "rules_losing", "losing_shown")


def note_rules(conn: sqlite3.Connection, job_id: int, key: str, indexes: Iterable[int]) -> None:
    """Which rules a pause (``rules_at``) or a dry run's warning (``rules_losing``)
    is about: their numbers as the Rules page shows them, never a name."""
    row = conn.execute("SELECT params FROM jobs WHERE id = ?", (job_id,)).fetchone()
    params = json.loads(row["params"] or "{}")
    text = " ".join(str(i + 1) for i in sorted(indexes))
    if params.get(key, "") == text:
        return
    params.pop(key, None)
    if text:
        params[key] = text
    with tx(conn):
        conn.execute(
            "UPDATE jobs SET params = ? WHERE id = ?",
            (json.dumps(params, sort_keys=True), job_id),
        )


def check_rules(r: Rules) -> dict[str, int]:
    return {
        "rules": len(r.rules),
        "rules_off": sum(1 for x in r.rules if not x.enabled),
        "albums": len({x.then.album for x in r.rules if x.then.album}),
        "archive_rules": sum(1 for x in r.rules if x.then.archive is not None),
        "favorite_rules": sum(1 for x in r.rules if x.then.favorite is not None),
        "rating_rules": sum(1 for x in r.rules if x.then.rating is not None),
        "trash_rules": sum(1 for x in r.rules if x.then.trash),
        "stack_rules": sum(1 for x in r.rules if x.then.stack),
        "people_rules": sum(1 for x in r.rules if x.when.people),
        "place_rules": sum(1 for x in r.rules if x.when.places),
        "camera_rules": sum(1 for x in r.rules if x.when.cameras),
        "date_rules": sum(1 for x in r.rules if x.when.days),
        "no_album_rules": sum(1 for x in r.rules if x.when.in_no_album),
        "album_renames": len(r.album_rules("rename")),
        "album_merges": len(r.album_rules("merge")),
        "album_adopts": len(r.album_rules("adopt")),
        "album_rules_off": sum(1 for x in r.albums if not x.enabled),
        "duplicates_stack": int(r.dup_mode() == "stack"),
        "duplicates_album": int(r.dup_mode() == "album"),
    }


def _taken(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _siftar_stacked(conn: sqlite3.Connection, instance: str) -> set[str]:
    """Assets in stacks Siftar made (and no undo took apart)."""
    rows = conn.execute(
        "SELECT after FROM ledger WHERE instance = ? AND action = ? AND undone_by IS NULL",
        (instance, Action.STACK_CREATE.value),
    )
    out: set[str] = set()
    for r in rows:
        out.update(json.loads(r["after"] or "[]") or [])
    return out


def _albums_cached(conn: sqlite3.Connection, instance: str) -> dict[str, str]:
    rows = conn.execute("SELECT value, album_id FROM album_ids WHERE instance = ?", (instance,))
    return {r["value"]: r["album_id"] for r in rows}


def _holds(conn: sqlite3.Connection, instance: str, asset_id: str) -> dict[str, tuple]:
    rows = conn.execute(
        "SELECT field, original, value FROM holds WHERE instance = ? AND asset_id = ?",
        (instance, asset_id),
    )
    return {r["field"]: (json.loads(r["original"]), json.loads(r["value"])) for r in rows}


class _State:
    """Asset state, read lazily, once per asset."""

    def __init__(self, client: ImmichClient, asset_id: str) -> None:
        self.client = client
        self.asset_id = asset_id
        self._st: AssetState | None = None
        self._albums: set[str] | None = None

    def field(self, name: str) -> object:
        if self._st is None:
            self._st = self.client.asset_state(self.asset_id)
        return {
            "favorite": self._st.favorite,
            "visibility": self._st.visibility,
            "rating": self._st.rating,
        }[name]

    def albums(self) -> set[str]:
        if self._albums is None:
            self._albums = self.client.album_ids(self.asset_id)
        return self._albums


def run_rules_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    *,
    live: bool = False,
    rules: Rules | None = None,
    rules_path: Path | None = None,
    job_id: int | None = None,
    confirm_large: bool = False,
    confirm_trash: bool = False,
    scope: Scope | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    path = rules_path or cfg.rules.file
    if rules is None:
        try:
            rules = load_rules(path)
        except (OSError, ValueError):
            raise SiftarError(ErrorCode.MAPPING) from None
    layer = tag_layer.load(conn)  # once: what runs is what the version stands for
    version = run_version(conn, path, layer, instance=instance if scope is None else None)
    parent = cfg.siftar.parent_tag
    whole_file = merged.follow(rules, layer)
    if scope is not None:
        rules = automatic(rules)
    trashing = has_trash(rules)
    waiting = merged.held(conn, rules, layer)
    unsettled = merged.unsettled(conn, instance, rules, layer)
    if live and trashing and not confirm_trash:
        raise ConfirmRequired()
    with tx(conn):
        ensure_row(conn, instance)
    if job_id is None:
        if live and not recent_dry_run(
            conn, JobKind.REORGANIZE, instance, version, cfg.tagging.dry_run_max_age_h
        ):
            raise DryRunRequired()
        job_id = create_job(
            conn,
            JobKind.REORGANIZE,
            JobMode.LIVE if live else JobMode.DRY_RUN,
            instance=instance,
            rules_version=version,
            params=({"trash": 1, "confirm_trash": 1} if live else {"trash": 1})
            if trashing
            else None,
        )
    elif trashing:
        # A job made by the API or worker: mark it, so writing it asks for the name.
        with tx(conn):
            row = conn.execute("SELECT params FROM jobs WHERE id = ?", (job_id,)).fetchone()
            params = json.loads(row["params"] or "{}")
            if not params.get("trash"):
                params["trash"] = 1
                conn.execute(
                    "UPDATE jobs SET params = ? WHERE id = ?",
                    (json.dumps(params, sort_keys=True), job_id),
                )

    if scope is None:
        _note_tags(conn, cfg, instance, job_id, layer)

    kwargs = {}
    if sleep is not None:
        kwargs["sleep"] = sleep
    if clock is not None:
        kwargs["clock"] = clock
    runner = JobRunner(
        conn,
        job_id,
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
        breaker=client.breaker,
        limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
        before_batch=lambda: verify(conn, instance, client),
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
    rep = runner.report
    if waiting:
        # Trash rules on merged tags match more than when they were written. A
        # dry run counts what they would do; a live run leaves them out until
        # the operator confirms them again.
        rep.add("trash_rules_waiting_for_ok", len(waiting))
    if unsettled:
        # Some items still carry a tag from a merge that was split or undone.
        # No OK lifts this one: a full tag run puts the tags right.
        rep.add("trash_rules_waiting_for_tag_run", len(unsettled))
    if live and (waiting or unsettled):
        rules = merged.without(rules, {*waiting, *unsettled})
        trashing = has_trash(rules)
    rules = merged.follow(rules, layer)
    names = registry.reverse(conn, instance)
    by_itself = automatic(rules)

    reason = leave_guard.begin(
        conn, instance, client, runner, whole=scope is None, shown=live and scope is None
    )
    if reason is not None:
        return job_id, runner.pause(reason)

    def alone(asset_id: str) -> bool:
        return safety.left_alone(conn, instance, asset_id)

    flagged: dict[str, bool] = {}  # no model looks at photos while rules run

    def stopped(asset_id: str) -> bool:
        """Stopped by the child-safety filter: rules only take back what they did."""
        if asset_id not in flagged:
            flagged[asset_id] = safety_flagged(conn, instance, asset_id)
        return flagged[asset_id] or safety.held(conn, instance, asset_id)

    def siftar_tags(asset_id: str, *, with_ai: bool = False, plain: bool = False) -> set[str]:
        """The tags rules see: what the tag runs decided, with the operator's own
        corrections. ``with_ai``: with what AI apps put on or took off as well.
        ``plain``: without the corrections."""
        ids = current_targets(conn, instance, asset_id, Action.TAG_ADD, Action.TAG_REMOVE)
        if with_ai:
            on, off = marks.of(conn, instance, asset_id)
            ids = (ids | on) - off
        if not plain:
            on, off = yours.of(conn, instance, asset_id)
            ids = (ids | on) - off
        out = set()
        for t in ids:
            p = names.get(t)
            if p and p.startswith(parent + "/"):
                out.add(layer.tag(p[len(parent) + 1 :]))
        return out

    sharing = has_share(rules) or (scope is not None and has_share(whole_file))

    def shares_of(asset_id: str, asset_type: str) -> dict[str, float] | None:
        """A video's tag shares, read only when a rule asks for a share."""
        if not sharing or asset_type != "video":
            return None
        shares: dict[str, float] = {}
        for t, v in tag_shares.of(conn, instance, asset_id).items():
            shares[layer.tag(t)] = max(v, shares.get(layer.tag(t), 0.0))
        return shares

    facts = whole_facts = Facts(conn, instance, client, rules, check=runner.between)

    def says(asset_id: str) -> Says:
        return facts.says(asset_id)

    def asking(asset_id: str, asset_type: str) -> list[int]:
        """The rules whose tags match and that ask for more."""
        if not facts.asks or stopped(asset_id):
            return []
        some = tagged(rules, siftar_tags(asset_id), asset_type, shares_of(asset_id, asset_type))
        return [i for i in some if i in facts.asks]

    def trash_unsure(asset_id: str, asset_type: str) -> bool:
        """On new uploads: whether a trash rule may match, once Immich tells the
        day or the camera. The item is left for that."""
        if scope is None or not whole_facts.asks or stopped(asset_id):
            return False
        say = whole_facts.says(asset_id)
        return any(
            whole_file.rules[i].then.trash and whole_file.rules[i].when.more and say(i) is None
            for i in tagged(
                whole_file,
                siftar_tags(asset_id, plain=True),
                asset_type,
                shares_of(asset_id, asset_type),
            )
        )

    def unsure(asset_id: str, asset_type: str) -> bool:
        """A rule's tags match and Immich didn't tell the rest: nothing is added
        to this item or taken back from it."""
        say = says(asset_id)
        return any(say(i) is None for i in asking(asset_id, asset_type)) or trash_unsure(
            asset_id, asset_type
        )

    def later(asset_id: str, asset_type: str) -> bool:
        """Whether a rule may match once Immich knows more: who is on it, mostly."""
        return facts.maybe_later(asset_id, asking(asset_id, asset_type)) or trash_unsure(
            asset_id, asset_type
        )

    def only_adds(asset_id: str) -> bool:
        return scope is not None and asset_id in scope.second and not stopped(asset_id)

    def trashed_before(asset_id: str) -> bool:
        """Siftar trashed it already (and no undo put it back): never again."""
        row = conn.execute(
            "SELECT 1 FROM ledger WHERE instance = ? AND asset_id = ? AND action = ?"
            " AND undone_by IS NULL LIMIT 1",
            (instance, asset_id, Action.ASSET_RETIRE.value),
        ).fetchone()
        return row is not None

    def to_trash(asset_id: str, asset_type: str) -> bool:
        return (
            trashing
            and not alone(asset_id)
            and not stopped(asset_id)
            and wants_trash(
                rules,
                siftar_tags(asset_id, plain=True),
                asset_type,
                shares_of(asset_id, asset_type),
                with_ai=siftar_tags(asset_id, with_ai=True),
                says=says(asset_id),
            )
            and not trashed_before(asset_id)
        )

    def not_new(asset_id: str) -> bool:
        """An earlier rules run touched it, or one that was undone. On a later
        look only one that was undone counts."""
        assert scope is not None
        if asset_id in scope.second:
            row = conn.execute(
                "SELECT 1 FROM ledger l JOIN jobs j ON j.id = l.job_id WHERE l.instance = ?"
                " AND l.asset_id = ? AND j.kind = ? AND l.undone_by IS NOT NULL LIMIT 1",
                (instance, asset_id, JobKind.REORGANIZE.value),
            ).fetchone()
            return row is not None
        row = conn.execute(
            "SELECT 1 FROM ledger l JOIN jobs j ON j.id = l.job_id"
            " WHERE l.instance = ? AND l.asset_id = ? AND j.kind = ?"
            " AND (l.job_id < ? OR l.undone_by IS NOT NULL) LIMIT 1",
            (instance, asset_id, JobKind.REORGANIZE.value, scope.items[asset_id]),
        ).fetchone()
        return row is not None

    def passed_over(asset_id: str, asset_type: str) -> str | None:
        """On new uploads: why this item is left for your own rules run."""
        if scope is None or stopped(asset_id):
            return None
        if not_new(asset_id):
            return "assets_sorted_before"
        if wants_trash(
            whole_file,
            siftar_tags(asset_id, plain=True),
            asset_type,
            shares_of(asset_id, asset_type),
            says=whole_facts.says(asset_id),
        ):
            return "assets_left_for_trash_rule"
        return None

    stacking = stack_rules(rules)

    def bursts() -> dict[str, list[str]]:
        """Groups to stack, keyed by their lowest asset id (where the run meets them)."""
        out: dict[str, list[str]] = {}
        done = _siftar_stacked(conn, instance)
        if dup_mode == "stack":
            for ids in dup_groups:
                if any(alone(a) or stopped(a) for a in ids):
                    rep.add("dup_left_alone")
                    continue
                if any(a in done for a in ids):
                    rep.add("dup_stacked_before")
                    continue
                free = [a for a in ids if not to_trash(a, kind_of.get(a, "image"))]
                if len(free) >= 2:
                    out[min(free)] = free
                    dup_stacks.add(min(free))
        if not stacking:
            return out
        per_rule: dict[int, list[tuple[float, str]]] = {i: [] for i in stacking}
        rows = conn.execute(
            "SELECT asset_id, type, taken_at FROM assets WHERE instance = ?"
            " AND type IN ('image', 'video') ORDER BY asset_id",
            (instance,),
        )
        for r in rows:
            aid = r["asset_id"]
            if aid in done or aid in in_dups or stopped(aid) or to_trash(aid, r["type"]):
                continue
            if unsure(aid, r["type"]):
                continue
            hit = matching(rules, siftar_tags(aid), r["type"], shares_of(aid, r["type"]), says(aid))
            for i in stacking:
                if i in hit:
                    t = _taken(r["taken_at"]) if r["taken_at"] else None
                    if t is None:
                        rep.add("stack_no_date")
                    else:
                        per_rule[i].append((t, aid))
                    break  # an item joins the first stack rule it matches
        for i in stacking:
            group: list[tuple[float, str]] = []
            for t, aid in [*sorted(per_rule[i]), (float("inf"), "")]:
                if group and t - group[-1][0] > rules.stack_within_s:
                    ids = [a for _, a in group]
                    if any(alone(a) for a in ids):
                        # One of them is left alone, so all of them are.
                        rep.add("stacks_left_alone", int(len(ids) >= 2))
                    elif len(ids) >= 2:
                        out[min(ids)] = ids
                    group = []
                group.append((t, aid))
        return out

    def plan(asset_id: str, asset_type: str):  # noqa: ANN202
        titles, fields, conflicts = desired(
            rules,
            siftar_tags(asset_id),
            asset_type,
            shares_of(asset_id, asset_type),
            says(asset_id),
        )
        if stopped(asset_id):
            titles, fields, conflicts = set(), {}, 0
        titles = {rules.resolve(t) for t in titles}
        if dup_album is not None and asset_id in in_dups:
            titles.add(dup_album)
        have_albums = current_targets(
            conn, instance, asset_id, Action.ALBUM_ADD, Action.ALBUM_REMOVE
        )
        holds = _holds(conn, instance, asset_id)
        if only_adds(asset_id):
            fields |= {f: value for f, (_, value) in holds.items()}  # as they are
        return titles, fields, conflicts, have_albums, holds

    def changes(asset_id: str, asset_type: str) -> int:
        if alone(asset_id) or unsure(asset_id, asset_type):
            return 0
        if to_trash(asset_id, asset_type):
            return 1
        titles, fields, _, have, holds = plan(asset_id, asset_type)
        cached = album_steps.planned(conn, instance, rules)
        want = {album_steps.find(cached, t) or "new:" + t for t in titles}
        if only_adds(asset_id):
            want |= have
        n = len(want ^ have) + steps.moves(asset_id)
        n += sum(1 for f, v in fields.items() if f not in holds or holds[f][1] != v)
        n += sum(1 for f in holds if f not in fields)
        return n

    def all_assets() -> list[tuple[str, str]]:
        if scope is not None:
            marks = ",".join("?" * len(scope.items))
            rows = conn.execute(
                "SELECT asset_id, type FROM assets WHERE instance = ?"  # noqa: S608
                f" AND type IN ('image', 'video') AND asset_id IN ({marks}) ORDER BY asset_id",
                (instance, *sorted(scope.items)),
            )
            return [(r["asset_id"], r["type"]) for r in rows]
        rows = conn.execute(
            "SELECT asset_id, type FROM assets WHERE instance = ? AND type IN ('image', 'video')"
            " ORDER BY asset_id",
            (instance,),
        )
        return [(r["asset_id"], r["type"]) for r in rows]

    def count_matches() -> dict[int, int]:
        """How many items each rule that asks more than a day matches now. One
        that Immich doesn't tell about isn't lost, so it counts."""
        out: dict[int, int] = {}
        if not any(rules.rules[i].when.moving for i in facts.asks):
            return out
        for a, t in all_assets():
            if alone(a) or stopped(a):
                continue
            say = says(a)
            for i in tagged(rules, siftar_tags(a), t, shares_of(a, t)):
                if i in facts.asks and say(i) is not False:
                    out[i] = out.get(i, 0) + 1
        return out

    def drop_asked() -> bool:
        """The operator was shown which rules, and said to go on."""
        row = conn.execute("SELECT params FROM jobs WHERE id = ?", (job_id,)).fetchone()
        shown = str(json.loads(row["params"] or "{}").get("losing_shown", ""))
        return {str(i + 1) for i in losing} <= set(shown.split())

    telling = telling_titles(rules)  # album titles that may give a person or place away
    inventoried = {a for a, _ in all_assets()}
    kind_of = dict(all_assets())
    dup_mode = rules.dup_mode()
    dup_album = rules.resolve(rules.duplicates.album) if dup_mode == "album" else None  # type: ignore[union-attr]
    dup_groups: list[list[str]] = []
    dup_stacks: set[str] = set()
    rank: dict[str, int] = {}  # who is on top, in groups with videos you said are the same
    owner: dict[str, str] = {}

    def video_now(asset_id: str) -> VideoFacts | None:
        try:
            return client.video_facts(asset_id)
        except AssetFault:
            return None

    def key_owner() -> str:
        if "id" not in owner:
            owner["id"] = client.identity().key_owner
        return owner["id"]

    steps = album_steps.AlbumSteps(
        conn,
        instance,
        client,
        rules,
        live,
        job_id,
        rep.add,
        album_steps.Cap(cfg.rails.album_cap),
        key_owner,
    )
    if dup_mode is not None:
        dup_groups = runner.guard(
            lambda: album_steps.duplicate_groups(client, inventoried, rep.add)
        )
        with_yours = runner.guard(
            lambda: dup_videos.for_rules(conn, instance, dup_groups, inventoried, video_now)
        )
        dup_groups, rank = with_yours.groups, with_yours.rank
        for key, n in with_yours.counts.items():
            rep.add(key, n)
        stands_for = version.split(DUPLICATES)[0]
        if with_yours.version is not None:
            stands_for += DUPLICATES + with_yours.version
        if stands_for != version:
            # The operator said more since this run began, or a file changed. A dry
            # run stands for the groups it counts; a real run stops below.
            version = stands_for
            if not live:
                with tx(conn):
                    conn.execute(
                        "UPDATE jobs SET rules_version = ? WHERE id = ?", (version, job_id)
                    )
        if dup_mode == "album":
            whole = [g for g in dup_groups if not any(alone(a) or stopped(a) for a in g)]
            rep.add("dup_left_alone", len(dup_groups) - len(whole))
            dup_groups = whole
    in_dups = {a for g in dup_groups for a in g}
    if scope is None and rules.album_rules("merge"):
        runner.guard(
            lambda: steps.plan_merges(
                inventoried, {a for a in inventoried if alone(a) or stopped(a)}
            )
        )

    if live:
        row = conn.execute("SELECT rules_version FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row["rules_version"] not in (None, version):
            return job_id, runner.pause(PauseReason.RULES_CHANGED)
    if live and trashing and not cfg.rules.allow_trash:
        return job_id, runner.pause(PauseReason.TRASH_OFF)
    if scope is None:
        ended = runner.prepare(facts.read_library)
    else:
        # The trash rules left out here may ask for days and cameras of their own.
        whole_facts = Facts(conn, instance, client, whole_file, check=runner.between)
        some = [
            a for a, t in all_assets() if tagged(whole_file, siftar_tags(a), t, shares_of(a, t))
        ]

        def read_batch() -> None:
            facts.read_items(some)
            if whole_facts.asks != facts.asks:
                whole_facts.read_items(some)
            else:
                whole_facts.copy(facts)

        ended = runner.prepare(read_batch)
    if ended is not None:
        note_rules(conn, job_id, "rules_at", facts.unanswered or whole_facts.unanswered)
        return job_id, ended
    note_rules(conn, job_id, "rules_at", ())
    matched = count_matches() if scope is None else {}
    losing = dropped(conn, instance, rules, matched)
    if scope is None:
        for i in facts.asks:
            rep.add(f"{SAYS_KEY}r{i}", 0)  # none at all is worth showing too
    row = job_row(conn, job_id)
    fresh = row["batch"] == 0 or was_continued(row)
    if live and fresh:
        try:
            cached = runner.guard(lambda: client.album_ids())
            with tx(conn):
                for title, aid in _albums_cached(conn, instance).items():
                    if aid not in cached:
                        conn.execute(
                            "DELETE FROM album_ids WHERE instance = ? AND value = ?",
                            (instance, title),
                        )
            everyone = all_assets() if scope is None else []
            changed = sum(1 for a, t in everyone if changes(a, t))
            if (
                not confirm_large
                and changed >= LARGE_MIN_ASSETS
                and changed > cfg.rails.large_change_ratio * max(1, len(everyone))
            ):
                raise RailTripped(PauseReason.CONFIRM_LARGE)
            if scope is None and losing and not (confirm_large and drop_asked()):
                note_rules(conn, job_id, "rules_at", losing)
                note_rules(conn, job_id, "losing_shown", losing)
                raise RailTripped(PauseReason.RULE_DROP)
        except RailTripped as trip:
            return job_id, runner.pause(trip.reason)
    if scope is not None:
        # The whole batch is planned before the first write.
        try:
            scope.observe(
                {
                    a: matching(rules, siftar_tags(a), t, shares_of(a, t), says(a))
                    for a, t in all_assets()
                    if not alone(a)
                    and not stopped(a)
                    and passed_over(a, t) is None
                    and not unsure(a, t)
                }
            )
        except RailTripped as trip:
            return job_id, runner.pause(trip.reason)
    elif rules.album_rules("adopt") or rules.album_rules("rename"):
        try:
            runner.guard(steps.adopt_and_rename)
        except RailTripped as trip:
            return job_id, runner.pause(trip.reason)
    if live and telling:
        known = _albums_cached(conn, instance).items()
        with tx(conn):
            note_albums(conn, instance, [a for t, a in known if t.casefold() in telling])
    if not live:
        note_rules(conn, job_id, "rules_losing", losing)

    kinds: dict[str, str] = {}
    size = cfg.siftar.batch_size

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        if scope is not None:
            some = [x for x in all_assets() if x[0] > (cursor or "")][:size]
            kinds.clear()
            kinds.update(some)
            return [a for a, _ in some], (some[-1][0] if len(some) == size else None)
        rows = conn.execute(
            "SELECT asset_id, type FROM assets WHERE instance = ? AND type IN ('image', 'video')"
            " AND asset_id > ? ORDER BY asset_id LIMIT ?",
            (instance, cursor or "", size),
        ).fetchall()
        kinds.clear()
        kinds.update((r["asset_id"], r["type"]) for r in rows)
        ids = [r["asset_id"] for r in rows]
        return ids, (ids[-1] if len(ids) == size else None)

    def album_id(title: str, batch: int) -> str:
        found = album_steps.find(_albums_cached(conn, instance), title)
        if found is not None:
            return found  # noted above, if its name may tell something
        aid = client.create_album(rules.album_prefix + title)
        now = utcnow()
        with tx(conn):
            conn.execute(
                "INSERT INTO album_ids(instance, value, album_id, created_at) VALUES (?, ?, ?, ?)",
                (instance, title, aid, now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO owned(instance, kind, object_id, job_id, created_at)"
                " VALUES (?, 'album', ?, ?, ?)",
                (instance, aid, job_id, now),
            )
            record(conn, job_id, batch, Change(instance, None, Action.ALBUM_CREATE, aid))
            if title.casefold() in telling:
                note_albums(conn, instance, [aid])
        rep.add("albums_created")
        return aid

    trashed = {"n": 0}

    def trash(asset_id: str, batch: int) -> None:
        """Into Immich's trash, once, never a favourite, within the per-run cap."""
        a = client.asset(asset_id)
        if a.isTrashed:
            rep.add("already_in_trash")
            return
        if a.isFavorite:
            rep.add("trash_skipped_favorite")
            return
        rep.add("assets_changed")
        if not live:
            rep.add("to_trash")
            return
        if trashed["n"] >= cfg.rails.destructive_cap:
            raise RailTripped(PauseReason.DESTRUCTIVE_CAP)
        budget.acquire()
        with tx(conn):
            client.trash([asset_id])
            record(
                conn,
                job_id,
                batch,
                Change(instance, asset_id, Action.ASSET_RETIRE, "rule", before=False, after=True),
            )
        trashed["n"] += 1
        rep.add("trashed")

    groups = bursts()

    def make_stack(ids: list[str], batch: int) -> None:
        """One stack from a burst, skipping items already stacked or trashed."""
        free = []
        top = None
        whole = min(ids) in dup_stacks  # a duplicate group: all of it, or none
        if whole and rank:
            ids = sorted(ids, key=lambda a: rank.get(a, 0))
        for aid in ids:
            a = client.asset(aid)
            if a.isTrashed:
                continue
            if a.stack is not None:
                rep.add("dup_already_stacked" if whole else "stack_already_stacked")
                if whole:
                    return
                continue
            free.append(aid)
            if top is None and a.isFavorite:
                top = aid
        if len(free) < 2:
            rep.add("stacks_skipped")
            return
        order = [top or free[0], *[a for a in free if a != (top or free[0])]]
        if whole:
            rep.add("dup_stacks_to_make" if not live else "dup_stacks_made")
        if not live:
            rep.add("stacks_to_make")
            rep.add("items_to_stack", len(order))
            return
        budget.acquire()
        with tx(conn):
            sid = client.create_stack(order)
            record(
                conn,
                job_id,
                batch,
                Change(instance, order[0], Action.STACK_CREATE, sid, before=None, after=order),
            )
        rep.add("stacks_made")
        rep.add("items_stacked", len(order))

    def work(asset_id: str, batch: int) -> None:
        if scope is not None:
            leave_guard.look(client, asset_id)
        if alone(asset_id):
            rep.add("assets_left_alone")
            return
        kind = kinds.get(asset_id, "image")
        why = passed_over(asset_id, kind)
        if why is not None:
            rep.add(why)
            return
        if scope is not None and later(asset_id, kind):
            scope.again(asset_id)
        if unsure(asset_id, kind):
            rep.add("assets_not_told")
            return
        if sharing and kind == "video" and siftar_tags(asset_id) and not shares_of(asset_id, kind):
            # Tagged before shares were kept: share rules skip it until a tag run.
            rep.add("videos_share_unknown")
        if asset_id in groups:
            make_stack(groups[asset_id], batch)
        if to_trash(asset_id, kinds.get(asset_id, "image")):
            trash(asset_id, batch)
            return
        if not live and not stopped(asset_id):
            rep.add(HITS_KEY + "all")
            tags, share = siftar_tags(asset_id), shares_of(asset_id, kind)
            for i in matching(by_itself, tags, kind, share, says(asset_id)):
                rep.add(f"{HITS_KEY}r{i}")
            for i in matching(rules, tags, kind, share, says(asset_id)):
                if rules.rules[i].when.more:
                    rep.add(f"{SAYS_KEY}r{i}")
        st = _State(client, asset_id)
        moved_from: set[str] = set()
        if steps.moves(asset_id):
            claimed = current_targets(
                conn, instance, asset_id, Action.ALBUM_ADD, Action.ALBUM_REMOVE
            )
            if live:
                album_steps.move(steps, asset_id, batch, claimed, st.albums(), album_id)
            else:
                srcs = {sid for sid, _ in steps.members[asset_id]}
                album_steps.move(steps, asset_id, batch, claimed, set(srcs), album_id)
                moved_from = srcs & claimed  # a dry run: as if they had moved
        titles, fields, conflicts, have, holds = plan(asset_id, kinds.get(asset_id, "image"))
        if moved_from:
            cached = album_steps.planned(conn, instance, rules)
            have = have - moved_from
            for sid, into in steps.members[asset_id]:
                if sid in moved_from:
                    have.add(album_steps.find(cached, into) or "new:" + into)
        rep.add("rule_conflicts", conflicts)
        n = changes(asset_id, kinds.get(asset_id, "image")) - steps.moves(asset_id)
        if moved_from:
            cached = album_steps.planned(conn, instance, rules)
            want = {album_steps.find(cached, t) or "new:" + t for t in titles}
            n = (
                len(want ^ have)
                + sum(1 for f, v in fields.items() if f not in holds or holds[f][1] != v)
                + sum(1 for f in holds if f not in fields)
            )
        if n == 0:
            rep.add("assets_unchanged")
            return
        rep.add("assets_changed")
        if not live:
            cached = album_steps.planned(conn, instance, rules)
            want = {album_steps.find(cached, t) or "new:" + t for t in titles}
            rep.add("album_adds", len(want - have))
            rep.add("album_removes", len(have - want))
            rep.add(
                "fields_set",
                sum(1 for f, v in fields.items() if f not in holds or holds[f][1] != v),
            )
            rep.add("fields_restored", sum(1 for f in holds if f not in fields))
            return

        if titles:
            client.may_change(asset_id)  # before an album is made for it
        adding = only_adds(asset_id)
        budget.acquire()  # may wait a while, so look once more
        if safety.held(conn, instance, asset_id) or safety_flagged(conn, instance, asset_id):
            titles, fields, adding = set(), {}, False
        want = {album_id(t, batch) for t in titles}
        if adding:
            want |= have
        for aid in sorted(want - have):
            if aid in st.albums():
                rep.add("album_already_in")  # the user put it there; not claimed
                continue
            with tx(conn):
                client.add_to_album(aid, asset_id)
                record(
                    conn,
                    job_id,
                    batch,
                    Change(instance, asset_id, Action.ALBUM_ADD, aid, before=False, after=True),
                )
            rep.add("album_adds")
        for aid in sorted(have - want):
            on = aid in st.albums()
            with tx(conn):
                if on:
                    client.remove_from_album(aid, asset_id)
                record(
                    conn,
                    job_id,
                    batch,
                    Change(instance, asset_id, Action.ALBUM_REMOVE, aid, before=on, after=False),
                )
            rep.add("album_removes" if on else "album_gone_already")

        for f, v in sorted(fields.items()):
            held = holds.get(f)
            if held is not None and held[1] == v:
                continue
            cur = st.field(f)
            if held is None and cur == v:
                continue  # already so; not Siftar's doing, so not held
            if held is not None and cur != held[1]:
                _drop_hold(conn, instance, asset_id, f)
                rep.add("fields_user_changed")
                continue
            original = cur if held is None else held[0]
            with tx(conn):
                client.update_asset(asset_id, **{FIELDS[f]: v})
                record(
                    conn,
                    job_id,
                    batch,
                    Change(instance, asset_id, Action.ASSET_UPDATE, f, before=cur, after=v),
                )
                conn.execute(
                    "INSERT INTO holds(instance, asset_id, field, original, value, job_id)"
                    " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(instance, asset_id, field)"
                    " DO UPDATE SET value = excluded.value, job_id = excluded.job_id",
                    (instance, asset_id, f, json.dumps(original), json.dumps(v), job_id),
                )
            rep.add("fields_set")
        for f, (original, value) in sorted(holds.items()):
            if f in fields:
                continue
            cur = st.field(f)
            if cur != value:
                _drop_hold(conn, instance, asset_id, f)
                rep.add("fields_user_changed")
                continue
            with tx(conn):
                client.update_asset(asset_id, taking_off=True, **{FIELDS[f]: original})
                record(
                    conn,
                    job_id,
                    batch,
                    Change(instance, asset_id, Action.ASSET_UPDATE, f, before=cur, after=original),
                )
                _drop_hold(conn, instance, asset_id, f)
            rep.add("fields_restored")

    def remaining(cursor: str | None) -> int:
        if scope is not None:
            return sum(1 for a, _ in all_assets() if a > (cursor or ""))
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM assets WHERE instance = ? AND type IN ('image', 'video')"
                " AND asset_id > ?",
                (instance, cursor or ""),
            ).fetchone()[0]
        )

    result = runner.run(fetch, work, remaining=remaining)
    if live and scope is None and result.state is JobState.DONE:
        note_matches(conn, instance, rules, matched)
    return job_id, result


def _note_tags(
    conn: sqlite3.Connection, cfg: Config, instance: str, job_id: int, layer: tag_layer.Layer
) -> None:
    """Which tag setup a full run started with, dry or real, so rules on new
    uploads can tell whether it changed since. A run that goes on with what
    it began keeps its note; one written from the page has its dry run's
    until here."""
    row = job_row(conn, job_id)
    params = json.loads(row["params"] or "{}")
    if begun(row):
        return
    params["tags"] = tag_rules_version(conn, cfg.tagging.mapping, instance, layer)
    with tx(conn):
        conn.execute(
            "UPDATE jobs SET params = ? WHERE id = ?",
            (json.dumps(params, sort_keys=True), job_id),
        )


def _drop_hold(conn: sqlite3.Connection, instance: str, asset_id: str, field: str) -> None:
    conn.execute(
        "DELETE FROM holds WHERE instance = ? AND asset_id = ? AND field = ?",
        (instance, asset_id, field),
    )
