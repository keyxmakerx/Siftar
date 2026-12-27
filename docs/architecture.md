# Architecture

Siftar is a small controller plus single-purpose workers. Workers never write
to Immich on their own: they return results, and the controller writes,
through every safety rail.

| Part | Job | Network |
|---|---|---|
| Controller | Jobs, rules, plans, the ledger and every safety rail | Internal only (reaches Immich) |
| Tagger | Routes and scores images and video frames, one model in memory at a time | Internal only |
| Transfer | Streams originals between instances and verifies them | Internal only |
| Captioner (optional) | Local vision-language model for descriptions | None |
| Speech (optional, in the worker) | ffmpeg and whisper-cli, fed through pipes only, for speech in videos | None of their own (the worker reads Immich) |
| Model fetcher | Downloads pinned model files to staging and verifies them; looks for new versions of followed models | Hugging Face only |

Everything is Python 3.12, SQLite and the Immich public API, in one image
with the role chosen at start.

## Flow of a job

1. **Inventory** records which assets exist (id, type, `updatedAt`).
2. **Route, score, plan**: models score each asset; scores are stored so a
   rule change re-plans without re-running models.
3. **Dry run**: the plan is reported as counts.
4. **Write** in capped, checkpointed batches. Every change goes to the ledger
   in the same transaction as the step that made it.
5. **Undo** replays the ledger backwards, by job or batch.

## Failure classes

| Class | Example | Response |
|---|---|---|
| Asset | unreadable file, a 404 on that asset, bad model output | Fail that asset only; retry after 5 min, 30 min, 3 h, then park |
| Service | Immich 5xx or 429, timeout, refused connection | Circuit breaker opens after 5 in a row, waits 300 s, probes once |
| Auth | missing, wrong or expired key | Pause the job, waiting for a key |
| Siftar | broken invariant, full disk, a bug | Stop the job, keep its state, alert |

An asset that keeps causing server errors while the server answers a health
probe is treated as a bad asset, not an outage. After 25 of those in a row the
job pauses (`unreadable_items`), and Continue goes on after them.

## Safety rails (defaults)

- Writes: 60 assets a minute, 2,000 per run, then a checkpoint pause; at most
  25 tags per asset.
- Same-tag stop: pause a real run if one tag lands on more than 90% of assets
  after 200, unless the operator said that tag is right on that server. A dry run
  finishes and asks.
- Shift check: pause if a re-plan would change more than 30% of existing tags.
- Kill switch: `SIFTAR_PAUSE=1`, a `PAUSE` file in the data folder, or
  `siftar pause`. Checked before every asset.
- Pinned identity: each instance's server version and key owner are pinned;
  a change pauses the job. A different owner is only ever accepted by saving
  the server again. With the same owner, a new version waits for one press on
  the job. The operator can switch on that a newer patch version (4.0.0 to
  4.0.1) is taken over and recorded without asking; it is off at first. Only
  major versions in `instances.TESTED_MAJORS` count.

- Left alone: every client method that changes an item asks the job's guard
  first (`leave.guard`), and a client without one refuses. Only undo may pass.
  The job pauses if the leave-alone list can't be read.

## Code map

| Module | Role |
|---|---|
| `safelog` | Structured, content-free logs, metrics and reports |
| `failures` | Fault classes, error codes, retry schedule |
| `health` | Circuit breaker and windowed health |
| `rails` | Kill switch, write budget, same-tag stop, shift check |
| `db` | SQLite connection, migrations, backups |
| `ledger` | Change records and their inverses |
| `jobs` | The runner that fences every asset |
| `immich.client` | Minimal Immich API client that drops content at parse time |
| `instances` | Client construction and identity pinning |
| `leave.store`, `leave.guard` | The leave-alone list and people under 18: what they cover, and the check before every write |
| `clear` | The Danger zone: which table a clear empties, and what no clear removes |
| `immich.birthdays` | Whether someone was under 18 when an item was taken; only a yes or no leaves it |
| `inventory` | The first stage of every backfill |
| `tagging.safety` | The fixed minor-safety filter |
| `tagging.vocab`, `tagging.plan` | The operator's mapping, and scores to tag paths |
| `tagging.registry`, `tagging.writer` | Tag ids, and diffing a plan against the ledger |
| `tagging.job`, `tagging.undo` | The tag job (dry run, shift check, rails) and undo |
| `scoring.imaging`, `scoring.labels` | Safe in-memory decoding, input tensors, labels files |
| `scoring.scorer`, `scoring.job` | Run a tagging model; the score job |
| `scoring.video` | Frames from videos with ffmpeg, frame agreement |
| `scoring.selftest` | A model's self-test before it can be switched on |
| `rules.model`, `rules.job` | The operator's rules, and applying them (albums, fields, holds) |
| `check` | The accuracy check: sampling, the safety gate, pictures in a RAM disk, answers and figures |
| `photos` | The Photos page: what it sorts by (`index`), its pictures (`pics`), its thread in the worker (`keeper`), what it lists (`view`), the jobs that correct tags (`fix`) and what those corrections hold every later run to (`marks`) |
| `learned` | Your own tags: examples, the classifier, versions, yes or no answers (`answers`, `ask`), and piles of photos without tags (`group`, `find`, `piles`) |
| `dupvideo` | Duplicate videos Immich misses: fingerprints of movement (`prints`), comparing them (`compare`), the search job, and what the operator said, which `rules.job` goes by (`store`) |
| `undo` | Undo for tag and rules jobs |
| `api.app`, `api.views` | Control API for the web page (counts and ids only; `api.check_routes` and `api.learned_routes` serve the pictures you answer about) |
| `worker` | Runs jobs the API queued; when idle, tends model updates and checks switched-on servers for new uploads |
| `testing.mock_immich` | In-memory Immich with fault injection and a privacy canary |
