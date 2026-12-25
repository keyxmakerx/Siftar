"""Turn model scores into a set of tag paths for one asset.

Pure functions: no I/O, no logging. The input is what the models said about
the asset; the output is the tag paths (under the parent tag) Siftar wants
on it. Rules are applied in order: safety filter, mapping, family threshold,
tag-path safety check, merges saved from the web page (layer.py), share (on
a video: in how much of it the label shows), agreement (how many different
models must back a tag), per-family limit (highest scores first), per-asset
limit.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field

from . import safety
from .layer import EMPTY, Layer
from .vocab import Mapping, pretty

# Frame scores below this are not kept: they can't pass any threshold.
FRAME_FLOOR = 0.05


@dataclass(frozen=True)
class Frames:
    """A video's frame scores: per label, the frame scores at or above
    ``FRAME_FLOOR`` (highest first), and how many frames were read. Model
    labels and numbers only: kept in the local database, never logged."""

    n: int
    by_label: dict[str, tuple[float, ...]] = field(default_factory=dict)

    def share(self, label: str, threshold: float) -> float:
        """The fraction of frames where ``label`` scores at least ``threshold``."""
        if self.n <= 0:
            return 0.0
        return sum(1 for v in self.by_label.get(label, ()) if v >= threshold) / self.n


@dataclass(frozen=True)
class ModelScores:
    """One model's output for one asset: label -> score, plus label categories."""

    model: str
    scores: dict[str, float]
    categories: dict[str, str] = field(default_factory=dict)
    detector: bool = False  # made from a detector's boxes (held like learned tags)
    judge: bool = False  # a second opinion (see judge/): held like learned tags too
    frames: Frames | None = None  # a video read frame by frame (None: a picture)


@dataclass(frozen=True)
class Plan:
    tags: frozenset[str]  # full paths, e.g. "Siftar/Scene/Sky"
    safety_skip: bool = False
    dropped_by_limit: int = 0
    blocked: int = 0  # candidate tags whose own path names a minor; never written
    learned_held: int = 0  # learned tags held back: the safety models haven't scored it
    detector_held: int = 0  # detector outputs held back for the same reason
    judge_held: int = 0  # second opinions held back for the same reason
    judge_only: int = 0  # tags only second opinions backed; left out (see vocab.py)
    short_of_agreement: int = 0  # tags fewer models backed than the mapping asks for
    short_of_share: int = 0  # on a video: labels shown in too little of it
    left_out: int = 0  # tags the operator leaves out on this server (see runaway.py)
    # On a video: each planned tag's share of frames (see Frames.share).
    shares: dict[str, float] = field(default_factory=dict)
    # Which models back each planned tag (the accuracy check asks; see check/).
    models: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class Candidate:
    """One label's score, and the tag it would back at ``threshold``."""

    label: str
    score: float
    threshold: float
    path: str  # after merges, relative to the parent tag
    rule_tag: str  # the same before merges
    family: str
    blocked: bool = False  # the path itself names a minor: never written


class Resolver:
    """Which tag each model label feeds, and from what score."""

    def __init__(self, mapping: Mapping, layer: Layer = EMPTY) -> None:
        self.mapping = mapping
        self.layer = layer
        self._labels = {(r.model, r.label): r for r in mapping.labels}
        self._cats = {(c.model, c.category): c for c in mapping.categories}

    def threshold(self, model: str, label: str) -> float | None:
        """The cutoff in use for a label with a rule of its own or a saved
        cutoff. None: it goes by its category, which needs the model's files."""
        got = self.layer.cutoffs.get((model, label))
        rule = self._labels.get((model, label))
        if got is not None or rule is None:
            return got
        return rule.threshold or self.mapping.family(rule.tag.split("/", 1)[0]).threshold

    def candidates(self, o: ModelScores, *, margin: float = 0.0) -> Iterator[Candidate]:
        """The labels of ``o`` that reach their threshold less ``margin``."""
        mapping, layer = self.mapping, self.layer
        for label, score in o.scores.items():
            rule = self._labels.get((o.model, label))
            if rule is not None:
                fam = rule.tag.split("/", 1)[0]
                thr = rule.threshold or mapping.family(fam).threshold
                path = rule.tag
            else:
                cat = o.categories.get(label)
                crule = self._cats.get((o.model, cat)) if cat is not None else None
                seg = pretty(label) if crule is not None else None
                if crule is None or seg is None:
                    continue
                fam = crule.family
                thr = crule.threshold or mapping.family(fam).threshold
                path = f"{fam}/{seg}"
            # A cutoff saved for this label wins over the rule's and the family's.
            thr = layer.cutoffs.get((o.model, label), thr)
            if score < thr - margin or not mapping.family(fam).enabled:
                continue
            rule_tag = path
            blocked = safety.indicates_minor(path)
            if not blocked and path in layer.merges:
                # Written as another tag, whose family's limits then apply.
                path = layer.tag(path)
                fam = path.split("/", 1)[0]
                if not mapping.family(fam).enabled:
                    continue
                blocked = safety.indicates_minor(path)
            yield Candidate(label, score, thr, path, rule_tag, fam, blocked)


