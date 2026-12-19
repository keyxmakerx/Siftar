# Sifter

Sifter is a self-hosted companion for [Immich](https://immich.app). It tags,
sorts and archives the assets in an Immich library with AI models that run on
your own machine, and it can move assets between Immich instances. Nothing
leaves your server, every change can be undone, and nobody, human or AI, has to
look through the library to organise it.

> **Status:** early development (v2 rebuild). Not ready for real libraries yet.

## What it does

- **Tags** images and videos with local models, under one parent tag you choose.
- **Sorts** assets with rules you write: Sifter-owned albums, archive,
  favourite, star rating and stacks.
- **Moves or copies** assets between Immich instances, verifying every byte
  before the source is touched.
- **Undoes** any job, in whole or by batch, from its ledger.

It is not a gallery or viewer, and it never edits your originals or touches
Immich's database directly. It uses the public Immich API only.

## Principles

- **Private by construction.** Models run offline. Only the model downloader
  can reach the internet, and only Hugging Face.
- **Safe logs.** Logs, metrics and reports hold counts, error codes and opaque
  ids only, never file names, paths, captions or tag values. The test suite
  fails the build if a canary string ever reaches a log line.
- **Dry run first.** Every new job runs as a plan. Writes need an explicit
  switch, come in capped batches, and pause themselves when something looks off.
- **Sifter owns only what it made.** It adds and removes only tags under its
  parent tag and albums it created.
- **Fail safe.** A bad asset fails alone. An outage opens a circuit breaker and
  waits. A Sifter bug stops the job with its state kept.

## Hardware

Sifter runs on a CPU by default. GPU acceleration is optional and checked
against CPU results before use. AMD integrated graphics (for example the
Radeon 780M) are a first-class target, through Vulkan or ROCm.

## Quick start (development)

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest
sifter --config config/sifter.example.toml check-config
```

See [docs/architecture.md](docs/architecture.md), [docs/models.md](docs/models.md),
[docs/hardware.md](docs/hardware.md), [docs/tagging.md](docs/tagging.md), [docs/web.md](docs/web.md),
[docs/transfers.md](docs/transfers.md) and
[docs/privacy.md](docs/privacy.md).

## Contributing

Please read [CONTRIBUTING.md](CONTRIBUTING.md). In short: tests and examples use
public, safe-for-work images only, and no change may log content.

## License

[AGPL-3.0](LICENSE), the same as Immich.
