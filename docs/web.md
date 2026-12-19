# Web page

`siftar api` also serves Siftar's web page at the same address
(`http://127.0.0.1:8780/` by default). It has the layout and type of Immich's
own pages, in Siftar's teal, with light and dark themes.

## What it shows

Counts, states and job numbers only. It never shows photos, thumbnails, file
names, captions or which item got which tag. The one exception is the Rules
page, which shows the rules you wrote yourself.

| Screen | What you can do |
|---|---|
| Overview | See what is running, what waits for you, health and totals |
| Jobs | Start a new job (always a dry run), continue, confirm or stop a paused one |
| Dry runs | Open a dry run's result: counts, safety checks, **Write for real** |
| History and undo | See every batch of changes; undo a whole job (dry run first, then for real) |
| Rules | Add, change, reorder, switch off and delete rules; save (always followed by a dry run); undo a save |
| Transfers | Copy an album to another Immich server (dry run first) |
| Models | Models, versions, self-test result and what they run on |
| Settings | Servers, safety limits, theme, sign out |

**Pause everything** in the sidebar stops all writes at once, with no
confirm. **Resume** undoes it.

## Signing in

The page asks for the admin key (the `[api] admin_key_file` in the secrets
folder). It keeps the key in the tab's session storage, so it is gone when the
tab closes.

## Safety

- Everything is served by Siftar itself; no fonts, scripts or images come
  from other sites. Overpass is bundled under the SIL Open Font License
  (`src/siftar/web/fonts/OFL.txt`).
- Responses carry a strict Content-Security-Policy (only Siftar's own files),
  `X-Frame-Options: DENY`, `nosniff` and `no-referrer`. API answers are not
  cached.
- Values from the API are written to the page as plain text, never as HTML.
  Errors are shown in fixed words; the server's own text is never shown.
