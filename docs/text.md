# Text in pictures

Siftar can read the printed text in pictures (signs, screenshots, posters,
memes) and put it in each picture's Immich description, so Immich's search
finds it. It is **off by default**.

Newer Immich versions can search text in pictures themselves. Siftar checks
each server the first time it reads and says so on the Models page. Siftar's
text is extra: it shows in the picture's description, and it goes with the
picture when you copy or move it to another server.

## Switching it on

1. **Models > Add models > Text reader** (`paddle-ocr-en`, about
   10 MB, Apache-2.0). The fetcher downloads and checks it, the worker tests
   it on generated pictures, and you switch it on in the models list.
2. **Models > Text, speech and more**: switch on **Read text in pictures**.
3. **Dry run**. It reads a sample of pictures (300 by default) and counts what
   would change. Then **Write for real** on the dry run's page reads them all.

From the command line:

```sh
siftar ocr on
siftar ocr plan --instance main      # dry run: a sample, counts only
siftar ocr apply --instance main     # needs a recent dry run of the same model and settings
siftar ocr undo <job> --instance main --live
siftar ocr status
```

Only pictures that style routing sorted into **Text** are read, unless routing
is off or `[ocr] all_images = true`. So sort by style first (Models > Text, speech and more).
Videos are not read.

## What goes in the description

Siftar adds one block at the end, after a blank line:

```text
Your own words stay exactly as they were.

[Siftar: text in picture]
OPEN
Daily 9-5
[/Siftar]
```

The rules:

- **What you wrote is never changed.** Siftar only adds, replaces or removes
  its own block.
- **A block you touch is yours.** Siftar keeps a fingerprint of the block it
  wrote (an HMAC, never the text). If you edit or delete the block, or type
  something that looks like one, Siftar leaves that picture's description
  alone from then on.
- **Read twice, write once.** The description is read again just before each
  write. If it changed while the model was reading, the picture is skipped.
- **A new model version** replaces Siftar's own block; a picture where it
  finds no text loses Siftar's block.
- **Undo** (History, or `siftar ocr undo`) takes Siftar's blocks back out,
  leaving every description as you had it. A block you changed since is left
  alone. Text Siftar replaced or removed can't come back, because it was
  never kept; run the earlier model again to read it again.

## Child safety

The child-safety filter screens the text before anything is written, also any
part too long to write, with the same word list it uses for model labels, and
there is no setting for it. It also looks for written ages from 0 to 17, in
digits or words, such as "15 years old" or "aged fifteen". A picture whose text
names a child or gives such an age, or whose model scores trip the filter, is
treated as a hit: Siftar's block and Siftar's tags come off it, it is held so
nothing from Siftar goes on it later, and only a count is kept. The filter errs
towards skipping, so ordinary words such as "kid" or "son" in a sign also mean
that picture gets nothing, and so does "a 12 year old whisky".

Text the reader isn't sure of, and lines after the first 60 in a picture, are
left out before this check and are never written.

## Privacy

The text is library content. It is held in memory only while one picture is
read, then goes straight into Immich. It is never written to Siftar's
database, logs, reports, metrics or the web page; those hold counts (pictures
read, blocks added, and length buckets) only.

## Settings

See `[ocr]` in `config/siftar.example.toml`: the model, which styles are
read, the dry run's sample size and age, and the most characters per picture.
Rails as for tags: the write rate and the per-run cap from `[rails]`, the kill
switch, the circuit breaker, and a runaway-text check that pauses a run when
the same text would go on more than `same_tag_ratio` of pictures.
