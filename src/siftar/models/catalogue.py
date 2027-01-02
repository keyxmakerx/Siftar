"""The starter catalogue: ready-to-use models that ship with Siftar.

Each entry is an ordinary manifest in ``catalogue_manifests/``, pinned to one
commit of its Hugging Face repository with a SHA-256 for every file, plus a
title, a one-line summary and the licence in ``index.toml``. Only manifests
ship; the model files are downloaded by the fetcher and checked against the
pinned fingerprints like any other model.

Adding an entry copies its manifest into the store's ``manifests/`` folder.
From the command line that is ``siftar models catalogue add <name>``, then
``siftar models fetch``. The web page cannot write the manifests folder, so
"Add models" leaves a note in ``requests/`` instead, and the fetcher's
watch loop adds and downloads it (``take_requests`` and ``fetch_requested``).
The worker then records and self-tests it, and a first version is switched on
by hand with the usual dry run (see switch.py). Results are counts and codes.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import shutil
import sqlite3
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from .. import safelog
from ..failures import ErrorCode, SiftarError
from ..safelog import Event, Ref
from .fetcher import Fetcher, Refusal, Refused
from .manifest import Manifest, ManifestError, Task, load_manifest
from .store import ModelStore
from .update import DISK_MARGIN, REQUEST_DIR

CATALOGUE_DIR = Path(__file__).with_name("catalogue_manifests")
ADD_PREFIX = "add-"
STATUS_FILE = "catalogue.json"
# A copy of STATUS_FILE in requests/, the one models folder the web page can
# see. Without it the page only learns how a download went when the worker next
# tends models, so for a minute or more it showed the state before the click
# (often "Download failed" from an earlier try) while the download was running.
MIRROR_FILE = "catalogue-status.json"

CATALOGUE_ADDED = Event("models.catalogue_added")
CATALOGUE_FETCHED = Event("models.catalogue_fetched")

_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class NotInCatalogue(KeyError):
    pass


@dataclass(frozen=True)
class Entry:
    name: str
    title: str
    summary: str
    license: str
    upstream: str
    manifest: Manifest

    @property
    def bytes(self) -> int:
        return sum(f.bytes or 0 for f in self.manifest.files)

    def card(self) -> dict[str, object]:
        """What the page and the CLI show. No labels, ever."""
        return {
            "name": self.name,
            "version": self.manifest.version,
            "title": self.title,
            "summary": self.summary,
            "license": self.license,
            "upstream": self.upstream,
            "bytes": self.bytes,
            # Memory it needs while it runs, said before the download starts.
            "ram_bytes": (self.manifest.min_ram_mb or 0) * 1024**2 or None,
            "styles": [s.value for s in self.manifest.styles],
            # A detector's tags are held until a model with the child-safety
            # labels has checked the item (tagging/job.py).
            "needs_safety_model": self.manifest.task is Task.DETECT,
            # A sound model hears videos only (scoring/sound.py).
            "hears": self.manifest.task is Task.SOUND,
        }


@cache
def entries(folder: Path = CATALOGUE_DIR) -> tuple[Entry, ...]:
    with (folder / "index.toml").open("rb") as fh:
        index = tomllib.load(fh)
    out = []
    for raw in index.get("models", []):
        m = load_manifest(folder / f"{raw['name']}.toml")
        if m.name != raw["name"] or not m.locked:
            raise ManifestError("catalogue entry does not match its manifest")
        out.append(
            Entry(
                name=m.name,
                title=str(raw["title"]),
                summary=str(raw["summary"]),
                license=str(raw["license"]),
                upstream=str(raw.get("upstream", m.source.repo)),
                manifest=m,
            )
        )
    return tuple(out)


def get(name: str) -> Entry:
    for e in entries():
        if e.name == name:
            return e
    raise NotInCatalogue(name)


def add(store: ModelStore, name: str) -> Manifest:
    """Copy an entry's manifest into the store (no network)."""
    e = get(name)
    return store.add_manifest(CATALOGUE_DIR / f"{e.name}.toml")


# -- the web page's request, and the fetcher's side -------------------------------


def _requests(root: Path) -> Path:
    return root / REQUEST_DIR


def request_add(root: Path, name: str) -> None:
    """Ask the fetcher to add and download a catalogue entry.

    A converted model (a converter recipe, such as Hydra) is asked for the same
    way; the fetcher then hands it to the converter service (convert/service.py).
    """
    from ..convert import service as conv

    try:
        get(name)  # only names from the catalogue reach the file system
    except NotInCatalogue:
        try:
            conv.request_convert(root, name)
        except KeyError:
            raise NotInCatalogue(name) from None
        return
    d = _requests(root)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{ADD_PREFIX}{name}").write_text(_utcnow())


