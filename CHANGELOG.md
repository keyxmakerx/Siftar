# Changelog

All notable changes to Siftar are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Each release's section becomes its
notes on the GitHub releases page.

## [Unreleased]

## [0.1.0-beta.16] - 2027-01-02

The sixteenth public beta. You can delete models you no longer want, and transfers
that only had a dry run. It also closes a gap in the child-safety check.

Before you update, copy the `data`, `keyring`, `config`, `rules` and `secrets`
folders while Siftar is stopped. The database stays at version 37. Coming from
beta 15, the compose file and the Immich API keys stay as they are. From an older
version, read the notes of the versions in between too.

You can update during a job: when Siftar starts again, the job carries on from
its last finished batch.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.16/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.16` (CPU),
`0.1.0-beta.16-vulkan`, `0.1.0-beta.16-rocm`, and the model converter
`0.1.0-beta.16-converter`.

### Added

- **Delete models.** Every model under **Models > Your models** has a **Delete…**
  button, and shows how much disk space it takes. Siftar says first what would
  happen, switches the model off if it was on, and removes its files. What it stopped
  for child safety stays stopped. There is no undo, but a ready-to-use model can be
  added again and carries on where it was.
- **Delete a transfer's dry run.** A dry run you don't want, also one that stopped or
  failed, has **Delete…** on Transfers and on its own page. It leaves the list for
  good, and no photo is touched. One with a real run stays, because Undo needs it.

### Changed

- A model you switched off stays in the list, marked **Off**, with its own **Switch
  on…** button, instead of coming back as a "ready to switch on" card.

### Fixed

- **Keep current** now holds. Siftar forgot it within a minute or so and offered the
  new version again.
- Child safety: switching a model off could let go of an item it had stopped, if
  another version of the model had looked at it later and seen nothing. Now a flag
  from any version counts until a version in use has looked at the item itself.

## [0.1.0-beta.15] - 2026-12-31

The fifteenth public beta. Transfers can pick photos and videos by Siftar's tags, and
the copies can bring those tags along.

Before you update, copy the `data`, `keyring`, `config`, `rules` and `secrets`
folders while Siftar is stopped. The database is brought up to date on its own at
the next start (version 37), and Siftar makes a backup of it first. Coming from
beta 14, the compose file stays as it is. From an older version, read the notes of
the versions in between too.

Transfers that use tags need more from the Immich API keys: `tag.read` on the
source, and `tag.read`, `tag.create` and `tag.asset` on the target. New transfer
names what is missing. Everything else works with the keys you have.

You can update during a job: when Siftar starts again, the job carries on from
its last finished batch.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.15/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.15` (CPU),
`0.1.0-beta.15-vulkan`, `0.1.0-beta.15-rocm`, and the model converter
`0.1.0-beta.15-converter`.

### Added

- **Pick what to copy by tag.** New transfer can copy or move the photos and videos
  that have certain Siftar tags, instead of a whole album. Tick the tags in a list
  you can search. It takes what has any of them, or only what has all of them if you
  say so. The dry run names the tags it went by. The source's API key needs
  `tag.read` for this.
- **Copies bring their tags along.** Siftar's tags go on the copies, all of them or
  only the ones you tick, so whoever has the other account can search by them. Tags
  you made yourself in Immich stay behind. Running a transfer again adds new tags,
  and takes off those a transfer put on whose original lost them; the copies
  themselves stay. Undo takes the tags off too. The target's API key needs
  `tag.read`, `tag.create` and `tag.asset` for this.

### Changed

- **New transfer is simpler.** It says in one sentence what it is about to do, warns
  if tagging isn't finished, and keeps the album name and Copy or Move folded away.
- A transfer that picks by tag or brings tags along waits in the queue until tagging
  that is queued or running on its source is done.

## [0.1.0-beta.14] - 2026-12-30

The fourteenth public beta. A fix release: the Photos and History pages no longer
fail once Siftar has recorded many changes.

Before you update, copy the `data`, `keyring`, `config`, `rules` and `secrets`
folders while Siftar is stopped. Coming from beta 13, the database (version 36),
the compose file and the Immich API key stay as they are. From an older version,
the database is brought up to date on its own at the next start, and Siftar makes
a backup of it first; read the notes of the versions in between too.

You can update during a job: when Siftar starts again, the job carries on from
its last finished batch.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.14/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.14` (CPU),
`0.1.0-beta.14-vulkan`, `0.1.0-beta.14-rocm`, and the model converter
`0.1.0-beta.14-converter`.

### Fixed

- The Photos and History pages failed with an error 500 once Siftar had recorded
  about 20,000 changes. The database needed a temporary file to sort them, and
  the web page's container has no place for one. It now sorts in memory. The
  compose file stays as it is.

## [0.1.0-beta.13] - 2026-12-27

The thirteenth public beta. The new Photos page shows which picture has which
tag and lets you correct them, and copying an album to another server is easier
to set up. It also closes a gap in the child-safety check: undoing a run could
put Siftar's tags back on an item that a model had flagged.

Before you update, copy the `data`, `keyring`, `config`, `rules` and `secrets`
folders while Siftar is stopped. The database is brought up to date on its own
at the next start (version 36), and Siftar makes a backup of it first. An older
version can't open it after that, so going back means putting the copy back.
Coming from beta 12, the compose file and the Immich API key stay as they are.
From an older version, read the notes of the versions in between too.

After the update, Siftar sorts your library for the Photos page in the
background. With thousands of photos, that can take a few minutes. The pictures
need the same in-memory folder as the Accuracy page; if it is missing, that page
says what to add to the compose file.

You can update during a job: when Siftar starts again, the job carries on from
its last finished batch.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.13/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.13` (CPU),
`0.1.0-beta.13-vulkan`, `0.1.0-beta.13-rocm`, and the model converter
`0.1.0-beta.13-converter`.

### Added

- **Photos**, a new page. It shows your photos and videos by tag, with small
  pictures and the least sure tags first, so wrong ones are quick to find. Search
  your tags, show only photos or only videos, and open one to see how sure the
  models are of each tag. **Couldn't be read** lists what Siftar couldn't look at
  and why, with links to Immich and **Try again**. Pictures are held in memory
  only, behind your sign-in, and you can blur or hide them.
