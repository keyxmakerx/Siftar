# Control API and worker

The web page talks to a small control API, `siftar api`. Jobs it queues are
run by `siftar worker`. In the example compose file, `web` runs the API and
`siftar` runs the worker. The web page itself is described in [web.md](web.md).

## Access

- It listens on `127.0.0.1:8780` by default (`[api] host`, `port`). Put an
  https reverse proxy in front of it if you need it elsewhere, and set
  `[api] public_url` to the address people type.
- Every `/api` call needs a signed-in session: the `siftar_session` cookie
  that the sign-in calls below set. The cookie is `HttpOnly` and
  `SameSite=Strict`; the database keeps only a hash of it.
- A browser's `POST` must carry an `Origin` that matches the page
  (`public_url` when set, otherwise the `Host` header), or it is refused with
  `bad_origin`.
- No CORS headers are sent, so other websites can't read its answers.
- Immich API keys sent to `/api/servers/check` are sealed for the worker
  before anything else happens; no answer, log line or audit row ever holds
  one.
- The API reads only Siftar's database and config. It never talks to Immich,
  so file names, captions and places can't reach an answer. Tag and album
  names show up only in `/api/rules` and `/api/mapping`, which return what you
  wrote, and in `/api/ai/preview` and `/mcp`, which name only the tags and
  albums Siftar made, without the ones you hid.

## Sign-in

These work without a session. Answers are never cached.

| Path | What |
|---|---|
| `GET /api/auth/state` | `setup` (no account yet), `signed_in`, `step` (`"second"` while the code or passkey is due, with `methods`: `app` and/or `passkey`; `"choose"` while neither is set up), `passkeys_possible`; when signed in, `protection` (`passkey`, `app`, `both` or `none`) |
| `POST /api/auth/setup` `{"username", "password"}` | First-run setup; refused with `already_set_up` once an account exists. Answers `{"step": "choose"}` |
| `POST /api/auth/login` `{"username", "password"}` | Never a full session on its own: answers `{"step": "second", "methods": [...]}` (or `"choose"` while no passkey or app is set up) |
| `POST /api/auth/login/totp` `{"code"}` | Second step: a 6-digit code or a recovery code; gives a new, full session |
| `POST /api/auth/login/passkey/begin`, `.../finish` | Second step: the account's passkey, tied to this pending sign-in; gives a new, full session |
| `POST /api/auth/passkey/login/begin`, `.../finish` | Sign in with a passkey (WebAuthn); works during a lockout |
| `POST /api/auth/logout` | Ends this session |

Until a passkey or an app is set up, a password sign-in (and setup) gives a
limited session, `{"step": "choose"}`: it can use only the calls below, and
everything else answers `protection_needed`. Adding the first one swaps it
for a full session.

Adding a sign-in method needs a session **and** the password again:

| Path | What |
|---|---|
| `POST /api/auth/totp/begin` `{"password"}` | A new authenticator secret, its `otpauth://` link and QR squares |
| `POST /api/auth/totp/enable` `{"code"}` | Turns it on with one code; answers the 10 recovery codes, once |
| `POST /api/auth/passkey/register/begin` `{"password"}`, `.../finish` | Add a passkey (attestation `none`; ES256, EdDSA or RS256) |

"Forgot password" by email (only with `[mail]` and `public_url` set; see
`reset_available` in the state):

| Path | What |
|---|---|
| `POST /api/auth/reset/request` `{"email"}` | Always `202 {"sent": true}`; sends a one-time link to `public_url/#/reset/<token>` if the address is the account's. Counts towards the lockout |
| `POST /api/auth/reset/finish` `{"token", "password"}` | Sets the password, signs everyone out; no session (sign in as usual) |
| `POST /api/auth/email` `{"password", "email"}` | Set (or with `""` remove) the account's email |
| `GET /api/auth/mail` | `configured`, `public_url_set`, `email_set` (booleans only) |
| `POST /api/auth/mail/test` `{"password"}` | Send a test email to the account's address |

Ten failed tries in 15 minutes answer `too_many_attempts` until the window
passes or `siftar auth unlock` is run on the server.

## Reads

