# Notes for AI assistants working on Sifter

- Never view, request or describe library content, thumbnails, captions or
  per-asset results. Use public, safe-for-work images only.
- Logs, metrics, reports and errors hold counts, codes and opaque ids only.
  Always go through `sifter.safelog`. Run `SIFTER_LOG_STRICT=1 pytest`.
- Do not write adult tag vocabularies into the repository. Mapping from model
  labels to tags belongs in the operator's local mapping file.
- Never weaken the minor-safety label filter or make it configurable.
- Do not mention any specific person's servers, hostnames or self-hosted apps
  in code, docs or examples. Keep examples generic.
- Every new write path: dry run first, ledger record, safety rails, undo test.
