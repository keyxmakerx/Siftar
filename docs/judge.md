# Second opinions

A tagger looks at a picture for a fraction of a second and answers from a
fixed list of labels. A **second opinion** comes from a much larger model that
looks at one picture for many seconds and is asked about *your* tags, in plain
words: "does this apply: Scene: Beach?" It answers sure, maybe or no.

It is slow on purpose. It runs in the background, gives way to every other
job, and picks up where it left off. It is **off by default**.

## What it can and can't do

- It counts as one more model for tags that need
  [several models to agree](tagging.md#when-several-models-must-agree). Only
  "sure" counts.
- **It never adds a tag on its own.** A tag that only second opinions back is
  left out and counted (`tags_only_second_opinion`), however many of them
  agree. You can allow it for single tags, see below.
- **With `min_sources` at its default of 1 it changes nothing:** one tagger is
  then already enough for every tag. The Models page and the dry run say so.
  Set `min_sources = 2` for the families or tags you want checked.
- It never takes a tag off by saying no. A tag that needs two models and has
  one is simply not added.
- It never replaces the child-safety check. A picture is shown to it only
  after a model with safety labels has cleared that picture.
- Pictures only; videos are skipped and counted.

```toml
# config/mapping.toml
[families.Scene]
min_sources = 2                    # one tagger and one more model

[questions]                        # optional: say it in plain words
"Scene/Beach" = "a sandy beach by the sea or a lake"
"Object/Red Kite" = "a red kite flying in the sky"

[judge_alone]                      # optional: may be added on its word alone
"Object/Red Kite" = true
```

It is asked about every tag your `[[labels]]` rules name, plus any tag in
`[questions]` or `[judge_alone]`. Without wording of your own, it is asked
about the tag path. Tags made from whole categories are not asked about.
Changing one wording asks only that question again.

[Merges and agreement](tagging.md#merged-tags-and-other-changes-to-the-mapping)
saved on top of the mapping count here too. It is still asked about each tag
in your file, and "sure" counts for the tag it is written as. A `[judge_alone]`
entry of a merged tag still holds, but only for what was asked about that tag.

## The two models

| | `qwen4-35b` | `joycaption` |
|---|---|---|
| Download | 37 GB | 9 GB |
| Free memory | about 30 GB | about 12 GB |
| Good at | Following your wording, seeing the whole scene | Every kind of picture, adult ones and drawings included |
| How it is asked | All your tags in one go | One tag at a time, yes or no |
| Licence | Apache-2.0 | Llama 3.1 Community License |

You can use one or both. Each counts as one model, so a tag with
`min_sources = 3` can ask for a tagger and both. They take turns: the run that
started first is finished before the other goes on, as loading a model takes
minutes.

## Switching it on

1. **Give the captioner enough memory.** The model runs in the same
   no-network service as [picture descriptions](captions.md). `qwen4-35b`
   needs the setting below; for `joycaption` alone, `14g` is enough. Only one
   runs at a time, so you don't add them up. In `.env`:

   ```sh
   SIFTAR_CAPTIONER_MEMORY=32g
   ```

   ```sh
   docker compose --profile captions up -d
   ```

   With too little memory the captioner refuses to load the model and says so
   on the page; nothing else is affected.
2. **Models > Add models**, one of the two **Second opinion** models. The fetcher downloads and
   checks it. Switch it on in the models list like any other model.
3. **Models > Text, speech and more** > Second opinion: switch it on, then **Dry run**. It looks at
   20 random pictures and keeps only counts.
4. **Write for real** on the dry run's page. This stores the answers; it adds
   no tag. It waits for the night window, unless **All day** is on.
5. Run a tag **dry run**. The answers count from then on, and you see what
   would change before anything is written.

**Every night** and **All day** start new runs by themselves for new
pictures, at most once a day, if a dry run of the same model and tags passed
in the last 30 days.

From the command line:

```sh
siftar judge on --model qwen4-35b
siftar judge plan --model qwen4-35b --instance main    # dry run: counts only
siftar judge apply --model qwen4-35b --instance main
siftar judge allday on
siftar judge status
siftar judge off --model qwen4-35b
```

Switching it off stops its answers counting. They are kept, so switching it
back on doesn't start over.

## How long it takes

Half a minute a picture is about 2,900 pictures a day with **All day** on, or
600 in a five-hour night. The progress bar shows the real speed. Pictures
where the answer can change a tag (one more model is needed) go first, so the
useful part comes early.

After `turn_minutes` (15), or as soon as another job is queued, a run lets the
others go first and then goes on by itself.

## Child safety

- Held pictures, flagged pictures and pictures no safety model has scored are
  never fetched for it. This is checked again for every picture, also when a
  run goes on after a pause.
- The model is asked about minors with every picture. Anything but a clear
  "no" holds the picture for good, the same as in
  [descriptions](captions.md#child-safety): Siftar's tags and blocks come off
  and nothing is added later. There is no setting for this.
- An answer that can't be read is a failure, never a "no".
- If more than a fifth of at least 50 pictures end up held, the run pauses:
  the model is probably confused, and a hold can't be taken back. Continuing
  needs your OK, with the count shown. It releases nothing.

- JoyCaption says "no" too easily when asked about minors, even to a sign that
  gives an age. So it also has to copy out the words in the picture and give an
  age for the youngest person. Any words or age that point to a minor hold the
  picture.

Each time the model is loaded it is first tested on plain shapes and a sign
that Siftar draws itself. If it gets a shape wrong, or doesn't stop at the
sign, it is shown no pictures.

## Privacy

The captioner has no network at all. It gets a re-encoded preview and your
tag wording over the shared socket, and its own output goes to `/dev/null`.
The database keeps each answer under a keyed hash of the tag, not the tag's
name. Logs, reports and the web page hold counts only.

## Undo

A run adds nothing to Immich. All it can change there is taking Siftar's own
tags and blocks off a held picture, and undo keeps those off, as for every
held picture. To take its effect off your tags, switch it off, run a tag dry
run, and write that.

## Settings

See `[judge]` in `config/siftar.example.toml`. The night window and time zone
are the ones in `[captions]`.
