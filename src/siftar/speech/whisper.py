"""Run whisper-cli on WAV bytes. Output only to memory; messages discarded."""

from __future__ import annotations

from pathlib import Path

from .. import safelog
from ..failures import AssetFault, ErrorCode
from ..safelog import Event, Level
from .audio import run_piped

WHISPER_EXITED = Event("speech.whisper_exited", Level.WARNING)
MAX_OUT = 1024 * 1024


def args(exe: Path, model: Path, *, language: str, threads: int) -> list[str]:
    return [
        str(exe),
        "-m",
        str(model),
        "-l",
        language,
        "-t",
        str(threads),
        "-np",  # nothing but the words
        "-nt",  # no timestamps
        "-sns",  # suppress non-speech tokens
        # With audio on stdin, whisper-cli prints words only through an
        # output format; "-of -" sends that text file to stdout.
        "-otxt",
        "-of",
        "-",
        "-",  # the audio comes on stdin (a bare "-" input)
    ]


def transcribe(
    exe: Path, model: Path, wav: bytes, *, language: str, threads: int, timeout: float
) -> list[str]:
    code, out = run_piped(
        args(exe, model, language=language, threads=threads), wav, timeout=timeout, max_out=MAX_OUT
    )
    if code != 0:
        safelog.emit(WHISPER_EXITED, exit_code=code)
        raise AssetFault(ErrorCode.MODEL_OUTPUT)
    text = out.decode("utf-8", errors="replace")
    return [line.strip() for line in text.splitlines() if line.strip()]
