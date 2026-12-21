# Describing pictures

Siftar can write a short, plain description of each picture into its Immich
description, so Immich's search finds pictures by what is in them. It is
**off by default**, and it runs at night: describing a picture takes a few
seconds of a lot of CPU (or GPU).

The model runs in a separate **captioner** service that has **no network at
all**, not even to Siftar's other services. The worker talks to it through a
small RAM disk the two share. It starts the model only while there is work,
and stops it when the work is done or the night ends.

## Switching it on

1. Start the captioner service. It is in `compose.yaml` under the `captions`
   profile, so it doesn't run unless you ask for it:

   ```sh
   docker compose --profile captions up -d
   ```

   It uses the `siftar:vulkan` image, which has llama.cpp built in, and falls
   back to the CPU when there is no GPU. For AMD's ROCm, set
   `SIFTAR_CAPTIONER_IMAGE=ghcr.io/keyxmakerx/siftar:rocm`, and use
   `compose.gpu.yaml` to give it the GPU (see [install.md](install.md)).
2. **Models > Add from catalogue > Picture describer** (`smolvlm2-2b`, about
   1.7 GB, Apache-2.0). The fetcher downloads and checks it, and you switch it
   on in the models list. The captioner tests it on pictures it draws itself
   every time it starts it, and refuses it if that test fails.
3. **Models > Describe pictures**: switch on **Describe pictures**, then
   **Dry run**. A dry run describes 20 pictures, at any time of day, and
   counts what would change. **Write for real** on its page then waits for the
   night window.
4. To keep describing new pictures, switch on **Every night**. Each night
   Siftar carries on where it stopped. It needs a passed dry run of the same
   model and settings (from the last 30 days).

From the command line:

```sh
siftar captions on
siftar captions plan --instance main     # dry run, any time: counts only
siftar captions apply --instance main    # waits for the night window
siftar captions nightly on
siftar captions undo <job> --instance main --live
siftar captions status
```

The captioner may use up to 6 GB of memory. For a larger model, set
`SIFTAR_CAPTIONER_MEMORY` (for example `32g`). The same service runs
[second opinions](judge.md), one model at a time.

## The night window

`[captions] window = "01:00-06:00"`, local time. It may cross midnight
(`"22:00-06:00"`). Set `timezone` (for example `"Europe/Berlin"`) if the
container's own time zone isn't yours. When the clocks change, that night is
an hour shorter or longer; it is never skipped or run twice.

A run that is still going when the night ends pauses ("waits for the night")
and the model is stopped. The next night it goes on.

## What goes in the description

The same rules as [text in pictures](text.md): one block at the end, marked
`[Siftar: description]`. What you wrote is never changed, a block you edit is
left alone from then on, the description is read again just before each
write, and undo takes Siftar's blocks back out.

The question the model is asked is fixed in Siftar's code ("Describe this
picture in one or two short, plain sentences"). Answers are capped at
`max_chars` (600) characters.

## Child safety

Before anything is written, every description is screened by the same
child-safety filter as tags and text, with no setting. A picture whose
description mentions children or an age under 18, or whose model scores trip the
filter, gets nothing from Siftar: its Siftar tags and blocks come off, it is
held so nothing is added later, and only a count is kept. Pictures already
held are never sent to the model.

## Pictures only

Videos are skipped (and counted). For what is said in videos, see
[speech.md](speech.md).

## Privacy

Descriptions are library content. Each is held in memory for one picture and
goes straight into Immich. They are never written to Siftar's database,
logs, reports, metrics or the web page. The captioner's own output is sent to
`/dev/null`; only its exit code and restart count are logged, so a crash can
still be seen. The pictures it gets are re-encoded previews, sent over the
shared socket only.

## Settings

See `[captions]` in `config/siftar.example.toml`: the model, the night window
and time zone, the dry run's sample and age, the most characters and tokens
per picture, the preview size, and how long to wait for the captioner to
start.