- **Correct tags on the Photos page.** Take a wrong tag off or add a missing one,
  for one picture, for those you select, or for every item with a tag. You see
  what will change before it is saved to Immich. Siftar remembers your corrections:
  later runs keep to them, and **Your corrections** can undo each one. Tags you
  gave in Immich yourself are never touched.

### Changed

- **New transfer is easier to set up.** Pick the album from a list you can search,
  with the number of items in each, instead of pasting its link (the link still
  works). The copies go in an album of the same name unless you change it, in any
  language. If Siftar isn't allowed to copy from or to a server yet, one button
  there allows it. If an API key lacks a permission, the page names it before you
  start instead of the job stopping on it.

### Fixed

- Undo could put Siftar's tags back on an item, or put it back in Siftar's albums,
  after a model had flagged it for child safety. Undo now looks at what the models
  said once more, right before it writes, and leaves both off.

## [0.1.0-beta.12] - 2026-12-26

The twelfth public beta. Links into Immich open at the address you use yourself,
you can dismiss a dry run you don't want, and Settings has a Danger zone to
clear previews or start over.

Before you update, copy the `data`, `keyring`, `config`, `rules` and `secrets`
folders while Siftar is stopped. The database is brought up to date on its own
at the next start (version 33), and Siftar makes a backup of it first. An older
version can't open it after that, so going back means putting the copy back.
Coming from beta 11, the compose file and the Immich API key stay as they are.
From an older version, read the notes of the versions in between too.

If links to Immich open an address your browser doesn't know, like
`http://immich-server:2283`, go to Settings > Immich servers and set the
**Browser address** of that server.

You can update during a job: when Siftar starts again, the job carries on from
its last finished batch.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.12/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.12` (CPU),
`0.1.0-beta.12-vulkan`, `0.1.0-beta.12-rocm`, and the model converter
`0.1.0-beta.12-converter`.

### Added

- **Danger zone** in Settings. **Clear previews** removes dry runs you never
  wrote for real. **Clear everything** makes Siftar forget your library, scores,
  jobs and answers, and keeps your settings and the tags you taught. Neither
  changes anything in Immich, and changes that are still in Immich can still be
  undone afterwards. Clearing everything asks for your password, and switches off
  tagging and sorting new uploads until you have looked at a new dry run.
- Settings > Immich servers has a **Browser address** for each server: where you
  open Immich yourself, like `https://photos.example.com`. It works for servers
  from the settings file too, and can be undone.
- **Dismiss a finished dry run** you don't want to write, on Overview, on Jobs
  or on its page. It stops waiting for your review, nothing is written, and
  Overview lets you start again. **Put back** on its page takes it back.

### Fixed

- Links to photos, people and albums, and the Open Immich button, opened the
  address Siftar's worker uses, which is often a name that only Docker knows.
  With a browser address set, they open there. Siftar's own calls don't change.
- An older dry run of Tag photos could be written for real from its page while a
  newer one with the same rules still asked about a tag on nearly everything.
  Now that waits for your answer too.

## [0.1.0-beta.11] - 2026-12-25

The eleventh public beta. Siftar asks you when a tag would go on nearly every
photo instead of just stopping, and finds duplicate videos that Immich misses.

Before you update, copy the `data`, `keyring`, `config`, `rules` and `secrets`
folders while Siftar is stopped. The database is brought up to date on its own
at the next start (version 31), and Siftar makes a backup of it first. An older
version can't open it after that, so going back means putting the copy back.
Coming from beta 10, the compose file stays as it is. The Immich API key needs
nothing new either, unless you want to look for duplicate videos: that needs
`duplicate.read` to leave out what Immich lists itself. From an older version,
read the notes of the versions in between too.

If a dry run of Tag photos is paused by the runaway-tag check, press **Continue**
on it after the update: it goes on to the end and then asks you about the tag.

You can update during a job: when Siftar starts again, the job carries on from
its last finished batch.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.11/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.11` (CPU),
`0.1.0-beta.11-vulkan`, `0.1.0-beta.11-rocm`, and the model converter
`0.1.0-beta.11-converter`.

### Added

- **Duplicate videos Immich misses**, on the Rules page: Immich compares one
  picture of each video, so most compressed or shortened copies escape it.
  Siftar compares how the whole video moves and lists the ones that look the
  same, with their length, size and a link. It first tells you how many videos
  it would have to read. You say which are the same, and your duplicates rule
  then stacks them or puts them in an album, after its dry run. It never
  deletes anything. It doesn't compare sound, videos under 3 seconds, or ones
  that hardly move or repeat themselves. The API key needs `asset.view` and
  `duplicate.read`.
- **A tag on nearly everything? Siftar asks you.** A dry run of Tag photos no
  longer stops when one tag would go on more than 90% of items. It finishes,
  names each such tag with its share and links to a few examples in Immich, and
  asks whether that is right. **That's right** is remembered for that tag on
  that server. **Leave this tag out** stops Siftar from adding it there, after a
  new dry run. You can take both back. Until you answer, nothing can be written
  from that dry run, and a real run still stops at any tag you haven't said yes
  to. A dry run that an older version paused there can be continued.

### Fixed

- After an Immich update, one Accept is enough. Accept in Settings now also
  continues the jobs that waited for it, and names them on the button. Before,
  the job still said the server looked different and had to be continued too.

## [0.1.0-beta.10] - 2026-12-23

The tenth public beta. Your rules can sort new uploads by themselves and ask
for more than tags, your own tags learn from a yes or no, a stopped job can go
on, and Siftar leaves alone what you tell it to.

Before you update, copy the `data`, `keyring`, `config`, `rules` and `secrets`
folders while Siftar is stopped. The database is brought up to date on its own
at the next start (version 29), and Siftar makes a backup of it first. An older
version can't open it after that, so going back means putting the copy back.
Coming from beta 9, the compose file stays as it is. The Immich API key needs
nothing new either, unless you use rules for photos "in none of my albums" or
put albums on the Leave alone list: both need `album.read`. From an older
version, read the notes of the versions in between too.

If your library has birthdays of children, read the last entry under "Added"
before you update.

You can update during a job: when Siftar starts again, the job carries on from
its last finished batch.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.10/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.10` (CPU),
`0.1.0-beta.10-vulkan`, `0.1.0-beta.10-rocm`, and the model converter
`0.1.0-beta.10-converter`.

