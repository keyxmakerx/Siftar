# AI access

You can connect an AI app, such as Claude, to Siftar. The app then uses a
standard called MCP (Model Context Protocol) to ask Siftar for what you allow.

It is off until you turn it on in **Settings > AI access**.

> **What an AI app reads leaves your server.** The tag names, counts and album
> names you let it see go to the company that runs the app. Hide the tags you
> want kept private before you connect one.

## What an app can do

An AI app never sees pictures or single items. It works with tag and album
names, and asks for changes by tag, such as "put Summer on everything with
Beach but not Snow".

| Permission | What it opens |
|---|---|
| See tag names | The names of the tags Siftar made. Your own Immich tags are not in it |
| See how many items each tag has | Numbers only, never which items. Needs tag names too |
| See album names | The names of the albums Siftar made |
| Put tags on items, or take them off | Siftar's tags, on every item that has certain tags. It may make a new tag |
| Merge or rename tags | One tag written as another, on all your servers |
| Put items in albums, or take them out | Siftar's albums, for every item that has certain tags |
| Make and rename albums | Siftar's albums, and none that your rules use |
| Use your own tags and albums | The names of the tags and albums you made in Immich, for use in the changes above. Denied until you change it |

There is no permission for pictures, file names, places, people, descriptions,
text in pictures, keys, accounts or settings. An AI app can't get them.

Each permission has one of three settings, for each app on its own:

- **Allowed**: the app can do it without asking.
- **Ask me**: each use waits for your answer, in Settings > AI access. You can
  allow it for an hour, always allow it, or deny it. After a no, the app can't
  ask the same again for a day.
- **Denied**: the app can't do it, and can't ask for it.

**Set all to** changes every permission of an app at once. When several
requests or changes wait, you can also answer them all together.

You can change a setting at any time, and it counts from the app's next
question. Giving an app more access needs your password. Taking access away
doesn't. An app can never answer its own request or change its own
permissions.

A request may come with a reason. The AI app wrote it, so read it as a claim,
not as a fact.

## Changes

Every change is worked out first, and nothing is written until it is counted.

1. The app asks, for example: on items with Beach, add Summer.
2. Siftar does a practice run and counts the items that would change.
3. With **Ask me**, the change waits in Settings > AI access. You see what it
   does and to how many items, and press **Approve** or **Deny**. With
   **Allowed**, it goes on by itself, unless it changes more than a quarter of
   your library (`rails.large_change_ratio`), or puts items in an album that
   other people can see: then it asks you anyway.
4. Siftar makes the change, within its usual write limits. **Undo** in History
   puts it back.

Your yes covers those items and that change only. It can't reach an item the
practice run didn't count, and it lapses if Siftar can't start within a day.
Turning AI access off, disconnecting the app or setting the permission to
Denied stops a change that is under way. So does hiding a tag that the change
names, and you can't approve one that names a hidden tag.

**Shared albums.** If you share an album with other people, or it has a public
link, everyone who can open it sees what is put in it. So a change that adds
items to such an album always waits for you, and the list says who can see it.
If you share the album after you approved, Siftar stops the change. If Immich
doesn't say whether an album is shared, Siftar treats it as shared.

What a change never does:

- **Your own tags and albums** are left alone, unless you open them to the app
  (see below). An app can take off only tags
  that Siftar or an AI app put on, and take items out of an album only if
  Siftar or an AI app put them in.
- **Nothing goes to the trash** because of an AI app. Your rules look at the
  tags the models chose, so a tag an app adds or takes off never makes a rule
  match. For a trash rule, Siftar also checks the tags as they are after the
  app's changes, and both must match. So an app can keep an item out of the
  trash, for example by taking off the tag your rule looks for, but it can't
  send one there.
- **Hidden items** and items the child-safety check hasn't cleared are never
  changed. If the check stops an item later, Siftar takes off the tags AI
  apps put on it, and takes it out of the albums they put it in. It does so at
  once if text in the picture, a caption, speech or a second opinion stopped
  it, and otherwise at the next tag run. If the item is cleared again, your
  models' tags come back as usual.

A tag run doesn't undo what an app did: a tag it added stays, and one it took
off stays off.

