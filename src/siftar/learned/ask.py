"""The worker's side of yes or no: pick the least sure pictures, fetch them.

It goes by the scores the tag's version already stored, so no model runs. The
pictures nearest the version's cutoff are the ones it is least sure about:
half are picked from just over it and half from just under. The tag's own
examples, pictures answered before and near copies of one already picked are
passed over. Then each preview is fetched, shrunk and put in the RAM disk.

A round about a pile without a name works the same way, with other pictures
(find.py).

The child-safety check runs at both steps (check/gate.py), and the
leave-alone list is read first. It writes nothing to Immich. The job's params
hold numbers only, and its report holds counts.
"""

from __future__ import annotations

import json
import random
import secrets
import sqlite3
import zlib
from collections.abc import Iterator
from pathlib import Path

import numpy as np

from ..check import gate, pictures
from ..config import Config
from ..db import tx, utcnow
from ..failures import AssetFault, ErrorCode, SiftarError
from ..immich.client import ImmichClient
from ..instances import verify
from ..jobs import JobKind, JobResult, JobRunner, JobState, RunnerLimits, job_row, set_state
from ..leave import guard as leave_guard
from ..rails import KillSwitch
from ..safelog import Report
from ..tagging import safety
from ..tagging.job import model_versions
from ..tagging.vocab import load_mapping
from . import LABEL, answers, model_name
from . import store as lstore
from .embed import Embeddings

# Two pictures whose embeddings are this close (cosine) count as the same shot.
NEAR = 0.97


def run_ask_job(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    job_id: int,
    *,
    rng: random.Random | None = None,
    part_of: type[Round] | None = None,
    sleep=None,  # noqa: ANN001 - injectable for tests
    clock=None,  # noqa: ANN001
) -> tuple[int, JobResult]:
    job = job_row(conn, job_id)
    try:
        rnd = answers.round_row(conn, int(json.loads(job["params"])["round"]))
    except KeyError:
        rnd = None
    if rnd is None or rnd["job_id"] != job_id:
        # The round is gone (or its number is another one's by now): nothing to do.
        set_state(conn, job_id, JobState.DONE)
        return job_id, JobResult(JobState.DONE, None, Report(JobKind(job["kind"])))
    if rnd["instance"] != instance:
        raise SiftarError(ErrorCode.INVARIANT)
    kw = {k: v for k, v in (("sleep", sleep), ("clock", clock)) if v is not None}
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
    part = (part_of or Round)(conn, cfg, client, rnd, runner, rng or random.SystemRandom())
    result = runner.run(part.fetch, part.work, remaining=part.remaining)
    if result.state is JobState.DONE:
        part.finish()
    return job_id, result


