"""Siftar's blocks in an asset's Immich description: text in the picture,
a description of it, or the speech in a video.

The rules, the same for every kind:

* Siftar adds one marked block per kind at the end of the description and
  never changes anything else in it. What the user wrote stays byte for byte.
* A block is Siftar's only while its fingerprint (an HMAC with a key kept in
  the database) matches the one Siftar recorded when it wrote it. A block
  someone edited or removed, or a lookalike someone typed, is left alone.
* The text itself is never stored, logged, reported or shown. The ledger and
  the ``describe_state`` table hold fingerprints only.
* The minor-safety filter screens the text before any write (see
  ``tagging.safety``).
"""
