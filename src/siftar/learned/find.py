"""The worker's side of "What am I missing?". It writes nothing to Immich.

The search (step ``find``) walks the photos of one server. One is taken if

* every active model of the tag mapping has looked at it (those that skip its
  style aside). Others only wait for a look, and are counted,
* it passes the child-safety check of the accuracy check (check/gate.py) and
  isn't on the leave-alone list, and
* the ordinary tag plan gives it no tag (or at most two, if asked).

Only those photos, and a few hundred ordinary ones to compare with, go to
Immich's machine-learning service. Then group.py finds the piles.

The other step (``look``) gets a few of a pile's photos ready for the marking
screen, the way ask.py does for an own tag.

Params and report hold numbers only.
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
from pathlib import Path

import numpy as np

from ..check import gate
from ..config import Config
from ..db import tx, utcnow
from ..failures import AssetFault, ErrorCode, SiftarError
from ..immich.client import ImmichClient
from ..instances import verify
from ..inventory import seen_since
from ..jobs import ALL, JobResult, JobRunner, RunnerLimits, begun, job_row
from ..leave import guard as leave_guard
from ..leave import store as leave
from ..models.store import ModelStore
from ..rails import KillSwitch
from ..routing.clip import MlClient
from ..scoring.job import NO_FILTER, StyleFilter, style_filter
from ..scoring.labels import model_labels
from ..tagging import safety
from ..tagging.job import _Planner, model_categories, model_versions, sound_models
from ..tagging.vocab import load_mapping
from . import group, piles
from . import store as lstore
from .ask import Round, run_ask_job
from .embed import Embeddings, clip_key, ml_for, tidy
from .job import LearnedScorer

USUAL = 300  # ordinary photos to compare with
GROUPING = "g:"  # the cursor once every photo was looked at


def run_piles_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    job_id: int,
    *,
    ml: MlClient | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    params = json.loads(job_row(conn, job_id)["params"] or "{}")
    if "round" in params:
        return run_ask_job(
            conn, cfg, instance, client, job_id, part_of=Look, sleep=sleep, clock=clock
        )
    own = ml is None
    ml = ml or ml_for(cfg, instance)
    try:
        return _find(
            conn, cfg, instance, client, job_id, int(params["most"]), ml, sleep=sleep, clock=clock
        )
    finally:
        if own:
            ml.close()


def _find(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    job_id: int,
    most: int,
    ml: MlClient,
    *,
    sleep,  # noqa: ANN001
    clock,  # noqa: ANN001
) -> tuple[int, JobResult]:
    kw = {k: v for k, v in (("sleep", sleep), ("clock", clock)) if v is not None}

    def probe_up() -> None:
        client.ping()
        ml.ping()

    runner = JobRunner(
        conn,
        job_id,
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
        breaker=ml.breaker,
        limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
        before_batch=lambda: verify(conn, instance, client),
        probe=probe_up,
        **kw,
    )
    reason = leave_guard.begin(conn, instance, client, runner)
    if reason is not None:
        return job_id, runner.pause(reason)
    tidy(conn, instance, cfg.routing.clip_model)
    if not begun(job_row(conn, job_id)):
        with tx(conn):
            conn.execute("DELETE FROM pile_candidates WHERE instance = ?", (instance,))
    part = _Search(conn, cfg, instance, client, ml, runner, job_id, most)
    return job_id, runner.run(part.fetch, part.work, remaining=part.remaining)


class _Search:
    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        instance: str,
        client: ImmichClient,
        ml: MlClient,
        runner: JobRunner,
        job_id: int,
        most: int,
    ) -> None:
        self.conn, self.cfg, self.instance, self.runner = conn, cfg, instance, runner
        self.job_id, self.most = job_id, most
        self.between = runner.between  # while grouping, one that also rests
        self.size = cfg.siftar.batch_size
        self.since = seen_since(conn, instance)
        self.list_version = leave.version(conn, instance)
        try:
            mapping = load_mapping(cfg.tagging.mapping)
        except (OSError, ValueError):
            raise SiftarError(ErrorCode.MAPPING) from None
        versions = model_versions(conn, mapping)
        self.models = gate.fingerprint(conn, mapping)
        self.need = gate.safety_set(cfg, versions)
        self.planner = _Planner(
            conn,
            cfg,
            instance,
            mapping,
            versions,
            model_categories(cfg, versions) if mapping.categories else None,
        )
        self.emb = Embeddings(conn, instance, cfg.routing.clip_model, client, ml)
        self.looks = self._looks()
        # Own tags that are on. A new photo may not have their score yet.
        self.own = LearnedScorer.for_active(conn, instance, self.emb)
        self.cutoff = {a.model: a.threshold for a in lstore.active(conn, instance)}
        self.taught = {
            r["asset_id"]
            for r in conn.execute(
                "SELECT e.asset_id FROM learned_examples e JOIN learned_tags t"
                " ON t.id = e.learned_id WHERE t.instance = ? AND e.close = 0",
                (instance,),
            )
        }
        photos = self._left("")
        self.share = min(1.0, USUAL / photos) if photos else 1.0

    # -- which photos ---------------------------------------------------------------

    def _looks(self) -> list[tuple[str, str, StyleFilter]]:
        """The mapping's models that look at photos, and which styles they skip."""
        versions = self.planner.versions
        store = ModelStore(self.cfg.models.dir)
        out = []
        for name, ver in sorted(versions.items()):
            if name in sound_models(self.cfg, {name: ver}):
                continue
            try:
                m = store.get_manifest(name, ver)
                flt = style_filter(self.cfg, m, model_labels(store, m)[0])
            except (KeyError, OSError, ValueError, TypeError, SiftarError):
                flt = NO_FILTER  # can't be read: it must have looked at every photo
            out.append((name, ver, flt))
        return out

    def _looked(self, asset_id: str) -> bool:
        """ "No tag" must mean that every model looked and found none."""
        have = {
            (r["model"], r["model_version"])
            for r in self.conn.execute(
                "SELECT model, model_version FROM scores WHERE instance = ? AND asset_id = ?",
                (self.instance, asset_id),
            )
        }
        for name, ver, flt in self.looks:
            if (name, ver) in have:
                continue
            if not flt.active or self._in_style(asset_id, flt):
                return False
        return True

    def _in_style(self, asset_id: str, flt: StyleFilter) -> bool:
        cond, args = flt.sql()
        return (
            self.conn.execute(
                f"SELECT 1 FROM assets a WHERE a.instance = ? AND a.asset_id = ?{cond}",  # noqa: S608
                (self.instance, asset_id, *args),
            ).fetchone()
            is not None
        )

    def _clear(self, asset_id: str) -> bool:
        return gate.clear(self.conn, self.instance, asset_id, self.need or {})

    def _usual(self, asset_id: str) -> bool:
        """The same few hundred each time, spread evenly over the library."""
        n = int.from_bytes(hashlib.sha256(asset_id.encode()).digest()[:8])
        return n / 2**64 < self.share

    def _own_tags(self, asset_id: str, vec: np.ndarray) -> int:
        """Own tags that fit it but aren't in its scores yet."""
        return sum(
            float(p.scores(vec)[0]) >= self.cutoff[m] for m, _, p in self.own.missing(asset_id)
        )

    # -- the job's batches -------------------------------------------------------------

    def _page(self, after: str, size: int) -> list[str]:
        return [
            r["asset_id"]
            for r in self.conn.execute(
                "SELECT asset_id FROM assets WHERE instance = ? AND type = 'image'"
                " AND status != 'parked' AND seen_at >= ? AND asset_id > ?"
                " ORDER BY asset_id LIMIT ?",
                (self.instance, self.since, after, size),
            )
        ]

    def _left(self, after: str) -> int:
        return len(self._page(after, ALL))

    def remaining(self, cursor: str | None) -> int:
        if self.need is None or cursor == GROUPING:
            return 0
        return self._left(cursor or "")

    def fetch(self, cursor: str | None) -> tuple[list[str], str | None]:
        if self.need is None:
            self._save([], code="no_safety_model")
            return [], None
        if cursor == GROUPING:
            with self.runner.paced() as self.between:
                self._group()
            return [], None
        ids = self._page(cursor or "", self.size)
        return ids, (ids[-1] if len(ids) == self.size else GROUPING)

    def work(self, asset_id: str, batch: int) -> None:
        add = self.runner.report.add
        if not self._looked(asset_id):
            add("photos_waiting_for_a_look")
            return
        if not self._clear(asset_id):
            if safety.left_alone(self.conn, self.instance, asset_id):
                add("assets_left_alone")
            else:
                add("pictures_kept_back_for_safety")
            return
        usual = self._usual(asset_id)
        tags = len(self.planner.plan(asset_id).tags)
        untagged = tags <= self.most and asset_id not in self.taught
        if not (usual or untagged):
            add("photos_with_tags")
            return
        try:
            mat, fetched = self.emb.get_frames(asset_id)
        except (AssetFault, ValueError):
            add("items_unreadable")
            return
        add("embeddings_fetched" if fetched else "embeddings_reused")
        untagged = untagged and tags + self._own_tags(asset_id, mat[0]) <= self.most
        add("photos_without_tags" if untagged else "photos_with_tags")
        with tx(self.conn):
            self.conn.execute(
                "INSERT OR REPLACE INTO pile_candidates(instance, asset_id, untagged, usual)"
                " VALUES (?, ?, ?, ?)",
                (self.instance, asset_id, int(untagged), int(usual)),
            )

    # -- grouping ------------------------------------------------------------------------

    def _candidates(self, which: str) -> list[str]:
        """Checked again: a lot can have happened since the first ones were taken."""
        rows = self.conn.execute(
            f"SELECT asset_id FROM pile_candidates WHERE instance = ? AND {which} = 1"  # noqa: S608
            " ORDER BY asset_id",
            (self.instance,),
        ).fetchall()
        out = []
        for i, r in enumerate(rows):
            if i % 500 == 0:
                self.between()
            if self._clear(r["asset_id"]):
                out.append(r["asset_id"])
        return out

    def _vectors(self, ids: list[str]) -> tuple[list[str], np.ndarray]:
        """Those that have a vector, a few at a time to keep the memory down."""
        have: list[str] = []
        rows: list[np.ndarray] = []
        for i in range(0, len(ids), 1000):
            self.between()
            got = self.emb.many(ids[i : i + 1000])
            mine = [a for a in ids[i : i + 1000] if a in got]
            have += mine
            if mine:
                rows.append(np.stack([got[a] for a in mine]).astype(np.float32))
        return have, np.concatenate(rows) if rows else np.empty((0, 1), dtype=np.float32)

    def _group(self) -> None:
        ids = self._candidates("untagged")
        rng = random.Random(self.job_id)  # noqa: S311 - a stable sample, not a secret
        part = ids
        if len(ids) > group.MAX_COMPARED:
            part = sorted(rng.sample(ids, group.MAX_COMPARED))
        usual, x = self._vectors(self._candidates("usual"))
        part, y = self._vectors(part)
        if not part:
            self._save([], photos=len(ids))
            return
        # Too few ordinary photos to go by (a tiny library): the photos themselves.
        mean = group.usual(x if len(usual) >= group.MIN_PILE else y)
        hidden = self._hidden()
        found = group.find(
            y,
            mean,
            seed=self.job_id,
            pause=self.between,
            most=group.MAX_PILES + len(hidden),
        )
        del y
        mine = [[part[i] for i in p.items] for p in found]
        close = [{part[i] for i in p.close} for p in found]
        more = [0] * len(found)
        rest = sorted(set(ids) - set(part)) if found else []
        for i in range(0, len(rest), 1000):
            some, z = self._vectors(rest[i : i + 1000])
            if not some:
                continue
            at, near = group.place(z, mean, found)
            for n, a in enumerate(some):
                for p in np.flatnonzero(near[n]).tolist():
                    close[p].add(a)
                if at[n] >= 0:
                    mine[at[n]].append(a)
                    more[at[n]] += 1
        out = []
        for p, items, near_it, extra in zip(found, mine, close, more, strict=True):
            if any(len(h & set(items)) * 2 > len(items) for h in hidden):
                continue  # one the operator said is not useful
            first = self._typical_first(items, mean, p)
            out.append((first, near_it - set(items), p.different + extra))
        self._save(out[: group.MAX_PILES], photos=len(ids), compared=len(part))

    def _typical_first(self, items: list[str], mean: np.ndarray, p: group.Pile) -> list[str]:
        have, x = self._vectors(items)
        like = group.away(x, mean) @ p.middle
        return [have[i] for i in np.argsort(-like, kind="stable").tolist()]

    def _hidden(self) -> list[set[str]]:
        out: dict[int, set[str]] = {}
        for r in self.conn.execute(
            "SELECT i.pile_id, i.asset_id FROM pile_items i JOIN piles p ON p.id = i.pile_id"
            " WHERE p.instance = ? AND p.hidden = 1 AND i.close = 0",
            (self.instance,),
        ):
            out.setdefault(r["pile_id"], set()).add(r["asset_id"])
        return list(out.values())

    def _save(
        self,
        found: list[tuple[list[str], set[str], int]],
        *,
        photos: int = 0,
        compared: int = 0,
        code: str | None = None,
    ) -> None:
        """Replace the last search's piles with these, all at once."""
        with tx(self.conn):
            piles._delete(self.conn, piles._piles(self.conn, self.instance, hidden=False))
            piles._delete_search(self.conn, self.instance)
            for n, (items, close, different) in enumerate(found, 1):
                pid = self.conn.execute(
                    "INSERT INTO piles(instance, number, different) VALUES (?, ?, ?)",
                    (self.instance, n, different),
                ).lastrowid
                self.conn.executemany(
                    "INSERT INTO pile_items(pile_id, asset_id, ord, close) VALUES (?, ?, ?, ?)",
                    [
                        *((pid, a, i, 0) for i, a in enumerate(items)),
                        *((pid, a, len(items), 1) for a in sorted(close)),
                    ],
                )
            self.conn.execute(
                "INSERT INTO pile_searches(instance, job_id, code, models, clip, list, most,"
                " photos, compared, waiting, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    self.instance,
                    self.job_id,
                    code or (None if found else "no_piles"),
                    self.models,
                    clip_key(self.cfg.routing.clip_model),
                    self.list_version,
                    self.most,
                    photos,
                    compared,
                    self.runner.report["photos_waiting_for_a_look"],
                    utcnow(),
                ),
            )
        self.runner.report.add("piles_found", len(found))


class Look(Round):
    """A few photos of a pile: from the most typical to the least, so that they
    show how mixed it is."""

    ask = 12
    draw = 18

    def _pick(self) -> None:
        ids = [
            r["asset_id"]
            for r in self.conn.execute(
                "SELECT asset_id FROM pile_items WHERE pile_id = ? AND close = 0"
                " AND answer IS NULL ORDER BY ord",
                (self.pile,),
            )
        ]
        at = {a: i for i, a in enumerate(ids)}
        spread = np.linspace(0, len(ids) - 1, min(self.ask, len(ids))).round().astype(int)
        first = [ids[i] for i in dict.fromkeys(spread.tolist())]
        rest = sorted(set(ids) - set(first))
        self.rng.shuffle(rest)
        picked: list[str] = []
        for a in self._usable(first + rest, []):
            picked.append(a)
            if len(picked) == self.draw:
                break
        self._save(sorted(picked[: self.ask], key=at.__getitem__), picked[self.ask :])