class Round:
    ask = answers.ASK
    draw = answers.DRAW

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
        self.lid: int = rnd["learned_id"]
        self.pile: int = rnd["pile_id"]
        self.version: int = rnd["version"]
        self.instance: str = rnd["instance"]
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

    # -- picking ----------------------------------------------------------------------

    def _prepare(self) -> None:
        trouble = pictures.problem(self.folder)
        if trouble is not None:
            self.code = trouble
            return
        try:
            mapping = load_mapping(self.cfg.tagging.mapping)
        except (OSError, ValueError):
            raise SiftarError(ErrorCode.MAPPING) from None
        need = gate.safety_set(self.cfg, model_versions(self.conn, mapping))
        if need is None:
            self.code = "no_safety_model"
            return
        self.need = need
        with tx(self.conn):
            self.conn.execute(
                "UPDATE teach_rounds SET models = ?, safety = ? WHERE id = ?",
                (gate.fingerprint(self.conn, mapping), json.dumps(need, sort_keys=True), self.id),
            )

    def _least_sure(self) -> tuple[list[str], list[str]]:
        """Scored pictures without an answer, nearest the cutoff first: those
        at or over it, and those under it."""
        v = lstore.version_row(self.conn, self.lid, self.version)
        at = float(v["threshold"])
        over: list[tuple[float, str]] = []
        under: list[tuple[float, str]] = []
        for r in self.conn.execute(
            "SELECT s.asset_id, s.output FROM scores s JOIN assets a ON a.instance = s.instance"
            " AND a.asset_id = s.asset_id WHERE s.instance = ? AND s.model = ?"
            " AND s.model_version = ? AND a.type = 'image' AND a.status != 'parked'"
            " AND NOT EXISTS (SELECT 1 FROM teach_answers t WHERE t.learned_id = ?"
            "   AND t.asset_id = s.asset_id)",
            (self.instance, model_name(self.lid), f"w{v['weights']}", self.lid),
        ):
            s = float(json.loads(zlib.decompress(r["output"]))["s"].get(LABEL, 0.0))
            (over if s >= at else under).append((abs(s - at), r["asset_id"]))
        return [a for _, a in sorted(over)], [a for _, a in sorted(under)]

    def _pick(self) -> None:
        from .job import examples_of

        t = lstore.row(self.conn, self.lid)
        mine = set(self.runner.guard(lambda: examples_of(self.conn, self.client, t, ("image",))))
        # In turn from each side, whatever was passed over on the other.
        seen: list[np.ndarray] = []
        over, under = (
            self._usable([a for a in side if a not in mine], seen) for side in self._least_sure()
        )
        picked: list[str] = []
        while len(picked) < self.draw:
            pair = [a for a in (next(over, None), next(under, None)) if a is not None]
            if not pair:
                break
            picked += pair[: self.draw - len(picked)]
        # In random order, so nobody can tell which side of the cutoff comes
        # next. The stand-ins stay last.
        first, rest = picked[: self.ask], picked[self.ask :]
        self.rng.shuffle(first)
        self._save(first, rest)

    def _usable(self, ids: list[str], seen: list[np.ndarray]) -> Iterator[str]:
        """Those that may be shown, near copies of one that was ``seen`` passed over."""
        emb = Embeddings(self.conn, self.instance, self.cfg.routing.clip_model)
        for i, a in enumerate(ids):
            if i % 500 == 0:
                self.runner.kill.check()
            if not self._clear(a):
                continue
            v = emb.many([a]).get(a)
            if v is not None:
                v = v / (float(np.linalg.norm(v)) or 1.0)
                if any(float(v @ s) >= NEAR for s in seen):
                    self.runner.report.add("near_copies_passed_over")
                    continue
                seen.append(v)
            yield a

    def _save(self, first: list[str], rest: list[str]) -> None:
        if not first:
            self.code = "nothing_to_ask"
        with tx(self.conn):
            self.conn.executemany(
                "INSERT INTO teach_items(round_id, asset_id, ord, state) VALUES (?, ?, ?, 'wait')",
                [(self.id, a, i) for i, a in enumerate(first + rest)],
            )
            self.conn.execute("UPDATE teach_rounds SET state = 'fetching' WHERE id = ?", (self.id,))
        self.sampling = False

    def _clear(self, asset_id: str) -> bool:
        ok = gate.clear(self.conn, self.instance, asset_id, self.need)
        if not ok and safety.left_alone(self.conn, self.instance, asset_id):
            self.runner.report.add("assets_left_alone")
        elif not ok:
            self.runner.report.add("pictures_kept_back_for_safety")
        return ok

    # -- the job's batches ---------------------------------------------------------------

    def fetch(self, cursor: str | None) -> tuple[list[str], str | None]:
        if self.code is None and self.sampling:
            self._pick()
        if self.code is not None:
            return [], None
        rows = self.conn.execute(
            "SELECT id, ord FROM teach_items WHERE round_id = ? AND state = 'wait' AND ord > ?"
            " ORDER BY ord LIMIT ?",
            (self.id, int(cursor) if cursor else -1, self.size),
        ).fetchall()
        return [str(r["id"]) for r in rows], (
            str(rows[-1]["ord"]) if len(rows) == self.size else None
        )

    def remaining(self, cursor: str | None) -> int | None:
        if self.code is not None:
            return 0
        if self.sampling:
            return None
        n = self.conn.execute(
            "SELECT COUNT(*) FROM teach_items WHERE round_id = ? AND state = 'wait'", (self.id,)
        )
        return int(n.fetchone()[0])

    def work(self, one: str, batch: int) -> None:
        it = answers.item_row(self.conn, int(one))
        ready = self.conn.execute(
            "SELECT COUNT(*) FROM teach_items WHERE round_id = ? AND ord < ?"
            " AND state IN ('ready', 'done')",
            (self.id, it["ord"]),
        ).fetchone()[0]
        if ready >= self.ask:
            self._set(it["id"], "dropped", None)  # a stand-in that isn't needed
            return
        try:
            leave_guard.look(self.client, it["asset_id"])
            if not self._clear(it["asset_id"]):
                self._set(it["id"], "dropped", None)
                return
            data = pictures.shrink(self.client.preview(it["asset_id"]))
        except AssetFault:
            # Not the item's failure in the usual sense: it is only left out.
            self.runner.report.add("pictures_unreadable")
            self._set(it["id"], "dropped", None)
            return
        token = secrets.token_urlsafe(24)
        self._set(it["id"], "wait", token)  # saved first: tidy() deletes unknown files
        pictures.put(self.folder, token, data)
        self._set(it["id"], "ready", token)
        self.runner.report.add("pictures_ready")

    def _set(self, item_id: int, state: str, token: str | None) -> None:
        with tx(self.conn):
            self.conn.execute(
                "UPDATE teach_items SET state = ?, token = ? WHERE id = ?", (state, token, item_id)
            )

    def finish(self) -> None:
        if self.code is not None:
            answers.close(self.conn, self.cfg, self.id, self.code)
            return
        with tx(self.conn):
            # Whatever Immich never answered for is left out.
            self.conn.execute(
                "UPDATE teach_items SET state = 'dropped', token = NULL"
                " WHERE round_id = ? AND state = 'wait'",
                (self.id,),
            )
            self.conn.execute(
                "UPDATE teach_rounds SET state = 'ready', ready_at = ? WHERE id = ?",
                (utcnow(), self.id),
            )
