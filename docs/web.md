# Web page

`siftar api` also serves Siftar's web page at the same address
(`http://127.0.0.1:8780/` by default). It has the layout and type of Immich's
own pages, in Siftar's teal, with light and dark themes.

## What it shows

Counts, states and job numbers. It never shows file names or captions. Two
screens show pictures: **Photos**, which is also the only one that says which
item has which tag, and the marking screen (Accuracy, and yes or no in Your own
tags), which shows one at a time so you can say whether a tag fits it. The
Rules page shows the rules you wrote yourself, and
New transfer lists your albums by name so you can pick one.

| Screen | What you can do |
|---|---|
| Overview | Tag your library step by step; see what is running, what waits for you, the latest changes (each with **Undo…**) and how much of the library has tags; switch **Tag new uploads** on or off and see its counts, and let your rules sort them; one line says whether all is well |
| Jobs | Start a dry run; see what runs now, what waits for you and what ran earlier, a line each by day; **Review** a finished dry run and **Write for real**; continue or stop a job |
| History and undo | See every batch of changes; undo a whole job, or a day of tag new uploads or of sorting them (dry run first, then for real) |
| Photos | See your photos and videos by tag, the least sure first; see what couldn't be read and why, and try it again |
| Rules | Add, change, reorder, switch off and delete rules; under **More conditions**, ask for people, places, days, cameras or "in none of my albums"; save (always followed by a dry run); undo a save; find [duplicate videos Immich misses](rules.md#duplicate-videos-immich-misses) and say which are the same |
| Your own tags | Teach Siftar a tag from your own examples; answer yes or no about the pictures it is least sure of; find piles of look-alike photos without tags and name them; compare versions and switch |
| Transfers | Copy or move an album, or what has certain Siftar tags, to another Immich server (dry run first): pick from a list, see [transfers.md](transfers.md#on-the-web-page) |
| Models | **Your models**: versions, self-test result, how far each has looked, updates. **Add models**: ready-to-use ones. **Text, speech and more**: styles, text in pictures, descriptions, speech, second opinion |
| Accuracy | Say whether tags fit a sample of your pictures; see how often each model is right, overall and per tag |
| Settings | Immich servers (add, test, edit, remove, undo, and a Tag new uploads switch each), the **Leave alone** list, server load, AI access, safety limits, theme, and the **Danger zone** |

The page keeps itself up to date: every 5 seconds, or every 2 while a job runs
or waits. It changes only what is different, and it waits while you type, press
something or have a dialog open. Movement is short, and there is none if your
device asks for less motion.

The browser tab shows how far a job is. When a real run ends while you are on
another page, a short message at the bottom says so, with a link to undo it.

On a phone, the menu slides in from the left, the magnifier opens the search,
and the button for the next step (like **Write for real**) stays at the bottom
of the screen.

## Tag your library

Tags take four steps, and Overview shows them in order for the server you
picked:

1. **Find your photos.** Siftar lists the items in Immich.
2. **Models look at them.** Each model that your mapping file uses scores every
   item once. The page shows how many items each one has looked at.
3. **Preview the tags.** A dry run turns those scores into tags and counts them.
4. **Write the tags to Immich.** You review the preview and press Write for real.

**Look and preview** does steps 1 to 3, one job after the other. Items a model
has already looked at are skipped. If a job pauses, fails or is stopped, the
ones after it don't start. Step 4 is always yours to start. A preview is out of
date when the mapping, the models or the scores changed after it. If you don't
want a preview, **Dismiss** it and start again.

A model that is switched on but has no lines in the mapping file adds no tags.
If it knows labels from the child-safety list, it looks at your items all the
same, because an item it flags gets no tags from any model. Otherwise it is
named there as one that does nothing until you add lines for it. Items a model couldn't read are counted
and left out for now.

## Dry runs and real runs

A **dry run** works out what would change and writes nothing. When it is
done, **Review** shows its counts and safety checks, with **Write for real**.
That starts a **real run**, which makes the changes. The two link to each
other, and a dry run is written once. If you don't want what it would do,
press **Dismiss**, on Overview, on Jobs or on its page: it stops waiting for
you, nothing is written, and Overview offers **Look and preview** again. It
stays under **Earlier** on Jobs, and **Put back** on its page makes it ready to
write again. A dismissed dry run also doesn't count where Siftar wants to see a
recent dry run first, such as Tag new uploads or the nightly jobs. Dismissing is
no answer, though: if the dry run asks about a tag on nearly everything, that
still holds up real runs by the same rules and switching on Tag new uploads,
until you answer on its page or a newer dry run is done. Jobs marked **Reads only** (find
photos, look at photos, sort by style) have nothing to write.

A running job shows how many items it has done, how many in all and about how
long is left when that is known, and when it last moved. **Stop** ends it
after the item it is on. Most jobs keep their place, so you can **Continue**
one later, on its page, under **Stopped by you** on Jobs or on Overview. It
goes on with the first item it hadn't covered, also after you updated Siftar
in between. If something it goes by changed (the tag mapping, rules, models,
scores or the Leave alone list), if a newer job took its place or if it was
undone, it can't go on, and its page says why. The dry run also has to be
recent, as for any real run. Finding photos and undoing can't be continued
either: just start them again. Items of a batch for new uploads that you stop
are left for a run you start yourself.

The sidebar says whether the **worker** (the service
that runs jobs) is busy, idle or not running. If the worker restarts during a
job, the job carries on from its last finished batch.

**Pause everything** in the sidebar stops all writes at once, with no
confirm. **Resume** undoes it.

## Photos

**By tag** shows small pictures of the items with a tag, or of those without
one, 48 to a page. Pick a tag, or search for one, and choose photos, videos or
both. **Least sure first** puts the tags that are most likely wrong on top: it
goes by how far a score is above that tag's cutoff. Press a picture to see it
larger, with the figure for each tag and a link to it in Immich. The arrow keys
go to the previous and next one.

- Only Siftar's own tags are shown, not the ones you gave in Immich.
- Items the child-safety check stopped, and items on the Leave alone list, are
  only counted. An item that no model with the child-safety labels has scored
  yet is listed without a picture.
- **Blur pictures** and **Hide pictures** are remembered in this browser. While
  they are hidden, none is fetched.
- After an update, a new model or a changed mapping, the worker sorts the
  library again in the background.

### Correcting tags

- Press the cross on a tag to take it off. Open a picture to add a missing one:
  any tag Siftar already uses can be picked.
- For many at once, select pictures with the round button in their corner (hold
  Shift for all in between), or **Select this page**. Then take a tag off all of
  them, or add one. With a tag picked and the whole page selected, the same works
  for every item with that tag, on all pages, 1,000 at a time.
- Nothing changes in Immich until you press **Save to Immich** and say yes to
  what it is going to do. What you haven't saved is gone when you reload the page.
- Only Siftar's own tags come off. If you gave an item the same tag in Immich
  yourself, it stays, and it stays yours.
- Siftar remembers each correction. Later tag runs, new models, merged tags and
  clearing Siftar's data don't change it, and neither does undoing an older run.
- An item can be corrected once every model with the child-safety labels has
  checked it. That check runs again right before the write. An item whose tags
  changed since you looked is left out and counted.
- Saving doesn't wait for models that are looking at photos. It does wait for
  another job that writes, and such jobs wait for it. It keeps to the write limit,
  so a large one takes a while.

**Your corrections** lists them, each with **Undo**, which puts back what was
there before. To undo a whole save, use History and undo. If tags were merged
since, that leaves out the corrections that moved to the merged tag and counts
them: undo those here, one by one.

### What couldn't be read

**Couldn't be read** lists the items a model couldn't look at, by reason: how
often Siftar tried, whether it gave up, and a link to each in Immich. **Try
again**, for one, for a reason or for all, starts the count of tries anew and
queues the models that still have to look. An item every model has looked at
failed in a later job, such as tagging: no job starts for it, and the next run
takes it along again. Trying again writes nothing to Immich.

The pictures are held in memory only, see
[privacy.md](privacy.md#pictures-on-the-photos-page). They need the same
`siftar-check` volume as the Accuracy page; without it the page works without
pictures.

## Accuracy

**Start a quick check** picks 100 of the tags Siftar would add now, at random,
and shows you each picture with one question: does this tag fit? Answer with
the buttons or the Y, N and S keys. The page then says how often the tags are
right, overall and per model, with the range the true figure most likely is
in. **Check one tag** looks closer at a single tag. How it works, and what it
can't tell you, is in [tagging.md](tagging.md#how-good-are-the-tags).

For a tag you checked, the page suggests a better cutoff where there is one.
**Use suggested cutoff** saves it and starts a dry run; **Switch back** undoes
it. See [tagging.md](tagging.md#suggested-cutoffs).

You can stop and carry on later. The question doesn't say which model chose
the tag or how sure it was. **Undo last answer** takes one answer back, and
**Blur until tapped** hides each picture until you tap it.

The pictures are held in memory only (see
[privacy.md](privacy.md#pictures-in-the-accuracy-check)). This needs the
`siftar-check` volume in `compose.yaml`; see
[install.md](install.md#accuracy-check).

## Server load (Settings)

Choose how much of the time Siftar keeps the server busy while models look at
your library: **Full speed** (the default), **About half** or **About a
quarter**. Below full speed, Siftar rests after each photo or video, for as
long as it worked on it (half) or three times as long (quarter), but never
longer than 5 minutes at once. Jobs take about two or four times as long, and
the results are the same.

- It applies to every job where a model looks at items: Look at photos, sort by
  style, learned tags, text in pictures, describing pictures, speech, second
  opinions, and tag new uploads. It counts on the processor and the graphics
  card alike.
- It applies right away, also to a running job, and needs no restart.
- Finding photos, writing tags, rules, copying between servers, the
  self-test of a new model and the one-time model converter are not slowed
  down.
- While Siftar works on an item it still uses all it is allowed to, and a
  loaded model keeps its memory. To lower those, change `cpus` and `mem_limit`
  in `compose.yaml` (and `cpu_threads` in `siftar.toml`).
- Jobs that run only at night get less done per night.

### Models at once

By default one model looks at your photos at a time, and the next one starts
when it is done. A server with processor cores and memory to spare can run up
to four at once: pick a number under **Models at once**.

- Only looking at photos (Look at photos, and that step of Tag your library)
  runs side by side. Every other job, and everything that writes to Immich,
  still runs alone. The preview waits until every model is done.
- Each model keeps its own memory. Raise `mem_limit` (and `cpus`) for the
  worker in `compose.yaml` first; the example's 6 GB is meant for one model.
  Each model uses `cpu_threads` threads of its own.
- On one graphics card the models take turns, so it only helps when the card
  would otherwise wait for pictures to be fetched and opened. Videos are read
  one at a time.
- Below full speed, models work one at a time whatever the number is.
- A higher number applies within seconds. With a lower one, models already
  running finish first.
- If the worker stops twice without getting further while several models run,
  most likely because memory ran out, Siftar goes back to one at a time and
  says so here. The jobs carry on by themselves.

## Immich servers

**Settings → Immich servers** lists every server, whether it was added on the
page or set in `siftar.toml`. The switcher in the top bar picks the server the
other pages work on; its dot shows whether the worker reached that server in
the last few minutes (green), couldn't (amber) or hasn't tried lately (grey).

- **Add server / Edit:** name, address, API key and what Siftar may do there.
  **Test connection** asks the worker to call the server; **Save** is only
  possible after a passed test of exactly what is saved, from the last 15
  minutes. A new address needs the key typed again, because a saved key is
  tied to its server's name and address.
- **Browser address:** where links to this server open (Open Immich, example
  photos, people, albums, videos). Set it if Siftar reaches Immich at an address
  your browser can't open, like `http://immich-server:2283`. You can paste the
  address of any page in Immich. Siftar never calls it, so it needs no test, and
  it works for servers from `siftar.toml` too. Left empty, links use the
  server's own address.
- **API keys** are sent once and sealed straight away to a key pair that only
  the worker holds (X25519, HKDF-SHA256, AES-256-GCM). The web service can
  store a key but can't open it, and no answer ever contains one. Keys never
  reach logs, audit rows or the change history in readable form.
- A key that belongs to a **different Immich account** than the one Siftar
  remembers needs the server's name typed before it is saved.
- **Remove** needs the name typed, and is refused while jobs still use the
  server. Nothing in Immich changes.
- **Recent changes** lists every add, edit, remove and browser address, each with **Undo**
  while the server is still as that change left it.
- If the worker's `keyring` folder is lost, saved keys can't be opened: the
  servers show "Needs its key again" and their jobs wait, paused, until the
  key is typed in again.

## Signing in

The first time you open the page it shows a **setup screen**: choose a
username and a password (at least 12 characters), then pick one more check
for every sign-in: a passkey, an authenticator app, or both. Once picked, its
steps can't be skipped. Until a passkey or app is set up, a password
sign-in can only add one: every other part of the page and API answers
`protection_needed`. Siftar stores only a hash of the password.
The setup screen closes for good once the account exists.

After that the page asks for the username and password, then always one more
step: the passkey, or a 6-digit code from the app (a recovery code works there
too). With both set up, either one will do. A passkey can also sign you in on
its own from **Sign in with a passkey**, without the password.

- Signing in sets a cookie the page itself can't read (`HttpOnly`,
  `SameSite=Strict`, and `Secure` on https). It ends after a day unused, and
  after 30 days in any case. **Sign out** is the button at the top right.
- After 10 wrong tries in 15 minutes, password sign-in pauses for 15
  minutes. Passkeys still work.
- Passkeys need the page on `https`, or opened as `localhost` on the server.
  Behind a reverse proxy, set `[api] public_url` (see the
  [install guide](install.md#using-the-page-from-other-machines)).
- Forgot the password? With mail set up (`[mail]` and `public_url`), use
  **Forgot password?** on the sign-in screen. Otherwise, on the server: `siftar auth reset --yes` shows the
  setup screen again, and `siftar auth unlock` ends a pause. `siftar auth
  status` says whether an account, an authenticator app and passkeys are set
  up (counts only).
- The authenticator app's secret is kept in Siftar's database as it is, as
  apps need it to make codes. Keep the `data` folder private.

## Leave alone (Settings > Leave alone)

A list for each Immich server of albums, people and your own tags that Siftar
never touches. Photos and videos in, of or with them are not tagged, moved,
copied, stacked, trashed or described, and not shown on the Accuracy page. AI
apps can't change them, and can't name a tag or album that is on the list.

- Add an album or a person by pasting the address of its page in Immich. Siftar
  keeps only the id in it. It never reads the name, so the list links to Immich
  instead. Add a tag by its full name; tags below it count too. Siftar's own
  tags and albums can't go on the list.
- It counts at once, also for jobs that run or wait. Every job reads the list
  from Immich before it starts and every ten minutes, and looks at each item
  again just before it changes it.
- What Siftar did to these items before stays, and **Undo** still works on it. A
  burst or a duplicate group with one of them in it isn't stacked at all.
- If something on the list can't be read, jobs that would change photos on that
  server pause: the album was deleted, the person was merged into another, or
  the API key may not read it. Siftar never goes on as if the list were empty.
  Put it right or take the entry off, press **Read the list again**, then
  continue the job.
- After you take something off, each job needs a new dry run before a real run,
  because the old one didn't show what happens to those items.

The same page shows how many items the check for people under 18 stopped. See
[Content that is never tagged](tagging.md#content-that-is-never-tagged).

## Danger zone (Settings > Danger zone)

Two buttons that clear Siftar's own database. Neither changes anything in Immich.

- **Clear previews** removes dry runs that were never written for real, also
  paused and stopped ones, and the counts on the Tag map. A new dry run makes
  them again. If captions, speech or second opinions run every night, the newest
  dry run they go by stays. So does the newest tag dry run while it waits for
  your answer about a tag on nearly everything: real runs wait for that answer.
- **Clear everything** also removes the list of your library, all scores, jobs,
  finished undos, Accuracy answers, piles, duplicate video searches and what AI
  apps asked for. It asks for your password, because it can't be undone. It also
  switches off tagging and sorting new uploads, because every photo would look
  new. Switching them on again takes a new dry run, and so do nightly jobs.

Clearing everything keeps all settings, the tags you taught with their examples
and answers, duplicates you said aren't, piles you called not useful, and two
more things:

- **Real runs whose changes are still in Immich.** Without that record Siftar
  couldn't undo them, and would take its own tags for yours. To have those gone
  too, undo the runs in History first, then clear. An undone rules run stays, so
  Siftar doesn't sort those photos again by itself.
- **What the child-safety filter stopped**, with the scores that say so.

Siftar's worker does the clearing between two jobs, so both buttons wait until no
job runs or is in the queue. Afterwards start again with **Tag your library** on
the Overview. The tags you taught look at your library again by themselves after
the first library check. Second opinions come back with their next run, so write
tags for real only after that if you use them. Backups of the database made at
updates stay in the `backups` folder. What was cleared is overwritten in the
database file, and after clearing everything the file shrinks.

## AI access (Settings > AI access)

Connect an AI app to Siftar and choose what it may do: **Allowed**, **Ask me**
or **Denied** for each permission. Requests wait here and on Overview for your
answer. You can also hide tags from every AI app, see what the apps can see,
and see what they did. It is off until you turn it on. See [ai.md](ai.md).

## Notifications (Settings > Notifications)

Email, a webhook or push (ntfy-compatible), when something waits for you.
Where each one sends is set in the settings file and secrets folder (see the
install guide); the page shows only whether it is set up, never an address,
URL or token.

- **Waiting for you now**: the same lines a message would carry, such as
  "1 job paused by a safety check". Counts only.
- **Send test** sends a test message. **Turn on** needs a test that arrived,
  to the same place, in the last 15 minutes: the test is the dry run. If the
  address, URL or token changes later, it shows **Needs a new test** and
  sends nothing until tested and turned on again.
- **Changes** lists each on and off with **Undo**, while it is still as that
  change left it. Undoing a turn-off turns it on again, so it needs a fresh
  test too.
- **Sent** lists recent messages: when, which way, what kind, and whether it
  arrived (codes only).

## Your account (Settings > Security)

After first-run setup, **Settings > Security** changes how you sign in:

- **Password**: type the current one and the new one twice (at least 12
  characters). Every other browser is signed out, and this one gets a new
  session.
- **Two-factor sign-in**: turn it on by scanning a QR code with an
  authenticator app (or typing its key) and entering one code. You get 10
  recovery codes, shown once: save them somewhere safe. Each works once in
  place of a code if you lose your phone. **New recovery codes** replaces
  them; **Turn off** needs your password and a code (or a recovery code).
- **Passkeys**: add one (your device asks for your fingerprint, face or PIN),
  rename it, or remove it. Passkeys need the page on https, or opened at
  localhost on the server.
- **Where you're signed in**: how many other browsers are signed in and when
  one was last used (no addresses or browser names are kept), and **Sign out
  other browsers**.

Your account always keeps a passkey or an authenticator app (or both): the
last one can't be removed until you add the other.

Every change asks for your password again. Wrong passwords and wrong codes
count towards the same lockout as signing in (10 in 15 minutes). Each change
is written to the audit log as a fixed action code, never with what was typed
or a passkey's name.

Locked out? On the server, `siftar auth reset` clears the account (password,
two-factor, passkeys and sessions) and brings back first-run setup. Rules,
jobs and history are kept.

## Safety

- Everything is served by Siftar itself; no fonts, scripts or images come
  from other sites. Overpass is bundled under the SIL Open Font License
  (`src/siftar/web/fonts/OFL.txt`).
- Responses carry a strict Content-Security-Policy (only Siftar's own files),
  `X-Frame-Options: DENY`, `nosniff` and `no-referrer`. API answers are not
  cached.
- Values from the API are written to the page as plain text, never as HTML.
  Errors are shown in fixed words; the server's own text is never shown.
