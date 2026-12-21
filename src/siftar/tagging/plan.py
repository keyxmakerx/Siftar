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
    frames: Frames | None = None  # a video read frame by frame (None: a picture)


@dataclass(frozen=True)
class Plan:
    tags: frozenset[str]  # full paths, e.g. "Siftar/Scene/Sky"
    safety_skip: bool = False
    dropped_by_limit: int = 0
    blocked: int = 0  # candidate tags whose own path names a minor; never written
    learned_held: int = 0  # learned tags held back: the safety models haven't scored it
    detector_held: int = 0  # detector outputs held back for the same reason
    short_of_agreement: int = 0  # tags fewer models backed than the mapping asks for
    short_of_share: int = 0  # on a video: labels shown in too little of it
    # On a video: each planned tag's share of frames (see Frames.share).
    shares: dict[str, float] = field(default_factory=dict)


def plan_tags(
    outputs: list[ModelScores],
    mapping: Mapping,
    *,
    parent: str,
    max_per_asset: int,
    layer: Layer = EMPTY,
) -> Plan:
    # 1. Safety comes first and wins over everything.
    for o in outputs:
        if safety.flagged(o.scores):
            return Plan(frozenset(), safety_skip=True)

    # 2. Mapping: candidate path -> (family, best score per model that backs it).
    by_label = {(r.model, r.label): r for r in mapping.labels}
    by_cat = {(c.model, c.category): c for c in mapping.categories}
    backing: dict[str, tuple[str, dict[str, float]]] = {}
    shares: dict[str, dict[str, float]] = {}
    blocked: set[str] = set()
    short_share = 0
    for o in outputs:
        for label, score in o.scores.items():
            rule = by_label.get((o.model, label))
            if rule is not None:
                fam = rule.tag.split("/", 1)[0]
                thr = rule.threshold or mapping.family(fam).threshold
                path = rule.tag
            else:
                cat = o.categories.get(label)
                crule = by_cat.get((o.model, cat)) if cat is not None else None
                seg = pretty(label) if crule is not None else None
                if crule is None or seg is None:
                    continue
                fam = crule.family
                thr = crule.threshold or mapping.family(fam).threshold
                path = f"{fam}/{seg}"
            # A cutoff saved for this label wins over the rule's and the family's.
            thr = layer.cutoffs.get((o.model, label), thr)
            if score < thr or not mapping.family(fam).enabled:
                continue
            if safety.indicates_minor(path):
                blocked.add(path)
                continue
            if path in layer.merges:
                # Written as another tag, whose family's limits then apply.
                path = layer.tag(path)
                fam = path.split("/", 1)[0]
                if not mapping.family(fam).enabled:
                    continue
                if safety.indicates_minor(path):
                    blocked.add(path)
                    continue
            if o.frames is not None:
                share = o.frames.share(label, thr)
                if share < mapping.share_needed(path, fam):
                    short_share += 1
                    continue
                per_share = shares.setdefault(path, {})
                per_share[o.model] = max(per_share.get(o.model, 0.0), share)
            per_model = backing.setdefault(path, (fam, {}))[1]
            per_model[o.model] = max(per_model.get(o.model, 0.0), score)

    # Agreement: a tag needs this many different models; its score is the
    # n-th best of theirs (with n = 1, the best, as before).
    cand: dict[str, tuple[str, float]] = {}
    short = 0
    for path, (fam, per_model) in backing.items():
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
        short_of_agreement=short,
        short_of_share=short_share,
        shares=tag_shares,
    )


def family_of(path: str, parent: str) -> str:
    rest = path[len(parent) + 1 :] if path.startswith(parent + "/") else path
    return rest.split("/", 1)[0]
