# AI access

You can connect an AI app, such as Claude, to Siftar. The app then uses a
standard called MCP (Model Context Protocol) to ask Siftar for what you allow.

It is off until you turn it on in **Settings > AI access**.

> **What an AI app reads leaves your server.** The tag names, counts and album
> names you let it see go to the company that runs the app. Hide the tags you
> want kept private before you connect one.

## What an app can do

For now, an AI app can only read. It can't change anything.

| Permission | What it opens |
|---|---|
| See tag names | The names of the tags Siftar made. Your own Immich tags are never listed |
| See how many items each tag has | Numbers only, never which items. Needs tag names too |
| See album names | The names of the albums Siftar made |

There is no permission for pictures, file names, places, people, descriptions,
text in pictures, keys, accounts or settings. An AI app can't get them.

Each permission has one of three settings, for each app on its own:

- **Allowed**: the app can do it without asking.
- **Ask me**: each use waits for your answer, in Settings > AI access. You can
  allow it for an hour, always allow it, or deny it. After a no, the app can't
  ask the same again for a day.
- **Denied**: the app can't do it, and can't ask for it.

You can change a setting at any time, and it counts from the app's next
question. Giving an app more access needs your password. Taking access away
doesn't. An app can never answer its own request or change its own
permissions.

A request may come with a reason. The AI app wrote it, so read it as a claim,
not as a fact.

## Connecting an app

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

The Claude web and phone apps sign in another way, which Siftar doesn't have
yet.

Use an https address if the app is on another computer. Without it, others on
the network could read the key.

**Disconnect** stops a key at once. **Turn off** stops every key, and keeps the
connections for later.

## Hiding tags

Under **Tags hidden from every AI app**, enter a tag as it is written in
Immich. Upper and lower case don't matter, and Siftar's parent tag can be left
out. You can hide Siftar's tags and your own.

- **The tag and every item that has it** (the default): the tag is never
  named, and items that have it are left out of every count.
- **Only the tag's name**: the tag is never named, but its items still count.

Hiding a tag also hides the tags below it, the tags merged with it, and albums
that a rule fills using it. While something is hidden and Siftar can't read
your rules file, it leaves out every album.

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

Items that the last library check (**Check library** on Jobs) no longer saw
don't count: they were deleted, or moved to the trash or the Locked folder.

**A limit**: Immich doesn't return items in its Locked folder when Siftar looks
for a tag. If you hide a tag of your own, and an item that has it was locked
after the last library check, that item can still be part of a count for one of
Siftar's tags until the next check.

## How it is kept safe

- A connection's key works only at `/mcp`. It can't open the web page or its
  API, and signing in to the page doesn't open `/mcp`.
- Siftar keeps only a hash of a key.
- A call from another website is refused, and calls are limited to 60 a minute
  for each connection.
- A permission Siftar doesn't know, or can't read, counts as denied.
- Every name goes through one filter that leaves out hidden tags. It also
  leaves out every name that suggests a minor, which no setting changes.
- **What AI apps did** on the same page lists the last calls. Logs hold codes
  and counts only, never a name or a reason.
