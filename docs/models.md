# Models

Siftar runs models locally. Each model is described by a small manifest file
that pins it to one commit of a Hugging Face repository and lists every file
with its SHA-256. Only ONNX and GGUF weights are accepted: pickle-based
formats (`.bin`, `.pt`, `.pth`, `.ckpt`, `.pkl` and similar) are refused
before any download, because loading them can run code.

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

`[models] update_policy` decides what happens when a new version is out:
`off` (only when you ask), `notify` (fetch and test, then ask before switching;
the default) or `auto` (switch when tag agreement and the safety checks pass).

## Manifest reference

```toml
name = "example-tagger"            # lowercase slug, used in logs
version = "1.0.0"
task = "tag"                       # route, tag, detect, ocr, caption, speech
format = "onnx"                    # onnx or gguf
output = "multilabel"              # multilabel, detections, text, embedding
license = "apache-2.0"

[source]
repo = "example-org/example-tagger"
revision = "<40-character commit id>"

[[files]]
path = "model.onnx"
role = "model"                     # model, weights, projector, labels, config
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

# How the labels file is read.
[labels]
name = "name"                      # column (csv) or key (json) with the label
category = "category"              # optional: column with the label's category
category_names = { "0" = "general", "4" = "character" }
```

## Scoring

`siftar score --instance main --model <name>` fetches each photo's preview
from Immich, decodes it in memory, scores it with the model's active version
and stores the scores in the local database. It writes nothing to Immich and
never saves the picture. Photos already scored by that version are skipped,
so it can be stopped and resumed. Then `siftar tag plan` and `siftar tag
apply` turn the scores into tags (see [tagging.md](tagging.md)).

### Videos

A video is scored from a few frames. Its playback version is streamed into
a private temporary folder (`[video] tmp_dir`; the example compose file uses
a RAM disk), ffmpeg reads `frames` evenly spaced frames into memory, and the
file is deleted at once. A label counts only if at least `min_agree` frames
show it, so one odd frame can't tag a whole video. Labels on the
minor-safety list are the exception: one frame is enough to skip the video.
Videos over `max_bytes` or `max_duration_s` are skipped and counted. Without
ffmpeg, Immich's own preview frame is used instead.

The backend is `[accel] backend`; with `auto`, the pick saved by
`siftar accel bench --save` is used, otherwise the CPU.