### Added

- **Continue** a job you stopped. Siftar notes which items a job covered when
  you press Stop, so it goes on with the rest, also after an update. This works
  for dry runs, real runs, and models looking at your photos. If the tag
  mapping, rules, models or the Leave alone list changed in between, it says so
  and asks for a new dry run, because the two halves wouldn't match. The same
  now goes for a dry run that was paused or cut off by a restart. Jobs stopped
  before this version can't be continued.
- **Answer yes or no** in Your own tags: Siftar shows you 30 pictures one of
  your own tags is least sure about, and your answers become examples the next
  time it learns. They change nothing before that, and they don't count towards
  the figures on the Accuracy page. The pictures follow the same rules as there:
  in memory only, and never one the child-safety filter stopped or one on your
  Leave alone list.
- **What am I missing?** in Your own tags: Siftar searches the photos that have
  no tag yet for piles that look alike. You look at a few photos of a pile, give
  it a name, and it becomes one of your own tags, with the pile as its examples.
  The search changes nothing in Immich and can be stopped and continued. Photos
  the child-safety filter stopped or on your Leave alone list are never part of
  it. Siftar deletes the piles 30 days after the search, or when you say so.
- A tag of your own that is switched on now shows a newer version next to the
  one in use, with a button to switch. Before, you had to switch it off first.
- **Sort new uploads with your rules**, on the Rules page and Overview: once
  Tag new uploads has tagged a batch, your rules put those items in the right
  albums and set archive, favourite and rating. Off by default. It needs a dry
  run and a real run of your rules first, and waits for you when your rules or
  tags change. Trash rules, stacking, duplicates and album clean-ups still run
  only when you start them. History can undo it a day at a time.
- **Rules on more than tags**: a rule can also ask who is on a photo, where and
  when it was taken, with which camera, and whether it is in none of your
  albums. It still needs one of Siftar's tags. Siftar asks Immich each time and
  doesn't keep the answers. If Immich can't tell, or a rule suddenly loses most
  of its items, the job pauses and says which rule. New uploads get a second
  look after an hour, a day and three more days, because Immich finds faces
  later. The API key needs `album.read` for "in none of my albums", nothing new
  for the rest. AI apps never see the names of albums that rules about people or
  places fill.
- Rules now also take their changes back off an item that a model flagged for
  child safety, not only off items held for it.
- **Models at once**, in Settings under Server load: let up to four models look
  at your photos at the same time, on a server with memory to spare. It stays
  one at a time unless you change it. Jobs that write to Immich still run one
  at a time. If the worker runs out of memory, it goes back to one by itself.
- **Leave alone**, in Settings: a list of albums, people and your own tags that
  Siftar never touches. Nothing on it is tagged, moved, copied, stacked or
  described, or shown on the Accuracy page. What Siftar did before stays, and
  Undo still works on it. If the list can't be read from Immich, jobs pause.
- The child-safety filter also stops photos and videos of anyone who was under
  18 when they were taken, by the birthdays you set in Immich. It is always on,
  and Siftar's tags come off those items. It only knows people who have a
  birthday in Immich, and keeps only a yes or no for each item. It needs no new
  permission. **If your library has birthdays of children**, two things change:
  - The first tag and rules runs after this update take Siftar's tags and album
    changes off those items.
  - Transfers no longer copy or move those items. Before, they did, even when a
    model had flagged an item. In move mode they stay on the source server.

### Fixed

- A paused job says what happened and what to do about it, on its card, its own
  page and Overview, and says so if it paused again after you pressed Continue.
  A line at the top of every other page tells you that a job is paused, and
  Overview no longer says that nothing needs your attention then.
- Many photos or videos in a row that Immich couldn't deliver were taken for an
  outage: the job paused with "Immich stopped answering", and did so again after
  Continue. They are now set aside and the job goes on. After 25 in a row
  it pauses with a reason of its own, and Continue goes on after them.
- An Immich update no longer leaves a job pausing again after every Continue. The
  paused job now has one button that accepts the new version and continues, and
  Test in Settings has an Accept button too. In Settings > Immich servers you can
  switch on that jobs carry on by themselves after small updates (4.0.0 to
  4.0.1). A key for a different account still stops every job.
- A job that paused because Immich didn't answer now counts for notifications:
  it doesn't go on by itself.
- ONNX Runtime, the library that runs the models, reports its own use to
  Microsoft unless it is told not to. Siftar now switches that off in every
  image and every process. With the example compose file the worker has no route
  to the internet, so nothing could be sent before either. If you gave the
  worker another network, or run Siftar without containers, it may have been.
  Siftar only hands the library pixels as numbers, never a file name.

## [0.1.0-beta.9] - 2026-12-22

The ninth public beta. The web page has a new look with clearer layouts, also
on a phone, and a setting for how hard Siftar works your server.

Coming from beta 8, nothing else changes: the compose file, the database
(version 24) and the Immich API key's permissions stay as they are, so you can
also go back to beta 8. From an older version, read the notes of the versions
in between too. As always, it is wise to copy the `data`, `keyring`, `config`,
`rules` and `secrets` folders while Siftar is stopped.

