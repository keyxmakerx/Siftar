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
