# Contributing

Thanks for helping. Three rules matter more than any other:

1. **Public, safe-for-work test data only.** Never add real library data,
   screenshots or model outputs from a real library to issues, tests or PRs.
2. **No content in output.** Logs, metrics, reports and errors hold counts,
   codes and opaque ids only. Use `siftar.safelog`; the canary tests will
   catch you otherwise.
3. **Every write is reversible and capped.** New write paths go through the
   ledger and the safety rails, with a dry run first.

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
ruff check . && ruff format --check .
SIFTAR_LOG_STRICT=1 pytest
```

Runtime dependencies are pinned with hashes, one lock per image, in
`requirements/` (`cpu.lock`, `vulkan.lock`, `rocm.lock`). To refresh one:

```sh
cd requirements
uv pip compile cpu.in --generate-hashes --python-version 3.12 \
  --python-platform x86_64-manylinux_2_34 -o cpu.lock
```

The tests use an in-memory Immich. To try a change on a real, throwaway one
(needs Docker; CI does this on every pull request):

```sh
docker compose -f tests/live/immich.compose.yaml up -d --wait
SIFTAR_LIVE_IMMICH=http://127.0.0.1:2283 pytest tests/test_live_immich.py
docker compose -f tests/live/immich.compose.yaml down -v
```

It makes the first account itself and refuses a server that already has one,
so start a new server for each run. Never point it at an Immich you use.

## Schema changes

Append a migration to `src/siftar/db/schema.py`. Never edit one that has
shipped, and never add a column for a file name, path or caption.
