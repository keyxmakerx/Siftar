"""Converting from the web page: hand-offs between the page, the fetcher and the converter.

The conversion itself is the same as ``siftar convert <recipe>`` (see
``__init__.py``). What this adds is the waiting: the page can't start
containers (that needs Docker's control socket, which is root on the server),
so the converter runs as a small idle service that waits for a note, the way
the fetcher does. It has no network, reads the model folder read-only, and
writes only to its own work volume. Torch is loaded only in a child process
while a conversion runs, so the idle service uses little memory and an
out-of-memory kill takes down the child, not the service.

Notes and status files (codes, counts and random ids only; never labels):

``<models>/requests/convert-<model>``
    page -> fetcher: "Add" on the catalogue.
``<models>/requests/cancel-<model>``
    page -> fetcher: "Cancel" while it waits, downloads or converts.
``<work>/want/<recipe>.json``
    fetcher -> converter: ``{"id", "at"}``, written once the pinned source file
    is in ``<models>/sources`` and has passed its size and SHA-256 check.
``<work>/status.json``
    converter -> fetcher: per recipe ``{"id", "state", "why", "at"}``.
``<work>/converter.json``
    the converter's heartbeat ``{"at", "busy"}``, so the page can say when the
    converter isn't running.
``<work>/out/<name>-<version>/``
    the converter's output. The fetcher (the only one that may write the model
    store) imports it, leaves a receipt for the worker, and removes it.

The worker then records, re-verifies and self-tests the model as for any
download. Switching it on is the usual dry run on the Models page.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import enum
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import safelog
from ..safelog import Event, Ref
from . import Recipe, load_recipe, recipe_names

WORK_ENV = "SIFTAR_CONVERT_WORK"
DEFAULT_WORK = Path("/work")
CONVERT_PREFIX = "convert-"
CANCEL_PREFIX = "cancel-"
STATUS = "status.json"
HEARTBEAT = "converter.json"
# The converter writes its heartbeat every poll (and every few seconds while a
# conversion runs). Older than this, the page says it isn't running.
HEARTBEAT_STALE_S = 180.0
# Measured peak for Hydra 3.5 was 8.7 GB (docs/models.md). Less than this and
# the kernel would kill the conversion part-way, so it isn't started.
RAM_NEED = 9 * 1024**3
DISK_MARGIN = 1024**3
TIMEOUT_S = 3 * 3600.0

_ID = re.compile(r"^[0-9a-f]{16}$")
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

CONVERT_ASKED = Event("convert.asked")
CONVERT_HANDED = Event("convert.handed_over")
CONVERT_DONE = Event("convert.done")
CONVERT_IMPORTED = Event("convert.imported")
CONVERT_CANCELLED = Event("convert.cancelled")


class Why(enum.StrEnum):
    """Why a conversion from the page didn't finish. Shown on the page as a sentence."""

    NOT_SET_UP = "not_set_up"  # no work volume in the fetcher (old compose file)
    WORK_NOT_WRITABLE = "work_not_writable"
    DISK_SPACE = "disk_space"
    SOURCE = "source"  # the pinned source file couldn't be fetched or didn't check out
    SOURCE_MISSING = "source_missing"  # the converter couldn't see it
    MEMORY_LIMIT = "memory_limit"  # the converter's container limit is below RAM_NEED
    MEMORY = "memory"  # not enough free memory on the server right now
    KILLED = "killed"  # the conversion was killed part-way (almost always memory)
    INTERRUPTED = "interrupted"  # the converter restarted during a conversion
    TIMEOUT = "timeout"
    CHECK = "check"  # a check in the conversion failed; nothing was kept
    CRASHED = "crashed"
    IMPORT = "import"  # the output didn't verify when stored


class State(enum.StrEnum):
    CONVERTING = "converting"
    CONVERTED = "converted"
    FAILED = "failed"


# -- small file helpers ---------------------------------------------------------------


def _utcnow() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")


def _age_s(at: str, now: float) -> float:
    try:
        return now - _dt.datetime.fromisoformat(at).timestamp()
    except (TypeError, ValueError):
        return float("inf")


