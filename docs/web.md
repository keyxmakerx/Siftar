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
| Settings | Servers, safety limits, theme |

**Pause everything** in the sidebar stops all writes at once, with no
confirm. **Resume** undoes it.

## Signing in

The first time you open the page it shows a **setup screen**: choose a
username and a password (at least 12 characters), then pick one more check
for every sign-in: a passkey, an authenticator app, or both. Once picked, its
steps can't be skipped. Until a passkey or app is set up, a password
sign-in can only add one: every other part of the page and API answers
`protection_needed`. Siftar stores only a hash of the password.
The setup screen closes for good once the account exists.

After that the page asks for the username and password, then a 6-digit code
if an authenticator app is set up (a recovery code works there too). A
passkey signs you in on its own, without the password or a code.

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

## Safety

- Everything is served by Siftar itself; no fonts, scripts or images come
  from other sites. Overpass is bundled under the SIL Open Font License
  (`src/siftar/web/fonts/OFL.txt`).
- Responses carry a strict Content-Security-Policy (only Siftar's own files),
  `X-Frame-Options: DENY`, `nosniff` and `no-referrer`. API answers are not
  cached.
- Values from the API are written to the page as plain text, never as HTML.
  Errors are shown in fixed words; the server's own text is never shown.