def requested(root: Path) -> set[str]:
    d = _requests(root)
    if not d.is_dir():
        return set()
    out = set()
    for p in d.glob(f"{ADD_PREFIX}*"):
        n = p.name[len(ADD_PREFIX) :]
        if _NAME.match(n):
            out.add(n)
    return out


def take_requests(store: ModelStore) -> list[Manifest]:
    """Fetcher: turn each request note into an added manifest. Unknown names are dropped."""
    out = []
    status = read_status(store.root)
    for n in sorted(requested(store.root)):
        note = _requests(store.root) / f"{ADD_PREFIX}{n}"
        try:
            m = add(store, n)
            out.append(m)
            status[m.name] = {"version": m.version, "state": "downloading", "at": _utcnow()}
            safelog.emit(CATALOGUE_ADDED, model=Ref(n))
        except (NotInCatalogue, ManifestError, ValueError, OSError):
            pass
        try:
            note.unlink()
        except OSError:
            pass
    if out:
        _write_status(store.root, status)
    return out


def note_deleted(root: Path, name: str, version: str) -> None:
    """Fetcher: a version was deleted, so its download no longer counts. Written
    down, not taken out: the page may still hold an older word from the worker."""
    status = read_status(root)
    if status.get(name, {}).get("version") == version:
        status[name] = {"version": version, "state": "deleted", "at": _utcnow()}
        _write_status(root, status)


def request_cancel(root: Path, name: str) -> None:
    """Stop a conversion that hasn't finished (only converted models can be cancelled)."""
    from ..convert import service as conv

    try:
        conv.request_cancel(root, name)
    except KeyError:
        raise NotInCatalogue(name) from None


def note_conversions(root: Path, words: Mapping[str, object]) -> None:
    """Fetcher: put the converter hand-off's word for each model into the status.

    Writes only when something changed, so a long conversion doesn't rewrite
    the file every round.
    """
    if not words:
        return
    from ..convert import service as conv

    status = read_status(root)
    changed = False
    for name, w in words.items():
        rec = conv.recipe_for_model(name)
        if rec is None or not isinstance(w, conv.Word):
            continue
        old = status.get(name)
        if w.state == "cancelled":
            if old is not None:
                status.pop(name)
                changed = True
            continue
        if old and old.get("state") == w.state and old.get("why") == w.why:
            continue
        status[name] = w.entry(rec)
        changed = True
        safelog.emit(CATALOGUE_FETCHED, model=Ref(name), ok=w.state == "fetched")
    if changed:
        _write_status(root, status)


def fetch_requested(fetcher: Fetcher, manifests: list[Manifest]) -> dict[str, str]:
    """Fetcher: download what was just added. Writes catalogue.json (codes only)."""
    store = fetcher.store
    status = read_status(store.root)
    for m in manifests:
        why = ""
        final = store.final_dir(m)
        if final.exists() and store.verify_dir(m, final).ok:
            code = "fetched"
        elif shutil.disk_usage(store.root).free < m_bytes(m) + DISK_MARGIN:
            code = "disk_space"
        else:
            try:
                rep = fetcher.fetch(m)
                code = "fetched" if rep.ok else "refused"
                if not rep.ok:
                    why = _refusal_code(rep)
            except Refused as exc:
                code, why = "refused", exc.why.value
            except SiftarError as exc:
                code, why = "failed", exc.code.value
            except OSError:
                code, why = "failed", "io"
        entry = {"version": m.version, "state": code, "at": _utcnow()}
        if why:
            entry["why"] = why
        status[m.name] = entry
        safelog.emit(CATALOGUE_FETCHED, model=Ref(m.name), ok=code == "fetched")
    if manifests:
        _write_status(store.root, status)
    return {k: str(v["state"]) for k, v in status.items()}


def _refusal_code(rep: object) -> str:
    refused = getattr(rep, "refused", None) or {}
    for r in refused.values():
        return Refusal(r).value
    return "verify"  # every file came, but the set didn't check out


def m_bytes(m: Manifest) -> int:
    return sum(f.bytes or 0 for f in m.files)


def _utcnow() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")


def _write_status(root: Path, status: dict[str, dict[str, str]]) -> None:
    text = json.dumps(status, sort_keys=True)
    _replace(root / STATUS_FILE, text)
    try:
        _requests(root).mkdir(parents=True, exist_ok=True)
        _replace(_requests(root) / MIRROR_FILE, text)
    except OSError:
        pass  # the page then waits for the worker, as before


def _replace(path: Path, text: str) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


