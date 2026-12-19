# Rules

Rules sort your library using the tags Sifter wrote. A rule says: when an
asset has these tags, put it in this Sifter album, archive it, favourite it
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
`favorite` and `rating` (0 to 5). Rules run in order. When two rules set the
same field differently, the first wins and the conflict is counted.

## Dry run first, always

```
sifter rules check                      # checks the file, prints counts
sifter rules plan  --instance main      # counts what would change; writes nothing
sifter rules apply --instance main      # needs a recent dry run of the same rules
sifter rules undo <job> --instance main [--live]
```

If a live run would change more than `large_change_ratio` (25%) of assets,
and at least 20 of them, it pauses before writing anything. Run it again
with `--confirm-large` to go ahead. The kill switch and write rate apply as
for tagging.

## What Sifter touches

- **Albums.** Sifter creates its own albums (named `Sifter: <album>` by
  default) and adds assets to them. It removes an asset later only if Sifter
  added it. Albums you made are never touched. If you put an asset in a
  Sifter album yourself, Sifter leaves it there.
- **Archive, favourite, rating.** Sifter remembers the value it found and
  the value it set. When no rule wants that field any more, the old value
  comes back, but only if the field still has the value Sifter set. If you
  changed it yourself, your choice stays and Sifter lets go of it.

Trash, the locked folder and stacks are not part of rules yet. They will
come with their own extra confirmation.

## Undo

`sifter rules undo` reverses one live rules job, newest change first. A
change a later job made to the same album or field, or a field you changed
by hand, is left alone and counted as a conflict.
