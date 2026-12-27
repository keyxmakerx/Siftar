# Siftar

Siftar is a self-hosted companion for [Immich](https://immich.app). It tags,
sorts and archives the assets in an Immich library with AI models that run on
your own machine, and it can move assets between Immich instances. Nothing
leaves your server, every change can be undone, and nobody, human or AI, has to
look through the library to organise it.

> **Status:** early development. Try it on a test library first.

![Siftar's overview page](docs/img/overview-light.webp)

## What it does

- **Tags** images and videos with local models, under one parent tag you choose.
- **Sorts** assets with rules you write: Siftar-owned albums, archive,
  favourite, star rating and stacks.
- **Moves or copies** assets between Immich instances, verifying every byte
  before the source is touched.
- **Undoes** any job, in whole or by batch, from its ledger.
- **Connects** an AI app over MCP if you want: off by default, with a
  permission for each thing it may see or change, and tags you can hide from it.

It is not a gallery or viewer, and it never edits your originals or touches
Immich's database directly. It uses the public Immich API only.

## Install

Siftar runs with Docker Compose next to your Immich server:

```sh
mkdir siftar && cd siftar
curl -fsSLO https://raw.githubusercontent.com/keyxmakerx/Siftar/main/compose.yaml
# make config/, secrets/, data/ and models/ as the install guide shows, then:
docker compose up -d
```

The [install guide](docs/install.md) walks through every step: the config
files, the Immich API key and which permissions each feature needs, joining
Immich's network, adding a model, the first dry run and the kill switch.

Images are published to the GitHub Container Registry for each release:

| Image | Runs on |
|---|---|
| `ghcr.io/keyxmakerx/siftar:latest` | CPU (the default) |
| `ghcr.io/keyxmakerx/siftar:vulkan` | Most GPUs, through Vulkan |
| `ghcr.io/keyxmakerx/siftar:rocm` | AMD GPUs, through ROCm (large, experimental) |

## The web page

Siftar has its own web page, laid out like Immich's, in light and dark. It
shows counts, states and job numbers, never file names. Its Photos page shows
which picture or video has which tag and what couldn't be read, and another
screen asks you whether a tag fits. Pictures come from memory only. From it you set and change your rules, start dry runs, write for real, copy
albums to another server, switch to newer model versions, undo jobs and pause
everything.

| Light | Dark |
|---|---|
| ![Rules page, light theme](docs/img/rules-light.webp) | ![Overview page, dark theme](docs/img/overview-dark.webp) |

## Principles

- **Private by construction.** Models run offline. Only the model downloader
  can reach the internet, and only Hugging Face.
- **Safe logs.** Logs, metrics and reports hold counts, error codes and opaque
  ids only, never file names, paths, captions or tag values. The test suite
  fails the build if a canary string ever reaches a log line.
- **Dry run first.** Every new job runs as a plan. Writes need an explicit
  switch, come in capped batches, and pause themselves when something looks off.
- **Siftar owns only what it made.** It adds and removes only tags under its
  parent tag and albums it created.
- **Fail safe.** A bad asset fails alone. An outage opens a circuit breaker and
  waits. A Siftar bug stops the job with its state kept.

## Hardware

Siftar runs on a CPU by default. GPU acceleration is optional and checked
against CPU results before use. AMD integrated graphics (for example the
Radeon 780M) are a first-class target, through Vulkan or ROCm. See
[docs/hardware.md](docs/hardware.md).

## Documentation

| Guide | Covers |
|---|---|
| [Install](docs/install.md) | Docker Compose setup, keys and permissions, first run |
| [Web page](docs/web.md) | What each screen shows and does |
| [Tagging](docs/tagging.md) | The mapping file, the safety filter, dry runs and undo |
| [Rules](docs/rules.md) | Albums, archive, favourite, rating, stacks and trash |
| [Transfers](docs/transfers.md) | Copying or moving items to another Immich server |
| [Models](docs/models.md) | Manifests, fetching, self-tests and updates |
| [Second opinions](docs/judge.md) | A large, slow model that checks your tags |
| [AI access](docs/ai.md) | Connecting an AI app, its permissions, and hidden tags |
| [Hardware](docs/hardware.md) | CPU, Vulkan and ROCm, and the speed test |
| [Privacy](docs/privacy.md) | What Siftar records and what it never does |
| [Architecture](docs/architecture.md) | How the parts fit together |
| [API](docs/api.md) | The control API behind the web page |
| [Releasing](docs/releasing.md) | Cutting a release (for maintainers) |

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
ruff check . && ruff format --check .
SIFTAR_LOG_STRICT=1 pytest
siftar --config config/siftar.example.toml check-config
```

## Contributing

Please read [CONTRIBUTING.md](CONTRIBUTING.md). In short: tests and examples use
public, safe-for-work images only, and no change may log content. Report
security problems privately, as [SECURITY.md](SECURITY.md) describes. Changes
are listed in [CHANGELOG.md](CHANGELOG.md).

## License

[AGPL-3.0](LICENSE), the same as Immich.
