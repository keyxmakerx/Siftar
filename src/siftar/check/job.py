"""The worker's side of the accuracy check: draw a round, fetch its pictures.

First it walks every scored picture and draws the sample (see sample.py).
Nothing is fetched in that part. Then it fetches the preview of each drawn
picture, shrinks it and puts it in the RAM disk. The child-safety check runs
at both steps (gate.py). It writes nothing to Immich.

The job's params hold the round's number only, and its report holds counts.
"""

from __future__ import annotations

import json
import random
import secrets
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

from ..config import Config
from ..db import tx, utcnow
from ..failures import AssetFault, ErrorCode, SiftarError
from ..immich.client import ImmichClient
from ..instances import verify
from ..jobs import JobResult, JobRunner, JobState, RunnerLimits, job_row
from ..leave import guard as leave_guard
from ..rails import KillSwitch
from ..tagging import safety, scores
from ..tagging.job import _Planner, model_categories, model_versions
from ..tagging.plan import Resolver
from ..tagging.safety import flagged, indicates_minor
from ..tagging.vocab import load_mapping
from . import gate, pictures, store
from .sample import MARGIN, MAX_SOURCES, Drawn, Reservoir, Source, draw_tag

QUICK_ASK = 100  # questions in a quick round
QUICK_DRAW = 130  # drawn, so ones that can't be fetched have a stand-in
_FETCH = "~"  # cursor of the second part; sorts after every asset id


def run_check_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    job_id: int,
    *,
    rng: random.Random | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    rid = int(json.loads(job_row(conn, job_id)["params"])["round"])
    rnd = store.round_row(conn, rid)
    if rnd["instance"] != instance:
        raise SiftarError(ErrorCode.INVARIANT)
    kw = {k: v for k, v in (("sleep", sleep), ("clock", clock)) if v is not None}
    if rnd["state"] == "sampling":
        # The sample is drawn in memory. A run that was cut off starts it again.
        with tx(conn):
            conn.execute(
                "UPDATE jobs SET cursor = NULL, batch = 0, counters = '{}' WHERE id = ?", (job_id,)
            )
    runner = JobRunner(
        conn,
        job_id,
        kill=KillSwitch(Path(cfg.siftar.data_dir), conn),
        breaker=client.breaker,
        limits=RunnerLimits(retry_schedule_s=tuple(cfg.retry.schedule_s)),
        before_batch=lambda: verify(conn, instance, client),
        probe=client.ping,
        **kw,
    )
    # Pictures are about to be shown: the leave-alone list must be read first.
    reason = leave_guard.begin(conn, instance, client, runner)
    if reason is not None:
        return job_id, runner.pause(reason)
    part = _Round(conn, cfg, client, rnd, runner, rng or random.SystemRandom())
    result = runner.run(part.fetch, part.work, remaining=part.remaining)
    if result.state is JobState.DONE:
        part.finish()
    return job_id, result


