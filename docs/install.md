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
mkdir -p config rules data models/requests secrets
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
| `secrets/` | `/run/secrets/siftar` | One file per Immich API key |
| `data/` | `/data` | Siftar's database, its backups, earlier copies of your rules file, and the `PAUSE` file |
| `models/` | `/models` | Model files, checked by their fingerprints |

The mapping and rules files are yours. Keep them outside any git repository;
the `.gitignore` in Siftar's own repository leaves them out for you.

### What `compose.yaml` runs

| Service | Does | Can reach |
|---|---|---|
| `siftar` | The worker: runs the jobs you start on the web page | Immich only, on the `siftar_internal` network, which has no route to the internet |
| `web` | The web page and control API on port 8780. Besides Siftar's database, it writes only to `rules/` and `models/requests/` | Nothing: it never talks to Immich |
| `fetcher` | Downloads model files, and once a day looks for newer versions of your models (it never switches one on by itself) | Hugging Face only; it has no database, no keys and no library access |

All three run as user `1000` with a read-only file system, no Linux
capabilities and memory limits. The worker is held to 4 CPU cores and a low
CPU priority so Immich stays responsive; change `cpus` and `mem_limit` in
`compose.yaml` to suit your machine.

## 2. Make the keys

Siftar's containers run as user `1000`, and they refuse key files that other
users can read. The web page has no key file: you choose its username and
password on its setup screen (step 4).

Make an Immich API key: in Immich, open **Account Settings → API Keys →
New API Key**, give it a name such as "Siftar", tick only the permissions
below for the features you want, and save the key it shows you:

```sh
umask 077
printf '%s' 'paste-the-key-here' > secrets/main.key
```

Finally hand the folders to user `1000`:

```sh
sudo chown -R 1000:1000 rules data models secrets
```

### Which permissions each feature needs

Tick only what you will use. You can make a new key with more permissions
later and swap the file; Siftar reads key files again before each batch.

| Feature | Immich permissions |
|---|---|
| Every key | `user.read` (Siftar remembers who owns each key and stops if that changes) |
| Tagging | `asset.read`, `asset.view`, `tag.read`, `tag.create`, `tag.asset` |
| Rules: albums | `asset.read`, `album.read`, `album.create`, `albumAsset.create`, `albumAsset.delete` |
| Rules: archive, favourite, rating | `asset.read`, `asset.update` |
| Rules: stacks | `stack.create`, `stack.read`, `stack.delete` |
| Rules: trash (off unless you turn it on) | `asset.delete` |
| Transfers: the source server | `asset.read`, `asset.download`, `album.read`, `tag.read` |
| Transfers: the target server | `asset.read`, `asset.upload`, `asset.update`, `asset.delete`, `album.read`, `album.create`, `albumAsset.create`, `server.storage` |
| Transfers in move mode: also on the source | `asset.delete` |

Never tick `all`. Siftar can't reach Immich's locked folder, whatever the key
allows: Immich asks for your PIN for that, and an API key has none.

## 3. Point Siftar at Immich

Open `config/siftar.toml` and edit the `[[instances]]` block:

```toml
[[instances]]
name = "main"                        # a short name, shown in the web page
url = "http://immich-server:2283"    # Immich's address, as Siftar will see it
key_file = "main.key"                # the file you made in secrets/
roles = ["tag", "reorganize"]        # tag, reorganize, source, target
```

Plain `http://` is accepted only for private addresses. Anything else needs
`https://` with a valid certificate.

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

Check the connection to Immich and remember who owns the key:

```sh
docker compose run --rm siftar pin --instance main
```

It prints the key's permissions, so you can see that they match the table
above.

## 5. Add a model

Siftar doesn't ship a model. You choose one, describe it in a small manifest
file, and the fetcher downloads and checks it. The fetcher is the only part of
Siftar that can reach the internet, and only Hugging Face. See
[models.md](models.md) for the manifest format.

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

1. On the web page, start **Tag photos as a dry run**. It counts what would
   change and writes nothing.
2. Open the dry run's result. If the counts look right, press **Write for
   real**. Writes come in capped batches and pause themselves when something
   looks off.
3. Do the same for your rules on the **Rules** page.
4. Anything Siftar did can be undone from **History and undo**.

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

To back up Siftar, copy the `data`, `config` and `secrets` folders while it is
stopped. Models can always be fetched again.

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
