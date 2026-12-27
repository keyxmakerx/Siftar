# Rules

Rules sort your library using the tags Siftar wrote. A rule says: when an
asset has these tags, put it in this Siftar album, archive it, favourite it
or give it a rating. Start from `config/rules.example.toml`; your own file
stays outside the repository.

```toml
[[rules]]
title = "Beach days"
when = { all = ["Scene/Beach"], none = ["Style/Screenshot"], type = "image" }
then = { album = "Beach", favorite = true }
```

`when` takes `all`, `any` and `none` (tag paths without the parent tag) and
an optional `type` (`image` or `video`), and can ask for [people, places, days,
cameras and albums](#people-places-days-cameras-and-albums) too. `then` takes `album`, `archive`,
`favorite`, `rating` (0 to 5), `stack` and `trash` (see below). Rules run
in order. When two rules set the
same field differently, the first wins and the conflict is counted.
`enabled = false` keeps a rule in the file but switches it off.

## How much of a video

`share` in `when` asks that, on a video, the rule's tags show in at least
that share of its frames: `share = 0.5` is "in at least half of the video".
Each `all` tag must, and at least one `any` tag; `none` is unchanged (a
`none` tag anywhere in the video still stops the rule). Pictures ignore it.
On the Rules page it is **On videos, the tags must show in**.

```toml
[[rules]]
title = "Mostly beach videos"
when = { any = ["Scene/Beach"], type = "video", share = 0.5 }
then = { album = "Beach videos" }
```

A live tag run keeps each video tag's share (numbers only, in Siftar's own
database). Videos tagged before this update have none yet, so a share rule
matches them only after the next tag run; the rules dry run counts them
(`videos_share_unknown`).

## People, places, days, cameras and albums

A rule can ask for more than tags. On the Rules page this is **More
conditions**.

```toml
[[rules]]
title = "Lisbon with the family"
when = { any = ["Scene/Beach"], people = ["https://photos.example.org/people/00000000-0000-4000-8000-000000000000"], server = "main", places = ["Lisbon, Portugal"], taken_from = "2024-06-01", taken_to = "2024-06-30" }
then = { album = "Lisbon" }
```

| In `when` | Matches |
|---|---|
| `people` with `server` | Items that show at least one of these people. Paste the address of the person's page in Immich, or its id. A person exists on one server only, so the rule needs that server's name and does nothing on the others. |
| `places` | Items taken in one of these cities, states or countries, spelled as Immich shows them. `"Paris, France"` is only that Paris. |
| `taken_from`, `taken_to` | Items taken from this day, until this day, or both (both days count). |
| `cameras` | Items from one of these cameras: the make, the model, or both, as in `"Canon EOS R5"`. |
| `in_no_album = true` | Items that are in none of your albums. |

All of them must hold, beside the tags, and a rule still needs at least one
Siftar tag. Upper and lower case don't matter in places and cameras. If a rule
matches nothing, a name may be spelled differently in Immich: the dry run says
how many items each of these rules matches.

- **Your albums** are all the albums you can open in Immich, also those others
  share with you. The albums Siftar made don't count, and neither does what
  Siftar put in an album you let it use. When you file an item in an album of
  your own, the rule stops matching, and the next run takes back what it did.
- **The day** is the one Immich shows. When a file doesn't say when it was
  taken, Immich uses the date of the file, and doesn't say that it guessed.
- **People under 18.** The child-safety filter comes first. If a person's
  birthday is in Immich, a rule about them never matches photos and videos
  from when they were under 18. Neither does any other rule.
- **Trash rules** can ask for days and cameras, but not for people, places or
  albums. Those depend on what Immich recognises, which can change.

Siftar asks Immich for this each time the rules run, for the whole library, and
keeps none of it. The rules file holds the names of places and cameras and the
ids of people you typed.

**When Immich can't tell.** Rules take back what no longer matches, so Siftar
never takes "not known" for a no:

- An item that Immich hasn't read yet stays as it is. The dry run counts these
  (`assets_not_told`).
- When a person in a rule has no photos any more (deleted, merged into someone
  else, or Immich is finding faces again), or Immich tells no people or details
  at all, the job pauses with `rule_facts` and says which rule it is, by its
  number on the Rules page. Correct the rule, or wait until Immich is done, and
  start again.