class _Round:
    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Config,
        client: ImmichClient,
        rnd: sqlite3.Row,
        runner: JobRunner,
        rng: random.Random,
    ) -> None:
        self.conn, self.cfg, self.client, self.runner, self.rng = conn, cfg, client, runner, rng
        self.id: int = rnd["id"]
        self.instance: str = rnd["instance"]
        self.kind: str = rnd["kind"]
        self.tag: str | None = rnd["tag"]
        self.sampling: bool = rnd["state"] == "sampling"
        self.code: str | None = None  # why there is nothing to show
        self.folder = cfg.check.pictures_dir
        self.need: dict[str, str] = json.loads(rnd["safety"] or "{}")
        self.size = cfg.siftar.batch_size
        if self.sampling:
            self._prepare()
        elif rnd["state"] == "closed":
            self.code = "stopped"
        elif not gate.round_current(conn, cfg, rnd):
            self.code = "models_changed"

    # -- drawing the sample -----------------------------------------------------------

    def _prepare(self) -> None:
        trouble = pictures.problem(self.folder)
        if trouble is not None:
            self.code = trouble
            return
        try:
            mapping = load_mapping(self.cfg.tagging.mapping)
        except (OSError, ValueError):
            raise SiftarError(ErrorCode.MAPPING) from None
        versions = model_versions(self.conn, mapping)
        need = gate.safety_set(self.cfg, versions)
        if need is None:
            self.code = "no_safety_model"
            return
        self.need = need
        cats = model_categories(self.cfg, versions) if mapping.categories else None
        self.planner = _Planner(self.conn, self.cfg, self.instance, mapping, versions, cats)
        self.resolver = Resolver(self.planner.mapping, self.planner.layer)
        self.pool: Reservoir[tuple[str, str, tuple[str, ...]]] = Reservoir(QUICK_DRAW, self.rng)
        self.tags: Counter[str] = Counter()
        self.sources: dict[tuple[str, str], Source] = {}
        with tx(self.conn):
            self.conn.execute(
                "UPDATE check_rounds SET models = ?, safety = ? WHERE id = ?",
                (gate.fingerprint(self.conn, mapping), json.dumps(need, sort_keys=True), self.id),
            )

    def _page(self, after: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT asset_id FROM assets WHERE instance = ? AND asset_id > ? AND type = 'image'"
            " AND status != 'parked' ORDER BY asset_id LIMIT ?",
            (self.instance, after, self.size),
        )
        return [r["asset_id"] for r in rows]

    def fetch(self, cursor: str | None) -> tuple[list[str], str | None]:
        if self.code is not None:
            return [], None
        if self.sampling:
            if cursor != _FETCH:
                ids = self._page(cursor or "")
                return ids, ids[-1] if len(ids) == self.size else _FETCH
            self._draw()
        after = int(cursor[1:]) if cursor and cursor[1:].isdigit() else -1
        rows = self.conn.execute(
            "SELECT id, ord FROM check_items WHERE round_id = ? AND state = 'wait' AND ord > ?"
            " ORDER BY ord LIMIT ?",
            (self.id, after, self.size),
        ).fetchall()
        nxt = f"{_FETCH}{rows[-1]['ord']}" if len(rows) == self.size else None
        return [str(r["id"]) for r in rows], nxt

    def work(self, one: str, batch: int) -> None:
        if self.sampling:
            self._look(one)
        else:
            self._get(int(one))

    def remaining(self, cursor: str | None) -> int | None:
        if self.code is not None:
            return 0
        if not self.sampling:
            n = self.conn.execute(
                "SELECT COUNT(*) FROM check_items WHERE round_id = ? AND state = 'wait'",
                (self.id,),
            )
            return int(n.fetchone()[0])
        n = self.conn.execute(
            "SELECT COUNT(*) FROM assets WHERE instance = ? AND asset_id > ? AND type = 'image'"
            " AND status != 'parked'",
            (self.instance, cursor or ""),
        )
        return int(n.fetchone()[0])

    def _look(self, asset_id: str) -> None:
        if self.kind == store.QUICK:
            p = self.planner.plan(asset_id)
            if not p.tags or not self._clear(asset_id):
                return
            head = len(self.planner.parent) + 1
            for full in sorted(p.tags):
                self.tags[full[head:]] += 1
                self.pool.add((asset_id, full[head:], p.models.get(full, ())))
            return
        outs = scores.get(
            self.conn, self.instance, asset_id, self.planner.all_versions, self.planner.categories
        )
        if any(flagged(o.scores) for o in outs):
            return
        got: dict[tuple[str, str], tuple[float, float]] = {}
        for o in outs:
            for c in self.resolver.candidates(o, margin=MARGIN):
                if c.path == self.tag and not c.blocked and not indicates_minor(c.label):
                    got[(o.model, c.label)] = (c.score, c.threshold)
        if not got or not self._clear(asset_id):
            return
        for (model, label), (score, at) in got.items():
            src = self.sources.setdefault((model, label), Source(model, label, at))
            src.scored.append((score, asset_id))

    def _clear(self, asset_id: str) -> bool:
        ok = gate.clear(self.conn, self.instance, asset_id, self.need)
        if not ok and safety.left_alone(self.conn, self.instance, asset_id):
            self.runner.report.add("assets_left_alone")
        elif not ok:
            self.runner.report.add("pictures_kept_back_for_safety")
        return ok

    def _parts(self, tag: str) -> list[str]:
        merges = self.planner.layer.merges
        return sorted({tag, *(old for old, into in merges.items() if into == tag)})

    def _draw(self) -> None:
        """The sample is complete: save it, with the answers known from before."""
        info: dict[str, Any]
        if self.kind == store.QUICK:
            drawn = [(a, tag, 1.0, json.dumps(list(models))) for a, tag, models in self.pool.draw()]
            info = {
                "pairs": self.pool.seen,
                "tags": dict(self.tags),
                "judges": sorted(self.planner.judges),
            }
        else:
            srcs = sorted(self.sources.values(), key=lambda s: (-s.above, s.model, s.label))
            srcs = srcs[:MAX_SOURCES]
            got: list[Drawn] = draw_tag(srcs, self.rng)
            drawn = [
                (d.asset_id, self.tag or "", d.weight, json.dumps(d.scores, sort_keys=True))
                for d in got
            ]
            info = {
                "sources": [
                    {
                        "model": s.model,
                        "label": s.label,
                        "at": s.at,
                        "above": s.above,
                        **({"judge": True} if s.model in self.planner.judges else {}),
                    }
                    for s in srcs
                ]
            }
        if not drawn:
            self.code = "nothing_to_check"
        known = [
            store.known_answer(self.conn, self.instance, a, self._parts(tag))
            for a, tag, _, _ in drawn
        ]
        with tx(self.conn):
            for i, ((a, tag, weight, by_model), old) in enumerate(zip(drawn, known, strict=True)):
                self.conn.execute(
                    "INSERT INTO check_items(round_id, instance, asset_id, tag, parts, ord, weight,"
                    " by_model, state, answer, answered_at, carried)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        self.id,
                        self.instance,
                        a,
                        tag,
                        json.dumps(self._parts(tag)),
                        i,
                        weight,
                        by_model,
                        "wait" if old is None else "done",
                        old[0] if old else None,
                        old[1] if old else None,
                        0 if old is None else 1,
                    ),
                )
            self.conn.execute(
                "UPDATE check_rounds SET state = 'fetching', info = ? WHERE id = ?",
                (json.dumps(info, sort_keys=True), self.id),
            )
        self.sampling = False
        self.pool = Reservoir(0, self.rng)
        self.sources = {}

    # -- fetching the pictures -----------------------------------------------------------

    def _full(self, before: int) -> bool:
        """A quick round has all its questions before ``before``: the rest are
        stand-ins that aren't needed."""
        if self.kind != store.QUICK:
            return False
        n = self.conn.execute(
            "SELECT COUNT(*) FROM check_items WHERE round_id = ? AND ord < ?"
            " AND state IN ('ready', 'done')",
            (self.id, before),
        )
        return int(n.fetchone()[0]) >= QUICK_ASK

    def _get(self, item_id: int) -> None:
        it = store.item_row(self.conn, item_id)
        if self._full(it["ord"]):
            self._set(item_id, "dropped", None)
            return
        try:
            leave_guard.look(self.client, it["asset_id"])
            if not self._clear(it["asset_id"]):
                self._set(item_id, "dropped", None)
                return
            data = pictures.shrink(self.client.preview(it["asset_id"]))
        except AssetFault:
            # Not the item's failure in the usual sense: it is only left out.
            self.runner.report.add("pictures_unreadable")
            self._set(item_id, "dropped", None)
            return
        token = secrets.token_urlsafe(24)
        self._set(item_id, "wait", token)  # saved first: tidy() deletes unknown files
        pictures.put(self.folder, token, data)
        self._set(item_id, "ready", token)
        self.runner.report.add("pictures_ready")

    def _set(self, item_id: int, state: str, token: str | None) -> None:
        with tx(self.conn):
            self.conn.execute(
                "UPDATE check_items SET state = ?, token = ? WHERE id = ?", (state, token, item_id)
            )

    def finish(self) -> None:
        if self.code is not None:
            store.close(self.conn, self.cfg, self.id, self.code)
            return
        with tx(self.conn):
            # Whatever Immich never answered for is left out.
            self.conn.execute(
                "UPDATE check_items SET state = 'dropped', token = NULL"
                " WHERE round_id = ? AND state = 'wait'",
                (self.id,),
            )
            # So are answers taken over for stand-ins that weren't needed, or
            # pictures answered before would count too much.
            if self.kind == store.QUICK:
                self.conn.execute(
                    "UPDATE check_items SET state = 'dropped', answer = NULL WHERE round_id = ?"
                    " AND state = 'done' AND id NOT IN (SELECT id FROM check_items WHERE"
                    " round_id = ? AND state IN ('ready', 'done') ORDER BY ord LIMIT ?)",
                    (self.id, self.id, QUICK_ASK),
                )
            self.conn.execute(
                "UPDATE check_rounds SET state = 'ready', ready_at = ? WHERE id = ?",
                (utcnow(), self.id),
            )
