# Installing Siftar

This guide sets up Siftar next to an existing Immich server with Docker
Compose. It takes about fifteen minutes. Everything here is an example: use
your own folder names, server names and keys.

> **Status:** early development. Try it on a test library first, and keep a
> backup of your Immich library, as you should anyway.

## What you need

- A 64-bit x86 Linux machine with Docker and Docker Compose v2
  (`docker compose version` should work). Siftar's images are built for
  `linux/amd64` only for now.
- A running Immich server that you can reach from that machine.
- About 2 GB of disk for the image, plus room for the models you add.
- An Immich account whose library you want Siftar to work on, so you can make
  API keys for it.

A GPU is optional. See [GPU](#gpu) at the end.

## 1. Get the files

Clone the repository, or download only the files you need:

```sh
mkdir siftar && cd siftar
base=https://raw.githubusercontent.com/keyxmakerx/Siftar/main
curl -fsSLO "$base/compose.yaml"
curl -fsSLO "$base/compose.gpu.yaml"
mkdir -p config rules data keyring models/requests secrets
curl -fsSL "$base/config/siftar.example.toml"  -o config/siftar.toml
curl -fsSL "$base/config/mapping.example.toml" -o config/mapping.toml
curl -fsSL "$base/config/rules.example.toml"   -o rules/rules.toml
```

You now have:

| Path on this machine | Inside the containers | What it is |
|---|---|---|
| `config/siftar.toml` | `/etc/siftar/siftar.toml` | Main settings: Immich servers, safety limits |
| `config/mapping.toml` | `/etc/siftar/mapping.toml` | Your mapping from model labels to tags |
| `rules/rules.toml` | `/etc/siftar/rules/rules.toml` | Your rules: albums, archive, favourite, rating, stacks. The web page's Rules screen saves here |
| `secrets/` | `/run/secrets/siftar` (worker only) | Immich API keys, if you keep them in files instead of on the web page |
| `keyring/` | `/keyring` (worker only) | The worker's private key, which opens the Immich API keys you save on the web page |
| `data/` | `/data` | Siftar's database, its backups, earlier copies of your rules file, and the `PAUSE` file |
| `models/` | `/models` | Model files, checked by their fingerprints |

The mapping and rules files are yours. Keep them outside any git repository;
the `.gitignore` in Siftar's own repository leaves them out for you.

### What `compose.yaml` runs

| Service | Does | Can reach |
|---|---|---|
| `siftar` | The worker: runs the jobs you start on the web page | Immich only, on the `siftar_internal` network, which has no route to the internet |
| `web` | The web page and control API on port 8780. Besides Siftar's database, it writes only to `rules/` and `models/requests/`. It can't see `keyring/` | Nothing: it never talks to Immich |
| `fetcher` | Downloads model files, and once a day looks for newer versions of your models (it never switches one on by itself) | Hugging Face only; it has no database, no keys and no library access |
| `captioner` | Only with `--profile captions`: runs the picture describer when the worker has work for it ([captions.md](captions.md)) | Nothing at all (`network_mode: none`); it shares a small RAM disk with the worker |

All three run as user `1000` with a read-only file system, no Linux
capabilities and memory limits. The worker is held to 4 CPU cores and a low
CPU priority so Immich stays responsive; change `cpus` and `mem_limit` in
`compose.yaml` to suit your machine. The captioner's limit is
`SIFTAR_CAPTIONER_MEMORY` (6 GB unless you set it); a
[second-opinion](judge.md) model needs `32g`.

## 2. Make the keys

Siftar's containers run as user `1000`, and they refuse key files that other
users can read. The web page has no key file: you choose its username and
password on its setup screen (step 4).

Make an Immich API key: in Immich, open **Account Settings → API Keys →
New API Key**, give it a name such as "Siftar", tick only the permissions
below for the features you want, and copy the key it shows you. You'll paste
it into Siftar's web page in step 4.

Finally hand the folders to user `1000`, and keep `keyring/` private:

```sh
sudo chown -R 1000:1000 rules data keyring models secrets
chmod 700 keyring
```

### Which permissions each feature needs

Tick only what you will use. You can make a new key with more permissions
later and paste it in with **Edit** on the web page.

| Feature | Immich permissions |
|---|---|
| Every key | `user.read` (Siftar remembers who owns each key and stops if that changes) |
| Tagging | `asset.read`, `asset.view`, `tag.read`, `tag.create`, `tag.asset` |
| Rules: albums | `asset.read`, `album.read`, `album.create`, `albumAsset.create`, `albumAsset.delete` |
| Rules: archive, favourite, rating | `asset.read`, `asset.update` |
| Rules: stacks | `stack.create`, `stack.read`, `stack.delete` |
| Rules: trash (off unless you turn it on) | `asset.delete` |
| Rules: rename a Siftar album | `album.update` |
| Rules: merge Siftar albums | `asset.read`, `album.read`, `album.create`, `albumAsset.create`, `albumAsset.delete` |
| Rules: use one of your own albums (adopt) | `album.read` (only the album's id and owner are read, never its name) |
| Rules: duplicates as stacks | `duplicate.read`, `asset.read`, `stack.create`, `stack.read`, `stack.delete` |
| Rules: duplicates in an album | `duplicate.read`, `album.read`, `album.create`, `albumAsset.create`, `albumAsset.delete` |
| Duplicate videos Immich misses (Rules page) | `asset.read`, `asset.view` (to read a video once), `duplicate.read` (to leave out what Immich lists itself; without it the search goes on and says so). What you say is the same goes through one of the two duplicates rules above |
| AI access: names and counts | nothing more; if you hide tags, `tag.read` and `asset.read`; if you open your own tags and albums to an app, `tag.read` and `album.read` |
| AI access: changing tags | `asset.read`, `tag.read`, `tag.create`, `tag.asset` |
| AI access: changing albums | `asset.read`, `tag.read`, `album.read`, `album.create`, `album.update` (rename), `albumAsset.create`, `albumAsset.delete` |
| Leave alone list, and the check for people under 18 | `asset.read`; for albums on the list also `album.read`, for tags `tag.read`. No permission for people is needed |
| Rules: people, places, dates, cameras, "in no album" | `asset.read`; for "in no album" also `album.read`. No permission for people is needed |
| Transfers: the source server | `asset.read`, `asset.download`, `album.read`, `tag.read` |
| Transfers: the target server | `asset.read`, `asset.upload`, `asset.update`, `asset.delete`, `album.read`, `album.create`, `albumAsset.create`, `albumAsset.delete` (undo), `server.storage`; to bring Siftar's tags along also `tag.read`, `tag.create`, `tag.asset` |
| Transfers in move mode: also on the source | `asset.delete` |

Never tick `all`. Siftar can't reach Immich's locked folder, whatever the key
allows: Immich asks for your PIN for that, and an API key has none.

## 3. Let Siftar reach Immich

Siftar's worker sits on a network with no route to the internet. To let it
reach Immich, add that network to the Immich server in **Immich's**
`docker-compose.yml` (you'll restart Immich in the next step, once the
network exists):

```yaml
services:
  immich-server:
    networks: [default, siftar_internal]

networks:
  siftar_internal:
    external: true
```

With that, `http://immich-server:2283` works as the address. If Immich runs on
another machine, use its address instead and leave Immich's file alone.

Your browser can't open `http://immich-server:2283`, so also give the address you
open Immich with yourself as the server's **browser address** on the web page.
Links from Siftar's pages into Immich open there.

To let Siftar sort items by style (so each item only goes through the models
made for it, see [tagging.md](tagging.md#styles-the-right-models-for-each-picture)),
add the same network to Immich's machine-learning service too, and give
`http://immich-machine-learning:3003` as the server's machine-learning address
on the web page:

```yaml
  immich-machine-learning:
    networks: [default, siftar_internal]
```

## 4. Start it

```sh
docker compose up -d
docker compose ps        # "siftar" and "web" should be "Up"
```

This also makes the `siftar_internal` network, so now restart Immich from its
own folder (`docker compose up -d` there) to join it.

Open **http://localhost:8780/** on the same machine. The first time, the page
shows a setup screen: choose a username and a password of at least 12
characters. Siftar keeps only a scrambled copy (a hash) of the password,
never the password itself. Then pick one more check for every sign-in, or
both:

- a **passkey**: your fingerprint, face, phone or security key;
- an **authenticator app**: a 6-digit code from an app on your phone. You get
  10 recovery codes to keep somewhere safe; each one works once if you lose
  your phone.

Use `localhost` rather than `127.0.0.1` for this: browsers allow passkeys only
on `https` addresses or on `localhost`. You can add or change all of this
later in **Settings**.

**Until an account exists, anyone who can reach the page can make it.** So
leave the page on this machine only (the `127.0.0.1:8780` in `compose.yaml`)
until setup is done.

### Using the page from other machines

After setup, put a reverse proxy with `https` in front of the page and tell
Siftar the address you will type, in `config/siftar.toml`:

```toml
[api]
public_url = "https://siftar.example.org"
```

Passkeys are tied to that address, and Siftar refuses requests that come from
any other page. Don't publish port 8780 to your network as plain `http`.

### Password reset by email (optional)

With mail set up, the sign-in screen offers **Forgot password?**, which sends
a one-time link (valid for 30 minutes) to the email address on your account.
It needs `public_url` (above): the link is always built from it, never from
the address a request came in on. Add to `config/siftar.toml`:

```toml
[mail]
host = "smtp.example.org"
port = 587
security = "starttls"        # or "tls" (usually port 465); "none" only for a relay on localhost
from_address = "siftar@example.org"
username = "siftar@example.org"   # leave out if your server needs no sign-in
```

Put the SMTP password in its own file and mount it into the `web` service
only (uncomment the line in `compose.yaml`):

```sh
umask 077
printf '%s' 'the-smtp-password' > secrets/smtp.password
sudo chown 1000:1000 secrets/smtp.password
```

Then add your address in **Settings → Security** (or at first-run setup) and
press **Send test email**. With mail set up, the `web` service connects out
to that SMTP host and to nothing else. A reset changes only the password: it
signs everyone out, and your passkey or authenticator app is still needed to
sign in.

### Notifications (optional)

Siftar can tell you when something waits for you: a job paused by a safety
check, a paused transfer or a copy that didn't match its original, an Immich
server unreachable for over 30 minutes, a model update ready or held back,
tag new uploads waiting for you, or the data or models folder over 90% full.
A message holds counts and a link to the page (from `public_url`), never
names of photos, tags, servers or models. News that turns up close together
goes out as one message (at most one every 15 minutes, 24 a day), there is a
reminder if something is still waiting after a day, and an all-clear when it
is sorted.

Only the `web` service sends; the worker stays offline. Pick any of:

- **Email**: set up `[mail]` (above) and an address in **Settings →
  Security**. Nothing else is needed.
- **Webhook**: a URL that takes a JSON `POST`, for home automation or a chat
  bot. The body has `kind`, `title`, `waiting` and `resolved` (lists of
  `{"code", "count"}`), `text`, `link` and `at`. With a signing secret, each
  `POST` carries `X-Siftar-Signature: sha256=<HMAC-SHA256 of the body>`.
- **Push**: an ntfy-compatible topic URL (for example
  `https://ntfy.example.org/my-siftar-topic`), with an optional access token.

A URL or token can let anyone post to you, so each goes in its own file in
the secrets folder, mounted into the `web` service one file at a time (never
the whole folder: it holds your Immich keys). The page never shows them back.

```sh
umask 077
printf '%s' 'https://hooks.example.org/your-hook-id' > secrets/notify-webhook.url
printf '%s' 'a-long-random-secret' > secrets/notify-webhook.secret   # optional
printf '%s' 'https://ntfy.example.org/my-siftar-topic' > secrets/notify-push.url
printf '%s' 'tk_your_access_token' > secrets/notify-push.token        # optional
sudo chown 1000:1000 secrets/notify-*
```

Uncomment the matching lines under `web` in `compose.yaml`, and add to
`config/siftar.toml` only the ones you use:

```toml
[notify]
webhook_url_file = "notify-webhook.url"
webhook_secret_file = "notify-webhook.secret"
push_url_file = "notify-push.url"
push_token_file = "notify-push.token"
```

Then open **Settings → Notifications**, press **Send test** and, once it
arrives, **Turn on**. Plain `http` is allowed only for addresses on your
home network, and redirects are not followed. If you change a file later,
that way stops sending until you test it and turn it on again.

### If you can't sign in

- After 10 wrong tries in 15 minutes, password sign-in pauses for 15 minutes.
  A passkey still works. To end the pause now:
  `docker compose run --rm siftar auth unlock`
- If you forgot the password and mail is set up, use **Forgot password?** on
  the sign-in screen.
- If you lost your passkey and both your phone and your recovery codes, or
  mail isn't set up, start sign-in over from the server. This forgets the account, its passkeys
  and its authenticator app, signs everyone out and shows the setup screen
  again. Jobs, rules and history are kept.

  ```sh
  docker compose run --rm siftar auth reset --yes
  ```

  Then open the page on the server itself, as above, before anyone else can.

### Add your Immich server

Open **Settings → Immich servers** and press **Add server**:

1. **Name:** a short name such as `main`, shown on Siftar's pages.
2. **Address:** Immich's address as the worker sees it, such as
   `http://immich-server:2283`. Plain `http://` is accepted only for addresses
   on your own network; anything else needs `https://` with a valid
   certificate.
3. **API key:** the key from step 2.
4. Tick what Siftar may do there, press **Test connection**, then **Save**.

The test runs in Siftar's worker, because the web page has no way to reach
Immich. The key is sent once, sealed straight away so that only the worker
can open it, and never shown again. Siftar remembers which Immich account
owns the key and stops if that changes. Every change to a server can be
undone from the same page.

<details>
<summary>Or keep servers in the settings file</summary>

Servers can also be set in `config/siftar.toml`, with the API key in a file
in `secrets/` (`umask 077; printf '%s' 'the-key' > secrets/main.key`):

```toml
[[instances]]
name = "main"
url = "http://immich-server:2283"
key_file = "main.key"
roles = ["tag", "reorganize"]        # tag, reorganize, source, target
```

They show on the web page as "Set in settings file". **Move to this page**
takes one over: type its key there, then delete the key file and the block.
</details>

## 5. Add a model

The quickest way: on the web page, open **Models > Add models** and
press **Add** on a starter model. The fetcher downloads and checks it, the
worker tests it, and then you press **Switch on** (see
[models.md](models.md#starter-catalogue)). The same from the command line:

```sh
docker compose run --rm fetcher models catalogue add vit-photo-tagger
docker compose run --rm fetcher models fetch vit-photo-tagger@1.0.0
docker compose run --rm siftar models tend      # records and tests it
```

You can also bring your own model: describe it in a small manifest file, and
the fetcher downloads and checks it. The fetcher is the only part of Siftar
that can reach the internet, and only Hugging Face. See [models.md](models.md)
for the manifest format.

```sh
cp my-tagger.toml models/                                   # your manifest
docker compose run --rm fetcher models add /models/my-tagger.toml
docker compose run --rm fetcher models lock my-tagger@1.0.0  # fills in fingerprints
docker compose run --rm fetcher models fetch my-tagger@1.0.0 # downloads and checks
docker compose run --rm siftar models sync
docker compose run --rm siftar models test my-tagger@1.0.0
docker compose run --rm siftar models activate my-tagger@1.0.0
```

From then on the fetcher looks for newer versions once a day. A new version
is downloaded and tested, then waits on the **Models** page until you switch
it on; see [models.md](models.md#updates).

Then list the model's labels you want in `config/mapping.toml`, each with the
tag it should become (see [tagging.md](tagging.md)), and check the file:

```sh
docker compose run --rm siftar tag check-mapping
```

## 6. First run

1. On the web page's **Overview**, press **Look and preview** in **Tag your
   library**. Siftar finds your photos, lets every model in your mapping look
   at them, and then counts the tags it would add. Nothing is written. The
   first time can take hours on a large library; after that, models only look
   at new items.
2. Press **Review the preview**. If the counts look right, press **Write for
   real**. Writes come in capped batches and pause themselves when something
   looks off.
3. Do the same for your rules on the **Rules** page.
4. Anything Siftar did can be undone from **History and undo**.

### Accuracy check

The **Accuracy** page shows you a sample of your pictures and asks whether a
tag fits. It holds them in memory only, in a small volume that the worker and
the web service share. The example `compose.yaml` has it. If you installed
Siftar before this was added, add one line to the `volumes:` of both the
`siftar` and the `web` service:

```yaml
      - siftar-check:/run/siftar-check
```

and this under the `volumes:` at the end of the file:

```yaml
  siftar-check:
    driver: local
    driver_opts:
      type: tmpfs
      device: tmpfs
      o: "size=64m,uid=1000,gid=1000,mode=0700"
```

Then run `docker compose up -d`. It also needs a model with the child-safety
labels switched on, such as `wd-vit-tagger`, that has scored your pictures.

## Stopping everything at once

Any one of these stops every write before the next item:

- **Pause everything** in the web page's sidebar (Resume undoes it).
- `docker compose run --rm siftar pause` (and `resume`).
- `touch data/PAUSE` (delete the file to resume).
- `SIFTAR_PAUSE=1` in the `siftar` service's environment.

## Updating

```sh
docker compose pull
docker compose up -d
```

Siftar backs up its database before it changes the database's layout. To stay
on one version, replace `latest` in `compose.yaml` with a version number from
the [releases page](https://github.com/keyxmakerx/Siftar/releases). Read the
release notes before you move to a new version.

To back up Siftar, copy the `data`, `keyring`, `config` and `secrets` folders
while it is stopped. Models can always be fetched again. Keep `keyring` with
`data`: without it, the Immich API keys saved on the web page can't be
opened. Nothing else is lost; each server then shows "Needs its key again"
and its jobs wait until you paste the key in once more.

## GPU

Siftar runs on the CPU unless a speed test shows a GPU gives the same results
faster. Two GPU images exist: `vulkan` (most GPUs, through Mesa) and `rocm`
(AMD, large). Start with Vulkan:

```sh
docker compose -f compose.yaml -f compose.gpu.yaml up -d
docker compose run --rm siftar accel bench my-tagger@1.0.0 --save
```

See [hardware.md](hardware.md) for ROCm, group ids and integrated GPUs.

## Removing Siftar

Undo the jobs you want reversed first, from **History and undo**: Siftar's
tags and albums stay in Immich otherwise. Then take the `siftar_internal`
lines out of Immich's `docker-compose.yml`, restart Immich, run
`docker compose down` in Siftar's folder and delete the folder.