You can update during a job: when Siftar starts again, the job carries on from
its last finished batch.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.9/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.9` (CPU),
`0.1.0-beta.9-vulkan`, `0.1.0-beta.9-rocm`, and the model converter
`0.1.0-beta.9-converter`.

### Added

- **Server load**, in Settings: let the models work full speed (as before),
  about half or about a quarter of the time. Siftar rests between photos and
  videos to keep to it, on the processor and the graphics card alike. It
  applies right away, also to a job that is running, and changes only how long
  jobs take, not the tags.
- The browser tab shows the page you are on and how far a job is, so you can
  follow it from another tab. The sieve at the top sifts while a job runs, and
  turns amber when Siftar is paused.
- When a real run ends while you are on another page, a short message at the
  bottom says what it did, with a link to undo it. It goes away by itself.
- After a dry run of the tags, the page shows how many tags go to each group
  of your tag mapping. Runs from before this version don't have it.

### Changed

- **Overview** starts with the one thing to do next, with the four steps on one
  line under it. Below are the latest changes, each with its way back, and how
  much of the library has tags. Health is one line that opens by itself when
  something is wrong.
- **Jobs** lists earlier jobs a line each, by day, with what each came to. A
  dry run and the real run made from it are one line.
- A finished dry run shows the result in large numbers. The safety checks and
  the full list of counts fold away, and open by themselves if a check stopped
  something.
- **Models** has three tabs: your models, models to add, and text, speech and
  more. Long explanations are behind "How it works".
- Rules show what each one does under its name. The tag map draws small groups
  closer together, and the Accuracy page lists four tags to check next, with
  the rest one click away.
- On a phone, the menu slides in, there is a search button, tables read as
  cards, and the button for the next step stays under your thumb.
- The web page is calmer. While a job runs, only what changed is redrawn, so
  progress bars glide, numbers count up, and text you selected stays selected.
  Opening another page keeps the one before until the new one is ready,
  without a flash of grey blocks, and Back returns to where you had scrolled.
  Windows and menus open softly, switches slide, and a finished step draws its
  tick. Nothing moves when your device asks for less motion.
- Rules slide to their new place when you move one, and the arrow you pressed
  keeps the focus, so you can press it again.
- In the accuracy check, the picture leaves to the right for yes, to the left
  for no and down for not sure, so a slip is easy to notice.

### Fixed

- The theme buttons in Settings show the new choice as soon as you press one.
- Labels like "Dry run" and "Reads only" can be seen on grey cards, and the
  green, amber and red ones are easier to read.
- Your own tags no longer shows a stray "null" under a tag's results.
- Text sits in the middle of buttons, and what you type in a field looks like
  the text around it. Server addresses no longer break in the middle of a word.
- Screen readers get a name for every progress bar and for Open Immich on a
  phone, and headings come in order. The Accuracy page no longer slides
  sideways on a tablet.

## [0.1.0-beta.8] - 2026-12-22

The eighth public beta. Tagging is now four steps with one button, the
Accuracy page suggests cutoffs, and Claude on the web and phone can connect by
signing in.

Before you update, copy the `data`, `keyring`, `config`, `rules` and `secrets`
folders while Siftar is stopped. The database is brought up to date on its own
at the next start (version 24), and Siftar makes a backup of it first. An older
version can't open it after that, so going back means putting the copy back.
Coming from beta 7, the compose file and the Immich API key's permissions stay
as they are. From an older version, read the beta 7 notes too.

You can update during a job: when Siftar starts again, the job carries on from
its last finished batch.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.8/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.8` (CPU),
`0.1.0-beta.8-vulkan`, `0.1.0-beta.8-rocm`, and the model converter
`0.1.0-beta.8-converter`.

### Added

- **Tag your library**, on Overview: the four steps to tags, in order (find
  your photos, models look at them, preview the tags, write the tags to
  Immich), with how many items each model has looked at. **Look and preview**
  does what is missing, one job after the other, and stops at the preview.
  Before, you had to know to run each model yourself between the library check
  and the tag dry run, and a dry run without that found 0 items.
- A tag dry run that finds nothing says why: no model has looked yet, no model
  is switched on, or the mapping file has no lines for it.
- The Models table shows how many items each model has looked at.
- **Suggested cutoffs** on the Accuracy page. After you check a tag, Siftar
  works out the lowest cutoff that would have been right 9 times in 10, and
  says how many pictures would lose the tag and how many of the right ones
  keep it. One button saves the suggestions and starts a dry run; another
  switches back. When no cutoff is good enough, or there are too few answers,
  the page says so.