| Path | What |
|---|---|
| `GET /api/status` | Paused or not, write caps, instances (each with the state and counts of tag new uploads and of rules on new uploads), job counts by state, what waits for you, `paused_jobs` that wait for you to act, totals, and the worker (`running`, `stopped` or `unknown`, when it last checked in, the job it is on, how many are queued) |
| `GET /api/jobs?page=N` | Jobs, newest first, with their counts, 50 a page (`more` says if there are older ones). Page 0 also holds every unfinished job, however old. `progress` has the items looked at (`done`), how many in all when known (`total`), when it last moved (`at`) and `waiting` while Immich doesn't answer. `paused_again` says a paused job was continued before. `from_job` on a real run is its dry run, and `written_as` on a dry run is its real run. `runaway` on a tag job says whether it asks about a tag on nearly everything: `ask` (one waits for an answer), `out` (all answered, one left out), `right`, or null |
| `GET /api/steps?instance=main` | "Tag your library" for one server: `next` (`blocked`, `start`, `running`, `paused`, `review`, `writing` or `done`), why it is `blocked`, items `found`, how many items each mapped model has `seen` of its `total` (`safety_only`: it isn't mapped, but checks for child safety), active models that are `not_mapped` and do nothing, the newest tag `preview` and whether it is `current`, and the `run` under way |
| `GET /api/jobs/{id}` | One job |
| `GET /api/jobs/{id}/plan` | A job's counts, its safety checks, whether it can be written and, for a tag run, tags added per group (`groups`, as `[name, count]`, named as in your tag mapping). For a tag job `runaway` has the tags on nearly everything it asks about (`tags`: `tag`, `items`, `answer` and `examples`, a few item ids), out of how many `items`, the limit (`ratio`), and your other answers on that server (`others`) |
| `GET /api/history?page=N&undone=0\|1` | Changes by job: counts per kind of change, how many batches, and how many were undone. Batches of tag new uploads, and of rules on new uploads, come as one entry per server and day (`auto`, `day`, `jobs`, and `of`: `tag` or `reorganize`) |
| `GET /api/models` | Models, versions, status, self-test counts, backend in use, styles each is for (and `every_style`), the starter catalogue with each entry's state, and items per style (counts only) |
| `GET /api/mapping` | Changes to the tag mapping saved on top of the file (merged tags, cutoffs, agreement), its version, trash rules waiting for an OK, and recent saves |
| `GET /api/check?instance=main` | The accuracy check: the open round, figures per model and tag, and tags to check next |
| `GET /api/check/rounds/{id}/next` | The next question: `ask` (with `item` and the tag), `waiting`, `needs_pictures` or `closed` |
| `GET /api/check/items/{id}/picture` | The picture of an unanswered question, as JPEG. Only this route, the one under `/api/teach` and the one under `/api/photos` return one. 404 unless the round is open, less than a day old, and the child-safety check passes again |
| `GET /api/teach/rounds/{id}/next`, `GET /api/teach/items/{id}/picture` | The same for yes or no about one of your own tags, and for looking at a pile (`"kind": "pile"`, with its number and counts), under the same rules |
| `GET /api/photos/pictures?ids=1,2` | Whether pictures the Photos page asked for are there: `wait`, `ready` or `none` |
| `GET /api/photos/pictures/{id}` | One of them, as JPEG. 404 unless it was asked for in the last 10 minutes and the child-safety check passes again |
| `GET /api/photos/fixes?instance=main&page=0` | The tags you corrected and that still hold, newest first, with the `id` to undo each |
| `GET /api/photos/failed?instance=main` | Items that couldn't be read, by reason; `code` and `page` for more of one reason |
| `GET /api/tag-map?instance=main` | What the Tag map page shows: tags, the model labels behind them with their thresholds, merges, and items per tag from the last count on that server. Labels and merges point into the `tags` and `models` lists by place |
| `GET /api/rules` | Your rules, as written, the file's version, tag paths from your mapping, and recent saves |
| `GET /api/servers` | Immich servers (name, address, roles, from the page or the file, key `saved`/`needs_new`/`file`, pinned Immich version, health from the last few minutes), whether the worker's keyring is ready, and recent changes. Never a key |
| `GET /api/transfers/albums?instance=main` | What it read in the last five minutes: `none`, `wanted`, `ok` or `failed` (with a code), your albums (id, name, item count, whether one is on the Leave alone list or was made by a transfer), Siftar's tags there (without the parent tag; null if they couldn't be read), and which permissions the key lacks as a `source`, as a `target`, for a `move`, to use `tags`, and to put tags on the copies (`target_tags`) |
| `GET /api/servers/checks/{id}` | A connection test: `pending`, `running`, `ok` (with the Immich version, and whether account and version match the pinned ones) or `failed` (with a code) |

