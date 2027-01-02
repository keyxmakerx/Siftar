# Models

Siftar runs models locally. Each model is described by a small manifest file
that pins it to one commit of a Hugging Face repository and lists every file
with its SHA-256. Only ONNX and GGUF weights are accepted, plus whisper.cpp's
ggml format for speech models only: pickle-based formats (`.pt`, `.pth`,
`.ckpt`, `.pkl` and similar) are refused before any download, because loading
them can run code. A `.bin` file is allowed only as a speech model's one
ggml file, and only if it starts with ggml's own magic bytes (not a pickle).

## Starter catalogue

Siftar ships a few ready-to-use models. Only their manifests are in the
repository (`src/siftar/models/catalogue_manifests/`), each pinned to one
commit with a SHA-256 for every file; the files themselves come from Hugging
Face and are checked against those fingerprints like any other model.

| Name | What it does | For styles | Licence | Upstream |
|---|---|---|---|---|
| `vit-photo-tagger` | Everyday things, animals and places in photos (1,000 ImageNet classes) | photo | Apache-2.0 | google/vit-base-patch16-224, ONNX export by Xenova |
| `wd-vit-tagger` | Booru-style tags for drawings, illustrations and 3D renders (WD ViT v3) | drawing, 3d | Apache-2.0 | SmilingWolf/wd-vit-tagger-v3 |
| `wd-eva02-tagger` | The same labels as `wd-vit-tagger`, larger and more accurate but slower, about 2 s a picture on 4 CPU cores (WD EVA02 Large v3) | drawing, 3d | Apache-2.0 | SmilingWolf/wd-eva02-large-tagger-v3 |
| `paddle-ocr-en` | Reads printed text in pictures into the description, see [text.md](text.md) | text | Apache-2.0 | PaddleOCR PP-OCRv3 detector + PP-OCRv5 English recogniser, ONNX export by monkt/paddleocr-onnx |
| `whisper-base` | Writes down what is said in videos (many languages), overnight, see [speech.md](speech.md) | videos | MIT | OpenAI Whisper base, ggml conversion by the whisper.cpp project |
| `nudenet-320n` | Finds and counts body regions in pictures, for adult libraries, see [Detectors](#detectors). Its tags need a model with the child-safety labels switched on as well | photo, 3d | AGPL-3.0 (model card: Apache-2.0; the file's metadata: Ultralytics AGPL-3.0 for the YOLOv8 base) | NudeNet 320n, ONNX by deepghs/nudenet_onnx |
| `yamnet-sounds` | Hears everyday sounds in videos (521 AudioSet sounds such as music, speech, dogs, rain), see [Sounds](#sounds). Videos only | videos | Apache-2.0 | Google YAMNet, ONNX export by zeropointnine/yamnet-onnx |
| `smolvlm2-2b` | Writes a short description of each picture, overnight in the captioner service, see [captions.md](captions.md) | all | Apache-2.0 | HuggingFaceTB/SmolVLM2-2.2B-Instruct, GGUF (Q4_K_M + Q8_0 projector) by ggml-org |
| `joycaption` | A captioning model made for every kind of picture, that gives a second opinion on your tags one at a time, see [judge.md](judge.md). 9 GB, and needs about 12 GB of memory. Built with Llama | all | Llama-3.1 (Llama 3.1 Community License, with an acceptable use policy) | JoyCaption Beta One by fancyfeast, GGUF (Q8_0) by filvyb/llama-joycaption-beta-one-hf-llava-GGUF |
| `qwen4-35b` | A large, slow picture model that gives a second opinion on your tags, in the captioner service, see [judge.md](judge.md). 37 GB, and needs about 30 GB of memory | all | Apache-2.0 | OpenUncensored/Qwen4-35B-A3B-Uncensored-GGUF (Q4_K_M + BF16 projector) |

On the web page, **Models > Add models** asks the fetcher to add and
download one. The worker then tests it, and it waits on the Models page until
you **Switch on**, with a dry run first and **Switch back** to undo, like any
new model. From the command line:

```sh
siftar models catalogue                     # what is in it, and what you added
siftar models catalogue add wd-vit-tagger   # add its manifest (no network)
siftar models fetch wd-vit-tagger@3.0.0     # fetcher: download and verify
```

A model's labels only become tags through your own mapping file.
`config/mapping.example.toml` has a few safe-for-work rules for each
catalogue model to start from.

## Adding a model

```sh
siftar models add my-model.toml        # validate and add the manifest
siftar models lock my-model@1.0.0      # fill in hashes from the pinned commit (network)
siftar models fetch my-model@1.0.0     # download, verify, promote (network)
siftar models sync                     # re-verify and record it as verified
siftar models list
```

`lock` takes each large file's SHA-256 from Hugging Face's listing at the
pinned commit, and checks each small file against its git blob id from the
same listing. A hash already written in the manifest must agree.

`fetch` streams each file into `staging/`, hashing as it goes, and refuses a
file that is larger than pinned or whose hash differs. Only when every file
matches does the set move into `store/`, read-only. Every request and every
redirect must be HTTPS to a Hugging Face host.

## Who can reach the internet

Only the fetcher. In the example `compose.yaml` it runs on its own network,
on demand, with the models folder and the config file mounted and nothing
else: no database, no Immich key, no library. The controller and workers
mount the models folder read-only on an internal network with no route out.

## Status

A model version moves through `staged → verified → tested → active`. A version
that fails its self-test is `held`. Activating a version retires the previous
one, which stays on disk, so `siftar models rollback <name>` is instant.

## Self-test

`siftar models test name@version` must pass before a version can be switched
on. It checks every file's fingerprint again, loads the model, and runs it on
generated pictures (flat colours, a gradient, noise, very tall and very wide
shapes): one score per label, all between 0 and 1, the same answer twice.

You can add your own test pictures with `--images <folder>`. Use public,
safe-for-work pictures only, never pictures from your library. Put an
`expect.toml` next to them that lists labels each picture should get:

```toml
threshold = 0.35        # a label counts as found at this score
min_hit_ratio = 0.8     # share of expected labels that must be found
"beach.jpg" = ["beach", "sky"]
"dog.png" = ["dog"]
```

The result is counts only. A pass marks the version `tested`; a fail holds it.

## Updates

A manifest can follow a branch of its Hugging Face repository:

```toml
[source]
repo = "example-org/example-tagger"
revision = "<40-character commit id>"
# kind = "converted"               # made by the converter; then also:
# path = "models/x.safetensors"    # the source file it was made from
# sha256 = "<the source file's SHA-256>"
track = "main"                     # look for newer commits here
```

The fetcher (`siftar models watch` in the example compose file) asks
Hugging Face where that branch points once every `check_every_h` hours, and
when you press **Check for updates** on the web page. If it points at a newer
commit, the fetcher writes a new manifest for it (same files and settings,
version `<version>+<first 8 characters of the commit>`), takes every file's
fingerprint from the listing at that commit, and downloads and verifies the
files like any other version. A file missing at the new commit, a fingerprint
that doesn't match, or too little disk space stops it; nothing half-done
reaches the store. `siftar models check` does one round by hand.

The worker then records the new version, runs its self-test, and runs it and
the version in use on the same pictures: the generated ones, plus your own
public test pictures if `[models] test_images` points at a folder with an
`expect.toml` (see above). The new version is **ready** only if

- its self-test passed,
- of all labels either version found, at least `agreement_threshold` (95% by
  default) were found by both, and
- every label of the version in use that is on the minor-safety list still
  exists, so the safety filter keeps working.

Otherwise it is held, with the counts that failed. Results are counts only.

`[models] update_policy` decides what happens next: `notify` (the default)
shows the ready version on the web page's Models screen and waits for you;
`auto` switches when it is ready; `off` only checks when you ask.

Switching works like every other change Siftar makes:

1. **Dry run first.** "Switch…" shows what would change: the agreement, the
   label counts, and how many photos will be scored again with the new
   version the next time scoring runs. Nothing changes in Immich until you tag.
2. **Safety rails.** A switch is refused while Siftar is paused or while a
   scoring or tagging job is running, and if the model was switched since the
   dry run.
3. **Ledger and undo.** The switch is written to the ledger and shows in
   History. The old version stays on disk, so "Switch back" is instant.
   "Keep current" sets a ready version aside; "Test again" brings it back.

**Switch off** under **Models > Your models** turns a model off, with the same dry run,
rails and undo. The version stays downloaded and tested. Its scores make no
more tags, but the child-safety filter still reads them: an item the model had
stopped stays stopped. While no version of a model is in use, or the one in use
hasn't looked at an item yet, a flag from any of its versions counts; once the
version in use has looked, its own answer does. If it is the last model with the child-safety labels,
the page says so first: new pictures won't be checked by it, and your own tags
and detector tags wait until one is on again.

**Delete** in the same list removes a version's files. The dry run says how much
disk space that frees and whether the model can be added again from the page;
then, unless Siftar is paused or a running job may be using the model, it is
switched off if it was on, and the web page leaves a note for the fetcher, the only
service that may write the models folder. The fetcher removes the files, the
manifest and the receipt. A deletion is in History but can't be undone.

The scores stay in the database on purpose: an item the model had stopped for
child safety stays stopped, and a model you add again doesn't look at everything
twice. Tags already in Immich are not touched until the next tag run, which treats
the model as switched off. Siftar doesn't download a deleted version of a followed
model again by itself (`removed.json` in the models folder holds which); a newer
one it does, as long as another version of that model is still there.

From the command line:

```sh
siftar models check                    # fetcher: look for new versions now
siftar models tend                     # worker: record and test what was fetched
siftar models updates                  # what is ready, as counts
siftar models switch name@version      # dry run
siftar models switch name@version --live
siftar models undo-switch <job> --live # switch back
siftar models keep name@version        # keep the current version
```

In the example compose file the web service mounts `./models/requests` so it
can leave a "check now" or "add" note for the fetcher. The fetcher writes how
each catalogue download is going (codes only) to
`./models/requests/catalogue-status.json`, so the page shows it at once. Create that folder owned by
the user Siftar runs as (1000 by default) before the first start.

## Converted models (Hydra)

Some taggers are published only as safetensors, a plain tensor format that
can't run code but that Siftar's runtime can't load either. Siftar converts
those to ONNX **once, on your machine**, in a separate converter image that
has no network. Torch is only in that image, never in the runtime images.
The repository ships a pinned recipe for each one (`src/siftar/convert/recipes/`).

| Recipe | Model | Labels | Licence | Upstream |
|---|---|---|---|---|
| `hydra-3.5` | `hydra@3.5.0`: SigLIP2 so400m NaFlex tagger | about 8,900, read from the model file | Apache-2.0 | RedRocket/Hydra (commit cfa9b0a1, `models/hydra-3.5.safetensors`) |

### From the Models page

Press **Add** next to the model under **Models > Add models**. The page shows
what will happen first; then three steps run, each in its own sandbox:

1. **Fetcher** (network): checks there is room, downloads the pinned file and
   checks its size and SHA-256.
2. **Converter** (no network, models folder read-only): checks there is
   enough free memory, rebuilds the network with Siftar's own code, exports
   ONNX and compares the two. It runs as a small idle service that waits for
   a note from the fetcher (the web page itself can never start containers:
   that would need Docker's control socket, which is root on the server).
   Each conversion runs in a child process, so torch is loaded only while it
   works and an out-of-memory kill stops the conversion, not the service.
3. **Fetcher** (no network for this): stores the converted files, checks
   them again and removes the download and the work files. The worker then
   tests the new model as it does any download.

The page shows each step and, if one stops, why, as a sentence: not enough
disk or free memory, the converter's memory limit is too low, the converter
isn't running, the download or a check failed, or the converter restarted
part-way. Nothing is retried on its own; press **Try again**. **Cancel** stops
it at any step and removes what it had made. The model store is only touched
in the last step, after every check has passed.

The converter service and its `convert-work` volume are in the example
`compose.yaml`. If you set Siftar up before 0.1.0-beta.5, copy both (and the
volume line in the fetcher) into your compose file and run
`docker compose up -d`.

### By hand

The same three steps from a shell:

```sh
# 1. Fetcher (network): download the pinned file, check size and SHA-256.
docker compose run --rm fetcher models fetch-source hydra-3.5
# 2. Converter (no network, read-only source): rebuild the network with
#    Siftar's own code, export ONNX, compare the two, write labels + manifest.
docker compose run --rm converter convert hydra-3.5
# 3. Import: verify the files and store them. This runs in the fetcher,
#    the only service that may write the model store (it uses no network
#    for this). Then test it in the worker's sandbox.
docker compose run --rm fetcher models import /work/out/hydra-3.5.0
docker compose run --rm siftar models test hydra@3.5.0
```

Then switch it on from the Models page (dry run first) like any other model,
and map the labels you want in your own mapping file.

- **No code from the model's repository is run.** The converter rebuilds the
  network from the published architecture. Before it writes anything, it
  checks that the export gives the same scores as its torch network, and
  then checks them against reference scores from the publisher's own code,
  which are stored in the recipe by label number only. If either check
  misses, nothing is written. For Hydra 3.5, the published code and
  Siftar's network differ by at most 0.000002 in logit.
- **Pictures go in as patches.** A NaFlex model keeps each picture's shape:
  Siftar cuts it into 16 x 16 patches, at most 1,024 of them, resized in
  linear light as the model was trained (`resize = "naflex"` in the
  manifest reference below).
- **Labels stay on your machine.** The labels file is written from the model
  file into the converter's work volume and then the model store. It is never in the repository, the logs or
  the web page. Hydra's labels include some on the minor-safety list, so
  Hydra runs on every item, whatever styles are set.
- **Converted manifests** have `[source] kind = "converted"`. `fetch`,
  `lock` and update checks skip them: there's nothing to download, and a
  new version needs a new recipe.
- **Resources.** The conversion takes about 2 minutes and needs about 10 GB
  of RAM while it runs. The result is about 2.1 GB on disk. Scoring needs
  about 3 GB of RAM. In a 4-core cloud sandbox, Hydra took about 4.7 seconds
  per picture on the CPU (median of 12 generated and public pictures, worst
  8 seconds), roughly twice as long as `wd-eva02-tagger`. The GPU images
  (`vulkan`, `rocm`) should help a lot on a supported GPU (not measured
  here); see [hardware.md](hardware.md).

The converter image is `ghcr.io/keyxmakerx/siftar:converter`. Its torch is
the CPU build, pinned with hashes in `requirements/converter.lock`.

### Immich smart search with SigLIP2

Style sorting and learned tags use Immich's own CLIP model. If you have
the memory for it, Immich's `ViT-SO400M-16-SigLIP2-384__webli` (Immich
**Administration > Settings > Machine Learning > Smart Search**) tells
styles apart better than the default. This is an Immich setting, not a
Siftar one: Immich then embeds your library again once. Set `[routing]
clip_model` to the same name. Siftar notices the change, sorts styles again,
and drops its kept embeddings for learned tags, which you then train again.

## Manifest reference

```toml
name = "example-tagger"            # lowercase slug, used in logs
version = "1.0.0"
task = "tag"                       # route, tag, detect, ocr, caption, speech
format = "onnx"                    # onnx or gguf
output = "multilabel"              # multilabel, detections, text, embedding
license = "apache-2.0"
styles = ["photo"]                 # optional: photo, drawing, 3d, text (see tagging.md)

[source]
repo = "example-org/example-tagger"
revision = "<40-character commit id>"
# kind = "converted"               # made by the converter; then also:
# path = "models/x.safetensors"    # the source file it was made from
# sha256 = "<the source file's SHA-256>"

[[files]]
path = "model.onnx"
role = "model"                     # model, weights, projector, labels, config, detector
sha256 = "<filled in by lock>"
bytes = 0                          # filled in by lock

[[files]]
path = "labels.csv"
role = "labels"                    # one label per model output, in order

# Image taggers: how a picture becomes the model's input.
[input]
size = 448                         # square side in pixels
layout = "nhwc"                    # nhwc or nchw
channels = "rgb"                   # rgb or bgr
scale = 1.0                        # pixel values 0..255 are multiplied by this
mean = [0.0, 0.0, 0.0]
std = [1.0, 1.0, 1.0]
resize = "pad"                     # pad (keep shape, pad to square), squash or crop
pad = [255, 255, 255]
activation = "none"                # none, sigmoid or softmax
# Patch-based (NaFlex) models instead: resize = "naflex" keeps the picture's
# shape and gives the model [1, rows, cols, patch * patch * 3]; size, layout
# and pad are then not used.
# resize = "naflex"
# patch = 16                       # patch side in pixels
# max_patches = 1024               # the picture is scaled down to fit
# linear_resize = true             # resize in linear light

# How the labels file is read. A json labels file may also be a Hugging Face
# config.json with an "id2label" table.
[labels]
name = "name"                      # column (csv) or key (json) with the label
category = "category"              # optional: column with the label's category
category_names = { "0" = "general", "4" = "character" }
# metadata_key = "names"           # ONNX only, no labels file: read the class
                                   # names from the model file's own metadata

# Sound models (task = "sound", output = "multilabel") only, instead of [input].
# [audio]
# rate = 16000                     # samples a second the model hears (mono)

# Detectors (task = "detect", output = "detections") only.
[detect]
decode = "yolov8"                  # rows of cx, cy, w, h then one score per class
conf_min = 0.25                    # boxes below this are ignored
iou = 0.45                         # overlap at which the weaker box is a duplicate
max_boxes = 100
large_share = 0.15                 # share of the picture a box needs for ":large"
```

## Detectors

A detector finds boxes in a picture, each with a class and a confidence.
Siftar never stores, logs or shows a box. Each picture's boxes become three
scores per class, and the boxes are dropped straight away:

| Label | Score |
|---|---|
| `<class>` | the best confidence of any box of that class |
| `<class>:count>=2` | the second best, so it is high only with two or more boxes |
| `<class>:large` | the best among boxes covering at least `large_share` of the picture |

These labels go through the same mapping, thresholds, minor-safety check and
video frame rules as any tagger's labels. The class names come from the
model's own files, which are pinned by fingerprint. Names read from a model
file's metadata are checked as untrusted text: at most 1,000 of them, plain
characters only, no `:` and no duplicates.

**A detector's tags need a model with the child-safety labels.** Siftar
plans a detector's tags on an item only after every active model with labels
on the minor-safety list has scored it. With no such model in the mapping,
no detector tag is planned anywhere (the dry run counts them as
`detector_held_for_safety`). A detector never counts as that model, even one
whose own classes are on the list. Switch on the drawing and 3D tagger from
the catalogue, or another model with those labels, and use it in your mapping.

Only ready ONNX detectors are accepted. A model published only as a `.pt`
(PyTorch pickle) file is refused, because loading one can run code.

## Sounds

A sound model (manifest `task = "sound"`) hears a video's sound instead of
looking at its frames. Its labels are scored like any tagger's, stored with
the other scores, and become tags only through your mapping, with the same
dry run, safety rails and undo. It hears videos only; pictures are counted
and left out. The catalogue's `yamnet-sounds` knows 521 everyday sounds from
Google's AudioSet list; its labels file comes with the model.

The playback video is streamed from Immich into ffmpeg's input, as for
speech: nothing is written to disk, ffmpeg reads only from its pipe, runs in
its own process group and is stopped after `[sound] timeout_s`. The first
`max_seconds` of sound are heard. A video with no sound track counts as done
with nothing heard; an error while downloading is retried later.

The sound is cut into windows of `window_s` seconds (10 by default). A
label's score in a window is the average over that window, and a sound
counts for the video only if it is there in at least `min_windows` windows
(2 by default), so one cough doesn't tag a whole video.

**A video where something sounds like a child gets no tags, on purpose.**
Sound labels on the minor-safety list (AudioSet has several, such as child
speech and a baby crying) take the single highest score anywhere in the
sound, and if that reaches the safety line, Siftar adds no tags from any
model to that video and takes its own off again, like a picture hit. This is
fixed and has no setting. Because of these labels, a sound model hears every
video. It never counts as the model with the child-safety labels that
detector and learned tags wait for: that has to be a picture model, and on a
video the sound model has to have heard it as well.

```toml
[sound]
max_seconds = 600   # of each video's sound
window_s = 10
min_windows = 2
timeout_s = 600     # for ffmpeg, per video
```

On a 4-core CPU, `yamnet-sounds` hears ten minutes of sound in about half a
second; reading the video takes longer than listening to it.

## Scoring

`siftar score --instance main --model <name>` fetches each photo's preview
from Immich, decodes it in memory, scores it with the model's active version
and stores the scores in the local database. It writes nothing to Immich and
never saves the picture. Photos already scored by that version are skipped,
so it can be stopped and resumed. Then `siftar tag plan` and `siftar tag
apply` turn the scores into tags (see [tagging.md](tagging.md)).

### Videos

A video is scored from several frames. Its playback version is streamed into
a private temporary folder (`[video] tmp_dir`; the example compose file uses
a RAM disk), ffmpeg reads the frames into memory, and the file is deleted at
once. Videos over `max_bytes` or `max_duration_s` are skipped and counted
before any frame is read. Without ffmpeg, Immich's own preview frame is used
instead.

- **How many frames.** Longer videos get more: `frames_per_minute` (2), never
  fewer than `frames` (6) and never more than `max_frames` (24, at most 64).
- **Which frames.** With `scene_cuts` on (the default), one quick pass over
  small copies of the frames finds where the shots change, and frames are
  taken from inside each shot, so a short scene between two evenly spaced
  frames isn't missed. Videos longer than `scene_all_frames_up_to_s` (15
  minutes) look at key frames only, which is quicker but can miss a cut. If
  the pass fails or takes longer than `scene_timeout_s`, frames are evenly
  spaced, as before (counted as `videos_frames_fell_back`).
- **Agreement.** A label counts only if at least `min_agree` frames show it,
  so one odd frame can't tag a whole video. Labels on the minor-safety list
  are the exception: their highest frame counts, never an average, so one
  frame is enough to skip the video.
- **Share.** Each label's frame scores are kept too, so the mapping and the
  rules can ask in how much of the video a tag shows: `min_share` in the
  mapping (see [tagging.md](tagging.md#how-much-of-a-video)) and `share` in
  a rule (see [rules.md](rules.md#how-much-of-a-video)).

**After upgrading.** Videos scored before this version have no frame scores.
The next score job of each model scores them once more, under the usual
limits; it writes nothing to Immich. Tag new uploads doesn't redo them, so it
never re-plans the whole library. New scores only reach Immich through a tag
run you start, and its dry run shows the counts first.

The backend is `[accel] backend`; with `auto`, the pick saved by
`siftar accel bench --save` is used, otherwise the CPU.
