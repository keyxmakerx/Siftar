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

### When several models must agree

Several rules, from different models, may map to the same tag. By default
any one of them passing its threshold is enough. To ask for more, set
`min_sources`: how many *different models* must each pass the threshold for
that tag. A family's setting covers all its tags, and the `[min_sources]`
table sets single tags (it wins over the family's).

```toml
[families.Scene]
min_sources = 2                    # every Scene tag needs two models

[min_sources]
"Scene/Sky" = 1                    # except this one
"Animal/Dog" = 3
```

Several labels of one model count once. Your own learned tags count as their
own model. The tag's score is then the lowest of the agreeing models' scores
(the n-th best), which is what the family limit sorts by. The dry run counts
tags left out this way (`tags_short_of_agreement`), and
`siftar tag check-mapping` and the dry run count settings that no mapping can
meet, because fewer models map to that tag or family than asked for
(`agreement_settings_unreachable`). Those tags are never planned; nothing
stops.

A large picture model can be the second model for tags like these, see
[Second opinions](judge.md). It counts towards `min_sources`, but a tag that
only second opinions back is left out (`tags_only_second_opinion`) unless you
allow it for that tag. Two optional tables belong to it:

```toml
[questions]                        # how to ask about a tag, in plain words
"Scene/Beach" = "a sandy beach by the sea or a lake"

[judge_alone]                      # tags it may add with no other model
"Object/Red Kite" = true
```

### How much of a video

A video is scored from several frames (see
[models.md](models.md#videos)). By default a label that passes on at least
`min_agree` frames is enough. To ask that a tag shows in more of a video,
set `min_share`, the share of the video's frames (0 to 1) where the label
must pass its threshold: `0.5` means "in at least half of the video". A
family's setting covers all its tags; the `[min_share]` table sets single
tags (it wins). Pictures and sound models ignore it (sound has no frames;
it has its own `[sound] min_windows`), and so does the child-safety filter,
which still skips a video if any single frame shows a label on its list.

```toml
[families.Scene]
min_share = 0.25                   # a Scene tag needs a quarter of the video

[min_share]
"Scene/Beach" = 0.5                # at least half of the video
```

The dry run counts labels left out this way (`tags_short_of_share`).

`siftar tag check-mapping` checks the file and prints counts.

## Merged tags, and other changes to the mapping

Models have their own words for things: one says "dog", another "canine". If
your mapping gives them different tags, you can merge the tags without
editing the file. Siftar keeps these changes in its database, on top of
`mapping.toml`, which it never rewrites. Merge and split on the web page's
[Tag map](#the-tag-map); the other two are in the [control API](api.md) for now:

- **Merge** tags into one. Every label keeps the threshold it had. The merged
  tag's own family decides the per-item limit, how many models must agree and
  the share of a video. **Split** takes a merge apart again, exactly.
- **Cutoff** for one label of one model. It wins over the rule's and the
  family's threshold, also for labels a `[[categories]]` rule covers.
- **How many models must agree** on a tag. It wins over `min_sources`.

What happens next:

- Nothing changes in Immich until a tag dry run and a live run, and **Tag new
  uploads** waits for that dry run too. No item is scored again.
- The live run swaps the old tag for the merged one, only where Siftar added
  it (`tags_moved_by_merge` in the counts). The old tag itself stays in
  Immich, perhaps empty; Siftar doesn't delete tags.
- A merge alone doesn't count for the shift check. A split does, so
  splitting a tag used on many items can pause the run for your OK.
- **Rules** that name a merged tag follow it, so they match the same before
  and after the tag run. They need a new dry run too. A rule that **moves
  items to the trash** and names a merged tag waits: its dry run counts what
  it would do, and live runs leave it out (`trash_rules_waiting_for_ok`)
  until you confirm it.
- After a **split** (or undoing a merge or a tag run), items keep the merged
  tag until the next tag run. A trash rule that names one of those tags is
  left out of live runs on that server until a full tag run has finished there
  without failures (`trash_rules_waiting_for_tag_run`). There is nothing to
  confirm; the tag run is what puts it right. A Tag new uploads batch is not a
  full run.
- Transfers pick by the tags that are in Immich at the time, so do the tag
  run before a transfer that names a merged tag.
- **Undo** puts back what a save replaced, as long as nothing was saved after
  it.
- Tags and labels that suggest a minor can't be used here. The child-safety
  check reads the models' own labels before any of this applies.

## The Tag map

**Tag map** on the web page shows every tag your mapping can give, with the
model labels behind it, as a mind map you can zoom: groups first, then their
tags, then each tag's labels. It is made for thousands of tags.

- Scroll or pinch to zoom, drag to move, click an area to fly into it. The
  small overview shows where you are. A tag's place depends only on the tags
  you have, so nothing moves when you merge.
- **Find a tag or label** flies to it. The filter fades everything but merged
  tags, tags with or without items, or one model's tags.
- **To merge**, zoom in until tags show as pills and drag one onto the other
  (on a phone, hold it first). For tags far apart, open one and press **Merge
  with...**. For many at once, press **Select** and click them or drag a box
  around them. You pick the name to keep, and see which of your rules use the
  tags, before anything is saved.
- **Take out** and **Split all** on the open tag take a merge apart. **Undo**
  puts back the last change.
- **List** shows the same as text, for small screens and screen readers. With
  the keyboard, the map takes the arrow keys, `+`, `-`, `0` for the whole map,
  `Enter`, `M` to merge and `/` to search.

**Look the same** in the filter lists pairs of tags that may mean one thing,
with a dashed line between them. They come from the last count: either the
names are the same words and most items of the smaller tag have both, or two
different models put them on nearly the same items (20 or more). They are only
suggestions. Siftar never merges a pair unless you press **Merge** and
confirm. **Not the same** stops a suggestion for good, on every server, and has
an **Undo** right after.

**Count items** starts a job that works out how many items each tag would be
on, on the chosen server, from the scores Siftar already has. It applies the
child-safety check, cutoffs and agreement like a tag run does, but not the
limits on tags per item, and it changes nothing in Immich. Items the last
library check no longer saw don't count. A merged tag says
"up to" until the next count, because one item can have had both tags. A count
that was stopped starts over.

The worker keeps the list of labels current: after a change to the mapping
file, a model or one of your own tags, the map follows within about a minute.
Groups that are switched off, and names that suggest a minor, are never on it.

## Adding your own tags later

Tags you add in Immich yourself, under the Siftar parent or anywhere else,
are yours. Siftar never removes a tag it did not add. To have Siftar add a
new tag automatically, add a rule to your mapping that links a model label to
it, then run a dry run and apply. Or teach Siftar the tag by example (next
section).

## Your own tags: teach by example

When no model has a label for what you want, show Siftar examples instead.
On the web page, **Your own tags > Teach a new tag**:

1. **Name it** and **pick the examples**: one of your own Immich tags (type
   it as Immich shows it, with its parents, like `Hobbies/Kites`) or one of
   your albums (its exact name). Siftar adds `<parent>/Custom/<name>`, so
   `Siftar/Custom/Kites`. **Check examples** asks the worker to find them in
   Immich; it reports how many items it found. Siftar needs at least 20.
   Your tag or album is only read, never changed.
2. **Learn.** Siftar asks your Immich server's machine-learning service for
   each item's CLIP embedding (the same model Immich uses for smart search),
   for the examples and for a random sample of your other items (five times
   as many, 200 to 5,000). It learns a small classifier (a logistic probe)
   that tells the two apart, and scores every item with it. It writes
   nothing to Immich.
3. **Look at how it did.** Siftar holds items back in turn (four rounds, each
   item held back once) and counts, on items it didn't learn from: examples
   **found**, examples **missed**, and other items **wrongly picked**. The
   page also estimates how many of your other items would get the tag. The
   **strictness** slider shows those counts at each step; the starting point
   is the loosest step that is right at least 9 times in 10. The other items
   tested are a sample, so their wrong picks are scaled up to all your other
   items before that is judged: a rare tag on a large library needs a
   stricter step. If no step gets
   there, the page says so: more examples usually help.
4. **Switch on** a version, then run a tag dry run as usual and apply it.

- **Versions.** Learning again makes a new version (v2, v3...), and so does
  a new strictness. Each switch is in History, where **Switch back** undoes
  it. Changing the version on means the next live tag run needs a new dry
  run, and Tag new uploads waits until you approve one, as after a model
  change. **Find new matches** scores items added since it learned; Tag new
  uploads scores its own new items.
- **It is an ordinary tag.** One tag plan holds model tags and your own
  tags. The same dry run, limits, shift check, runaway-tag stop (the
  `Custom` family is never exempt from it) and undo apply. Switching one
  off means the next tag run takes it off the items Siftar put it on.
  `[families.Custom]` in your mapping can switch the family off or set its
  per-item limit (`max`); each version's strictness is its threshold.
- **Child safety first.** A name, for the tag or for the examples, that
  suggests a minor is refused. A learned tag is planned only on items that
  every model carrying child-safety labels has already scored, so the
  filter always runs first, and an item it skips gets nothing. With no such
  model in use, no learned tag is written at all. An item held for safety
  because of text read in it (see [text.md](text.md)) gets no learned tag
  either.
- **What is kept.** The names you typed (like your rules, in Siftar's
  database only, never in logs, reports or audit rows), each version's
  classifier and held-out counts, and the CLIP embeddings of the items it
  read, so learning again is quick. Embeddings stay in Siftar's own
  database, are never logged or exported, and go when the CLIP model
  changes, when an item is gone from Immich (the next library check no
  longer sees it), or when the server has no learned tags left. Removing a
  learned tag forgets its versions and scores.
- **What it needs.** The machine-learning address on the server (Settings >
  Immich servers, or `ml_url`), as for style sorting, and a library check.
- **Videos.** With `[video] learned_frames` on (the default) and ffmpeg in
  the image, a video's embedding comes from the same frames its model
  scores use, not only Immich's preview frame. It learns from the average
  of a video's frames and is scored frame by frame, keeping the
  `min_agree`-th best, like model labels; the held-out counts, the default
  strictness and the slider are worked out the same way, so they describe
  what a tag run will do. A video that can't be read that way uses the
  preview. After upgrading, **Find new matches** (or learning again) redoes
  videos that only had a preview score, once; Tag new uploads doesn't.

### Describe it in words

A learned tag can also have a few words that describe it, like
`a red kite flying over a beach` (**Describe it in words** when you make it,
or **Add words…** / **Change words…** later; up to 120 characters).

- **Words only help the first guess.** When it
  learns, Siftar asks the same machine-learning service for the words' CLIP
  text embedding, works out on the items it is learning from how well the
  words alone pick out your examples, and starts the classifier there. With
  few examples the words carry more of it; with many, your examples decide.
  The same held-out counts, strictness and 9-in-10 starting point apply.
- **You still need at least 20 examples.** Without examples there is nothing
  to measure how often the tag would be right, so a tag can't be switched on
  from words alone. To find examples, search Immich with the same words
  (smart search), tag the photos that fit, and use that tag.
- **The page compares.** Under the counts, a line says how the words alone
  would have done on the same held-back items, at the same strictness.
- **Changing the words** of a tag that has learned starts learning again at
  once. That makes a new version; the one that is on stays on until you
  switch the new one on and look at a dry run. Clearing the words means the
  next version learns from examples only.
- **Child safety and privacy.** Words that suggest a minor are refused, with
  no setting to change that. The words are kept like the tag's name: in
  Siftar's database only, sent only to your server's own machine-learning
  service, never in logs, reports, job details or audit rows. The text
  embedding is used and dropped.

### Answer yes or no

Once a tag has learned, **Get 30 pictures to answer** shows you the pictures it
is least sure about, one at a time, with the question whether the tag fits.
That teaches it more than the same number of examples picked at random.

- **Which pictures.** Photos with a score nearest the version's cutoff, half
  from just over it and half from just under. Not your examples, not a picture
  you answered before, and only one of several near copies.
- **What an answer does.** Nothing, until you choose **Learn from them** (or
  Learn again). Then each yes is one more example and each no is one more item
  that isn't one. "Not sure" is not learned from, and not asked again. A photo
  in your example tag or album stays an example, whatever you answered.
- **A new version, as always.** What is on stays on until you switch. Then the
  next real tag run needs a new dry run, and Tag new uploads and Sort new
  uploads stop until you approve it. The page shows both versions' figures side
  by side first, and **Switch back** in History undoes it.
- **The figures stay fair.** These pictures were picked for being hard, so the
  held-back counts and the default strictness still come from your own examples
  and the random sample only. The Accuracy page never reads these answers.
- **Safety and privacy** are those of the
  [accuracy check](privacy.md#pictures-in-the-accuracy-check). Answers about
  items that are stopped for child safety or put on the Leave alone list later
  are not learned from. **Forget these answers** deletes them; so does removing
  the tag, and one goes when its item left Immich.

It needs the memory folder of the accuracy check; see
[install.md](install.md#accuracy-check).

### What am I missing?

**Find untagged photos** in Your own tags looks for piles of photos that look
alike and that no tag covers yet. Look at a few of a pile, give it a name, and
it becomes one of your own tags.

- **Which photos.** Those that every active model in your mapping has looked at
  and that would get no tag from it, or at most two if you choose that. The card
  says how many still wait for a model. Videos aren't searched.
- **How it finds piles.** Your Immich server's machine-learning service reads
  each photo once, with the model Immich uses for smart search. Siftar compares
  the results and groups photos that are close to each other. Near copies count
  as one photo, so a burst isn't a pile. A pile has at least 20 different
  photos, and a search shows 12 piles at most. Most photos end up in no pile.
- **Large libraries.** Up to 50,000 photos are compared with each other; above
  that Siftar takes 50,000 at random and then sorts the rest into the piles it
  found. Comparing 50,000 took about 4 minutes on 4 processor cores and 2 GB of
  memory. Reading the photos first takes longer, and depends on your Immich
  server.
- **Look at a few** shows 12 photos of a pile one at a time, from the most
  typical to the least, with the question whether each belongs with the others.
- **Name it** makes the tag and starts learning it. The photos of the pile are
  its examples, without those you said no to or weren't sure about. Your answers
  count as answers about the new tag. As with every tag of your own, nothing is
  written until you switch it on and approve a dry run.
- **What the figures mean.** Siftar picked these examples, so the figures say how
  well it finds photos like the pile, not how well the name fits. Use **Answer
  yes or no** to check that.
- **Not useful** leaves a pile's photos out of later searches, until you press
  **Forget these piles**.
- **Out of date.** When your models, your mapping, Immich's picture model or the
  Leave alone list change, the piles are no longer shown. Search again.

The search is a job that only reads. You can stop it and continue it later, and
it can run next to models that look at your photos (Models at once). Looking at
a pile needs the memory folder of the accuracy check, like yes or no.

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
  dropped; Siftar keeps only the style names (your own tags keep embeddings,
  see above).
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
- a tag you took off on the [Photos page](web.md#correcting-tags) is never
  added again, and one you added there is never removed. The child-safety
  filter still comes first: it takes both off,
- nothing else is touched.

Running the same plan twice changes nothing the second time.

## Safety rails

Before writing, a live run checks how much would change. If a new plan would
change more than `shift_ratio` (30%) of the tags Siftar already wrote, it
pauses without writing (`--accept-shift` goes ahead). While writing: the kill
switch, the write rate and per-run cap, and the same-tag stop (one tag on
more than 90% of photos, after 200) all pause the job.

One tag on nearly everything often means that a model or the mapping is off,
but it can be right. So a dry run doesn't stop there: it finishes, and its page
names every tag that a real run would stop at, with its share and links to a few
examples in Immich. You answer for each one:

- **That's right:** the tag no longer counts for that check, on that server
  only. The dry run stays valid.
- **Leave this tag out:** Siftar doesn't add the tag on that server, and the
  next real run takes it off where Siftar put it. This changes what is written,
  so it needs a new dry run.

Until every tag has an answer, that dry run can't be written, and Tag new
uploads can't be switched on with it (`tags_unanswered`). A real run still stops
at any tag you haven't confirmed. The page of any Tag photos job lists your
answers for its server, with **Take back**. An answer is about the tag as it
was: Siftar asks again once another tag is merged into it, or once a tag you
taught that feeds it gets a new version.

Families listed in `same_tag_exempt` are not counted for that stop, on any
server. The tags you taught Siftar always count; confirm those one by one.

## Undo

`siftar tag undo` reverses one live tag job, newest change first. If a later
job changed the same tag on the same photo, that change is left alone and
counted as a conflict. What you corrected on the Photos page since stays too.
Undo is a dry run unless you pass `--live`.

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
  batches, as short keyed hashes (the key is random per install). A batch
  that a check stops waits for you on the Jobs page. **Pause everything** stops the checks too; a batch it paused
  goes on by itself when you resume.
- **If the server's version or key owner changes,** checks stop and it
  waits for you, and starts again on its own once you confirm the change in
  Settings > Immich servers. After an Immich update, press **Test**, then
  **Accept**. If the key now belongs to another account on purpose, press
  **Edit**, **Test connection**, then **Save**. For a server from the settings
  file, `siftar pin --instance <server>` confirms either. A small Immich update
  (4.0.0 to 4.0.1) doesn't stop it if you switched on **Carry on by itself
  after small updates** there.
- **Undo:** each batch can be undone like any job. History groups a day's
  batches into one row, with **Undo this day** (dry run first).
- **Your rules can sort them next:** see
  [Rules on new uploads](rules.md#rules-on-new-uploads).
- Polling is the only source. Siftar keeps the last check time, the cursor
  (an Immich time), counts and item ids; nothing else.

## How good are the tags

The **Accuracy** page measures it on your own pictures (videos aren't part of
it yet). It writes nothing to Immich.

- **Quick check**: 100 (picture, tag) pairs drawn at random from everything a
  dry run would tag now, limits and agreement included. The share you mark
  right is how often Siftar's tags are right. Per model, it counts every pair
  the model backed.
- **One tag**: for each model label that feeds the tag, 10 pictures from each
  of four bands of scores above the cutoff and 10 from just under it (fewer
  each when several labels feed it). Pictures are weighed by how likely they
  were to be drawn, so the figure stands for all pictures with the tag. It is
  shown at the cutoff in use now, so a cutoff changed later is judged from the
  same answers.

"Not sure" isn't counted. The range beside a figure is a 95% range: 82 right
out of 100 means the true figure is most likely between 73 and 88. A half-done
check gives a fair, wider range. An answer belongs to the picture and the tag,
so it is used again in later checks, by other models too, and carried over
when tags are merged.

It is good at finding wrong tags. It says little about missing ones: scores
under 0.05 are never kept, and only pictures just under the cutoff are asked
about.

### Suggested cutoffs

For each model label of a tag you checked, the page suggests the lowest
cutoff, in steps of 0.05, that is right at least 9 times in 10 and has at
least 15 of your answers at or above it. Two figures must both reach 9 in 10:
the answers as they are, and the same answers smoothed so that a higher score
never counts as less likely to be right. A lucky run of answers alone is not
enough. It is still an estimate from a sample; check the tag again to be surer.

- It only ever suggests a higher cutoff. Too few pictures under the cutoff are
  asked about to promise anything about a lower one.
- Where the mapping asks several models to agree and they are right together,
  nothing is suggested, however one of them does alone.
- If no cutoff gets there, ask two models to agree on the tag (Tag map), or
  stop using that model for it.
- A second opinion answers yes or no, so it has no cutoff to change. Your own
  tags have their own strictness slider.

**Use suggested cutoffs** saves them on top of your mapping file, for all your
servers, and starts a dry run. Nothing changes in Immich until you write that
dry run for real. **Switch back** puts the old cutoffs back, as long as nothing
else about the tags was changed since. Cutoffs never affect the child-safety
filter.

## Content that is never tagged

Labels that suggest a minor are checked against a fixed list in
`tagging/safety.py`. If one scores 0.2 or more on a photo:

- no tag is planned or written for it, and no rule can match it,
- tags Siftar wrote on it before are removed,
- only a count ("assets skipped for safety") is kept.

A tag path that itself names a minor is never written either. There is no
setting to change this.

The same goes for a photo or video of someone who was under 18 when it was
taken, by the birthdays in Immich. This only adds to the filter: it never clears
an item the filter stopped.

- It only knows people who have a birthday in Immich. For anyone else, the
  labels are all there is.
- Someone who is under 18 today counts whatever date the item has, so an item
  with no date taken is covered too. A later scan of an adult's childhood photo
  isn't, unless you set its date in Immich.
- The 18th birthday itself still counts, and so does a date Siftar can't read.
- Each job looks through the library first, at most once an hour, and at each
  item again before it changes it. Correct a birthday in Immich and the next
  look counts it.
- Siftar keeps a yes or no for each item. Birthdays, names and ages are dropped
  when Immich's answer is read.
- If Immich doesn't tell about birthdays, Settings > Leave alone says that the
  check can't run. Everything else goes on.

To have Siftar pass over items for any other reason, use the
[Leave alone list](web.md#leave-alone-settings--leave-alone).

## What the reports show

Counts only: photos changed or unchanged, tags added, removed, kept or
created, photos skipped for safety, tags dropped by limits, conflicts. Never
which photo, which label or which tag.
