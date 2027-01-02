# Transfers

A transfer copies items from one Immich server (the source) to another (the
target). By default it only copies: nothing on the source is changed or
deleted. A **move** copies too, then sends each original to the source's
trash once its copy checks out (see [Moving](#moving)).

## On the web page

**Transfers > New transfer** asks for everything in one place:

1. **From** and **To**: the two servers. If Siftar isn't allowed to copy from or
   to one yet, a button allows it: it tests the connection, then saves. Settings >
   Immich servers lists that change, with **Undo**. A server from `siftar.toml`
   gets its role there (see below).
2. **What to copy or move**: an album (pick one of your own from the list, or paste
   an album's link), or photos and videos with certain Siftar tags (tick up to eight).
   With several tags, an item needs one of them, or all of them if you tick that.
3. **Tags on the copies**: all of Siftar's tags, only the ones you tick, or none.
   See [Tags on the copies](#tags-on-the-copies).
4. **Album for the copies**: filled in with the name of the album or tags. Change it, or empty it
   to copy without an album. If the target has an album of that name that a
   transfer didn't make, Siftar leaves it alone and makes a second one.
5. **Copy or move**, then **Start dry run**.

**Delete…** takes a transfer's dry run off the list for good, on Transfers or on its
own page. No photo is touched. Stop it first if it is queued or running. Once a dry
run has a real run, Siftar keeps both, because Undo and History need them.

If an API key lacks a permission this needs, the page names it. Tick it in Immich
and press **Check again**.

Siftar's worker reads the names of your albums and Siftar's tags when you open New transfer, also while a job
runs. They are deleted from Siftar's database after five minutes. The name you give
the album for the copies stays with the job.

## Setting up in the settings file

Servers added on the web page need nothing here. For others, give each a role in
`siftar.toml`:

```toml
[[instances]]
name = "main"
url = "http://immich-server:2283"
key_file = "main.key"
roles = ["tag", "source"]

[[instances]]
name = "backup"
url = "http://immich-backup:2283"
key_file = "backup.key"
roles = ["target"]
```

The source key needs `asset.read`, `asset.download`, `album.read` and
`tag.read`. The target key needs `asset.upload`, `asset.read`,
`asset.update`, `asset.delete` (undo only moves copies to the trash),
`album.create`, `album.read`, `albumAsset.create`, `albumAsset.delete` (undo
takes the copies out of their album first) and `server.storage`. To put tags on the
copies, it also needs `tag.read`, `tag.create` and `tag.asset`. For moves, the source
key also needs `asset.delete`, which covers sending originals to the trash
and, for undo, taking them back out.

## Picking what to copy

- **An album**: pick it from the list on the web page, or open it in Immich on
  the source and copy its address. The command line takes the album's id.
- **Siftar tags**: items that have all the given Siftar tags, or any of them. A tag counts the
  tags below it too. Tags you made yourself can't be picked by.
- Optionally, name an album on the target for the copies (`--into`). Siftar
  makes it and owns it.

## What happens

Every transfer starts as a dry run. It counts what would be copied, what is
already on the target (same file, by checksum), the size, and the target's
free space. Nothing is copied.

When you write it for real, for each item Siftar:

1. skips it if the target already holds the same file (it is linked into
   the album, if you named one, but not copied again);
2. downloads the original into one temporary file and checks it against the
   source's checksum;
3. uploads it with the same file name, dates and favourite, then checks the
   copy's checksum on the target. A copy that doesn't match goes to the
   target's trash and the item is counted as failed;
4. carries archive and star rating, and adds the copy to the named album.

It pauses before the target's free space would fall below `min_free_bytes`,
and after copying `batch_bytes`, so you can look before it goes on.

## Tags on the copies

A copy is an item of its own in the other account, so it has its own tags. If you
ask for it, Siftar puts the original's Siftar tags on the copy, under the same names.
Tags you made yourself in Immich are never copied.

What you change later doesn't reach the copies by itself. Run a transfer to the same
server again, with tags on the copies:

- new tags are added to the copies of what it picks, also where the file was there
  already;
- a tag that a transfer put on a copy comes off if the original no longer has it.
  This holds for the copies of all earlier transfers between the two servers, also
  those this one doesn't pick;
- the copies themselves always stay. To take them back, undo the transfer.

Tags someone put on in the other account stay, and a tag they took off isn't put on
again. If you later let Siftar tag the target server itself, that run decides about
Siftar's tags there.

A transfer that picks by tag or brings tags along waits in the queue while tagging is
queued or running on its source. It only sees tags that are written to Immich, not
those in a dry run.

## What isn't copied

Locked-folder items (never), hidden items, files over `max_file_bytes`, the
moving part of live photos, face names, stacks, shared-album membership and
descriptions edited in Immich (descriptions written into the file travel
with it). Each is counted on the result page.

Items on the source server's Leave alone list aren't copied or moved, and neither
are items of someone who was under 18 when they were taken.

## Undo

Undo moves Siftar's copies to the target's trash, where Immich keeps them
for a while. Items that were already on the target are left alone.

## Moving

A move is a copy followed by one more step per item: once the copy on the
target is there, not in the trash, and has the same checksum as the
original, the original goes to the source's trash. Nothing is deleted
outright, and Immich keeps trashed items for a while (30 days by default).

- The dry run counts the originals that would go to the trash.
- Writing it for real asks you to type the target's name
  (`--confirm-target` on the command line, `confirm_target` in the API).
- Siftar lists everything it will move before it starts, so trashing
  originals can't shift what comes next.
- It pauses after `rails.destructive_cap` originals in one run, so you can
  look before it goes on.
- Parts of live photos stay on the source, because their moving part isn't
  copied. Items whose copy doesn't check out stay too. Both are counted.
- Undo takes the originals back out of the source's trash first, then moves
  the copies to the target's trash. It needs both servers.

## Command line

```sh
siftar transfer plan  --from main --to backup --album <album id> [--into "Holiday"] [--move]
siftar transfer apply --from main --to backup --album <album id> [--into "Holiday"]
siftar transfer apply --from main --to backup --tag Scene/Beach --tag Scene/Sunset --any --with-tags
siftar transfer apply --from main --to backup --album <album id> --move --confirm-target backup
siftar transfer undo  <job id> --to backup [--live]
```

## Privacy

Logs, reports and the database hold counts, ids and checksums only. The file
name is read from the source and handed straight to the upload, so the copy
keeps its name; it is never stored or logged.