**Merging or renaming a tag** works like the tag mapping's own merges
([tagging.md](tagging.md)). Once you approve, Siftar saves the merge and queues
a tag dry run. Items change when you write that dry run. A tag that an AI app
put on an item itself keeps its old name. The merge shows on the
[Tag map](tagging.md#the-tag-map) like your own. **Undo** next to it here takes
it back, as long as nothing was saved to the mapping after it. A merge of two
tags you marked **Not the same** on the Tag map always waits for you, and the
list says so.

An app can have five changes open at a time. If a name can't be used, the app
gets the same answer whether it is hidden, unknown or not allowed.

## Your own tags and albums

**Use your own tags and albums** is a permission of its own. It starts as
Denied for every app, and **Set all to** and **Always allow all** never turn it
on. **Set all to** Denied turns it off with the rest. Turning it on needs your password.

> **These names can say a lot.** They may name real people or places, and they
> go to the company that runs the app. Hide the ones you want kept private
> before you turn this on.

With it, an app can see the names of the tags and albums you made in Immich,
and use them in changes, as far as its other permissions go:

- find items by one of your tags, for example "put everything with my tag Trips
  in the album Holidays",
- put one of your tags on items, or take it off,
- put items in one of your albums, or take them out,
- rename one of your albums.

Every change that uses one of them waits for your approval, even with
everything set to Allowed. It is marked in the list, and **Undo** in History
puts back what was there.
If you deleted a tag or album of yours since, undo can't put items back in it.
It counts those and puts everything else back.

It can't delete a tag or an album, or merge or rename one of your tags. It
never sees albums that other people share with you. If two of your albums have
the same name, neither is offered. Tags and albums that Siftar learns a tag of
your own from can be used to find items, but not changed.

Siftar keeps these names for an hour at most. A change keeps the names it
uses, so the list of changes and Undo still work.

## How to do common things

Tell the AI app what you want in your own words. It picks the right request,
and you approve it in **Settings > AI access**.

**Put a tag on many items**

1. Say, for example: "Add the tag Season/Summer to everything with Beach but
   not Snow." You can use any tag name of your own; a new one is made.
2. Open **Settings > AI access**. The change shows how many items it touches.
3. Press **Approve**. The tags are in Immich a little later.
4. Changed your mind? Press **Undo** at that job in **History**.

**Take a tag off** works the same way: "Take Beach off everything with Snow."

**Make two tags one, or rename a tag**

1. Say: "Dog and Canine are the same, make them Dog."
2. Approve it. Siftar saves the merge and starts a tag dry run.
3. Open that dry run on **Jobs**, look at the counts, and write it.

**Sort items into an album**

1. Say: "Make an album called Beach days."
2. Approve it, and wait until it says Done.
3. Say: "Put everything tagged Beach in Beach days." Approve that too.

Name new tags in at least two parts, with a slash: Season/Summer, not Summer.
An app sorts only by tags, so it can't find something that no tag says. For
that, teach Siftar a tag of your own first: see
[tagging.md](tagging.md).

## Real folders on disk

Siftar and AI apps never move files. Immich can do it, by album: the app sorts
items into albums, and Immich files them in folders with the albums' names.

1. Have the app put items in albums, and approve that in Siftar.
2. In Immich, open **Administration > Settings > Storage Template** and turn it
   on. Set a template with the album in it, for example:

   ```text
   {{y}}/{{#if album}}{{{album}}}{{else}}Other{{/if}}/{{filename}}
   ```

   That gives a folder for each year, and in it one for each album and one
   called Other. Check the example Immich shows before you save.
3. Back up first. Then run **Storage Template Migration** on Immich's jobs
   page. It moves the files that are there already. New uploads follow the
   template by themselves, but run the job again after sorting more items into
   albums.

Know this before you turn it on:

- The template is for the whole Immich server, so for every user on it.
- An item in several albums goes to the folder of the newest album.
- Files in an external library are never moved.
- Undo in Siftar takes items out of the album, not out of the folder. Run the
  migration job again after an undo.

## Connecting an app with a key

For Claude Code, and other apps that can send a key.

1. In **Settings > AI access**, press **Turn on**.
2. Under **Connect an AI app**, give it a name, choose the Immich server it may
   see, set its permissions, and press **Add connection**.
3. Copy the address and the key into the AI app. The key is shown only once.

The app must be able to send a key in the `Authorization` header. In Claude
Code:

```sh
claude mcp add --transport http siftar https://siftar.example.com/mcp \
  --header "Authorization: Bearer YOUR_KEY"
```

Use an https address if the app is on another computer. Without it, others on
the network could read the key.

**Disconnect** stops a key or a link at once. **Turn off** stops all of them, and
keeps the connections for later.

## Connecting Claude on the web or phone

These can't be given a key, so they sign in instead. This follows Claude's
published rules for connectors, but it hasn't been tried with the real Claude
apps yet.

Claude's servers must be able to reach Siftar over https from the internet. See
[below](#reaching-siftar-from-the-internet) for opening as little as possible.
In Siftar's settings file, `public_url` must be the https address:

```toml
[api]
public_url = "https://siftar.example.com"
```

1. In **Settings > AI access**, under **Connect an AI app**, choose **By signing
   in: Claude on the web or phone**, set the permissions, and press **Add
   connection**. You get an address and a client ID.
2. In Claude, open **Customize > Connectors** and press **Add custom
   connector**. Enter the address, and the client ID as the OAuth client ID (it
   may be under **Advanced settings**). Leave the secret empty.
3. Press **Connect** in Claude. Your browser opens Siftar. Sign in if it asks,
   check what is shown, and press **Allow** with your password. On a phone this
   happens in the phone's browser.

You have an hour for this, and each connection can be linked once in that time.
To do it again, press **Link again** at the connection. The link you have keeps
working until the new one is made. A link that isn't used for 60 days ends.
If one of Claude's sign-in tokens is sent a second time later on, someone may
have copied it, so Siftar ends the link and you link again.

Only press **Allow** if you just pressed **Connect** in Claude yourself. A link
someone sends you could tie your Siftar to their Claude.

### Reaching Siftar from the internet

Claude's servers need only these addresses:

- `/mcp`
- `/.well-known/oauth-protected-resource`, also with `/mcp` after it
- `/.well-known/oauth-authorization-server`
- `/oauth/token`

Everything else, the page with the **Allow** button included, only has to open
in your own browser. So let your reverse proxy answer other addresses only for
your home network or VPN. In nginx, inside the `server` block for
`siftar.example.com`:

```nginx
location ~ ^/(mcp|oauth/token|\.well-known/oauth-(protected-resource(/mcp)?|authorization-server))$ {
    proxy_pass http://127.0.0.1:8780;
    proxy_set_header Host $host;
}
location / {
    allow 192.168.0.0/16;  # your home network or VPN
    deny all;
    proxy_pass http://127.0.0.1:8780;
    proxy_set_header Host $host;
}
```

- The same `https://siftar.example.com` must open Siftar in your own browser at
  home or on the VPN, because Claude sends your browser there to press
  **Allow**.
- Anthropic publishes the addresses its servers call from
  ([list](https://platform.claude.com/docs/en/api/ip-addresses)). You can allow
  only those for the first block.
- Siftar logs none of what is passed around while signing in. Your proxy may:
  the address `/oauth/authorize` holds a one-time value from Claude, and an
  access log keeps whole addresses. Add `access_log off;` if you don't want that.

## Hiding tags

Under **Tags hidden from every AI app**, enter tags as they are written in
Immich, one on each line, or press **Pick from a list** and tick as many of
Siftar's tags as you like. To hide a whole group, enter only its first part,
such as Scene. Upper and lower case don't matter, and Siftar's parent tag can be left
out. You can hide Siftar's tags and your own.

- **The tag and every item that has it** (the default): the tag is never
  named, and items that have it are left out of every count.
- **Only the tag's name**: the tag is never named, but its items still count.

Hiding a tag also hides the tags below it, the tags merged with it, and albums
that a rule fills using it. While something is hidden and Siftar can't read
your rules file, it leaves out every album.

The name of an album that a rule about people or places fills is never shown to
an app, whatever you hide: it often says who or where. That stays so when you
change, switch off or delete the rule.

An app isn't told that something is hidden. **Show what AI apps can see** lists
the names that are left.

## Counts

The worker makes the counts, because only it can ask Immich which items have a
hidden tag. The first request answers "counting", and the numbers are ready
when the worker gets to it. They are kept for up to an hour, and made again
when you hide something.

Only items that passed the [child-safety check](tagging.md) count. Without an
active model that has those labels, nothing does. If Immich can't be reached,
there is no count.

Items that the last library check (**Find photos** on Jobs) no longer saw
don't count: they were deleted, or moved to the trash or the Locked folder.

**A limit**: Immich doesn't return items in its Locked folder when Siftar looks
for a tag. If you hide a tag of your own, and an item that has it was locked
after the last library check, that item can still be part of a count for one of
Siftar's tags until the next check.

## How it is kept safe

- A connection's key or link works only at `/mcp`. It can't open the web page or
  its API, and signing in to the page doesn't open `/mcp`.
- Siftar keeps only a hash of a key, and of the tokens an app gets by signing in.
- Nobody can register an app with Siftar. Only a connection you made can be
  linked, within an hour, with your password, and the answer goes to Claude's own
  address only. A token lasts an hour, and a used one that turns up later ends
  the link.
- A call from another website is refused, and calls are limited to 60 a minute
  for each connection.
- A permission Siftar doesn't know, or can't read, counts as denied.
- Every name goes through one filter that leaves out hidden tags. It also
  leaves out every name that suggests a minor or gives an age under 18, which no setting changes.
- **What AI apps did** on the same page lists the last calls. Logs hold codes
  and counts only, never a name or a reason.