- When such a rule would match less than half of what it matched in its last
  real run, and that was 20 items or more, the run pauses with `rule_drop`
  before it writes anything. That can be right, for example after you filed many
  photos yourself. The dry run warns about it. Continue if it is what you
  expect.

## Editing rules on the web page

The Rules page can add, change, reorder, switch off and delete rules. Tag
boxes suggest only the tag paths in your own mapping file, and a tag whose
group isn't in the mapping is refused. Saving:

1. checks the rules (the same checks as `siftar rules check`) and shows what
   would change, in counts, before anything is written;
2. refuses to save if the file changed on disk since the page loaded it, so
   hand edits are never lost;
3. copies the old file to `rules-backups/` in the data folder, then writes
   the new one in a single step, and records the save (hashes and counts
   only) in the database and the audit log;
4. goes straight into a dry run on the chosen server.

**Undo** under *Recent saves* puts the old file back, as long as the file is
still the one that save wrote. An undo is a save too, so it can be undone.
Undoing a save doesn't change Immich: if the rules were already written for
real, undo that job in History as well.

The page writes the file in its own plain layout, so comments in a
hand-written file are not kept (the backup still has them). The rules file
and its folder must be writable by Siftar for this to work; the example
`compose.yaml` mounts the `rules` folder writable for the web page only. A new or
changed trash rule can't be saved while `allow_trash` is off.

## Dry run first, always

```
siftar rules check                      # checks the file, prints counts
siftar rules plan  --instance main      # counts what would change; writes nothing
siftar rules apply --instance main      # needs a recent dry run of the same rules
siftar rules undo <job> --instance main [--live]
```

If a live run would change more than `large_change_ratio` (25%) of assets,
and at least 20 of them, it pauses before writing anything. Run it again
with `--confirm-large` to go ahead. The kill switch and write rate apply as
for tagging.

## Rules on new uploads

