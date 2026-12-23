"""Learned tag jobs: check the examples, learn, and score items. Read-only.

None of these write to Immich. Checking the examples finds the tag or album
the operator named (by exact name, compared and dropped; only the id is
kept) and counts its items. A learn job embeds the examples and a seeded
random sample of other items, learns a probe, stores it as a new version
with its held-out counts, then scores every item with it. A score job only
scores items that the version has not scored yet (new uploads, say). The
tag itself is written later, by the ordinary tag job, once the operator has
turned a version on and a dry run has passed.

With words (the tag's phrase), the learn job also asks the ML service for the
phrase's text embedding, once, and the probe starts from it (see probe). The
embedding is used and dropped; the phrase is never in a report or job params.

Reports hold counts only. The tag's name, its words and the examples' name
never leave the database.
"""

from __future__ import annotations

import enum
import itertools
import json
import random
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import numpy as np

from .. import safelog
from ..config import Config
from ..db import tx, utcnow
from ..failures import AssetFault, ErrorCode, SiftarError
from ..immich.client import AssetType, ImmichClient
from ..instances import ensure_row, verify
from ..jobs import JobKind, JobMode, JobResult, JobRunner, RunnerLimits, create_job, job_row
from ..leave import guard as leave_guard
from ..rails import KillSwitch
from ..routing.clip import MlClient
from ..safelog import Event, Level, Ref, Report
from ..tagging import scores
from ..tagging.plan import FRAME_FLOOR, Frames
from . import LABEL, answers, model_name, probe
from . import store as lstore
from .embed import Embeddings, ml_for, tidy

MIN_EXAMPLES = 20
MAX_EXAMPLES = 5000
OTHERS_PER_EXAMPLE = 5
MIN_OTHERS = 200
MAX_OTHERS = 5000
PILE_ID = "pile"  # source_id of a tag made from a pile: there is nothing to look up

LEARNED_CHECKED = Event("learned.checked")
LEARNED_CHECK_FAILED = Event("learned.check_failed", Level.WARNING)
LEARNED_TRAINED = Event("learned.trained")


class TooFewExamples(SiftarError):
    code = ErrorCode.TOO_FEW_EXAMPLES


def _types(cfg: Config) -> tuple[str, ...]:
    return ("image", "video") if cfg.video.enabled else ("image",)


# -- checking the examples ---------------------------------------------------------


def _source_ids(client: ImmichClient, kind: str, name: str) -> list[str]:
    if kind == lstore.SourceKind.TAG.value:
        return client.tag_ids_named(name)
    return client.album_ids_named(name)


def example_ids(
    client: ImmichClient, kind: str, source_id: str, types: tuple[str, ...]
) -> list[str]:
    kw: dict[str, Any] = (
        {"tag_ids": [source_id]} if kind == lstore.SourceKind.TAG.value else {"album_id": source_id}
    )
    want = {AssetType.IMAGE.value if t == "image" else AssetType.VIDEO.value for t in types}
    out: list[str] = []
    for page, _ in client.iter_assets(page_size=500, **kw):
        out += [a.id for a in page if a.asset_type.value in want]
    return sorted(set(out))


def examples_of(
    conn: sqlite3.Connection, client: ImmichClient, t: sqlite3.Row, types: tuple[str, ...]
) -> list[str]:
    """The items a learned tag has as its examples: from its tag or album in
    Immich, or the photos of the pile it was made from, which only Siftar knows."""
    if t["source_kind"] != lstore.SourceKind.PILE.value:
        return example_ids(client, t["source_kind"], t["source_id"], types)
    return list(_pile_examples(conn, t["id"], t["instance"]))


def _pile_examples(conn: sqlite3.Connection, learned_id: int, instance: str) -> Iterator[str]:
    """Those that may be learned from, checked one by one."""
    rows = conn.execute(
        "SELECT asset_id FROM learned_examples WHERE learned_id = ? AND close = 0"
        " ORDER BY asset_id",
        (learned_id,),
    ).fetchall()
    return (r["asset_id"] for r in rows if answers.allowed(conn, instance, r["asset_id"]))


