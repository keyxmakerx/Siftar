"""Score the sound of a video with a sound model (manifest task "sound").

The playback video is streamed from Immich into ffmpeg's stdin, exactly as
for speech (speech/audio.py): its own process group, killed past a time limit
or an output cap, a bare environment, pipes only, no key or address on the
command line. The sound comes back as 16-bit mono WAV in memory and is never
written to disk.

The model (YAMNet in the catalogue) gives one row of label scores per short
patch (about a second). Siftar turns those into one score per label:

* the sound is cut into windows of ``window_s`` seconds, and a window's score
  for a label is the mean over its patches;
* a label's video score is the ``min_windows``-th highest window score, so a
  sound has to be there in that many windows to count (like ``min_agree`` for
  frames);
* labels on the minor-safety list take the highest score of any single patch
  anywhere in the sound instead, so the safety check errs towards skipping.
  Such a model runs on every video. Not configurable.

Scores leave this module as numbers per label, like any tagger's, and go
through the same mapping, safety filter and tag job. A video with no sound
track gets no scores and counts as done.
"""

from __future__ import annotations

import time
from typing import Any

from ..accel import Backend
from ..accel.onnx import open_session
from ..failures import AssetFault, ErrorCode
from ..models.manifest import AudioSpec, Format, Manifest, Output, Task
from ..models.store import ModelError, ModelStore
from ..speech import audio
from ..tagging.safety import indicates_minor
from .labels import model_labels
from .scorer import KEEP_MIN, Loaded

# The last window is kept if it is at least this long; else it joins the one before.
MIN_TAIL_S = 1.0


def is_sound(m: Manifest) -> bool:
    return m.task is Task.SOUND


def samples(wav: bytes) -> Any:
    """16-bit PCM WAV -> float32 samples in -1..1 (empty if there are none)."""
    import numpy as np

    raw = audio.pcm(wav)
    raw = raw[: len(raw) - len(raw) % 2]
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def ffmpeg_args(ffmpeg: str, seconds: int, rate: int) -> list[str]:
    args = audio.ffmpeg_args(ffmpeg, seconds)
    i = args.index("-ar")
    args[i + 1] = str(rate)
    return args


def windows(n: int, rate: int, window_s: float) -> list[tuple[int, int]]:
    """Sample ranges of the windows for ``n`` samples."""
    step = max(1, int(round(window_s * rate)))
    if n <= 0:
        return []
    out = [(a, min(n, a + step)) for a in range(0, n, step)]
    if len(out) > 1 and out[-1][1] - out[-1][0] < MIN_TAIL_S * rate:
        a, _ = out.pop()
        out[-1] = (out[-1][0], n)
    return out


def pool(rows: list[Any], minor: Any, min_windows: int) -> Any:
    """Per-window patch scores -> one score per label (see the module text).

    ``rows``: one [patches, labels] array per window. ``minor``: a boolean
    mask of the labels on the minor-safety list.
    """
    import numpy as np

    means = np.stack([r.mean(axis=0) for r in rows])  # [windows, labels]
    k = max(1, min(min_windows, means.shape[0]))
    kth = -np.sort(-means, axis=0)[k - 1]
    peak = np.max(np.stack([r.max(axis=0) for r in rows]), axis=0)
    return np.where(minor, peak, kth)