def _write_json(path: Path, doc: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, sort_keys=True))
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def work_dir() -> Path:
    return Path(os.environ.get(WORK_ENV) or DEFAULT_WORK)


def recipe_for_model(name: str) -> Recipe | None:
    """The recipe that makes a model of this name, if any (one per model)."""
    if not _NAME.match(name):
        return None
    for r in recipe_names():
        rec = load_recipe(r)
        if rec.name == name:
            return rec
    return None


def recipe_key(rec: Recipe) -> str:
    for r in recipe_names():
        if load_recipe(r) == rec:
            return r
    raise KeyError(rec.name)


def out_bytes(rec: Recipe) -> int:
    """About how big the converted files are (bf16 source -> fp32 ONNX)."""
    return rec.out_bytes or 2 * rec.bytes


def out_dir(work: Path, rec: Recipe) -> Path:
    return work / "out" / f"{rec.name}-{rec.version}"


def read_wants(work: Path) -> dict[str, str]:
    """recipe -> id, for well-formed want notes naming a known recipe."""
    d = work / "want"
    if not d.is_dir():
        return {}
    known = set(recipe_names())
    out = {}
    for p in sorted(d.glob("*.json")):
        doc = _read_json(p)
        if p.stem in known and isinstance(doc, dict) and _ID.match(str(doc.get("id", ""))):
            out[p.stem] = str(doc["id"])
    return out


def read_status(work: Path) -> dict[str, dict[str, str]]:
    raw = _read_json(work / STATUS)
    if not isinstance(raw, dict):
        return {}
    known = set(recipe_names())
    whys = {w.value for w in Why}
    out = {}
    for k, v in raw.items():
        if k not in known or not isinstance(v, dict):
            continue
        if v.get("state") not in {s.value for s in State} or not _ID.match(str(v.get("id", ""))):
            continue
        e = {"id": str(v["id"]), "state": str(v["state"]), "at": str(v.get("at", ""))[:32]}
        if v.get("why") in whys:
            e["why"] = str(v["why"])
        out[k] = e
    return out


def heartbeat_age(work: Path, now: float) -> float:
    doc = _read_json(work / HEARTBEAT)
    return _age_s(doc.get("at", ""), now) if isinstance(doc, dict) else float("inf")


# -- the page's side -----------------------------------------------------------------


def _requests(models_root: Path) -> Path:
    from ..models.update import REQUEST_DIR

    return models_root / REQUEST_DIR


def request_convert(models_root: Path, name: str) -> None:
    """Ask for a converted model by its model name. Unknown names raise KeyError."""
    if recipe_for_model(name) is None:
        raise KeyError(name)
    d = _requests(models_root)
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        (d / f"{CANCEL_PREFIX}{name}").unlink()
    (d / f"{CONVERT_PREFIX}{name}").write_text(_utcnow())


def request_cancel(models_root: Path, name: str) -> None:
    if recipe_for_model(name) is None:
        raise KeyError(name)
    d = _requests(models_root)
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        (d / f"{CONVERT_PREFIX}{name}").unlink()
    (d / f"{CANCEL_PREFIX}{name}").write_text(_utcnow())


def _notes(models_root: Path, prefix: str) -> set[str]:
    d = _requests(models_root)
    if not d.is_dir():
        return set()
    return {
        p.name[len(prefix) :] for p in d.glob(f"{prefix}*") if _NAME.match(p.name[len(prefix) :])
    }


def requested(models_root: Path) -> set[str]:
    return _notes(models_root, CONVERT_PREFIX)


def cancelled(models_root: Path) -> set[str]:
    return _notes(models_root, CANCEL_PREFIX)


# -- the fetcher's side --------------------------------------------------------------