def enough_of_pile(conn: sqlite3.Connection, learned_id: int, instance: str) -> bool:
    some = itertools.islice(_pile_examples(conn, learned_id, instance), MIN_EXAMPLES)
    return len(list(some)) == MIN_EXAMPLES


def run_checks(
    conn: sqlite3.Connection,
    cfg: Config,
    client_factory: Callable[[Config, str], ImmichClient],
    *,
    limit: int = 5,
) -> int:
    """Worker side: find the examples of learned tags waiting for a check."""
    rows = conn.execute(
        "SELECT * FROM learned_tags WHERE check_state = 'pending' ORDER BY id LIMIT ?", (limit,)
    ).fetchall()
    done = 0
    for r in rows:
        cur = conn.execute(
            "UPDATE learned_tags SET check_state = 'running'"
            " WHERE id = ? AND check_state = 'pending'",
            (r["id"],),
        )
        if cur.rowcount != 1:
            continue
        _check_one(conn, cfg, r, client_factory)
        done += 1
    return done


def _check_one(
    conn: sqlite3.Connection,
    cfg: Config,
    r: sqlite3.Row,
    client_factory: Callable[[Config, str], ImmichClient],
) -> None:
    state, sid, count = "failed", None, None
    code: enum.Enum | None = None
    try:
        if r["source_kind"] == lstore.SourceKind.PILE.value:
            sid = PILE_ID
            count = len(list(_pile_examples(conn, r["id"], r["instance"])))
            if count < MIN_EXAMPLES:
                code = lstore.CheckCode.TOO_FEW
            else:
                state = "passed"
            _checked(conn, r["id"], state, code, sid, count)
            return
        with client_factory(cfg, r["instance"]) as client:
            found = _source_ids(client, r["source_kind"], r["source_name"])
            if not found:
                code = lstore.CheckCode.NOT_FOUND
            elif len(found) > 1:
                code = lstore.CheckCode.AMBIGUOUS
            else:
                sid = found[0]
                count = len(example_ids(client, r["source_kind"], sid, _types(cfg)))
                if count < MIN_EXAMPLES:
                    code = lstore.CheckCode.TOO_FEW
                else:
                    state = "passed"
    except SiftarError as exc:
        code = exc.code
    except (KeyError, OSError, ValueError):
        code = ErrorCode.UNKNOWN
    _checked(conn, r["id"], state, code, sid, count)


def _checked(
    conn: sqlite3.Connection,
    learned_id: int,
    state: str,
    code: enum.Enum | None,
    sid: str | None,
    count: int | None,
) -> None:
    ref = Ref(f"learned-{int(learned_id)}")
    with tx(conn):
        conn.execute(
            "UPDATE learned_tags SET check_state = ?, check_code = ?, source_id = ?,"
            " check_count = ?, updated_at = ? WHERE id = ? AND check_state = 'running'",
            (state, code.value if code else None, sid, count, utcnow(), learned_id),
        )
    if state == "passed":
        safelog.emit(LEARNED_CHECKED, learned=ref, items=count or 0)
    else:
        safelog.emit(LEARNED_CHECK_FAILED, learned=ref, code=code or ErrorCode.UNKNOWN)


# -- scoring ------------------------------------------------------------------------