_STATES = {
    "downloading",
    "fetched",
    "refused",
    "failed",
    "disk_space",
    # Converted models only (convert/service.py):
    "converting",
    "no_converter",
    "deleted",  # on the Models page: the same as never added (models/delete.py)
}


def _conv_whys() -> set[str]:
    from ..convert.service import Why

    return {w.value for w in Why}


# Why a download or conversion didn't finish, as codes only.
_WHY = {r.value for r in Refusal} | {c.value for c in ErrorCode} | {"verify", "io"} | _conv_whys()


def read_status(root: Path, name: str = STATUS_FILE) -> dict[str, dict[str, str]]:
    """The fetcher's last word on each catalogue download. Anything odd is dropped."""
    try:
        raw = json.loads((root / name).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        if not (isinstance(k, str) and _NAME.match(k) and isinstance(v, dict)):
            continue
        if v.get("state") in _STATES:
            out[k] = {
                "version": str(v.get("version", ""))[:32],
                "state": str(v["state"]),
                "at": str(v.get("at", ""))[:32],
            }
            if v.get("why") in _WHY:
                out[k]["why"] = str(v["why"])
    return out


def _newest(*sources: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """Per entry, the most recent word (ISO times in UTC compare as text)."""
    out: dict[str, dict[str, str]] = {}
    for src in sources:
        for k, v in src.items():
            if k not in out or v.get("at", "") > out[k].get("at", ""):
                out[k] = v
    return out


# -- state, for the page and the CLI ------------------------------------------------


def overview(conn: sqlite3.Connection | None, root: Path) -> list[dict[str, object]]:
    """Each entry with where it stands: not added, waiting, downloading, failed, or its status.

    ``root`` is the models folder. The web service mounts only ``requests/``
    there; the fetcher's status comes through the worker (kv ``models.catalogue``)
    when ``conn`` is given.
    """
    status: dict[str, dict[str, str]] = {}
    if conn is not None:
        from ..db import kv_get

        raw = kv_get(conn, "models.catalogue")
        if raw:
            status = json.loads(raw)
    if not status:
        status = read_status(root)
    # The fetcher's own copy in requests/ is newer than the worker's while it works.
    status = _newest(status, read_status(_requests(root), MIRROR_FILE))
    asked = requested(root)
    from .delete import gone as gone_versions

    gone = gone_versions(conn, root) if conn is not None else set()
    out = []
    for e in entries():
        out.append(_with_state(conn, e.card(), status, e.name in asked, gone))
    from ..convert import service as conv

    asked_conv = conv.requested(root)
    for card in converted_cards():
        out.append(_with_state(conn, card, status, card["name"] in asked_conv, gone))
    return out


def converted_cards() -> list[dict[str, object]]:
    """Converter recipes that can be added from the page, as catalogue cards."""
    from ..convert import load_recipe, recipe_names
    from ..convert.service import RAM_NEED, out_bytes

    out: list[dict[str, object]] = []
    for key in recipe_names():
        r = load_recipe(key)
        if not (r.title and r.summary):
            continue
        out.append(
            {
                "name": r.name,
                "version": r.version,
                "title": r.title,
                "summary": r.summary,
                "license": r.license,
                "upstream": r.upstream or r.repo,
                "bytes": out_bytes(r),
                "source_bytes": r.bytes,
                "ram_bytes": RAM_NEED,
                "styles": [],  # its labels include the safety list: it runs on every item
                "needs_safety_model": False,
                "hears": False,
                "converts": True,
            }
        )
    return out


_OPEN = ("downloading", "refused", "failed", "disk_space", "converting", "no_converter")


def _with_state(
    conn: sqlite3.Connection | None,
    card: dict[str, object],
    status: dict[str, dict[str, str]],
    asked: bool,
    gone: set[tuple[str, str]],
) -> dict[str, object]:
    name, version = str(card["name"]), str(card["version"])
    st = None
    if conn is not None:
        row = conn.execute(
            "SELECT status FROM models WHERE name = ? AND version = ?", (name, version)
        ).fetchone()
        st = row["status"] if row and (name, version) not in gone else None
        if (
            st is None
            and conn.execute(
                "SELECT 1 FROM models WHERE name = ? AND status = 'active'", (name,)
            ).fetchone()
        ):
            st = "active"  # a newer version of it is already on
    fs = status.get(name, {})
    why = None
    if st is not None:
        state = st
    elif asked:
        state = "waiting"
    elif fs.get("state") in _OPEN:
        state = str(fs["state"])
        why = fs.get("why") if state in ("refused", "failed") else None
    elif fs.get("state") == "fetched":
        state = "downloaded"
    else:
        state = "not_added"
    out = {**card, "state": state}
    if why in _WHY:
        out["why"] = why
    return out
