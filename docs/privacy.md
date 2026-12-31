# Privacy

Siftar organises private libraries. Nobody, human or AI, should have to see a
library's content to build, run, debug or support it. These rules make that
true by construction, and the test suite enforces them.

## What never leaves the server

Content, thumbnails, file names, paths, captions, descriptions, EXIF and
per-asset results (which tags an asset got). Models run offline. Only the
model fetcher has internet access, and only to Hugging Face. The web service
connects out only to the SMTP host in `[mail]` and the notification URLs you
set up, and a notification holds counts per event code and a link to the
page, never a name or id of what is waiting.

ONNX Runtime, the library that runs the models, reports its own use to Microsoft
by default. Siftar switches that off before the library loads.

There is one exception, off until you turn it on: an AI app you connect in
Settings > AI access can read tag names, counts per tag and album names, as
far as you allow. What it reads goes to the company that runs the app. See
[ai.md](ai.md). The names of tags and albums you made yourself are a permission
of their own, denied until you change it. An app never learns which items a tag is on.

## Album and tag names in New transfer

When you open New transfer, the worker reads the names, ids and item counts of your
own albums on the two servers, and the names of Siftar's tags there, so you can pick. Only a signed-in page gets them.
They are never logged, and are deleted from the local database after five minutes.

## Previews

To score a photo, Siftar asks Immich for its preview, decodes it in memory,
runs the model and drops it. Pictures are never written to disk, and their
metadata (EXIF, comments) is never read. Only the model's label scores are
kept, in the local database.

Videos are the one exception to "never on disk": the playback file is held in
a private temporary folder (a RAM disk in the example compose file) while a
few frames are read, then deleted. ffmpeg runs with local files only and its
output discarded.

## Pictures in the accuracy check