**Sort new uploads with your rules** is a switch for each server, off by
default (web page: Rules, and Overview once Tag new uploads is on; command line:
`siftar autorules on|off|status <server>`). When it is on, each finished batch
of [Tag new uploads](tagging.md#tag-new-uploads) hands its items to your rules,
which sort just those, for real.

- **Before it can be switched on**, Tag new uploads must be on, a full dry run
  of the rules must have finished within `dry_run_max_age_h`, with the rules,
  merged tags and tag setup in use now, and the same must have been written
  for real once. A dry run that finds nothing to change is enough by
  itself.
- **Any change to the rules, merged tags or tag setup** (the mapping, your own
  tags, second opinions) makes it wait, and so does undoing that real run. New
  items are still tagged and counted. Approving it again needs the same dry run
  and real run.
- **What it does:** albums, archive, favourite and rating. Trash rules, stacking,
  duplicates and album clean-ups only happen in the runs you start yourself; the
  switch says how many of them it leaves out. An item that a trash rule matches
  is left for your own run too.
- **Only new items.** An item that a rules run has touched before is passed over,
  also if you undid that, so it never takes anything back. The one exception is
  an item the child-safety filter stops: what rules did to it comes off. If a new
  item's tags change later, your next full run follows them.
- **Later looks.** Immich often recognises faces and places a while after the
  upload. So when a rule about people, places, days or cameras could still match
  a new item, Siftar looks at it again after an hour, a day and three more days.
  A later look only adds: it never changes or takes back what an earlier one
  did, and counts toward the daily limit. An item whose sorting you undid is
  left alone. Switching off cancels the looks that are waiting.
- **"In none of my albums" can be too early.** If your phone adds photos to an
  album a while after the upload, the rule sees them before that. Your next full
  run takes them back out.
- **Its own large-change check.** A small batch never reaches
  `large_change_ratio`. So Siftar compares how many of the last
  `same_tag_min_assets` (200) new items each rule matches with how much of the
  library it matched in the dry run. If that is more than `rule_jump_ratio` (0.5,
  so 50 points) higher, the batch pauses before it writes anything. Continue
  allows that rule until its share is back to normal, so one big import asks
  once. The check needs a full 200 items to compare, so a few holiday photos
  don't trip it. A rule that already matches more than half of the library can't
  trip it either.
- Every batch is an ordinary live rules job, with the batch size and daily limit
  of Tag new uploads and the same rails. A batch that waits for you doesn't hold
  up the tagging.
- **Undo:** History groups a day's batches into one row, with **Undo this day**.
  Undoing a day of Tag new uploads takes only the tags off. It says so if your
  rules sorted those items since, and you can undo that day's sorting as well.

## What Siftar touches

- **Albums.** Siftar creates its own albums (named `Siftar: <album>` by
  default) and adds assets to them. It removes an asset later only if Siftar
  added it. Albums you made are never touched. If you put an asset in a
  Siftar album yourself, Siftar leaves it there.
- **Archive, favourite, rating.** Siftar remembers the value it found and
  the value it set. When no rule wants that field any more, the old value
  comes back, but only if the field still has the value Siftar set. If you
  changed it yourself, your choice stays and Siftar lets go of it.
- **Nothing on your Leave alone list** (Settings > Leave alone). What rules did
  to those items before stays. A burst or duplicate group with one of them in it
  is left out whole, and an album on the list can't be adopted.
- For an item the child-safety filter stops, rules only take back what they did
  before.

## Trash

A rule can send items to Immich's trash:

```toml
[[rules]]
title = "Blurry shots to the trash"
when = { any = ["Quality/Blurry"] }
then = { trash = true }
```

Because this removes items from the timeline, it has more gates than the
other actions:

- It is **off** until you set `allow_trash = true` under `[rules]` in
  `siftar.toml`. Until then a dry run counts what would go, and a live run
  pauses before touching anything.
- A trash rule stands alone: it can't also add to an album or set fields.
- Writing it needs the server's name typed: on the web page, or
  `siftar rules apply --instance main --confirm-trash main`.
- Items go to Immich's trash, never deleted outright. Immich empties its
  trash after a while (30 days by default).
- Tags you added or took off on the Photos page never send an item to the
  trash: a trash rule must match without them as well. Taking a tag off can
  keep an item out of it. Other rules go by your corrections.
- Favourites are never trashed; they are counted instead.
- A run pauses after `rails.destructive_cap` items, so you can look before
  it goes on.
- Siftar trashes an item once. If you take it back out of the trash
  yourself, later runs leave it alone.
- If an [AI app](ai.md) changed an item's tags, the rule must match both on
  the models' tags and on the tags as they are now.
- Undo takes the items back out of the trash.

The API key needs `asset.delete` (which also covers taking items back out
of the trash), besides the permissions rules already use.

## Stacks

A stack rule groups bursts: items the rule matches that were taken within
`stack_within_s` seconds (10 by default, set at the top of the rules file)
of each other become one Immich stack.

```toml
stack_within_s = 5

[[rules]]
title = "Beach bursts"
when = { all = ["Scene/Beach"] }
then = { stack = true }
```

- The favourite goes on top, or else the first one taken.
- Items already in a stack (yours or Siftar's) are left alone. An item joins
  the first stack rule it matches.
- Items Siftar will send to the trash are not stacked.
- Siftar stacks an item once. If you take a stack apart, it stays apart.
- Undo takes Siftar's stacks apart; the items stay. A stack you changed
  since is left alone and counted.
- When each item was taken comes from Immich (`fileCreatedAt`), and is kept
  in Siftar's database only for this. Items without it are counted and
  left out.

The API key needs `stack.create`, `stack.read` and `stack.delete`.

## Album clean-ups

Beside `[[rules]]`, the rules file can tidy Siftar's albums. Each entry
stays in force: every rules run makes it so, and does nothing once it
already is. `enabled = false` switches one off. The Rules page has the same
under **Album clean-ups**.

```toml
[[albums]]
rename = "Beach"
to = "Seaside"

[[albums]]
merge = ["Beach", "Lake"]
into = "Water"
allow = true

[[albums]]
adopt = "https://photos.example.org/albums/00000000-0000-4000-8000-000000000000"
name = "Family"
allow = true

[duplicates]
stack = true        # or: album = "Possible duplicates"
```

- **Rename** gives a Siftar album a new name; it stays the same album, with
  the same items. Rules that still say the old name follow it. Only albums
  Siftar made can be renamed.
- **Merge** moves every item out of the listed Siftar albums into one Siftar
  album, also items you put there yourself (Siftar remembers those as yours,
  so rules never take them out later). The old albums stay, empty: Siftar
  never deletes an album, and the plan counts how many are left empty. Rules
  that still name an old album use the new one.
- **Adopt** lets Siftar manage one of your own albums: paste its link from
  Immich (or its id). Siftar keeps only the id, checks the album is yours,
  never reads or changes its name, and only ever takes out items it put in.
  Rules then use it by `name`, like any Siftar album, and so can a merge.
- **Duplicates** uses the duplicates Immich's own duplicate finder lists.
  `stack = true` stacks each group, the favourite on top, the same way burst
  stacks work: a group with an item already in a stack is left alone, and
  a stack you take apart stays apart. `album = "..."` puts them in a Siftar
  album, and takes a group back out once you've sorted it out in Immich.
  Siftar never deletes or trashes a copy and never picks which one to keep.
  It also takes the groups you said are the same under
  [Duplicate videos Immich misses](#duplicate-videos-immich-misses).

Merge and adopt change albums you may care about, so they have more gates:

- Each needs `allow = true` in its entry (the "I understand" switch on the
  page). Without it the rules file doesn't load.
- A run pauses after `rails.album_cap` (100) item moves and adoptions, so you
  can look before it goes on; running it again carries on.
- Moves count toward the large-change confirmation (25%).
- As always, a live run needs a recent dry run of the same rules.

Album names are yours: they stay in the rules file and Siftar's database,
and never appear in logs, reports or job counts. **Undo** in History
reverses each clean-up: items go back to the albums they came from (also
after a run that paused part way), a renamed album gets its old name back,
and an adopted album is handed back once no later job still uses it.

The Immich permissions each one needs are listed in
[install.md](install.md#which-permissions-each-feature-needs).

## Locked folder

Siftar can't move items into Immich's locked folder: Immich only allows
that after you enter your PIN in the app, and an API key can't do it. That
is a good thing, so it stays that way. Siftar never reads locked items
either.

## Undo

`siftar rules undo` reverses one live rules job, newest change first. A
change a later job made to the same album or field, or a field you changed
by hand, is left alone and counted as a conflict.

## Duplicate videos Immich misses

Immich compares one picture of each video, so most compressed or shortened
copies of a video escape it. The card **Duplicate videos Immich misses** on the
Rules page compares how the whole video moves instead. It only suggests:

1. **Find duplicate videos** reads Immich's list of videos, their lengths and
   sizes. The page then says how many videos would have to be read and roughly
   how much that is.
2. **Read and compare them** reads each of those from Immich once, one at a
   time, makes a fingerprint and deletes it. Then it compares the fingerprints.
   Nothing changes in Immich. You can stop it and continue later, and a later
   search only reads videos that are new.
3. The page lists groups that look the same, with length, size and a link to
   each video in Immich. Look at them there, then say **Same video**, **Not the
   same**, or leave one out of a group with **Not this one**.

"Same video" changes nothing by itself. The group goes to your `[duplicates]`
rule, so a rules dry run and a real run come first, and History can undo it. If
that rule is off, nothing happens to the group, and the page says so.

- **In a stack**, a favourite goes on top, else the largest picture, then the
  largest file. A stack shows that one video and hides the others behind it.
  **Take back** doesn't undo a stack that was made: History does.
- **In an album**, the next rules run takes a group out again after Take back.
- What you say changes what a rules run does, so it needs a new dry run. It
  doesn't stop your rules from sorting new uploads.
- "Not the same" is remembered, and two such videos never end up in one group,
  also not through one of Immich's groups. If they would, that group is left out
  of the run and counted. **Forget what I said was not the same** ends this.
- If the file of a video changes in Immich, what you said about it goes.
- A group with a video on your Leave alone list, or one the child-safety filter
  stopped, is left out whole, also if that happens later.

What it can't do:

- It compares the picture, not the sound. Two versions with other sound look the
  same to it.
- Videos under 3 seconds, videos that hardly move (a still picture, slides), and
  videos whose movement repeats itself (a loop, a spinner) aren't compared.
- Videos made from the same animated template can look the same. That is why you
  look before you say so.
- Strongly cropped, mirrored, sped up or re-edited copies are mostly missed, and
  so are copies much shorter than the longest one (under two thirds of it).

It needs an active model with child-safety labels, and compares only videos that
model has looked at.

What it takes, measured on 4 processor cores: 1 to 3 seconds for each video to
read (a 25 second clip in 720p to 1080p), plus the time your network needs. So
5,000 short clips take a few hours, once. Comparing 5,000 videos takes about 10
seconds and up to 850 MB of memory. For videos over 3 minutes it takes the last
minute and 20 seconds of every 2 minutes. One video at a time sits on the RAM
disk (`[video] tmp_dir`), so nothing piles up. The Server load setting applies.
