"""Tagging: plan tags from model scores, write them to Immich, and undo them.

Planning is pure (plan.py). Writing goes through the registry (tag ids) and
the writer (diff against the ledger, rails, one transaction per call). Only
tags Siftar wrote are ever removed. See docs/tagging.md.
"""
