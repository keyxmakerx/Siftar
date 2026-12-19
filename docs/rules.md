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
an optional `type` (`image` or `video`). `then` takes `album`, `archive`,
`favorite`, `rating` (0 to 5), `stack` and `trash` (see below). Rules run
in order. When two rules set the
same field differently, the first wins and the conflict is counted.
`enabled = false` keeps a rule in the file but switches it off.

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

## What Siftar touches

- **Albums.** Siftar creates its own albums (named `Siftar: <album>` by
  default) and adds assets to them. It removes an asset later only if Siftar
  added it. Albums you made are never touched. If you put an asset in a
  Siftar album yourself, Siftar leaves it there.
- **Archive, favourite, rating.** Siftar remembers the value it found and
  the value it set. When no rule wants that field any more, the old value
  comes back, but only if the field still has the value Siftar set. If you
  changed it yourself, your choice stays and Siftar lets go of it.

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
- Favourites are never trashed; they are counted instead.
- A run pauses after `rails.destructive_cap` items, so you can look before
  it goes on.
- Siftar trashes an item once. If you take it back out of the trash
  yourself, later runs leave it alone.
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

## Locked folder

Siftar can't move items into Immich's locked folder: Immich only allows
that after you enter your PIN in the app, and an API key can't do it. That
is a good thing, so it stays that way. Siftar never reads locked items
either.

## Undo

`siftar rules undo` reverses one live rules job, newest change first. A
change a later job made to the same album or field, or a field you changed
by hand, is left alone and counted as a conflict.
