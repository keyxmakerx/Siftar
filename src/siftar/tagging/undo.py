"""Undo for tag jobs. The logic is shared with rule jobs; see siftar.undo."""

from __future__ import annotations

from ..undo import CannotUndo, run_undo

__all__ = ["CannotUndo", "run_undo"]