class LearnedScorer:
    """Scores items with learned tags' probes (one weights version each).

    A video read frame by frame (see Embeddings) is scored on every frame and
    keeps the ``min_agree``-th best, like model labels, with its frame scores
    for the share of the video. ``redo``: also score again videos whose score
    came from the preview only, before frames were read (the learn job's
    score step does; tagging new uploads doesn't, so it never re-plans old
    items)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        instance: str,
        emb: Embeddings,
        versions: list[tuple[int, int]],
        *,
        redo: bool = False,
    ) -> None:
        """``versions``: (learned id, weights version) pairs."""
        self.conn = conn
        self.instance = instance
        self.emb = emb
        self.redo = redo and emb.reads_frames
        self.probes: list[tuple[str, str, probe.Probe]] = []
        for lid, w in versions:
            r = lstore.version_row(conn, lid, w)
            self.probes.append((model_name(lid), f"w{w}", probe.Probe.from_bytes(r["probe"])))

    @classmethod
    def for_active(cls, conn: sqlite3.Connection, instance: str, emb: Embeddings) -> LearnedScorer:
        return cls(conn, instance, emb, [(a.id, a.weights) for a in lstore.active(conn, instance)])

    def __bool__(self) -> bool:
        return bool(self.probes)

    def missing(self, asset_id: str) -> list[tuple[str, str, probe.Probe]]:
        out = []
        for m, v, p in self.probes:
            row = self.conn.execute(
                "SELECT s.frames, a.type FROM scores s JOIN assets a ON a.instance = s.instance"
                " AND a.asset_id = s.asset_id WHERE s.instance = ? AND s.asset_id = ?"
                " AND s.model = ? AND s.model_version = ?",
                (self.instance, asset_id, m, v),
            ).fetchone()
            if row is None or (self.redo and row["type"] == "video" and row["frames"] is None):
                out.append((m, v, p))
        return out

    def score(self, asset_id: str, report: Report) -> None:
        todo = self.missing(asset_id)
        if not todo:
            return
        mat, fetched = self.emb.get_frames(asset_id, report)
        report.add("embeddings_fetched" if fetched else "embeddings_reused")
        video = self._is_video(asset_id)
        with tx(self.conn):
            for m, v, p in todo:
                s, frames = frame_score(p, mat, self.emb.min_agree)
                if frames is None and video:
                    frames = Frames(0)  # the preview only: not redone
                scores.put(self.conn, self.instance, asset_id, m, v, {LABEL: s}, frames=frames)
        report.add("items_scored")

    def _is_video(self, asset_id: str) -> bool:
        r = self.conn.execute(
            "SELECT type FROM assets WHERE instance = ? AND asset_id = ?",
            (self.instance, asset_id),
        ).fetchone()
        return r is not None and r["type"] == "video"


def frame_score(p: probe.Probe, mat: np.ndarray, min_agree: int) -> tuple[float, Frames | None]:
    """One item's score from its vectors: a single row is scored as it is;
    frames give the ``min_agree``-th best frame score, and the frame scores."""
    if mat.shape[0] == 1:
        return float(p.scores(mat[0])[0]), None
    each = sorted((float(x) for x in p.scores(mat)), reverse=True)
    k = max(1, min(min_agree, len(each)))
    kept = tuple(round(x, 3) for x in each if x >= FRAME_FLOOR)
    return each[k - 1], Frames(len(each), {LABEL: kept} if kept else {})


# -- the learn job ------------------------------------------------------------------


def queue(conn: sqlite3.Connection, learned_id: int, step: str) -> int:
    """Queue a learn (step "train") or score (step "score") job for the worker."""
    t = lstore.row(conn, learned_id)
    if step not in ("train", "score"):
        raise ValueError("step")
    if t["check_state"] != "passed" or not t["source_id"]:
        raise lstore.LearnedRefused(lstore.Refused.NOT_CHECKED)
    if step == "score" and t["active_version"] is None and lstore._latest(conn, learned_id) is None:
        raise lstore.LearnedRefused(lstore.Refused.NO_VERSION)
    if lstore._busy(conn, learned_id):
        raise lstore.LearnedRefused(lstore.Refused.BUSY)
    with tx(conn):
        ensure_row(conn, t["instance"])
    jid = create_job(
        conn,
        JobKind.LEARN,
        JobMode.DRY_RUN,
        instance=t["instance"],
        params={"learned": learned_id, "step": step},
    )
    with tx(conn):
        lstore._audit(conn, f"learned.{step}", jid)
    return jid


def _sample_others(
    conn: sqlite3.Connection,
    instance: str,
    types: tuple[str, ...],
    exclude: set[str],
    n: int,
    seed: int,
) -> list[str]:
    marks = ",".join("?" * len(types))
    pool = [
        r["asset_id"]
        for r in conn.execute(
            f"SELECT asset_id FROM assets WHERE instance = ? AND type IN ({marks})"  # noqa: S608
            " AND status != 'parked' ORDER BY asset_id",
            (instance, *types),
        )
        if r["asset_id"] not in exclude
    ]
    rng = random.Random(seed)  # noqa: S311 - a stable sample, not a secret
    return sorted(rng.sample(pool, min(n, len(pool))))


def _all_of_pile(conn: sqlite3.Connection, learned_id: int) -> set[str]:
    """Every photo of the pile and those close to it, allowed or not."""
    return {
        r["asset_id"]
        for r in conn.execute(
            "SELECT asset_id FROM learned_examples WHERE learned_id = ?", (learned_id,)
        )
    }


def _library(conn: sqlite3.Connection, instance: str, types: tuple[str, ...]) -> int:
    marks = ",".join("?" * len(types))
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM assets WHERE instance = ? AND type IN ({marks})"  # noqa: S608
            " AND status != 'parked'",
            (instance, *types),
        ).fetchone()[0]
    )


def _known(conn: sqlite3.Connection, instance: str, ids: list[str]) -> list[str]:
    out = []
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        marks = ",".join("?" * len(chunk))
        out += [
            r["asset_id"]
            for r in conn.execute(
                f"SELECT asset_id FROM assets WHERE instance = ? AND asset_id IN ({marks})"  # noqa: S608
                " AND status != 'parked'",
                (instance, *chunk),
            )
        ]
    return sorted(out)


def _score_todo(
    conn: sqlite3.Connection,
    instance: str,
    model: str,
    version: str,
    types: tuple[str, ...],
    after: str,
    size: int,
    redo_videos: bool = False,
) -> list[str]:
    marks = ",".join("?" * len(types))
    rows = conn.execute(
        "SELECT a.asset_id FROM assets a WHERE a.instance = ?"  # noqa: S608
        f" AND a.type IN ({marks}) AND a.asset_id > ? AND a.status != 'parked'"
        " AND NOT EXISTS (SELECT 1 FROM scores s WHERE s.instance = a.instance"
        "   AND s.asset_id = a.asset_id AND s.model = ? AND s.model_version = ?"
        "   AND (a.type != 'video' OR s.frames IS NOT NULL OR ? = 0))"
        " ORDER BY a.asset_id LIMIT ?",
        (instance, *types, after, model, version, int(redo_videos), size),
    )
    return [r["asset_id"] for r in rows]


def _trained_by(conn: sqlite3.Connection, learned_id: int, job_id: int) -> int | None:
    r = conn.execute(
        "SELECT version FROM learned_versions WHERE learned_id = ? AND job_id = ?"
        " AND version = weights",
        (learned_id, job_id),
    ).fetchone()
    return None if r is None else int(r["version"])


def _fail_counts(conn: sqlite3.Connection, job_id: int, counts: dict[str, int]) -> None:
    with tx(conn):
        conn.execute(
            "UPDATE jobs SET counters = ?, updated_at = ? WHERE id = ?",
            (json.dumps(counts, sort_keys=True), utcnow(), job_id),
        )


def _words(ml: MlClient, phrase: str, dim: int) -> np.ndarray:
    """The phrase's text embedding from the same CLIP model, unit length."""
    t = np.asarray(ml.embed_text(phrase), dtype=np.float64)
    n = float(np.linalg.norm(t))
    if t.shape != (dim,) or not np.isfinite(n) or n == 0:
        # A text encoder that doesn't match the pictures' model: stop, write nothing.
        raise SiftarError(ErrorCode.BAD_RESPONSE)
    return t / n


