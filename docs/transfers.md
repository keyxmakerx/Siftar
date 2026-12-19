# Transfers

A transfer copies items from one Immich server (the source) to another (the
target). It only copies: nothing on the source is changed or deleted.

## Setting up

Give each server a role in `sifter.toml`:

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
`album.create`, `album.read` and `albumAsset.create`.

## Picking what to copy

- **An album**: open it in Immich on the source and copy its address. The
  web page takes the link; the command line takes the album's id.
- **Sifter tags**: items that have all the given Sifter tags
  (command line and API).
- Optionally, name an album on the target for the copies (`--into`). Sifter
  makes it and owns it.

## What happens

Every transfer starts as a dry run. It counts what would be copied, what is
already on the target (same file, by checksum), the size, and the target's
free space. Nothing is copied.

When you write it for real, for each item Sifter:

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

## What isn't copied

Locked-folder items (never), hidden items, files over `max_file_bytes`, the
moving part of live photos, face names, stacks, shared-album membership and
descriptions edited in Immich (descriptions written into the file travel
with it). Each is counted on the result page.

## Undo

Undo moves Sifter's copies to the target's trash, where Immich keeps them
for a while. Items that were already on the target are left alone.

## Command line

```sh
sifter transfer plan  --from main --to backup --album <album id> [--into "Holiday"]
sifter transfer apply --from main --to backup --album <album id> [--into "Holiday"]
sifter transfer undo  <job id> --to backup [--live]
```

## Privacy

Logs, reports and the database hold counts, ids and checksums only. The file
name is read from the source and handed straight to the upload, so the copy
keeps its name; it is never stored or logged.

Moving (removing from the source after a checked copy) will come with the
trash and locked-folder work, behind its own confirmation.
