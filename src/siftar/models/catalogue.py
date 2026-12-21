"""The starter catalogue: ready-to-use models that ship with Siftar.

Each entry is an ordinary manifest in ``catalogue_manifests/``, pinned to one
commit of its Hugging Face repository with a SHA-256 for every file, plus a
title, a one-line summary and the licence in ``index.toml``. Only manifests
ship; the model files are downloaded by the fetcher and checked against the
pinned fingerprints like any other model.

Adding an entry copies its manifest into the store's ``manifests/`` folder.
From the command line that is ``siftar models catalogue add <name>``, then
``siftar models fetch``. The web page cannot write the manifests folder, so
"Add from catalogue" leaves a note in ``requests/`` instead, and the fetcher's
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
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from .. import safelog
from ..failures import SiftarError
from ..safelog import Event, Ref
from .fetcher import Fetcher
from .manifest import Manifest, ManifestError, Task, load_manifest
from .store import ModelStore
from .update import DISK_MARGIN, REQUEST_DIR

CATALOGUE_DIR = Path(__file__).with_name("catalogue_manifests")
ADD_PREFIX = "add-"
STATUS_FILE = "catalogue.json"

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
    """Ask the fetcher to add and download a catalogue entry."""
    get(name)  # only names from the catalogue reach the file system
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


def fetch_requested(fetcher: Fetcher, manifests: list[Manifest]) -> dict[str, str]:
    """Fetcher: download what was just added. Writes catalogue.json (codes only)."""
    store = fetcher.store
    status = read_status(store.root)
    for m in manifests:
        final = store.final_dir(m)
        if final.exists() and store.verify_dir(m, final).ok:
            code = "fetched"
        elif shutil.disk_usage(store.root).free < m_bytes(m) + DISK_MARGIN:
            code = "disk_space"
        else:
            try:
                code = "fetched" if fetcher.fetch(m).ok else "refused"
            except (SiftarError, OSError):
                code = "failed"
        status[m.name] = {"version": m.version, "state": code, "at": _utcnow()}
        safelog.emit(CATALOGUE_FETCHED, model=Ref(m.name), ok=code == "fetched")
    if manifests:
        _write_status(store.root, status)
    return {k: str(v["state"]) for k, v in status.items()}


def m_bytes(m: Manifest) -> int:
    return sum(f.bytes or 0 for f in m.files)


def _utcnow() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")


def _write_status(root: Path, status: dict[str, dict[str, str]]) -> None:
    path = root / STATUS_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(status, sort_keys=True))
    os.replace(tmp, path)


_STATES = {"downloading", "fetched", "refused", "failed", "disk_space"}


def read_status(root: Path) -> dict[str, dict[str, str]]:
    """The fetcher's last word on each catalogue download. Anything odd is dropped."""
    try:
        raw = json.loads((root / STATUS_FILE).read_text())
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
    asked = requested(root)
    out = []
    for e in entries():
        st = None
        if conn is not None:
            row = conn.execute(
                "SELECT status FROM models WHERE name = ? AND version = ?",
                (e.name, e.manifest.version),
            ).fetchone()
            st = row["status"] if row else None
            if (
                st is None
                and conn.execute(
                    "SELECT 1 FROM models WHERE name = ? AND status = 'active'", (e.name,)
                ).fetchone()
            ):
                st = "active"  # a newer version of it is already on
        fs = status.get(e.name, {})
        if st is not None:
            state = st
        elif e.name in asked:
            state = "waiting"
        elif fs.get("state") in ("downloading", "refused", "failed", "disk_space"):
            state = str(fs["state"])
        elif fs.get("state") == "fetched":
            state = "downloaded"
        else:
            state = "not_added"
        out.append({**e.card(), "state": state})
    return out