## Actions

Every action is recorded in the audit table. Jobs are queued, never run by
the API itself, and always start as dry runs.

| Path | What |
|---|---|
| `POST /api/jobs` `{"kind": "inventory"\|"tag"\|"rules"\|"score"\|"route"\|"tag_map", "instance": "main", "model": "..."}` | Queue a dry run. `tag_map` (count items per tag) reads stored scores only. `route` (sort by style) writes nothing to Immich; 422 `ml_url_missing` without a machine-learning address |
| `POST /api/models/switch-off` `{"name": "wd-vit-tagger", "live": false}` | Switch a model off, dry run first. `last_safety` is true when it is the last one in use with the child-safety labels. 409 `not_active`, `dry_run_first`, `paused`, `busy` or `changed_since` |
| `POST /api/models/delete` `{"name": "wd-vit-tagger", "version": "3.0.0", "live": false}` | Delete a version's files, dry run first (`bytes`, `assets_scored`, `on`, `last_safety`, `can_add_again`). No undo. 409 `model_deleted`, `dry_run_first`, `paused`, `busy` or `changed_since`, 503 `fetcher_unreachable` |
| `POST /api/models/catalogue` `{"name": "wd-vit-tagger"}` | Ask the fetcher to add and download a starter model. 404 `not_in_catalogue`, 503 `fetcher_unreachable` |
| `GET /api/text` | Text in pictures, describing pictures and speech in videos: switches, model, night window, the captioner's state, whether the speech tools are there, counts only |
| `POST /api/text/ocr` `{"on": true}` | Switch reading text in pictures on or off; jobs use `"kind": "ocr"` (409 `ocr_off`) |
| `POST /api/text/caption` `{"on": true, "nightly": true}` | Switch describing pictures, and every night, on or off; jobs use `"kind": "caption"` (409 `captions_off`). Live caption runs wait for the night window |
| `POST /api/text/speech` `{"on": true, "nightly": true}` | Switch speech in videos, and every night, on or off; jobs use `"kind": "speech"` (409 `speech_off`, 422 `speech_model_missing`). Live speech runs wait for the night window |
| `GET /api/judge` | Second opinions: each model's switch, version and how many pictures it has seen, how many tags are asked about, whether an answer can change any tag (`can_change_a_tag`), pictures held, and the captioner's state. Counts only |
| `POST /api/judge` `{"model": "qwen4-35b", "on": true, "nightly": true, "allday": false}` | Switch a second-opinion model, every night, or all day on or off; jobs use `"kind": "judge"` with `model` (409 `judge_off`, `judge_needs_safety_model`; 422 `judge_unknown`, `judge_model_missing`, `judge_no_tags`, `mapping_missing`) |
| `POST /api/steps` `{"instance": "main"}` | Start the steps: a library check, then a score job for each mapped model and each other active one with child-safety labels, then a tag dry run, each queued when the one before is done (or up to `models_at_once` score jobs together). 409 `steps_running`; 422 `mapping_missing`, `mapping_invalid`, `no_models` or `models_not_mapped`. A paused run is given up for the new one |
| `POST /api/jobs/{id}/write` | Queue the live run of a finished dry run. 409 `already_written` if it has one that didn't fail or get stopped, `tags_unanswered` while a tag it asks about has no answer (or one that a newer dry run of the same rules asks about, dismissed or not), `tags_left_out` if you left one out since (start a new dry run), or `dismissed` |
| `POST /api/jobs/{id}/tag-answer` `{"tag": "Scene/Sky", "answer": "right"}` | Answer for a tag this job asks about, on its server: `right`, `out` (leave it out; needs a new dry run) or `null` (take the answer back, also for one under `others`). Answers with `runaway`. 409 `tag_not_asked` |
| `POST /api/jobs/{id}/undo` `{"live": false}` | Queue an undo of a live job (dry run unless `live`) |
| `POST /api/jobs/{id}/continue` `{"confirm": false}` | Continue a paused job; `confirm` accepts a large-change or shift pause. Also a job you stopped, from where it was: `confirm_target` (the server's name) is needed for a move or trash rules. 409 with the reason if it can't go on: `stopped_no_place`, `stopped_replaced`, `stopped_undone`, `stopped_dismissed`, `stopped_changed`, `stopped_too_old` or `tags_unanswered` (also for a paused real run). A job says so beforehand in `can_continue` and `no_continue` |
| `POST /api/jobs/{id}/stop` | Stop a queued, paused or running job. A running one answers `stopping` and ends after the item it is on; what it wrote can be undone. Most jobs keep their place, so they can be continued |
| `POST /api/jobs/{id}/dismiss` `{"dismissed": true}` | Put a finished dry run aside without writing it; `false` puts it back. A job has it as `dismissed`. 409 `not_dismissable` if it isn't a finished dry run that can be written or undone, or `already_written` |
| `POST /api/jobs/{id}/delete` | Delete a transfer's dry run for good. 409 `not_deletable` if it is another kind of job, a real run, queued or running, or `delete_in_use` if it has a real run |
| `POST /api/pause`, `POST /api/resume` | Pause everything, and resume |
| `POST /api/effort` `{"level": "full"\|"half"\|"quarter"}` | Set how much of the time model jobs keep the server busy. `GET /api/status` has it as `effort` |
| `POST /api/models-at-once` `{"models": 1}` | Set how many models may look at photos at the same time, 1 to 4. `GET /api/status` has it as `models_at_once`, and `models_lowered_at` if the worker went back to one by itself |
| `POST /api/autotag/{server}` `{"on": true}` | Switch tag new uploads on (or approve again after a change), or off. 409 `dry_run_required`, `tags_unanswered`, `needs_backfill`, `no_models` or `mapping_missing` when it can't go on yet |
| `POST /api/autotag/{server}/undo-day` `{"day": "YYYY-MM-DD", "live": false}` | Queue an undo of each of that day's tag new uploads batches, newest first. `live` needs a finished undo dry run of each. `items_sorted_by_rules` counts items whose albums or details your rules set since; those stay |
| `POST /api/autorules/{server}` `{"on": true}` | Switch rules on new uploads on (or approve again after a change), or off. 409 `tagging_off`, `rules_missing`, `no_rules`, `dry_run_required` or `needs_real_run` when it can't go on yet |
| `POST /api/autorules/{server}/undo-day` `{"day": "YYYY-MM-DD", "live": false}` | The same for that day's rules batches |
| `POST /api/rules/check` `{"rules": [...]}` | Check rules without saving: problem codes per rule and counts of what would change |
| `POST /api/rules` `{"base": "<version>", "rules": [...], "instance": "main"}` | Save the rules file (backup first), then queue a dry run |
| `POST /api/tag-map/apart` `{"tags": ["...", "..."], "apart": true}` | Stop suggesting that two tags look the same; `false` suggests them again. 404 if the pair was never suggested |
| `POST /api/mapping/check` `{"changes": [...]}` | Check changes to the tag mapping without saving: problem codes per change, and counts of what would change, with the rules affected |
| `POST /api/mapping` `{"base": "<version>", "changes": [...]}` | Save them. A change is `{"op": "merge", "tags": [...], "into": "..."}`, `{"op": "split", "tag": "..."}`, `{"op": "cutoff", "model": "...", "label": "...", "at": 0.6}` or `{"op": "agree", "tag": "...", "models": 2}` (`null` goes back to the mapping file's). 409 `mapping_changed` if something was saved since `base` |
| `POST /api/mapping/saves/{id}/undo` | Put back what a save replaced, if nothing was saved after it |
| `POST /api/mapping/trash-ok` `{"rule": 0, "fingerprint": "..."}` | Confirm a trash rule that names a merged tag, for exactly the merges it has now |
| `POST /api/photos/list` `{"instance": "main", "tag": "...", "kind": "image"\|"video", "sort": "unsure"\|"new", "page": 0}` | What the Photos page shows: items with Siftar's tags and how sure the models are, and items per tag. `"tag": "none"` for items without one. It changes nothing; it is a POST so that no tag's name is in the address |
| `POST /api/photos/pictures` `{"instance": "main", "items": ["..."], "size": "tile"\|"large"}` | Ask the worker for up to 60 pictures; returns a number for each that may be shown |
| `POST /api/photos/fixes` `{"instance": "main", "changes": [{"items": ["..."], "add": ["..."], "remove": ["..."]}]}` | A dry run of tag corrections, finished at once: `job`, `counts`, and `later`, the items over the limit of 1,000. `"every": "<tag>"` (with `kind`) instead of `items` takes every item with that tag. Write it with `POST /api/jobs/{id}/write`. 409 with `fix_nothing`, `fix_too_many`, `fix_tag_unknown` or `fix_not_now` |
| `POST /api/photos/fixes/undo` `{"instance": "main", "id": 7, "live": false}` | What undoing one correction does: the tag comes `back`, comes `off` or `stays`. With `live` it is queued. 409 `fix_gone` or `fix_under_way` |
| `POST /api/photos/failed/retry` `{"instance": "main"}` | Try items that couldn't be read again: all, or those in `items` or with one `code`. `looks` counts those a model looks at again now; the next run takes the rest along. 409 `nothing_to_retry` |
| `POST /api/check` `{"instance": "main", "kind": "quick"\|"tag", "tag": "..."}` | Start an accuracy check: a worker job draws the sample and gets the pictures. 409 `check_open`, `tag_unknown`, `mapping_missing`, `pictures_no_folder` or `pictures_not_ram` |
| `POST /api/check/items/{id}/answer` `{"answer": "yes"\|"no"\|"unsure"}` | Answer, and get the next question |
| `POST /api/check/rounds/{id}/back`, `.../pictures`, `.../end` | Take the last answer back; get pictures again after they expired; end the check early (answers stay) |
| `POST /api/check/cutoffs` `{"instance": "main", "cutoffs": [{"model": "...", "label": "...", "at": 0.7}]}` | Save cutoffs the page suggests right now, then queue a tag dry run. 409 `suggestion_changed` for any other |
| `POST /api/check/cutoffs/back` `{"instance": "main"}` | Put back the cutoffs from before, then queue a dry run. 409 `changed_since` if the mapping was changed since |
| `POST /api/check/forget` | Delete all answers and checks |
| `POST /api/learned/{id}/ask` | Get the pictures one of your own tags is least sure about. 409 `teach_open`, `learned_busy`, `no_such_version`, `clip_changed`, `pictures_no_folder` or `pictures_not_ram` |
| `POST /api/teach/items/{id}/answer`, `POST /api/teach/rounds/{id}/back`, `.../pictures`, `.../end` | As for `/api/check` |
| `POST /api/piles` `{"instance": "main", "most": 0\|2}` | Search for piles of look-alike photos with at most that many tags. `GET /api/learned` lists them under `piles`, as numbers. 409 `piles_busy`, `ml_missing` or `mapping_missing` |
| `POST /api/piles/{id}/look` | Get a few pictures of a pile; answer them under `/api/teach`. 409 `teach_open`, `piles_old`, `pictures_no_folder` or `pictures_not_ram` |
| `POST /api/piles/{id}/name` `{"name": "...", "phrase": "..."}` | Make the pile one of your own tags and start learning it. 409 `piles_old`, `check_working`, `ml_missing`, `pile_too_few` or as for a new tag |
| `POST /api/piles/{id}/hide` | Leave the pile out of later searches |
| `POST /api/piles/forget` `{"instance": "main"}` | Delete the piles, the answers about them, and the embeddings if none of your own tags needs them. 409 `piles_busy` or `check_working` |
| `GET /api/dup-videos?instance=main` | The last search for duplicate videos and its groups: ids, lengths, sizes and dimensions |
| `POST /api/dup-videos` `{"instance": "main"}` | Read Immich's list of videos, to say how many would be read. 409 `dups_busy` or `mapping_missing` |
| `POST /api/dup-videos/read` `{"instance": "main"}` | Read those videos and compare them. 409 `dups_busy` or `dups_old` |
| `POST /api/dup-videos/{id}/same`, `.../apart` `{"only": "..."}`, `.../back` | Say a group is the same video, or not (`only`: leave this one out), or take "same" back. Changes nothing in Immich: the duplicates rule goes by it. 409 `dups_old` or `dups_apart` |
| `POST /api/dup-videos/forget`, `.../forget-apart` `{"instance": "main"}` | Delete the search with its fingerprints and open groups; delete what was said to be not the same. 409 `dups_busy` |
| `POST /api/learned/{id}/forget` | Delete the yes or no answers about that tag |
| `POST /api/rules/saves/{id}/undo` | Put back the file a save replaced, if the file is still the one it wrote |
| `GET /api/clear` | What each clear in the Danger zone would remove, as counts, and how the last one went (`last`) |
| `POST /api/clear` `{"what": "previews"}` or `{"what": "everything", "password": "..."}` | Ask the worker to clear dry runs that were never written, or everything but the settings. Changes nothing in Immich; can't be undone. 409 `clear_busy`, `clear_under_way` or `clear_no_worker`; 401 or 403 for the password |
| `POST /api/servers/check` `{"name": "archive", "adding": true, "url": "...", "api_key": "..."}` | Queue a connection test for the worker. The key is sealed for the worker at once. For a known server, leave out `url` and `api_key` to test what is saved; a new `url` needs the key |
| `POST /api/servers/patches` `{"on": true}` | Whether jobs carry on by themselves after an Immich update that changes only the last number. Off at first. `GET /api/servers` has it as `take_patches` |
| `POST /api/servers/{name}/accept` `{"check": 12, "old": "4.0.1", "new": "4.1.0", "jobs": [7]}` | After an Immich update: pin the new version, from a passed test of the saved server, and continue those of `jobs` that waited for just that (the test's answer lists them). Answers with the jobs that go on. Refused if the account differs, or if either version isn't the one named |
| `POST /api/servers` `{"name": "archive", "check": 12, "roles": ["target"], "confirm_name": null, "ml_url": "..."}` | Save a server from a passed test of the last 15 minutes (each test is used once). A key for a different Immich account needs `confirm_name`. `ml_url` (optional) is the machine-learning address: left out keeps it, `""` removes it. `open_url` (optional) is as in the next line; left out keeps it |
| `POST /api/servers/{name}/link` `{"open_url": "https://photos.example.com"}` | Where links to this server open in a browser. `""` goes back to the server's own address. Only the part before the path is kept, and Siftar never calls it. `GET /api/servers` has it as `open_url` |
| `POST /api/servers/{name}/remove` `{"confirm_name": "archive"}` | Stop using a server added on the page; refused while jobs use it |
| `POST /api/transfers/albums` `{"instance": "main"}` | Ask the worker to read your albums and Siftar's tags on this server, to pick from for a transfer |
| `POST /api/servers/changes/{id}/undo` | Put a server back as it was before a change, while it is still as that change left it |

If the mapping or rules file changed between a dry run and its live run, the
worker doesn't run it: the job pauses with `rules_changed`, and you start a
new dry run.

Errors are `{"error": "<code>"}`; a bad request body also lists the field
names that are wrong, never their values. A rules save that fails its checks
answers `{"error": "rule_invalid", "problems": [{"rule": 2, "code":
"needs_action", "field": "then"}]}`: rule numbers and fixed codes only.

A job paused with `rule_facts`, `rule_drop` or `rule_jump` has `rules`: the
numbers of the rules it is about, counted from 1 as on the Rules page. The plan
of a rules dry run has `rules` too: how many items each rule that asks for more
than tags matches.

## AI access (Settings > AI access)

What it is and how it is kept safe is in [ai.md](ai.md). All of these but
`/mcp` and the last row need a signed-in session, like the rest of `/api`.

| Path | What |
|---|---|
| `GET /api/ai` | The switch, connections with their permissions, requests and changes waiting for an answer, hidden tags, and the last calls |
| `GET /api/ai/preview?instance=main` | The tag and album names an AI app could see at most |
| `POST /api/ai` `{"on": true, "password"}` | Turn AI access on or off. Off needs no password |
| `POST /api/ai/connections` `{"name", "instance", "permissions": {"see_tags": "ask"}, "password"}` | Add a connection; 201 with its key, once. With `"signs_in": true` it gets a client id instead, in its `link`; 409 `ai_needs_https` without an https `public_url` |
| `POST /api/ai/connections/{id}/link` `{"password"}` | Let a connection that signs in be linked (again) within the hour |
| `POST /api/ai/oauth/look`, `.../allow` `{..., "password"}`, `.../deny` | For the page an app sends you to, with what the app asked for. `look` says which connection it is; the others answer `{"go"}`, the address to return to. 409 `ai_link_closed` if it can't be linked now |
| `POST /api/ai/connections/{id}/permissions` `{"permissions": {...}, "password"}` | Change permissions. The password is needed only to give more |
| `POST /api/ai/connections/{id}/disconnect` | Remove it; its key stops working at once |
| `POST /api/ai/requests/{id}` `{"answer": "once"\|"always"\|"deny", "password"}` | Answer a request. `always` needs the password |
| `POST /api/ai/changes/{id}` `{"yes": true}` | Approve or deny a change an app asked for. 409 `ai_not_allowed` if the app may no longer do it |
| `POST /api/ai/requests` `{"ids": [1, 2], "answer", "password"}`, `POST /api/ai/changes` `{"ids": [1, 2], "yes": true}` | The same answer to several at once. `done` and `left` say how many took it |
| `POST /api/ai/changes/{id}/undo` | Take an approved merge back. Other changes are undone as jobs |
| `POST /api/ai/hidden` `{"tags": ["Private", "Work"], "scope": "items"\|"name", "password"}` | Hide tags, all or none (`"tag"` for a single one). The password is needed only to go from `items` to `name` |
| `POST /api/ai/hidden/{id}/show` `{"password"}` | Stop hiding it |
| `POST /api/ai/hidden/show` `{"ids": [1, 2], "password"}` | Stop hiding several |
| `POST /mcp` | The MCP address for AI apps. Takes only a connection's key or token, never a session. 404 while AI access is off |
| `GET /.well-known/oauth-protected-resource`, `GET /.well-known/oauth-authorization-server`, `GET /oauth/authorize`, `POST /oauth/token` | Sign-in for apps without a key (OAuth 2.1 with PKCE, no registration). No session needed. 404 while AI access is off or `public_url` isn't https |
| `GET /link` | The web page, for the window an app opens to sign in. The only page without `Cross-Origin-Opener-Policy`, so that the app's own page can tell when the window is back |

## Notifications (Settings > Notifications)

Nothing here returns an address, URL or token. Channels are `email`,
`webhook` and `push`; states are `not_set_up`, `off`, `on` and `needs_test`.

| Call | Does |
|---|---|
| `GET /api/notify` | Each channel's state and last test (time, ok, code); what is waiting now as codes, counts and the message lines; the limits; the last 20 sends and 10 changes |
| `POST /api/notify/{channel}/test` `{}` | Send a test message. Answers `{"ok", "code", "test"}`; `429 too_soon` within 30 seconds of the last test |
| `POST /api/notify/{channel}` `{"on": true}` | Turn on; `409 test_required` without a passed test of the same destination in the last 15 minutes. `{"on": false}` turns off |
| `POST /api/notify/changes/{id}/undo` `{}` | Undo a change; `409 changed_since`, `already_undone` or `test_required` |

Event codes in messages and the webhook body: `job_paused`,
`transfer_paused`, `transfer_check_failed`, `server_down`, `model_ready`,
`model_held`, `autotag_waiting`, `autorules_waiting`, `disk_full`.

## Account (Settings > Security)

These need a signed-in session (an admin key alone is refused) and are never
cached. Every change except a rename needs `password`; a wrong one answers
`403 wrong_password` and counts towards the sign-in lockout (`429
too_many_attempts`). Removing the last passkey while two-factor is off,
or turning two-factor off with no passkeys, answers `409 last_factor`.

| Call | Does |
|---|---|
| `GET /api/auth/security` | Password last changed, two-factor on/off and since when, recovery codes left, passkeys (id, name, added, last used), other sessions (count, last used). No secrets |
| `POST /api/auth/password` `{"current": "…", "new": "…"}` | Change the password; signs out every other session and gives this one a new cookie |
| `POST /api/auth/totp/disable` `{"password": "…", "code": "…"}` | Turn two-factor off; `code` is a current app code or a recovery code |
| `POST /api/auth/recovery-codes` `{"password": "…", "code": "…"}` | Replace the recovery codes; answers the 10 new codes, once |
| `POST /api/auth/passkey/{id}/rename` `{"name": "…"}` | Rename a passkey (1 to 64 characters) |
| `POST /api/auth/passkey/{id}/delete` `{"password": "…"}` | Remove a passkey |
| `POST /api/auth/sessions/revoke` `{"password": "…"}` | Sign out every other session |

Turning two-factor on and adding a passkey use the enrolment calls under
`/api/auth` (`totp/begin`, `totp/enable`, `passkey/register/begin`,
`passkey/register/finish`).
