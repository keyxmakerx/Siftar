# Control API and worker

The web page talks to a small control API, `siftar api`. Jobs it queues are
run by `siftar worker`. In the example compose file, `web` runs the API and
`siftar` runs the worker. The web page itself is described in [web.md](web.md).

## Access

- It listens on `127.0.0.1:8780` by default (`[api] host`, `port`). Put a
  reverse proxy with single sign-on in front of it if you need it elsewhere.
- Every `/api` call needs `Authorization: Bearer <admin key>`. The key is the
  file `[api] admin_key_file` (default `admin.key`) in the secrets folder,
  at least 16 characters, mode 0600.
- No CORS headers are sent, so other websites can't read its answers.
- The API reads only Siftar's database and config. It never talks to Immich,
  so nothing from your library can reach an answer. Tag and album names show
  up only in `/api/rules`, which returns the rules you wrote.

## Reads

| Path | What |
|---|---|
| `GET /api/status` | Paused or not, write caps, instances, job counts by state, what waits for you, totals |
| `GET /api/jobs?page=N` | Jobs, newest first, with their counts |
| `GET /api/jobs/{id}` | One job |
| `GET /api/jobs/{id}/plan` | A dry run's counts, its safety checks, and whether it can be written |
| `GET /api/history?page=N&undone=0\|1` | Ledger batches: counts per kind of change, and how many were undone |
| `GET /api/models` | Models, versions, status, self-test counts, backend in use |
| `GET /api/rules` | Your rules, as written, the file's version, tag paths from your mapping, and recent saves |

## Actions

Every action is recorded in the audit table. Jobs are queued, never run by
the API itself, and always start as dry runs.

| Path | What |
|---|---|
| `POST /api/jobs` `{"kind": "inventory"\|"tag"\|"rules"\|"score", "instance": "main", "model": "..."}` | Queue a dry run |
| `POST /api/jobs/{id}/write` | Queue the live run of a finished dry run |
| `POST /api/jobs/{id}/undo` `{"live": false}` | Queue an undo of a live job (dry run unless `live`) |
| `POST /api/jobs/{id}/continue` `{"confirm": false}` | Continue a paused job; `confirm` accepts a large-change or shift pause |
| `POST /api/jobs/{id}/stop` | Stop a queued or paused job |
| `POST /api/pause`, `POST /api/resume` | Pause everything, and resume |
| `POST /api/rules/check` `{"rules": [...]}` | Check rules without saving: problem codes per rule and counts of what would change |
| `POST /api/rules` `{"base": "<version>", "rules": [...], "instance": "main"}` | Save the rules file (backup first), then queue a dry run |
| `POST /api/rules/saves/{id}/undo` | Put back the file a save replaced, if the file is still the one it wrote |

If the mapping or rules file changed between a dry run and its live run, the
worker doesn't run it: the job pauses with `rules_changed`, and you start a
new dry run.

Errors are `{"error": "<code>"}`; a bad request body also lists the field
names that are wrong, never their values. A rules save that fails its checks
answers `{"error": "rule_invalid", "problems": [{"rule": 2, "code":
"needs_action", "field": "then"}]}`: rule numbers and fixed codes only.