Siftar shows pictures in two places: the marking screen, and the
[Photos page](#pictures-on-the-photos-page). The accuracy check uses the
marking screen, and so do yes or no and looking at a pile in Your own
tags; the same rules hold for all three.

- The worker fetches the previews of a check's sample from Immich, makes them
  smaller, drops their metadata and puts them in a RAM disk (`tmpfs`) under
  random names. A folder that isn't in memory is refused. The web service
  reads them there; it still has no Immich key and no way to reach Immich.
- One is served only to a fully signed-in session, only while its check is
  open and it is not answered, and never cached.
- A picture is deleted after the answer to the next one (so the last answer
  can be undone), when the check ends, after 24 hours at the latest, and when
  Siftar is stopped.
- The child-safety check runs when the sample is drawn, when a picture is
  fetched and each time it is served. A picture that any model ever flagged,
  that is held, or that an active model with the child-safety labels hasn't
  scored is never shown. Neither is one on the Leave alone list, or any at all
  while a change to that list hasn't been read yet. Without such a model there are no checks at all.
- Like any memory, a RAM disk can reach the swap file of a machine that is
  short of memory. Encrypt or switch off swap if that matters to you.

Your answers, with the item id and the tag, stay in the local database.
**Forget all answers** deletes them, and those of an item that left Immich go
by themselves. Answers about your own tags are kept apart from those, with the
item id and the tag's number. **Forget these answers** or removing the tag
deletes them.

## Pictures on the Photos page

The Photos page shows many small pictures, and which item has which of Siftar's
tags. Only a fully signed-in session gets either. AI apps can't reach any of it.

- The page asks for the pictures it shows and for those of the next page. The
  worker fetches them from Immich, makes them smaller, drops their metadata and
  puts them in the same RAM disk, under random names.
- They are deleted 10 minutes after the page last asked for them, sooner when
  there are more than 300 or they take more than 20 MB, and all of them when
  the worker starts. They are never cached by the browser on disk (`no-store`).
- The child-safety check runs when a picture is asked for, again with a fresh
  look at the item in Immich before it is fetched, and each time it is served.
  The rules are those above: never one that was flagged or held, is of someone
  under 18, is on the Leave alone list, or that not every active model with the
  child-safety labels has scored. Such items are counted, never listed.
- For sorting, the database keeps how sure the models are of each tag, by item
  id. Clear everything in the Danger zone deletes it.
- What you correct is kept by item id and tag id in the record of changes, like
  every other change, so that it can be undone and later runs keep to it. No
  clear in the Danger zone deletes that.
- Tags and item ids stay out of the address bar, the tab's title, the logs and
  the audit log.

## Piles of photos without tags

**What am I missing?** in Your own tags compares photos by the numbers (the
embedding) that your own Immich server's machine-learning service gives for
each. They go nowhere else.

- The child-safety check and the Leave alone list come first. A photo that
  isn't clear is never sent for this and is in no pile and no pile's size. The
  job's report has two numbers: how many the child-safety check kept back,
  without the reasons, and how many were left alone.
- The database holds which item ids are in which pile, your answers about them,
  and the embeddings. All of it goes 30 days after the search, or at once with
  **Forget these piles**, except the embeddings while one of your own tags on
  that server needs them. A photo that left Immich goes too. If you marked a
  pile as not useful, its ids stay until you forget the piles.
- When you name a pile, its item ids go with the new tag, and are deleted when
  you remove that tag.
- A pile has a number, nothing else. Its name exists once you type one, and is
  kept like the name of any of your own tags. AI apps can't see piles.

## Duplicate videos

**Duplicate videos Immich misses** on the Rules page reads videos from your own
Immich server to compare them. Nothing goes anywhere else.

- The child-safety check and the Leave alone list come first: a video that isn't
  clear is never read, and never in a group. It is checked again before each
  video is read, when videos are compared, when the page shows a group, when you
  answer, and in the rules run. The report has one number for all that the
  child-safety check kept back, without the reasons.
- One video at a time is held in the folder for videos (`[video] tmp_dir`, a RAM
  disk in the example compose file) and deleted straight away, also after a stop
  or a fault. What a killed worker left there goes when the next search starts.
- What stays is a fingerprint in the database: for each eighth of a second, how
  much an 8 by 8 grid of the picture moved, and whether each part was lighter or
  darker than the average. It is far too coarse to show a picture, but it says
  something about the video, so treat the database as private. With it are the
  length, size, dimensions and Immich's checksum of each video, and the groups.
- All of that goes 30 days after the search, or at once with **Forget this
  search**. What you said (same, or not the same) stays as item ids with the
  same few numbers until you take it back or press **Forget what I said was not
  the same**. A video that left Immich goes after the next library check.
- None of it is in logs, reports, job settings or the audit list, and AI apps
  can't see it. The page shows lengths, sizes and links to Immich, no pictures.

## What logs, metrics and reports may hold

- Counts, ratios, durations and sizes.
- Error classes and error codes defined in Siftar's code.
- Opaque ids: Immich asset UUIDs, job ids, instance slugs.
- Code locations (`module:line`) in crash reports.

Nothing else. `siftar.safelog` refuses any plain string as a field value, never
reads exception messages, and strips the message from third-party log
records. In strict mode (`SIFTAR_LOG_STRICT=1`, always on in CI) a violation
fails the test; in production it is redacted and counted.

## Text read from pictures

Reading text in pictures (off by default, see [text.md](text.md)) is the one
place Siftar handles a description. It reads the description and the text the
model found into memory, writes Siftar's own marked block back into Immich and
drops both. The database keeps only a fingerprint (an HMAC with a key in the
database) of the block it wrote, so it can tell its block from yours.

Describing pictures ([captions.md](captions.md)) works the same way. The model
runs in the captioner service, which has no network at all; the worker hands
it re-encoded previews over a unix socket in a RAM disk only the two share.
The captioner's own output goes to `/dev/null`, and Siftar logs only its exit
codes and restart counts.

Second opinions ([judge.md](judge.md)) use the same service. The model is also
given the wording of your tags, over the same socket. Its answers are kept as
scores under keyed hashes of the tags, never the tags' names.

Speech in videos ([speech.md](speech.md)) works the same way too. The worker
streams the video from Immich straight into ffmpeg's input; ffmpeg's sound
output and whisper-cli's words come back through pipes into memory, and
nothing touches the disk. Neither program gets the asset id, the server
address or a key on its command line, and both run with an empty environment.
Their messages go to `/dev/null`; only exit codes are logged.

## What the database holds

Ids, scores, plans, the ledger, history, your answers in accuracy checks and
about your own tags, which items are in a pile of photos without tags, and
fingerprints and groups of duplicate videos. No table has a column for a file name, path, caption or description. With AI access on, it also keeps the
names you gave your connections (their keys and sign-in tokens only as a hash), the tags you hid,
the changes AI apps asked for with their reasons, and a list of their last calls.
If you let an app use your own tags and albums, the database holds the names of
those for an hour at most, and they are deleted at once when no app may see them
any more. A change that uses such a name keeps it, and so does the ledger entry
of a renamed album, so that you can see and undo it. None of these names are ever
logged. The Leave alone list holds the ids of albums and people and the names of
the tags you typed, with the ids of the items they cover. For the check for people
under 18 it holds only the ids of the items that didn't pass: never a birthday, a
name, an age or which person it was. Rules can ask for people,
places, days, cameras and your albums. Siftar reads those from Immich when the
rules run, holds each item against the rules at once and keeps only which rules
match, in memory, until the run ends. The database gets the number of items such
a rule matched, under a keyed hash of the rule, and the ids of the Siftar albums
that rules about people or places fill, so that AI apps never see their names.
What you typed stays in your rules file (and its backups): logs, reports and
errors name a rule by its number only. Immich responses are parsed into models
that keep only the fields Siftar needs, so the rest never exists in memory
beyond the parse.

## How it is tested

- **Privacy canary**: the mock Immich puts a canary string in every file name,
  path, caption, EXIF field, tag, user name and error body. Every scenario
  (outages, timeouts, garbage responses, bad keys, failing assets) then checks
  that the canary is absent from logs, reports, exception text, CLI output,
  metrics and the database file.
- **Code rules**: no `print`, no `logging` or `traceback` outside `safelog`, no
  exception formatted into a string.
- **Public images only**: development and tests use public, safe-for-work
  images. No real library data is ever used.

## Tag vocabulary

The repository ships tag families, thresholds and a safe-for-work example
mapping. The mapping from a model's raw labels to an operator's own tags is a
local file the operator writes and keeps out of the repository.

## Content that is never tagged

Before planning, Siftar checks every model label against a fixed list of words
that suggest a minor. If one scores 0.2 or more on an asset, the asset is
skipped completely: nothing is planned or written, Siftar's earlier tags on
it are removed, and only a count is kept. A tag path that names a minor is
never written. There is no setting to turn this off. See
[tagging.md](tagging.md).