def _sha256(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    n = 0
    with path.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
            n += len(chunk)
    return h.hexdigest(), n


def source_ok(store: Any, rec: Recipe) -> bool:
    p = store.sources / rec.filename
    if not p.is_file() or p.is_symlink() or p.stat().st_size != rec.bytes:
        return False
    return _sha256(p) == (rec.sha256, rec.bytes)


def _free(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def _same_fs(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_dev == b.stat().st_dev
    except OSError:
        return False


def disk_needed(store: Any, work: Path, rec: Recipe, *, have_source: bool) -> dict[str, int]:
    """Bytes still needed per file system: the source (unless already here), the
    converted output in the work volume, and its copy in the model store."""
    out = out_bytes(rec)
    store_need = (0 if have_source else rec.bytes) + out + DISK_MARGIN
    work_need = out + DISK_MARGIN
    if _same_fs(store.root, work):
        return {"store": store_need + out}
    return {"store": store_need, "work": work_need}


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(OSError):
            path.unlink()


@dataclass
class Word:
    """What the fetcher tells the page about one model (catalogue status entry)."""

    state: str
    why: str | None = None

    def entry(self, rec: Recipe) -> dict[str, str]:
        e = {"version": rec.version, "state": self.state, "at": _utcnow()}
        if self.why:
            e["why"] = self.why
        return e


def tend(
    store: Any,
    make_fetcher: Callable[[], Any],
    *,
    work: Path | None = None,
    clock: Callable[[], float] = time.time,
    publish: Callable[[dict[str, Word]], None] = lambda _w: None,
) -> dict[str, Word]:
    """One round on the fetcher's side. Returns what changed, by model name.

    Order: cancels, then new asks (check room, fetch and check the source,
    hand over), then look at what the converter said (import, or report why).
    Nothing is retried on its own: after a failure the page offers "Try again".
    """
    work = work or work_dir()
    root = store.root
    words: dict[str, Word] = {}

    for name in sorted(cancelled(root)):
        rec = recipe_for_model(name)
        with contextlib.suppress(OSError):
            (_requests(root) / f"{CANCEL_PREFIX}{name}").unlink()
        if rec is None:
            continue
        key = recipe_key(rec)
        _remove(work / "want" / f"{key}.json")
        _remove(out_dir(work, rec))
        _remove(store.sources / rec.filename)
        words[name] = Word("cancelled")
        safelog.emit(CONVERT_CANCELLED, model=Ref(name))

    for name in sorted(requested(root)):
        rec = recipe_for_model(name)
        with contextlib.suppress(OSError):
            (_requests(root) / f"{CONVERT_PREFIX}{name}").unlink()
        if rec is None:
            continue
        safelog.emit(CONVERT_ASKED, model=Ref(name))
        words[name] = _hand_over(store, make_fetcher, work, rec, publish)

    wants = read_wants(work)
    status = read_status(work)
    beat = heartbeat_age(work, clock())
    for key, want_id in wants.items():
        rec = load_recipe(key)
        if rec.name in words and words[rec.name].state != "converting":
            continue
        st = status.get(key)
        if st and st["id"] == want_id and st["state"] == State.CONVERTED:
            words[rec.name] = _import(store, work, key, rec)
        elif st and st["id"] == want_id and st["state"] == State.FAILED:
            _remove(work / "want" / f"{key}.json")
            _remove(out_dir(work, rec))
            words[rec.name] = Word("failed", st.get("why", Why.CRASHED.value))
        elif beat > HEARTBEAT_STALE_S:
            words[rec.name] = Word("no_converter")
        else:
            words[rec.name] = Word("converting")
    return words


def _hand_over(
    store: Any,
    make_fetcher: Callable[[], Any],
    work: Path,
    rec: Recipe,
    publish: Callable[[dict[str, Word]], None],
) -> Word:
    key = recipe_key(rec)
    if not work.is_dir():
        return Word("failed", Why.NOT_SET_UP.value)
    if not os.access(work, os.W_OK):
        return Word("failed", Why.WORK_NOT_WRITABLE.value)
    have = source_ok(store, rec)
    for where, need in disk_needed(store, work, rec, have_source=have).items():
        if _free(store.root if where == "store" else work) < need:
            return Word("disk_space")
    if not have:
        publish({rec.name: Word("downloading")})  # about 1 GB: let the page show it
        try:
            with make_fetcher() as f:
                path = f.fetch_source(rec)
        except Exception:  # noqa: BLE001 - a code for the page, the log has the type
            path = None
        if path is None or not source_ok(store, rec):
            _remove(store.sources / rec.filename)
            return Word("failed", Why.SOURCE.value)
    _remove(out_dir(work, rec))
    _write_json(work / "want" / f"{key}.json", {"id": secrets.token_hex(8), "at": _utcnow()})
    safelog.emit(CONVERT_HANDED, model=Ref(rec.name))
    return Word("converting")


def _import(store: Any, work: Path, key: str, rec: Recipe) -> Word:
    from ..models.store import ModelError

    folder = out_dir(work, rec)
    try:
        m, res = store.import_converted(folder)
        ok = res.ok
    except (ModelError, OSError, ValueError):
        ok = False
    if ok:
        store.write_receipt(m, files=res.files, nbytes=res.bytes)
    elif not (store.store / rec.name / rec.version).exists():
        # No manifest without files: the worker would only hold it.
        _remove(store.manifest_path(rec.name, rec.version))
    # Either way the hand-off is over: the store holds the verified copy, or
    # nothing (promote throws a failed set away).
    _remove(folder)
    _remove(work / "want" / f"{key}.json")
    if ok:
        _remove(store.sources / rec.filename)
    safelog.emit(CONVERT_IMPORTED, model=Ref(rec.name), ok=ok)
    return Word("fetched") if ok else Word("failed", Why.IMPORT.value)


# -- the converter's side ------------------------------------------------------------


def memory_limit() -> int | None:
    """The container's memory limit in bytes, if it has one."""
    for p in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(p).read_text().strip()
        except OSError:
            continue
        if raw.isdigit() and int(raw) < 1 << 60:
            return int(raw)
        return None
    return None


def memory_available() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


@dataclass
class Child:
    """A running conversion. ``poll`` is None while it runs, else the exit code."""

    proc: Any

    def poll(self) -> int | None:
        return self.proc.poll()

    def kill(self) -> None:
        with contextlib.suppress(OSError):
            self.proc.kill()
        with contextlib.suppress(Exception):
            self.proc.wait(timeout=30)

    def output(self) -> dict[str, Any]:
        try:
            text = self.proc.stdout.read() if self.proc.stdout else ""
        except (OSError, ValueError):
            return {}
        return parse_output(text)


def parse_output(text: str) -> dict[str, Any]:
    """The child's answer: the CLI prints one indented JSON object (cli._out).

    Takes the last complete JSON object in the text, so a stray line before it
    (or a one-line object) still works.
    """
    dec = json.JSONDecoder()
    found: dict[str, Any] = {}
    i = 0
    while (j := text.find("{", i)) != -1:
        try:
            doc, end = dec.raw_decode(text, j)
        except ValueError:
            i = j + 1
            continue
        if isinstance(doc, dict):
            found = doc
        i = end
    return found


def start_child(key: str, sources: Path, out: Path) -> Child:
    """``siftar convert <recipe>`` in a child process (it loads torch; we don't)."""
    cmd = [sys.executable, "-m", "siftar", "convert", key, "--sources", str(sources)]
    cmd += ["--out", str(out)]
    return Child(subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True))  # noqa: S603


class Converter:
    """The converter service: waits for a want note, converts one at a time."""

    def __init__(
        self,
        work: Path,
        sources: Path,
        *,
        start: Callable[[str, Path, Path], Child] = start_child,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        mem_limit: Callable[[], int | None] = memory_limit,
        mem_free: Callable[[], int | None] = memory_available,
        ram_need: int = RAM_NEED,
        timeout_s: float = TIMEOUT_S,
    ) -> None:
        self.work, self.sources = work, sources
        self.start, self.clock, self.sleep = start, clock, sleep
        self.mem_limit, self.mem_free = mem_limit, mem_free
        self.ram_need, self.timeout_s = ram_need, timeout_s

    def beat(self, busy: str | None) -> None:
        with contextlib.suppress(OSError):
            _write_json(self.work / HEARTBEAT, {"at": _utcnow(), "busy": busy})

    def _set(self, key: str, want_id: str, state: State, why: Why | None = None) -> None:
        status = read_status(self.work)
        e = {"id": want_id, "state": state.value, "at": _utcnow()}
        if why is not None:
            e["why"] = why.value
        status[key] = e
        _write_json(self.work / STATUS, status)

    def recover(self) -> None:
        """At start: a conversion that was running when the service stopped failed."""
        for key, st in read_status(self.work).items():
            if st["state"] == State.CONVERTING:
                self._set(key, st["id"], State.FAILED, Why.INTERRUPTED)

    def next_job(self) -> tuple[str, str] | None:
        status = read_status(self.work)
        for key, want_id in read_wants(self.work).items():
            if status.get(key, {}).get("id") != want_id:
                return key, want_id
        return None

    def preflight(self, rec: Recipe) -> Why | None:
        src = self.sources / rec.filename
        if not src.is_file() or src.stat().st_size != rec.bytes:
            return Why.SOURCE_MISSING
        lim = self.mem_limit()
        if lim is not None and lim < self.ram_need:
            return Why.MEMORY_LIMIT
        free = self.mem_free()
        if free is not None and free < self.ram_need:
            return Why.MEMORY
        if _free(self.work) < out_bytes(rec) + DISK_MARGIN:
            return Why.DISK_SPACE
        return None

    def run_one(self, key: str, want_id: str) -> State:
        rec = load_recipe(key)
        why = self.preflight(rec)
        if why is not None:
            self._set(key, want_id, State.FAILED, why)
            safelog.emit(CONVERT_DONE, model=Ref(rec.name), ok=False, why=why)
            return State.FAILED
        out = out_dir(self.work, rec)
        _remove(out)
        self._set(key, want_id, State.CONVERTING)
        self.beat(key)
        child = self.start(key, self.sources, self.work / "out")
        began = self.clock()
        while (code := child.poll()) is None:
            self.sleep(5.0)
            self.beat(key)
            if read_wants(self.work).get(key) != want_id:
                child.kill()  # cancelled from the page (or asked again)
                _remove(out)
                status = read_status(self.work)
                if status.get(key, {}).get("id") == want_id:
                    status.pop(key)
                    _write_json(self.work / STATUS, status)
                safelog.emit(CONVERT_CANCELLED, model=Ref(rec.name))
                return State.FAILED
            if self.clock() - began > self.timeout_s:
                child.kill()
                _remove(out)
                self._set(key, want_id, State.FAILED, Why.TIMEOUT)
                safelog.emit(CONVERT_DONE, model=Ref(rec.name), ok=False, why=Why.TIMEOUT)
                return State.FAILED
        doc = child.output()
        manifest = out / f"{rec.name}@{rec.version}.toml"
        # Exit code 0 plus the manifest it writes last is success; the fetcher
        # checks every file against that manifest when it imports.
        if code == 0 and manifest.is_file():
            self._set(key, want_id, State.CONVERTED)
            safelog.emit(CONVERT_DONE, model=Ref(rec.name), ok=True)
            return State.CONVERTED
        if code < 0 and -code in (signal.SIGKILL, signal.SIGTERM):
            why = Why.KILLED
        elif doc.get("error") == "source_missing":
            why = Why.SOURCE_MISSING
        elif doc.get("error") == "refused":
            why = Why.CHECK
        else:
            why = Why.CRASHED
        _remove(out)
        self._set(key, want_id, State.FAILED, why)
        safelog.emit(CONVERT_DONE, model=Ref(rec.name), ok=False, why=why)
        return State.FAILED

    def serve(self, *, poll_s: float = 15.0, rounds: int | None = None) -> int:
        """Wait for work. Returns the number of conversions tried (``rounds`` for tests)."""
        self.recover()
        tried = 0
        n = 0
        while rounds is None or n < rounds:
            n += 1
            self.beat(None)
            job = self.next_job()
            if job is not None:
                self.run_one(*job)
                tried += 1
                self.beat(None)
                continue
            self.sleep(poll_s)
        return tried
