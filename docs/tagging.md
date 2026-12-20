# Tagging

Siftar turns what its local models say about a photo into tags in Immich.
Every tag it makes lives under one parent tag (`Siftar` by default), so it
is easy to see, hide or remove everything Siftar did.

## How a label becomes a tag

1. A model scores each photo: a list of labels, each with a number from 0
   to 1 (how sure it is).
2. **Safety check.** If any label that suggests a minor scores 0.2 or more,
   the photo is skipped completely (see below).
3. **Your mapping** says which labels become which tags. It is your own file,
   kept outside the repository. Start from `config/mapping.example.toml`.
4. **Thresholds and limits.** A label must beat its rule's threshold (or its
   family's). Each family keeps only its best few tags per photo, and each
   photo gets at most `max_tags_per_asset` tags.

Tag paths look like `Family/Name`, for example `Scene/Beach`. The family is
the first part. Families can be switched off and have their own threshold
and limit.

```toml
[families.Scene]
threshold = 0.4
max = 5

[[labels]]
model = "example-tagger"
label = "beach"
tag = "Scene/Beach"
```

For models with thousands of labels, a `[[categories]]` rule maps every label
in one of the model's categories to `<Family>/<Label In Title Case>`.

`siftar tag check-mapping` checks the file and prints counts.

## Adding your own tags later

Tags you add in Immich yourself, under the Siftar parent or anywhere else,
are yours. Siftar never removes a tag it did not add. To have Siftar add a
new tag automatically, add a rule to your mapping that links a model label to
it, then run a dry run and apply.

## Styles: the right models for each picture

With style sorting, each photo or video is first put in a style: **photo**,
**drawing**, **3d** or **text** (screenshots, documents). A model's manifest
lists the styles it is made for, and scoring runs a model only on items of
those styles, so a drawing tagger isn't run on holiday photos.

- **How the style is found.** Siftar asks your Immich server's
  machine-learning service for the picture's CLIP embedding (the same model
  Immich uses for smart search) and compares it with a few neutral sentences
  per style (`routing/prompts.toml`). The top style is kept, plus a second one
  when it is close (`second_min`). If no style is clear (`min_confidence`), the
  item is "not clear" and every model runs on it. The embedding is used and
  dropped; Siftar keeps only the style names.
- **What it needs.** The machine-learning address on the server (web page:
  Settings > Immich servers; settings file: `ml_url`), and Siftar's worker
  able to reach it (put Immich's machine-learning service on the
  `siftar_internal` network too). It needs no API key and no extra key
  permissions. Without it, every model runs on every item, as before.
- **Child safety comes first.** A model whose labels include any on the
  minor-safety list runs on every item, whatever styles its manifest names.
  Siftar checks this from the model's own labels file; a manifest can't turn
  it off. So style sorting never narrows what the child-safety filter sees.
- **Running it.** **Sort by style** on the Models page, or `siftar route
  --instance main`. It writes nothing to Immich, so it has nothing to undo.
  Tag new uploads sorts its own new items before scoring them. Changing the
  CLIP model or the sentences sorts everything again.
- **What the page shows.** How many items are in each style. Never which.

```toml
[routing]
enabled = true
clip_model = "ViT-B-32__openai"   # match Immich's smart search model
second_min = 0.25
min_confidence = 0.45
```

## Dry run first, always

```
siftar tag plan  --instance main     # counts what would change; writes nothing
siftar tag apply --instance main     # writes; needs a recent dry run of the same mapping
siftar tag undo <job> --instance main          # counts what undo would do
siftar tag undo <job> --instance main --live   # puts things back
```

`apply` refuses to run unless a dry run of the same mapping finished in the
last `dry_run_max_age_h` hours (72 by default).

## What gets written

Siftar compares the plan with what it wrote before (its ledger), not with
the photo's other tags:

- a planned tag Siftar has not written yet is added; if the photo already has
  it (you added it yourself), Siftar leaves it and does not claim it,
- a tag Siftar wrote that is no longer planned is removed,
- nothing else is touched.

Running the same plan twice changes nothing the second time.

## Safety rails

Before writing, a live run checks how much would change. If a new plan would
change more than `shift_ratio` (30%) of the tags Siftar already wrote, it
pauses without writing (`--accept-shift` goes ahead). While writing: the kill
switch, the write rate and per-run cap, and the same-tag stop (one tag on
more than 90% of photos, after 200, means something is wrong) all pause the
job. Families listed in `same_tag_exempt` are not counted for that stop.

## Undo

`siftar tag undo` reverses one live tag job, newest change first. If a later
job changed the same tag on the same photo, that change is left alone and
counted as a conflict. Undo is a dry run unless you pass `--live`.

## Tag new uploads

Each Immich server has a **Tag new uploads** switch, off by default (web
page: Overview and Settings; command line: `siftar autotag on|off|status
<server>`). When it is on, the worker asks Immich every `poll_minutes`
(5) what changed since its last check, and tags new photos and videos for
real in small batches (`batch_size`, 50), up to `max_items_per_day` (2,000)
per server in any 24 hours; the rest wait, counted. Settings are in the `[autotag]` section.

- **Before it can be switched on**, the whole library must have been tagged
  once on that server (a dry run, then a live run), and a tag dry run of the
  current mapping and model versions must have finished within
  `dry_run_max_age_h`. Watching starts from where that full run started, so
  nothing added in between is missed.
- **What is picked up:** items new to Siftar, items whose file changed (by
  Immich's checksum), and items a library check found but nothing scored.
  Not items whose details changed: Siftar's own tag writes change those too.
- **A change of models or mapping** makes it wait. New items are still
  counted, but nothing is tagged until you run a new dry run and approve it
  (switching on again does that).
- **Every batch is an ordinary live tag job,** with the same rails as any
  other: kill switch, write rate, breaker, identity check, shift check (on
  items that already had Siftar tags) and the child-safety filter. The
  same-tag stop remembers the last `same_tag_min_assets` items across
  batches, as short keyed hashes (the key is random per install). A batch that a check stops waits for you on the
  Jobs page. **Pause everything** stops the checks too; a batch it paused
  goes on by itself when you resume.
- **If the server's version or key owner changes,** checks stop and it
  waits for you. Once the server matches what was pinned again (after a
  planned upgrade or key change, confirm it with **Test and save** in
  Settings > Immich servers, or `siftar pin <server>`), checks start again
  on their own.
- **Undo:** each batch can be undone like any job. History groups a day's
  batches into one row, with **Undo this day** (dry run first).
- Polling is the only source. Siftar keeps the last check time, the cursor
  (an Immich time), counts and item ids; nothing else.

## Content that is never tagged

Labels that suggest a minor are checked against a fixed list in
`tagging/safety.py`. If one scores 0.2 or more on a photo:

- no tag is planned or written for it, and no rule can match it,
- tags Siftar wrote on it before are removed,
- only a count ("assets skipped for safety") is kept.

A tag path that itself names a minor is never written either. There is no
setting to change this.

## What the reports show

Counts only: photos changed or unchanged, tags added, removed, kept or
created, photos skipped for safety, tags dropped by limits, conflicts. Never
which photo, which label or which tag.