class SoundScorer:
    """Loads one sound model; scores a waveform (float32, -1..1, at spec.rate)."""

    is_detector = False
    is_sound = True
    spec = None  # no picture input

    def __init__(
        self,
        store: ModelStore,
        m: Manifest,
        *,
        backend: Backend = Backend.CPU,
        threads: int = 4,
        window_s: float = 10.0,
        min_windows: int = 2,
    ) -> None:
        if not is_sound(m) or m.format is not Format.ONNX or m.output is not Output.MULTILABEL:
            raise ModelError(ErrorCode.INVARIANT)
        if not m.locked or m.audio is None:
            raise ModelError(ErrorCode.INVARIANT)
        if not store.verify_dir(m, store.final_dir(m)).ok:
            raise ModelError(ErrorCode.INVARIANT)
        import numpy as np

        labels, cats = model_labels(store, m)
        opened = open_session(store.model_path(m), backend, threads=threads)
        self._sess = opened.session
        inputs = self._sess.get_inputs()
        if len(inputs) != 1 or len(inputs[0].shape or []) not in (1, 2):
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        self._input = inputs[0].name
        self._batched = len(inputs[0].shape) == 2
        self.audio: AudioSpec = m.audio
        self.window_s = window_s
        self.min_windows = min_windows
        self._minor = np.array([indicates_minor(n) for n in labels], dtype=bool)
        self.info = Loaded(m, labels, cats, opened.backend, opened.fell_back)

    @property
    def categories(self) -> dict[str, str]:
        return self.info.categories

    @property
    def rate(self) -> int:
        return self.audio.rate

    def patches(self, wave: Any) -> Any:
        """The model's [patches, labels] scores for one window."""
        import numpy as np

        x = np.ascontiguousarray(wave, dtype=np.float32)
        if self._batched:
            x = x[None, :]
        y = np.asarray(self._sess.run(None, {self._input: x})[0], dtype=np.float32)
        if y.ndim == 1:
            y = y[None, :]
        elif y.ndim == 3 and y.shape[0] == 1:
            y = y[0]
        if y.ndim != 2 or y.shape[1] != len(self.info.labels) or y.shape[0] < 1:
            raise ModelError(ErrorCode.MODEL_OUTPUT)
        if not np.all(np.isfinite(y)):
            raise AssetFault(ErrorCode.MODEL_OUTPUT)
        return np.clip(y, 0.0, 1.0)

    def raw(self, wave: Any) -> Any:
        """One score per label for a whole clip (windows pooled, see pool())."""
        spans = windows(len(wave), self.rate, self.window_s)
        if not spans:
            raise AssetFault(ErrorCode.DECODE)
        rows = [self.patches(wave[a:b]) for a, b in spans]
        return pool(rows, self._minor, self.min_windows)

    def score(self, wave: Any) -> dict[str, float]:
        y = self.raw(wave)
        out: dict[str, float] = {}
        for i in (y >= KEEP_MIN).nonzero()[0]:
            name = self.info.labels[int(i)]
            out[name] = max(out.get(name, 0.0), float(y[int(i)]))
        return out


def generated(rate: int = 16000) -> list[Any]:
    """Made-up sounds for the self-test: silence, a tone, noise, a sweep, a blip."""
    import numpy as np

    rng = np.random.default_rng(7)
    t = np.arange(rate * 4, dtype=np.float32) / rate
    return [
        np.zeros(rate * 3, dtype=np.float32),
        (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32),
        rng.normal(0, 0.2, rate * 3).clip(-1, 1).astype(np.float32),
        (0.4 * np.sin(2 * np.pi * (200 + 900 * t) * t)).astype(np.float32),
        (0.3 * np.sin(2 * np.pi * 1000 * t[: rate * 3 // 10])).astype(np.float32),
    ]


def hear(
    scorer: SoundScorer,
    stream: Any,
    *,
    ffmpeg: str,
    max_seconds: int,
    timeout: float,
) -> tuple[dict[str, float] | None, float]:
    """Pipe a video into ffmpeg and score its sound.

    ``stream`` is called with a writer and feeds it the video's bytes
    (ImmichClient.video_chunks). Returns (scores, seconds heard); scores is
    None when the video has no sound track ffmpeg can read from a stream,
    which counts as done. Download errors are raised (and retried later).
    """
    rate = scorer.rate
    started = time.monotonic()
    code, out = audio.run_piped(
        ffmpeg_args(ffmpeg, max_seconds, rate),
        stream,
        timeout=timeout,
        max_out=(max_seconds + 1) * rate * 2 + 4096,
    )
    wave = samples(out) if code == 0 else None
    if wave is None or len(wave) == 0:
        return None, 0.0
    left = timeout - (time.monotonic() - started)
    if left <= 0:
        raise audio.Timeout()
    return scorer.score(wave), len(wave) / rate
