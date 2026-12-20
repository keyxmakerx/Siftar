"""Learned tags: tags Siftar learns from the operator's own examples.

The operator picks one of their Immich tags, or an album, as examples and
names the tag Siftar should add (``<parent>/Custom/<name>``). Siftar asks
Immich's machine-learning service for each item's CLIP embedding, learns a
small classifier (a logistic probe) from the examples against a random
sample of other items, and reports how well it does on items it did not
learn from, as counts. Once the operator turns a version on, the learned tag
is one more rule in the ordinary tag plan: dry run, rails, ledger and undo
work exactly as for model tags.

Each learned tag acts like a model with one label (``match``): its model
name is ``learned-<id>`` and each set of weights is a version. Scores go in
the ordinary ``scores`` table. The operator's names stay in the database.
"""

from __future__ import annotations

LEARNED_FAMILY = "Custom"
LABEL = "match"
MODEL_PREFIX = "learned-"


def model_name(learned_id: int) -> str:
    return f"{MODEL_PREFIX}{int(learned_id)}"


def is_learned(model: str) -> bool:
    return model.startswith(MODEL_PREFIX)