- Claude on the web and phone can connect to **AI access** by signing in,
  without a key. You make the connection in Siftar, enter its client ID in
  Claude, and press Allow. Siftar must have an https address that can be reached
  from the internet; [docs/ai.md](docs/ai.md#connecting-claude-on-the-web-or-phone)
  shows how to open only what Claude needs. It follows Claude's published rules,
  but hasn't been tried with the real Claude apps yet. Database version 24.

### Fixed

- A model that is switched on and knows child-safety labels, but isn't in the
  mapping file, now looks at new uploads too, before they are tagged. What it
  flags gets no tags, but before this you had to run it yourself.

### Changed

- Clearer names for two jobs: "Check library" is now **Find photos**, and "Test
  a model" is now **Look at photos**. In New dry run, **Tag photos** now does
  all the steps; the single ones are still there.
- Second opinions are marked as such on the Accuracy page, not listed like a
  tagging model.
- An AI app's merge of two tags you marked "Not the same" on the Tag map always
  waits for you and says so, also when merging is set to Allowed.

## [0.1.0-beta.7] - 2026-12-22

The seventh public beta. Measure how good your tags are, merge tags on a map,
let an AI app help with tags and albums, and get second opinions from a large
picture model. Jobs are easier to follow, and the child-safety filter finds
more.

Before you update, copy the `data`, `keyring`, `config`, `rules` and `secrets`
folders while Siftar is stopped. The database is brought up to date on its own
at the next start, and Siftar makes a backup of it first. Everything works with
your old compose file, except:

- **Accuracy** needs the `siftar-check` volume
  ([docs/install.md](docs/install.md#accuracy-check)).
- **Second opinions** need more memory for the captioner
  ([docs/judge.md](docs/judge.md)). An older compose file also needs
  `mem_limit: ${SIFTAR_CAPTIONER_MEMORY:-6g}` in the `captioner` service.

Some features need more permissions on the Immich API key. The list is in
[docs/install.md](docs/install.md#which-permissions-each-feature-needs).

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.7/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.7` (CPU),
`0.1.0-beta.7-vulkan`, `0.1.0-beta.7-rocm`, and the model converter
`0.1.0-beta.7-converter`.

### Added

- **Accuracy**: a new page that shows how often each model is right, on your
  own pictures. Siftar draws a sample, shows you one picture at a time and
  asks whether the tag fits. Do a quick check of 100 random tags, or look
  closer at one tag. This is the first and only screen that shows pictures.
  They are held in memory only and deleted soon after you answer, and the
  child-safety check runs again before each one. Nothing is written to Immich.
  See [docs/tagging.md](docs/tagging.md#how-good-are-the-tags). Database
  version 19.
  **Compose change**: add the `siftar-check` volume to `siftar` and `web`
  ([docs/install.md](docs/install.md#accuracy-check)).
- Jobs show progress: a bar, items done and in all, about how long is left,
  and when the job last moved.
- The sidebar and Overview say whether the worker is busy, idle or not
  running. A queued job says what it is waiting for.
- A running job can be stopped. It ends after the item it is on, and what it
  wrote can be undone from History.
- A dry run and its real run link to each other. Finished dry runs show under
  "Waiting for you", on Jobs and on Overview.
- **Show older** on Jobs and on History, which stopped at 50 entries.
- The page says so when it can't reach Siftar, instead of showing old numbers.
- Every release is now tested against real Immich servers (v3 and v4) before
  it is published: tags, rules and transfers are written to a throwaway
  server and undone, and the model converter's hand-off runs for real.
- Merge tags that mean the same, set a cutoff for one model label, and ask for
  several models to agree on a tag, without editing the mapping file. The
  changes are kept in Siftar's database on top of the file, are checked first,
  can be undone, and need a new dry run before anything is written. See
  "Merged tags" in [docs/tagging.md](docs/tagging.md). Database version 18.
- **Tag map**, a new page: every tag and the model labels behind it as a mind
  map you can zoom, made for thousands of tags. Drag one tag onto another to
  merge them, or search, or pick several at once; split and undo at any time.
  **Count items** shows how many items each tag would be on, and suggests pairs
  that look the same; nothing is merged unless you say so. There is a list
  view for small screens and screen readers. Database version 21.
- **Switch off** on every active model in the Models table. Before, the only
  way to turn a model off was Switch back on its last switch, which went away
  as soon as another model was switched. It shows a dry run first, and
  **Switch back** in History turns the model on again. The version stays
  downloaded and tested.
- Switching a model off never loosens the child-safety filter: an item it had
  stopped stays stopped, whichever models are on. If it is the last model with
  the child-safety labels, the page says so before you confirm.
- **Second opinions** (off by default): a large, slow picture model, Qwen4 35B
  from the catalogue, checks your tags in the background. It counts as one
  more model for tags that need several to agree (`min_sources`), and never
  adds a tag alone unless you allow it for that tag. It only sees pictures a
  child-safety model has cleared. It needs about 30 GB of memory
  (`SIFTAR_CAPTIONER_MEMORY=32g`) and `min_sources = 2` to have any effect.
  See [docs/judge.md](docs/judge.md).
- **JoyCaption**, a second model for second opinions: smaller (9 GB, about
  12 GB of memory) and made for every kind of picture. It can be used beside
  Qwen4 or instead of it.
- **AI access** (Settings > AI access): connect an AI app to Siftar over MCP.
  It is off until you turn it on. Each app gets its own key and permissions
  (allowed, ask me or denied), which you can change at any time. It can see
  tag names, how many items each tag has, and album names. Tags can be hidden
  from every AI app. See [docs/ai.md](docs/ai.md). Database version 20.
- AI apps can ask to change things: put Siftar's tags on items or take them
  off, merge and rename tags, and make, rename and fill Siftar's albums. Siftar
  counts what would change first, and you approve it unless you allowed that
  kind of change. History can undo it. What an app changes never makes a rule
  send anything to the trash. Database version 22.
  A change that puts items in an album other people can see (shared, or with
  a public link) always waits for you and says so. The Immich API key
  permissions it needs are listed in
  [docs/install.md](docs/install.md#which-permissions-each-feature-needs);
  renaming an album needs `album.update`.
- Settings > AI access works on many things at once: set all of an app's
  permissions, answer all waiting requests or changes, and hide or stop hiding
  many tags. [docs/ai.md](docs/ai.md) has examples of what to ask for, and how
  to get real folders from albums.
- You can let an AI app use the tags and albums you made yourself in Immich. It
  is a permission of its own that starts as Denied, and every such change waits
  for your approval. Database version 23.

### Changed

- **Dry runs** is no longer a page of its own: Jobs lists everything, sorted
  into running now, waiting for you, and earlier. "Live" is now "Real run".
- A dry run can be written for real once. If that run fails or you stop it,
  you can write it again.
- Counts of a dry run say "Tags to add", not "Tags added".
- History lists one line per job instead of one per batch.
- Notifications no longer say that a job is waiting when it only waits for the
  night window. It goes on by itself.
- The captioner checks for enough memory before it loads a model, says so on
  the page when there isn't, and waits up to 15 minutes (was 5) for a model to
  load. Its memory limit can be set with `SIFTAR_CAPTIONER_MEMORY`.

### Fixed

- One picture whose description couldn't be used stopped the whole run. Now only
  that picture is skipped and tried again later; five in a row pause the run.
- Finished dry runs of text, captions, speech, model tests and library checks
  had no button to open them.
- A job that was running when the worker restarted stayed "Running" for ever,
  and held up tag new uploads. It now goes back in the queue.
- **Continue** started a job's counts again from zero.
- With Immich v3 or newer, videos could not be copied or moved to another
  server, and using one of your own albums in rules (adopt) failed. Immich
  changed how it reports a video's length and an album's owner.
- The install guide left out a permission that undoing a transfer into an
  album needs on the target server: `albumAsset.delete`. Without it the undo
  pauses; make a new key with it and press **Continue**.
- **Continue** showed on jobs that would only stop again (the runaway-tag
  check, or changed rules). They now say what to do, with **New dry run**.
- Changes from jobs older than the last 50 had no **Undo** in History.
- The page stopped refreshing while a button on it had the focus.
- The child-safety filter now counts what every model found on an item. Before,
  after a switch to a new version, what the old one had flagged stopped
  counting until the new one had checked the item. And tagging didn't see
  flags from a model that is on but not in your tag mapping.
- The child-safety filter now also finds written ages under 18 in text read
  from pictures, descriptions and speech, such as "15 years old" or "aged
  fifteen". Before, it only knew words such as "child". Items already read are
  checked for ages only when they are read again, for example after a switch
  to another model for that text.
- The child-safety filter checked only the part of a text that is short enough
  to write. It now checks all the text that was read.

## [0.1.0-beta.6] - 2026-12-21

A fix for beta 5's **Add** button for Hydra. No compose or database change.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.6/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.6` (CPU),
`0.1.0-beta.6-vulkan`, `0.1.0-beta.6-rocm`, and the model converter
`0.1.0-beta.6-converter`.

### Fixed

- Converting from the Models page finished the conversion and then reported
  "The converter stopped with an error" and threw the result away. The
  converter service read the conversion's answer as single-line JSON, but it
  is printed indented over several lines. It now reads it as printed, and a
  clean exit with the finished manifest counts as done (the fetcher still
  checks every file when it stores them).

## [0.1.0-beta.5] - 2026-12-21

The fifth public beta: add Hydra from the Models page, with no commands.
Catalogue downloads also show as they happen, and say why when one fails.
Read **Changed** below before you update: your compose file needs the
converter service, its `convert-work` volume and one new line in the
fetcher. There is no database change.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.5/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.5` (CPU),
`0.1.0-beta.5-vulkan`, `0.1.0-beta.5-rocm`, and the model converter
`0.1.0-beta.5-converter`.

### Added

- **Add Hydra from the Models page.** Hydra is now in **Add from catalogue**.
  Press Add, read what will happen, and Siftar downloads the pinned file,
  converts it with no network, stores and tests it, without any commands.
  The converter now runs as a small idle service that waits for the fetcher's
  note (the web page still can't start containers). Each conversion runs in
  a child process, so torch is only loaded while it works.
- Before it starts, Siftar checks free disk, free memory and the converter's
  memory limit. The page shows each step (downloading, converting, not
  running) and, if one stops, why, as a sentence. **Cancel** stops it at any
  step and removes what it made. Nothing is retried on its own.

### Changed

- `compose.yaml`: the `converter` service is no longer behind the `convert`
  profile. It runs `siftar converter`, mounts `./models` read-only and a new
  `convert-work` volume, which the fetcher mounts too. `./models/converted`
  is no longer used; by hand, convert to `/work/out` and import from there.
  Copy the converter service, the volume and the fetcher's new volume line
  into your compose file, then run `docker compose up -d`.

### Fixed

- `models import` for a converted model (Hydra) failed in the worker, whose
  model store is read-only. It now runs in the fetcher, which leaves a receipt
  instead of opening the database, and `models test` records that receipt
  first. Both say what went wrong as a code instead of a traceback.
- **Add from catalogue** now shows a download as it happens. Before, once the
  downloader picked a model up, the Models page kept showing what it knew
  before the click (often "Download failed" from an earlier try, or the Add
  button again) until the worker next caught up, so a working download looked
  like a failure until you reloaded the page. The downloader now also leaves
  its status in `models/requests/`, which the web page can read.
- A catalogue download that fails or is refused now says why on the page
  (for example, can't reach Hugging Face, a file didn't match its fingerprint,
  or the models folder isn't writable), as a code turned into a sentence.

## [0.1.0-beta.4] - 2026-12-21

The fourth public beta: more kinds of models. Hydra (converted once on your
machine), a body-region detector, tags you describe in words, better video
tagging with scene cuts and a "share of the video" score, and sounds in
videos. Read **Changed** below before you update: the database moves to
version 16, and videos you scored before are scored again once.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.4/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.4` (CPU),
`0.1.0-beta.4-vulkan`, `0.1.0-beta.4-rocm`, and the one-time model converter
`0.1.0-beta.4-converter`.

### Added

- **Sounds in videos.** A new kind of model (manifest `task = "sound"`) hears
  a video's sound, streamed through ffmpeg in memory like speech, and scores
  labels that your mapping turns into tags, with the usual dry run and undo.
  A sound counts only if it is there in two 10-second windows. Catalogue:
  `yamnet-sounds` (Google YAMNet, 521 AudioSet sounds, Apache-2.0). On
  purpose, a video where anything sounds like a child gets no tags from any
  model. A sound model never unlocks detector or learned tags on a picture.
  See [Sounds](docs/models.md#sounds).
- **Hydra, a large tagger for drawings, converted on your machine.** Hydra
  3.5 (Apache-2.0) is published only as safetensors, so Siftar converts it
  to ONNX once, in a new converter image with no network
  (`ghcr.io/keyxmakerx/siftar:converter`, torch CPU only, never in the
  runtime images). The three steps are `models fetch-source`, `convert` and
  `models import`. See [Converted models](docs/models.md#converted-models-hydra).
- **Patch-based (NaFlex) models.** `resize = "naflex"` in a manifest keeps
  each picture's shape and cuts it into patches.
- **`wd-eva02-tagger`** in the catalogue: WD EVA02 Large v3, the same
  labels as the drawing tagger, larger and more accurate.
- Docs: how to switch Immich's smart search to SigLIP2.
- Detector models (manifest `task = "detect"`): boxes become three scores per
  class (`<class>`, `<class>:count>=2`, `<class>:large`) and are never stored.
  Class names can come from the ONNX file's own metadata, checked as untrusted
  text. Detector tags are held until a model with the child-safety labels has
  scored the item; with no such model, none are planned. See docs/models.md.
- Catalogue: `nudenet-320n` (ONNX by deepghs, AGPL-3.0).
- Agreement: `min_sources` per family and a `[min_sources]` table per tag ask
  for that many different models to agree before a tag is added (default 1,
  as before). The dry run counts tags left out and settings no mapping can meet.
- **Describe your own tags in words.** A learned tag can have a short
  description; Siftar starts learning from the words (Immich's CLIP text
  embedding) and then from your examples, so fewer examples go further.
  The page shows how the words alone would have done. At least 20 examples
  are still needed. Words that suggest a minor are refused. See
  [docs/tagging.md](docs/tagging.md#describe-it-in-words).

- **Better video tagging.** Longer videos get more frames (2 a minute,
  6 to 24), taken from inside each shot after a quick scene-cut pass, so a
  short scene isn't missed. A new **share**, how much of a video a tag shows
  in, can be asked for in the mapping (`min_share`) and in rules
  (`share = 0.5`, "in at least half of the video", also on the Rules page).
  Learned tags read the same frames instead of only the preview, and their
  held-out counts score videos the way tag runs do. Child-safety labels
  still count on any single frame. Videos scored before are scored again
  once by the next score job (nothing is written to Immich until you run a
  tag run). See [docs/models.md](docs/models.md#videos).

### Changed

- The database moves to version 16 (two new columns for learned tags, frame
  counts on scores and embeddings, and each video tag's share). Back up
  `./data` first, as for every update.
- `compose.yaml` gains a `converter` entry (profile `convert`, run by hand,
  only needed for Hydra). Nothing else in the example changed.
- Videos scored before this update are scored again once by the next score
  job, with more frames. Nothing changes in Immich until you run a tag run,
  and its dry run shows the counts first.

## [0.1.0-beta.3] - 2026-12-20

The third public beta. Siftar can now learn your own tags from examples,
ships ready-to-use models and picks the right ones for each picture, reads
text in pictures, describes pictures and writes down speech in videos
(all three off by default), tidies albums and duplicates, and can send you
notifications. Read **Changed** below before you update: the worker mounts
one new RAM disk, and the database moves to version 14.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.3/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.3` (CPU),
`0.1.0-beta.3-vulkan` and `0.1.0-beta.3-rocm`.

### Added

- **Your own tags, taught by example.** Pick one of your Immich tags or
  albums as examples (20 or more) and name the tag; Siftar learns from
  Immich's own CLIP embeddings, shows how it did on items it didn't learn
  from (found, missed, wrongly picked, as counts) with a strictness slider,
  and once you switch a version on, the usual tag dry run adds
  `Siftar/Custom/<name>` to similar items. Versions, switch back in History,
  and the same rails and undo as model tags. Names that suggest a minor are
  refused; learned tags wait for the child-safety models on every item.
  Embeddings are kept in Siftar's database only. See
  [docs/tagging.md](docs/tagging.md).
- **Ready-to-use models.** Models > Add from catalogue (or `siftar models
  catalogue add <name>`) adds a starter model: a photo tagger
  (`vit-photo-tagger`) and a drawing and 3D tagger (`wd-vit-tagger`), both
  Apache-2.0, each pinned to one commit with a SHA-256 for every file. The
  fetcher downloads and checks it, the worker tests it, and you switch it on
  with a dry run first and switch back to undo. The example mapping has a few
  safe-for-work rules for each.
- **The right models for each picture.** With your Immich server's
  machine-learning address set (Settings > Immich servers, or `ml_url`),
  Siftar sorts items into photo, drawing, 3D or text with Immich's own CLIP
  model, and scoring runs only the models made for each style (manifest
  `styles`). Items whose style isn't clear run every model, and a model that
  knows any child-safety label always runs on everything. Sort by style on
  the Models page, or `siftar route`; tag new uploads sorts its own items.
  The page shows counts per style only. New `[routing]` settings.
- **Album clean-ups in rules.** New `[[albums]]` entries rename a Siftar
  album, merge Siftar albums into one, or let Siftar manage one of your own
  albums (adopt, by its link or id in Immich), and `[duplicates]` stacks the
  duplicates Immich found or puts them in a Siftar album. All of them work on
  the web Rules page too. Merge and adopt need `allow = true`, pause after
  `rails.album_cap` (100) moves a run, and count toward the large-change
  confirmation. Nothing is ever deleted, and Siftar never picks which copy to
  keep. Undo in History reverses each one, also after a paused run. Plans
  show counts only. See [docs/rules.md](docs/rules.md) for the Immich
  permissions each one needs.

- **Notifications.** Siftar can tell you by email, a JSON webhook or an
  ntfy-compatible push URL when something waits for you: a job paused by a
  safety check, a paused transfer or a failed copy check, an Immich server
  unreachable for over 30 minutes, a model update ready or held back, tag new
  uploads waiting, or a folder over 90% full. Messages hold counts and a link
  only; news close together is merged, rate limited, reminded after a day,
  and followed by an all-clear. Each way is off until set up in the new
  `[notify]` section and turned on in Settings > Notifications after a test.
  URLs and tokens live in their own files, mounted into the web service only.

- **Text in pictures** (off by default). With the catalogue's Text reader
  (`paddle-ocr-en`, Apache-2.0) switched on, Siftar reads printed text in
  pictures sorted into the Text style and adds it to each one's Immich
  description in a block marked "Siftar: text in picture", so Immich's search
  finds it. What you wrote is never changed, a block you edit is left alone,
  and undo takes the blocks back out. The child-safety filter screens the text
  first; a hit removes Siftar's tags and blocks from that picture and holds
  it. Siftar never keeps the text: only a fingerprint and counts. Models >
  Text in pictures, or `siftar ocr`. New `[ocr]` settings. See docs/text.md.

- **Describe pictures** (off by default). The catalogue's Picture describer
  (`smolvlm2-2b`, Apache-2.0) writes a short description of each picture into
  a block marked "Siftar: description", with the same rules as text in
  pictures. It runs in a new `captioner` service (compose profile
  `captions`) with no network at all, started only while there is work and
  tested on generated pictures each time. Written runs happen only in the
  night window (`[captions] window`, default 01:00-06:00, may cross
  midnight), pause when the night ends and go on the next night; "every
  night" keeps describing new pictures. Dry runs work any time. Pictures
  only; videos are skipped. Models > Describe pictures, or `siftar
  captions`. See docs/captions.md.

- **Speech in videos** (off by default). The catalogue's Speech listener
  (`whisper-base`, MIT) writes down what is said in each video into a block
  marked "Siftar: speech", with the same rules as text in pictures. whisper.cpp
  is now built into every image, from a pinned upstream commit. The video is
  streamed from Immich straight into ffmpeg and the sound stays in memory;
  nothing is written to disk. Quiet videos and videos with no sound are
  counted and skipped. Written runs happen only in the night window (`[speech]
  window`), like describing pictures. Videos only. Models > Speech in videos,
  or `siftar speech`. New `[speech]` settings. See docs/speech.md.

### Changed

- The Vulkan and ROCm images pin the llama.cpp base image by digest.
- Model manifests accept whisper.cpp's ggml format, for speech models only:
  one `.bin` file that must start with ggml's magic bytes. Pickle formats are
  still refused everywhere.

- `compose.yaml`: the web service set its user twice; once is enough.
- The database moves to version 14 (style routing, notifications, text
  blocks, learned tags). Back up `./data` first, as for every update.
- `compose.yaml`: the worker mounts a small `captioner-run` RAM disk, shared
  only with the new `captioner` service (profile `captions`). Copy the new
  `worker` volume line and the `volumes:` section from the example even if
  you don't describe pictures. To sort by style, also add Immich's
  machine-learning service to `siftar_internal`, as the comment at the top
  of the example shows.

### Fixed

- `pip install siftar` now pulls in `cryptography` and `segno`, which sign-in
  needs. The container images already had them.

## [0.1.0-beta.2] - 2026-12-20

The second public beta. Sign-in now happens on the web page, Immich servers
are set up there too, and Siftar can tag new uploads on its own. If you run
beta 1, read **Changed** below before you update: the admin key is gone and
you make your account on a setup screen.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.2/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.2` (CPU),
`0.1.0-beta.2-vulkan` and `0.1.0-beta.2-rocm`.

### Added

- **Forgot password? by email.** With an optional `[mail]` section and
  `[api] public_url`, the sign-in screen sends a one-time reset link, valid
  for 30 minutes, to the account's email. A reset changes only the password
  and signs everyone out; the passkey or authenticator app is still needed.
- **Sign-in on the web page.** The first time you open the page, a setup
  screen asks for a username and password (Siftar keeps only a hash), then a
  second check for every sign-in: a passkey, an authenticator app (with 10
  one-time recovery codes), or both. A password alone never signs you in. Ten wrong tries in 15 minutes pause password sign-in;
  passkeys still work.
- **Settings → Security:** change the password, turn the authenticator app
  off or make new recovery codes, add, rename or remove passkeys, sign out
  other browsers, and set the email for password resets. Each change asks for
  the password again, and the last passkey or app can't be removed, so there
  is always a second check.
- `siftar auth status`, `siftar auth unlock` and `siftar auth reset --yes`
  (forgets the account and shows the setup screen again).
- `[api] public_url`, for running the page behind an https reverse proxy.
- **Immich servers on the web page:** Settings → Immich servers adds, tests,
  edits and removes servers, with undo. API keys are sealed so only the worker
  can open them, and never come back to the page. Servers in `siftar.toml`
  keep working and can be moved to the page.
- A health dot per server, from the worker's calls in the last few minutes.
- **Tag new uploads:** a per-server switch, off by default. The worker checks
  Immich every few minutes for new photos and videos and tags them in small
  live batches, each an ordinary job with undo. It needs a recent tag dry run
  of the current models and mapping, waits for a new one when they change,
  and keeps every safety check on. History groups a day's batches, with
  **Undo this day**. `siftar autotag on|off|status`.

### Changed

- The web page's admin key file is gone, and so is the `secrets` folder in the
  `web` service. After updating, open the page on the server itself
  (`http://localhost:8780/`) to set up your account, then delete
  `secrets/admin.key`. `[api] admin_key_file` is ignored. If the page is
  already reachable through a reverse proxy, do the setup straight after
  updating, or stop the proxy until it's done: until an account exists,
  whoever opens the page first can make it.
- The server switcher in the top bar is now a menu that lines up with it and
  follows the theme, with a link to manage servers.
- Settings is split into sections.
- A job whose server key is missing now waits for the key instead of failing.
- `compose.yaml`: the worker mounts a new `./keyring` folder (create it, owned
  by uid 1000, mode 700).

## [0.1.0-beta.1] - 2026-12-19

The first public beta: a fresh rebuild, with no code or data carried over
from earlier private versions. Please try it on a test library first.

Install it with the
[install guide](https://github.com/keyxmakerx/Siftar/blob/v0.1.0-beta.1/docs/install.md).
Images: `ghcr.io/keyxmakerx/siftar:0.1.0-beta.1` (CPU),
`0.1.0-beta.1-vulkan` and `0.1.0-beta.1-rocm`.

### Added

- **Foundations:** content-free logging through `siftar.safelog` (the test
  suite fails if a canary string reaches a log line), failure classes, a
  circuit breaker, write limits, a kill switch, and a ledger that records every
  change with its inverse.
- **Models:** manifests that pin each model to one Hugging Face commit and
  every file to its SHA-256, a verified store, and a fetcher that is the only
  part of Siftar allowed online. Pickle-based weights are refused.
- **Hardware:** a probe, CPU, Vulkan and ROCm sessions, and a speed test that
  keeps a GPU only when it matches the CPU's results. CPU is always the
  fallback.
- **Tagging:** an operator-owned label-to-tag mapping, a minor-safety filter
  that can't be turned off, dry runs, capped writes under one parent tag, and
  undo.
- **Scoring:** previews kept in memory only, image tagger models, and a model
  self-test on generated pictures.
- **Videos:** a few frames read with ffmpeg, a label kept only when two frames
  agree, and size and length limits.
- **Rules:** Siftar-owned albums, archive, favourite, star rating and stacks
  of bursts, with holds and undo. A trash action stays off unless
  `rules.allow_trash` is set, needs the target's name typed, never touches
  favourites and can be undone.
- **Transfers:** copy an album (picked by its link) or tagged items to another
  Immich server, checking every byte; a move mode sends originals to the
  source's trash only after a checked copy, and undo restores them.
- **Control API and web page:** an Immich-style page in light and dark that
  shows counts only, starts dry runs, writes for real, undoes jobs and pauses
  everything.
- **Rules editor:** add, change, reorder, switch off and delete rules on the
  web page. Each save is checked, keeps a backup of the old file, goes straight
  into a dry run, and can be undone.
- **Model updates:** the fetcher looks for newer versions of your models once
  a day, downloads and tests them against the current version, and asks on the
  Models page before switching. Switching back is instant.
- **Packaging:** CPU, Vulkan and ROCm images published to the GitHub
  Container Registry on each release, an example `compose.yaml`, and an
  install guide.

[Unreleased]: https://github.com/keyxmakerx/Siftar/compare/v0.1.0-beta.16...HEAD
[0.1.0-beta.16]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.16
[0.1.0-beta.15]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.15
[0.1.0-beta.14]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.14
[0.1.0-beta.13]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.13
[0.1.0-beta.12]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.12
[0.1.0-beta.11]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.11
[0.1.0-beta.10]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.10
[0.1.0-beta.9]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.9
[0.1.0-beta.8]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.8
[0.1.0-beta.7]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.7
[0.1.0-beta.6]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.6
[0.1.0-beta.5]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.5
[0.1.0-beta.4]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.4
[0.1.0-beta.3]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.3
[0.1.0-beta.2]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.2
[0.1.0-beta.1]: https://github.com/keyxmakerx/Siftar/releases/tag/v0.1.0-beta.1