def judge_may_add(mapping: Mapping, path: str, rule_tag: str) -> bool:
    """Whether a second opinion may add ``path`` with no other model behind it.
    A tag's own ``[judge_alone]`` entry still holds once it is merged into
    another, but only for what was asked about that tag; the entry of the tag it
    is written as wins."""
    return mapping.judge_alone.get(path, mapping.judge_alone.get(rule_tag, False))


def plan_tags(
    outputs: list[ModelScores],
    mapping: Mapping,
    *,
    parent: str,
    max_per_asset: int,
    layer: Layer = EMPTY,
    leave_out: frozenset[str] = frozenset(),
) -> Plan:
    """``leave_out``: tags (without the parent) the operator doesn't want here."""
    # 1. Safety comes first and wins over everything.
    for o in outputs:
        if safety.flagged(o.scores):
            return Plan(frozenset(), safety_skip=True)

    # 2. Mapping: candidate path -> (family, best score per model that backs it).
    resolver = Resolver(mapping, layer)
    backing: dict[str, tuple[str, dict[str, float]]] = {}
    shares: dict[str, dict[str, float]] = {}
    blocked: set[str] = set()
    alone: set[str] = set()  # tags a second opinion may add with no other model
    short_share = 0
    for o in outputs:
        for c in resolver.candidates(o):
            path, fam = c.path, c.family
            if c.blocked:
                blocked.add(path)
                continue
            if o.frames is not None:
                share = o.frames.share(c.label, c.threshold)
                if share < mapping.share_needed(path, fam):
                    short_share += 1
                    continue
                per_share = shares.setdefault(path, {})
                per_share[o.model] = max(per_share.get(o.model, 0.0), share)
            if o.judge and judge_may_add(mapping, path, c.rule_tag):
                alone.add(path)
            per_model = backing.setdefault(path, (fam, {}))[1]
            per_model[o.model] = max(per_model.get(o.model, 0.0), c.score)

    # Agreement: a tag needs this many different models; its score is the
    # n-th best of theirs (with n = 1, the best, as before).
    # Second opinions count too, but not without another model behind the tag.
    judges = {o.model for o in outputs if o.judge}
    cand: dict[str, tuple[str, float]] = {}
    short = judge_only = left_out = 0
    for path, (fam, per_model) in backing.items():
        if path in leave_out:
            left_out += 1  # before the limits, so another tag can take its place
            continue
        if per_model.keys() <= judges and path not in alone:
            judge_only += 1
            continue
        need = layer.sources_needed(path, fam, mapping)
        if len(per_model) < need:
            short += 1
            continue
        cand[path] = (fam, sorted(per_model.values(), reverse=True)[need - 1])

    # 3. Per-family limit, best first, then the per-asset limit.
    per_fam: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for path, (fam, score) in cand.items():
        per_fam[fam].append((score, path))
    kept: list[tuple[float, str]] = []
    dropped = 0
    for fam, items in per_fam.items():
        items.sort(key=lambda x: (-x[0], x[1]))
        lim = mapping.family(fam).max
        kept.extend(items[:lim])
        dropped += max(0, len(items) - lim)
    kept.sort(key=lambda x: (-x[0], x[1]))
    dropped += max(0, len(kept) - max_per_asset)
    tags = frozenset(f"{parent}/{p}" for _, p in kept[:max_per_asset])
    # A tag's share is that of the n-th best model backing it, like its score.
    tag_shares = {
        f"{parent}/{p}": sorted(shares[p].values(), reverse=True)[
            min(len(shares[p]), layer.sources_needed(p, cand[p][0], mapping)) - 1
        ]
        for _, p in kept[:max_per_asset]
        if shares.get(p)
    }
    return Plan(
        tags,
        dropped_by_limit=dropped,
        blocked=len(blocked),
        judge_only=judge_only,
        short_of_agreement=short,
        short_of_share=short_share,
        left_out=left_out,
        shares=tag_shares,
        models={f"{parent}/{p}": tuple(sorted(backing[p][1])) for _, p in kept[:max_per_asset]},
    )


def family_of(path: str, parent: str) -> str:
    rest = path[len(parent) + 1 :] if path.startswith(parent + "/") else path
    return rest.split("/", 1)[0]
