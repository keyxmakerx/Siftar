# Speech in videos

Siftar can write down what is said in each video into its Immich description,
so Immich's search finds videos by what people say in them. It is **off by
default**, and it runs at night: listening to a video takes a lot of CPU.

It uses [whisper.cpp](https://github.com/ggml-org/whisper.cpp), which is built
into every Siftar image from one pinned upstream commit, and runs in the
worker. The model is the catalogue's **Speech listener** (`whisper-base`, about
150 MB, MIT licence). It understands many languages.

## Switching it on

1. **Models > Add from catalogue > Speech listener**. The fetcher downloads
   and checks it, and you switch it on in the models list.
2. **Models > Speech in videos**: switch on **Write down speech in videos**,
   then **Dry run**. A dry run listens to 10 videos, at any time of day, and
   counts what would change. **Write for real** on its page then waits for the
   night window.
3. To keep listening to new videos, switch on **Every night**. Each night
   Siftar carries on where it stopped. It needs a passed dry run of the same
   model and settings (from the last 30 days).

From the command line:

```sh
siftar speech on
siftar speech plan --instance main     # dry run, any time: counts only
siftar speech apply --instance main    # waits for the night window
siftar speech nightly on
siftar speech undo <job> --instance main --live
siftar speech status
```

## How a video is listened to

For each video, the worker reads Immich's playback version and streams it
straight into ffmpeg's input. ffmpeg keeps only the sound (mono, 16 kHz) of
the first `max_seconds` (600) seconds, and hands it back through a pipe. The
sound goes to whisper-cli the same way, and the words come back the same way.
**Nothing is written to disk**, not even to a RAM disk.

- At most `max_bytes` (2 GB) of each video is read; a bigger one is counted
  and left out.
- ffmpeg and whisper-cli each get `timeout_s` (30 minutes). Past that, the
  program and everything it started are stopped, and the video is counted.
- Neither program gets the asset id, the server's address or a key on its
  command line, and both start with an empty environment. ffmpeg may only
  read its input pipe.
- Videos with no sound track, or too quiet to hold speech (`min_loudness`),
  are counted and left alone.
- Some videos keep their index at the end of the file, which ffmpeg can't
  always read from a stream. Those count as "no sound we could read".

## The night window

`[speech] window = "01:00-06:00"`, local time, with its own `timezone`, the
same way as [describing pictures](captions.md#the-night-window). A run still
going when the night ends pauses, and goes on the next night.

## What goes in the description

The same rules as [text in pictures](text.md): one block at the end, marked
`[Siftar: speech]`, one line per stretch of speech. What you wrote is never
changed, a block you edit is left alone from then on, the description is read
again just before each write, and undo takes Siftar's blocks back out. Each
video's words are capped at `max_chars` (2,000) characters.

## Child safety

Before anything is written, every transcript is screened by the same
child-safety filter as tags and text, with no setting. A video whose words
mention children or an age under 18 gets nothing from Siftar: its Siftar tags and
blocks come off, it is held so nothing is added later, and only a count is
kept. Videos already held are never downloaded.

## Videos only

Pictures are skipped (and counted).

## Privacy

Transcripts are library content. Each is held in memory for one video and
goes straight into Immich. They are never written to Siftar's database, logs,
reports, metrics or the web page. ffmpeg's and whisper-cli's own messages go
to `/dev/null`; only their exit codes are logged.

## Settings

See `[speech]` in `config/siftar.example.toml`: the model, the language
(`auto` or a code such as `en`), the night window and time zone, the dry
run's sample and age, how much of each video is read and listened to, the
quiet threshold, the time limit and the number of CPU threads.
