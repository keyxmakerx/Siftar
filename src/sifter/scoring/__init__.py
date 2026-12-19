"""Scoring: run a local model on each photo's preview and keep the scores.

The preview comes from Immich as bytes, is decoded in memory, scored, and
dropped. Nothing about the picture is written anywhere except the model's
label scores, which stay in the local database.
"""