def run_learn_job(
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
    row = job_row(conn, job_id)
    params = json.loads(row["params"] or "{}")
    lid = int(params["learned"])
    step = str(params.get("step", "train"))
    t = lstore.row(conn, lid)
    if t["instance"] != instance:
        raise SiftarError(ErrorCode.INVARIANT)
    if step == answers.STEP:
        from .ask import run_ask_job

        return run_ask_job(conn, cfg, instance, client, job_id, sleep=sleep, clock=clock)
    own = ml is None
    ml = ml or ml_for(cfg, instance)
    try:
        return _run(conn, cfg, instance, client, job_id, lid, step, ml, sleep=sleep, clock=clock)
    finally:
        if own:
            ml.close()


def _run(
    conn: sqlite3.Connection,
    cfg: Config,
    instance: str,
    client: ImmichClient,
    job_id: int,
    lid: int,
    step: str,
    ml: MlClient,
    *,
    sleep,  # noqa: ANN001
    clock,  # noqa: ANN001
) -> tuple[int, JobResult]:
    types = _types(cfg)
    tidy(conn, instance, cfg.routing.clip_model)
    emb = Embeddings(
        conn,
        instance,
        cfg.routing.clip_model,
        client,
        ml,
        cfg.video,
        frame_timeout_s=cfg.timeouts.video_extract_s,
    )
    kwargs = {k: v for k, v in (("sleep", sleep), ("clock", clock)) if v is not None}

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
        **kwargs,
    )
    size = cfg.siftar.batch_size

    # Which weights the scoring part uses: the version this job trains, or
    # (step "score") the version that is on, else the newest.
    weights: int | None = None
    items: list[str] = []
    examples: set[str] = set()
    # What the held-out figures are counted on: the operator's examples and
    # the random sample. Yes or no answers are learned from and not counted:
    # they were picked for being hard (see probe.learn).
    counted: set[str] = set()
    said: tuple[set[str], set[str]] = (set(), set())  # answers learned from: yes, no
    settled: set[str] = set()  # answers about items that are examples by now
    if step == "train":
        weights = _trained_by(conn, lid, job_id)
        piled = lstore.row(conn, lid)["source_kind"] == lstore.SourceKind.PILE.value
        if weights is None and (piled or answers.any_given(conn, lid)):
            # Answers about items on the leave-alone list aren't learned from,
            # and neither are the photos of a pile, so that list has to be read first.
            reason = leave_guard.begin(conn, instance, client, runner, whole=False)
            if reason is not None:
                return job_id, runner.pause(reason)
        if weights is None:
            t = lstore.row(conn, lid)
            yes, no = answers.usable(conn, lid)
            listed = runner.guard(lambda: examples_of(conn, client, t, types))
            near: set[str] = set()
            if piled:
                # Siftar picked these, so a no counts for more. Whatever looks a
                # lot like the pile must not count as "something else".
                listed = [a for a in listed if a not in no]
                near = _all_of_pile(conn, lid)
            known = _known(conn, instance, listed)
            if len(known) > MAX_EXAMPLES:
                rng = random.Random(lid)  # noqa: S311 - a stable sample, not a secret
                known = sorted(rng.sample(known, MAX_EXAMPLES))
            examples = set(known)
            if len(known) < MIN_EXAMPLES:
                _fail_counts(
                    conn,
                    job_id,
                    {"examples": len(known), "examples_not_checked_yet": len(listed) - len(known)},
                )
                raise TooFewExamples()
            n_others = min(MAX_OTHERS, max(MIN_OTHERS, OTHERS_PER_EXAMPLE * len(known)))
            seed = lid * 1000 + lstore.next_version(conn, lid)
            # An item in the operator's own tag or album is an example, whatever
            # was answered. Any other yes becomes one. This version takes both
            # into account, so neither is a new answer after it.
            settled = (yes | no) & set(listed)
            yes, no = yes - settled, no - settled
            others = _sample_others(conn, instance, types, set(listed) | yes | near, n_others, seed)
            counted = examples | set(others)
            examples = examples | yes
            said = (yes, no)
            items = sorted(examples) + others + sorted(no - set(others))
            runner.report.add("examples_listed", len(listed))
            runner.report.add("examples_not_checked_yet", len(listed) - len(known))
    else:
        t = lstore.row(conn, lid)
        v = t["active_version"] or lstore._latest(conn, lid)
        if v is None:
            raise lstore.LearnedRefused(lstore.Refused.NO_VERSION)
        weights = int(lstore.version_row(conn, lid, int(v))["weights"])

    phase = {"train": weights is None}

    def train() -> int:
        vecs = emb.many(items)
        ids = [a for a in items if a in vecs]
        y = np.array([1.0 if a in examples else 0.0 for a in ids])
        measured = np.array([a in counted for a in ids])
        n_pos, n_neg = int(y.sum()), int(np.sum(measured & (y == 0)))
        read = (len(said[0] & vecs.keys()), len(said[1] & vecs.keys()))
        runner.report.add("examples_used", n_pos)
        runner.report.add("others_used", n_neg)
        if any(read):
            runner.report.add("answers_used", sum(read))
        if n_pos < MIN_EXAMPLES or n_neg < MIN_EXAMPLES:
            _fail_counts(conn, job_id, {**runner.report.counts(), "examples": n_pos})
            raise TooFewExamples()
        x = np.vstack([vecs[a] for a in ids])
        # Videos read frame by frame are judged the way they will be scored.
        mats = emb.many_frames(ids)
        frames = [mats[a] if a in mats and mats[a].shape[0] > 1 else None for a in ids]
        runner.report.add("videos_by_frames", sum(1 for f in frames if f is not None))
        phrase = lstore.row(conn, lid)["phrase"]
        text = _words(ml, phrase, x.shape[1]) if phrase else None
        lib_others = max(0, _library(conn, instance, types) - len(examples))
        result = probe.learn(
            x,
            y,
            seed=lid,
            library_others=lib_others,
            t=text,
            frames=frames,
            min_agree=emb.min_agree,
            counted=measured,
        )
        v = lstore.next_version(conn, lid)
        # Raw held-out counts; the page scales the wrong picks to the library.
        curve = {
            "steps": result.steps,
            "meets_target": result.meets_target,
            "target": probe.TARGET_PRECISION,
            "library_others": lib_others,
        }
        if result.words is not None:
            curve["words"] = result.words
        if any(read):
            curve["answers"] = {"yes": read[0], "no": read[1]}
        with tx(conn):
            conn.execute(
                "INSERT INTO learned_versions(learned_id, version, weights, job_id, clip, probe,"
                " threshold, curve, examples, others, seeded, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    lid,
                    v,
                    v,
                    job_id,
                    emb.key,
                    result.probe.to_bytes(),
                    result.threshold,
                    json.dumps(curve, sort_keys=True),
                    n_pos,
                    n_neg,
                    lstore.phrase_mark(phrase) if text is not None else None,
                    utcnow(),
                ),
            )
            answers.mark_used(conn, lid, v, said[0] | said[1] | settled)
        runner.report.add("versions_made")
        if text is not None:
            runner.report.add("seeded_by_words")
        runner.report.add("meets_target" if result.meets_target else "below_target")
        safelog.emit(
            LEARNED_TRAINED,
            learned=Ref(f"learned-{lid}"),
            job=Ref(f"job-{job_id}"),
            examples=n_pos,
            others=n_neg,
        )
        return v

    scorer: list[LearnedScorer] = []

    def fetch(cursor: str | None) -> tuple[list[str], str | None]:
        nonlocal weights
        if cursor and cursor.startswith("s:"):
            phase["train"] = False
        if phase["train"]:
            i = int(cursor[2:]) if cursor and cursor.startswith("t:") else 0
            chunk = items[i : i + size]
            if i + size < len(items):
                return chunk, f"t:{i + size}"
            if chunk:
                return chunk, "s:"
            phase["train"] = False
        if weights is None:
            weights = train()
        if not scorer:
            scorer.append(LearnedScorer(conn, instance, emb, [(lid, weights)], redo=True))
        after = cursor[2:] if cursor and cursor.startswith("s:") else ""
        ids = _score_todo(
            conn,
            instance,
            model_name(lid),
            f"w{weights}",
            types,
            after,
            size,
            redo_videos=scorer[0].redo,
        )
        return ids, (f"s:{ids[-1]}" if len(ids) == size else None)

    def work(asset_id: str, batch: int) -> None:
        try:
            if phase["train"]:
                _, fetched = emb.get_frames(asset_id, runner.report)
                runner.report.add("embeddings_fetched" if fetched else "embeddings_reused")
            else:
                scorer[0].score(asset_id, runner.report)
        except (AssetFault, ValueError):
            # Unreadable for the ML service: left out, never marked failed for other jobs.
            runner.report.add("items_unreadable")

    result = runner.run(fetch, work)
    if result.state.value == "done" and weights is not None:
        matched = conn.execute(
            "SELECT COUNT(*) FROM scores WHERE instance = ? AND model = ? AND model_version = ?",
            (instance, model_name(lid), f"w{weights}"),
        ).fetchone()[0]
        counts = {
            **result.report.counts(),
            "items_with_score": int(matched),
            "version": int(weights),
        }
        _fail_counts(conn, job_id, counts)
    return job_id, result
