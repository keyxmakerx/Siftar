# Contributing

Thanks for helping. Three rules matter more than any other:

1. **Public, safe-for-work test data only.** Never add real library data,
   screenshots or model outputs from a real library to issues, tests or PRs.
2. **No content in output.** Logs, metrics, reports and errors hold counts,
   codes and opaque ids only. Use `sifter.safelog`; the canary tests will
   catch you otherwise.
3. **Every write is reversible and capped.** New write paths go through the
   ledger and the safety rails, with a dry run first.

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
ruff check . && ruff format --check .
SIFTER_LOG_STRICT=1 pytest
```

Dependencies are pinned with hashes in `requirements.lock`
(`uv pip compile pyproject.toml --generate-hashes -o requirements.lock`).

## Schema changes

Append a migration to `src/sifter/db/schema.py`. Never edit one that has
shipped, and never add a column for a file name, path or caption.
