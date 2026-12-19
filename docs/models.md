# Models

Sifter runs models locally. Each model is described by a small manifest file
that pins it to one commit of a Hugging Face repository and lists every file
with its SHA-256. Only ONNX and GGUF weights are accepted: pickle-based
formats (`.bin`, `.pt`, `.pth`, `.ckpt`, `.pkl` and similar) are refused
before any download, because loading them can run code.

## Adding a model

```sh
sifter models add my-model.toml        # validate and add the manifest
sifter models lock my-model@1.0.0      # fill in hashes from the pinned commit (network)
sifter models fetch my-model@1.0.0     # download, verify, promote (network)
sifter models sync                     # re-verify and record it as verified
sifter models list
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
one, which stays on disk, so `sifter models rollback <name>` is instant.

The self-test on public images arrives with the inference backends.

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
```
